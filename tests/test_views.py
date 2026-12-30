# -*- coding: utf-8 -*-
#
# This file is part of REANA.
# Copyright (C) 2018, 2019, 2020, 2021, 2022, 2023, 2024, 2026 CERN.
#
# REANA is free software; you can redistribute it and/or modify it
# under the terms of the MIT License; see LICENSE file for more details.

"""Test server views."""

import copy
import json
import urllib.parse
import logging
import os
import shutil
import stat
import threading
import zipfile
import yaml
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta
from io import BytesIO
import subprocess
from subprocess import CalledProcessError, TimeoutExpired
from threading import Barrier
from uuid import uuid4

import pytest
import requests
from bravado.exception import HTTPConflict
from bravado.requests_client import RequestsClient
from flask import Flask, current_app, url_for
from mock import Mock, patch
from werkzeug.test import EnvironBuilder
from reana_commons.config import (
    REANA_WORKFLOW_UMASK,
    WORKFLOW_RUNTIME_USER_GID,
    WORKFLOW_RUNTIME_USER_UID,
)
from reana_commons.api_client import BaseAPIClient
from reana_commons.testing import make_mock_api_client
from reana_commons.errors import REANAMissingWorkspaceError

from reana_db.models import (
    InteractiveSession,
    InteractiveSessionType,
    RunStatus,
    User,
    UserWorkflow,
    Workflow,
    WorkflowResource,
    WorkspaceRetentionAuditLog,
    WorkspaceRetentionRule,
    WorkspaceRetentionRuleStatus,
)
from reana_commons.errors import (
    REANAQuotaExceededError,
    REANASpecificationPathError,
    REANAValidationError,
)
from reana_commons.k8s.secrets import UserSecrets, Secret
from reana_db.database import Session
from reana_db.testing.workflows import force_workflow_status
from reana_db.utils import store_workflow_disk_quota, update_users_disk_quota
from sqlalchemy import create_engine, text

from reana_server.workspace_mutations import (
    WorkspaceMutationConflict,
    WorkspaceMutationUnavailable,
    workspace_mutation_lock,
)
from reana_server.validation import SpecValidationServiceError


@pytest.fixture(autouse=True)
def _validation_shared_volume(app, monkeypatch):
    """Stage validation snapshots in the test application's shared volume."""
    monkeypatch.setattr(
        "reana_server.rest.workflows.SHARED_VOLUME_PATH",
        app.config["SHARED_VOLUME_PATH"],
    )
    monkeypatch.setattr(
        "reana_server.rest.launch.SHARED_VOLUME_PATH",
        app.config["SHARED_VOLUME_PATH"],
    )


@contextmanager
def _configured_workspace_umask():
    """Apply and restore the shared-workspace umask around one test action."""
    previous_umask = os.umask(REANA_WORKFLOW_UMASK)
    try:
        yield
    finally:
        os.umask(previous_umask)


def test_get_workflows(app, user0, auth_headers):
    """Test get_workflows view."""
    with app.test_client() as client:
        with patch(
            "reana_server.rest.workflows.current_rwc_api_client",
            make_mock_api_client("reana-workflow-controller")(),
        ):
            res = client.get(
                url_for("workflows.get_workflows"),
                query_string={"type": "batch"},
            )
            assert res.status_code == 401

            res = client.get(
                url_for("workflows.get_workflows"),
                headers={"Authorization": "Bearer wrongtoken"},
                query_string={"type": "batch"},
            )
            assert res.status_code == 401

            res = client.get(
                url_for("workflows.get_workflows"),
                headers=auth_headers(user0),
                query_string={
                    "type": "batch",
                },
            )
            assert res.status_code == 200


def test_role_revocation_blocks_workflow_listing(app, user0, auth_headers):
    """Workflow metadata is not exposed after coarse access is revoked."""
    with app.test_client() as client:
        res = client.get(
            url_for("workflows.get_workflows"),
            headers=auth_headers(user0, roles=()),
            query_string={"type": "batch"},
        )
    assert res.status_code == 403


def test_get_you_returns_stable_access_not_granted(app, user0, auth_headers):
    """The UI receives a deliberate machine-readable entitlement result."""
    with app.test_client() as client:
        res = client.get(
            url_for("users.get_you"),
            headers=auth_headers(user0, roles=()),
        )
    assert res.status_code == 403
    assert res.json["code"] == "access_not_granted"


def test_first_time_roleless_identity_is_rejected_without_userinfo(app, make_token):
    """Entitlement failure precedes both profile I/O and JIT provisioning."""
    token = make_token("never-provisioned-roleless", roles=())
    with patch("reana_server.auth.provision.fetch_userinfo") as fetch_userinfo:
        with app.test_client() as client:
            res = client.get(
                url_for("users.get_you"),
                headers={"Authorization": f"Bearer {token}"},
            )
    assert res.status_code == 403
    assert res.json["code"] == "access_not_granted"
    fetch_userinfo.assert_not_called()


def test_unshare_workflow_accepts_recipient_in_query(app, user0, auth_headers):
    """The unshare endpoint accepts the query parameter declared by its API."""
    response = {"message": "Workflow sharing removed."}
    http_response = Mock(status_code=200)
    api_client = make_mock_api_client("reana-workflow-controller")(
        response, http_response
    )

    with app.test_client() as client:
        with patch("reana_server.rest.workflows.current_rwc_api_client", api_client):
            res = client.post(
                url_for(
                    "workflows.unshare_workflow",
                    workflow_id_or_name=str(uuid4()),
                ),
                query_string={"user_email_to_unshare_with": "recipient@example.org"},
                headers=auth_headers(user0),
            )

    assert res.status_code == 200
    assert res.json == response


SERIAL_REANA_YAML = (
    "workflow:\n"
    "  type: serial\n"
    "  specification:\n"
    "    steps:\n"
    "      - name: step1\n"
    "        environment: 'docker.io/library/busybox:1.36'\n"
    "        commands:\n"
    "          - echo hello\n"
    "inputs:\n"
    "  parameters: {}\n"
)
SERIAL_REANA_YAML_WITH_SUPPORT_FILE = SERIAL_REANA_YAML.replace(
    "  specification:\n",
    "  files: [code/helper.py]\n  specification:\n",
)
SERIAL_SUPPORT_FILE = b"print('helper')\n"


def _serial_bundle():
    """Build a fresh multipart spec bundle for a single request."""
    return _zip_bundle({"reana.yaml": SERIAL_REANA_YAML.encode()})


def _serial_bundle_with_support_file():
    """Build a multipart spec bundle containing one nested workflow file."""
    return _zip_bundle(
        {
            "reana.yaml": SERIAL_REANA_YAML_WITH_SUPPORT_FILE.encode(),
            "code/helper.py": SERIAL_SUPPORT_FILE,
        }
    )


def _serial_bundle_with_uid_override():
    """Build a spec using one image under two runtime identities."""
    reana_yaml = (
        "workflow:\n"
        "  type: serial\n"
        "  specification:\n"
        "    steps:\n"
        "      - name: default-uid\n"
        "        environment: 'docker.io/library/busybox:1.36'\n"
        "        commands: ['true']\n"
        "      - name: custom-uid\n"
        "        environment: 'docker.io/library/busybox:1.36'\n"
        "        kubernetes_uid: 2000\n"
        "        commands: ['true']\n"
        "inputs:\n"
        "  parameters: {}\n"
    )
    return _zip_bundle({"reana.yaml": reana_yaml.encode()})


def _bundle_with_spec(spec):
    """Build a fresh multipart bundle containing raw specification text."""
    return _zip_bundle({"reana.yaml": spec.encode()})


def _zip_bundle(entries):
    """Build the one-file multipart validation ZIP contract."""
    stream = BytesIO()
    with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_STORED) as archive:
        for name, content in sorted(entries.items()):
            archive.writestr(name, content)
    stream.seek(0)
    return {"bundle": (stream, "validation-bundle.zip")}


def _quota_call_for_user(mock, user):
    """Assert a quota helper was called once for ``user`` and return the call.

    The request-scoped ``user`` the view passes is a different SQLAlchemy
    instance from the test fixture (loaded in a separate session), so compare by
    the stable ``id_`` rather than object identity.
    """
    mock.assert_called_once()
    call = mock.call_args
    assert call.args[0].id_ == user.id_
    return call


def test_create_workflow(
    app,
    session,
    user0,
    auth_headers,
    sample_serial_workflow_in_db,
    monkeypatch,
    tmp_path,
):
    """Test create_workflow view (multipart specification bundle upload)."""
    monkeypatch.setattr(
        "reana_server.rest.workflows.uuid.uuid4",
        lambda: sample_serial_workflow_in_db.id_,
    )
    monkeypatch.setattr(
        "reana_server.rest.workflows.build_workspace_path",
        lambda *_args: sample_serial_workflow_in_db.workspace_path,
    )
    # The bundle is staged on the shared volume before being loaded/validated.
    monkeypatch.setattr("reana_server.rest.workflows.SHARED_VOLUME_PATH", str(tmp_path))
    # The server seeds the freshly created workspace from the uploaded bundle, so
    # the mocked controller must return a real workflow whose workspace exists.
    create_http_response = Mock()
    create_http_response.status_code = 200
    rwc_client = Mock()
    rwc_client.api.create_workflow.return_value.result.return_value = (
        {
            "workflow_id": str(sample_serial_workflow_in_db.id_),
            "workflow_name": sample_serial_workflow_in_db.name,
        },
        create_http_response,
    )
    with _configured_workspace_umask(), app.test_client() as client:
        with patch(
            "reana_server.rest.workflows.current_rwc_api_client",
            rwc_client,
        ), patch(
            "reana_server.rest.workflows.prevent_disk_quota_excess"
        ) as prevent_quota_mock, patch(
            "reana_server.rest.workflows.store_workflow_disk_quota"
        ) as store_workflow_quota_mock, patch(
            "reana_server.rest.workflows.update_users_disk_quota"
        ) as update_user_quota_mock:
            res = client.post(url_for("workflows.create_workflow"))
            assert res.status_code == 401

            res = client.post(
                url_for("workflows.create_workflow"),
                headers={"Authorization": "Bearer wrongtoken"},
            )
            assert res.status_code == 401

            # a leftover ``spec`` parameter is ignored like any unknown one
            res = client.post(
                url_for("workflows.create_workflow"),
                headers=auth_headers(user0),
                query_string={
                    "spec": "not_implemented",
                },
            )
            assert res.status_code == 400
            assert "bundle" in res.json["message"]

            # no specification bundle provided
            res = client.post(
                url_for("workflows.create_workflow"),
                headers=auth_headers(user0),
            )
            assert res.status_code == 400

            # name cannot be valid uuid4
            res = client.post(
                url_for("workflows.create_workflow"),
                headers=auth_headers(user0),
                query_string={
                    "workflow_name": str(uuid4()),
                },
                data=_serial_bundle(),
                content_type="multipart/form-data",
            )
            assert res.status_code == 400

            # name cannot be longer than the database allows or contain
            # illegal characters
            for invalid_name in ("a" * 256, "my.analysis"):
                res = client.post(
                    url_for("workflows.create_workflow"),
                    headers=auth_headers(user0),
                    query_string={
                        "workflow_name": invalid_name,
                    },
                    data=_serial_bundle(),
                    content_type="multipart/form-data",
                )
                assert res.status_code == 400
                assert "Workflow name" in res.json["message"]
            rwc_client.api.create_workflow.assert_not_called()

            # correct case: a serial bundle is loaded and validated in-process,
            # then seeded into the created workspace (C1) and the staging dir is
            # cleaned up. The uploaded bytes are pre-checked against disk quota and
            # accounted after the workspace is seeded.
            prevent_quota_mock.reset_mock()
            store_workflow_quota_mock.reset_mock()
            update_user_quota_mock.reset_mock()
            res = client.post(
                url_for("workflows.create_workflow"),
                headers=auth_headers(user0),
                query_string={
                    "workflow_name": "test",
                },
                data=_serial_bundle_with_support_file(),
                content_type="multipart/form-data",
            )
            assert res.status_code == 200
            bundle_bytes = len(SERIAL_REANA_YAML_WITH_SUPPORT_FILE.encode()) + len(
                SERIAL_SUPPORT_FILE
            )
            prevent_call = _quota_call_for_user(prevent_quota_mock, user0)
            assert prevent_call.args[1] == bundle_bytes
            assert prevent_call.kwargs == {"action": "Creating the workflow test"}
            seeded = os.path.join(
                sample_serial_workflow_in_db.workspace_path, "reana.yaml"
            )
            seeded_directory = os.path.join(
                sample_serial_workflow_in_db.workspace_path, "code"
            )
            seeded_support_file = os.path.join(seeded_directory, "helper.py")
            assert os.path.isfile(seeded)
            assert os.path.isfile(seeded_support_file)
            expected_directory_mode = 0o777 & ~REANA_WORKFLOW_UMASK
            expected_file_mode = 0o666 & ~REANA_WORKFLOW_UMASK
            assert stat.S_IMODE(os.stat(seeded_directory).st_mode) == (
                expected_directory_mode
            )
            assert stat.S_IMODE(os.stat(seeded).st_mode) == expected_file_mode
            assert (
                stat.S_IMODE(os.stat(seeded_support_file).st_mode) == expected_file_mode
            )
            store_workflow_quota_mock.assert_called_once_with(
                sample_serial_workflow_in_db, bytes_to_sum=bundle_bytes, commit=False
            )
            update_call = _quota_call_for_user(update_user_quota_mock, user0)
            assert update_call.kwargs == {"bytes_to_sum": bundle_bytes, "commit": False}
            # No staging bundle is left behind under the shared volume.
            staging = os.path.join(str(tmp_path), "validation-tmp")
            assert not os.path.isdir(staging) or not os.listdir(staging)


def test_create_workflow_rejects_legacy_json_specification(
    app, user0, auth_headers, monkeypatch, tmp_path
):
    """A released client's JSON create gets actionable upgrade guidance."""
    monkeypatch.setattr("reana_server.rest.workflows.SHARED_VOLUME_PATH", str(tmp_path))
    rwc_client = Mock()
    with app.test_client() as client, patch(
        "reana_server.rest.workflows.current_rwc_api_client", rwc_client
    ):
        # This is the exact wire shape a released client sends: the OpenAPI body
        # parameter is *named* ``reana_specification``, but a Swagger 2.0 body
        # parameter's schema is the body, so the serialized specification
        # arrives as the whole JSON document with no wrapping key.
        res = client.post(
            url_for("workflows.create_workflow"),
            headers=auth_headers(user0),
            query_string={
                "workflow_name": "test",
            },
            data=json.dumps(
                {
                    "version": "0.3.0",
                    "inputs": {"files": ["code/helloworld.py"]},
                    "outputs": {"files": ["results/greetings.txt"]},
                    "workflow": {
                        "type": "serial",
                        "specification": {"steps": [{"commands": ["echo hello"]}]},
                    },
                }
            ),
            content_type="application/json",
        )

    assert res.status_code == 400
    assert "reana_specification" in res.json["message"]
    assert "upgrade REANA client" in res.json["message"]
    assert "'bundle'" in res.json["message"]
    rwc_client.api.create_workflow.assert_not_called()


@pytest.mark.parametrize(
    "lock_error,status_code",
    [(WorkspaceMutationConflict, 409), (WorkspaceMutationUnavailable, 503)],
)
def test_create_workflow_maps_creation_lock_failures(
    app, user0, auth_headers, monkeypatch, tmp_path, lock_error, status_code
):
    """Creation exposes family-lock contention and infrastructure failures."""
    monkeypatch.setattr("reana_server.rest.workflows.SHARED_VOLUME_PATH", str(tmp_path))
    with app.test_client() as client, patch(
        "reana_server.rest.workflows.workflow_creation_mutation_lock",
        side_effect=lock_error(),
    ):
        response = client.post(
            url_for("workflows.create_workflow"),
            headers=auth_headers(user0),
            query_string={
                "workflow_name": "locked-create",
            },
            data=_serial_bundle(),
            content_type="multipart/form-data",
        )

    assert response.status_code == status_code
    assert response.json["message"]


def test_create_workflow_compensates_an_unexpected_controller_id(
    app,
    session,
    user0,
    auth_headers,
    sample_serial_workflow_in_db,
    monkeypatch,
    tmp_path,
):
    """A controller that ignores the reserved UUID cannot leave an orphan."""
    expected_workflow_id = uuid4()
    monkeypatch.setattr(
        "reana_server.rest.workflows.uuid.uuid4", lambda: expected_workflow_id
    )
    monkeypatch.setattr(
        "reana_server.rest.workflows.build_workspace_path",
        lambda *_args: sample_serial_workflow_in_db.workspace_path,
    )
    monkeypatch.setattr("reana_server.rest.workflows.SHARED_VOLUME_PATH", str(tmp_path))
    rwc_client = Mock()
    rwc_client.api.create_workflow.return_value.result.return_value = (
        {"workflow_id": str(sample_serial_workflow_in_db.id_)},
        Mock(status_code=201),
    )

    with app.test_client() as client, patch(
        "reana_server.rest.workflows.current_rwc_api_client", rwc_client
    ), patch("reana_server.rest.workflows.prevent_disk_quota_excess"), patch(
        "reana_server.rest.workflows.store_workflow_disk_quota"
    ), patch(
        "reana_server.rest.workflows.update_users_disk_quota"
    ):
        response = client.post(
            url_for("workflows.create_workflow"),
            headers=auth_headers(user0),
            query_string={
                "workflow_name": "mismatched-create",
            },
            data=_serial_bundle(),
            content_type="multipart/form-data",
        )

    assert response.status_code == 500
    session.refresh(sample_serial_workflow_in_db)
    assert sample_serial_workflow_in_db.status == RunStatus.deleted
    assert not os.path.exists(sample_serial_workflow_in_db.workspace_path)


def test_create_workflow_rejects_over_quota_user_before_staging(
    app, session, user0, auth_headers, monkeypatch, tmp_path
):
    """An over-quota raw-bundle create is rejected before any expensive work.

    The quota guard runs before staging the bundle or spawning a validator Job,
    so nothing is staged/validated and no controller create (hence no orphan
    workflow) happens.
    """
    monkeypatch.setattr("reana_server.rest.workflows.SHARED_VOLUME_PATH", str(tmp_path))
    rwc_client = Mock()
    with app.test_client() as client, patch(
        "reana_server.rest.workflows.current_rwc_api_client", rwc_client
    ), patch("reana_db.models.User.has_exceeded_quota", return_value=True), patch(
        "reana_server.rest.workflows.get_quota_excess_message",
        return_value="quota exceeded",
    ), patch(
        "reana_server.rest.workflows._stage_validation_bundle"
    ) as stage_mock, patch(
        "reana_server.rest.workflows.load_and_validate_spec"
    ) as load_mock:
        res = client.post(
            url_for("workflows.create_workflow"),
            headers=auth_headers(user0),
            query_string={
                "workflow_name": "over-quota",
            },
            data=_serial_bundle(),
            content_type="multipart/form-data",
        )
    assert res.status_code == 403
    stage_mock.assert_not_called()
    load_mock.assert_not_called()
    rwc_client.api.create_workflow.assert_not_called()


def test_create_workflow_quota_excess_before_create_leaves_no_orphan(
    app, session, user0, auth_headers, monkeypatch, tmp_path
):
    """A staged bundle that would exceed quota fails before the row is created.

    ``prevent_disk_quota_excess`` runs after staging/validation but before the
    controller create, so a rejection returns 403 with no orphan workflow and
    the staging directory is cleaned up.
    """
    monkeypatch.setattr("reana_server.rest.workflows.SHARED_VOLUME_PATH", str(tmp_path))
    rwc_client = Mock()
    with app.test_client() as client, patch(
        "reana_server.rest.workflows.current_rwc_api_client", rwc_client
    ), patch(
        "reana_server.rest.workflows.prevent_disk_quota_excess",
        side_effect=REANAQuotaExceededError("disk quota exceeded"),
    ):
        res = client.post(
            url_for("workflows.create_workflow"),
            headers=auth_headers(user0),
            query_string={
                "workflow_name": "quota-excess",
            },
            data=_serial_bundle(),
            content_type="multipart/form-data",
        )
    assert res.status_code == 403
    rwc_client.api.create_workflow.assert_not_called()
    staging = os.path.join(str(tmp_path), "validation-tmp")
    assert not os.path.isdir(staging) or not os.listdir(staging)


def test_raw_bundle_create_failure_compensates_workspace_and_quota(
    app,
    session,
    user0,
    auth_headers,
    sample_serial_workflow_in_db,
    monkeypatch,
    tmp_path,
):
    """A failure after controller create leaves no live workflow or workspace.

    Exercise the latest possible failure point: workflow quota accounting and
    bundle seeding have completed, but user quota accounting fails. Cleanup
    must remove the seeded workspace, mark the row deleted, reset workflow
    quota, and recalculate user quota. Calling compensation again demonstrates
    that every cleanup action is retry-safe.
    """
    monkeypatch.setattr(
        "reana_server.rest.workflows.uuid.uuid4",
        lambda: sample_serial_workflow_in_db.id_,
    )
    monkeypatch.setattr(
        "reana_server.rest.workflows.build_workspace_path",
        lambda *_args: sample_serial_workflow_in_db.workspace_path,
    )
    monkeypatch.setattr("reana_server.rest.workflows.SHARED_VOLUME_PATH", str(tmp_path))
    create_http_response = Mock(status_code=201)
    rwc_client = Mock()
    rwc_client.api.create_workflow.return_value.result.return_value = (
        {
            "workflow_id": str(sample_serial_workflow_in_db.id_),
            "workflow_name": sample_serial_workflow_in_db.name,
        },
        create_http_response,
    )

    def _fail_initial_user_accounting(*args, **kwargs):
        if "bytes_to_sum" in kwargs:
            raise RuntimeError("private quota database detail")

    with app.test_client() as client, patch(
        "reana_server.rest.workflows.current_rwc_api_client", rwc_client
    ), patch("reana_server.rest.workflows.prevent_disk_quota_excess"), patch(
        "reana_server.rest.workflows.store_workflow_disk_quota"
    ) as store_mock, patch(
        "reana_server.rest.workflows.update_users_disk_quota",
        side_effect=_fail_initial_user_accounting,
    ) as update_mock:
        res = client.post(
            url_for("workflows.create_workflow"),
            headers=auth_headers(user0),
            query_string={
                "workflow_name": "transactional-create",
            },
            data=_serial_bundle(),
            content_type="multipart/form-data",
        )

        assert res.status_code == 500
        assert res.json["message"] == "An internal server error occurred."
        assert "private quota database detail" not in res.get_data(as_text=True)

        session.refresh(sample_serial_workflow_in_db)
        assert sample_serial_workflow_in_db.status == RunStatus.deleted
        assert not os.path.exists(sample_serial_workflow_in_db.workspace_path)

        bundle_bytes = len(SERIAL_REANA_YAML.encode())
        assert store_mock.call_args_list[0].kwargs == {
            "bytes_to_sum": bundle_bytes,
            "commit": False,
        }
        assert store_mock.call_args_list[1].kwargs == {
            "bytes_to_sum": None,
            "override_policy_checks": True,
        }
        assert update_mock.call_args_list[0].kwargs == {
            "bytes_to_sum": bundle_bytes,
            "commit": False,
        }
        assert update_mock.call_args_list[1].kwargs == {"override_policy_checks": True}

        # A retried compensating action converges on the same state.
        from reana_server.rest.workflows import _compensate_failed_workflow_create

        _compensate_failed_workflow_create(sample_serial_workflow_in_db, user0)
        assert not os.path.exists(sample_serial_workflow_in_db.workspace_path)
        assert store_mock.call_args_list[-1].kwargs == {
            "bytes_to_sum": None,
            "override_policy_checks": True,
        }
        assert update_mock.call_args_list[-1].kwargs == {"override_policy_checks": True}


