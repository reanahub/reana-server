# -*- coding: utf-8 -*-
#
# This file is part of REANA.
# Copyright (C) 2026 CERN.
#
# REANA is free software; you can redistribute it and/or modify it
# under the terms of the MIT License; see LICENSE file for more details.

"""REANA-Server cluster status tests."""

from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from reana_db.models import InteractiveSession, RunStatus, User, Workflow

from reana_server.status import (
    ClusterHealth,
    CurrentStatus,
    PodsStatus,
    UsersStatus,
    WorkflowsStatus,
)
from reana_server.utils import naive_utcnow


@pytest.fixture
def workflow_health():
    """Return a factory rendering the workflow health tiles for given caps."""

    def _render(caps, active_counts, dask_enabled=True):
        with patch("reana_server.status.WorkflowsStatus") as workflows_status, patch(
            "reana_server.status.Workflow.count_active_per_backend",
            return_value=active_counts,
        ), patch(
            "reana_server.status.get_concurrent_workflows_cap",
            side_effect=lambda resource: caps[resource],
        ), patch(
            "reana_server.status.SUPPORTED_COMPUTE_BACKENDS",
            [key for key in caps if key != "dask"],
        ), patch(
            "reana_server.status.DASK_ENABLED", dask_enabled
        ):
            workflows_status.return_value.get_workflows_by_status.return_value = 0
            # ``ClusterHealth.__init__`` gathers node, job and session health as
            # well, which needs a live Kubernetes cluster, so build a bare
            # instance and exercise the workflow tiles on their own.
            cluster_health = ClusterHealth.__new__(ClusterHealth)
            return cluster_health.get_workflow_health()

    return _render


def test_workflow_health_reports_headroom(workflow_health):
    """Backends below their cap report the free headroom as availability."""
    health = workflow_health(
        {"kubernetes": 30, "htcondorcern": 200, "dask": 5},
        {"kubernetes": 15, "htcondorcern": 10},
    )

    assert health["backends"]["kubernetes"]["percentage"] == 50
    assert health["backends"]["kubernetes"]["available"] == 15
    assert health["backends"]["htcondorcern"]["percentage"] == 95
    # The most-constrained resource is surfaced at the top level.
    assert health["bottleneck"] == "kubernetes"
    assert health["percentage"] == 50
    assert health["health"] == "warning"


def test_workflow_health_reports_closed_backend_as_unavailable(workflow_health):
    """A cap of zero closes the backend, so no headroom is reported.

    ``get_percentage`` treats a zero total as an unknown total and would
    otherwise report 100% available, contradicting the scheduler, which admits
    nothing at all for such a backend, as well as the per-backend tooltip in
    reana-ui, which computes 0%.
    """
    health = workflow_health(
        {"kubernetes": 30, "htcondorcern": 0, "dask": 5},
        {"kubernetes": 1},
    )

    closed = health["backends"]["htcondorcern"]
    assert closed["total"] == 0
    assert closed["used"] == 0
    assert closed["available"] == 0
    assert closed["percentage"] == 0
    assert closed["health"] == "critical"
    # A closed backend is the cluster's bottleneck.
    assert health["bottleneck"] == "htcondorcern"
    assert health["percentage"] == 0


def test_workflow_health_bottleneck_is_the_saturated_backend(workflow_health):
    """A saturated external backend becomes the bottleneck over a roomy cap."""
    health = workflow_health(
        {"kubernetes": 30, "htcondorcern": 5, "dask": 5},
        {"kubernetes": 2, "htcondorcern": 5},
    )

    assert health["backends"]["kubernetes"]["percentage"] == 93
    assert health["backends"]["htcondorcern"]["percentage"] == 0
    assert health["bottleneck"] == "htcondorcern"
    # The top-level tile mirrors the bottleneck, so the dashboard reports the
    # same "cluster full" verdict the scheduler would reach.
    assert health["used"] == 5
    assert health["total"] == 5
    assert health["available"] == 0
    assert health["percentage"] == 0
    assert health["health"] == "critical"


def test_workflow_health_hides_dask_when_disabled(workflow_health):
    """No idle Dask tile is advertised on a cluster that rejects Dask workflows."""
    health = workflow_health(
        {"kubernetes": 30, "dask": 5}, {"kubernetes": 1}, dask_enabled=False
    )

    assert "dask" not in health["backends"]
    assert health["bottleneck"] == "kubernetes"


