# -*- coding: utf-8 -*-
#
# This file is part of REANA.
# Copyright (C) 2023, 2026 CERN.
#
# REANA is free software; you can redistribute it and/or modify it
# under the terms of the MIT License; see LICENSE file for more details.
"""REANA-Server deleter tests."""

from copy import deepcopy
import pathlib
from types import SimpleNamespace
import uuid

import pytest
import yaml
from reana_commons.errors import REANAValidationError
from reana_commons.workspace import iterdir, walk
from reana_server.deleter import Deleter, InOrOut, PruneDeleter
from reana_server.reana_admin.retention_rule_deleter import RetentionRuleDeleter


@pytest.mark.parametrize(
    "initial_list, which_to_keep, final_list",
    [
        (
            [
                "inputs/input1.txt",
                "outputs/output1.txt",
                "temp.txt",
                "inputs/input2.txt",
            ],
            InOrOut.INPUTS_OUTPUTS,
            ["inputs/input1.txt", "outputs/output1.txt", "inputs/input2.txt"],
        ),
        (
            [
                "inputs/input1.txt",
                "outputs/output1.txt",
                "input.txt",
                "output.txt" "temp.txt",
                "inputs/input2.txt",
            ],
            InOrOut.INPUTS,
            ["inputs/input1.txt", "inputs/input2.txt", "input.txt"],
        ),
        (
            [
                "inputs/input1.txt",
                "outputs/output1.txt",
                "temp.txt",
                "inputs/input2.txt",
            ],
            InOrOut.OUTPUTS,
            ["outputs/output1.txt"],
        ),
        (
            [
                "inputs/input1.txt",
                "outputs/output1.txt",
                "temp.txt",
                "inputs/input2.txt",
                "input.txt",
                "output.txt",
            ],
            InOrOut.NONE,
            [],
        ),
    ],
)
def test_file_deletion(
    initial_list, which_to_keep, final_list, user0, sample_serial_workflow_in_db
):
    """Test delete files preserving inputs/outputs/none"""

    def init_workspace(ws, files):
        for file in files:
            f = ws / file
            f.parent.mkdir(0o755, parents=True, exist_ok=True)
            f.touch()
            assert f.exists()

    workflow = sample_serial_workflow_in_db
    workflow.reana_specification = dict(workflow.reana_specification)
    workflow.reana_specification["inputs"] = {
        "files": ["input.txt"],
        "directories": ["inputs"],
    }
    workflow.reana_specification["outputs"] = {
        "files": ["output.txt"],
        "directories": ["outputs"],
    }
    workspace = pathlib.Path(workflow.workspace_path)
    init_workspace(workspace, initial_list)
    deleter = Deleter(workflow)
    for file_or_dir in iterdir(deleter.workspace, ""):
        deleter.delete_files(which_to_keep, file_or_dir)

    # Make sure that the elements are the same
    files_in_workspace = [f for f in walk(workspace, include_dirs=False)]
    assert set(files_in_workspace) == set(final_list)


@pytest.mark.parametrize(
    "engine, main_file, parameters, inputs, keep_parameters",
    [
        ("snakemake", "sources/main.smk", {"file": "params.yaml"}, {}, True),
        ("cwl", "sources/main.cwl#entrypoint", {"file": "params.yaml"}, {}, True),
        (
            "snakemake",
            "sources/main.smk",
            {},
            {"parameters": {"input": "params.yaml"}},
            True,
        ),
        ("cwl", "sources/main.cwl", {}, {"parameters": {"input": "params.yaml"}}, True),
        (
            "yadage",
            "sources/main.yaml",
            {},
            {"options": {"initfiles": ["params.yaml"]}},
            True,
        ),
        ("serial", None, {}, {"parameters": {"input": "params.yaml"}}, False),
    ],
)
def test_prune_deleter_source_dependencies(
    tmp_path, engine, main_file, parameters, inputs, keep_parameters
):
    """Protect explicit source dependencies without treating serial values as paths."""
    specification = {
        "workflow": {
            "type": engine,
            "files": ["sources/helper.py"],
            "directories": ["libraries"],
            "parameters": parameters,
        },
        "inputs": inputs,
    }
    if main_file:
        specification["workflow"]["file"] = main_file
    original = deepcopy(specification)
    expected = {"reana.yaml", "sources/helper.py", "libraries/nested/rule.py"}
    if main_file:
        expected.add(main_file.partition("#")[0])
    if keep_parameters:
        expected.add("params.yaml")
    for name in expected | {"params.yaml", "intermediate.txt", "sources/temporary.txt"}:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    (tmp_path / "reana.yaml").write_text(yaml.safe_dump(specification))
    workflow = SimpleNamespace(
        id_=uuid.uuid4(),
        workspace_path=str(tmp_path),
        reana_specification=specification,
    )

    deleter = PruneDeleter(workflow, [workflow])
    for path in iterdir(tmp_path, ""):
        deleter.delete_files(InOrOut.INPUTS_OUTPUTS, path)

    assert set(walk(tmp_path, include_dirs=False)) == expected
    assert specification == original


