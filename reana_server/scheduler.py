# -*- coding: utf-8 -*-
#
# This file is part of REANA.
# Copyright (C) 2018, 2019, 2020, 2021, 2022, 2023, 2026 CERN.
#
# REANA is free software; you can redistribute it and/or modify it
# under the terms of the MIT License; see LICENSE file for more details.

"""REANA Server Workflow Execution Scheduler."""

import json
import logging
from functools import partial
from time import sleep
from typing import Dict, List, Optional

from bravado.exception import (
    HTTPBadGateway,
    HTTPBadRequest,
    HTTPConflict,
    HTTPNotFound,
    HTTPServiceUnavailable,
)
from sqlalchemy.exc import SQLAlchemyError

from reana_commons.config import get_concurrent_workflows_cap
from reana_commons.consumer import BaseConsumer
from reana_commons.publisher import WorkflowStatusPublisher
from reana_db.database import Session
from reana_db.models import Workflow, RunStatus
from reana_db.utils import _get_workflow_with_uuid_or_name

from reana_server.api_client import (
    current_rwc_api_client,
    current_workflow_submission_publisher,
)
from reana_server.config import (
    REANA_SCHEDULER_REQUEUE_SLEEP,
    REANA_SCHEDULER_REQUEUE_COUNT,
    REANA_WORKFLOW_SCHEDULING_POLICY,
    REANA_WORKFLOW_SCHEDULING_READINESS_CHECK_VALUE,
    RWC_MUTATION_CONNECT_TIMEOUT,
    RWC_MUTATION_READ_TIMEOUT,
)
from reana_server.status import NodesStatus
from reana_server.workspace_mutations import (
    WorkspaceMutationConflict,
    WorkspaceMutationUnavailable,
    workspace_mutation_lock,
)


def check_memory_availability(
    workflow_min_job_memory: Optional[float],
) -> Optional[str]:
    """Check if at least one workflow job could be started in Kubernetes."""
    error = None
    # Do not calculate memory availability on fifo strategy
    if not workflow_min_job_memory:
        return error
    nodes = NodesStatus().get_available_memory()
    if not nodes:
        logging.info(
            "Information about nodes memory is not available. Skipping memory check.."
        )
        return error
    max_node_available_memory = max(nodes)
    available = max_node_available_memory >= workflow_min_job_memory
    if not available:
        error = (
            f"workflow requires {workflow_min_job_memory} memory whilst "
            f"only {max_node_available_memory} is available."
        )
    return error


def check_concurrent_workflows_limit(
    compute_backends: Optional[List[str]] = None, uses_dask: bool = False
) -> Optional[str]:
    """Check the per-resource upper limits on concurrent REANA batch workflows.

    Concurrency is capped independently per compute backend and per Dask cluster.
    A workflow is admitted only if it is below the cap of *every* resource it consumes.
    So a hybrid Kubernetes+HTCondor workflow is checked against both backend caps,
    and a Dask-on-HTCondor workflow against the HTCondor cap and the Dask cap.

    :param compute_backends: compute backends the workflow's steps use, as stored
        in ``Workflow.compute_backends`` (e.g. ``["htcondorcern"]``); defaults to
        ``["kubernetes"]``.
    :param uses_dask: whether the workflow requests a Dask cluster.
    :return: an error string if any applicable cap is reached, else ``None``.
    """
    if compute_backends is None:
        compute_backends = ["kubernetes"]

    try:
        running_counts = Workflow.count_active_per_backend()
    except SQLAlchemyError as e:
        error = "Something went wrong while querying for number of running workflows."
        logging.error(error)
        logging.error(e)
        Session.commit()
        return error

    # Every backend the workflow uses is capped (plus the Dask cap if applicable).
    resources = list(compute_backends)
    if uses_dask:
        resources.append("dask")

    error = None
    for resource in resources:
        max_concurrent = get_concurrent_workflows_cap(resource)
        num_running = running_counts.get(resource, 0)
        if num_running >= max_concurrent:
            error = (
                f"there are already {num_running} running workflows using "
                f"'{resource}' whilst the allowed maximum is {max_concurrent}."
            )
            break

    Session.commit()
    return error