def test_raw_bundle_seed_failure_is_compensated(
    app,
    session,
    user0,
    auth_headers,
    sample_serial_workflow_in_db,
    monkeypatch,
    tmp_path,
):
    """Even a partial workspace seed is removed before returning 500."""
    monkeypatch.setattr(
        "reana_server.rest.workflows.uuid.uuid4",
        lambda: sample_serial_workflow_in_db.id_,
    )
    monkeypatch.setattr(
        "reana_server.rest.workflows.build_workspace_path",
        lambda *_args: sample_serial_workflow_in_db.workspace_path,
    )
    monkeypatch.setattr("reana_server.rest.workflows.SHARED_VOLUME_PATH", str(tmp_path))
    rwc_client = Mock()
    rwc_client.api.create_workflow.return_value.result.return_value = (
        {
            "workflow_id": str(sample_serial_workflow_in_db.id_),
            "workflow_name": sample_serial_workflow_in_db.name,
        },
        Mock(status_code=201),
    )

    def _partially_seed_then_fail(_members, target):
        os.makedirs(target, exist_ok=True)
        with open(os.path.join(target, "partial"), "w") as partial:
            partial.write("partial")
        raise RuntimeError("private filesystem detail")

    with app.test_client() as client, patch(
        "reana_server.rest.workflows.current_rwc_api_client", rwc_client
    ), patch("reana_server.rest.workflows.prevent_disk_quota_excess"), patch(
        "reana_server.rest.workflows.seed_workspace",
        side_effect=_partially_seed_then_fail,
    ), patch(
        "reana_server.rest.workflows.store_workflow_disk_quota"
    ) as store_mock, patch(
        "reana_server.rest.workflows.update_users_disk_quota"
    ) as update_mock:
        res = client.post(
            url_for("workflows.create_workflow"),
            headers=auth_headers(user0),
            query_string={
                "workflow_name": "failed-seeding",
            },
            data=_serial_bundle(),
            content_type="multipart/form-data",
        )

    assert res.status_code == 500
    assert "private filesystem detail" not in res.get_data(as_text=True)
    session.refresh(sample_serial_workflow_in_db)
    assert sample_serial_workflow_in_db.status == RunStatus.deleted
    assert not os.path.exists(sample_serial_workflow_in_db.workspace_path)
    store_mock.assert_called_once_with(
        sample_serial_workflow_in_db,
        bytes_to_sum=None,
        override_policy_checks=True,
    )
    update_mock.assert_called_once()
    assert update_mock.call_args.kwargs == {"override_policy_checks": True}


def _gitlab_create_patches(
    rwc_client, tmp_path, validation_result=None, validation_error=None
):
    """Common mocks for driving the GitLab branch of ``create_workflow``."""
    spec = yaml.safe_load(SERIAL_REANA_YAML)
    fetched_dir = tmp_path / "gitlab-source"
    fetched_dir.mkdir()
    specification_path = fetched_dir / "reana.yaml"
    specification_path.write_text(SERIAL_REANA_YAML)
    fetcher = Mock()
    fetcher.workflow_spec_path.return_value = str(specification_path)
    gitlab_client = Mock()
    gitlab_client.get_repository_archive.return_value = Mock()
    validation_patch = patch(
        "reana_server.rest.workflows.load_and_validate_spec",
        return_value=validation_result or (spec, []),
        side_effect=validation_error,
    )
    return spec, [
        patch("reana_server.rest.workflows.current_rwc_api_client", rwc_client),
        patch("reana_db.models.User.has_exceeded_quota", return_value=False),
        patch(
            "reana_server.rest.workflows._get_reana_yaml_from_gitlab",
            return_value=(
                spec,
                "https://gitlab.example/x",
                "gl-wf",
                "main",
                "deadbeef",
            ),
        ),
        patch(
            "reana_server.rest.workflows.get_fetched_workflows_dir",
            return_value=str(fetched_dir),
        ),
        patch(
            "reana_server.rest.workflows.GitLabClient.from_k8s_secret",
            return_value=gitlab_client,
        ),
        patch(
            "reana_server.rest.workflows.extract_streamed_zip_response",
            return_value=fetcher,
        ),
        validation_patch,
        patch(
            "reana_server.rest.workflows.workspace_seed_members",
            return_value=({"reana.yaml": str(specification_path)}, 123),
        ),
        patch("reana_server.rest.workflows.seed_workspace", return_value=123),
    ]


def test_create_workflow_gitlab_accounts_disk_quota(
    app,
    session,
    user0,
    auth_headers,
    sample_serial_workflow_in_db,
    monkeypatch,
    tmp_path,
):
    """A successful GitLab create charges the cloned workspace to disk quota."""
    monkeypatch.setattr(
        "reana_server.rest.workflows.uuid.uuid4",
        lambda: sample_serial_workflow_in_db.id_,
    )
    monkeypatch.setattr(
        "reana_server.rest.workflows.build_workspace_path",
        lambda *_args: sample_serial_workflow_in_db.workspace_path,
    )
    rwc_client = Mock()
    rwc_client.api.create_workflow.return_value.result.return_value = (
        {
            "workflow_id": str(sample_serial_workflow_in_db.id_),
            "workflow_name": sample_serial_workflow_in_db.name,
        },
        Mock(status_code=200),
    )
    _spec, patches = _gitlab_create_patches(rwc_client, tmp_path)
    with app.test_client() as client:
        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[
            5
        ], patches[6], patches[7], patches[8], patch(
            "reana_server.rest.workflows.publish_workflow_submission"
        ), patch(
            "reana_server.rest.workflows.store_workflow_disk_quota"
        ) as store_mock, patch(
            "reana_server.rest.workflows.update_users_disk_quota"
        ) as update_mock:
            res = client.post(
                url_for("workflows.create_workflow"),
                headers=auth_headers(user0),
                data=json.dumps({"object_kind": "push"}),
                content_type="application/json",
            )
    assert res.status_code == 200
    store_mock.assert_called_once_with(
        sample_serial_workflow_in_db, bytes_to_sum=123, commit=False
    )
    update_call = _quota_call_for_user(update_mock, user0)
    assert update_call.kwargs == {"bytes_to_sum": 123, "commit": False}


def _stored_disk_usage(workflow):
    """Return the committed disk usage of a workflow and of its owner."""
    engine = create_engine(current_app.config["SQLALCHEMY_DATABASE_URI"])
    try:
        with engine.connect() as connection:
            workflow_usage = connection.execute(
                text(
                    "SELECT wr.quota_used FROM __reana.workflow_resource wr"
                    " JOIN __reana.resource r ON r.id_ = wr.resource_id"
                    " WHERE wr.workflow_id = :workflow AND r.type_ = 'disk'"
                ),
                {"workflow": str(workflow.id_)},
            ).scalar()
            user_usage = connection.execute(
                text(
                    "SELECT ur.quota_used FROM __reana.user_resource ur"
                    " JOIN __reana.resource r ON r.id_ = ur.resource_id"
                    " WHERE ur.user_id = :user AND r.type_ = 'disk'"
                ),
                {"user": str(workflow.owner_id)},
            ).scalar()
    finally:
        engine.dispose()
    return workflow_usage or 0, user_usage or 0


def _assert_disk_usage_rows_released(workflow):
    """Check that no open transaction holds the disk usage rows of a workflow."""
    engine = create_engine(current_app.config["SQLALCHEMY_DATABASE_URI"])
    try:
        with engine.begin() as connection:
            for table, column, value in (
                ("workflow_resource", "workflow_id", workflow.id_),
                ("user_resource", "user_id", workflow.owner_id),
            ):
                connection.execute(
                    text(
                        f"SELECT 1 FROM __reana.{table} WHERE {column} = :id"
                        " FOR UPDATE NOWAIT"
                    ),
                    {"id": str(value)},
                )
    finally:
        engine.dispose()


_DISK_QUOTA_UPDATES = patch(
    "reana_db.utils.WORKFLOW_TERMINATION_QUOTA_UPDATE_POLICY", ["disk"]
)
"""Enable the disk usage updates, which tests skip by default."""


@_DISK_QUOTA_UPDATES
def test_create_workflow_gitlab_stores_disk_usage_together(
    app,
    session,
    user0,
    auth_headers,
    sample_serial_workflow_in_db,
    monkeypatch,
    tmp_path,
):
    """Store neither disk usage of a GitLab create when the user usage fails."""
    workflow = sample_serial_workflow_in_db
    monkeypatch.setattr("reana_server.rest.workflows.uuid.uuid4", lambda: workflow.id_)
    monkeypatch.setattr(
        "reana_server.rest.workflows.build_workspace_path",
        lambda *_args: workflow.workspace_path,
    )
    rwc_client = Mock()
    rwc_client.api.create_workflow.return_value.result.return_value = (
        {"workflow_id": str(workflow.id_), "workflow_name": workflow.name},
        Mock(status_code=200),
    )
    # Start from a stored usage, to which the creation adds its size.
    store_workflow_disk_quota(workflow, disk_bytes=0, override_policy_checks=True)
    _spec, patches = _gitlab_create_patches(rwc_client, tmp_path)
    with app.test_client() as client:
        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[
            5
        ], patches[6], patches[7], patches[8], patch(
            "reana_server.rest.workflows.publish_workflow_submission"
        ) as publish_mock, patch(
            "reana_server.rest.workflows.update_users_disk_quota",
            side_effect=RuntimeError("The user usage cannot be updated."),
        ):
            res = client.post(
                url_for("workflows.create_workflow"),
                headers=auth_headers(user0),
                data=json.dumps({"object_kind": "push"}),
                content_type="application/json",
            )
    assert res.status_code == 500
    _assert_disk_usage_rows_released(workflow)
    assert _stored_disk_usage(workflow) == (0, 0)
    publish_mock.assert_not_called()


@_DISK_QUOTA_UPDATES
def test_launch_stores_disk_usage_together(
    app, session, user0, auth_headers, sample_serial_workflow_in_db, tmp_path
):
    """Store neither disk usage of a launch when the user usage fails."""
    workflow = sample_serial_workflow_in_db
    source = tmp_path / "launch-source"
    source.mkdir()
    (source / "reana.yaml").write_text(SERIAL_REANA_YAML)
    fetcher = Mock()
    fetcher.workflow_spec_path.return_value = str(source / "reana.yaml")
    fetcher.generate_workflow_name.return_value = "launched"
    rwc_client = Mock()
    rwc_client.api.create_workflow.return_value.result.return_value = (
        {"workflow_id": str(workflow.id_), "workflow_name": workflow.name},
        Mock(status_code=201),
    )
    shutil.rmtree(workflow.workspace_path)
    # Start from a stored usage, to which the launch adds its size.
    store_workflow_disk_quota(workflow, disk_bytes=0, override_policy_checks=True)
    with app.test_client() as client, patch(
        "reana_server.rest.launch.uuid.uuid4", return_value=workflow.id_
    ), patch(
        "reana_server.rest.launch.build_workspace_path",
        return_value=workflow.workspace_path,
    ), patch(
        "reana_server.rest.launch.get_fetched_workflows_dir", return_value=str(source)
    ), patch(
        "reana_server.rest.launch.get_fetcher", return_value=fetcher
    ), patch(
        "reana_server.rest.launch.current_rwc_api_client", rwc_client
    ), patch(
        "reana_server.rest.launch.prevent_disk_quota_excess"
    ), patch(
        "reana_server.rest.launch.publish_workflow_submission"
    ) as publish_mock, patch(
        "reana_server.rest.launch.update_users_disk_quota",
        side_effect=RuntimeError("The user usage cannot be updated."),
    ):
        res = client.post(
            url_for("launch.launch"),
            headers=auth_headers(user0),
            json={"url": "https://example.org/workflow.zip"},
        )
    assert res.status_code == 500
    _assert_disk_usage_rows_released(workflow)
    assert _stored_disk_usage(workflow) == (0, 0)
    publish_mock.assert_not_called()


@_DISK_QUOTA_UPDATES
def test_raw_bundle_create_is_counted_once_despite_a_user_usage_recalculation(
    app,
    session,
    user0,
    auth_headers,
    sample_serial_workflow_in_db,
    monkeypatch,
    tmp_path,
):
    """Count a created workflow once when the user usage is recalculated meanwhile."""
    workflow = sample_serial_workflow_in_db
    monkeypatch.setattr("reana_server.rest.workflows.uuid.uuid4", lambda: workflow.id_)
    monkeypatch.setattr(
        "reana_server.rest.workflows.build_workspace_path",
        lambda *_args: workflow.workspace_path,
    )
    monkeypatch.setattr("reana_server.rest.workflows.SHARED_VOLUME_PATH", str(tmp_path))
    rwc_client = Mock()
    rwc_client.api.create_workflow.return_value.result.return_value = (
        {"workflow_id": str(workflow.id_), "workflow_name": workflow.name},
        Mock(status_code=201),
    )
    # Start from a stored usage, to which the creation adds its size.
    store_workflow_disk_quota(workflow, disk_bytes=0, override_policy_checks=True)
    user_id = workflow.owner_id
    recalculated_first = []

    def recalculate():
        # Run in a session of its own, as a concurrent request would.
        try:
            user = Session.query(User).filter(User.id_ == user_id).one()
            update_users_disk_quota(user=user, override_policy_checks=True)
        finally:
            Session.remove()

    def recalculate_then_update(*args, **kwargs):
        thread = threading.Thread(target=recalculate)
        thread.start()
        thread.join(10)
        recalculated_first.append(not thread.is_alive())
        return update_users_disk_quota(*args, **kwargs)

    with app.test_client() as client, patch(
        "reana_server.rest.workflows.current_rwc_api_client", rwc_client
    ), patch("reana_server.rest.workflows.prevent_disk_quota_excess"), patch(
        "reana_server.rest.workflows.update_users_disk_quota",
        side_effect=recalculate_then_update,
    ), patch(
        "threading.excepthook",
        side_effect=lambda args: recalculated_first.append(False),
    ):
        res = client.post(
            url_for("workflows.create_workflow"),
            headers=auth_headers(user0),
            query_string={"workflow_name": "counted-once"},
            data=_serial_bundle(),
            content_type="multipart/form-data",
        )
    assert res.status_code == 201
    # The recalculation ended, without errors, before the user usage update.
    assert recalculated_first == [True]
    bundle_bytes = len(SERIAL_REANA_YAML.encode())
    assert _stored_disk_usage(workflow) == (bundle_bytes, bundle_bytes)


def test_create_workflow_gitlab_quota_excess_rolls_back(
    app,
    session,
    user0,
    auth_headers,
    sample_serial_workflow_in_db,
    monkeypatch,
    tmp_path,
):
    """A GitLab snapshot exceeding quota is rejected before controller create."""
    rwc_client = Mock()
    rwc_client.api.create_workflow.return_value.result.return_value = (
        {
            "workflow_id": str(sample_serial_workflow_in_db.id_),
            "workflow_name": sample_serial_workflow_in_db.name,
        },
        Mock(status_code=200),
    )
    _spec, patches = _gitlab_create_patches(rwc_client, tmp_path)
    with app.test_client() as client:
        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[
            5
        ], patches[6], patches[7], patches[8], patch(
            "reana_server.rest.workflows.prevent_disk_quota_excess",
            side_effect=REANAQuotaExceededError("disk quota exceeded"),
        ), patch(
            "reana_server.rest.workflows._fail_gitlab_commit_build_status"
        ) as fail_build_mock, patch(
            "reana_server.rest.workflows.store_workflow_disk_quota"
        ) as store_mock, patch(
            "reana_server.rest.workflows.update_users_disk_quota"
        ) as update_mock:
            res = client.post(
                url_for("workflows.create_workflow"),
                headers=auth_headers(user0),
                data=json.dumps({"object_kind": "push"}),
                content_type="application/json",
            )
    assert res.status_code == 200  # GitLab webhook acknowledged
    session.refresh(sample_serial_workflow_in_db)
    assert sample_serial_workflow_in_db.status == RunStatus.created
    rwc_client.api.create_workflow.assert_not_called()
    fail_build_mock.assert_called_once()
    store_mock.assert_not_called()
    update_mock.assert_not_called()


def test_create_workflow_gitlab_invalid_spec_leaves_no_orphan(
    app,
    session,
    user0,
    auth_headers,
    sample_serial_workflow_in_db,
    monkeypatch,
    tmp_path,
):
    """An invalid GitLab snapshot is rejected before creating a workflow row."""
    rwc_client = Mock()
    rwc_client.api.create_workflow.return_value.result.return_value = (
        {
            "workflow_id": str(sample_serial_workflow_in_db.id_),
            "workflow_name": sample_serial_workflow_in_db.name,
        },
        Mock(status_code=200),
    )
    _spec, patches = _gitlab_create_patches(
        rwc_client,
        tmp_path,
        validation_error=REANAValidationError("invalid cloned specification"),
    )
    with app.test_client() as client:
        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[
            5
        ], patches[6], patches[7], patches[8], patch(
            "reana_server.rest.workflows.store_workflow_disk_quota"
        ) as store_mock, patch(
            "reana_server.rest.workflows.update_users_disk_quota"
        ) as update_mock, patch(
            "reana_server.rest.workflows.publish_workflow_submission"
        ) as publish_mock:
            res = client.post(
                url_for("workflows.create_workflow"),
                headers=auth_headers(user0),
                data=json.dumps({"object_kind": "push"}),
                content_type="application/json",
            )
    assert res.status_code == 400
    session.refresh(sample_serial_workflow_in_db)
    assert sample_serial_workflow_in_db.status == RunStatus.created
    rwc_client.api.create_workflow.assert_not_called()
    store_mock.assert_not_called()
    update_mock.assert_not_called()
    publish_mock.assert_not_called()


def test_create_workflow_gitlab_surfaces_validation_warnings(
    app,
    session,
    user0,
    auth_headers,
    sample_serial_workflow_in_db,
    monkeypatch,
    tmp_path,
):
    """Post-create GitLab validation warnings are surfaced, not dropped.

    On a successful GitLab create the advisory warnings from the post-create
    ``load_and_validate_spec`` must be returned to the caller under
    ``validation_warnings``.
    """
    monkeypatch.setattr(
        "reana_server.rest.workflows.uuid.uuid4",
        lambda: sample_serial_workflow_in_db.id_,
    )
    monkeypatch.setattr(
        "reana_server.rest.workflows.build_workspace_path",
        lambda *_args: sample_serial_workflow_in_db.workspace_path,
    )
    rwc_client = Mock()
    rwc_client.api.create_workflow.return_value.result.return_value = (
        {
            "workflow_id": str(sample_serial_workflow_in_db.id_),
            "workflow_name": sample_serial_workflow_in_db.name,
        },
        Mock(status_code=200),
    )
    warning = {"code": "environment", "message": "floating tag", "path": "step1"}
    _spec, patches = _gitlab_create_patches(
        rwc_client,
        tmp_path,
        validation_result=(yaml.safe_load(SERIAL_REANA_YAML), [warning]),
    )
    with app.test_client() as client:
        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[
            5
        ], patches[6], patches[7], patches[8], patch(
            "reana_server.rest.workflows.store_workflow_disk_quota"
        ), patch(
            "reana_server.rest.workflows.update_users_disk_quota"
        ), patch(
            "reana_server.rest.workflows.publish_workflow_submission"
        ):
            res = client.post(
                url_for("workflows.create_workflow"),
                headers=auth_headers(user0),
                data=json.dumps({"object_kind": "push"}),
                content_type="application/json",
            )
    assert res.status_code == 200
    assert warning in res.json["validation_warnings"]


def test_launch_rejects_supplied_name_that_is_too_long(app, user0, auth_headers):
    """An overlong user-supplied name is rejected before anything is fetched."""
    with app.test_client() as client, patch(
        "reana_server.rest.launch.get_fetcher"
    ) as get_fetcher_mock:
        response = client.post(
            url_for("launch.launch"),
            headers=auth_headers(user0),
            json={"url": "https://example.org/workflow.zip", "name": "a" * 256},
        )

    assert response.status_code == 400
    assert "too long" in response.json["message"]
    get_fetcher_mock.assert_not_called()


def test_launch_shortens_generated_name_that_is_too_long(
    app, user0, auth_headers, tmp_path
):
    """An overlong generated name is shortened instead of failing the launch."""
    generated_name = "repository-" + "folder-" * 50 + "analysis"
    fetcher = Mock()
    fetcher.generate_workflow_name.return_value = generated_name

    class _StopAfterNaming(Exception):
        pass

    with app.test_client() as client, patch(
        "reana_server.rest.launch.get_fetched_workflows_dir",
        return_value=str(tmp_path),
    ), patch("reana_server.rest.launch.get_fetcher", return_value=fetcher), patch(
        "reana_server.rest.launch.validate_workflow_name"
    ) as validate_name_mock, patch(
        "reana_server.rest.launch.stage_validation_snapshot",
        side_effect=_StopAfterNaming,
    ):
        client.post(
            url_for("launch.launch"),
            headers=auth_headers(user0),
            json={"url": "https://example.org/workflow.zip"},
        )

    workflow_name = validate_name_mock.call_args.args[0]
    assert len(workflow_name) == 255
    assert workflow_name.startswith("repository-folder-")
    assert workflow_name != generated_name[:255]


