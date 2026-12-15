"""Tests for the profession-template custom summary pipeline (local engine)."""

from __future__ import annotations

import asyncio

import pytest
from fastapi.testclient import TestClient

import app.analyzer as analyzer_mod
import app.main as main_mod

TEACHER_PROMPT = (
    "请以老师口吻写课后反馈，按以下板块输出：\n"
    "【课程内容】【上课时间】【学生状态】【课后作业】【其他补充】"
)

SEGMENTS = [
    {"start": 0.0, "end": 4.0, "speaker": "我", "source": "mic", "text": "今天我们学习分数的加减法。"},
    {"start": 5.0, "end": 8.0, "speaker": "参会人 A", "source": "remote", "text": "老师我会了，作业是练习册第十二页吗？"},
]


def _payload(**overrides):
    body = {
        "title": "五年级数学",
        "duration": 3600,
        "recordedAt": "2026年12月15日（周二）19:00",
        "segments": SEGMENTS,
        "templateName": "家长课后反馈",
        "templatePrompt": TEACHER_PROMPT,
    }
    body.update(overrides)
    return body


def test_custom_summary_endpoint_uses_request_llm_and_cleans_markdown(monkeypatch) -> None:
    captured: dict[str, str] = {}

    async def fake_chat_text(**kwargs):
        captured.update(
            api_base=kwargs["api_base"],
            model=kwargs["model"],
            system=kwargs["system_prompt"],
            user=kwargs["user_prompt"],
        )
        return "```\n## 课程内容\n**分数**加减法\n【课后作业】练习册第 12 页\n```"

    monkeypatch.setattr(analyzer_mod, "_call_chat_text", fake_chat_text)
    client = TestClient(main_mod.app)
    resp = client.post(
        "/api/custom-summary",
        json=_payload(llmConfig={"apiBase": "https://api.deepseek.com/v1", "apiKey": "sk-user-key-123456", "model": "deepseek-chat"}),
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["content"] == "【课程内容】\n分数加减法\n【课后作业】练习册第 12 页"
    assert data["provider"] == "llm:deepseek-chat"
    assert data["templateName"] == "家长课后反馈"
    assert "sk-user-key" not in resp.text
    assert captured["api_base"] == "https://api.deepseek.com/v1"
    assert captured["system"] == analyzer_mod.CUSTOM_SUMMARY_SYSTEM_PROMPT
    assert "【总结模板：家长课后反馈】" in captured["user"]
    assert "【上课时间】" in captured["user"]
    assert "录音开始时间：2026年12月15日（周二）19:00" in captured["user"]
    assert "[00:05] 参会人 A: 老师我会了" in captured["user"]


@pytest.mark.parametrize(
    "overrides, fragment",
    [
        ({"templatePrompt": "   "}, "模板内容不能为空"),
        ({"templatePrompt": "长" * 4001}, "不能超过 4000 字"),
        ({"segments": []}, "没有可用的逐字稿"),
        ({"segments": [{"start": 0, "text": "嗯"}]}, "没有可用的逐字稿"),
    ],
)
def test_custom_summary_endpoint_validates_input(overrides, fragment) -> None:
    client = TestClient(main_mod.app)
    resp = client.post("/api/custom-summary", json=_payload(**overrides))
    assert resp.status_code == 400
    assert fragment in resp.json()["detail"]


def test_custom_summary_without_llm_returns_503_instead_of_fake_content() -> None:
    # conftest disables the cloud hub fallback and isolates llm_config.json
    client = TestClient(main_mod.app)
    resp = client.post("/api/custom-summary", json=_payload())
    assert resp.status_code == 503
    assert "暂时无法生成专属总结" in resp.json()["detail"]


def test_custom_summary_falls_back_to_cloud_hub(monkeypatch) -> None:
    monkeypatch.setenv("MEETING_SCRIBE_DISABLE_CLOUD_ANALYZE", "0")
    monkeypatch.setenv("MEETING_SCRIBE_CLOUD_URL", "https://cloud.example.test/meeting-scribe")
    sent: dict = {}

    class FakeResp:
        status_code = 200

        @staticmethod
        def json():
            return {"content": "【课程内容】分数", "provider": "cloud:deepseek-chat"}

    class FakeClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, url, headers=None, json=None):
            sent["url"] = url
            sent["json"] = json
            return FakeResp()

    monkeypatch.setattr(analyzer_mod.httpx, "AsyncClient", FakeClient)
    res = asyncio.run(
        analyzer_mod.generate_custom_summary(
            title="五年级数学",
            segments=SEGMENTS,
            duration=60,
            template_prompt=TEACHER_PROMPT,
            template_name="家长课后反馈",
        )
    )
    assert res == {"content": "【课程内容】分数", "provider": "cloud:deepseek-chat"}
    assert sent["url"] == "https://cloud.example.test/meeting-scribe/api/custom-summary"
    assert sent["json"]["templatePrompt"] == TEACHER_PROMPT
    assert "llmConfig" not in sent["json"]


def test_long_recordings_use_map_reduce_before_applying_template(monkeypatch) -> None:
    calls: list[str] = []

    async def fake_chat_text(**kwargs):
        calls.append(kwargs["system_prompt"])
        if kwargs["system_prompt"] == analyzer_mod.CUSTOM_SUMMARY_SYSTEM_PROMPT:
            assert "分段要点笔记" in kwargs["user_prompt"]
            return "【课程内容】整节课回顾"
        return "- 要点"

    monkeypatch.setattr(analyzer_mod, "_call_chat_text", fake_chat_text)
    long_segments = [
        {"start": float(i * 10), "end": float(i * 10 + 9), "speaker": "我", "text": "这是一段比较长的讲解内容" * 8}
        for i in range(400)
    ]
    res = asyncio.run(
        analyzer_mod.generate_custom_summary(
            title="长课",
            segments=long_segments,
            duration=4000,
            template_prompt=TEACHER_PROMPT,
            template_name="家长课后反馈",
            llm_config={"apiBase": "http://127.0.0.1:11434/v1", "apiKey": "", "model": "qwen2.5:7b"},
        )
    )
    assert res["content"] == "【课程内容】整节课回顾"
    assert calls[-1] == analyzer_mod.CUSTOM_SUMMARY_SYSTEM_PROMPT
    assert calls.count(analyzer_mod.CUSTOM_SUMMARY_SYSTEM_PROMPT) == 1
    assert len(calls) >= 3


def test_standard_reanalyze_route_unchanged(monkeypatch) -> None:
    client = TestClient(main_mod.app)
    resp = client.post(
        "/api/meetings/reanalyze",
        json={"title": "周会", "duration": 8, "segments": SEGMENTS},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert set(body.keys()) == {"speakerStats", "analysis"}
    assert "customSummaries" not in body["analysis"]
