# -*- coding: utf-8 -*-
#
# This file is part of REANA.
# Copyright (C) 2018, 2019, 2020, 2021, 2022, 2026 CERN.
#
# REANA is free software; you can redistribute it and/or modify it
# under the terms of the MIT License; see LICENSE file for more details.

"""REANA-Server Workflow Execution Scheduler."""

import base64
import json
from uuid import uuid4

import pytest
from bravado.exception import (
    HTTPBadGateway,
    HTTPConflict,
    HTTPNotFound,
    HTTPServiceUnavailable,
)
from mock import DEFAULT, Mock, patch
from sqlalchemy.exc import OperationalError

from reana_db.database import Session
from reana_db.models import RunStatus, Service, ServiceStatus, ServiceType, Workflow
from reana_db.testing.workflows import force_workflow_status

from reana_server.api_client import WorkflowSubmissionPublisher
from reana_server.config import RWC_MUTATION_CONNECT_TIMEOUT, RWC_MUTATION_READ_TIMEOUT
from reana_server.scheduler import (
    WorkflowExecutionScheduler,
    check_concurrent_workflows_limit,
)
from reana_server.workspace_mutations import (
    WorkspaceMutationConflict,
    WorkspaceMutationUnavailable,
    workspace_mutation_lock,
)


def _patch_caps(per_backend=None, k8s=30, dask_cap=5):
    """Patch the concurrency caps resolved by ``get_concurrent_workflows_cap``.

    :param per_backend: map of external backend identifier -> cap.
    :param k8s: Kubernetes cap.
    :param dask_cap: Dask-cluster cap.
    """
    return patch.multiple(
        "reana_commons.config",
        REANA_MAX_CONCURRENT_BATCH_WORKFLOWS_PER_BACKEND=per_backend or {},
        REANA_MAX_CONCURRENT_K8S_BATCH_WORKFLOWS=k8s,
        REANA_MAX_CONCURRENT_DASK_WORKFLOWS=dask_cap,
    )


def _publish_submission(connection, workflow):
    """Publish the submission of a workflow, as queueing it does."""
    WorkflowSubmissionPublisher(connection=connection).publish_workflow_submission(
        str(workflow.owner_id), str(workflow.id_), {}
    )


def _requeued_retry_count(connection):
    """Return the retry count of the requeued submission, or None if none."""
    queue = connection.channel().queues["workflow-submission"]
    if queue.empty():
        return None
    message = queue.get()
    message_body = base64.b64decode(message["body"]).decode("ascii")
    return json.loads(json.loads(message_body))["retry_count"]


def _controller_accepting_starts():
    """Return a controller API client mock that accepts every start."""
    mock_rwc_api_client = Mock()
    mock_result_obj = Mock()
    mock_response = Mock()
    mock_response.status_code = 200
    mock_result_obj.result.return_value = (DEFAULT, mock_response)
    mock_rwc_api_client.api.set_workflow_status.return_value = mock_result_obj
    return mock_rwc_api_client


def test_scheduler_starts_workflows(
    in_memory_queue_connection,
    default_in_memory_producer,
    consume_queue,
    sample_serial_workflow_in_db,
):
    """Test message is consumed from the queue."""
    workflow = sample_serial_workflow_in_db
    scheduler = WorkflowExecutionScheduler(connection=in_memory_queue_connection)
    _publish_submission(in_memory_queue_connection, workflow)
    mock_rwc_api_client = _controller_accepting_starts()
    with patch.multiple(
        "reana_server.scheduler",
        reana_ready=Mock(return_value=None),
        current_rwc_api_client=mock_rwc_api_client,
        REANA_SCHEDULER_REQUEUE_SLEEP=0,
    ):
        consume_queue(scheduler, limit=1)
    assert in_memory_queue_connection.channel().queues["workflow-submission"].empty()
    start_request = mock_rwc_api_client.api.set_workflow_status.call_args.kwargs
    assert start_request["workflow_id_or_name"] == str(workflow.id_)
    assert start_request["status"] == "start"
    assert start_request["_request_options"] == {
        "connect_timeout": RWC_MUTATION_CONNECT_TIMEOUT,
        "timeout": RWC_MUTATION_READ_TIMEOUT,
    }


