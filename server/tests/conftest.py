"""Isolate server tests from real user Application Support configs."""

from __future__ import annotations

from pathlib import Path
import pytest

import app.analyzer as analyzer_mod


@pytest.fixture(autouse=True)
def _isolate_llm_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(analyzer_mod, "DEFAULT_LLM_CONFIG_PATH", tmp_path / "llm_config.json")
    monkeypatch.delenv("MEETING_LLM_API_BASE", raising=False)
    monkeypatch.delenv("MEETING_LLM_API_KEY", raising=False)
    monkeypatch.delenv("MEETING_LLM_MODEL", raising=False)
    monkeypatch.setenv("MEETING_SCRIBE_DISABLE_CLOUD_ANALYZE", "1")
