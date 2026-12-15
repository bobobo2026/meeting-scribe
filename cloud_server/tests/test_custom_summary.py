"""Cloud hub /api/custom-summary: shared DeepSeek proxy safety & privacy."""

from __future__ import annotations

import sys
import time
from pathlib import Path

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]
CLOUD_DIR = ROOT / "cloud_server"
SERVER_APP_DIR = ROOT / "server" / "app"
for p in (str(CLOUD_DIR), str(SERVER_APP_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import analyzer as analyzer_mod  # noqa: E402
import app as cloud_app_mod  # noqa: E402
import telemetry as tel_mod  # noqa: E402

PROMPT = "请写家长课后反馈：【课程内容】【上课时间】【学生状态】【课后作业】【其他补充】"
SEGMENTS = [{"start": 0.0, "end": 3.0, "speaker": "我", "text": "今天学习分数加减法，作业是练习册第十二页。"}]


def _body(**overrides):
    body = {
        "title": "数学课",
        "duration": 1800,
        "segments": SEGMENTS,
        "templateName": "家长课后反馈",
        "templatePrompt": PROMPT,
    }
    body.update(overrides)
    return body


def _reset_limits(monkeypatch, per_min: int = 6) -> None:
    cloud_app_mod._rate_buckets.clear()
    cloud_app_mod._custom_summary_buckets.clear()
    monkeypatch.setattr(cloud_app_mod, "CUSTOM_SUMMARY_RATE_LIMIT_PER_MIN", per_min)
    monkeypatch.setattr(cloud_app_mod, "ACCESS_CODE", "")


def test_cloud_custom_summary_uses_server_key_and_ignores_client_llm(monkeypatch) -> None:
    _reset_limits(monkeypatch)
    monkeypatch.setenv("MEETING_LLM_API_BASE", "https://api.deepseek.com/v1")
    monkeypatch.setenv("MEETING_LLM_API_KEY", "sk-server-secret-key-9999")
    monkeypatch.setenv("MEETING_LLM_MODEL", "deepseek-chat")
    seen: dict[str, str] = {}

    async def fake_chat_text(**kwargs):
        seen["api_base"] = kwargs["api_base"]
        seen["api_key"] = kwargs["api_key"]
        return "【课程内容】分数加减法"

    monkeypatch.setattr(analyzer_mod, "_call_chat_text", fake_chat_text)
    client = TestClient(cloud_app_mod.app)
    resp = client.post(
        "/api/custom-summary",
        json=_body(llmConfig={"apiBase": "http://169.254.169.254/latest", "apiKey": "x", "model": "evil"}),
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data == {"content": "【课程内容】分数加减法", "provider": "cloud:deepseek-chat", "templateName": "家长课后反馈"}
    # Client-supplied endpoints are never used (no SSRF / key relay) and the server key never leaks
    assert seen["api_base"] == "https://api.deepseek.com/v1"
    assert "sk-server-secret" not in resp.text


def test_cloud_custom_summary_validation_rate_limit_and_errors(monkeypatch) -> None:
    _reset_limits(monkeypatch, per_min=2)
    monkeypatch.delenv("MEETING_LLM_API_BASE", raising=False)
    monkeypatch.delenv("MEETING_LLM_API_KEY", raising=False)
    monkeypatch.setattr(analyzer_mod, "DEFAULT_LLM_CONFIG_PATH", Path("/nonexistent/llm_config.json"))
    client = TestClient(cloud_app_mod.app)

    assert client.post("/api/custom-summary", json=_body(templatePrompt="x" * 4001)).status_code == 400
    assert client.post("/api/custom-summary", json=_body(segments=[])).status_code == 400

    # No server LLM configured -> 503 with a generic message (no upstream details)
    r1 = client.post("/api/custom-summary", json=_body())
    assert r1.status_code == 503
    assert r1.json()["detail"] == "云端 AI 服务繁忙，请稍后重试"
    assert client.post("/api/custom-summary", json=_body()).status_code == 503
    # Third valid request in the same minute trips the dedicated limiter
    r3 = client.post("/api/custom-summary", json=_body())
    assert r3.status_code == 429


def test_cloud_custom_summary_rejects_oversized_body(monkeypatch) -> None:
    _reset_limits(monkeypatch)
    client = TestClient(cloud_app_mod.app)
    huge = [{"start": 0, "text": "字" * 1000} for _ in range(2500)]
    resp = client.post("/api/custom-summary", json=_body(segments=huge))
    assert resp.status_code == 413


def test_profession_telemetry_is_whitelisted(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("MEETING_SCRIBE_TELEMETRY_DB", str(tmp_path / "t.db"))
    monkeypatch.setenv("TELEMETRY_ADMIN_TOKEN", "secret-admin-token-123")
    cloud_app_mod._telemetry_rate_buckets.clear()
    tel_mod.telemetry_store._explicit_path = tmp_path / "t.db"
    tel_mod.telemetry_store._initialized_path = None
    client = TestClient(cloud_app_mod.app)
    now = int(time.time())
    base = {"client_id": "client-uuid-0042", "platform": "macos", "app_version": "0.5.3", "ts": now}
    resp = client.post(
        "/api/telemetry/events",
        json={
            "events": [
                {**base, "event_name": "profession_selected", "props": {"profession": "teacher", "customLabel": "律师"}},
                {
                    **base,
                    "event_name": "custom_summary_generated",
                    "props": {
                        "profession": "teacher",
                        "success": True,
                        "templatePrompt": "【课程内容】绝密",
                        "content": "小明家长您好",
                    },
                },
                {**base, "event_name": "custom_summary_generated", "props": {"profession": "hacker", "success": False}},
                {**base, "event_name": "export_clicked", "props": {"format": "wechat_custom"}},
            ]
        },
    )
    assert resp.status_code == 200
    assert resp.json()["accepted"] == 4

    events = client.get(
        "/api/telemetry/events?range=24h&include_dev=true",
        headers={"Authorization": "Bearer secret-admin-token-123"},
    ).json()["events"]
    dump = str(events)
    assert "绝密" not in dump and "小明家长" not in dump and "律师" not in dump
    props = [e["props"] for e in events if e["eventName"] == "custom_summary_generated"]
    assert {"profession": "teacher", "success": True} in props
    assert {"success": False} in props  # unknown profession value dropped

    overview = client.get(
        "/api/telemetry/overview?range=24h&include_dev=true",
        headers={"Authorization": "Bearer secret-admin-token-123"},
    ).json()
    assert overview["kpi"]["customSummaryGenerated"] == 1
    assert overview["kpi"]["customSummaryFailed"] == 1
    assert overview["distributions"]["professions"][0]["key"] == "teacher"
    assert any(x["key"] == "wechat_custom" for x in overview["distributions"]["exports"])