def test_scheduler_starts_workflows_under_their_workspace_lock(
    in_memory_queue_connection,
    default_in_memory_producer,
    consume_queue,
    sample_serial_workflow_in_db,
):
    """Hold the workspace lock, and no database transaction, while starting."""
    workflow = sample_serial_workflow_in_db
    workspace_path = workflow.workspace_path
    scheduler = WorkflowExecutionScheduler(connection=in_memory_queue_connection)
    _publish_submission(in_memory_queue_connection, workflow)
    mock_rwc_api_client = _controller_accepting_starts()
    start_result = mock_rwc_api_client.api.set_workflow_status.return_value
    observed = {}

    def start(**kwargs):
        observed["in_transaction"] = Session().in_transaction()
        try:
            with workspace_mutation_lock(workspace_path):
                observed["workspace_locked"] = False
        except WorkspaceMutationConflict:
            observed["workspace_locked"] = True
        return start_result

    mock_rwc_api_client.api.set_workflow_status.side_effect = start
    with patch.multiple(
        "reana_server.scheduler",
        reana_ready=Mock(return_value=None),
        current_rwc_api_client=mock_rwc_api_client,
        REANA_SCHEDULER_REQUEUE_SLEEP=0,
    ):
        consume_queue(scheduler, limit=1)
    assert observed == {"in_transaction": False, "workspace_locked": True}
    assert in_memory_queue_connection.channel().queues["workflow-submission"].empty()
    # The lock is released once the workflow is started.
    with workspace_mutation_lock(workspace_path):
        pass


@pytest.mark.parametrize("readiness", [None, "error"], ids=["ready", "at-capacity"])
@pytest.mark.parametrize("deleted", [True, False], ids=["deleted", "missing"])
def test_scheduler_drops_submissions_of_deleted_workflows(
    in_memory_queue_connection,
    default_in_memory_producer,
    consume_queue,
    sample_serial_workflow_in_db,
    session,
    deleted,
    readiness,
):
    """Drop the submission of a workflow deleted after it was queued."""
    workflow = sample_serial_workflow_in_db
    workflow_id = str(workflow.id_)
    if deleted:
        force_workflow_status(workflow, RunStatus.deleted)
        session.commit()
    else:
        workflow_id = str(uuid4())
    scheduler = WorkflowExecutionScheduler(connection=in_memory_queue_connection)
    in_memory_wsp = WorkflowSubmissionPublisher(connection=in_memory_queue_connection)
    in_memory_wsp.publish_workflow_submission(str(workflow.owner_id), workflow_id, {})
    mock_rwc_api_client = _controller_accepting_starts()
    with patch.multiple(
        "reana_server.scheduler",
        reana_ready=Mock(return_value=readiness),
        current_rwc_api_client=mock_rwc_api_client,
        current_workflow_submission_publisher=in_memory_wsp,
        REANA_SCHEDULER_REQUEUE_SLEEP=0,
    ):
        consume_queue(scheduler, limit=1)
        assert _requeued_retry_count(in_memory_queue_connection) is None
    mock_rwc_api_client.api.set_workflow_status.assert_not_called()
    # The workflow is not failed either.
    status_queue = in_memory_queue_connection.channel().queues.get("jobs-status")
    assert status_queue is None or status_queue.empty()