def reana_ready(
    workflow_min_job_memory: Optional[float],
    compute_backends: Optional[List[str]] = None,
    uses_dask: bool = False,
) -> Optional[str]:
    """Check if REANA can start new workflows."""
    check_memory = partial(check_memory_availability, workflow_min_job_memory)
    check_concurrent = partial(
        check_concurrent_workflows_limit, compute_backends, uses_dask
    )

    conditions_map = {
        "no_checks": [],
        "concurrent": [check_concurrent],
        "memory": [check_memory],
        "all_checks": [check_concurrent, check_memory],
    }
    conditions = conditions_map[REANA_WORKFLOW_SCHEDULING_READINESS_CHECK_VALUE]

    for check_condition in conditions:
        error = check_condition()
        if error:
            return error
    return None


def _read_submitted_workflow(workflow_id_or_name, user_id):
    """Return the workspace path of a submitted workflow that can still start.

    End the transaction of the read, so that the scheduler holds no database
    connection while it waits for the workflow controller.

    :return: The workspace path, or ``None`` if the workflow does not exist or
        was deleted.
    """
    try:
        workflow = _get_workflow_with_uuid_or_name(workflow_id_or_name, user_id)
        if workflow.status == RunStatus.deleted:
            return None
        return workflow.workspace_path
    except ValueError:
        return None
    finally:
        Session.rollback()


