"""Release metadata consistency (pyproject, runtime, CHANGELOG, README)."""

from __future__ import annotations

import re
from pathlib import Path

import tomllib

from saxo_api_client import __version__

ROOT = Path(__file__).resolve().parents[1]


def _project_version() -> str:
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    return str(data["project"]["version"])


def _changelog_head_version() -> str:
    for line in (ROOT / "CHANGELOG.md").read_text(encoding="utf-8").splitlines():
        if line.startswith("## "):
            return line.split()[1]
    raise AssertionError("CHANGELOG.md has no version heading")


def _readme_en_version() -> str:
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    m = re.search(r"\*\*Version:\*\* ([0-9]+\.[0-9]+\.[0-9]+)", text)
    assert m, "README.md missing **Version:** X.Y.Z"
    return m.group(1)


def _readme_ja_version() -> str:
    text = (ROOT / "README.ja.md").read_text(encoding="utf-8")
    m = re.search(r"\*\*版 ([0-9]+\.[0-9]+\.[0-9]+)\*\*", text)
    assert m, "README.ja.md missing **版 X.Y.Z**"
    return m.group(1)


def test_release_metadata_aligned() -> None:
    expected = _project_version()
    assert __version__ == expected
    assert _changelog_head_version() == expected
    assert _readme_en_version() == expected
    assert _readme_ja_version() == expected