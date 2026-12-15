# -*- coding: utf-8 -*-
#
# This file is part of REANA.
# Copyright (C) 2022, 2026 CERN.
#
# REANA is free software; you can redistribute it and/or modify it
# under the terms of the MIT License; see LICENSE file for more details.
"""REANA-Server workflow fetcher tests."""

import datetime
import http.server
import os
import socket
import ssl
import subprocess
import threading
import time
from urllib.request import urlretrieve
import pytest
from unittest.mock import MagicMock, Mock, patch
import zipfile
import struct

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from git import Repo
import urllib3.util.connection

from reana_server.fetcher import (
    _get_git_network_options,
    _get_github_fetcher,
    _is_public_address,
    _is_trusted_source,
    _get_gitlab_fetcher,
    get_fetcher,
    ParsedUrl,
    REANAFetcherError,
    WorkflowFetcherBase,
    WorkflowFetcherGit,
    WorkflowFetcherYaml,
    WorkflowFetcherZip,
)

GIT_URL = "https://github.com/reanahub/reana-demo-root6-roofit.git"
GITHUB_REPO_URL = "https://github.com/reanahub/reana-demo-root6-roofit"
GITHUB_REPO_ZIP = (
    "https://github.com/reanahub/reana-demo-root6-roofit/archive/refs/heads/master.zip"
)
GITLAB_REPO_URL = "https://gitlab.com/group/user/repo"
GITLAB_REPO_ZIP = (
    "https://gitlab.cern.ch/group/user/repo/-/archive/master/repo-master.zip"
)
ZENODO_URL = "https://zenodo.org/record/5752285/files/circular-health-data-processing-master.zip?download=1"
YAML_URL = "https://raw.githubusercontent.com/reanahub/reana-demo-root6-roofit/master/reana.yaml"


@pytest.mark.parametrize(
    "url, expected_fetcher_class",
    [
        (GIT_URL, WorkflowFetcherZip),
        (GIT_URL + "/", WorkflowFetcherZip),
        (GITHUB_REPO_URL, WorkflowFetcherZip),
        (GITHUB_REPO_URL + "/", WorkflowFetcherZip),
        (GITHUB_REPO_ZIP, WorkflowFetcherZip),
        (GITLAB_REPO_URL, WorkflowFetcherZip),
        (GITLAB_REPO_URL + "/", WorkflowFetcherZip),
        (GITLAB_REPO_ZIP, WorkflowFetcherZip),
        (ZENODO_URL, WorkflowFetcherZip),
        (YAML_URL, WorkflowFetcherYaml),
        pytest.param(
            "https://reana.io",
            None,
            marks=pytest.mark.xfail(raises=ValueError, strict=True),
        ),
        pytest.param(
            "ftp://reana.io/reana.yaml",
            None,
            marks=pytest.mark.xfail(raises=ValueError, strict=True),
        ),
    ],
)
def test_fetcher_selection(url, expected_fetcher_class, tmp_path):
    """Test selection of the fetcher based on the provided URL."""
    assert isinstance(get_fetcher(url, tmp_path), expected_fetcher_class)


@pytest.mark.parametrize(
    "with_git_ref, spec",
    [
        (None, None),
        ("commit", None),
        ("branch", None),
        ("tag", None),
        (None, "reana-cwl.yaml"),
        ("commit", "reana-cwl.yaml"),
        ("branch", "reana-cwl.yaml"),
        ("tag", "reana-cwl.yaml"),
        pytest.param(
            "commit",
            "reana-not-present.yaml",
            marks=pytest.mark.xfail(raises=REANAFetcherError, strict=True),
        ),
        pytest.param(
            "branch",
            "reana-not-present.yaml",
            marks=pytest.mark.xfail(raises=REANAFetcherError, strict=True),
        ),
        pytest.param(
            "tag",
            "reana-not-present.yaml",
            marks=pytest.mark.xfail(raises=REANAFetcherError, strict=True),
        ),
        pytest.param(
            None,
            "invalid.yaml",
            marks=pytest.mark.xfail(raises=REANAFetcherError, strict=True),
        ),
    ],
)
@patch("reana_server.fetcher.FETCHER_ALLOWED_SCHEMES", ["https", "http", "file"])
def test_fetcher_git(with_git_ref, spec, tmp_path):
    """Test fetching the workflow specification from a git repository."""

    def create_git_repository(repo_path, files, idx):
        """Create a git repository with one commit for each file."""
        repository = Repo.init(repo_path, initial_branch="main")

        commits = []
        for file, content in files:
            file_path = os.path.join(repo_path, file)
            with open(file_path, "w") as f:
                f.write(content)
            repository.index.add(file_path)
            commit = repository.index.commit(f"Add {file}")
            commits.append(commit.hexsha)

        # Checkout given commit
        repository.git.checkout(commits[idx])
        # Create branch
        repository.create_head("new-branch")
        # Create tag
        repository.create_tag("new-tag")
        # Go back to main branch
        repository.git.checkout("main")

        return commits

    repo_dir = os.path.join(tmp_path, "repo")
    output_dir = os.path.join(tmp_path, "output")

    files = [
        ("reana.yaml", "Content of reana.yaml"),
        ("reana-cwl.yaml", "Content of reana-cwl.yaml"),
        ("README.md", "# Test Git Repository"),
        ("reana-not-present.yaml", "Content of reana-not-present.yaml"),
    ]

    commits = create_git_repository(repo_dir, files, idx=1)

    if with_git_ref == "branch":
        git_ref = "new-branch"
    elif with_git_ref == "commit":
        git_ref = commits[1]
    elif with_git_ref == "tag":
        git_ref = "new-tag"
    else:
        assert with_git_ref is None
        git_ref = None

    fetcher = WorkflowFetcherGit(
        ParsedUrl(f"file://{repo_dir}"), output_dir, git_ref, spec
    )
    fetcher.fetch()
    expected_path = os.path.join(output_dir, spec or "reana.yaml")
    assert expected_path == fetcher.workflow_spec_path()
    assert os.path.isfile(expected_path)