def test_launch_validates_definition_before_seeding_inputs(
    app,
    user0,
    auth_headers,
    sample_serial_workflow_in_db,
    monkeypatch,
    tmp_path,
):
    """Launch validates definitions only, then seeds declared datasets."""
    monkeypatch.setattr(
        "reana_server.rest.launch.uuid.uuid4",
        lambda: sample_serial_workflow_in_db.id_,
    )
    monkeypatch.setattr(
        "reana_server.rest.launch.build_workspace_path",
        lambda *_args: sample_serial_workflow_in_db.workspace_path,
    )
    source = tmp_path / "launch-source"
    (source / "code").mkdir(parents=True)
    (source / "data").mkdir()
    (source / "code" / "helper.py").write_text("print('helper')")
    (source / "data" / "input.csv").write_text("dataset")
    (source / "undeclared.txt").write_text("must not enter workspace")
    (source / "reana.yaml").write_text(
        "inputs:\n"
        "  files: [data/input.csv]\n"
        "  parameters: {}\n"
        "workflow:\n"
        "  type: serial\n"
        "  files: [code/helper.py]\n"
        "  specification:\n"
        "    steps:\n"
        "      - name: step1\n"
        "        environment: docker.io/library/busybox:1.36\n"
        "        commands: ['true']\n"
    )
    fetcher = Mock()
    fetcher.workflow_spec_path.return_value = str(source / "reana.yaml")
    fetcher.generate_workflow_name.return_value = "launched"
    rwc_client = Mock()
    rwc_client.api.create_workflow.return_value.result.return_value = (
        {
            "workflow_id": str(sample_serial_workflow_in_db.id_),
            "workflow_name": sample_serial_workflow_in_db.name,
        },
        Mock(status_code=201),
    )
    shutil.rmtree(sample_serial_workflow_in_db.workspace_path)

    from reana_server.validation import load_and_validate_spec

    validated_members = set()

    def record_validation_snapshot(directory):
        for root, _directories, files in os.walk(directory):
            for filename in files:
                validated_members.add(
                    os.path.relpath(os.path.join(root, filename), directory)
                )
        return load_and_validate_spec(directory)

    with _configured_workspace_umask(), app.test_client() as client, patch(
        "reana_server.rest.launch.get_fetched_workflows_dir",
        return_value=str(source),
    ), patch("reana_server.rest.launch.get_fetcher", return_value=fetcher), patch(
        "reana_server.rest.launch.load_and_validate_spec",
        side_effect=record_validation_snapshot,
    ), patch(
        "reana_server.rest.launch.current_rwc_api_client", rwc_client
    ), patch(
        "reana_server.rest.launch.prevent_disk_quota_excess"
    ), patch(
        "reana_server.rest.launch.store_workflow_disk_quota"
    ), patch(
        "reana_server.rest.launch.update_users_disk_quota"
    ), patch(
        "reana_server.rest.launch.publish_workflow_submission"
    ):
        response = client.post(
            url_for("launch.launch"),
            headers=auth_headers(user0),
            json={"url": "https://example.org/workflow.zip"},
        )

    assert response.status_code == 200
    assert validated_members == {"reana.yaml", "code/helper.py"}
    workspace = sample_serial_workflow_in_db.workspace_path
    assert os.path.isfile(os.path.join(workspace, "reana.yaml"))
    assert os.path.isfile(os.path.join(workspace, "code", "helper.py"))
    assert os.path.isfile(os.path.join(workspace, "data", "input.csv"))
    assert not os.path.exists(os.path.join(workspace, "undeclared.txt"))
    expected_directory_mode = 0o777 & ~REANA_WORKFLOW_UMASK
    expected_file_mode = 0o666 & ~REANA_WORKFLOW_UMASK
    assert stat.S_IMODE(os.stat(os.path.join(workspace, "code")).st_mode) == (
        expected_directory_mode
    )
    assert (
        stat.S_IMODE(os.stat(os.path.join(workspace, "code", "helper.py")).st_mode)
        == expected_file_mode
    )
    create_call = rwc_client.api.create_workflow.call_args
    assert create_call.kwargs["workflow"]["workflow_id"] == str(
        sample_serial_workflow_in_db.id_
    )
    assert set(create_call.kwargs["_request_options"]) == {"connect_timeout", "timeout"}


def test_validation_and_start_endpoints_use_slow_rate_limit(app):
    """Validation, creation, and start carry the slow rate limit.

    These endpoints can spawn a sandboxed validation Job per call, so they must
    be throttled like ``launch`` rather than falling under the fast global
    authenticated-user limit.
    """
    from flask import request
    from reana_server.config import REANA_RATELIMIT_SLOW
    from reana_server.factory import _set_rate_limit

    for endpoint in (
        "workflows.validate_workflow_specification",
        "workflows.create_workflow",
        "workflows.start_workflow",
        "workflows.restart_workflow",
    ):
        values = (
            {"workflow_id_or_name": "test"}
            if endpoint in ("workflows.start_workflow", "workflows.restart_workflow")
            else {}
        )
        with app.test_request_context(url_for(endpoint, **values), method="POST"):
            assert request.endpoint == endpoint
            assert _set_rate_limit() == REANA_RATELIMIT_SLOW

    status_url = url_for("workflows.set_workflow_status", workflow_id_or_name="test")
    for status in ("start", "stop", "deleted"):
        with app.test_request_context(
            status_url, method="PUT", query_string={"status": status}
        ):
            assert _set_rate_limit() == app.config["RATELIMIT_GUEST_USER"]


def test_validate_workflow_specification_environment_check(
    app, user0, auth_headers, monkeypatch, tmp_path
):
    """The ``environments`` flag drives the optional image check wiring.

    Offline tag checks run only when requested and the endpoint returns image
    and effective runtime-identity records for an optional local ``--pull``.
    """
    monkeypatch.setattr("reana_server.rest.workflows.SHARED_VOLUME_PATH", str(tmp_path))
    finding = {"code": "image_tag", "message": "boom", "path": "img:1"}
    with app.test_client() as client:
        with patch(
            "reana_server.rest.workflows.iter_environment_tag_warnings",
            return_value=iter(
                [{"code": "image_tag", "message": "boom", "image": "img:1"}]
            ),
        ) as env_mock:
            # Without the flag the check is not run and no image data is added.
            res = client.post(
                url_for("workflows.validate_workflow_specification"),
                headers=auth_headers(user0),
                data=_serial_bundle_with_uid_override(),
                content_type="multipart/form-data",
            )
            assert res.status_code == 200
            env_mock.assert_not_called()
            assert "images" not in res.json
            assert "environments" not in res.json
            assert "reana_specification" not in res.json

            # --environments returns offline findings and image identities.
            res = client.post(
                url_for("workflows.validate_workflow_specification"),
                headers=auth_headers(user0),
                query_string={
                    "environments": "true",
                },
                data=_serial_bundle_with_uid_override(),
                content_type="multipart/form-data",
            )
            assert res.status_code == 200
            env_mock.assert_called_once()
            assert finding in res.json["warnings"]
            assert res.json["environments"] == [
                {
                    "image": "docker.io/library/busybox:1.36",
                    "runtime_uid": int(WORKFLOW_RUNTIME_USER_UID),
                    "runtime_gid": int(WORKFLOW_RUNTIME_USER_GID),
                },
                {
                    "image": "docker.io/library/busybox:1.36",
                    "runtime_uid": 2000,
                    "runtime_gid": int(WORKFLOW_RUNTIME_USER_GID),
                },
            ]
            assert "images" not in res.json
            assert "runtime_uid" not in res.json
            assert "runtime_gid" not in res.json
            assert "reana_specification" not in res.json


def test_environment_response_uses_one_bounded_lazy_budget():
    """High-cardinality environments cannot create an oversized response."""
    from reana_server.rest.workflows import _add_bounded_environments

    yielded = 0

    def environments(*_args):
        nonlocal yielded
        for index in range(100_000):
            yielded += 1
            yield {
                "image": "registry.example/image-{}:latest".format(index),
                "runtime_uid": 1000,
                "runtime_gid": 1000,
            }

    report = {"valid": True, "errors": [], "warnings": []}
    with patch("reana_server.rest.workflows.iter_image_environments", environments):
        _add_bounded_environments(report, {"workflow": {"type": "serial"}})

    assert yielded == 101
    assert len(report["environments"]) == 99
    assert report["warnings"] == [
        {
            "code": "report_truncated",
            "message": "Additional validation findings were omitted.",
            "path": "",
        }
    ]
    assert report["environments_truncated"] is True
    assert len(json.dumps(report).encode()) < 16 * 1024 * 1024


def test_environment_response_skips_only_overlong_image_identity():
    """An overlong image does not suppress later identities or tag findings."""
    from reana_server.rest.workflows import _add_bounded_environments

    report = {"valid": True, "errors": [], "warnings": []}
    environments = [
        {"image": "safe-before:latest", "runtime_uid": 1000, "runtime_gid": 1000},
        {
            "image": "registry.example/" + "x" * 600,
            "runtime_uid": 1000,
            "runtime_gid": 1000,
        },
        {"image": "safe-after:latest", "runtime_uid": 1000, "runtime_gid": 1000},
    ]
    with patch(
        "reana_server.rest.workflows.iter_image_environments",
        return_value=iter(environments),
    ), patch(
        "reana_server.rest.workflows.iter_environment_tag_warnings",
        return_value=iter(
            [
                {
                    "code": "latest",
                    "message": "safe tag warning",
                    "image": "safe-after:latest",
                }
            ]
        ),
    ):
        _add_bounded_environments(report, {"workflow": {"type": "serial"}})

    assert [item["image"] for item in report["environments"]] == [
        "safe-before:latest",
        "safe-after:latest",
    ]
    assert report["environments_truncated"] is True
    assert {warning["code"] for warning in report["warnings"]} == {
        "environment_identity_omitted",
        "latest",
        "report_truncated",
    }


def test_environment_budget_preserves_existing_validation_warnings():
    """Truncation drops lower-priority environments before prior warnings."""
    from reana_server.rest.workflows import _add_bounded_environments

    original_warnings = [
        {"code": "validation", "message": str(index), "path": ""} for index in range(99)
    ]
    report = {"valid": True, "errors": [], "warnings": list(original_warnings)}
    environments = iter(
        [
            {"image": "image:1", "runtime_uid": 1000, "runtime_gid": 1000},
            {"image": "image:2", "runtime_uid": 1000, "runtime_gid": 1000},
        ]
    )
    with patch(
        "reana_server.rest.workflows.iter_image_environments",
        return_value=environments,
    ):
        _add_bounded_environments(report, {"workflow": {"type": "serial"}})

    assert report["warnings"][:-1] == original_warnings
    assert report["warnings"][-1]["code"] == "report_truncated"
    assert report["environments"] == []
    assert report["environments_truncated"] is True


def test_environment_marker_eviction_sets_truncated_flag():
    """Reserving the marker reports an environment evicted at the boundary."""
    from reana_server.rest.workflows import _add_bounded_environments

    original_warnings = [
        {"code": "validation", "message": str(index), "path": ""} for index in range(99)
    ]
    report = {"valid": True, "errors": [], "warnings": list(original_warnings)}
    environment = {
        "image": "registry.example/image:latest",
        "runtime_uid": 1000,
        "runtime_gid": 1000,
    }
    with patch(
        "reana_server.rest.workflows.iter_image_environments",
        return_value=iter([environment]),
    ):
        _add_bounded_environments(report, {"workflow": {"type": "serial"}})

    assert report["warnings"][:-1] == original_warnings
    assert report["warnings"][-1]["code"] == "report_truncated"
    assert report["environments"] == []
    assert report["environments_truncated"] is True


def test_validate_workflow_specification_internal_error_returns_500(
    app, user0, auth_headers, monkeypatch, tmp_path
):
    """A sandbox internal/infra failure surfaces as 500, not 200 valid:false.

    When the sandbox validator exits with the internal-error code (or reports an
    ``internal``-coded error) ``validate_spec_bundle`` raises
    ``SpecValidationServiceError``. The endpoint must map that to a 500 service
    error -- never to a 200 ``valid:false`` report that a client would render as
    "X is not a valid REANA specification".
    """
    monkeypatch.setattr("reana_server.rest.workflows.SHARED_VOLUME_PATH", str(tmp_path))
    with app.test_client() as client:
        with patch(
            "reana_server.rest.workflows.validate_spec_bundle",
            side_effect=SpecValidationServiceError("internal validation error"),
        ):
            res = client.post(
                url_for("workflows.validate_workflow_specification"),
                headers=auth_headers(user0),
                data=_serial_bundle(),
                content_type="multipart/form-data",
            )
    assert res.status_code == 500
    # Reported as a service failure, not an invalid specification.
    assert res.json.get("valid") is not False
    assert res.json["message"] == "An internal server error occurred."
    assert "internal validation error" not in res.get_data(as_text=True)


def test_validate_workflow_specification_controller_unreachable_returns_500(
    app, user0, auth_headers, monkeypatch, tmp_path
):
    """A controller outage during validation surfaces as 500, not a 400.

    Controller-unreachable / non-OK controller responses raise
    ``SpecValidationServiceError`` from ``_call_rwc_validate``; the endpoint must
    treat that server-side outage as a 500, not a 400 client error.
    """
    monkeypatch.setattr("reana_server.rest.workflows.SHARED_VOLUME_PATH", str(tmp_path))
    with app.test_client() as client:
        with patch(
            "reana_server.rest.workflows.validate_spec_bundle",
            side_effect=SpecValidationServiceError(
                "Could not reach the workflow specification validation service."
            ),
        ):
            res = client.post(
                url_for("workflows.validate_workflow_specification"),
                headers=auth_headers(user0),
                data=_serial_bundle(),
                content_type="multipart/form-data",
            )
    assert res.status_code == 500
    assert res.json["message"] == "An internal server error occurred."
    assert "Could not reach" not in res.get_data(as_text=True)


def test_validate_workflow_specification_unexpected_error_is_opaque(
    app, user0, auth_headers, monkeypatch, tmp_path
):
    """Unexpected validation exceptions are logged but not returned verbatim."""
    monkeypatch.setattr("reana_server.rest.workflows.SHARED_VOLUME_PATH", str(tmp_path))
    with app.test_client() as client, patch(
        "reana_server.rest.workflows.validate_spec_bundle",
        side_effect=RuntimeError("/private/cluster/path"),
    ):
        res = client.post(
            url_for("workflows.validate_workflow_specification"),
            headers=auth_headers(user0),
            data=_serial_bundle(),
            content_type="multipart/form-data",
        )

    assert res.status_code == 500
    assert res.json["message"] == "An internal server error occurred."
    assert "/private/cluster/path" not in res.get_data(as_text=True)


def test_validate_workflow_specification_invalid_spec_returns_200(
    app, user0, auth_headers, monkeypatch, tmp_path
):
    """A genuinely invalid specification stays a 200 ``valid:false`` report.

    Only *service* failures are 500; a spec that loads but fails policy (or fails
    to load) is a normal validation outcome returned with HTTP 200 so the client
    can render the structured errors.
    """
    monkeypatch.setattr("reana_server.rest.workflows.SHARED_VOLUME_PATH", str(tmp_path))
    invalid_report = {
        "valid": False,
        "reana_specification": None,
        "errors": [{"code": "load", "message": "bad spec", "path": ""}],
        "warnings": [],
    }
    with app.test_client() as client:
        with patch(
            "reana_server.rest.workflows.validate_spec_bundle",
            return_value=invalid_report,
        ):
            res = client.post(
                url_for("workflows.validate_workflow_specification"),
                headers=auth_headers(user0),
                data=_serial_bundle(),
                content_type="multipart/form-data",
            )
    assert res.status_code == 200
    assert res.json["valid"] is False
    assert res.json["errors"][0]["code"] == "load"
    assert "reana_specification" not in res.json


def test_validate_does_not_echo_large_expanded_specification(
    app, user0, auth_headers, monkeypatch, tmp_path
):
    """An expanded spec above the Go response cap remains an internal artifact."""
    monkeypatch.setattr("reana_server.rest.workflows.SHARED_VOLUME_PATH", str(tmp_path))
    report = {
        "valid": True,
        "reana_specification": {"padding": "x" * (17 * 1024 * 1024)},
        "errors": [],
        "warnings": [],
    }
    with app.test_client() as client:
        with patch(
            "reana_server.rest.workflows.validate_spec_bundle", return_value=report
        ):
            res = client.post(
                url_for("workflows.validate_workflow_specification"),
                headers=auth_headers(user0),
                data=_serial_bundle(),
                content_type="multipart/form-data",
            )

    assert res.status_code == 200
    assert "reana_specification" not in res.json
    assert len(res.data) < 16 * 1024 * 1024


@pytest.mark.parametrize(
    "spec",
    [
        "workflow: [unterminated\n",
        "- workflow\n- is\n- a\n- list\n",
        "just-a-scalar\n",
        "workflow: []\n",
        "workflow: not-a-mapping\n",
    ],
)
def test_validate_malformed_or_non_mapping_yaml_returns_load_report(
    app, user0, auth_headers, monkeypatch, tmp_path, spec
):
    """Malformed/non-mapping YAML is an invalid spec, not an HTTP 500."""
    monkeypatch.setattr("reana_server.rest.workflows.SHARED_VOLUME_PATH", str(tmp_path))
    with app.test_client() as client:
        res = client.post(
            url_for("workflows.validate_workflow_specification"),
            headers=auth_headers(user0),
            data=_bundle_with_spec(spec),
            content_type="multipart/form-data",
        )

    assert res.status_code == 200
    assert res.json["valid"] is False
    assert res.json["errors"][0]["code"] == "load"


@pytest.mark.parametrize(
    "spec",
    [
        "workflow: [unterminated\n",
        "[workflow, is, a, list]\n",
        "workflow: []\n",
    ],
)
def test_create_malformed_or_non_mapping_yaml_returns_400(
    app, user0, auth_headers, monkeypatch, tmp_path, spec
):
    """Create rejects malformed/non-mapping YAML without calling controller."""
    monkeypatch.setattr("reana_server.rest.workflows.SHARED_VOLUME_PATH", str(tmp_path))
    rwc_client = Mock()
    with app.test_client() as client:
        with patch("reana_server.rest.workflows.current_rwc_api_client", rwc_client):
            res = client.post(
                url_for("workflows.create_workflow"),
                headers=auth_headers(user0),
                query_string={
                    "workflow_name": "invalid-spec",
                },
                data=_bundle_with_spec(spec),
                content_type="multipart/form-data",
            )

    assert res.status_code == 400
    rwc_client.api.create_workflow.assert_not_called()


def _post_chunked_multipart(client, path, headers, parts):
    """POST a multipart body with NO ``Content-Length`` (a chunked upload).

    Mirrors ``_serial_bundle()`` but forces a chunked transfer (no
    ``Content-Length``, ``wsgi.input_terminated``) so the up-front
    ``_validate_spec_bundle_request_size`` check is bypassed and only the
    per-view request-level cap (``request.max_content_length``) can reject the
    body -- the exact threat the cap defends against.

    :param parts: mapping of form-field name -> raw ``bytes`` payload.
    """
    boundary = "REANABUNDLEBOUNDARY"
    body = b""
    for name, data in parts.items():
        body += (
            ("--%s\r\n" % boundary).encode()
            + (
                'Content-Disposition: form-data; name="%s"; filename="%s"\r\n'
                % (name, name)
            ).encode()
            + b"Content-Type: application/octet-stream\r\n\r\n"
            + data
            + b"\r\n"
        )
    body += ("--%s--\r\n" % boundary).encode()
    builder = EnvironBuilder(
        path=path,
        method="POST",
        headers=headers,
        content_type="multipart/form-data; boundary=%s" % boundary,
        input_stream=BytesIO(body),
    )
    environ = builder.get_environ()
    # Drop Content-Length and mark the input as terminated so Werkzeug reads it
    # as a chunked stream (no length known up front).
    environ.pop("CONTENT_LENGTH", None)
    environ["wsgi.input_terminated"] = True
    environ["HTTP_TRANSFER_ENCODING"] = "chunked"
    return client.open(environ_overrides=environ)


def test_validate_workflow_specification_in_limit_bundle(
    app, user0, auth_headers, monkeypatch, tmp_path
):
    """Regression: a normal in-limit serial bundle still validates (200)."""
    monkeypatch.setattr("reana_server.rest.workflows.SHARED_VOLUME_PATH", str(tmp_path))
    with app.test_client() as client:
        res = client.post(
            url_for("workflows.validate_workflow_specification"),
            headers=auth_headers(user0),
            data=_serial_bundle(),
            content_type="multipart/form-data",
        )
        assert res.status_code == 200
        # Staging is cleaned up; nothing lingers under the shared volume.
        staging = os.path.join(str(tmp_path), "validation-tmp")
        assert not os.path.isdir(staging) or not os.listdir(staging)


def test_validate_http_cap_includes_zip_and_multipart_overhead(
    app, user0, auth_headers, monkeypatch, tmp_path
):
    """An extracted-content-limit bundle is not rejected for framing bytes."""
    from reana_server.rest import workflows as workflow_views

    extracted_bytes = len(SERIAL_REANA_YAML.encode())
    bundle = _serial_bundle()
    assert bundle["bundle"][0].getbuffer().nbytes > extracted_bytes
    monkeypatch.setattr("reana_server.rest.workflows.SHARED_VOLUME_PATH", str(tmp_path))
    # This compatibility-only attribute makes the test fail against the old
    # implementation, which reused the extracted-byte cap for HTTP framing.
    monkeypatch.setattr(
        workflow_views,
        "REANA_SPEC_BUNDLE_MAX_BYTES",
        extracted_bytes,
        raising=False,
    )
    monkeypatch.setattr(
        "reana_server.specification_bundles.REANA_SPEC_BUNDLE_MAX_BYTES",
        extracted_bytes,
    )
    monkeypatch.setattr(
        "reana_server.rest.workflows.REANA_SPEC_BUNDLE_MAX_REQUEST_BYTES",
        extracted_bytes + 2048,
    )
    with app.test_client() as client:
        res = client.post(
            url_for("workflows.validate_workflow_specification"),
            headers=auth_headers(user0),
            data=bundle,
            content_type="multipart/form-data",
        )
    assert res.status_code == 200