def test_retention_deleter_does_not_protect_workflow_sources(tmp_path):
    """Pruning's extra protection must not change retention-rule deletion."""
    workflow = SimpleNamespace(
        id_=uuid.uuid4(),
        workspace_path=str(tmp_path),
        reana_specification={
            "workflow": {"type": "snakemake", "file": "Snakefile"},
            "inputs": {"files": ["input.txt"]},
        },
    )
    for name in ("reana.yaml", "Snakefile", "input.txt"):
        (tmp_path / name).touch()
    rule = SimpleNamespace(id_=uuid.uuid4(), workflow=workflow, workspace_files="*")

    RetentionRuleDeleter(rule).apply_rule()

    assert set(walk(tmp_path, include_dirs=False)) == {"input.txt"}


def test_prune_deleter_explicit_parameters_without_raw_yaml(tmp_path):
    """A stored modern reference survives even when the raw YAML is missing."""
    specification = {
        "workflow": {
            "type": "cwl",
            "file": "main.cwl",
            "parameters": {"file": "settings.yaml"},
        },
        "inputs": {"parameters": {"input": "data.csv"}},
    }
    for name in ("main.cwl", "settings.yaml", "data.csv"):
        (tmp_path / name).touch()
    run = SimpleNamespace(
        id_=uuid.uuid4(),
        workspace_path=str(tmp_path),
        reana_specification=specification,
    )
    deleter = PruneDeleter(run, [run])

    for path in iterdir(tmp_path, ""):
        deleter.delete_files(InOrOut.INPUTS_OUTPUTS, path)

    assert set(walk(tmp_path, include_dirs=False)) == {"main.cwl", "settings.yaml"}


@pytest.mark.parametrize("keep_inputs", [False, True])
def test_prune_deleter_malformed_raw_yaml(tmp_path, keep_inputs):
    """Unreadable source declarations stop pruning unless inputs may be deleted."""
    (tmp_path / "reana.yaml").write_text("workflow: [")
    (tmp_path / "temporary.txt").touch()
    (tmp_path / "output.txt").touch()
    specification = {"outputs": {"files": ["output.txt"]}}
    run = SimpleNamespace(
        id_=uuid.uuid4(),
        workspace_path=str(tmp_path),
        reana_specification=specification,
    )
    deleter = PruneDeleter(run, [run])

    if keep_inputs:
        with pytest.raises(REANAValidationError):
            for path in iterdir(tmp_path, ""):
                deleter.delete_files(InOrOut.INPUTS_OUTPUTS, path)
        assert set(walk(tmp_path, include_dirs=False)) == {
            "reana.yaml",
            "temporary.txt",
            "output.txt",
        }
    else:
        for path in iterdir(tmp_path, ""):
            deleter.delete_files(InOrOut.OUTPUTS, path)
        assert set(walk(tmp_path, include_dirs=False)) == {"output.txt"}


def test_prune_deleter_does_not_follow_raw_yaml_symlink(tmp_path):
    """Reject a symlinked specification before deleting any workspace files."""
    outside = tmp_path / "outside.yaml"
    outside.write_text("workflow: {type: serial}")
    root = tmp_path / "workspace"
    root.mkdir()
    (root / "reana.yaml").symlink_to(outside)
    (root / "temporary.txt").touch()
    run = SimpleNamespace(
        id_=uuid.uuid4(), workspace_path=str(root), reana_specification={}
    )
    deleter = PruneDeleter(run, [run])

    with pytest.raises(REANAValidationError):
        for path in iterdir(root, ""):
            deleter.delete_files(InOrOut.INPUTS_OUTPUTS, path)

    assert (root / "temporary.txt").exists()
    assert (root / "reana.yaml").is_symlink()
    assert outside.read_text() == "workflow: {type: serial}"