@patch("reana_server.fetcher.FETCHER_ALLOWED_SCHEMES", ["https", "http", "file"])
def test_fetcher_git_enforces_temporary_clone_limit(tmp_path):
    """The generic Git fallback is killed before its clone tree grows unbounded."""
    repository_path = tmp_path / "repository"
    repository = Repo.init(repository_path, initial_branch="main")
    (repository_path / "reana.yaml").write_text("x" * 4096)
    repository.index.add("reana.yaml")
    repository.index.commit("Add specification")

    fetcher = WorkflowFetcherGit(
        ParsedUrl(f"file://{repository_path}"), str(tmp_path / "output")
    )
    with patch("reana_server.fetcher.FETCHER_MAXIMUM_CLONE_SIZE", 128):
        with pytest.raises(REANAFetcherError, match="Cannot clone|storage limit"):
            fetcher.fetch()


def test_fetcher_git_timeout_kills_and_reaps_process(tmp_path):
    """A stalled generic Git process is terminated at the shared deadline."""

    class StalledProcess:
        def __init__(self):
            self.pid = 123
            self.returncode = None
            self.killed = False
            self.wait_timeouts = []

        def poll(self):
            return self.returncode

        def kill(self):
            self.killed = True
            self.returncode = -9

        def wait(self, timeout=None):
            self.wait_timeouts.append(timeout)
            if timeout is not None:
                raise subprocess.TimeoutExpired("git", timeout)
            return self.returncode

    process = StalledProcess()
    fetcher = WorkflowFetcherGit(
        ParsedUrl("https://example.org/repository.git"),
        str(tmp_path / "output"),
    )
    fetcher._clone_tree_exceeds_limits = Mock(return_value=False)

    with patch("reana_server.fetcher.subprocess.Popen", return_value=process), patch(
        "reana_server.fetcher.resource.prlimit"
    ), patch("reana_server.fetcher.FETCHER_REQUEST_TIMEOUT", 1), patch(
        "reana_server.fetcher.time.monotonic", side_effect=[0, 0, 2]
    ):
        with pytest.raises(REANAFetcherError, match="timed out"):
            fetcher._run_bounded_git(["git", "clone"])

    assert process.killed
    assert process.wait_timeouts == [0.5, None]
    assert fetcher._clone_tree_exceeds_limits.call_count == 2


def test_fetcher_git_fast_completion_keeps_final_strict_scan(tmp_path):
    """A completed clone is reaped promptly and receives the strict final scan."""

    class CompletingProcess:
        def __init__(self):
            self.pid = 123
            self.returncode = None
            self.wait_timeouts = []

        def poll(self):
            return self.returncode

        def wait(self, timeout=None):
            self.wait_timeouts.append(timeout)
            self.returncode = 0
            return self.returncode

        def kill(self):
            raise AssertionError("successful process must not be killed")

    process = CompletingProcess()
    fetcher = WorkflowFetcherGit(
        ParsedUrl("https://example.org/repository.git"),
        str(tmp_path / "output"),
    )
    fetcher._clone_tree_exceeds_limits = Mock(side_effect=[False, False])

    with patch("reana_server.fetcher.subprocess.Popen", return_value=process), patch(
        "reana_server.fetcher.resource.prlimit"
    ), patch("reana_server.fetcher.time.monotonic", side_effect=[0, 0]):
        assert fetcher._run_bounded_git(["git", "clone"])

    assert process.wait_timeouts == [0.5]
    assert fetcher._clone_tree_exceeds_limits.call_args_list[1].kwargs["strict"]