def test_validate_workflow_specification_chunked_over_cap_returns_413(
    app, user0, auth_headers, monkeypatch, tmp_path
):
    """A chunked over-cap bundle upload is rejected mid-parse with 413.

    A chunked upload carries no ``Content-Length``, so the up-front size check is
    bypassed. The per-view ``request.max_content_length`` cap must still abort
    multipart parsing before ``request.files`` is materialised, so nothing is
    staged under ``SHARED_VOLUME_PATH/validation-tmp/``. The cap is lowered so the
    test body stays tiny.
    """
    monkeypatch.setattr("reana_server.rest.workflows.SHARED_VOLUME_PATH", str(tmp_path))
    monkeypatch.setattr(
        "reana_server.rest.workflows.REANA_SPEC_BUNDLE_MAX_REQUEST_BYTES", 100
    )
    with app.test_client() as client:
        with patch(
            "reana_server.rest.workflows._stage_validation_bundle"
        ) as stage_mock:
            res = _post_chunked_multipart(
                client,
                url_for("workflows.validate_workflow_specification"),
                auth_headers(user0),
                {"bundle": b"X" * 500},
            )
    assert res.status_code == 413
    # Parsing aborted before request.files was read, so staging never ran.
    stage_mock.assert_not_called()
    staging = os.path.join(str(tmp_path), "validation-tmp")
    assert not os.path.isdir(staging) or not os.listdir(staging)


@pytest.mark.parametrize(
    ("endpoint", "query"),
    [
        ("workflows.validate_workflow_specification", {}),
        ("workflows.create_workflow", {"workflow_name": "oversized-spec"}),
    ],
)
def test_spec_bundle_content_length_over_cap_returns_413(
    app, user0, auth_headers, monkeypatch, endpoint, query
):
    """Known-length oversized bundles consistently return HTTP 413."""
    monkeypatch.setattr(
        "reana_server.rest.workflows.REANA_SPEC_BUNDLE_MAX_REQUEST_BYTES", 100
    )
    with app.test_client() as client:
        with patch(
            "reana_server.rest.workflows._stage_validation_bundle"
        ) as stage_mock:
            res = client.post(
                url_for(endpoint),
                headers=auth_headers(user0),
                query_string=query,
                data=_serial_bundle(),
                content_type="multipart/form-data",
            )
    assert res.status_code == 413
    assert "maximum is 100 bytes" in res.json["message"]
    stage_mock.assert_not_called()


def _post_chunked_json(client, path, headers, body):
    """POST a JSON body with NO ``Content-Length`` (a chunked upload).

    Returns the response together with the input stream, so a test can check how
    much of the body the server consumed before giving up.
    """
    stream = BytesIO(body)
    builder = EnvironBuilder(
        path=path,
        method="POST",
        headers=headers,
        content_type="application/json",
        input_stream=stream,
    )
    environ = builder.get_environ()
    environ.pop("CONTENT_LENGTH", None)
    environ["wsgi.input_terminated"] = True
    environ["HTTP_TRANSFER_ENCODING"] = "chunked"
    return client.open(environ_overrides=environ), stream


def test_create_workflow_json_content_length_over_cap_returns_413(
    app, user0, auth_headers, monkeypatch
):
    """A known-length oversized JSON body is rejected before it is parsed.

    The body is deliberately not valid JSON: had it been parsed first, the
    response would be 400 rather than 413.
    """
    monkeypatch.setattr(
        "reana_server.rest.workflows.REANA_WORKFLOW_CREATE_JSON_MAX_REQUEST_BYTES",
        100,
    )
    with app.test_client() as client, patch(
        "reana_server.rest.workflows._get_reana_yaml_from_gitlab"
    ) as gitlab_mock:
        res = client.post(
            url_for("workflows.create_workflow"),
            headers=auth_headers(user0),
            data=b'{"object_kind": "' + b"A" * 500,
            content_type="application/json",
        )
    assert res.status_code == 413
    assert "maximum is 100 bytes" in res.json["message"]
    gitlab_mock.assert_not_called()


@pytest.mark.parametrize(
    "body",
    [
        b'{"object_kind": "' + b"A" * 100_000,
        # Truncating this at the limit would leave a valid GitLab webhook.
        b'{"object_kind": "push"}' + b" " * 100_000,
    ],
    ids=["oversized-document", "valid-webhook-padded-with-whitespace"],
)
def test_create_workflow_json_chunked_over_cap_returns_413(
    app, user0, auth_headers, monkeypatch, body
):
    """A chunked oversized JSON body is stopped while it is being read.

    A chunked body has no ``Content-Length`` to check up front, so only the
    request-level limit can stop it. The server must give up long before the
    whole body has been consumed, and must not accept the truncated remainder.
    """
    monkeypatch.setattr(
        "reana_server.rest.workflows.REANA_WORKFLOW_CREATE_JSON_MAX_REQUEST_BYTES",
        100,
    )
    with app.test_client() as client, patch(
        "reana_server.rest.workflows._get_reana_yaml_from_gitlab"
    ) as gitlab_mock:
        res, stream = _post_chunked_json(
            client, url_for("workflows.create_workflow"), auth_headers(user0), body
        )
    assert res.status_code == 413
    assert "maximum is 100 bytes" in res.json["message"]
    gitlab_mock.assert_not_called()
    assert stream.tell() < len(body)


@pytest.mark.parametrize("chunked", [False, True], ids=["content-length", "chunked"])
@pytest.mark.parametrize(
    ("cap_delta", "expected_status"),
    [
        (0, 400),  # exactly at the cap: still parsed, then the legacy guidance
        (-1, 413),  # one byte over the cap
    ],
)
def test_create_workflow_json_cap_boundary(
    app, user0, auth_headers, monkeypatch, chunked, cap_delta, expected_status
):
    """The limit is inclusive: a body of exactly the cap size is accepted."""
    body = json.dumps({"version": "0.3.0", "padding": "A" * 50}).encode()
    monkeypatch.setattr(
        "reana_server.rest.workflows.REANA_WORKFLOW_CREATE_JSON_MAX_REQUEST_BYTES",
        len(body) + cap_delta,
    )
    with app.test_client() as client:
        if chunked:
            res, _stream = _post_chunked_json(
                client, url_for("workflows.create_workflow"), auth_headers(user0), body
            )
        else:
            res = client.post(
                url_for("workflows.create_workflow"),
                headers=auth_headers(user0),
                query_string={"workflow_name": "boundary"},
                data=body,
                content_type="application/json",
            )
    assert res.status_code == expected_status
    if expected_status == 400:
        assert "reana_specification" in res.json["message"]


def test_create_workflow_json_cap_does_not_apply_to_bundle_uploads(
    app, user0, auth_headers, monkeypatch
):
    """Lowering the JSON limit must not reject multipart bundle uploads."""
    monkeypatch.setattr(
        "reana_server.rest.workflows.REANA_WORKFLOW_CREATE_JSON_MAX_REQUEST_BYTES",
        10,
    )
    with app.test_client() as client, patch(
        "reana_server.rest.workflows._stage_validation_bundle",
        side_effect=REANAValidationError("staged"),
    ) as stage_mock:
        res = client.post(
            url_for("workflows.create_workflow"),
            headers=auth_headers(user0),
            query_string={"workflow_name": "bundle-upload"},
            data=_serial_bundle(),
            content_type="multipart/form-data",
        )
    assert res.status_code == 400
    assert res.json["message"] == "staged"
    stage_mock.assert_called_once()


def test_start_workflow_validates_specification(
    app, session, user0, sample_serial_workflow_in_db, auth_headers
):
    """Start re-validates the (authoritative) workspace, not the stored spec.

    The workspace is the source of truth and is mutable, so an invalid spec in
    the workspace must block the start even when the stored (DB) specification is
    still valid. A serial spec with a path-traversal input fails the in-process
    validator deterministically.
    """
    workflow = sample_serial_workflow_in_db
    workflow.status = RunStatus.created
    workflow.name = "test"
    session.add(workflow)
    session.commit()

    invalid_spec = (
        "workflow:\n"
        "  type: serial\n"
        "  specification:\n"
        "    steps:\n"
        "      - name: step1\n"
        "        environment: 'docker.io/library/busybox:1.36'\n"
        "        commands:\n"
        "          - echo hello\n"
        "inputs:\n"
        "  files:\n"
        "    - ../escape.txt\n"
    )
    with open(os.path.join(workflow.workspace_path, "reana.yaml"), "w") as f:
        f.write(invalid_spec)

    with app.test_client() as client:
        res = client.post(
            url_for(
                "workflows.start_workflow",
                workflow_id_or_name=str(workflow.id_),
            ),
            headers={**auth_headers(user0), "Content-Type": "application/json"},
            data=json.dumps({}),
        )
        assert res.status_code == 400


def test_start_workflow_unexpected_error_is_opaque(
    app, session, user0, sample_serial_workflow_in_db, auth_headers
):
    """Unexpected start-time validation failures do not disclose internals."""
    workflow = sample_serial_workflow_in_db
    workflow.status = RunStatus.created
    workflow.name = "test"
    session.add(workflow)
    session.commit()
    with open(os.path.join(workflow.workspace_path, "reana.yaml"), "w") as f:
        f.write(SERIAL_REANA_YAML)

    with app.test_client() as client, patch(
        "reana_server.rest.workflows.load_and_validate_spec",
        side_effect=RuntimeError("private Kubernetes API detail"),
    ):
        res = client.post(
            url_for("workflows.start_workflow", workflow_id_or_name="test"),
            headers={**auth_headers(user0), "Content-Type": "application/json"},
            data=json.dumps({}),
        )

    assert res.status_code == 500
    assert res.json["message"] == "An internal server error occurred."
    assert "private Kubernetes API detail" not in res.get_data(as_text=True)


def test_start_workflow_succeeds_with_valid_workspace(
    app, session, user0, sample_serial_workflow_in_db, auth_headers
):
    """A valid workspace passes the binding gate and the workflow is queued."""
    workflow = sample_serial_workflow_in_db
    workflow.status = RunStatus.created
    workflow.name = "test"
    session.add(workflow)
    session.commit()

    with open(os.path.join(workflow.workspace_path, "reana.yaml"), "w") as f:
        f.write(SERIAL_REANA_YAML)

    with app.test_client() as client:
        with patch("reana_server.rest.workflows.publish_workflow_submission"):
            res = client.post(
                url_for(
                    "workflows.start_workflow",
                    workflow_id_or_name=str(workflow.id_),
                ),
                headers={**auth_headers(user0), "Content-Type": "application/json"},
                data=json.dumps({}),
            )
    assert res.status_code == 200
    assert res.json["status"] == RunStatus.queued.name


def test_start_workflow_falls_back_to_stored_spec_without_workspace_reana_yaml(
    app, session, user0, sample_serial_workflow_in_db, auth_headers
):
    """A workspace with no reana.yaml falls back to the stored spec (SNDBX-02).

    Launched workflows have their reana.yaml stripped by ``filter_input_files``
    and legacy (pre-seeding) workflows never had one. The binding gate must not
    hard-fail those: it validates the stored authoritative specification
    in-process instead of trying to re-load a non-existent workspace reana.yaml.
    """
    workflow = sample_serial_workflow_in_db
    workflow.status = RunStatus.created
    workflow.name = "test"
    # A known-valid stored specification (the workspace deliberately has none).
    workflow.reana_specification = yaml.safe_load(SERIAL_REANA_YAML)
    session.add(workflow)
    session.commit()

    # Ensure the workspace exists but carries no reana.yaml/reana.yml.
    os.makedirs(workflow.workspace_path, exist_ok=True)
    for name in ("reana.yaml", "reana.yml"):
        spec_path = os.path.join(workflow.workspace_path, name)
        if os.path.exists(spec_path):
            os.remove(spec_path)

    with app.test_client() as client:
        with patch("reana_server.rest.workflows.publish_workflow_submission"):
            res = client.post(
                url_for(
                    "workflows.start_workflow",
                    workflow_id_or_name=str(workflow.id_),
                ),
                headers={**auth_headers(user0), "Content-Type": "application/json"},
                data=json.dumps({}),
            )
    assert res.status_code == 200
    assert res.json["status"] == RunStatus.queued.name


def test_start_missing_workflow_returns_not_found(app, user0, auth_headers):
    """Starting an unknown or inaccessible workflow returns HTTP 404."""
    with app.test_client() as client:
        res = client.post(
            url_for(
                "workflows.start_workflow",
                workflow_id_or_name="workflow-that-does-not-exist",
            ),
            headers={**auth_headers(user0), "Content-Type": "application/json"},
            data=json.dumps({}),
        )

    assert res.status_code == 404
    assert "does not exist" in res.json["message"]


def test_missing_workspace_disk_usage_returns_not_found(
    app, user0, auth_headers, sample_serial_workflow_in_db
):
    """A deleted workspace is an expected missing resource, not a server error."""
    with patch.object(
        Workflow,
        "get_workspace_disk_usage",
        side_effect=REANAMissingWorkspaceError("Directory does not exist."),
    ):
        with app.test_client() as client:
            res = client.get(
                url_for(
                    "workflows.get_workflow_disk_usage",
                    workflow_id_or_name=str(sample_serial_workflow_in_db.id_),
                ),
                headers=auth_headers(user0),
            )

    assert res.status_code == 404
    assert res.json["message"] == "Directory does not exist."


def test_restart_workflow_validates_specification(
    app, session, user0, sample_serial_workflow_in_db, auth_headers
):
    """A released client's replacement restart gets actionable upgrade guidance."""
    with app.test_client() as client:
        sample_serial_workflow_in_db.status = RunStatus.finished
        sample_serial_workflow_in_db.name = "test"
        session.add(sample_serial_workflow_in_db)
        session.commit()

        workflow_specification = copy.deepcopy(
            sample_serial_workflow_in_db.reana_specification
        )
        workflow_specification["workflow"]["type"] = "unknown"
        body = {
            "reana_specification": workflow_specification,
            "restart": True,
        }
        res = client.post(
            url_for("workflows.start_workflow", workflow_id_or_name="test"),
            headers={**auth_headers(user0), "Content-Type": "application/json"},
            data=json.dumps(body),
        )
        assert res.status_code == 400
        assert "reana_specification" in res.json["message"]
        assert "upgrade REANA client" in res.json["message"]
        assert "/api/workflows/{id}/restart" in res.json["message"]


def test_atomic_restart_posts_replacement_and_parameters_together(
    app, session, user0, sample_serial_workflow_in_db, auth_headers
):
    """The multipart operation validates, promotes and submits one replacement."""
    workflow = sample_serial_workflow_in_db
    workflow.status = RunStatus.finished
    workflow.name = "test"
    session.add(workflow)
    session.commit()
    canonical_path = os.path.join(workflow.workspace_path, "reana.yaml")
    with open(canonical_path, "w") as stream:
        stream.write(SERIAL_REANA_YAML)
    replacement = SERIAL_REANA_YAML.replace("echo hello", "echo replacement")

    with app.test_client() as client, patch(
        "reana_server.rest.workflows.publish_workflow_submission"
    ) as publish_mock, patch(
        "reana_server.rest.workflows._recalculate_shared_workspace_quota"
    ):
        res = client.post(
            url_for("workflows.restart_workflow", workflow_id_or_name="test"),
            headers=auth_headers(user0),
            data={
                "replacement": (BytesIO(replacement.encode()), "replacement.yaml"),
                "parameters": json.dumps(
                    {
                        "input_parameters": {},
                        "operational_options": {"CACHE": "off"},
                    }
                ),
            },
        )

    assert res.status_code == 200
    assert publish_mock.call_args.args[2] == {
        "restart": True,
        "input_parameters": {},
        "operational_options": {"CACHE": "off"},
    }
    with open(canonical_path) as stream:
        assert stream.read() == replacement


def test_atomic_restart_failure_restores_canonical_specification(
    app, session, user0, sample_serial_workflow_in_db, auth_headers
):
    """A submission failure restores the previous bytes before releasing the lock."""
    workflow = sample_serial_workflow_in_db
    workflow.status = RunStatus.finished
    workflow.name = "test"
    workflow.reana_specification = copy.deepcopy(workflow.reana_specification)
    workflow.reana_specification["workspace"] = {"retention_days": {"**/*.txt": 1}}
    session.add(workflow)
    session.commit()
    workflow.set_workspace_retention_rules(
        [
            {"workspace_files": "active.txt", "retention_days": 1},
            {"workspace_files": "inactive.txt", "retention_days": 2},
            {"workspace_files": "applied.txt", "retention_days": 3},
        ]
    )
    original_rules = sorted(
        workflow.retention_rules, key=lambda rule: rule.workspace_files
    )
    original_rules[0].status = WorkspaceRetentionRuleStatus.active
    original_rules[1].status = WorkspaceRetentionRuleStatus.applied
    original_rules[2].status = WorkspaceRetentionRuleStatus.inactive
    session.commit()
    expected_original_states = {
        rule.id_: rule.status for rule in workflow.retention_rules
    }
    canonical_path = os.path.join(workflow.workspace_path, "reana.yaml")
    original = b"# original bytes\n" + SERIAL_REANA_YAML.encode()
    with open(canonical_path, "wb") as stream:
        stream.write(original)
    replacement = (
        SERIAL_REANA_YAML.replace("echo hello", "echo replacement")
        + "workspace:\n  retention_days:\n    '**/*.txt': 1\n"
    )

    with app.test_client() as client, patch(
        "reana_server.rest.workflows.publish_workflow_submission",
        side_effect=RuntimeError("broker unavailable"),
    ), patch("reana_server.rest.workflows._recalculate_shared_workspace_quota"):
        res = client.post(
            url_for("workflows.restart_workflow", workflow_id_or_name="test"),
            headers=auth_headers(user0),
            data={"replacement": (BytesIO(replacement.encode()), "replacement.yaml")},
        )

    assert res.status_code == 500
    session.expire_all()
    runs = (
        session.query(Workflow)
        .filter(Workflow.owner_id == user0.id_, Workflow.name == "test")
        .order_by(Workflow.run_number_minor)
        .all()
    )
    assert len(runs) == 2
    original_workflow, failed_clone = runs
    assert original_workflow.id_ == workflow.id_
    assert original_workflow.status == RunStatus.finished
    assert failed_clone.status == RunStatus.deleted
    assert {
        rule.id_: rule.status for rule in original_workflow.retention_rules
    } == expected_original_states
    assert failed_clone.retention_rules
    assert {rule.status for rule in failed_clone.retention_rules} == {
        WorkspaceRetentionRuleStatus.inactive
    }
    with open(canonical_path, "rb") as stream:
        assert stream.read() == original
    assert not any(
        name.startswith((".reana-promote-", ".reana-backup-"))
        for name in os.listdir(workflow.workspace_path)
    )
    # The shared database workflow fixture does not own retention rows; remove
    # the state created specifically for this regression before its teardown.
    session.query(WorkspaceRetentionAuditLog).delete()
    session.query(WorkspaceRetentionRule).filter(
        WorkspaceRetentionRule.workflow_id.in_(
            [original_workflow.id_, failed_clone.id_]
        )
    ).delete(synchronize_session=False)
    session.commit()
    session.expire(original_workflow, ["retention_rules"])


def test_atomic_restart_rejects_malformed_parameters_before_cloning(
    app, session, user0, sample_serial_workflow_in_db, auth_headers
):
    """Multipart parameters have one small JSON-object contract."""
    workflow = sample_serial_workflow_in_db
    workflow.status = RunStatus.finished
    workflow.name = "test"
    session.add(workflow)
    session.commit()

    with app.test_client() as client, patch(
        "reana_server.rest.workflows.clone_workflow"
    ) as clone_workflow:
        res = client.post(
            url_for("workflows.restart_workflow", workflow_id_or_name="test"),
            headers=auth_headers(user0),
            data={
                "replacement": (BytesIO(SERIAL_REANA_YAML.encode()), "reana.yaml"),
                "parameters": json.dumps({"restart": True}),
            },
        )

    assert res.status_code == 400
    assert "Unknown restart parameters" in res.json["message"]
    clone_workflow.assert_not_called()


def test_atomic_restart_rejects_missing_workspace_source(
    app, session, user0, sample_serial_workflow_in_db, auth_headers
):
    """Replacement specs may only reference source already in the workspace."""
    workflow = sample_serial_workflow_in_db
    workflow.status = RunStatus.finished
    workflow.name = "test"
    workflow.reana_specification = {
        "workflow": {
            "type": "snakemake",
            "file": "workflow/missing: Snakefile",
        },
        "inputs": {"parameters": {}},
    }
    session.add(workflow)
    session.commit()
    replacement = yaml.safe_dump(workflow.reana_specification)

    with app.test_client() as client, patch(
        "reana_server.rest.workflows.clone_workflow"
    ) as clone_workflow:
        res = client.post(
            url_for("workflows.restart_workflow", workflow_id_or_name="test"),
            headers=auth_headers(user0),
            data={"replacement": (BytesIO(replacement.encode()), "replacement.yaml")},
        )

    assert res.status_code == 400
    assert res.json["message"] == (
        "Workflow source path 'workflow/missing: Snakefile' referenced by the "
        "restart specification is not present in the workspace."
    )
    clone_workflow.assert_not_called()


def test_restart_overlong_path_error_is_bounded():
    """An invalid declaration cannot be reflected into a huge API response."""
    from reana_server.rest.workflows import _restart_specification_path_error

    error = REANASpecificationPathError(
        "overlong",
        "workflow.file",
        "x" * (17 * 1024 * 1024),
        "max_length",
    )

    message = str(_restart_specification_path_error(error))
    assert (
        message == "Workflow source path in workflow.file exceeds 4096 encoded bytes."
    )
    assert len(message) < 100


def test_atomic_restart_formats_unsafe_workspace_source(
    app, session, user0, sample_serial_workflow_in_db, auth_headers
):
    """Typed unsafe paths receive stable restart-specific diagnostics."""
    workflow = sample_serial_workflow_in_db
    workflow.status = RunStatus.finished
    workflow.name = "test"
    session.commit()
    replacement = yaml.safe_dump(
        {
            "workflow": {"type": "snakemake", "file": "../Snakefile"},
            "inputs": {"parameters": {}},
        }
    )

    with app.test_client() as client, patch(
        "reana_server.rest.workflows.clone_workflow"
    ) as clone_workflow:
        res = client.post(
            url_for("workflows.restart_workflow", workflow_id_or_name="test"),
            headers=auth_headers(user0),
            data={"replacement": (BytesIO(replacement.encode()), "replacement.yaml")},
        )

    assert res.status_code == 400
    assert res.json["message"] == (
        "Workflow source path '../Snakefile' referenced by the restart specification "
        "is unsafe."
    )
    clone_workflow.assert_not_called()


def test_enforce_restart_spec_constraints_allows_present_changed_file(tmp_path):
    """A restart may change ``workflow.file`` when the new source is present.

    The narrowed restart contract only requires that every referenced
    workflow-source file exists in the workspace; a user who uploaded a new
    source file may point ``workflow.file`` at it, even though it differs from
    the original run.
    """
    from reana_server.rest.workflows import _enforce_restart_spec_constraints

    os.mkdir(os.path.join(str(tmp_path), "workflow"))
    with open(os.path.join(str(tmp_path), "workflow", "Snakefile2"), "w") as f:
        f.write("rule all:\n    input: []\n")

    workflow = Mock()
    workflow.workspace_path = str(tmp_path)
    workflow.reana_specification = {
        "workflow": {"type": "snakemake", "file": "workflow/Snakefile"},
    }
    new_spec = {"workflow": {"type": "snakemake", "file": "workflow/Snakefile2"}}

    # Must not raise: workflow.file changed, but the new source is present.
    _enforce_restart_spec_constraints(workflow, new_spec)


