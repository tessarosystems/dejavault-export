"""Checks on the files that make the repository ready to publish."""

import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def text(name):
    return (ROOT / name).read_text(encoding="utf-8")


@pytest.mark.skipif(sys.version_info < (3, 11), reason="tomllib is in Python 3.11 and later")
def test_pyproject_homepage_and_build_backend():
    import tomllib
    data = tomllib.loads(text("pyproject.toml"))
    assert data["project"]["urls"]["Homepage"] == "https://tessarosystems.com/dejavault/meraki-backup"
    assert "hatchling>=1.27" in data["build-system"]["requires"]
    assert data["project"]["requires-python"] == ">=3.10"
    assert data["project"]["dependencies"] == ["httpx>=0.26,<1"]


def test_changelog_dates_the_release():
    assert "## 1.0.0 (2026-11-29)" in text("CHANGELOG.md")


def test_readme_badges_and_required_lines():
    readme = text("README.md")
    assert "github.com/tessarosystems/dejavault-export/actions/workflows/ci.yml/badge.svg" in readme
    assert "license-Apache%202.0" in readme
    assert "security@tessarosystems.com" in readme
    assert "https://tessarosystems.com/dejavault/meraki-backup" in readme
    flat = " ".join(readme.split())
    assert ("Not affiliated with or endorsed by Cisco. Cisco and Meraki are registered trademarks of Cisco "
            "Systems, Inc. and/or its affiliates.") in flat
    assert 'pip install "httpx[socks]"' in readme


def test_notice_trademark_and_sdk_citation():
    notice = " ".join(text("NOTICE").split())
    assert "Cisco and Meraki are registered trademarks of Cisco Systems, Inc. and/or its affiliates." in notice
    assert "meraki-sdk-4.7.0-get-operations.json" in notice and "MIT License" in notice


def test_contributing_exists():
    assert "Apache License 2.0" in text("CONTRIBUTING.md")


def test_ci_runs_windows_and_python_314():
    ci = text(".github/workflows/ci.yml")
    assert "windows-latest" in ci and '"3.14"' in ci and '"3.10"' in ci
    assert "ruff check" in ci and "pytest" in ci


def test_prose_has_no_hyphens_or_dashes():
    for name in ("README.md", "SECURITY.md", "CHANGELOG.md", "CONTRIBUTING.md", "docs/dockerhub.md"):
        t = re.sub(r"```.*?```|<!--.*?-->", "", text(name), flags=re.S)
        # Code, badges, URLs, addresses and ISO dates are not prose.
        t = re.sub(r"`[^`]*`|\[!\[.*?\)\]\(.*?\)|https?://\S+|\S+@\S+|\d{4}-\d{2}-\d{2}", "", t)
        for line in t.splitlines():
            if re.fullmatch(r"[\s|:\-]*", line):
                continue
            assert not re.search(r"[-–—]", line), f"{name}: {line}"


def test_dockerfile_is_pinned_small_and_runs_without_root():
    d = text("Dockerfile")
    assert re.search(r"python:3\.13-slim@sha256:[0-9a-f]{64}", d)
    assert "USER 10001:10001" in d and "WORKDIR /out" in d
    assert 'ENTRYPOINT ["dejavault-export"]' in d
    for label in ("source", "licenses", "description", "vendor", "version"):
        assert f"org.opencontainers.image.{label}=" in d
    assert 'org.opencontainers.image.licenses="Apache-2.0"' in d
    assert 'org.opencontainers.image.vendor="Tessaro Systems LLC"' in d
    ignore = text(".dockerignore").splitlines()
    assert ignore[ignore.index("*")] == "*" and "!src/" in ignore


def test_docker_workflow_pins_actions_and_keeps_least_privilege():
    wf = text(".github/workflows/docker.yml")
    uses = re.findall(r"uses: ([\w./-]+)@(\S+)", wf)
    assert uses and all(re.fullmatch(r"[0-9a-f]{40}", ref) for _, ref in uses), uses
    assert "docker/build-push-action" in {u for u, _ in uses}
    assert "permissions: {}" in wf and "packages: write" in wf and "contents: read" in wf
    assert "linux/amd64,linux/arm64" in wf
    assert "ghcr.io/tessarosystems/dejavault-export" in wf
    assert "docker.io/tessarosystems/dejavault-export,enable=${{ steps.hub.outputs.enabled == 'true' }}" in wf
    assert "type=semver,pattern={{version}}" in wf and "type=semver,pattern={{major}}.{{minor}}" in wf
    assert "latest=auto" in wf and 'tags: ["v*"]' in wf and "workflow_dispatch" in wf


def test_docker_hub_description_fits_its_limits():
    hub = text("docs/dockerhub.md")
    assert len(hub) < 25000
    short = re.search(r"<!-- Docker Hub short description \(under 100 characters\): (.*?) -->", hub).group(1)
    assert len(short) < 100
    assert "registered trademarks of Cisco" in " ".join(hub.split())


def test_changelog_has_the_docker_release():
    assert "## 1.0.1 (unreleased)" in text("CHANGELOG.md")
    assert "## Run with Docker" in text("README.md")