@pytest.mark.parametrize(
    "spec_name, spec_argument",
    [
        ("reana.yaml", None),
        ("reana.yml", None),
        ("reana-snakemake.yaml", None),
        pytest.param(
            "reana.yaml",
            "reana-snakemake.yaml",
            marks=pytest.mark.xfail(raises=ValueError, strict=True),
        ),
        pytest.param(
            "invalid.txt", None, marks=pytest.mark.xfail(raises=ValueError, strict=True)
        ),
    ],
)
@patch("reana_server.fetcher.FETCHER_ALLOWED_SCHEMES", ["file"])
def test_fetcher_yaml(spec_name, spec_argument, tmp_path):
    """Test fetching the workflow specification file from a URL."""

    input_dir = os.path.join(tmp_path, "input")
    os.makedirs(input_dir)
    output_dir = os.path.join(tmp_path, "output")
    os.makedirs(output_dir)

    spec_path = os.path.join(input_dir, spec_name)
    with open(spec_path, "w") as f:
        f.write("Content of reana.yaml")

    mock_download = Mock()
    mock_download.side_effect = urlretrieve
    with patch(
        "reana_server.fetcher.WorkflowFetcherBase._download_file", mock_download
    ):
        fetcher = get_fetcher(f"file://{spec_path}", output_dir, spec_argument)
        assert isinstance(fetcher, WorkflowFetcherYaml)
        fetcher.fetch()
        expected_path = os.path.join(output_dir, spec_name)
        assert expected_path == fetcher.workflow_spec_path()
        assert os.path.isfile(expected_path)


@pytest.mark.parametrize(
    "with_top_level_dir, spec",
    [
        (True, None),
        (True, "reana-cwl.yaml"),
        (False, None),
        (False, "reana-cwl.yaml"),
        pytest.param(
            True, "invalid.txt", marks=pytest.mark.xfail(raises=ValueError, strict=True)
        ),
        pytest.param(
            True,
            "invalid.yaml",
            marks=pytest.mark.xfail(raises=REANAFetcherError, strict=True),
        ),
    ],
)
@patch("reana_server.fetcher.FETCHER_ALLOWED_SCHEMES", ["file"])
def test_fetcher_zip(with_top_level_dir, spec, tmp_path):
    """Test fetching the workflow specification from a zip archive."""

    def create_zip_file(archive_path, files):
        """Create a zip archive with the given files."""
        with zipfile.ZipFile(archive_path, "w") as zip_file:
            for file, content in files:
                zip_file.writestr(file, content)

    input_dir = os.path.join(tmp_path, "input")
    os.makedirs(input_dir)
    output_dir = os.path.join(tmp_path, "output")
    os.makedirs(output_dir)

    archive_path = os.path.join(input_dir, "archive.zip")
    if with_top_level_dir:
        files = [
            ("dir/reana.yaml", "Content of reana.yaml"),
            ("dir/reana-cwl.yaml", "Content of reana-cwl.yaml"),
        ]
    else:
        files = [
            ("reana.yaml", "Content of reana.yaml"),
            ("reana-cwl.yaml", "Content of reana-cwl.yaml"),
        ]
    create_zip_file(archive_path, files)

    mock_download = Mock()
    mock_download.side_effect = urlretrieve
    with patch(
        "reana_server.fetcher.WorkflowFetcherBase._download_file", mock_download
    ):
        fetcher = get_fetcher(f"file://{archive_path}", output_dir, spec)
        assert isinstance(fetcher, WorkflowFetcherZip)
        fetcher.fetch()
        expected_path = os.path.join(output_dir, spec or "reana.yaml")
        assert expected_path == fetcher.workflow_spec_path()
        assert os.path.isfile(expected_path)


def test_fetcher_zip_counts_directory_entries_towards_limit():
    """An archive cannot bypass its entry cap using empty directories."""
    entries = [zipfile.ZipInfo("one/"), zipfile.ZipInfo("two/")]
    with patch("reana_server.fetcher.FETCHER_MAXIMUM_FILES", 1):
        with pytest.raises(REANAFetcherError, match="too many archive entries"):
            WorkflowFetcherZip._validate_archive_entries(entries)


def test_fetcher_zip_bounds_depth_and_implicit_directories():
    """Remote archive metadata cannot create an unbounded directory tree."""
    with patch("reana_server.fetcher.SPECIFICATION_BUNDLE_MAX_DEPTH", 2):
        with pytest.raises(REANAFetcherError, match="metadata limits"):
            WorkflowFetcherZip._validate_archive_entries(
                [zipfile.ZipInfo("one/two/file")]
            )

    with patch("reana_server.fetcher._FETCHER_MAXIMUM_DIRECTORIES", 1):
        with pytest.raises(REANAFetcherError, match="too many directories"):
            WorkflowFetcherZip._validate_archive_entries(
                [zipfile.ZipInfo("one/file"), zipfile.ZipInfo("two/file")]
            )


def test_fetcher_git_scan_bounds_directory_breadth(tmp_path):
    """A clone with few files but excessive directories is rejected."""
    output = tmp_path / "output"
    output.mkdir()
    (output / "one").mkdir()
    (output / "two").mkdir()
    fetcher = WorkflowFetcherGit(
        ParsedUrl("https://example.org/repository.git"), str(output)
    )

    with patch("reana_server.fetcher._FETCHER_MAXIMUM_DIRECTORIES", 1):
        assert fetcher._clone_tree_exceeds_limits(file_limit=10, strict=True)