def test_restart_stopped_workflow_returns_conflict(
    app, session, user0, sample_serial_workflow_in_db, auth_headers, caplog
):
    """Restarting a stopped workflow is an expected HTTP 409 conflict."""
    sample_serial_workflow_in_db.status = RunStatus.stopped
    session.add(sample_serial_workflow_in_db)
    session.commit()

    with app.test_client() as client:
        res = client.post(
            url_for(
                "workflows.start_workflow",
                workflow_id_or_name=str(sample_serial_workflow_in_db.id_),
            ),
            headers={**auth_headers(user0), "Content-Type": "application/json"},
            data=json.dumps({"restart": True}),
        )

    assert res.status_code == 409
    assert res.json["message"] == "Only finished or failed workflows can be restarted."
    assert not [record for record in caplog.records if record.levelname == "ERROR"]


def test_info_surfaces_kubernetes_min_user_uid(app, user0, auth_headers):
    """Test /info exposes the configured minimum Kubernetes user ID."""
    with app.test_client() as client:
        with patch(
            "reana_server.rest.info.REANA_KUBERNETES_JOBS_MIN_USER_UID", 1234
        ), patch(
            "reana_server.rest.info.REANA_INTERACTIVE_SESSIONS_ENVIRONMENTS",
            {"jupyter": {"recommended": []}},
        ):
            res = client.get(
                url_for("info.info"),
                headers=auth_headers(user0),
            )
    assert res.status_code == 200
    payload = res.json
    assert "kubernetes_min_user_uid" in payload
    assert payload["kubernetes_min_user_uid"]["value"] == 1234
    assert (
        payload["kubernetes_min_user_uid"]["title"]
        == "Minimum allowed user runtime container UID for Kubernetes jobs"
    )


def _info_response_schema():
    """Return the OpenAPI schema of the 200 reply of ``GET /api/info``."""
    from bravado_core.spec import Spec

    with open(
        os.path.join(os.path.dirname(__file__), "..", "docs", "openapi.json")
    ) as f:
        spec = Spec.from_dict(json.load(f), config={"validate_responses": True})
    return (
        spec,
        spec.spec_dict["paths"]["/api/info"]["get"]["responses"]["200"]["schema"],
    )


@pytest.mark.parametrize(
    ("dask_enabled", "gitlab_host"), [(True, "gitlab.example.org"), (False, "")]
)
def test_info_returns_json_types(app, user0, auth_headers, dask_enabled, gitlab_host):
    """Test /info returns booleans and integers, and null for unset numbers."""
    from bravado_core.validate import validate_object

    with app.test_client() as client, patch.multiple(
        "reana_server.rest.info",
        DASK_ENABLED=dask_enabled,
        DASK_AUTOSCALER_ENABLED=False,
        REANA_DASK_CLUSTER_DEFAULT_NUMBER_OF_WORKERS=2,
        REANA_DASK_CLUSTER_MAX_NUMBER_OF_WORKERS=20,
        REANA_DASK_CLUSTER_DEFAULT_SINGLE_WORKER_THREADS=4,
        REANA_DASK_CLUSTER_MAX_SINGLE_WORKER_THREADS=8,
        REANA_KUBERNETES_JOBS_TIMEOUT_LIMIT=604800,
        REANA_KUBERNETES_JOBS_MAX_USER_TIMEOUT_LIMIT=None,
        WORKSPACE_RETENTION_PERIOD=None,
        REANA_INTERACTIVE_SESSION_MAX_INACTIVITY_PERIOD=7,
        REANA_INTERACTIVE_SESSIONS_ENVIRONMENTS_CUSTOM_ALLOWED=True,
        REANA_INTERACTIVE_SESSIONS_ENVIRONMENTS={"jupyter": {"recommended": []}},
        REANA_GITLAB_HOST=gitlab_host,
    ):
        res = client.get(url_for("info.info"), headers=auth_headers(user0))

    assert res.status_code == 200
    values = {key: item["value"] for key, item in res.json.items()}
    expected = {
        "dask_enabled": dask_enabled,
        "interactive_sessions_custom_image_allowed": True,
        "default_kubernetes_jobs_timeout": 604800,
        "maximum_kubernetes_jobs_timeout": None,
        "maximum_workspace_retention_period": None,
        "maximum_interactive_session_inactivity_period": 7,
        "gitlab_host": gitlab_host or None,
    }
    dask_expected = {
        "dask_autoscaler_enabled": False,
        "dask_cluster_default_number_of_workers": 2,
        "dask_cluster_max_number_of_workers": 20,
        "dask_cluster_default_single_worker_threads": 4,
        "dask_cluster_max_single_worker_threads": 8,
    }
    if dask_enabled:
        expected.update(dask_expected)
    else:
        assert not dask_expected.keys() & values.keys()
    for key, value in expected.items():
        assert values[key] == value, key
        assert type(values[key]) is type(value), key
    spec, schema = _info_response_schema()
    validate_object(spec, schema, res.json)


def test_patch_quota_rejects_invalid_json_body(app):
    """Test PATCH /api/quota returns a JSON 400 for invalid JSON bodies."""
    with app.test_client() as client:
        with patch("reana_server.rest.quota.REANA_QUOTA_MANAGEMENT_SECRET", "secret"):
            res = client.patch(
                url_for("quota.patch_quota"),
                headers={
                    "Content-Type": "application/json",
                    "X-Quota-Management-Secret": "secret",
                },
                data="not-json",
            )

    assert res.status_code == 400
    assert res.json["message"] == "Invalid request. Expected application/json body."


def test_patch_quota_rejects_non_integer_quota_period_months(app):
    """Test PATCH /api/quota rejects non-integer quota period month values."""
    with app.test_client() as client:
        with patch("reana_server.rest.quota.REANA_QUOTA_MANAGEMENT_SECRET", "secret"):
            res = client.patch(
                url_for("quota.patch_quota"),
                headers={
                    "Content-Type": "application/json",
                    "X-Quota-Management-Secret": "secret",
                },
                data=json.dumps(
                    {
                        "email": "user@example.org",
                        "resource_type": "cpu",
                        "quota_period_months": 0.2,
                    }
                ),
            )

    assert res.status_code == 400
    assert (
        res.json["message"]
        == "Invalid request. Errors: {'quota_period_months': ['Not a valid integer.']}"
    )


def test_get_workflow_specification(
    app, user0, auth_headers, sample_yadage_workflow_in_db
):
    """Test get_workflow_specification view."""
    with app.test_client() as client:
        with patch(
            "reana_server.rest.workflows.current_rwc_api_client",
            make_mock_api_client("reana-workflow-controller")(),
        ):
            res = client.get(
                url_for("workflows.get_workflow_specification", workflow_id_or_name="1")
            )
            assert res.status_code == 401

            res = client.get(
                url_for(
                    "workflows.get_workflow_specification", workflow_id_or_name="1"
                ),
                headers={"Authorization": "Bearer wrongtoken"},
            )
            assert res.status_code == 401

            res = client.get(
                url_for(
                    "workflows.get_workflow_specification",
                    workflow_id_or_name=sample_yadage_workflow_in_db.id_,
                ),
                headers={**auth_headers(user0), "Content-Type": "application/json"},
                data=json.dumps(None),
            )
            parsed_res = json.loads(res.data)
            assert res.status_code == 200
            specification = parsed_res["specification"]
            assert (
                specification["workflow"]["specification"]
                == sample_yadage_workflow_in_db.get_specification()
            )
            assert (
                specification["inputs"]["parameters"]
                == sample_yadage_workflow_in_db.get_input_parameters()
            )
            assert (
                specification["workflow"]["type"] == sample_yadage_workflow_in_db.type_
            )


def test_get_workflow_logs(app, user0, auth_headers):
    """Test get_workflow_logs view."""
    with app.test_client() as client:
        with patch(
            "reana_server.rest.workflows.current_rwc_api_client",
            make_mock_api_client("reana-workflow-controller")(),
        ):
            res = client.get(
                url_for("workflows.get_workflow_logs", workflow_id_or_name="1")
            )
            assert res.status_code == 401

            res = client.get(
                url_for("workflows.get_workflow_logs", workflow_id_or_name="1"),
                headers={"Authorization": "Bearer wrongtoken"},
            )
            assert res.status_code == 401

            res = client.get(
                url_for("workflows.get_workflow_logs", workflow_id_or_name="1"),
                headers={**auth_headers(user0), "Content-Type": "application/json"},
                data=json.dumps(None),
            )
            assert res.status_code == 200


STRUCTURED_LOGS_REPLY = {
    "workflow_id": "256b25f4-4cfb-4684-b7a8-73872ef455a1",
    "workflow_name": "mytest.1",
    "user": "00000000-0000-0000-0000-000000000000",
    "live_logs_enabled": False,
    "page": 1,
    "size": None,
    "total": 2,
    "has_next": False,
    "has_prev": False,
    "logs": {
        "workflow_logs": "",
        "job_logs": [
            {
                "id": "3c1d7e2a-5b8f-4a6e-9d0c-1f2e3a4b5c6d",
                "job_name": "gendata",
                "status": "finished",
                "compute_backend": "Kubernetes",
                "backend_job_id": "reana-run-job-3c1d7e2a",
                "docker_img": "docker.io/library/python:3.12",
                "cmd": "python gendata.py",
                "logs": "",
                "started_at": "2026-12-01T13:11:12",
                "finished_at": "2026-12-01T13:12:40Z",
                "added_by_a_newer_controller": 12345678901234567890,
            },
            {
                "id": "4d2e8f3b-6c9a-4b7f-8e1d-2a3b4c5d6e7f",
                "job_name": None,
                "status": "created",
                "compute_backend": None,
                "backend_job_id": None,
                "docker_img": None,
                "cmd": None,
                "logs": None,
                "started_at": None,
                "finished_at": None,
            },
        ],
        "service_logs": {
            "dask-service-1": [
                {
                    "component": "scheduler",
                    "pod": None,
                    "pod_uid": None,
                    "content": "scheduler output",
                }
            ]
        },
        "engine_specific": {"dag": {"edges": [], "nodes": []}},
    },
}


class _ControllerReply(requests.adapters.BaseAdapter):
    """Answer every request with a fixed JSON reply of the controller."""

    def __init__(self, reply):
        super().__init__()
        self.reply = reply

    def send(self, request, **kwargs):
        response = requests.Response()
        response.status_code = 200
        response.headers["Content-Type"] = "application/json"
        response._content = json.dumps(self.reply).encode()
        response.request = request
        response.url = request.url
        return response

    def close(self):
        pass


def test_get_workflow_logs_relays_structured_logs(app, user0, auth_headers):
    """The bundled controller specification relays the logs unchanged."""
    http_client = RequestsClient()
    http_client.session.mount(
        "http://mock-reana.invalid", _ControllerReply(STRUCTURED_LOGS_REPLY)
    )
    rwc_api_client = BaseAPIClient(
        "reana-workflow-controller",
        http_client=http_client,
        server_url="http://mock-reana.invalid",
    )._client
    with app.test_client() as client, patch(
        "reana_server.rest.workflows.current_rwc_api_client", rwc_api_client
    ):
        res = client.get(
            url_for("workflows.get_workflow_logs", workflow_id_or_name="mytest.1"),
            headers=auth_headers(user0),
        )
    assert res.status_code == 200
    assert res.get_json() == STRUCTURED_LOGS_REPLY


def test_get_workflow_disk_usage_hides_htcondor_transfer_paths(
    app,
    session,
    user1,
    user2,
    sample_serial_workflow_in_db_owned_by_user1,
    auth_headers,
):
    """Test hiding internal HTCondor transfer paths from disk usage details."""
    workflow = sample_serial_workflow_in_db_owned_by_user1
    session.add(UserWorkflow(workflow_id=workflow.id_, user_id=user2.id_))
    session.commit()

    detailed_usage = [
        {"name": "", "size": {"raw": 42}},
        {"name": "/result.txt", "size": {"raw": 10}},
        {
            "name": "/reana_job.123.filetransfer",
            "size": {"raw": 20},
        },
        {
            "name": "/reana_job.123.filetransfer/credential.cc",
            "size": {"raw": 10},
        },
        {
            "name": "/output/reana_job.123.filetransfer/user-result.txt",
            "size": {"raw": 2},
        },
    ]
    summary_usage = [{"name": "", "size": {"raw": 42}}]
    requested_modes = []

    def get_workspace_disk_usage(_workflow, summarize=False, search=None):
        requested_modes.append((summarize, search))
        return summary_usage if summarize else detailed_usage

    with patch.object(
        Workflow,
        "get_workspace_disk_usage",
        autospec=True,
        side_effect=get_workspace_disk_usage,
    ), app.test_client() as client:
        for user in (user1, user2):
            response = client.get(
                url_for(
                    "workflows.get_workflow_disk_usage",
                    workflow_id_or_name=workflow.id_,
                ),
                headers=auth_headers(user),
                json={"summarize": False},
            )
            assert response.status_code == 200
            assert response.get_json()["disk_usage_info"] == [
                {"name": "", "size": {"raw": 42}},
                {"name": "/result.txt", "size": {"raw": 10}},
                {
                    "name": "/output/reana_job.123.filetransfer/user-result.txt",
                    "size": {"raw": 2},
                },
            ]

            response = client.get(
                url_for(
                    "workflows.get_workflow_disk_usage",
                    workflow_id_or_name=workflow.id_,
                ),
                headers=auth_headers(user),
                json={"summarize": True},
            )
            assert response.status_code == 200
            assert response.get_json()["disk_usage_info"] == summary_usage

    assert requested_modes == [
        (False, None),
        (True, None),
        (False, None),
        (True, None),
    ]


def test_summarized_disk_usage_search_hides_htcondor_transfer_paths(
    app,
    session,
    user2,
    sample_serial_workflow_in_db_owned_by_user1,
    auth_headers,
):
    """Test filtering real summarised disk usage results selected by name."""
    workflow = sample_serial_workflow_in_db_owned_by_user1
    session.add(UserWorkflow(workflow_id=workflow.id_, user_id=user2.id_))
    session.commit()

    visible_path = os.path.join(workflow.workspace_path, "result.txt")
    internal_path = os.path.join(
        workflow.workspace_path,
        "reana_job.123.filetransfer",
        "credential.cc",
    )
    os.makedirs(os.path.dirname(internal_path))
    with open(visible_path, "w") as visible_file:
        visible_file.write("visible result")
    with open(internal_path, "w") as credential_cache:
        credential_cache.write("kerberos credential")

    search = json.dumps(
        {
            "name": [
                "result.txt",
                "reana_job.*.filetransfer/credential.cc",
            ]
        }
    )
    with app.test_client() as client:
        response = client.get(
            url_for(
                "workflows.get_workflow_disk_usage",
                workflow_id_or_name=workflow.id_,
            ),
            headers=auth_headers(user2),
            json={"summarize": True, "search": search},
        )

    assert response.status_code == 200
    disk_usage_names = {
        file_["name"] for file_ in response.get_json()["disk_usage_info"]
    }
    assert disk_usage_names == {"/result.txt"}


def test_get_workflow_status(app, user0, auth_headers):
    """Test get_workflow_logs view."""
    with app.test_client() as client:
        with patch(
            "reana_server.rest.workflows.current_rwc_api_client",
            make_mock_api_client("reana-workflow-controller")(),
        ):
            res = client.get(
                url_for("workflows.get_workflow_status", workflow_id_or_name="1"),
            )
            assert res.status_code == 401
            res = client.get(
                url_for("workflows.get_workflow_status", workflow_id_or_name="1"),
                headers={"Authorization": "Bearer wrongtoken"},
            )
            assert res.status_code == 401

            res = client.get(
                url_for("workflows.get_workflow_status", workflow_id_or_name="1"),
                headers={**auth_headers(user0), "Content-Type": "application/json"},
            )
            assert res.status_code == 200


def test_set_workflow_status(app, user0, auth_headers):
    """Test set_workflow_status view."""
    with app.test_client() as client:
        with patch(
            "reana_server.rest.workflows.current_rwc_api_client",
            make_mock_api_client("reana-workflow-controller")(),
        ):
            res = client.put(
                url_for("workflows.set_workflow_status", workflow_id_or_name="1")
            )
            assert res.status_code == 401

            res = client.put(
                url_for("workflows.set_workflow_status", workflow_id_or_name="1"),
                headers={"Authorization": "Bearer wrongtoken"},
            )
            assert res.status_code == 401

            res = client.put(
                url_for("workflows.set_workflow_status", workflow_id_or_name="1"),
                headers={**auth_headers(user0), "Content-Type": "application/json"},
            )
            assert res.status_code == 400

            res = client.put(
                url_for("workflows.set_workflow_status", workflow_id_or_name="1"),
                headers={**auth_headers(user0), "Content-Type": "application/json"},
                query_string={
                    "status": "stop",
                },
                data=json.dumps({}),
            )
            assert res.status_code == 200


@pytest.mark.parametrize(
    "body",
    [
        None,
        {},
        {"input_parameters": {"number": 42}},
        {"operational_options": {"TARGET": "gendata"}},
        {"restart": False},
    ],
)
def test_set_workflow_status_start_points_to_start_endpoint(
    app, user0, auth_headers, body
):
    """``status=start`` answers 400 and points to the start endpoint."""
    rwc_mock = Mock()
    headers = auth_headers(user0)
    data = None
    if body is not None:
        headers = {**headers, "Content-Type": "application/json"}
        data = json.dumps(body)
    with app.test_client() as client:
        with patch(
            "reana_server.rest.workflows.current_rwc_api_client", rwc_mock
        ), patch("reana_server.rest.workflows._submit_workflow") as submit_workflow:
            res = client.put(
                url_for("workflows.set_workflow_status", workflow_id_or_name="1"),
                headers=headers,
                query_string={"status": "start"},
                data=data,
            )
    assert res.status_code == 400
    assert res.json == {
        "message": "To start a workflow, use POST "
        "/api/workflows/<workflow_id_or_name>/start."
    }
    submit_workflow.assert_not_called()
    rwc_mock.api.set_workflow_status.assert_not_called()


@pytest.mark.parametrize("status", ["resume", "STOP", ""])
def test_set_workflow_status_rejects_unsupported_status(
    app, user0, auth_headers, status
):
    """Statuses other than ``stop`` and ``deleted`` answer 400."""
    rwc_mock = Mock()
    with app.test_client() as client:
        with patch("reana_server.rest.workflows.current_rwc_api_client", rwc_mock):
            res = client.put(
                url_for("workflows.set_workflow_status", workflow_id_or_name="1"),
                headers=auth_headers(user0),
                query_string={"status": status},
            )
    assert res.status_code == 400
    assert res.json == {"message": "Status must be `stop` or `deleted`."}
    rwc_mock.api.set_workflow_status.assert_not_called()


def test_set_workflow_status_rejects_unknown_body_fields(app, user0, auth_headers):
    """Supported status changes still validate their body."""
    rwc_mock = Mock()
    with app.test_client() as client:
        with patch("reana_server.rest.workflows.current_rwc_api_client", rwc_mock):
            res = client.put(
                url_for("workflows.set_workflow_status", workflow_id_or_name="1"),
                headers={**auth_headers(user0), "Content-Type": "application/json"},
                query_string={"status": "stop"},
                data=json.dumps({"input_parameters": {"number": 42}}),
            )
    assert res.status_code == 400
    assert res.json == {"message": "Field 'input_parameters': Unknown field."}
    rwc_mock.api.set_workflow_status.assert_not_called()


@pytest.mark.parametrize(
    "body",
    [
        {"all_runs": "false"},
        {"all_runs": 0},
        {"workspace": 1},
        {"workspace": "true"},
        {"all_runs": None},
    ],
)
def test_set_workflow_status_deleted_requires_json_booleans(
    app, user0, auth_headers, body
):
    """Deletion options are JSON booleans, checked before any workspace lock."""
    from reana_server.rest import workflows

    rwc_mock = Mock()
    with app.test_client() as client, patch.object(
        workflows, "current_rwc_api_client", rwc_mock
    ), patch.object(workflows, "_deletion_workspace_paths") as deletion_paths:
        res = client.put(
            url_for("workflows.set_workflow_status", workflow_id_or_name="1"),
            headers=auth_headers(user0),
            query_string={"status": "deleted"},
            json=body,
        )
    (field,) = body
    assert res.status_code == 400
    assert res.json["message"].startswith(f"Field '{field}': ")
    deletion_paths.assert_not_called()
    rwc_mock.api.set_workflow_status.assert_not_called()


def test_set_workflow_status_deleted_forwards_json_booleans(
    app, user0, auth_headers, sample_serial_workflow_in_db
):
    """Valid deletion options reach the workflow controller unchanged."""
    from reana_server.rest import workflows

    rwc_mock = Mock()
    rwc_mock.api.set_workflow_status.return_value.result.return_value = (
        {"message": "Workflow successfully deleted."},
        Mock(status_code=200),
    )
    with app.test_client() as client, patch.object(
        workflows, "current_rwc_api_client", rwc_mock
    ), patch.object(workflows, "_deletion_workspace_paths", return_value=[]):
        res = client.put(
            url_for(
                "workflows.set_workflow_status",
                workflow_id_or_name=str(sample_serial_workflow_in_db.id_),
            ),
            headers=auth_headers(user0),
            query_string={"status": "deleted"},
            json={"all_runs": False, "workspace": True},
        )
    assert res.status_code == 200
    kwargs = rwc_mock.api.set_workflow_status.call_args.kwargs
    assert kwargs["parameters"] == {"all_runs": False, "workspace": True}


def test_submission_boundary_enforces_quota(user0):
    """Every start surface enforces quota at the shared boundary."""
    from reana_server.rest.workflows import _submit_workflow

    with patch.object(user0, "has_exceeded_quota", return_value=True), patch(
        "reana_server.rest.workflows.get_quota_excess_message",
        return_value="Quota exceeded.",
    ):
        response, status_code = _submit_workflow("1", user0)

    assert status_code == 403
    assert response == {"message": "Quota exceeded."}