def test_scheduler_requeues_workflows_that_cannot_be_read(
    in_memory_queue_connection,
    default_in_memory_producer,
    consume_queue,
    sample_serial_workflow_in_db,
):
    """Requeue the start of a workflow while the database cannot be read."""
    workflow = sample_serial_workflow_in_db
    scheduler = WorkflowExecutionScheduler(connection=in_memory_queue_connection)
    in_memory_wsp = WorkflowSubmissionPublisher(connection=in_memory_queue_connection)
    _publish_submission(in_memory_queue_connection, workflow)
    mock_rwc_api_client = _controller_accepting_starts()
    reana_ready = Mock(return_value=None)
    with patch.multiple(
        "reana_server.scheduler",
        reana_ready=reana_ready,
        current_rwc_api_client=mock_rwc_api_client,
        current_workflow_submission_publisher=in_memory_wsp,
        REANA_SCHEDULER_REQUEUE_SLEEP=0,
        _get_workflow_with_uuid_or_name=Mock(
            side_effect=OperationalError(
                "SELECT", {}, Exception("The database is down.")
            )
        ),
    ):
        consume_queue(scheduler, limit=1)
        assert _requeued_retry_count(in_memory_queue_connection) == 1
    reana_ready.assert_not_called()
    mock_rwc_api_client.api.set_workflow_status.assert_not_called()


@pytest.mark.parametrize(
    "lock_error",
    [WorkspaceMutationConflict, WorkspaceMutationUnavailable],
    ids=["workspace-being-modified", "locks-unavailable"],
)
def test_scheduler_requeues_workflows_whose_workspace_cannot_be_locked(
    in_memory_queue_connection,
    default_in_memory_producer,
    consume_queue,
    sample_serial_workflow_in_db,
    lock_error,
):
    """Requeue the start of a workflow while its workspace is being modified."""
    workflow = sample_serial_workflow_in_db
    scheduler = WorkflowExecutionScheduler(connection=in_memory_queue_connection)
    in_memory_wsp = WorkflowSubmissionPublisher(connection=in_memory_queue_connection)
    _publish_submission(in_memory_queue_connection, workflow)
    mock_rwc_api_client = _controller_accepting_starts()
    with patch.multiple(
        "reana_server.scheduler",
        reana_ready=Mock(return_value=None),
        current_rwc_api_client=mock_rwc_api_client,
        current_workflow_submission_publisher=in_memory_wsp,
        REANA_SCHEDULER_REQUEUE_SLEEP=0,
    ):
        if lock_error is WorkspaceMutationConflict:
            # Another operation, such as a deletion, holds the workspace lock.
            with workspace_mutation_lock(workflow.workspace_path):
                consume_queue(scheduler, limit=1)
        else:
            with patch(
                "reana_server.scheduler.workspace_mutation_lock",
                side_effect=WorkspaceMutationUnavailable(),
            ):
                consume_queue(scheduler, limit=1)
        assert _requeued_retry_count(in_memory_queue_connection) == 1
    mock_rwc_api_client.api.set_workflow_status.assert_not_called()


def test_scheduler_requeues_when_not_ready(
    in_memory_queue_connection,
    default_in_memory_producer,
    consume_queue,
    sample_serial_workflow_in_db,
    session,
):
    """Test that the scheduler requeues workflows if conditions not met."""
    scheduler = WorkflowExecutionScheduler(connection=in_memory_queue_connection)
    in_memory_wsp = WorkflowSubmissionPublisher(connection=in_memory_queue_connection)

    force_workflow_status(sample_serial_workflow_in_db, RunStatus.queued)
    session.commit()
    _publish_submission(in_memory_queue_connection, sample_serial_workflow_in_db)
    with patch.multiple(
        "reana_server.scheduler",
        reana_ready=Mock(return_value="error"),
        current_workflow_submission_publisher=in_memory_wsp,
        REANA_SCHEDULER_REQUEUE_SLEEP=0,
    ):
        consume_queue(scheduler, limit=1)
        assert (
            not in_memory_queue_connection.channel()
            .queues["workflow-submission"]
            .empty()
        )
        message = (
            in_memory_queue_connection.channel().queues["workflow-submission"].get()
        )
        message_body = base64.b64decode(message["body"]).decode("ascii")
        message_body = json.loads(json.loads(message_body))
        assert message_body["retry_count"] == 1