@pytest.mark.parametrize(
    "names",
    [
        ["a", "a/b"],
        ["a/b", "a"],
        ["a", "a/"],
        ["a/", "a"],
    ],
)
def test_fetcher_zip_rejects_file_ancestor_collision(names):
    """Remote archives cannot represent a file as a directory or ancestor."""
    entries = [zipfile.ZipInfo(name) for name in names]
    with pytest.raises(REANAFetcherError):
        WorkflowFetcherZip._validate_archive_entries(entries)


def test_fetcher_zip_converts_extraction_oserror(monkeypatch, tmp_path):
    """Filesystem extraction failures use the controlled fetcher error."""
    archive_path = tmp_path / "archive.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr("reana.yaml", "workflow: {}")
    output_path = tmp_path / "output"
    output_path.mkdir()
    fetcher = WorkflowFetcherZip(
        ParsedUrl("file:///archive.zip"),
        str(output_path),
    )

    with zipfile.ZipFile(archive_path) as archive:
        entries = archive.infolist()

        def fail_makedirs(*args, **kwargs):
            raise PermissionError("denied")

        monkeypatch.setattr("reana_server.fetcher.os.makedirs", fail_makedirs)
        with pytest.raises(REANAFetcherError):
            fetcher._extract_archive_entries(archive, entries)


def test_fetcher_rejects_entry_count_before_zipfile(monkeypatch, tmp_path):
    """Remote archive metadata is bounded before entry materialisation."""
    archive_path = tmp_path / "archive.zip"
    archive_path.write_bytes(
        struct.pack("<4s4H2LH", b"PK\x05\x06", 0, 0, 2, 2, 0, 0, 0)
    )
    output_path = tmp_path / "output"
    output_path.mkdir()
    fetcher = WorkflowFetcherZip(ParsedUrl("file:///archive.zip"), str(output_path))
    monkeypatch.setattr("reana_server.fetcher.FETCHER_MAXIMUM_FILES", 1)
    zip_file = Mock(side_effect=AssertionError("ZipFile must not be constructed"))
    monkeypatch.setattr("reana_server.fetcher.zipfile.ZipFile", zip_file)

    with pytest.raises(REANAFetcherError, match="too many entries"):
        fetcher.extract_archive(str(archive_path))

    zip_file.assert_not_called()


@pytest.mark.parametrize(
    "url, username, repository, git_ref",
    [
        ("https://github.com/user/repo", "user", "repo", None),
        ("https://github.com/user/repo/", "user", "repo", None),
        ("https://github.com/user/repo.git", "user", "repo", None),
        ("https://github.com/user/repo.git/", "user", "repo", None),
        ("https://github.com/user/repo/tree/branch", "user", "repo", "branch"),
        ("https://github.com/user/repo/tree/branch/", "user", "repo", "branch"),
        (
            "https://github.com/user/repo/tree/tag/with/slashes",
            "user",
            "repo",
            "tag/with/slashes",
        ),
        (
            "https://github.com/user/repo/tree/tag/with/slashes/",
            "user",
            "repo",
            "tag/with/slashes",
        ),
    ],
)
def test_github_fetcher(url, username, repository, git_ref, tmp_path):
    """GitHub repositories use bounded provider ZIP snapshots."""
    mock_zip_fetcher = Mock()
    with patch("reana_server.fetcher.WorkflowFetcherZip", mock_zip_fetcher):
        _get_github_fetcher(ParsedUrl(url), tmp_path)
        mock_zip_fetcher.assert_called_once()
        (
            call_parsed_url,
            call_tmp_path,
            call_spec,
            call_workflow_name,
        ) = mock_zip_fetcher.call_args.args
        assert call_parsed_url.original_url.startswith(
            f"https://github.com/{username}/{repository}/archive/"
        )
        assert call_parsed_url.original_url.endswith(".zip")
        assert call_tmp_path == tmp_path
        assert call_spec is None
        assert call_workflow_name == (
            repository if not git_ref else f"{repository}-{git_ref}"
        )


@pytest.mark.parametrize(
    "url, workflow_name",
    [
        ("https://github.com/user/repo/archive/commit.zip", "repo-commit"),
        ("https://github.com/user/repo/archive/refs/heads/branch.zip", "repo-branch"),
        ("https://github.com/user/repo/archive/refs/tags/tag.zip", "repo-tag"),
    ],
)
def test_github_fetcher_zip(url, workflow_name, tmp_path):
    """Test creating a valid fetcher for GitHub URLs downloading zip snapshots."""
    mock_zip_fetcher = Mock()
    with patch("reana_server.fetcher.WorkflowFetcherZip", mock_zip_fetcher):
        _get_github_fetcher(ParsedUrl(url), tmp_path)
        mock_zip_fetcher.assert_called_once()
        (
            call_parsed_url,
            call_tmp_path,
            call_spec,
            call_workflow_name,
        ) = mock_zip_fetcher.call_args.args
        assert call_parsed_url.original_url == url
        assert call_tmp_path == tmp_path
        assert call_spec is None
        assert call_workflow_name == workflow_name


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com/user/repo/invalid",
        "https://github.com/user/repo/blob/branch/path/to/file.txt",
        "https://github.com/user/repo/blob/branch/path/to/reana.yaml",
        "https://github.com/user",
        "https://github.com/",
    ],
)
@pytest.mark.xfail(raises=ValueError, strict=True)
def test_invalid_github_fetcher(url, tmp_path):
    """Test handling of invalid GitHub URLs."""
    _get_github_fetcher(ParsedUrl(url), tmp_path)