def test_start_workflow_returns_409_when_workspace_locked(
    app, session, user0, sample_serial_workflow_in_db, auth_headers
):
    """The ``/start`` route is serialized under the workspace-mutation lock.

    When another request already holds the workspace lock, ``/start`` returns a
    409 instead of racing a concurrent workspace mutation (e.g. an upload).
    """
    from reana_server.rest.workflows import WorkspaceMutationConflict

    workflow = sample_serial_workflow_in_db
    workflow.status = RunStatus.created
    workflow.name = "test"
    session.add(workflow)
    session.commit()
    with open(os.path.join(workflow.workspace_path, "reana.yaml"), "w") as f:
        f.write(SERIAL_REANA_YAML)

    def _already_locked(*args, **kwargs):
        raise WorkspaceMutationConflict()

    with app.test_client() as client:
        with patch(
            "reana_server.rest.workflows._workspace_mutation_lock", _already_locked
        ):
            res = client.post(
                url_for(
                    "workflows.start_workflow",
                    workflow_id_or_name=str(workflow.id_),
                ),
                headers={**auth_headers(user0), "Content-Type": "application/json"},
                data=json.dumps({}),
            )
    assert res.status_code == 409


def test_workspace_mutation_lock_releases_after_failure(app, session, tmp_path):
    """A failed mutation cannot leave its workspace advisory lock behind."""
    from reana_server.rest.workflows import (
        WorkspaceMutationConflict,
        _workspace_mutation_lock,
    )

    workspace_path = str(tmp_path / "workspace")

    with _workspace_mutation_lock(workspace_path):
        with pytest.raises(WorkspaceMutationConflict):
            with _workspace_mutation_lock(workspace_path):
                pass

    with pytest.raises(RuntimeError, match="mutation failed"):
        with _workspace_mutation_lock(workspace_path):
            raise RuntimeError("mutation failed")

    # PostgreSQL releases a transaction-scoped advisory lock on rollback, so
    # the same workspace must be lockable immediately after the failed request.
    with _workspace_mutation_lock(workspace_path):
        pass


@pytest.mark.parametrize(
    "error,status_code",
    [
        ("WorkspaceMutationConflict", 409),
        ("WorkspaceMutationUnavailable", 503),
    ],
)
def test_workspace_mutation_decorator_maps_lock_failures(
    app, user0, error, status_code
):
    """Workspace endpoints expose contention and infrastructure failures."""
    from reana_server.rest import workflows

    protected = workflows._serialize_workspace_mutation(lambda *_args, **_kwargs: None)
    workflow = Mock(workspace_path="/tmp/workspace")
    with app.test_request_context(), patch.object(
        workflows, "_get_workflow_with_uuid_or_name", return_value=workflow
    ), patch.object(
        workflows, "_workspace_mutation_lock", side_effect=getattr(workflows, error)()
    ):
        response, actual_status = protected("workflow", user=user0)

    assert actual_status == status_code
    assert response.get_json()["message"]


def test_status_delete_locks_all_workspaces_but_stop_does_not(app, user0, auth_headers):
    """Only destructive status changes enter the multi-workspace boundary."""
    from reana_server.rest import workflows

    acquired = []
    families = []

    @contextmanager
    def capture(paths):
        acquired.append(list(paths))
        yield

    @contextmanager
    def capture_family(owner_id, workflow_name):
        families.append((owner_id, workflow_name))
        yield

    http_response = Mock(status_code=200)
    api_client = Mock()
    api_client.api.set_workflow_status.return_value.result.return_value = (
        {"message": "ok"},
        http_response,
    )
    workflow = Mock(owner_id=user0.id_)
    workflow.name = "workflow"
    with app.test_client() as client, patch.object(
        workflows, "current_rwc_api_client", api_client
    ), patch.object(
        workflows, "_get_workflow_with_uuid_or_name", return_value=workflow
    ), patch.object(
        workflows,
        "_deletion_workspace_paths",
        return_value=["/workspace/b", "/workspace/a", "/workspace/a"],
    ), patch.object(
        workflows, "workspace_mutation_locks", capture
    ), patch.object(
        workflows, "workflow_family_mutation_lock", capture_family
    ):
        deleted = client.put(
            url_for("workflows.set_workflow_status", workflow_id_or_name="workflow"),
            headers=auth_headers(user0),
            query_string={"status": "deleted"},
            json={"all_runs": True},
        )
        stopped = client.put(
            url_for("workflows.set_workflow_status", workflow_id_or_name="workflow"),
            headers=auth_headers(user0),
            query_string={"status": "stop"},
            json={},
        )

    assert deleted.status_code == 200
    assert stopped.status_code == 200
    assert acquired == [["/workspace/b", "/workspace/a", "/workspace/a"]]
    assert families == [(user0.id_, "workflow")]


@pytest.mark.parametrize("all_runs", [False, True], ids=["one-run", "all-runs"])
def test_deletion_forwards_the_uuid_of_the_resolved_run(
    app, session, user0, auth_headers, sample_serial_workflow_in_db, all_runs
):
    """Delete the run that the name resolved to, even if a new run appears."""
    from reana_server.rest import workflows

    workflow = sample_serial_workflow_in_db
    workflow_id = str(workflow.id_)
    new_runs = []

    @contextmanager
    def lock_while_a_new_run_appears(paths):
        new_run = Workflow(
            id_=uuid4(),
            name=workflow.name,
            owner_id=workflow.owner_id,
            reana_specification=workflow.reana_specification,
            type_=workflow.type_,
            workspace_path=f"{workflow.workspace_path}-new-run",
        )
        session.add(new_run)
        session.commit()
        new_runs.append(new_run)
        yield

    @contextmanager
    def lock_family(owner_id, workflow_name):
        yield

    rwc_mock = Mock()
    rwc_mock.api.set_workflow_status.return_value.result.return_value = (
        {"message": "Workflow successfully deleted."},
        Mock(status_code=200),
    )
    try:
        with app.test_client() as client, patch.object(
            workflows, "current_rwc_api_client", rwc_mock
        ), patch.object(
            workflows, "workspace_mutation_locks", lock_while_a_new_run_appears
        ), patch.object(
            workflows, "workflow_family_mutation_lock", lock_family
        ):
            res = client.put(
                url_for(
                    "workflows.set_workflow_status", workflow_id_or_name=workflow.name
                ),
                headers=auth_headers(user0),
                query_string={"status": "deleted"},
                json={"all_runs": all_runs},
            )
        assert res.status_code == 200
        request = rwc_mock.api.set_workflow_status.call_args.kwargs
        assert request["workflow_id_or_name"] == workflow_id
        assert request["parameters"] == {"all_runs": all_runs}
        assert len(new_runs) == 1
    finally:
        for new_run in new_runs:
            session.delete(new_run)
        session.commit()


def test_deletion_of_an_unknown_workflow_answers_404(app, user0, auth_headers):
    """Answer 404 for an unknown workflow, without locking or forwarding."""
    from reana_server.rest import workflows

    rwc_mock = Mock()
    with app.test_client() as client, patch.object(
        workflows, "current_rwc_api_client", rwc_mock
    ), patch.object(workflows, "workspace_mutation_locks") as locks:
        res = client.put(
            url_for(
                "workflows.set_workflow_status",
                workflow_id_or_name="unknown-workflow",
            ),
            headers=auth_headers(user0),
            query_string={"status": "deleted"},
            json={"all_runs": False},
        )
    assert res.status_code == 404
    assert "does not exist" in res.json["message"]
    locks.assert_not_called()
    rwc_mock.api.set_workflow_status.assert_not_called()


def test_deletion_of_a_deleted_workflow_reaches_the_controller(
    app, session, user0, auth_headers, sample_serial_workflow_in_db
):
    """Forward a repeated deletion, so that the controller cleans up again."""
    from reana_server.rest import workflows

    workflow = sample_serial_workflow_in_db
    force_workflow_status(workflow, RunStatus.deleted)
    session.commit()
    rwc_mock = Mock()
    rwc_mock.api.set_workflow_status.return_value.result.return_value = (
        {"message": "Workflow successfully deleted."},
        Mock(status_code=200),
    )
    with app.test_client() as client, patch.object(
        workflows, "current_rwc_api_client", rwc_mock
    ):
        res = client.put(
            url_for("workflows.set_workflow_status", workflow_id_or_name=workflow.name),
            headers=auth_headers(user0),
            query_string={"status": "deleted"},
            json={"all_runs": False},
        )
    assert res.status_code == 200
    request = rwc_mock.api.set_workflow_status.call_args.kwargs
    assert request["workflow_id_or_name"] == str(workflow.id_)


def test_shared_workspace_quota_scans_once_for_all_siblings(
    session, user0, sample_serial_workflow_in_db
):
    """Restart quota reconciliation measures one shared filesystem tree once."""
    from reana_server.rest.workflows import _recalculate_shared_workspace_quota

    workflow = sample_serial_workflow_in_db
    sibling = Workflow(
        id_=uuid4(),
        name=workflow.name,
        owner_id=user0.id_,
        reana_specification=workflow.reana_specification,
        type_=workflow.type_,
        workspace_path=workflow.workspace_path,
    )
    session.add(sibling)
    session.commit()

    with patch(
        "reana_server.rest.workflows.get_disk_usage_or_zero", return_value=123
    ) as disk_usage, patch(
        "reana_server.rest.workflows.update_users_disk_quota"
    ) as update_user:
        _recalculate_shared_workspace_quota(workflow, user0)

    disk_usage.assert_called_once_with(
        workflow.workspace_path, override_policy_checks=True
    )
    update_user.assert_called_once_with(user0, override_policy_checks=True)
    resources = (
        session.query(WorkflowResource)
        .filter(WorkflowResource.workflow_id.in_([workflow.id_, sibling.id_]))
        .all()
    )
    assert len(resources) == 2
    assert {resource.quota_used for resource in resources} == {123}


def test_upload_file(sample_serial_workflow_in_db, app, user0, auth_headers):
    """Test upload_file view."""
    with app.test_client() as client:
        with patch("reana_server.rest.workflows.requests"):
            file_content = b"Upload this data."
            res = client.post(
                url_for(
                    "workflows.upload_file",
                    workflow_id_or_name=sample_serial_workflow_in_db.id_,
                ),
                query_string={"file_name": "test_upload.txt"},
                input_stream=BytesIO(file_content),
            )
            assert res.status_code == 401

            res = client.post(
                url_for(
                    "workflows.upload_file",
                    workflow_id_or_name=sample_serial_workflow_in_db.id_,
                ),
                headers={"Authorization": "Bearer wrongtoken"},
                query_string={
                    "file_name": "test_upload.txt",
                },
                input_stream=BytesIO(file_content),
            )
            assert res.status_code == 401

            # wrong content type
            res = client.post(
                url_for(
                    "workflows.upload_file",
                    workflow_id_or_name=sample_serial_workflow_in_db.id_,
                ),
                query_string={
                    "file_name": "test_upload.txt",
                },
                headers={**auth_headers(user0), "Content-Type": "multipart/form-data"},
                input_stream=BytesIO(file_content),
            )
            assert res.status_code == 400
            # missing file name
            res = client.post(
                url_for(
                    "workflows.upload_file",
                    workflow_id_or_name=sample_serial_workflow_in_db.id_,
                ),
                query_string={
                    "file_name": None,
                },
                headers={
                    **auth_headers(user0),
                    "Content-Type": "application/octet-stream",
                },
                input_stream=BytesIO(file_content),
            )
            assert res.status_code == 400

        requests_mock = Mock()
        requests_response_mock = Mock()
        requests_response_mock.status_code = 200
        requests_response_mock.json = Mock(return_value={"message": "File uploaded."})
        forwarded_contents = []
        forwarded_lengths = []

        def _capture_forwarded_upload(*args, **kwargs):
            forwarded_lengths.append(len(kwargs["data"]))
            forwarded_contents.append(kwargs["data"].read())
            return requests_response_mock

        requests_mock.post = Mock(side_effect=_capture_forwarded_upload)
        with patch(
            "reana_server.rest.workflows.requests", requests_mock
        ) as requests_client, patch(
            "reana_server.rest.workflows.prevent_disk_quota_excess"
        ) as quota_check:
            res = client.post(
                url_for(
                    "workflows.upload_file",
                    workflow_id_or_name=sample_serial_workflow_in_db.id_,
                ),
                query_string={
                    "file_name": "test_upload.txt",
                },
                headers={
                    **auth_headers(user0),
                    "Content-Type": "application/octet-stream",
                },
                input_stream=BytesIO(file_content),
            )
            requests_client.post.assert_called_once()
            assert forwarded_lengths[0] == len(file_content)
            assert forwarded_contents[0] == file_content

            # Multipart is intentionally not accepted for potentially large
            # workspace data because Werkzeug would spool it before quota.
            res = client.post(
                url_for(
                    "workflows.upload_file",
                    workflow_id_or_name=sample_serial_workflow_in_db.id_,
                ),
                headers=auth_headers(user0),
                query_string={
                    "file_name": "multipart-upload.txt",
                },
                data={"file": (BytesIO(file_content), "local-file.txt")},
                content_type="multipart/form-data",
            )
            assert res.status_code == 400
            assert requests_client.post.call_count == 1

            # empty file
            res = client.post(
                url_for(
                    "workflows.upload_file",
                    workflow_id_or_name=sample_serial_workflow_in_db.id_,
                ),
                query_string={
                    "file_name": "empty.txt",
                },
                headers={
                    **auth_headers(user0),
                    "Content-Type": "application/octet-stream",
                },
                input_stream=BytesIO(b""),
            )
            assert requests_client.post.call_count == 2
            data = requests_client.post.call_args_list[1][1]["data"]
            assert not len(data)
            assert not forwarded_lengths[1]
            assert not forwarded_contents[1]

            assert [call.args[1] for call in quota_check.call_args_list] == [
                len(file_content),
                0,
            ]
            assert requests_client.post.call_args_list[0][1]["timeout"] == (10.0, 300.0)


def test_upload_controller_timeout_returns_503_and_releases_lock(
    sample_serial_workflow_in_db, app, user0, auth_headers
):
    """A stalled controller never strands the workspace mutation lock."""
    from reana_server.rest import workflows

    entered = []

    @contextmanager
    def lock(_path):
        entered.append("enter")
        try:
            yield
        finally:
            entered.append("exit")

    with app.test_client() as client, patch.object(
        workflows, "_workspace_mutation_lock", lock
    ), patch.object(
        workflows.requests,
        "post",
        side_effect=workflows.requests.exceptions.Timeout(),
    ):
        response = client.post(
            url_for(
                "workflows.upload_file",
                workflow_id_or_name=sample_serial_workflow_in_db.id_,
            ),
            headers={**auth_headers(user0), "Content-Type": "application/octet-stream"},
            query_string={
                "file_name": "input.dat",
            },
            input_stream=BytesIO(b"payload"),
        )

    assert response.status_code == 503
    assert entered == ["enter", "exit"]


def test_download_file(sample_serial_workflow_in_db, app, user0, auth_headers):
    """Test download_file view."""
    with app.test_client() as client:
        with patch("reana_server.rest.workflows.requests"):
            res = client.get(
                url_for(
                    "workflows.download_file",
                    workflow_id_or_name=sample_serial_workflow_in_db.id_,
                    file_name="test_download",
                ),
                query_string={
                    "file_name": "test_upload.txt",
                },
            )
            assert res.status_code == 401

        with patch("reana_server.rest.workflows.requests"):
            res = client.get(
                url_for(
                    "workflows.download_file",
                    workflow_id_or_name=sample_serial_workflow_in_db.id_,
                    file_name="test_download",
                ),
                headers={"Authorization": "Bearer wrongtoken"},
                query_string={
                    "file_name": "test_upload.txt",
                },
            )
            assert res.status_code == 401

        requests_mock = Mock()
        requests_response_mock = Mock()
        requests_response_mock.status_code = 200
        requests_response_mock.json = Mock(return_value={"message": "File downloaded."})
        requests_mock.get = Mock(return_value=requests_response_mock)
        with patch(
            "reana_server.rest.workflows.requests", requests_mock
        ) as requests_client:
            res = client.get(
                url_for(
                    "workflows.download_file",
                    workflow_id_or_name=sample_serial_workflow_in_db.id_,
                    file_name="test_download",
                ),
                headers=auth_headers(user0),
            )

            requests_client.get.assert_called_once()
            assert requests_client.get.return_value.status_code == 200


@pytest.mark.parametrize(
    "file_name",
    ["results?.txt", "run #1.txt", "100% done.txt", "my results/run 2?.csv"],
)
def test_download_file_encodes_names(
    app, user0, auth_headers, sample_serial_workflow_in_db, file_name
):
    """Pass file names with special characters to RWC intact."""
    workflow = sample_serial_workflow_in_db
    response_mock = Mock(status_code=200, headers={"Content-Type": "text/plain"})
    response_mock.iter_content = Mock(return_value=[b"content"])
    requests_mock = Mock()
    requests_mock.get = Mock(return_value=response_mock)
    with app.test_client() as client, patch(
        "reana_server.rest.workflows.requests", requests_mock
    ):
        res = client.get(
            url_for(
                "workflows.download_file",
                workflow_id_or_name=workflow.name,
                file_name=file_name,
            ),
            headers=auth_headers(user0),
        )
    assert res.status_code == 200
    url = urllib.parse.urlsplit(requests_mock.get.call_args.args[0])
    assert url.query == "" and url.fragment == ""
    workflow_part, _, file_part = url.path.partition("/workspace/")
    assert workflow_part.rsplit("/", 1)[1] == str(workflow.id_)
    assert urllib.parse.unquote(file_part) == file_name
    assert requests_mock.get.call_args.kwargs["params"]["user"] == str(user0.id_)


@pytest.mark.parametrize("dots", ["..", "%2E%2E"])
def test_download_file_refuses_parent_directories(
    app, user0, auth_headers, sample_serial_workflow_in_db, dots
):
    """Refuse file paths with '..' segments before calling RWC."""
    requests_mock = Mock()
    with app.test_client() as client, patch(
        "reana_server.rest.workflows.requests", requests_mock
    ):
        path = url_for(
            "workflows.download_file",
            workflow_id_or_name=sample_serial_workflow_in_db.id_,
            file_name="results/DOTS/secret.txt",
        ).replace("DOTS", dots)
        res = client.get(path, headers=auth_headers(user0))
    assert res.status_code == 400
    requests_mock.get.assert_not_called()


@pytest.mark.parametrize("shared,status", [(True, 200), (False, 404)])
def test_download_file_access(
    app,
    session,
    user0,
    user2,
    auth_headers,
    sample_serial_workflow_in_db,
    shared,
    status,
):
    """Let users download from workflows shared with them, and only those."""
    workflow = sample_serial_workflow_in_db
    if shared:
        session.add(UserWorkflow(workflow_id=workflow.id_, user_id=user2.id_))
        session.commit()
    response_mock = Mock(status_code=200, headers={"Content-Type": "text/plain"})
    response_mock.iter_content = Mock(return_value=[b"content"])
    requests_mock = Mock()
    requests_mock.get = Mock(return_value=response_mock)
    with app.test_client() as client, patch(
        "reana_server.rest.workflows.requests", requests_mock
    ):
        res = client.get(
            url_for(
                "workflows.download_file",
                workflow_id_or_name=workflow.id_,
                file_name="result.txt",
            ),
            headers=auth_headers(user2),
        )
    assert res.status_code == status
    if shared:
        assert str(workflow.id_) in requests_mock.get.call_args.args[0]
    else:
        requests_mock.get.assert_not_called()


@pytest.mark.parametrize(
    "uploader,status", [("owner", 200), ("shared", 404), ("other", 404)]
)
def test_upload_file_access(
    app,
    session,
    user0,
    user2,
    auth_headers,
    sample_serial_workflow_in_db,
    uploader,
    status,
):
    """Upload only into own workflows, forwarding the locked workflow's UUID."""
    from reana_server.rest import workflows

    workflow = sample_serial_workflow_in_db
    if uploader == "shared":
        session.add(UserWorkflow(workflow_id=workflow.id_, user_id=user2.id_))
        session.commit()
    user = user0 if uploader == "owner" else user2
    response_mock = Mock(status_code=200)
    response_mock.json = Mock(return_value={"message": "uploaded"})
    with app.test_client() as client, patch.object(
        workflows, "prevent_disk_quota_excess"
    ), patch.object(workflows.requests, "post", return_value=response_mock) as post:
        res = client.post(
            url_for("workflows.upload_file", workflow_id_or_name=workflow.name),
            headers={**auth_headers(user), "Content-Type": "application/octet-stream"},
            query_string={"file_name": "input?.dat"},
            input_stream=BytesIO(b"payload"),
        )
    assert res.status_code == status
    if uploader == "owner":
        url = urllib.parse.urlsplit(post.call_args.args[0])
        assert url.query == ""
        assert url.path.split("/")[-2] == str(workflow.id_)
        assert post.call_args.kwargs["params"]["file_name"] == "input?.dat"
    else:
        post.assert_not_called()


@pytest.mark.parametrize(
    "content_type, frame_options, frame_ancestors",
    [
        ("application/pdf", "SAMEORIGIN", "frame-ancestors 'self'"),
        ("text/html; charset=utf-8", "DENY", "frame-ancestors 'none'"),
        ("application/octet-stream", "DENY", "frame-ancestors 'none'"),
    ],
)
def test_download_file_framing_headers(
    sample_serial_workflow_in_db,
    app,
    user0,
    auth_headers,
    content_type,
    frame_options,
    frame_ancestors,
):
    """Only PDF previews may be embedded, and only by REANA's own pages."""
    rwc_response = Mock()
    rwc_response.status_code = 200
    rwc_response.headers = {"Content-Type": content_type}
    rwc_response.iter_content = Mock(return_value=[b"content"])
    requests_mock = Mock()
    requests_mock.get = Mock(return_value=rwc_response)
    with app.test_client() as client, patch(
        "reana_server.rest.workflows.requests", requests_mock
    ):
        res = client.get(
            url_for(
                "workflows.download_file",
                workflow_id_or_name=sample_serial_workflow_in_db.id_,
                file_name="results/plot",
            ),
            headers=auth_headers(user0),
            query_string={"preview": True},
        )

    assert res.status_code == 200
    assert res.headers["X-Frame-Options"] == frame_options
    assert frame_ancestors in res.headers["Content-Security-Policy"]


