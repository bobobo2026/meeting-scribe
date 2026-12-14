"""Unit tests for cloud_server privacy-first telemetry store, sanitizer, auth, and dashboard."""

from __future__ import annotations

import importlib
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

import app as cloud_app_mod  # noqa: E402
import telemetry as tel_mod  # noqa: E402


def _make_client(tmp_path: Path, monkeypatch, admin_token: str | None = "secret-admin-token-123"):
    db_file = tmp_path / "telemetry.db"
    monkeypatch.setenv("MEETING_SCRIBE_TELEMETRY_DB", str(db_file))
    if admin_token is None:
        monkeypatch.delenv("TELEMETRY_ADMIN_TOKEN", raising=False)
    else:
        monkeypatch.setenv("TELEMETRY_ADMIN_TOKEN", admin_token)
    cloud_app_mod._telemetry_rate_buckets.clear()
    tel_mod.telemetry_store._explicit_path = db_file
    tel_mod.telemetry_store._initialized_path = None
    return TestClient(cloud_app_mod.app)


def test_telemetry_whitelist_sanitizes_privacy_and_secrets(tmp_path: Path, monkeypatch) -> None:
    client = _make_client(tmp_path, monkeypatch)
    now = int(time.time())
    resp = client.post(
        "/api/telemetry/events",
        json={
            "events": [
                {
                    "event_name": "transcribe_complete",
                    "client_id": "client-uuid-0001",
                    "platform": "macos",
                    "app_version": "0.4.8",
                    "ts": now,
                    "props": {
                        "mode": "dual",
                        "engine": "mlx-whisper",
                        "diarizer": "campplus-192",
                        "audio_sec": 600.0,
                        "elapsed_sec": 45.2,
                        "rtf": 0.075,
                        "segments_count": 120,
                        "speakers_count": 3,
                        "vp_hits": 2,
                        # Forbidden privacy fields that MUST be stripped!
                        "transcript": "机密会议内容千万不能上传",
                        "text": "私密讲话",
                        "speaker": "张三",
                        "apiKey": "sk-1234567890abcdef",
                        "filePath": "/Users/alice/Desktop/secret.wav",
                        "embedding": [0.1, 0.2, 0.3],
                    },
                },
                {
                    "event_name": "feedback_submitted",
                    "client_id": "client-uuid-0001",
                    "platform": "macos",
                    "app_version": "0.4.8",
                    "ts": now,
                    "props": {
                        "rating": "down",
                        "tags": ["typos", "wrong_speaker", "evil_tag_ignored"],
                        "note": "文件在 /Users/alice/test.wav 且 key 是 sk-abcdef12345678 联系 alice@example.com 13800138000",
                        "engine": "mlx-whisper",
                        "mode": "dual",
                    },
                },
                {
                    # Unknown event must be dropped
                    "event_name": "dump_all_transcripts",
                    "client_id": "client-uuid-0001",
                    "props": {"text": "bad"},
                },
                {
                    # Invalid client_id must be dropped
                    "event_name": "studio_open",
                    "client_id": "x",
                    "props": {},
                },
            ]
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["accepted"] == 2
    assert body["dropped"] == 2

    ev_resp = client.get(
        "/api/telemetry/events?range=7d",
        headers={"Authorization": "Bearer secret-admin-token-123"},
    )
    assert ev_resp.status_code == 200
    events = ev_resp.json()["events"]
    assert len(events) == 2

    by_name = {e["eventName"]: e for e in events}
    tc = by_name["transcribe_complete"]
    assert tc["props"]["engine"] == "mlx-whisper"
    assert tc["props"]["rtf"] == 0.075
    for forbidden in ("transcript", "text", "speaker", "apiKey", "filePath", "embedding"):
        assert forbidden not in tc["props"]

    fb = by_name["feedback_submitted"]
    assert fb["props"]["tags"] == ["typos", "wrong_speaker"]
    note = fb["props"]["note"]
    assert "/Users/alice" not in note
    assert "sk-abcdef" not in note
    assert "alice@example.com" not in note
    assert "13800138000" not in note
    assert "[redacted]" in note


def test_telemetry_admin_auth_fail_closed_and_dashboard_html(tmp_path: Path, monkeypatch) -> None:
    # Unconfigured token -> 503 fail-closed
    client_no_tok = _make_client(tmp_path, monkeypatch, admin_token=None)
    assert client_no_tok.get("/api/telemetry/overview").status_code == 503

    # Configured token -> rejects missing/wrong token with 401
    client = _make_client(tmp_path, monkeypatch, admin_token="my-real-secret-token")
    assert client.get("/api/telemetry/overview").status_code == 401
    assert client.get("/api/telemetry/overview", headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert client.get("/api/telemetry/events", headers={"X-Admin-Token": "wrong"}).status_code == 401
    assert client.delete("/api/telemetry/dev-events").status_code == 401

    # Valid token passes
    ok_resp = client.get("/api/telemetry/overview", headers={"Authorization": "Bearer my-real-secret-token"})
    assert ok_resp.status_code == 200
    assert ok_resp.json()["kpi"]["totalEvents"] == 0

    # Dashboard HTML shell serves cleanly with zero embedded secret
    html_resp = client.get("/admin/telemetry")
    assert html_resp.status_code == 200
    assert "Meeting Scribe" in html_resp.text
    assert "my-real-secret-token" not in html_resp.text


def test_telemetry_overview_aggregation_and_dev_filtering(tmp_path: Path, monkeypatch) -> None:
    client = _make_client(tmp_path, monkeypatch)
    now = int(time.time())

    events = [
        {"event_name": "studio_open", "client_id": "user-mac-001", "platform": "macos", "app_version": "0.4.8", "ts": now},
        {"event_name": "record_start", "client_id": "user-mac-001", "platform": "macos", "app_version": "0.4.8", "ts": now, "props": {"mode": "dual", "trigger": "auto_tm"}},
        {"event_name": "record_stop", "client_id": "user-mac-001", "platform": "macos", "app_version": "0.4.8", "ts": now, "props": {"mode": "dual", "elapsed_sec": 300, "silent_warning": False}},
        {"event_name": "transcribe_complete", "client_id": "user-mac-001", "platform": "macos", "app_version": "0.4.8", "ts": now, "props": {"mode": "dual", "engine": "mlx-whisper", "audio_sec": 300, "elapsed_sec": 30, "rtf": 0.1}},
        {"event_name": "voiceprint_auto_hit", "client_id": "user-mac-001", "platform": "macos", "app_version": "0.4.8", "ts": now, "props": {"vp_hits": 2}},
        {"event_name": "export_clicked", "client_id": "user-mac-001", "platform": "macos", "app_version": "0.4.8", "ts": now, "props": {"format": "wechat_actions"}},
        {"event_name": "feedback_submitted", "client_id": "user-mac-001", "platform": "macos", "app_version": "0.4.8", "ts": now, "props": {"rating": "up", "engine": "mlx-whisper", "mode": "dual"}},
        # Second user on Windows with 1 silent warning + 1 failure + 1 down feedback
        {"event_name": "record_stop", "client_id": "user-win-002", "platform": "windows", "app_version": "0.4.8", "ts": now, "props": {"mode": "dual", "elapsed_sec": 60, "silent_warning": True, "remote_silent": True}},
        {"event_name": "transcribe_failed", "client_id": "user-win-002", "platform": "windows", "app_version": "0.4.8", "ts": now, "props": {"engine": "faster-whisper-cpu", "stage": "transcribing", "error_code": "engine_offline"}},
        {"event_name": "feedback_submitted", "client_id": "user-win-002", "platform": "windows", "app_version": "0.4.8", "ts": now, "props": {"rating": "down", "tags": ["missing_remote_audio"], "engine": "faster-whisper-cpu"}},
        # Dev event that MUST be excluded when include_dev=false
        {"event_name": "record_stop", "client_id": "dev-local-999", "platform": "macos", "app_version": "0.4.8", "is_dev": True, "ts": now, "props": {"mode": "dual", "elapsed_sec": 900}},
    ]
    r = client.post("/api/telemetry/events", json={"events": events})
    assert r.status_code == 200 and r.json()["accepted"] == len(events)

    headers = {"Authorization": "Bearer secret-admin-token-123"}
    ov = client.get("/api/telemetry/overview?range=7d&include_dev=false", headers=headers).json()
    kpi = ov["kpi"]
    assert kpi["dau"] == 2
    assert kpi["activeClients"] == 2
    assert kpi["totalRecordings"] == 2
    assert kpi["totalAudioMinutes"] == 6.0
    assert kpi["transcribeSuccessRate"] == 50.0
    assert kpi["avgRtf"] == 0.1
    assert kpi["feedbackPositiveRate"] == 50.0
    assert kpi["voiceprintAutoHits"] == 2
    assert kpi["silentWarnings"] == 1
    assert len(ov["activityByHour"]) == 24
    assert len(ov["activityByDay"]) == 7
    assert len(ov["recentIssues"]) == 2
    assert len(ov["recentFeedback"]) == 2

    # Including dev sees 3rd client
    ov_dev = client.get("/api/telemetry/overview?range=7d&include_dev=true", headers=headers).json()
    assert ov_dev["kpi"]["activeClients"] == 3
    assert ov_dev["kpi"]["totalRecordings"] == 3

    # Purge dev events cleans up only is_dev=1
    del_resp = client.delete("/api/telemetry/dev-events", headers=headers)
    assert del_resp.status_code == 200 and del_resp.json()["deleted"] == 1
    ov_after = client.get("/api/telemetry/overview?range=7d&include_dev=true", headers=headers).json()
    assert ov_after["kpi"]["activeClients"] == 2