@pytest.mark.parametrize(
    "url, username, repository, git_ref",
    [
        ("https://gitlab.com/user/repo", "user", "repo", None),
        ("https://gitlab.cern.ch/user/repo", "user", "repo", None),
        ("https://gitlab.com/group/user/repo", "group/user", "repo", None),
        ("https://gitlab.com/user/repo.git/", "user", "repo", None),
        ("https://gitlab.com/group/user/repo.git/", "group/user", "repo", None),
        ("https://gitlab.com/user/repo/-/tree/branch", "user", "repo", "branch"),
        (
            "https://gitlab.com/group/user/repo/-/tree/branch",
            "group/user",
            "repo",
            "branch",
        ),
        (
            "https://gitlab.com/group/user/repo/-/tree/tag/with/slashes",
            "group/user",
            "repo",
            "tag/with/slashes",
        ),
        (
            "https://gitlab.com/group/user/repo/-/tree/tag/with/slashes/",
            "group/user",
            "repo",
            "tag/with/slashes",
        ),
    ],
)
def test_gitlab_fetcher(url, username, repository, git_ref, tmp_path):
    """GitLab repositories use bounded provider ZIP snapshots."""
    mock_zip_fetcher = Mock()
    with patch("reana_server.fetcher.WorkflowFetcherZip", mock_zip_fetcher):
        parsed_url = ParsedUrl(url)
        _get_gitlab_fetcher(ParsedUrl(url), tmp_path)
        mock_zip_fetcher.assert_called_once()
        (
            call_parsed_url,
            call_tmp_path,
            call_spec,
            call_workflow_name,
        ) = mock_zip_fetcher.call_args.args
        assert call_parsed_url.original_url.startswith(
            f"https://{parsed_url.hostname}/api/v4/projects/"
        )
        assert "repository/archive.zip?sha=" in call_parsed_url.original_url
        assert call_tmp_path == tmp_path
        assert call_spec is None
        assert call_workflow_name == (
            repository if not git_ref else f"{repository}-{git_ref}"
        )


@pytest.mark.parametrize(
    "url, expected_name",
    [
        (GIT_URL, "reana-demo-root6-roofit"),
        (GIT_URL + "/", "reana-demo-root6-roofit"),
        (GITHUB_REPO_URL, "reana-demo-root6-roofit"),
        (GITHUB_REPO_URL + "/", "reana-demo-root6-roofit"),
        (GITHUB_REPO_URL + "/tree/branch", "reana-demo-root6-roofit-branch"),
        (
            GITHUB_REPO_URL + "/tree/tag/with/slashes/",
            "reana-demo-root6-roofit-tag-with-slashes",
        ),
        (GITHUB_REPO_ZIP, "reana-demo-root6-roofit-master"),
        (GITLAB_REPO_URL, "repo"),
        (GITLAB_REPO_URL + "/-/tree/tag/with/slashes/", "repo-tag-with-slashes"),
        (GITLAB_REPO_ZIP, "repo-master"),
        (ZENODO_URL, "circular-health-data-processing-master"),
        (YAML_URL, "reanahub-reana-demo-root6-roofit-master"),
        ("https://example.org/reana-snakemake.yaml", "reana-snakemake"),
    ],
)
def test_workflow_name_generation(url, expected_name, tmp_path):
    """Test the generation of the workflow name from the given URL."""
    assert get_fetcher(url, tmp_path).generate_workflow_name() == expected_name


def _mock_session(response):
    """Return a mocked session whose requests give ``response``."""
    response_context = MagicMock()
    response_context.__enter__.return_value = response
    session = MagicMock()
    session.__enter__.return_value = session
    session.get.return_value = response_context
    return session


@patch("reana_server.fetcher.FETCHER_MAXIMUM_FILE_SIZE", 100)
def test_size_limit(tmp_path):
    """Test the maximum file size of the file to be downloaded."""
    mock_request = Mock()
    mock_request.headers = {"Content-Length": 101}

    with patch(
        "reana_server.fetcher._public_address_session",
        return_value=_mock_session(mock_request),
    ):
        with pytest.raises(REANAFetcherError, match="file size exceeded"):
            WorkflowFetcherBase._download_file(YAML_URL, tmp_path)


