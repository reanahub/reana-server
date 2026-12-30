# This file is part of REANA.
# Copyright (C) 2026 CERN.
#
# REANA is free software; you can redistribute it and/or modify it
# under the terms of the MIT License; see LICENSE file for more details.

"""Tests for atomic workflow cloning."""

import copy
import threading
import time
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.exc import OperationalError, SQLAlchemyError

from reana_db.database import Session
from reana_db.models import (
    RunStatus,
    Workflow,
    WorkflowStatusTransitionError,
    WorkspaceRetentionAuditLog,
    WorkspaceRetentionRule,
    WorkspaceRetentionRuleStatus,
)
from reana_db.testing.workflows import force_workflow_status
from reana_db.utils import lock_workflow
from reana_server.utils import clone_workflow


@pytest.mark.parametrize(
    "failure,expected_exception,error_match",
    [
        (
            SQLAlchemyError("injected database failure"),
            RuntimeError,
            "Database connection failed",
        ),
        (
            ValueError("injected application failure"),
            ValueError,
            "injected application failure",
        ),
    ],
)
def test_clone_workflow_rolls_back_clone_and_retention_rules(
    app,
    monkeypatch,
    sample_serial_workflow_in_db,
    session,
    failure,
    expected_exception,
    error_match,
):
    """A retention failure must not persist a clone or change previous rules."""
    workflow = sample_serial_workflow_in_db
    force_workflow_status(workflow, RunStatus.finished)
    session.commit()
    retention_rules = [{"workspace_files": "**/*.root", "retention_days": 1}]
    workflow.set_workspace_retention_rules(retention_rules)
    workflow.activate_workspace_retention_rules()
    original_set_retention_rules = Workflow.set_workspace_retention_rules

    def fail_after_staging_retention_rules(cloned_workflow, rules, commit=True):
        original_set_retention_rules(cloned_workflow, rules, commit=commit)
        raise failure

    monkeypatch.setattr(
        Workflow,
        "set_workspace_retention_rules",
        fail_after_staging_retention_rules,
    )

    with pytest.raises(expected_exception, match=error_match):
        clone_workflow(workflow, None, None)

    session.expire_all()
    workflows = session.query(Workflow).filter_by(name=workflow.name).all()
    assert workflows == [workflow]
    assert [rule.status for rule in workflow.retention_rules] == [
        WorkspaceRetentionRuleStatus.active
    ]

    session.query(WorkspaceRetentionAuditLog).delete()
    session.query(WorkspaceRetentionRule).delete()
    session.commit()
    session.expire(workflow, ["retention_rules"])


def test_clone_workflow_refuses_a_workflow_deleted_meanwhile(
    app, sample_serial_workflow_in_db, session
):
    """Refuse to restart a workflow that a deletion marked meanwhile."""
    workflow = sample_serial_workflow_in_db
    force_workflow_status(workflow, RunStatus.deleted)
    session.commit()

    with pytest.raises(WorkflowStatusTransitionError, match="is already deleted"):
        clone_workflow(workflow, None, None)

    session.expire_all()
    assert session.query(Workflow).filter_by(name=workflow.name).all() == [workflow]


def test_clone_workflow_waits_for_a_concurrent_deletion(
    app, sample_serial_workflow_in_db, session
):
    """Wait for a deletion that holds the restarted workflow, then refuse."""
    workflow = sample_serial_workflow_in_db
    force_workflow_status(workflow, RunStatus.finished)
    session.commit()
    workflow_id = workflow.id_
    locked = threading.Event()
    locking = threading.Event()
    errors = []
    uri = app.config["SQLALCHEMY_DATABASE_URI"]

    def delete_meanwhile():
        engine = create_engine(uri)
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
                # Let the restart reach the lock before deleting.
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

    def lock(locked_workflow):
        locking.set()
        return lock_workflow(locked_workflow)

    thread = threading.Thread(target=delete_meanwhile)
    thread.start()
    try:
        assert locked.wait(10)
        with patch("reana_server.utils.lock_workflow", side_effect=lock):
            with pytest.raises(
                WorkflowStatusTransitionError, match="is already deleted"
            ):
                clone_workflow(workflow, None, None)
    finally:
        locking.set()
        thread.join(10)
    assert not thread.is_alive()
    assert not errors
    session.expire_all()
    assert session.query(Workflow).filter_by(name=workflow.name).count() == 1


