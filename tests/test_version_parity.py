"""Guard against version drift across pyproject.toml, package __version__, and server.json."""

from __future__ import annotations

import json
import re
from pathlib import Path

import statebar_mcp

ROOT = Path(__file__).resolve().parents[1]


def _read_pyproject_version() -> str:
    text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    try:
        import tomllib
    except ModuleNotFoundError:  # Python 3.10 compatibility
        match = re.search(r'(?m)^version\s*=\s*"([^"]+)"', text)
        assert match, "version not found in pyproject.toml"
        return match.group(1)
    return tomllib.loads(text)["project"]["version"]


def test_manifest_versions_stay_in_sync() -> None:
    version = _read_pyproject_version()
    assert statebar_mcp.__version__ == version

    server = json.loads((ROOT / "server.json").read_text(encoding="utf-8"))
    assert server["version"] == version
    oci_pkgs = [p for p in server.get("packages", []) if p.get("registryType") == "oci"]
    assert oci_pkgs, "server.json must declare an OCI package entry"
    for pkg in oci_pkgs:
        assert pkg["identifier"].endswith(f":{version}"), pkg["identifier"]

    pypi_pkgs = [p for p in server.get("packages", []) if p.get("registryType") == "pypi"]
    assert pypi_pkgs, "server.json must declare a PyPI package entry"
    for pkg in pypi_pkgs:
        assert pkg["version"] == version, pkg

    gemini_ext = json.loads((ROOT / "gemini-extension.json").read_text(encoding="utf-8"))
    assert gemini_ext["version"] == version