@patch("reana_server.fetcher.FETCHER_MAXIMUM_FILE_SIZE", 100)
def test_size_limit_without_content_length(tmp_path):
    """Test the maximum file size of the file to be downloaded when ``Content-Length``
    is not provided.
    """
    mock_request = Mock()
    mock_request.headers = {}
    mock_request.iter_content.return_value = [b"a" * 101]

    file_path = os.path.join(tmp_path, "file")
    with patch(
        "reana_server.fetcher._public_address_session",
        return_value=_mock_session(mock_request),
    ):
        with pytest.raises(REANAFetcherError, match="file size exceeded"):
            WorkflowFetcherBase._download_file(YAML_URL, file_path)
    assert not os.path.exists(file_path)


@pytest.mark.parametrize(
    "address, public",
    [
        ("8.8.8.8", True),
        ("2001:4860:4860::8888", True),
        ("64:ff9b::8.8.8.8", True),
        ("127.0.0.1", False),
        ("10.1.2.3", False),
        ("172.16.0.1", False),
        ("192.168.1.1", False),
        ("169.254.169.254", False),
        ("100.64.0.1", False),
        ("0.0.0.0", False),
        ("240.0.0.1", False),
        ("224.0.0.1", False),
        ("::1", False),
        ("fd00::1", False),
        ("fe80::1%eth0", False),
        ("::ffff:10.0.0.1", False),
        ("64:ff9b::10.0.0.1", False),
        ("64:ff9b::169.254.169.254", False),
        ("64:ff9b:1::1", False),
        ("::ffff:0:10.0.0.1", False),
        ("::127.0.0.1", False),
        ("2002:a00:1::1", False),
        ("2001::1", False),
    ],
)
def test_is_public_address(address, public):
    """Recognise the addresses of the public internet."""
    assert _is_public_address(address) is public


@pytest.mark.parametrize(
    "hostname, port, trusted",
    [
        ("gitlab.example.org", None, True),
        ("GitLab.Example.org", 443, True),
        ("gitlab.example.org", 80, True),
        ("gitlab.example.org", 9100, False),
        ("other.example.org", 443, False),
        (None, 443, False),
    ],
)
def test_trusted_sources(hostname, port, trusted):
    """Trust only the standard ports of the configured GitLab hosts."""
    with patch(
        "reana_server.fetcher.FETCHER_ALLOWED_GITLAB_HOSTNAMES", {"gitlab.Example.org"}
    ):
        assert _is_trusted_source(hostname, port) is trusted


class _SourceServer:
    """A local HTTP server serving a specification, or redirecting there first."""

    def __init__(self, redirect_to=None, certificate=None):
        self.requests = 0
        self.hosts = []
        self.clients = []
        server = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                server.requests += 1
                server.hosts.append(self.headers["Host"])
                server.clients.append(self.client_address)
                if redirect_to and server.requests == 1:
                    self.send_response(302)
                    self.send_header("Location", redirect_to)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                body = b"version: 0.9.0\n"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        if certificate:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(*certificate)
            self.httpd.socket = context.wrap_socket(self.httpd.socket, server_side=True)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def test_download_refuses_non_public_addresses(tmp_path):
    """Refuse a workflow source outside of the public internet before connecting."""
    server = _SourceServer()
    try:
        url = f"http://127.0.0.1:{server.port}/reana.yaml"
        output = str(tmp_path / "reana.yaml")
        with patch(
            "urllib3.util.connection.create_connection",
            wraps=urllib3.util.connection.create_connection,
        ) as create_connection:
            with pytest.raises(REANAFetcherError, match="publicly reachable"):
                WorkflowFetcherBase._download_file(url, output)
            create_connection.assert_not_called()
            with patch("reana_server.fetcher._is_public_peer", return_value=True):
                WorkflowFetcherBase._download_file(url, output)
            assert create_connection.call_args.args[0] == ("127.0.0.1", server.port)
        assert open(output).read() == "version: 0.9.0\n"
    finally:
        server.close()