def test_clone_workflow_keeps_the_restarted_workflow_locked_until_stored(
    app, monkeypatch, sample_serial_workflow_in_db, session
):
    """Make a concurrent deletion wait until the copy is stored."""
    workflow = sample_serial_workflow_in_db
    force_workflow_status(workflow, RunStatus.finished)
    session.commit()
    workflow_id = workflow.id_
    uri = app.config["SQLALCHEMY_DATABASE_URI"]
    probes = []

    def try_to_lock():
        engine = create_engine(uri)
        try:
            with engine.begin() as connection:
                connection.execute(
                    text(
                        "SELECT 1 FROM __reana.workflow WHERE id_ = :id"
                        " FOR NO KEY UPDATE NOWAIT"
                    ),
                    {"id": str(workflow_id)},
                )
            return "locked"
        except OperationalError as error:
            assert type(error.orig).__name__ == "LockNotAvailable"
            return "busy"
        finally:
            engine.dispose()

    original_set_retention_rules = Workflow.set_workspace_retention_rules

    def lock_meanwhile(cloned_workflow, rules, commit=True):
        # The copy is constructed and added, but not stored yet.
        original_set_retention_rules(cloned_workflow, rules, commit=commit)
        probes.append(try_to_lock())

    monkeypatch.setattr(Workflow, "set_workspace_retention_rules", lock_meanwhile)
    clone = clone_workflow(workflow, None, None)
    clone_id = clone.id_
    probes.append(try_to_lock())

    assert probes == ["busy", "locked"]
    session.query(WorkspaceRetentionAuditLog).delete()
    session.query(WorkspaceRetentionRule).filter(
        WorkspaceRetentionRule.workflow_id.in_([workflow_id, clone_id])
    ).delete(synchronize_session=False)
    session.query(Workflow).filter_by(id_=clone_id).delete()
    session.commit()
    session.expire(workflow, ["retention_rules"])


def test_clone_workflow_reports_lost_database_connections(
    app, sample_serial_workflow_in_db, session
):
    """Report a lost connection without reading the workflow again."""
    workflow = sample_serial_workflow_in_db
    force_workflow_status(workflow, RunStatus.finished)
    session.commit()
    engine = Session.get_bind()
    original_rollback = Session.rollback
    connection_lost = []

    def fail_statements(*args, **kwargs):
        if connection_lost:
            raise OperationalError("SELECT", {}, Exception("The database is down."))

    def rollback_and_lose_connection():
        original_rollback()
        connection_lost.append(True)

    event.listen(engine, "before_cursor_execute", fail_statements)
    try:
        with patch(
            "reana_server.utils.lock_workflow",
            side_effect=OperationalError(
                "SELECT", {}, Exception("The database is down.")
            ),
        ), patch.object(Session, "rollback", side_effect=rollback_and_lose_connection):
            with pytest.raises(RuntimeError, match="Database connection failed"):
                clone_workflow(workflow, None, None)
    finally:
        event.remove(engine, "before_cursor_execute", fail_statements)
    assert connection_lost == [True]
    session.expire_all()
    assert session.query(Workflow).filter_by(name=workflow.name).all() == [workflow]


def test_failed_restart_compensation_rolls_back_as_one_transaction(
    app, sample_serial_workflow_in_db, session, user0
):
    """A mid-compensation failure leaves clone and rule state untouched."""
    from reana_server.rest.workflows import _compensate_failed_restart

    workflow = sample_serial_workflow_in_db
    workflow.status = RunStatus.finished
    workflow.reana_specification = copy.deepcopy(workflow.reana_specification)
    workflow.reana_specification["workspace"] = {"retention_days": {"**/*.txt": 1}}
    session.commit()
    workflow.set_workspace_retention_rules(
        [{"workspace_files": "original.txt", "retention_days": 1}]
    )
    workflow.activate_workspace_retention_rules()
    prior_rule_states = {rule.id_: rule.status for rule in workflow.retention_rules}
    clone = clone_workflow(workflow, None, None)
    clone_id = clone.id_
    pre_compensation_status = clone.status
    assert pre_compensation_status != RunStatus.deleted
    pre_compensation_rule_states = {
        rule.id_: rule.status
        for rule in session.query(WorkspaceRetentionRule)
        .filter(WorkspaceRetentionRule.workflow_id.in_([workflow.id_, clone_id]))
        .all()
    }
    original_query = session.query

    def fail_after_bulk_status_update(*entities, **kwargs):
        if entities == (WorkspaceRetentionRule,):
            raise RuntimeError("injected retention restoration failure")
        return original_query(*entities, **kwargs)

    with patch.object(
        session, "query", side_effect=fail_after_bulk_status_update
    ), patch("reana_server.rest.workflows._recalculate_shared_workspace_quota"):
        assert _compensate_failed_restart(clone, prior_rule_states) is None

    session.expire_all()
    persisted_clone = session.query(Workflow).filter_by(id_=clone_id).one()
    assert persisted_clone.status == pre_compensation_status
    assert {
        rule.id_: rule.status
        for rule in session.query(WorkspaceRetentionRule)
        .filter(WorkspaceRetentionRule.workflow_id.in_([workflow.id_, clone_id]))
        .all()
    } == pre_compensation_rule_states

    session.query(WorkspaceRetentionAuditLog).delete()
    session.query(WorkspaceRetentionRule).filter(
        WorkspaceRetentionRule.workflow_id.in_([workflow.id_, clone_id])
    ).delete(synchronize_session=False)
    session.delete(persisted_clone)
    session.commit()
    session.expire(workflow, ["retention_rules"])
