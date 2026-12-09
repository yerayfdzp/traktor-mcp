"""Tests for traktor_mcp.config (temporary folders only)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from traktor_mcp import config


def _make_exe(base: Path, version: str) -> Path:
    exe = base / "Native Instruments" / f"Traktor Pro {version}" / f"Traktor Pro {version}.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"")
    return exe


def test_traktor_exe_picks_the_highest_version_as_numbers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("TRAKTOR_MCP_EXE", raising=False)
    monkeypatch.setattr(config.sys, "platform", "win32")
    monkeypatch.setenv("ProgramFiles", str(tmp_path))
    _make_exe(tmp_path, "4")
    _make_exe(tmp_path, "4.1")
    newest = _make_exe(tmp_path, "10")
    assert config.traktor_exe() == newest  # "10" sorts before "4" as text


def test_traktor_exe_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TRAKTOR_MCP_EXE", "D:/Apps/Traktor Pro 4.exe")
    assert config.traktor_exe() == Path("D:/Apps/Traktor Pro 4.exe")


def test_documents_uses_the_known_folder_on_windows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config.sys, "platform", "win32")
    monkeypatch.setattr(config, "_windows_documents", lambda: tmp_path / "OneDrive" / "Documents")
    assert config._documents() == tmp_path / "OneDrive" / "Documents"


def test_documents_falls_back_to_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config.Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(config.sys, "platform", "win32")
    monkeypatch.setattr(config, "_windows_documents", lambda: None)
    assert config._documents() == tmp_path / "Documents"
    monkeypatch.setattr(config.sys, "platform", "linux")
    assert config._documents() == tmp_path / "Documents"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows known folders")
def test_windows_documents_returns_an_existing_folder() -> None:
    folder = config._windows_documents()
    assert folder is not None and folder.is_dir()


def test_traktor_root_finds_the_newest_version_under_documents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("TRAKTOR_MCP_ROOT", raising=False)
    monkeypatch.setattr(config, "_documents", lambda: tmp_path)
    for version in ("3.11.1", "4.1.1", "4.10"):
        folder = tmp_path / "Native Instruments" / f"Traktor {version}"
        folder.mkdir(parents=True)
        (folder / config.COLLECTION_FILE).write_bytes(b"")
    assert config.traktor_root().name == "Traktor 4.10"