def _create_certificate(directory, host_name):
    """Create a self-signed certificate for ``host_name``, returning its files."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, host_name)])
    now = datetime.datetime.now(datetime.timezone.utc)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.DNSName(host_name)]), critical=False
        )
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    certificate_path = directory / "certificate.pem"
    certificate_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_path = directory / "key.pem"
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return str(certificate_path), str(key_path)


@pytest.fixture
def local_public_host():
    """Resolve every host name to a refusing address, then to the local one."""
    with patch(
        "reana_server.fetcher._resolve_public_addresses",
        return_value=["::1", "127.0.0.1"],
    ), patch("reana_server.fetcher._is_public_peer", return_value=True):
        yield


def test_download_requests_the_host_name(tmp_path, local_public_host):
    """Send the host name of the URL in every request of a reused connection."""
    server = _SourceServer(redirect_to="/redirected.yaml")
    output = str(tmp_path / "reana.yaml")
    try:
        WorkflowFetcherBase._download_file(
            f"http://source.example.org:{server.port}/reana.yaml", output
        )
        assert server.hosts == [f"source.example.org:{server.port}"] * 2
        assert len(set(server.clients)) == 1
        assert open(output).read() == "version: 0.9.0\n"
    finally:
        server.close()


@pytest.mark.parametrize(
    "check", [{"return_value": False}, {"side_effect": OSError("not connected")}]
)
def test_download_closes_refused_connections(tmp_path, local_public_host, check):
    """Close a connection whose address is refused or cannot be checked."""
    server = _SourceServer()
    connections = []

    def connect(*args, **kwargs):
        connections.append(create_connection(*args, **kwargs))
        return connections[-1]

    create_connection = urllib3.util.connection.create_connection
    try:
        with patch(
            "urllib3.util.connection.create_connection", side_effect=connect
        ), patch("reana_server.fetcher._is_public_peer", **check):
            with pytest.raises(REANAFetcherError):
                WorkflowFetcherBase._download_file(
                    f"http://source.example.org:{server.port}/reana.yaml",
                    str(tmp_path / "reana.yaml"),
                )
        assert connections
        assert all(connection.fileno() == -1 for connection in connections)
        assert server.requests == 0
    finally:
        server.close()


@pytest.mark.parametrize(
    "certificate_host, accepted",
    [("source.example.org", True), ("another.example.org", False)],
)
def test_download_verifies_the_host_name(
    tmp_path, monkeypatch, local_public_host, certificate_host, accepted
):
    """Verify the certificate for the host name of the URL, not for the address."""
    certificate = _create_certificate(tmp_path, certificate_host)
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", certificate[0])
    server = _SourceServer(certificate=certificate)
    url = f"https://source.example.org:{server.port}/reana.yaml"
    output = str(tmp_path / "reana.yaml")
    try:
        if accepted:
            WorkflowFetcherBase._download_file(url, output)
            assert open(output).read() == "version: 0.9.0\n"
        else:
            with pytest.raises(REANAFetcherError):
                WorkflowFetcherBase._download_file(url, output)
            assert server.requests == 0
    finally:
        server.close()


def test_download_refuses_redirects_to_non_public_addresses(tmp_path):
    """Check the addresses of every connection, also after a redirect."""
    target = _SourceServer()
    source = _SourceServer(redirect_to=f"http://127.0.0.1:{target.port}/reana.yaml")
    try:
        with patch(
            "reana_server.fetcher._is_public_peer",
            side_effect=lambda peer: peer[1] == source.port,
        ):
            with pytest.raises(REANAFetcherError, match="publicly reachable"):
                WorkflowFetcherBase._download_file(
                    f"http://127.0.0.1:{source.port}/reana.yaml",
                    str(tmp_path / "reana.yaml"),
                )
        assert source.requests == 1
        assert target.requests == 0
    finally:
        source.close()
        target.close()


def test_download_connects_directly_to_trusted_sources(tmp_path):
    """Connect to trusted sources without checking their addresses."""
    server = _SourceServer()
    try:
        with patch("reana_server.fetcher._is_trusted_source", return_value=True):
            WorkflowFetcherBase._download_file(
                f"http://localhost:{server.port}/reana.yaml",
                str(tmp_path / "reana.yaml"),
            )
        assert server.requests == 1
    finally:
        server.close()


def _address_info(*addresses):
    """Return ``getaddrinfo()`` results for the given addresses."""
    return [
        (
            socket.AF_INET6 if ":" in address else socket.AF_INET,
            socket.SOCK_STREAM,
            6,
            "",
            (address, 443),
        )
        for address in addresses
    ]


def _resolving(monkeypatch, *addresses):
    """Make host name lookups return ``addresses``, recording the host names."""
    hostnames = []

    def getaddrinfo(hostname, *args, **kwargs):
        hostnames.append(hostname)
        return _address_info(*addresses)

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    return hostnames


def test_git_network_options_pin_public_addresses(monkeypatch):
    """Pin the checked addresses for Git, without redirects, proxies or protocols."""
    _resolving(monkeypatch, "93.184.215.14", "2606:2800:21f::1")
    options = _get_git_network_options("https://example.org/repo.git")
    assert options == [
        "-c",
        "protocol.allow=never",
        "-c",
        "http.followRedirects=false",
        "-c",
        "http.proxy=",
        "-c",
        "protocol.https.allow=always",
        "-c",
        "protocol.http.allow=always",
        "-c",
        "http.curloptResolve=example.org:443:93.184.215.14,[2606:2800:21f::1]",
    ]


def test_git_network_options_pin_ascii_host_names(monkeypatch):
    """Resolve and pin internationalised host names in their ASCII form."""
    hostnames = _resolving(monkeypatch, "93.184.215.14")
    options = _get_git_network_options("https://bücher.example/repo.git")
    assert hostnames == ["xn--bcher-kva.example"]
    assert options[-1] == "http.curloptResolve=xn--bcher-kva.example:443:93.184.215.14"


@pytest.mark.parametrize(
    "url, public",
    [
        ("https://[2606:2800:21f::1]/repo.git", True),
        ("https://93.184.215.14:8443/repo.git", True),
        ("https://[::1]/repo.git", False),
        ("https://[64:ff9b::10.0.0.1]/repo.git", False),
        ("http://169.254.169.254/repo.git", False),
    ],
)
def test_git_network_options_check_address_literals(monkeypatch, url, public):
    """Check IP address literals directly, without pinning them."""
    hostnames = _resolving(monkeypatch)
    if public:
        options = _get_git_network_options(url)
        assert not any("curloptResolve" in option for option in options)
    else:
        with pytest.raises(REANAFetcherError, match="publicly reachable"):
            _get_git_network_options(url)
    assert hostnames == []


@pytest.mark.parametrize(
    "addresses", [("10.0.0.1",), ("93.184.215.14", "127.0.0.1"), ()]
)
def test_git_network_options_refuse_non_public_addresses(monkeypatch, addresses):
    """Refuse Git sources resolving to any address outside the public internet."""
    _resolving(monkeypatch, *addresses)
    with pytest.raises(REANAFetcherError, match="publicly reachable"):
        _get_git_network_options("https://example.org/repo.git")


def test_git_network_options_refuse_invalid_ports(monkeypatch):
    """Report an invalid port as a fetching error."""
    _resolving(monkeypatch, "93.184.215.14")
    with pytest.raises(REANAFetcherError, match="invalid port"):
        _get_git_network_options("https://example.org:99999/repo.git")


@pytest.mark.parametrize("port, resolved", [("", False), (":9100", True)])
def test_git_network_options_trust_configured_gitlab_hosts(monkeypatch, port, resolved):
    """Do not resolve or pin the standard ports of configured GitLab hosts."""
    hostnames = _resolving(monkeypatch, "93.184.215.14")
    with patch(
        "reana_server.fetcher.FETCHER_ALLOWED_GITLAB_HOSTNAMES", {"gitlab.example.org"}
    ):
        options = _get_git_network_options(f"https://gitlab.example.org{port}/g/r.git")
    assert bool(hostnames) is resolved
    assert any("curloptResolve" in option for option in options) is resolved


def test_git_network_options_bound_the_lookup(monkeypatch):
    """Stop waiting for a host name lookup at the deadline."""

    def slow_getaddrinfo(*args, **kwargs):
        time.sleep(1)
        return _address_info("93.184.215.14")

    monkeypatch.setattr(socket, "getaddrinfo", slow_getaddrinfo)
    started = time.monotonic()
    with pytest.raises(REANAFetcherError, match="Timed-out"):
        _get_git_network_options(
            "https://example.org/repo.git", deadline=time.monotonic() + 0.1
        )
    assert time.monotonic() - started < 0.9
    with pytest.raises(REANAFetcherError, match="Timed-out"):
        _get_git_network_options("https://example.org/repo.git", deadline=started)


def test_git_fetch_uses_network_options_and_one_deadline(monkeypatch, tmp_path):
    """Clone and fetch with pinned addresses, the lookup within the clone deadline."""
    _resolving(monkeypatch, "93.184.215.14")
    deadlines = []
    original_options = _get_git_network_options

    def network_options(url, deadline=None):
        deadlines.append(deadline)
        return original_options(url, deadline)

    monkeypatch.setattr(
        "reana_server.fetcher._get_git_network_options", network_options
    )
    commands = []
    fetcher = WorkflowFetcherGit(
        ParsedUrl("https://example.org/repo.git"), str(tmp_path / "output"), "v1"
    )

    def run_bounded_git(command, deadline=None):
        commands.append(command)
        deadlines.append(deadline)
        return len(commands) == 1

    monkeypatch.setattr(fetcher, "_run_bounded_git", run_bounded_git)
    with pytest.raises(REANAFetcherError, match="Cannot checkout"):
        fetcher.fetch()

    for command in commands:
        assert "http.curloptResolve=example.org:443:93.184.215.14" in command
    assert "clone" in commands[0] and "fetch" in commands[1]
    assert deadlines[0] is not None and deadlines[0] == deadlines[1]


def test_git_runs_without_proxies_or_system_configuration(monkeypatch, tmp_path):
    """Run Git without proxies and without system or global configuration."""
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example.org:3128")
    environments = []

    def popen(command, env=None, **kwargs):
        environments.append(env)
        raise OSError("not started")

    monkeypatch.setattr(subprocess, "Popen", popen)
    fetcher = WorkflowFetcherGit(ParsedUrl(GIT_URL), str(tmp_path / "output"))
    assert fetcher._run_bounded_git(["git", "clone"]) is False
    assert environments[0]["GIT_CONFIG_NOSYSTEM"] == "1"
    assert environments[0]["GIT_CONFIG_GLOBAL"] == os.devnull
    assert "HTTPS_PROXY" not in environments[0]


def test_git_does_not_start_after_the_deadline(monkeypatch, tmp_path):
    """Do not start Git when the deadline has passed during the lookup."""
    popen = Mock(side_effect=AssertionError("started"))
    monkeypatch.setattr(subprocess, "Popen", popen)
    fetcher = WorkflowFetcherGit(ParsedUrl(GIT_URL), str(tmp_path / "output"))
    with pytest.raises(REANAFetcherError, match="timed out"):
        fetcher._run_bounded_git(["git", "clone"], deadline=time.monotonic() - 0.001)
    popen.assert_not_called()
