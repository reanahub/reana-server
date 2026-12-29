# -*- coding: utf-8 -*-
#
# This file is part of REANA.
# Copyright (C) 2026 CERN.
#
# REANA is free software; you can redistribute it and/or modify it
# under the terms of the MIT License; see LICENSE file for more details.

"""Test the workflow status changes of REANA-Server."""

import json
import os
import threading
import time

import pytest
from flask import current_app, url_for
from mock import patch
from reana_db.models import RunStatus, WorkflowStatusTransitionError
from reana_db.utils import lock_workflow
from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError

from reana_server.rest.workflows import (
    _compensate_failed_restart,
    _compensate_failed_workflow_create,
)
from reana_server.utils import mark_workflow_deleted, publish_workflow_submission


def _engine(uri=None):
    """Return a database engine with connections of its own."""
    return create_engine(uri or current_app.config["SQLALCHEMY_DATABASE_URI"])


def _stored_status(workflow_id):
    """Return the committed status of a workflow."""
    engine = _engine()
    try:
        with engine.connect() as connection:
            return connection.execute(
                text("SELECT status FROM __reana.workflow WHERE id_ = :id"),
                {"id": str(workflow_id)},
            ).scalar_one()
    finally:
        engine.dispose()


def _store_status(workflow_id, status):
    """Store a workflow status through a connection of its own."""
    engine = _engine()
    try:
        with engine.begin() as connection:
            connection.execute(
                text("UPDATE __reana.workflow SET status = :status WHERE id_ = :id"),
                {"status": status.name, "id": str(workflow_id)},
            )
    finally:
        engine.dispose()


def _status_stored_before_locking(status):
    """Patch the queueing lock to store a status meanwhile, just before it."""

    def store_then_lock(workflow):
        _store_status(workflow.id_, status)
        return lock_workflow(workflow)

    return patch("reana_server.utils.lock_workflow", side_effect=store_then_lock)


@patch("reana_server.utils.current_workflow_submission_publisher")
def test_queueing_stores_the_queued_status(
    publisher, session, sample_serial_workflow_in_db
):
    """Store the queued status and the compute backends of a workflow."""
    workflow = sample_serial_workflow_in_db
    publish_workflow_submission(workflow, workflow.owner_id, {})
    assert _stored_status(workflow.id_) == "queued"
    assert workflow.compute_backends == ["kubernetes"]
    publisher.publish_workflow_submission.assert_called_once()


@patch("reana_server.utils.current_workflow_submission_publisher")
def test_workflow_deleted_meanwhile_is_not_queued(
    publisher, session, sample_serial_workflow_in_db
):
    """Keep a workflow deleted meanwhile deleted, and do not submit it."""
    workflow = sample_serial_workflow_in_db
    with _status_stored_before_locking(RunStatus.deleted):
        with pytest.raises(WorkflowStatusTransitionError):
            publish_workflow_submission(workflow, workflow.owner_id, {})
    assert _stored_status(workflow.id_) == "deleted"
    publisher.publish_workflow_submission.assert_not_called()


@patch("reana_server.utils.current_workflow_submission_publisher")
def test_queueing_waits_for_a_concurrent_deletion(
    publisher, session, sample_serial_workflow_in_db
):
    """Wait for a concurrent transaction on the workflow, then see its status."""
    workflow = sample_serial_workflow_in_db
    workflow_id = workflow.id_
    locked = threading.Event()
    locking = threading.Event()
    errors = []
    uri = current_app.config["SQLALCHEMY_DATABASE_URI"]

    def delete_meanwhile():
        engine = _engine(uri)
        try:
            with engine.begin() as connection:
                connection.execute(
                    text(
                        "SELECT 1 FROM __reana.workflow WHERE id_ = :id"
                        " FOR NO KEY UPDATE"
                    ),
                    {"id": str(workflow_id)},
                )
                locked.set()
                locking.wait(10)
                # Let the queueing reach the lock before deleting.
                time.sleep(0.3)
                connection.execute(
                    text(
                        "UPDATE __reana.workflow SET status = 'deleted' WHERE id_ = :id"
                    ),
                    {"id": str(workflow_id)},
                )
        except Exception as error:
            errors.append(error)
        finally:
            locked.set()
            engine.dispose()

    def lock(workflow):
        locking.set()
        return lock_workflow(workflow)

    thread = threading.Thread(target=delete_meanwhile)
    thread.start()
    try:
        assert locked.wait(10)
        with patch("reana_server.utils.lock_workflow", side_effect=lock):
            with pytest.raises(WorkflowStatusTransitionError):
                publish_workflow_submission(workflow, workflow.owner_id, {})
    finally:
        locking.set()
        thread.join(10)
    assert not thread.is_alive()
    assert not errors
    assert _stored_status(workflow_id) == "deleted"
    publisher.publish_workflow_submission.assert_not_called()