@pytest.mark.parametrize(
    "error,should_retry",
    [
        (HTTPBadGateway(Mock()), True),
        (HTTPServiceUnavailable(Mock()), True),
        (Exception(Mock()), True),
        (HTTPNotFound(Mock()), False),
        (HTTPConflict(Mock()), False),
    ],
)
def test_scheduler_requeues_on_rwc_failure(
    in_memory_queue_connection,
    default_in_memory_producer,
    consume_queue,
    sample_serial_workflow_in_db,
    error,
    should_retry,
):
    """Test scheduler requeues requests if RWC fails to start workflows."""
    scheduler = WorkflowExecutionScheduler(connection=in_memory_queue_connection)
    in_memory_wsp = WorkflowSubmissionPublisher(connection=in_memory_queue_connection)

    _publish_submission(in_memory_queue_connection, sample_serial_workflow_in_db)
    mock_rwc_api_client = Mock()
    mock_result_obj = Mock()
    mock_result_obj.result = Mock(side_effect=error)
    mock_rwc_api_client.api.set_workflow_status.return_value = mock_result_obj
    with patch.multiple(
        "reana_server.scheduler",
        reana_ready=Mock(return_value=None),
        current_rwc_api_client=mock_rwc_api_client,
        current_workflow_submission_publisher=in_memory_wsp,
        REANA_SCHEDULER_REQUEUE_SLEEP=0,
    ):
        consume_queue(scheduler, limit=1)

        if should_retry:
            assert (
                not in_memory_queue_connection.channel()
                .queues["workflow-submission"]
                .empty()
            )
            message = (
                in_memory_queue_connection.channel().queues["workflow-submission"].get()
            )
            message_body = base64.b64decode(message["body"]).decode("ascii")
            message_body = json.loads(json.loads(message_body))
            assert message_body["retry_count"] == 1
        else:
            assert (
                in_memory_queue_connection.channel()
                .queues["workflow-submission"]
                .empty()
            )


def test_scheduler_fail_after_too_many_retries(
    in_memory_queue_connection,
    default_in_memory_producer,
    consume_queue,
    sample_serial_workflow_in_db,
    session,
):
    """Test scheduler requeues requests if RWC fails to start workflows."""
    scheduler = WorkflowExecutionScheduler(connection=in_memory_queue_connection)
    in_memory_wsp = WorkflowSubmissionPublisher(connection=in_memory_queue_connection)

    force_workflow_status(sample_serial_workflow_in_db, RunStatus.queued)
    session.commit()
    _publish_submission(in_memory_queue_connection, sample_serial_workflow_in_db)
    with patch.multiple(
        "reana_server.scheduler",
        reana_ready=Mock(return_value="error"),
        current_workflow_submission_publisher=in_memory_wsp,
        REANA_SCHEDULER_REQUEUE_SLEEP=0,
        REANA_SCHEDULER_REQUEUE_COUNT=1,
    ):
        consume_queue(scheduler, limit=1)
        assert (
            not in_memory_queue_connection.channel()
            .queues["workflow-submission"]
            .empty()
        )
        consume_queue(scheduler, limit=1)
        assert (
            in_memory_queue_connection.channel().queues["workflow-submission"].empty()
        )
        assert not in_memory_queue_connection.channel().queues["jobs-status"].empty()


def _add_workflow(
    session,
    owner_id,
    backend="kubernetes",
    status=RunStatus.running,
    uses_dask=False,
    compute_backends=None,
):
    """Persist a workflow with the given status, backends and Dask service."""
    workflow = Workflow(
        id_=uuid4(),
        name="test_workflow",
        owner_id=owner_id,
        reana_specification={},
        type_="serial",
        status=status,
        compute_backends=compute_backends or [backend],
    )
    if uses_dask:
        workflow.services.append(
            Service(
                name=f"dask-{workflow.id_}",
                uri=f"/{workflow.id_}/dashboard",
                type_=ServiceType.dask,
                status=ServiceStatus.created,
            )
        )
    session.add(workflow)
    session.commit()
    return workflow