@pytest.mark.parametrize(
    "content_type, sandboxed",
    [
        ("text/html; charset=utf-8", True),
        ("application/pdf", False),
        ("image/svg+xml", False),
        ("text/plain", False),
    ],
)
def test_download_file_sandboxes_html(
    sample_serial_workflow_in_db, app, user0, auth_headers, content_type, sandboxed
):
    """HTML files get a sandboxed policy allowing their inline scripts."""
    rwc_response = Mock()
    rwc_response.status_code = 200
    rwc_response.headers = {"Content-Type": content_type}
    rwc_response.iter_content = Mock(return_value=[b"content"])
    requests_mock = Mock()
    requests_mock.get = Mock(return_value=rwc_response)
    with app.test_client() as client, patch(
        "reana_server.rest.workflows.requests", requests_mock
    ):
        res = client.get(
            url_for(
                "workflows.download_file",
                workflow_id_or_name=sample_serial_workflow_in_db.id_,
                file_name="results/report.html",
            ),
            headers=auth_headers(user0),
            query_string={"preview": True},
        )

    policy = res.headers["Content-Security-Policy"]
    assert (policy == app.config["USER_HTML_CONTENT_SECURITY_POLICY"]) is sandboxed
    assert policy.startswith("sandbox ") is sandboxed
    assert "allow-same-origin" not in policy


def test_delete_file(app, user0, auth_headers):
    """Test delete_file view."""
    mock_response = Mock()
    mock_response.headers = {"Content-Type": "multipart/form-data"}
    mock_response.json = Mock(return_value={})
    mock_response.status_code = 200
    with app.test_client() as client:
        with patch(
            "reana_server.rest.workflows.current_rwc_api_client",
            make_mock_api_client("reana-workflow-controller")(
                mock_http_response=mock_response
            ),
        ):
            res = client.delete(
                url_for(
                    "workflows.delete_file",
                    workflow_id_or_name="1",
                    file_name="test_delete.txt",
                )
            )
            assert res.status_code == 401

            res = client.delete(
                url_for(
                    "workflows.delete_file",
                    workflow_id_or_name="1",
                    file_name="test_delete.txt",
                ),
                headers={"Authorization": "Bearer wrongtoken"},
            )
            assert res.status_code == 401

            res = client.delete(
                url_for(
                    "workflows.delete_file",
                    workflow_id_or_name="1",
                    file_name="test_delete.txt",
                ),
                headers=auth_headers(user0),
            )
            assert res.status_code == 200


def test_get_files(app, user0, auth_headers):
    """Test get_files view."""
    with app.test_client() as client:
        with patch(
            "reana_server.rest.workflows.current_rwc_api_client",
            make_mock_api_client("reana-workflow-controller")(),
        ):
            res = client.get(url_for("workflows.get_files", workflow_id_or_name="1"))
            assert res.status_code == 401

            res = client.get(
                url_for("workflows.get_files", workflow_id_or_name="1"),
                headers={"Authorization": "Bearer wrongtoken"},
            )
            assert res.status_code == 401

            res = client.get(
                url_for("workflows.get_files", workflow_id_or_name="1"),
                headers=auth_headers(user0),
            )
            assert res.status_code == 500

        mock_http_response = Mock()
        mock_http_response.status_code = 200
        mock_http_response.json.return_value = dict(key="value")
        with patch(
            "reana_server.rest.workflows.current_rwc_api_client",
            make_mock_api_client("reana-workflow-controller")(
                mock_http_response=mock_http_response
            ),
        ):
            res = client.get(
                url_for("workflows.get_files", workflow_id_or_name="1"),
                headers=auth_headers(user0),
            )
            assert res.status_code == 200


def test_move_files(app, user0, auth_headers):
    """Test move_files view."""
    with app.test_client() as client:
        with patch(
            "reana_server.rest.workflows.current_rwc_api_client",
            make_mock_api_client("reana-workflow-controller")(),
        ):
            res = client.put(
                url_for("workflows.move_files", workflow_id_or_name="1"),
                query_string={
                    "user": user0.id_,
                    "source": "source.txt",
                    "target": "target.txt",
                },
            )
            assert res.status_code == 401

            res = client.put(
                url_for("workflows.move_files", workflow_id_or_name="1"),
                headers={"Authorization": "Bearer wrongtoken"},
                query_string={
                    "user": user0.id_,
                    "source": "source.txt",
                    "target": "target.txt",
                },
            )
            assert res.status_code == 401

            mock_response = Mock()
            mock_response.status_code = 200
            mock_response.json.return_value = dict(key="value")
            with patch(
                "reana_server.rest.workflows.current_rwc_api_client",
                make_mock_api_client("reana-workflow-controller")(
                    mock_http_response=mock_response
                ),
            ):
                res = client.put(
                    url_for("workflows.move_files", workflow_id_or_name="1"),
                    headers=auth_headers(user0),
                    query_string={
                        "source": "source.txt",
                        "target": "target.txt",
                    },
                )
                assert res.status_code == 200


@pytest.mark.parametrize(
    ("interactive_session_type", "expected_status_code"),
    [(int_session_type.name, 200) for int_session_type in InteractiveSessionType]
    + [("wrong-interactive-type", 404)],
)
def test_open_interactive_session(
    app,
    user0,
    sample_serial_workflow_in_db,
    interactive_session_type,
    expected_status_code,
    auth_headers,
):
    """Test open interactive session."""
    with app.test_client() as client:
        with patch(
            "reana_server.rest.workflows.current_rwc_api_client",
            make_mock_api_client("reana-workflow-controller")(),
        ):
            res = client.post(
                url_for(
                    "workflows.open_interactive_session",
                    workflow_id_or_name=sample_serial_workflow_in_db.id_,
                    interactive_session_type=interactive_session_type,
                ),
                headers=auth_headers(user0),
            )
            assert res.status_code == expected_status_code


def _controller_opening_sessions(on_open=None):
    """Return a controller API client mock that opens every session."""
    rwc_mock = Mock()
    result = Mock()
    result.result.return_value = ({"path": "/session"}, Mock(status_code=200))

    def open_session(**kwargs):
        if on_open:
            on_open(**kwargs)
        return result

    rwc_mock.api.open_interactive_session.side_effect = open_session
    return rwc_mock


def test_open_interactive_session_forwards_uuid_under_workspace_lock(
    app, user0, auth_headers, sample_serial_workflow_in_db
):
    """Open the session of the resolved workflow while its workspace is locked."""
    from reana_server.rest import workflows

    workflow = sample_serial_workflow_in_db
    workspace_path = workflow.workspace_path
    observed = {}

    def check_lock(**kwargs):
        try:
            with workspace_mutation_lock(workspace_path):
                observed["workspace_locked"] = False
        except WorkspaceMutationConflict:
            observed["workspace_locked"] = True

    rwc_mock = _controller_opening_sessions(check_lock)
    with app.test_client() as client, patch.object(
        workflows, "current_rwc_api_client", rwc_mock
    ):
        res = client.post(
            url_for(
                "workflows.open_interactive_session",
                workflow_id_or_name=workflow.name,
                interactive_session_type="jupyter",
            ),
            headers=auth_headers(user0),
        )
    assert res.status_code == 200
    assert observed == {"workspace_locked": True}
    request = rwc_mock.api.open_interactive_session.call_args.kwargs
    assert request["workflow_id_or_name"] == str(workflow.id_)
    assert request["_request_options"] == workflows._RWC_MUTATION_REQUEST_OPTIONS
    # The lock is released once the session is open.
    with workspace_mutation_lock(workspace_path):
        pass


@pytest.mark.parametrize(
    "lock_error, expected_status_code",
    [(WorkspaceMutationConflict, 409), (WorkspaceMutationUnavailable, 503)],
    ids=["workspace-being-modified", "locks-unavailable"],
)
def test_open_interactive_session_while_workspace_cannot_be_locked(
    app,
    user0,
    auth_headers,
    sample_serial_workflow_in_db,
    lock_error,
    expected_status_code,
):
    """Refuse to open a session while another operation changes the workspace."""
    from reana_server.rest import workflows

    workflow = sample_serial_workflow_in_db
    rwc_mock = _controller_opening_sessions()
    url = url_for(
        "workflows.open_interactive_session",
        workflow_id_or_name=str(workflow.id_),
        interactive_session_type="jupyter",
    )
    with app.test_client() as client, patch.object(
        workflows, "current_rwc_api_client", rwc_mock
    ):
        if lock_error is WorkspaceMutationConflict:
            # Another operation, such as a deletion, holds the workspace lock.
            with workspace_mutation_lock(workflow.workspace_path):
                res = client.post(url, headers=auth_headers(user0))
        else:
            with patch.object(
                workflows,
                "workspace_mutation_lock",
                side_effect=WorkspaceMutationUnavailable(),
            ):
                res = client.post(url, headers=auth_headers(user0))
    assert res.status_code == expected_status_code
    assert res.json["message"]
    rwc_mock.api.open_interactive_session.assert_not_called()


def test_open_interactive_session_of_an_unknown_workflow_answers_404(
    app, user0, auth_headers
):
    """Answer 404 for an unknown workflow, without asking the controller."""
    from reana_server.rest import workflows

    rwc_mock = _controller_opening_sessions()
    with app.test_client() as client, patch.object(
        workflows, "current_rwc_api_client", rwc_mock
    ):
        res = client.post(
            url_for(
                "workflows.open_interactive_session",
                workflow_id_or_name="unknown-workflow",
                interactive_session_type="jupyter",
            ),
            headers=auth_headers(user0),
        )
    assert res.status_code == 404
    assert "does not exist" in res.json["message"]
    rwc_mock.api.open_interactive_session.assert_not_called()


def test_open_interactive_session_relays_controller_conflicts(
    app, user0, auth_headers, sample_serial_workflow_in_db
):
    """Relay the conflict of a workflow that the controller is modifying."""
    from reana_server.rest import workflows

    message = "Workflow sample_serial_workflow_1.1 is being modified. Please try again."
    response = Mock(status_code=409)
    response.json.return_value = {"message": message}
    rwc_mock = Mock()
    rwc_mock.api.open_interactive_session.return_value.result.side_effect = (
        HTTPConflict(response)
    )
    with app.test_client() as client, patch.object(
        workflows, "current_rwc_api_client", rwc_mock
    ):
        res = client.post(
            url_for(
                "workflows.open_interactive_session",
                workflow_id_or_name=str(sample_serial_workflow_in_db.id_),
                interactive_session_type="jupyter",
            ),
            headers=auth_headers(user0),
        )
    assert res.status_code == 409
    assert res.json == {"message": message}


@pytest.mark.parametrize(("expected_status_code"), [200])
def test_close_interactive_session(
    app,
    user0,
    sample_serial_workflow_in_db,
    expected_status_code,
    auth_headers,
):
    """Test close an interactive session."""
    with app.test_client() as client:
        with patch(
            "reana_server.rest.workflows.current_rwc_api_client",
            make_mock_api_client("reana-workflow-controller")(),
        ):
            res = client.post(
                url_for(
                    "workflows.close_interactive_session",
                    workflow_id_or_name=sample_serial_workflow_in_db.id_,
                ),
                headers=auth_headers(user0),
            )
            assert res.status_code == expected_status_code


def test_get_interactive_session_secret(
    app, session, user0, auth_headers, sample_serial_workflow_in_db
):
    """Only the workflow owner can retrieve an active session secret."""
    interactive_session = InteractiveSession(
        name="run-session-secret",
        path="/session/path",
        owner_id=user0.id_,
        status=RunStatus.created,
        session_secret="notebook-secret",
    )
    sample_serial_workflow_in_db.sessions.append(interactive_session)
    session.commit()
    endpoint = url_for(
        "workflows.get_interactive_session_secret",
        workflow_id_or_name=sample_serial_workflow_in_db.id_,
    )

    with app.test_client() as client:
        response = client.get(endpoint, headers=auth_headers(user0))

    assert response.status_code == 200
    assert response.json == {
        "path": "/session/path",
        "session_secret": "notebook-secret",
    }


def test_get_workflows_optionally_includes_owned_session_secrets(
    app, session, user0, user1, auth_headers, sample_serial_workflow_in_db
):
    """Interactive listings can fetch all owned launch secrets in one request."""
    interactive_session = InteractiveSession(
        name="listed-session-secret",
        path="/session/path",
        owner_id=user0.id_,
        status=RunStatus.created,
        session_secret="notebook-secret",
    )
    sample_serial_workflow_in_db.sessions.append(interactive_session)
    session.commit()
    workflow_item = {
        "id": str(sample_serial_workflow_in_db.id_),
        "name": sample_serial_workflow_in_db.name,
        "session_uri": "/session/path",
    }
    mock_http_response = Mock(status_code=200)
    mock_api_client = make_mock_api_client("reana-workflow-controller")(
        {"items": [workflow_item]}, mock_http_response
    )

    with app.test_client() as client, patch(
        "reana_server.rest.workflows.current_rwc_api_client", mock_api_client
    ):
        response_without_secrets = client.get(
            url_for("workflows.get_workflows"),
            headers=auth_headers(user0),
            query_string={"type": "interactive"},
        )
        response_with_secrets = client.get(
            url_for("workflows.get_workflows"),
            headers=auth_headers(user0),
            query_string={
                "type": "interactive",
                "include_session_secrets": "true",
            },
        )
        shared_response_with_secrets = client.get(
            url_for("workflows.get_workflows"),
            headers=auth_headers(user1),
            query_string={
                "type": "interactive",
                "include_session_secrets": "true",
            },
        )

    assert "session_secret" not in response_without_secrets.json["items"][0]
    assert response_with_secrets.json["items"][0]["session_secret"] == (
        "notebook-secret"
    )
    assert "session_secret" not in shared_response_with_secrets.json["items"][0]


def test_get_interactive_session_secret_requires_owner(
    app, user1, auth_headers, sample_serial_workflow_in_db
):
    """A different authenticated user cannot retrieve the secret."""
    endpoint = url_for(
        "workflows.get_interactive_session_secret",
        workflow_id_or_name=sample_serial_workflow_in_db.id_,
    )

    with app.test_client() as client:
        response = client.get(endpoint, headers=auth_headers(user1))

    assert response.status_code == 403


def test_get_interactive_session_secret_without_session_returns_404(
    app, user0, auth_headers, sample_serial_workflow_in_db
):
    """The endpoint reports when no open interactive session exists."""
    endpoint = url_for(
        "workflows.get_interactive_session_secret",
        workflow_id_or_name=sample_serial_workflow_in_db.id_,
    )

    with app.test_client() as client:
        response = client.get(endpoint, headers=auth_headers(user0))

    assert response.status_code == 404


def test_get_workflow_retention_rules(app, user0, auth_headers):
    """Test get_workflow_retention_rules."""
    endpoint_url = url_for(
        "workflows.get_workflow_retention_rules", workflow_id_or_name="workflow"
    )
    with app.test_client() as client:
        # Token not provided
        res = client.get(endpoint_url)
        assert res.status_code == 401

        # Token not valid
        res = client.get(
            endpoint_url, headers={"Authorization": "Bearer invalid_token"}
        )
        assert res.status_code == 401

        # Test that status code is propagated from r-w-controller
        status_code = 404
        mock_response = {"message": "error"}
        mock_http_response = Mock(status_code=status_code)
        with patch(
            "reana_server.rest.workflows.current_rwc_api_client",
            make_mock_api_client("reana-workflow-controller")(
                mock_response, mock_http_response
            ),
        ):
            res = client.get(endpoint_url, query_string={}, headers=auth_headers(user0))
            assert res.status_code == status_code
            assert "message" in res.json


def test_prune_workspace(app, user0, sample_serial_workflow_in_db, auth_headers):
    """Test prune_workspace."""
    endpoint_url = url_for(
        "workflows.prune_workspace",
        workflow_id_or_name=sample_serial_workflow_in_db.id_,
    )
    with app.test_client() as client:
        # Test token not provided
        res = client.post(endpoint_url)
        assert res.status_code == 401

        # Test invalid token
        res = client.post(
            endpoint_url, headers={"Authorization": "Bearer invalid_token"}
        )
        assert res.status_code == 401

        # Test invalid workflow name
        res = client.post(
            url_for(
                "workflows.prune_workspace",
                workflow_id_or_name="invalid_wf",
            ),
            headers=auth_headers(user0),
        )
        assert res.status_code == 403

        # Test normal behaviour
        status_code = 200
        res = client.post(endpoint_url, query_string={}, headers=auth_headers(user0))
        assert res.status_code == status_code
        assert "The workspace has been correctly pruned." in res.json["message"]

        res = client.post(
            endpoint_url,
            query_string={
                "include_inputs": True,
                "include_outputs": True,
            },
            headers=auth_headers(user0),
        )
        assert res.status_code == status_code
        assert "The workspace has been correctly pruned." in res.json["message"]


@pytest.mark.parametrize(
    "include_inputs, include_outputs, expected_files",
    [
        (False, False, {"input.txt", "output.txt"}),
        (True, False, {"output.txt"}),
        (False, True, {"input.txt"}),
        (True, True, set()),
    ],
)
def test_prune_workspace_include_inputs_outputs(
    app,
    user0,
    sample_serial_workflow_in_db,
    auth_headers,
    include_inputs,
    include_outputs,
    expected_files,
):
    """Test that prune_workspace honours its query-string flags."""
    workflow = sample_serial_workflow_in_db
    workflow.reana_specification = {
        **workflow.reana_specification,
        "inputs": {"files": ["input.txt"]},
        "outputs": {"files": ["output.txt"]},
    }
    os.makedirs(workflow.workspace_path, exist_ok=True)
    for name in ("input.txt", "output.txt", "other.txt"):
        with open(os.path.join(workflow.workspace_path, name), "w") as f:
            f.write(name)

    with app.test_client() as client:
        res = client.post(
            url_for("workflows.prune_workspace", workflow_id_or_name=workflow.id_),
            query_string={
                "include_inputs": include_inputs,
                "include_outputs": include_outputs,
            },
            headers=auth_headers(user0),
        )
    assert res.status_code == 200
    assert set(os.listdir(workflow.workspace_path)) == expected_files


@pytest.fixture
def pruned_workflow(session, user0, sample_serial_workflow_in_db):
    """Return a workflow, a restarted run sharing its workspace, and their usage.

    The quota rows of both runs and of their owner record the usage of the
    workspace before pruning it. Pruning removes ``data.bin``.
    """
    from reana_db.models import ResourceType, UserResource
    from reana_db.utils import get_default_quota_resource
    from reana_server.rest.workflows import _measure_workspace_disk_usage

    workflow = sample_serial_workflow_in_db
    workflow.reana_specification = {
        **workflow.reana_specification,
        "inputs": {"files": ["input.txt"]},
        "outputs": {"files": ["output.txt"]},
    }
    restarted_run = Workflow(
        id_=uuid4(),
        name=workflow.name,
        owner_id=user0.id_,
        reana_specification=workflow.reana_specification,
        type_=workflow.type_,
        workspace_path=workflow.workspace_path,
    )
    session.add_all([workflow, restarted_run])
    shutil.rmtree(workflow.workspace_path, ignore_errors=True)
    os.makedirs(workflow.workspace_path)
    for name, size in (("input.txt", 10), ("output.txt", 10), ("data.bin", 256000)):
        with open(os.path.join(workflow.workspace_path, name), "wb") as f:
            f.write(b"x" * size)
    usage_before = _measure_workspace_disk_usage(workflow.workspace_path)

    disk = get_default_quota_resource(ResourceType.disk.name)
    for run in (workflow, restarted_run):
        session.add(
            WorkflowResource(
                workflow_id=run.id_, resource_id=disk.id_, quota_used=usage_before
            )
        )
    user_resource = (
        session.query(UserResource)
        .filter_by(user_id=user0.id_, resource_id=disk.id_)
        .one_or_none()
    )
    if user_resource is None:
        user_resource = UserResource(user_id=user0.id_, resource_id=disk.id_)
        session.add(user_resource)
    user_resource.quota_used = usage_before
    session.commit()
    return workflow, restarted_run, usage_before


def _disk_usage_of(session, user, *runs):
    """Return the recorded disk usage of the given runs and of their owner."""
    from reana_db.models import ResourceType, UserResource
    from reana_db.utils import get_default_quota_resource

    session.expire_all()
    disk = get_default_quota_resource(ResourceType.disk.name)
    usage = [
        session.query(WorkflowResource)
        .filter_by(workflow_id=run.id_, resource_id=disk.id_)
        .one()
        .quota_used
        for run in runs
    ]
    usage.append(
        session.query(UserResource)
        .filter_by(user_id=user.id_, resource_id=disk.id_)
        .one()
        .quota_used
    )
    return usage


def _prune(app, workflow, auth_headers, user):
    with app.test_client() as client:
        return client.post(
            url_for("workflows.prune_workspace", workflow_id_or_name=workflow.id_),
            headers=auth_headers(user),
        )


def test_prune_workspace_updates_disk_quota(
    app, session, user0, pruned_workflow, auth_headers
):
    """Prune updates the disk usage with the default quota update policy."""
    from reana_server.rest.workflows import _measure_workspace_disk_usage

    workflow, restarted_run, usage_before = pruned_workflow
    res = _prune(app, workflow, auth_headers, user0)

    assert res.status_code == 200
    assert res.json["message"] == "The workspace has been correctly pruned."
    assert sorted(os.listdir(workflow.workspace_path)) == ["input.txt", "output.txt"]
    usage_after = _measure_workspace_disk_usage(workflow.workspace_path)
    assert usage_after < usage_before
    # Both runs record the new usage, and the owner counts the workspace once.
    assert _disk_usage_of(session, user0, workflow, restarted_run) == [usage_after] * 3


def test_prune_workspace_measures_once_with_time_limit(
    app, session, user0, pruned_workflow, auth_headers
):
    """Prune measures the workspace only once, and with a time limit."""
    from reana_server.config import PRUNE_DISK_USAGE_TIMEOUT

    workflow, restarted_run, usage_before = pruned_workflow
    with patch(
        "reana_server.rest.workflows.subprocess.run", wraps=subprocess.run
    ) as run:
        res = _prune(app, workflow, auth_headers, user0)

    assert res.status_code == 200
    run.assert_called_once()
    assert run.call_args.args[0][0] == "du"
    assert run.call_args.kwargs["timeout"] == PRUNE_DISK_USAGE_TIMEOUT
    assert run.call_args.kwargs["check"] is True


def test_measure_workspace_disk_usage_of_missing_workspace(tmp_path):
    """A workspace that cannot be measured is not reported as empty."""
    from reana_server.rest.workflows import _measure_workspace_disk_usage

    assert _measure_workspace_disk_usage(str(tmp_path / "missing")) is None
    (tmp_path / "data.bin").write_bytes(b"x" * 8192)
    assert _measure_workspace_disk_usage(str(tmp_path)) >= 8192