class WorkflowExecutionScheduler(BaseConsumer):
    """Scheduler of workflow execution.

    Class responsible for consuming from the workflow-submission queue
    and scheduling workflows for execution based on policies and system
    availability.
    """

    def __init__(self, **kwargs):
        """Initialise the WorkflowExecutionScheduler class."""
        super(WorkflowExecutionScheduler, self).__init__(
            queue="workflow-submission", **kwargs
        )
        self.workflow_status_publisher = WorkflowStatusPublisher(
            connection=self.connection
        )
        logging.info(
            "WorkflowExecutionScheduler initialized with the following settings: \n"
            f"- REANA_SCHEDULER_REQUEUE_SLEEP: {REANA_SCHEDULER_REQUEUE_SLEEP}\n"
            f"- REANA_SCHEDULER_REQUEUE_COUNT: {REANA_SCHEDULER_REQUEUE_COUNT}\n"
            f"- REANA_WORKFLOW_SCHEDULING_POLICY: {REANA_WORKFLOW_SCHEDULING_POLICY}\n"
            f"- REANA_WORKFLOW_SCHEDULING_READINESS_CHECK_VALUE: {REANA_WORKFLOW_SCHEDULING_READINESS_CHECK_VALUE}"
        )

    def get_consumers(self, Consumer, channel):
        """Implement providing kombu.Consumers with queues/callbacks."""
        return [
            Consumer(
                queues=self.queue,
                callbacks=[self.on_message],
                accept=[self.message_default_format],
                prefetch_count=1,  # receive only one message at a time
            )
        ]

    def _fail_workflow(self, workflow_id: str, logs: str = "") -> None:
        self.workflow_status_publisher.publish_workflow_status(
            workflow_id,
            status=RunStatus.failed.value,
            logs=logs,
        )

    def _retry_submission(
        self, workflow_id: str, workflow_submission: Dict, reason: Optional[str] = None
    ) -> None:
        retry_count = workflow_submission.get("retry_count", 0)

        if retry_count >= REANA_SCHEDULER_REQUEUE_COUNT:
            error_message = (
                f"Workflow {workflow_submission['workflow_id_or_name']} failed to schedule after "
                f"{retry_count} retries. Giving up."
            )
            if reason:
                error_message += f"\nReason: {reason}"
            logging.error(error_message)
            self._fail_workflow(workflow_id, logs=error_message)
        else:
            current_workflow_submission_publisher.publish_workflow_submission(
                user_id=workflow_submission["user"],
                workflow_id_or_name=workflow_submission["workflow_id_or_name"],
                parameters=workflow_submission["parameters"],
                priority=workflow_submission["priority"],
                min_job_memory=workflow_submission["min_job_memory"],
                compute_backends=workflow_submission.get("compute_backends"),
                uses_dask=workflow_submission.get("uses_dask", False),
                retry_count=retry_count + 1,
            )

    def on_message(self, body, message):
        """On new workflow_submission event handler."""
        workflow_submission = json.loads(body)
        logging.info(f"Received workflow: {workflow_submission}")

        workflow_submission_copy = workflow_submission.copy()

        workflow_id = workflow_submission["workflow_id_or_name"]
        workflow_min_job_memory = workflow_submission.pop("min_job_memory", 0)
        compute_backends = workflow_submission.pop("compute_backends", None)
        uses_dask = workflow_submission.pop("uses_dask", False)

        workflow_submission.pop("priority", None)
        workflow_submission.pop("retry_count", None)

        try:
            workspace_path = _read_submitted_workflow(
                workflow_id, workflow_submission["user"]
            )
        except Exception:
            error = "The workflow could not be read from the database."
            logging.exception(error)
            sleep(REANA_SCHEDULER_REQUEUE_SLEEP)
            message.reject()
            self._retry_submission(workflow_id, workflow_submission_copy, error)
            return
        if workspace_path is None:
            logging.info(
                f"Workflow {workflow_id} does not exist or was deleted, "
                "so it is not started."
            )
            message.ack()
            return

        error = reana_ready(workflow_min_job_memory, compute_backends, uses_dask)
        if not error:
            logging.info(f"Starting queued workflow: {workflow_id}")
            workflow_submission["status"] = "start"

            retry = True
            started = False

            try:
                # Start the workflow while no deletion or other operation changes
                # its workspace.
                with workspace_mutation_lock(workspace_path):
                    (
                        response,
                        http_response,
                    ) = current_rwc_api_client.api.set_workflow_status(
                        **workflow_submission,
                        _request_options={
                            "connect_timeout": RWC_MUTATION_CONNECT_TIMEOUT,
                            "timeout": RWC_MUTATION_READ_TIMEOUT,
                        },
                    ).result()
                http_response_json = http_response.json()
                started = True
                logging.info(
                    f'Workflow {http_response_json["workflow_id"]} successfully '
                    "started."
                )

            except WorkspaceMutationConflict:
                error = "The workflow workspace is being modified."
                logging.info(f"Workflow {workflow_id} is not started yet: {error}")
            except WorkspaceMutationUnavailable:
                error = "Workspace mutation serialization is unavailable."
                logging.warning(f"Workflow {workflow_id} is not started yet: {error}")
            except HTTPServiceUnavailable:
                # The workflow controller is busy with another operation on the
                # workflow, or cannot serialise operations at the moment.
                error = "The workflow controller cannot start the workflow yet."
                logging.info(f"Workflow {workflow_id} is not started yet: {error}")
            except HTTPBadGateway:
                error = (
                    "Workflow failed to start because reana-workflow-controller got an "
                    "error while calling an external service (i.e. database)."
                )
                logging.exception(error)
            except HTTPNotFound as not_found_e:
                # if workflow is not found, we cannot retry or report an error to workflow logs
                retry = False
                logging.error(
                    "Workflow failed to start because it does not exist or was deleted \n"
                    f"{not_found_e}",
                    exc_info=True,
                )
            except HTTPConflict as e:
                retry = False
                logging.error(
                    f"Workflow failed to start because of duplicated message from RabbitMQ.\n {e}",
                    exc_info=True,
                )
            except HTTPBadRequest as e:
                retry = False
                try:
                    error_message = e.response.json()["message"]
                except Exception:
                    error_message = str(e)
                logging.error(
                    f"Workflow failed to start because of a bad request.\n{error_message}",
                    exc_info=True,
                )
                self._fail_workflow(workflow_id, logs=error_message)
            except Exception:
                error = "Something went wrong while calling reana-workflow-controller."
                logging.exception(error)
            finally:
                sleep(REANA_SCHEDULER_REQUEUE_SLEEP)
                if not started and retry:
                    message.reject()
                    self._retry_submission(workflow_id, workflow_submission_copy, error)
                else:
                    message.ack()
        else:
            logging.info(
                f'REANA not ready to run workflow {workflow_submission["workflow_id_or_name"]}. '
                f"Reason: {error}"
            )
            sleep(REANA_SCHEDULER_REQUEUE_SLEEP)
            message.reject()
            self._retry_submission(workflow_id, workflow_submission_copy, error)