def test_kubernetes_workflows_are_capped(session, user0):
    """Pending and running Kubernetes workflows count towards the k8s cap."""
    _add_workflow(session, user0.id_, "kubernetes", RunStatus.running)
    _add_workflow(session, user0.id_, "kubernetes", RunStatus.pending)

    with _patch_caps(k8s=2):
        assert check_concurrent_workflows_limit(["kubernetes"]) is not None
    with _patch_caps(k8s=3):
        assert check_concurrent_workflows_limit(["kubernetes"]) is None


def test_external_workflows_are_capped(session, user0):
    """External-only workflows now consume their own backend's cap (RWC663-02).

    Previously external workflows neither checked nor counted towards any cap, so
    a flood of HTCondor workflows could spawn unlimited orchestration pods.
    """
    for _ in range(5):
        _add_workflow(session, user0.id_, "htcondorcern", RunStatus.running)

    with _patch_caps(per_backend={"htcondorcern": 5}):
        assert check_concurrent_workflows_limit(["htcondorcern"]) is not None
    with _patch_caps(per_backend={"htcondorcern": 6}):
        assert check_concurrent_workflows_limit(["htcondorcern"]) is None


def test_backend_without_cap_is_closed(session, user0):
    """A backend with no cap is closed instead of getting a default (no bypass)."""
    with _patch_caps(per_backend={"htcondorcern": 5}):
        assert check_concurrent_workflows_limit(["compute4punch"]) is not None


def test_backend_caps_are_independent(session, user0):
    """A saturated external backend does not block other backends."""
    for _ in range(5):
        _add_workflow(session, user0.id_, "htcondorcern", RunStatus.running)

    # HTCondor is full, but a Kubernetes-only submission is unaffected.
    with _patch_caps(per_backend={"htcondorcern": 5}):
        assert check_concurrent_workflows_limit(["kubernetes"]) is None
        # A hybrid workflow that also uses HTCondor is blocked by the full cap.
        assert (
            check_concurrent_workflows_limit(["kubernetes", "htcondorcern"]) is not None
        )


def test_dask_workflows_are_capped(session, user0):
    """Dask workflows are bounded by the Dask cap regardless of step backend.

    A Dask-on-HTCondor workflow escapes the step-backend caps cheaply but still
    materialises a heavy Kubernetes Dask cluster, so the orthogonal Dask cap must
    apply (RWC663-01).
    """
    for _ in range(5):
        _add_workflow(
            session, user0.id_, "htcondorcern", RunStatus.running, uses_dask=True
        )

    # HTCondor cap is generous, but the Dask cap (5) is reached.
    with _patch_caps(per_backend={"htcondorcern": 200}, dask_cap=5):
        assert (
            check_concurrent_workflows_limit(["htcondorcern"], uses_dask=True)
            is not None
        )
    with _patch_caps(per_backend={"htcondorcern": 200}, dask_cap=6):
        assert (
            check_concurrent_workflows_limit(["htcondorcern"], uses_dask=True) is None
        )
        # A non-Dask submission on the same backend is not affected by the Dask cap.
        assert (
            check_concurrent_workflows_limit(["htcondorcern"], uses_dask=False) is None
        )


def test_only_active_workflows_are_counted(session, user0):
    """Finished/failed workflows do not count towards any cap."""
    for _ in range(5):
        _add_workflow(session, user0.id_, "kubernetes", RunStatus.finished)

    with _patch_caps(k8s=1):
        assert check_concurrent_workflows_limit(["kubernetes"]) is None