def _failing_quota_update(failure):
    """Return a patch that makes the quota update after a prune fail."""
    if failure == "measurement-timeout":
        return patch(
            "reana_server.rest.workflows.subprocess.run",
            side_effect=TimeoutExpired("du", 10),
        )
    if failure == "measurement-error":
        # For example, a workspace that the server cannot read.
        return patch(
            "reana_server.rest.workflows.subprocess.run",
            side_effect=CalledProcessError(1, "du"),
        )
    # A resource that does not exist makes the database refuse the new quota
    # row of the restarted run, which leaves the session in a failed state.
    return patch(
        "reana_server.rest.workflows.get_default_quota_resource",
        return_value=Mock(id_=uuid4()),
    )


QUOTA_UPDATE_FAILURES = ["measurement-timeout", "measurement-error", "database-error"]


@pytest.mark.parametrize("failure", QUOTA_UPDATE_FAILURES)
def test_prune_workspace_reports_failed_quota_update(
    app, session, user0, pruned_workflow, auth_headers, failure
):
    """A prune that deleted its files succeeds, even if the quota update fails."""
    from reana_db.models import ResourceType
    from reana_db.utils import get_default_quota_resource

    workflow, restarted_run, usage_before = pruned_workflow
    workflow_id = str(workflow.id_)
    disk = get_default_quota_resource(ResourceType.disk.name)
    session.query(WorkflowResource).filter_by(
        workflow_id=restarted_run.id_, resource_id=disk.id_
    ).delete()
    session.commit()
    with _failing_quota_update(failure):
        res = _prune(app, workflow, auth_headers, user0)

    assert res.status_code == 200
    assert "could not be updated yet" in res.json["message"]
    assert res.json["workflow_id"] == workflow_id
    assert "data.bin" not in os.listdir(workflow.workspace_path)
    assert _disk_usage_of(session, user0, workflow) == [usage_before] * 2


@pytest.mark.parametrize("failure", [None] + QUOTA_UPDATE_FAILURES)
def test_prune_workspace_partial_failure_updates_quota(
    app, session, user0, pruned_workflow, auth_headers, failure
):
    """A prune failing halfway updates the quota if possible, and reports its error."""
    from contextlib import nullcontext

    from reana_server.deleter import Deleter
    from reana_server.rest.workflows import _measure_workspace_disk_usage

    workflow, restarted_run, usage_before = pruned_workflow
    if failure == "database-error":
        from reana_db.models import ResourceType
        from reana_db.utils import get_default_quota_resource

        disk = get_default_quota_resource(ResourceType.disk.name)
        session.query(WorkflowResource).filter_by(
            workflow_id=restarted_run.id_, resource_id=disk.id_
        ).delete()
        session.commit()
    delete_files = Deleter.delete_files
    calls = []

    def delete_data_then_fail(self, which_to_keep, file_or_dir):
        calls.append(file_or_dir)
        if len(calls) > 1:
            raise OSError("Permission denied")
        os.remove(os.path.join(workflow.workspace_path, "data.bin"))
        return delete_files(self, which_to_keep, file_or_dir)

    with patch.object(Deleter, "delete_files", delete_data_then_fail), (
        _failing_quota_update(failure) if failure else nullcontext()
    ):
        res = _prune(app, workflow, auth_headers, user0)

    assert res.status_code == 500
    assert res.json["message"] == "Permission denied"
    assert "data.bin" not in os.listdir(workflow.workspace_path)
    if failure:
        assert _disk_usage_of(session, user0, workflow) == [usage_before] * 2
    else:
        usage_after = _measure_workspace_disk_usage(workflow.workspace_path)
        assert usage_after < usage_before
        assert (
            _disk_usage_of(session, user0, workflow, restarted_run) == [usage_after] * 3
        )


def test_gitlab_projects(app: Flask, user0, auth_headers):
    """Test fetching of GitLab projects."""
    with app.test_client() as client:
        # token not provided
        res = client.get("/api/gitlab/projects")
        assert res.status_code == 401

        # invalid REANA token
        res = client.get(
            "/api/gitlab/projects", headers={"Authorization": "Bearer invalid"}
        )
        assert res.status_code == 401

        # missing GitLab token
        fetch_mock = Mock()
        fetch_mock.return_value = UserSecrets(
            user_id=str(user0.id_),
            k8s_secret_name="k8s_secret_name",
        )
        with patch(
            "reana_commons.k8s.secrets.UserSecretsStore.fetch",
            fetch_mock,
        ):
            res = client.get(
                "/api/gitlab/projects",
                headers=auth_headers(user0),
            )
            assert res.status_code == 401

        # normal behaviour
        mock_response_projects = Mock()
        mock_response_projects.headers = {
            "x-prev-page": "3",
            "x-next-page": "",
            "x-page": "4",
            "x-total": "100",
            "x-per-page": "20",
        }
        mock_response_projects.ok = True
        mock_response_projects.status_code = 200
        mock_response_projects.json.return_value = [
            {
                "id": 123,
                "path_with_namespace": "abcd",
                "web_url": "url",
                "name": "qwerty",
            }
        ]

        mock_response_webhook = Mock()
        mock_response_webhook.ok = True
        mock_response_webhook.status_code = 200
        mock_response_webhook.links = {}
        mock_response_webhook.json.return_value = [
            {"id": 1234, "url": "wrong_url"},
            {
                "id": 456,
                "url": "http://localhost:5000/api/workflows",
            },
        ]

        mock_requests_get = Mock()
        mock_requests_get.side_effect = [mock_response_projects, mock_response_webhook]

        mock_fetch = Mock()
        mock_fetch.return_value = UserSecrets(
            user_id=str(user0.id_),
            k8s_secret_name="gitlab_token",
            secrets=[
                Secret(name="gitlab_access_token", type_="env", value="gitlab_token")
            ],
        )
        with patch(
            "reana_server.gitlab_client.GitLabClient._request", mock_requests_get
        ), patch(
            "reana_commons.k8s.secrets.UserSecretsStore.fetch",
            mock_fetch,
        ):
            res = client.get(
                "/api/gitlab/projects",
                headers=auth_headers(user0),
            )

        assert res.status_code == 200
        assert res.json["has_prev"]
        assert not res.json["has_next"]
        assert res.json["total"] == 100
        assert len(res.json["items"]) == 1
        assert res.json["items"][0]["id"] == 123
        assert res.json["items"][0]["name"] == "qwerty"
        assert res.json["items"][0]["url"] == "url"
        assert res.json["items"][0]["path"] == "abcd"
        assert res.json["items"][0]["hook_id"] == 456


def test_new_gitlab_webhook_uses_dedicated_secret(app, session, user0, auth_headers):
    """New hooks never reuse a legacy REANA access token."""
    gitlab_client = Mock()
    gitlab_client.create_webhook.return_value.json.return_value = {"id": 42}

    with app.test_client() as client, patch(
        "reana_server.rest.gitlab.GitLabClient.from_k8s_secret",
        return_value=gitlab_client,
    ):
        response = client.post(
            "/api/gitlab/webhook",
            json={"project_id": "project-1"},
            headers=auth_headers(user0),
        )

    assert response.status_code == 201
    session.refresh(user0)
    assert user0.gitlab_webhook_secret
    assert user0.gitlab_webhook_secret_expires_at > datetime.utcnow()
    webhook_config = gitlab_client.create_webhook.call_args.args[1]
    assert webhook_config["token"] == user0.gitlab_webhook_secret
    # The delegated secret is delivered over a TLS-verified channel by default.
    assert webhook_config["enable_ssl_verification"] is True


def test_gitlab_webhook_ssl_verification_can_be_disabled_for_dev(
    app, session, user0, auth_headers
):
    """Self-signed development installs may opt out of webhook SSL verification."""
    gitlab_client = Mock()
    gitlab_client.create_webhook.return_value.json.return_value = {"id": 7}

    app.config["REANA_GITLAB_WEBHOOK_SSL_VERIFICATION"] = False
    with app.test_client() as client, patch(
        "reana_server.rest.gitlab.GitLabClient.from_k8s_secret",
        return_value=gitlab_client,
    ):
        response = client.post(
            "/api/gitlab/webhook",
            json={"project_id": "project-1"},
            headers=auth_headers(user0),
        )

    assert response.status_code == 201
    webhook_config = gitlab_client.create_webhook.call_args.args[1]
    assert webhook_config["enable_ssl_verification"] is False


def test_first_webhook_enables_install_the_persisted_secret(
    app, session, user0, auth_headers
):
    """A later first-time enable installs the stored secret, not its own.

    The user row is locked while the secret is created, so under concurrency a
    losing first enable reuses the winner's persisted secret rather than
    installing a fresh value REANA would reject. Sequentially this is observable
    as: the second enable never generates a new secret and installs the first.
    """
    gitlab_client = Mock()
    gitlab_client.create_webhook.return_value.json.side_effect = [
        {"id": 1},
        {"id": 2},
    ]

    with app.test_client() as client, patch(
        "reana_server.rest.gitlab.GitLabClient.from_k8s_secret",
        return_value=gitlab_client,
    ), patch(
        "reana_server.rest.gitlab.secrets.token_urlsafe",
        side_effect=["winning-secret", "losing-secret"],
    ):
        first = client.post(
            "/api/gitlab/webhook",
            json={"project_id": "project-1"},
            headers=auth_headers(user0),
        )
        second = client.post(
            "/api/gitlab/webhook",
            json={"project_id": "project-2"},
            headers=auth_headers(user0),
        )

    assert first.status_code == 201
    assert second.status_code == 201
    session.refresh(user0)
    tokens = [
        call.args[1]["token"] for call in gitlab_client.create_webhook.call_args_list
    ]
    # Both projects were configured with the single persisted secret; the second
    # enable never installed its own "losing-secret".
    assert tokens == ["winning-secret", "winning-secret"]
    assert user0.gitlab_webhook_secret == "winning-secret"


def test_concurrent_first_webhook_enables_serialize_on_one_secret(
    app, session, user0, auth_headers
):
    """Two truly concurrent first-time enables must not install different secrets.

    Unlike the sequential test above (which only proves the *outcome* of two
    calls made one after another), this fires two real threads through the
    Flask test client, synchronized with a barrier so both reach
    ``get_or_create_bearer_secret``'s row lock at the same time -- proving
    the lock actually serializes concurrent database transactions, not just
    that the code reads correctly in isolation.
    """
    from reana_server.rest import gitlab as gitlab_module

    gitlab_client = Mock()
    gitlab_client.create_webhook.return_value.json.side_effect = [
        {"id": 1},
        {"id": 2},
    ]
    # Link the identity and mint the header once up front, outside the race:
    # auth_headers() itself writes to the DB on first use, and the point of
    # this test is to race the webhook-secret creation, not identity linking.
    headers = auth_headers(user0)

    entry_barrier = Barrier(2)
    real_get_or_create_bearer_secret = gitlab_module.get_or_create_bearer_secret

    def _synchronized_get_or_create_bearer_secret(*args, **kwargs):
        entry_barrier.wait(timeout=10)
        return real_get_or_create_bearer_secret(*args, **kwargs)

    def _enable(project_id):
        with app.test_client() as client:
            return client.post(
                "/api/gitlab/webhook",
                json={"project_id": project_id},
                headers=headers,
            )

    with patch(
        "reana_server.rest.gitlab.GitLabClient.from_k8s_secret",
        return_value=gitlab_client,
    ), patch.object(
        gitlab_module,
        "get_or_create_bearer_secret",
        new=_synchronized_get_or_create_bearer_secret,
    ):
        with ThreadPoolExecutor(max_workers=2) as executor:
            responses = list(executor.map(_enable, ["project-1", "project-2"]))

    assert [response.status_code for response in responses] == [201, 201]
    session.refresh(user0)
    tokens = [
        call.args[1]["token"] for call in gitlab_client.create_webhook.call_args_list
    ]
    # Both concurrent enables installed the same secret -- whichever one won
    # the row lock -- not two different, independently generated values.
    assert tokens[0] == tokens[1] == user0.gitlab_webhook_secret


def test_gitlab_webhook_token_status_and_renewal(app, session, user0, auth_headers):
    """Renewal extends authorization without rotating the shared secret."""
    user0.gitlab_webhook_secret = "existing-webhook-secret"
    user0.gitlab_webhook_secret_expires_at = datetime.utcnow() - timedelta(days=1)
    session.commit()

    app.config["REANA_GITLAB_WEBHOOK_SECRET_MAX_LIFETIME"] = 3600
    with app.test_client() as client:
        status = client.get("/api/gitlab/webhook-token", headers=auth_headers(user0))
        renewed = client.put("/api/gitlab/webhook-token", headers=auth_headers(user0))

    assert status.status_code == 200
    assert status.json["configured"]
    assert status.json["expired"]
    assert renewed.status_code == 200
    assert renewed.json["configured"]
    assert not renewed.json["expired"]
    assert renewed.json["max_lifetime_seconds"] == 3600
    # Renewing an already-expired authorization warns that GitLab may have
    # auto-disabled affected webhooks, since REANA cannot detect or repair
    # that on its own.
    assert "may have" in renewed.json["message"]
    session.refresh(user0)
    assert user0.gitlab_webhook_secret == "existing-webhook-secret"
    assert (
        datetime.utcnow() + timedelta(minutes=59)
        < (user0.gitlab_webhook_secret_expires_at)
        < datetime.utcnow() + timedelta(minutes=61)
    )


def test_gitlab_webhook_token_renewal_of_still_valid_secret_has_no_warning(
    app, session, user0, auth_headers
):
    """Renewing before expiry never had a chance to be auto-disabled."""
    user0.gitlab_webhook_secret = "existing-webhook-secret"
    user0.gitlab_webhook_secret_expires_at = datetime.utcnow() + timedelta(days=1)
    session.commit()

    with app.test_client() as client:
        renewed = client.put("/api/gitlab/webhook-token", headers=auth_headers(user0))

    assert renewed.status_code == 200
    assert "message" not in renewed.json


def test_gitlab_webhook_token_first_renewal_of_never_expiring_secret_warns(
    app, session, user0, auth_headers
):
    """A pre-expiry-enforcement secret with no expiry is fail-closed too.

    Its first renewal must warn the same way an ordinarily-expired one
    does, since it was equally rejecting deliveries until now.
    """
    user0.gitlab_webhook_secret = "existing-webhook-secret"
    user0.gitlab_webhook_secret_expires_at = None
    session.commit()

    with app.test_client() as client:
        renewed = client.put("/api/gitlab/webhook-token", headers=auth_headers(user0))

    assert renewed.status_code == 200
    assert "may have" in renewed.json["message"]


def test_gitlab_webhook_token_renewal_does_not_call_gitlab(
    app, session, user0, auth_headers
):
    """User-wide renewal leaves disabled-hook recovery to GitLab's UI."""
    user0.gitlab_webhook_secret = "existing-webhook-secret"
    user0.gitlab_webhook_secret_expires_at = datetime.utcnow() - timedelta(days=1)
    session.commit()

    with app.test_client() as client, patch(
        "reana_server.rest.gitlab.GitLabClient.from_k8s_secret"
    ) as from_k8s_secret:
        renewed = client.put("/api/gitlab/webhook-token", headers=auth_headers(user0))

    assert renewed.status_code == 200
    from_k8s_secret.assert_not_called()


def test_gitlab_webhook_token_renewal_requires_existing_secret(
    app, user0, auth_headers
):
    """Renewal cannot mint a capability before a webhook is configured."""
    with app.test_client() as client:
        response = client.put("/api/gitlab/webhook-token", headers=auth_headers(user0))
    assert response.status_code == 404


def test_gitlab_webhook_token_renewal_requires_current_role(
    app, session, user0, auth_headers
):
    """A revoked user cannot extend the delegated webhook capability."""
    expired_at = datetime.utcnow() - timedelta(days=1)
    user0.gitlab_webhook_secret = "existing-webhook-secret"
    user0.gitlab_webhook_secret_expires_at = expired_at
    session.commit()

    with app.test_client() as client:
        response = client.put(
            "/api/gitlab/webhook-token",
            headers=auth_headers(user0, roles=()),
        )

    assert response.status_code == 403
    session.refresh(user0)
    assert user0.gitlab_webhook_secret_expires_at == expired_at


def test_new_gitlab_webhook_rejects_expired_authorization(
    app, session, user0, auth_headers
):
    """Creating another hook does not implicitly renew the shared capability."""
    user0.gitlab_webhook_secret = "expired-webhook-secret"
    user0.gitlab_webhook_secret_expires_at = datetime.utcnow() - timedelta(seconds=1)
    session.commit()
    gitlab_client = Mock()

    with app.test_client() as client, patch(
        "reana_server.rest.gitlab.GitLabClient.from_k8s_secret",
        return_value=gitlab_client,
    ):
        response = client.post(
            "/api/gitlab/webhook",
            json={"project_id": "project-1"},
            headers=auth_headers(user0),
        )

    assert response.status_code == 409
    gitlab_client.create_webhook.assert_not_called()


@pytest.mark.parametrize(
    "method, url, request_kwargs, message",
    [
        (
            "get",
            "/api/workflows",
            {"query_string": {"size": "abc"}},
            "Field 'size': Not a valid integer.",
        ),
        (
            "get",
            "/api/gitlab/projects",
            {"query_string": {"page": "0"}},
            "Field 'page': Must be greater than or equal to 1.",
        ),
        (
            "post",
            "/api/workflows/my-workflow/share",
            {"json": {}},
            "Field 'user_email_to_share_with': Missing data for required field.",
        ),
        (
            "post",
            "/api/workflows/my-workflow/share",
            {"json": {"user_email_to_share_with": "a@b.org", "unknown": 1}},
            "Field 'unknown': Unknown field.",
        ),
    ],
)
def test_invalid_arguments_return_400_with_message(
    app, user0, auth_headers, method, url, request_kwargs, message
):
    """Argument-validation failures always answer 400 with a flat message.

    The requests go through the real application factory, so this pins the
    response clients see whenever webargs rejects query or JSON arguments.
    """
    with app.test_client() as client:
        res = getattr(client, method)(
            url, headers=auth_headers(user0), **request_kwargs
        )

    assert res.status_code == 400
    assert res.content_type == "application/json"
    assert res.json == {"message": message}


def _get_workflow_diff(app, user0, auth_headers, query, reply=None):
    """Request a diff through a real controller client; return both."""
    from reana_commons.api_client import BaseAPIClient

    http_client = Mock()
    http_client.request.return_value.result.return_value = (
        reply
        or {
            "reana_specification": {},
            "workspace_listing": "",
            "workspace_warnings": [],
        },
        Mock(status_code=200),
    )
    rwc_client = BaseAPIClient(
        "reana-workflow-controller",
        http_client=http_client,
        server_url="http://reana-workflow-controller",
    )._client
    with app.test_client() as client, patch(
        "reana_server.rest.workflows.current_rwc_api_client", rwc_client
    ):
        res = client.get(
            url_for(
                "workflows.get_workflow_diff",
                workflow_id_or_name_a="a",
                workflow_id_or_name_b="b",
            ),
            headers=auth_headers(user0),
            query_string=query,
        )
    return res, http_client


@pytest.mark.parametrize(
    "workspace_listing, workspace_warnings",
    [
        ("Only in myanalysis.1: code\n", []),
        (
            "Only in myanalysis.1: code\n",
            ["Cannot compare myanalysis.1/a and myanalysis.2/a: Permission denied."],
        ),
        (None, ["Workspace of myanalysis.2 does not exist."]),
    ],
    ids=["complete", "incomplete", "not compared"],
)
def test_get_workflow_diff_relays_structured_reply(
    app, user0, auth_headers, workspace_listing, workspace_warnings
):
    """The diff reply reaches the client as JSON, unchanged."""
    reply = {
        "reana_specification": {
            "inputs": [
                "@@ -1 +1 @@",
                "-{'parameters': {'nevents': 100000}}",
                "+{'parameters': {'nevents': 200000}}",
            ],
            "workflow": [],
        },
        "workspace_listing": workspace_listing,
        "workspace_warnings": workspace_warnings,
    }
    res, _ = _get_workflow_diff(app, user0, auth_headers, {}, reply=reply)
    assert res.status_code == 200
    assert res.json == reply


@pytest.mark.parametrize(
    "query, expected_context_lines",
    [({}, "5"), ({"context_lines": "2"}, "2")],
)
def test_get_workflow_diff_forwards_context_lines(
    app, user0, auth_headers, query, expected_context_lines
):
    """The diff request passes the controller's request validation."""
    res, http_client = _get_workflow_diff(app, user0, auth_headers, query)
    assert res.status_code == 200
    request_params = http_client.request.call_args.args[0]
    assert request_params["params"]["context_lines"] == expected_context_lines


@pytest.mark.parametrize(
    "brief, expected",
    [(None, "false"), ("true", "true"), ("TRUE", "true"), ("False", "false")],
)
def test_get_workflow_diff_forwards_brief(app, user0, auth_headers, brief, expected):
    """``brief`` accepts ``true`` and ``false`` in any letter case."""
    query = {} if brief is None else {"brief": brief}
    res, http_client = _get_workflow_diff(app, user0, auth_headers, query)
    assert res.status_code == 200
    request_params = http_client.request.call_args.args[0]
    # bravado sends boolean query parameters as "true" and "false".
    assert request_params["params"]["brief"] == expected


@pytest.mark.parametrize("brief", ["0", "1", "null", "yes", ""])
def test_get_workflow_diff_rejects_invalid_brief(app, user0, auth_headers, brief):
    """Other ``brief`` values answer 400 without calling the controller."""
    res, http_client = _get_workflow_diff(app, user0, auth_headers, {"brief": brief})
    assert res.status_code == 400
    assert res.json == {"message": "Field 'brief': Not a valid boolean."}
    http_client.request.assert_not_called()


@pytest.mark.parametrize(
    "controller_reply",
    [{}, {"logs": None}, {"logs": '{"job_logs": {}}'}],
    ids=["absent", "null", "string"],
)
def test_get_workflow_status_omits_logs(app, user0, auth_headers, controller_reply):
    """The status reply has no logs, whatever the controller sends."""
    reply = {
        "id": "4e576cf9-a946-4346-9cde-7712f8dcbb3f",
        "name": "mytest.1",
        "created": "2018-10-29T12:50:12",
        "status": "running",
        "user": str(user0.id_),
        "progress": {"current_command": None, "current_step_name": None},
        **controller_reply,
    }
    rwc_mock = Mock()
    rwc_mock.api.get_workflow_status.return_value.result.return_value = (
        dict(reply),
        Mock(status_code=200),
    )
    with app.test_client() as client, patch(
        "reana_server.rest.workflows.current_rwc_api_client", rwc_mock
    ):
        res = client.get(
            url_for("workflows.get_workflow_status", workflow_id_or_name="mytest.1"),
            headers=auth_headers(user0),
        )
    assert res.status_code == 200
    reply.pop("logs", None)
    assert res.json == reply