def test_workflow_health_shows_dask_usage_after_disabling(workflow_health):
    """Workflows still running from before Dask was disabled stay visible."""
    health = workflow_health(
        {"kubernetes": 30, "dask": 5},
        {"kubernetes": 1, "dask": 2},
        dask_enabled=False,
    )

    assert health["backends"]["dask"]["used"] == 2


def test_workflow_health_shows_dask_when_enabled(workflow_health):
    """An enabled but idle Dask cap is reported so operators see the headroom."""
    health = workflow_health({"kubernetes": 30, "dask": 5}, {"kubernetes": 1})

    assert health["backends"]["dask"] == {
        "used": 0,
        "total": 5,
        "available": 5,
        "percentage": 100,
        "health": "healthy",
    }


def test_users_status_counts_new_users(session, user0, user1, user2):
    """User statistics count all accounts and those created recently."""
    now = naive_utcnow()
    user3 = User(email="user3@reana.io")
    session.add(user3)
    user1.created = now - timedelta(days=3)
    user2.created = now - timedelta(days=20)
    user3.created = now - timedelta(days=40)
    session.commit()

    assert UsersStatus().get_status() == {
        "total_users": 4,
        "new_users_last_1_day": 1,
        "new_users_last_7_days": 2,
        "new_users_last_30_days": 3,
    }


def test_workflows_status_counts_all_and_new_workflows(
    session,
    sample_serial_workflow_in_db,
    sample_yadage_workflow_in_db,
    sample_serial_workflow_in_db_owned_by_user1,
):
    """Workflow statistics mirror the user statistics."""
    now = naive_utcnow()
    sample_yadage_workflow_in_db.created = now - timedelta(days=3)
    sample_serial_workflow_in_db_owned_by_user1.created = now - timedelta(days=40)
    session.commit()

    assert WorkflowsStatus().get_status() == {
        "total_workflows": 3,
        "new_workflows_last_1_day": 1,
        "new_workflows_last_7_days": 2,
        "new_workflows_last_30_days": 2,
    }


def test_current_status_counts_running_queued_and_stuck_workflows(
    session,
    sample_serial_workflow_in_db,
    sample_yadage_workflow_in_db,
    sample_serial_workflow_in_db_owned_by_user1,
):
    """The current workload lists running, queued and stuck workflows and sessions."""
    long_ago = datetime.now() - timedelta(days=2)

    def _set(workflow, **values):
        # A bulk update keeps ``updated`` in the past and skips status events.
        session.query(Workflow).filter_by(id_=workflow.id_).update(
            values, synchronize_session=False
        )

    _set(
        sample_serial_workflow_in_db,
        status=RunStatus.running,
        run_started_at=long_ago,
        updated=long_ago,
    )
    _set(sample_yadage_workflow_in_db, status=RunStatus.queued)
    _set(
        sample_serial_workflow_in_db_owned_by_user1,
        status=RunStatus.pending,
        updated=long_ago,
    )
    for name, status in (("open", RunStatus.running), ("closed", RunStatus.stopped)):
        session.add(
            InteractiveSession(
                name=name,
                path=f"/{name}",
                owner_id=sample_serial_workflow_in_db.owner_id,
                session_secret=f"{name}-secret",
                status=status,
            )
        )
    session.commit()

    assert CurrentStatus().get_status() == {
        "running_workflows": 1,
        "queued_workflows": 1,
        "stuck_running_workflows": 1,
        "stuck_pending_workflows": 1,
        "open_interactive_sessions": 1,
    }


def test_pods_status_lists_succeeded_pods():
    """Succeeded pods are selected by their Kubernetes phase name."""

    def list_namespaced_pod(namespace, field_selector):
        names = (
            ["reana-run-job-1"] if field_selector == "status.phase=Succeeded" else []
        )
        return SimpleNamespace(
            items=[SimpleNamespace(metadata=SimpleNamespace(name=n)) for n in names]
        )

    api_client = Mock()
    api_client.list_namespaced_pod.side_effect = list_namespaced_pod
    with patch("reana_server.status.current_k8s_corev1_api_client", api_client):
        pods_status = PodsStatus()
        status = pods_status.get_status()

    for namespace in pods_status.namespaces:
        assert status[f"{namespace}_succeeded_pods"] == "\n  reana-run-job-1"
        assert status[f"{namespace}_failed_pods"] == ""