@patch("reana_server.utils.current_workflow_submission_publisher")
def test_start_of_a_workflow_deleted_meanwhile_conflicts(
    publisher, app, session, user0, sample_serial_workflow_in_db, auth_headers
):
    """Answer a start with a conflict when the workflow was deleted meanwhile."""
    workflow = sample_serial_workflow_in_db
    with app.test_client() as client, _status_stored_before_locking(RunStatus.deleted):
        res = client.post(
            url_for("workflows.start_workflow", workflow_id_or_name=str(workflow.id_)),
            headers={**auth_headers(user0), "Content-Type": "application/json"},
            data=json.dumps({}),
        )
    assert res.status_code == 409
    assert "is already deleted" in res.json["message"]
    assert _stored_status(workflow.id_) == "deleted"
    publisher.publish_workflow_submission.assert_not_called()


@pytest.mark.parametrize(
    "status", [RunStatus.created, RunStatus.queued, RunStatus.deleted]
)
def test_failed_operation_marks_its_workflow_deleted(
    session, sample_serial_workflow_in_db, status
):
    """Mark a workflow as deleted, leaving a deleted one as it is."""
    workflow = sample_serial_workflow_in_db
    _store_status(workflow.id_, status)
    mark_workflow_deleted(workflow)
    assert _stored_status(workflow.id_) == "deleted"


_STARTED_STATUSES = [
    RunStatus.pending,
    RunStatus.running,
    RunStatus.finished,
    RunStatus.failed,
    RunStatus.stopped,
]


@pytest.mark.parametrize("status", _STARTED_STATUSES)
def test_failed_operation_keeps_a_workflow_started_meanwhile(
    session, user0, sample_serial_workflow_in_db, status
):
    """Keep the status and the workspace of a workflow started meanwhile."""
    workflow = sample_serial_workflow_in_db
    _store_status(workflow.id_, status)
    with pytest.raises(WorkflowStatusTransitionError):
        mark_workflow_deleted(workflow)
    _compensate_failed_workflow_create(workflow, user0)
    assert _stored_status(workflow.id_) == status.name
    assert os.path.isdir(workflow.workspace_path)


def test_failed_operation_keeps_the_workspace_until_the_workflow_is_deleted(
    session, user0, sample_serial_workflow_in_db
):
    """Keep the workspace while the status cannot be stored, and retry later."""
    workflow = sample_serial_workflow_in_db
    calls = []

    def fail_once_then_lock(workflow):
        calls.append(workflow)
        if len(calls) == 1:
            raise OperationalError("SELECT", {}, Exception("The database is down."))
        return lock_workflow(workflow)

    with patch(
        "reana_server.utils.lock_workflow", side_effect=fail_once_then_lock
    ), patch(
        "reana_server.rest.workflows.store_workflow_disk_quota"
    ) as store_disk_usage, patch(
        "reana_server.rest.workflows.update_users_disk_quota"
    ) as update_user_disk_usage:
        _compensate_failed_workflow_create(workflow, user0)
        assert _stored_status(workflow.id_) == "created"
        assert os.path.isdir(workflow.workspace_path)
        store_disk_usage.assert_not_called()
        update_user_disk_usage.assert_not_called()

        _compensate_failed_workflow_create(workflow, user0)
    assert _stored_status(workflow.id_) == "deleted"
    assert not os.path.exists(workflow.workspace_path)
    store_disk_usage.assert_called_once()
    update_user_disk_usage.assert_called_once()


@pytest.mark.parametrize("status", _STARTED_STATUSES)
def test_failed_restart_keeps_a_clone_started_meanwhile(
    session, sample_serial_workflow_in_db, status
):
    """Keep a restarted workflow that the scheduler started meanwhile."""
    workflow = sample_serial_workflow_in_db
    _store_status(workflow.id_, status)
    assert _compensate_failed_restart(workflow, {}) is False
    assert _stored_status(workflow.id_) == status.name


def test_failed_restart_marks_a_queued_clone_deleted(
    session, sample_serial_workflow_in_db
):
    """Mark as deleted a restarted workflow queued before its restart failed."""
    workflow = sample_serial_workflow_in_db
    _store_status(workflow.id_, RunStatus.queued)
    assert _compensate_failed_restart(workflow, {}) is True
    assert _stored_status(workflow.id_) == "deleted"