@patch("reana_server.utils.current_workflow_submission_publisher")
def test_hybrid_workflow_submission_classifies_all_backends(
    mock_publisher, session, user0
):
    """A hybrid workflow is classified with every backend it uses.

    Its initial steps run on HTCondor and later steps on Kubernetes, so the
    submission must record both backends and consume a slot in each cap.
    """
    from reana_server.utils import publish_workflow_submission

    workflow = Workflow(
        id_=uuid4(),
        name="hybrid_workflow",
        owner_id=user0.id_,
        reana_specification={
            "workflow": {
                "specification": {
                    "steps": [
                        {
                            "commands": ["echo external"],
                            "compute_backend": "htcondorcern",
                        },
                        {"commands": ["echo kubernetes"]},
                    ]
                }
            }
        },
        type_="serial",
        status=RunStatus.created,
    )
    session.add(workflow)
    session.commit()

    publish_workflow_submission(workflow, user0.id_, {})

    # The classification is persisted and sent along in the submission message.
    assert sorted(workflow.compute_backends) == ["htcondorcern", "kubernetes"]
    _, kwargs = mock_publisher.publish_workflow_submission.call_args
    assert sorted(kwargs["compute_backends"]) == ["htcondorcern", "kubernetes"]
    assert kwargs["uses_dask"] is False

    # Once pending/running, it consumes a slot in both backend caps.
    Workflow.update_workflow_status(session, workflow.id_, RunStatus.running)
    with _patch_caps(k8s=1):
        assert check_concurrent_workflows_limit(["kubernetes"]) is not None
    with _patch_caps(per_backend={"htcondorcern": 1}):
        assert check_concurrent_workflows_limit(["htcondorcern"]) is not None


@patch("reana_server.utils.current_workflow_submission_publisher")
def test_workflow_with_disabled_backend_is_rejected_before_queueing(
    mock_publisher, session, user0
):
    """A workflow using a backend that is not enabled is not queued.

    Such a backend has no concurrency cap, so the scheduler would keep the
    workflow queued until it runs out of retries.
    """
    from reana_commons.errors import REANAValidationError

    from reana_server.utils import publish_workflow_submission

    workflow = Workflow(
        id_=uuid4(),
        name="disabled_backend_workflow",
        owner_id=user0.id_,
        reana_specification={
            "workflow": {
                "specification": {
                    "steps": [
                        {"commands": ["echo slurm"], "compute_backend": "slurmcern"}
                    ]
                }
            }
        },
        type_="serial",
        status=RunStatus.created,
    )
    session.add(workflow)
    session.commit()

    with patch(
        "reana_server.utils.SUPPORTED_COMPUTE_BACKENDS", ["kubernetes", "htcondorcern"]
    ):
        with pytest.raises(REANAValidationError, match="slurmcern"):
            publish_workflow_submission(workflow, user0.id_, {})

    session.refresh(workflow)
    assert workflow.status == RunStatus.created
    mock_publisher.publish_workflow_submission.assert_not_called()


@patch("reana_server.utils.current_workflow_submission_publisher")
def test_dask_on_external_workflow_submission_is_flagged(
    mock_publisher, session, user0
):
    """A Dask cluster on external steps must be flagged for the Dask cap (RWC663-01).

    The steps run on HTCondor (so ``compute_backends == ["htcondorcern"]``), but
    the workflow still requests a heavy Kubernetes Dask cluster, so ``uses_dask``
    must be reported so the scheduler applies the Dask cap.
    """
    from reana_server.utils import publish_workflow_submission

    workflow = Workflow(
        id_=uuid4(),
        name="dask_on_htcondor",
        owner_id=user0.id_,
        reana_specification={
            "workflow": {
                "type": "serial",
                "resources": {
                    "dask": {
                        "image": "daskdev/dask:latest",
                        "number_of_workers": 20,
                        "single_worker_memory": "800Mi",
                    }
                },
                "specification": {
                    "steps": [
                        {
                            "commands": ["echo external"],
                            "compute_backend": "htcondorcern",
                        },
                    ]
                },
            }
        },
        type_="serial",
        status=RunStatus.created,
    )
    session.add(workflow)
    session.commit()

    publish_workflow_submission(workflow, user0.id_, {})

    assert workflow.compute_backends == ["htcondorcern"]
    _, kwargs = mock_publisher.publish_workflow_submission.call_args
    assert kwargs["compute_backends"] == ["htcondorcern"]
    assert kwargs["uses_dask"] is True
