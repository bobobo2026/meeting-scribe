"""Ultra-lightweight cloud hub for Meeting Scribe (DeepSeek analysis proxy + optional cloud ASR + release status)."""

from __future__ import annotations

import json
import os
import resource
import sys
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

# Ensure cloud server never recursively calls itself on LLM error
os.environ["MEETING_SCRIBE_DISABLE_CLOUD_ANALYZE"] = "1"

from analyzer import (  # noqa: E402
    CustomSummaryError,
    analyze_meeting,
    compute_speaker_stats,
    generate_custom_summary,
    get_llm_config_status,
    validate_custom_summary_input,
)
from telemetry import check_admin_token, telemetry_store  # noqa: E402

app = FastAPI(title="Meeting Scribe Cloud Hub", version="0.4.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

RELEASES_DIR = Path(os.getenv("MEETING_SCRIBE_RELEASES_DIR", "/opt/meeting-scribe-cloud/releases"))
ADMIN_DASHBOARD_HTML = Path(__file__).resolve().parent / "admin" / "telemetry.html"
ACCESS_CODE = os.getenv("MEETING_SCRIBE_ACCESS_CODE", "").strip()
RATE_LIMIT_PER_MIN = int(os.getenv("MEETING_SCRIBE_RATE_LIMIT_PER_MIN", "20"))
CUSTOM_SUMMARY_RATE_LIMIT_PER_MIN = int(os.getenv("MEETING_SCRIBE_CUSTOM_SUMMARY_RATE_LIMIT_PER_MIN", "6"))
CUSTOM_SUMMARY_MAX_BODY_BYTES = 2 * 1024 * 1024
TELEMETRY_RATE_LIMIT_PER_MIN = int(os.getenv("MEETING_SCRIBE_TELEMETRY_RATE_LIMIT_PER_MIN", "120"))
_rate_buckets: dict[str, list[float]] = defaultdict(list)
_custom_summary_buckets: dict[str, list[float]] = defaultdict(list)
_telemetry_rate_buckets: dict[str, list[float]] = defaultdict(list)


def _client_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for", "").split(",")[0].strip()
    if fwd:
        return fwd
    return request.client.host if request.client else "unknown"


def _enforce_guard(request: Request) -> None:
    if ACCESS_CODE:
        supplied = request.headers.get("x-access-code", "").strip()
        if supplied != ACCESS_CODE:
            raise HTTPException(status_code=401, detail="访问口令无效，请联系管理员获取最新口令")

    ip = _client_ip(request)
    now = time.monotonic()
    bucket = [t for t in _rate_buckets[ip] if now - t < 60.0]
    if len(bucket) >= RATE_LIMIT_PER_MIN:
        raise HTTPException(status_code=429, detail="请求过于频繁，请稍后 1 分钟再试")
    bucket.append(now)
    _rate_buckets[ip] = bucket
    if len(_rate_buckets) > 500:
        stale = [k for k, v in _rate_buckets.items() if not v or now - v[-1] > 120.0]
        for k in stale:
            _rate_buckets.pop(k, None)


def _current_rss_mb() -> float:
    if sys.platform.startswith("linux"):
        try:
            for line in Path("/proc/self/status").read_text(encoding="utf-8").splitlines():
                if line.startswith("VmRSS:"):
                    kb = int(line.split()[1])
                    return round(kb / 1024.0, 1)
        except Exception:
            pass
    usage = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    if sys.platform == "darwin":
        return round(usage / (1024 * 1024), 1)
    return round(usage / 1024.0, 1)


def _read_latest_version() -> str:
    manifest = RELEASES_DIR / "latest.json"
    if not manifest.is_file():
        return ""
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
        return str(data.get("version") or "")
    except Exception:
        return ""


class AnalyzeRequest(BaseModel):
    title: str = "腾讯会议纪要"
    duration: float = 0.0
    segments: list[dict[str, Any]] = Field(default_factory=list)
    llmConfig: dict[str, str] | None = None


class CustomSummaryRequest(BaseModel):
    title: str = Field(default="未命名录音", max_length=200)
    duration: float = 0.0
    recordedAt: str = Field(default="", max_length=64)
    segments: list[dict[str, Any]] = Field(default_factory=list)
    templateName: str = Field(default="", max_length=80)
    templatePrompt: str = Field(default="", max_length=20000)


def _enforce_custom_summary_limit(request: Request) -> None:
    """Stricter per-IP budget than /api/analyze: free-form prompts are pricier and easier to abuse."""
    ip = _client_ip(request)
    now = time.monotonic()
    bucket = [t for t in _custom_summary_buckets[ip] if now - t < 60.0]
    if len(bucket) >= CUSTOM_SUMMARY_RATE_LIMIT_PER_MIN:
        raise HTTPException(status_code=429, detail="生成太频繁了，请稍等 1 分钟再试")
    bucket.append(now)
    _custom_summary_buckets[ip] = bucket
    if len(_custom_summary_buckets) > 500:
        stale = [k for k, v in _custom_summary_buckets.items() if not v or now - v[-1] > 120.0]
        for k in stale:
            _custom_summary_buckets.pop(k, None)


@app.get("/api/health")
async def health() -> dict[str, Any]:
    llm_status = get_llm_config_status()
    cloud_asr_base = os.getenv("MEETING_CLOUD_ASR_BASE", "").strip()
    cloud_asr_key = os.getenv("MEETING_CLOUD_ASR_KEY", "").strip()
    return {
        "status": "ok",
        "service": "meeting-scribe-cloud",
        "latestVersion": _read_latest_version(),
        "cloudAsrConfigured": bool(cloud_asr_base and cloud_asr_key),
        "cloudAsrModel": os.getenv("MEETING_CLOUD_ASR_MODEL", "") if (cloud_asr_base and cloud_asr_key) else "",
        "accessCodeRequired": bool(ACCESS_CODE),
        "rssMb": _current_rss_mb(),
        **llm_status,
    }


@app.post("/api/analyze")
async def analyze(request: Request, payload: AnalyzeRequest) -> dict[str, Any]:
    _enforce_guard(request)
    if len(payload.segments) > 4000:
        raise HTTPException(status_code=400, detail="单次分析逐字稿分段数超限")

    stats = compute_speaker_stats(payload.segments, total_duration=payload.duration or None)
    analysis = await analyze_meeting(
        title=payload.title,
        segments=payload.segments,
        duration=payload.duration,
        llm_config=payload.llmConfig,
    )
    if isinstance(analysis, dict) and str(analysis.get("provider", "")).startswith("llm:"):
        analysis["provider"] = "cloud:" + str(analysis["provider"]).split(":", 1)[1]
    return {
        "speakerStats": stats,
        "analysis": analysis,
    }


@app.post("/api/custom-summary")
async def custom_summary(request: Request, payload: CustomSummaryRequest) -> dict[str, Any]:
    """Profession-template summary via the shared DeepSeek key.

    Client-supplied LLM endpoints are intentionally NOT accepted here (no SSRF / key relay);
    the server key is never echoed back and errors never include upstream response bodies.
    """
    content_length = request.headers.get("content-length")
    if content_length and content_length.isdigit() and int(content_length) > CUSTOM_SUMMARY_MAX_BODY_BYTES:
        raise HTTPException(status_code=413, detail="单次提交的逐字稿过大")
    _enforce_guard(request)
    problem = validate_custom_summary_input(payload.templatePrompt, payload.segments, payload.templateName)
    if problem:
        raise HTTPException(status_code=400, detail=problem)
    _enforce_custom_summary_limit(request)
    try:
        result = await generate_custom_summary(
            title=payload.title,
            segments=payload.segments,
            duration=payload.duration,
            template_prompt=payload.templatePrompt.strip(),
            template_name=payload.templateName.strip(),
            recorded_at=payload.recordedAt.strip(),
            llm_config=None,
        )
    except CustomSummaryError:
        raise HTTPException(status_code=503, detail="云端 AI 服务繁忙，请稍后重试")
    provider = str(result.get("provider") or "")
    if provider.startswith("llm:"):
        provider = "cloud:" + provider.split(":", 1)[1]
    return {"content": result.get("content", ""), "provider": provider or "cloud", "templateName": payload.templateName.strip()}


@app.post("/api/cloud-transcribe")
async def cloud_transcribe(
    request: Request,
    audio: UploadFile = File(...),
    language: str = Form("zh"),
    apiBase: str = Form(""),
    apiKey: str = Form(""),
    model: str = Form(""),
) -> dict[str, Any]:
    """Optional zero-ML-footprint relay to an OpenAI-compatible cloud ASR endpoint."""
    _enforce_guard(request)
    eff_base = (apiBase or os.getenv("MEETING_CLOUD_ASR_BASE", "")).strip()
    eff_key = (apiKey or os.getenv("MEETING_CLOUD_ASR_KEY", "")).strip()
    eff_model = (model or os.getenv("MEETING_CLOUD_ASR_MODEL", "FunAudioLLM/SenseVoiceSmall")).strip()
    if not eff_base or not eff_key:
        raise HTTPException(
            status_code=503,
            detail="云端语音转写未配置，推荐在 Mac App 中一键启用免费本地 Whisper 引擎，或在设置中填写云端 ASR Key。",
        )

    raw_bytes = await audio.read()
    if len(raw_bytes) > 60 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="单个音频文件不能超过 60 MB")

    url = eff_base.rstrip("/") + "/audio/transcriptions"
    headers = {"Authorization": f"Bearer {eff_key}"}
    data: dict[str, str] = {"model": eff_model, "response_format": "verbose_json"}
    if language and language != "auto":
        data["language"] = language
    files = {"file": (audio.filename or "meeting.wav", raw_bytes, audio.content_type or "audio/wav")}

    async with httpx.AsyncClient(timeout=180.0) as client:
        resp = await client.post(url, headers=headers, data=data, files=files)
        if resp.status_code >= 400:
            raise HTTPException(status_code=502, detail=f"云端 ASR 返回错误 ({resp.status_code})：{resp.text[:240]}")
        payload = resp.json()

    segments: list[dict[str, Any]] = []
    raw_segs = payload.get("segments")
    if isinstance(raw_segs, list) and raw_segs:
        for seg in raw_segs:
            text = str(seg.get("text", "")).strip()
            if text:
                segments.append(
                    {
                        "start": round(float(seg.get("start", 0.0)), 2),
                        "end": round(float(seg.get("end", 0.0)), 2),
                        "text": text,
                    }
                )
    else:
        full_text = str(payload.get("text", "")).strip()
        if full_text:
            segments.append({"start": 0.0, "end": 1.0, "text": full_text})

    return {"segments": segments, "provider": f"cloud-asr:{eff_model}"}


# ==================== Privacy-First Product Telemetry ====================


class TelemetryBatchRequest(BaseModel):
    events: list[dict[str, Any]] = Field(default_factory=list)


def _enforce_telemetry_rate_limit(request: Request) -> None:
    ip = _client_ip(request)
    now = time.monotonic()
    bucket = [t for t in _telemetry_rate_buckets[ip] if now - t < 60.0]
    if len(bucket) >= TELEMETRY_RATE_LIMIT_PER_MIN:
        raise HTTPException(status_code=429, detail="telemetry rate limit exceeded")
    bucket.append(now)
    _telemetry_rate_buckets[ip] = bucket
    if len(_telemetry_rate_buckets) > 1000:
        stale = [k for k, v in _telemetry_rate_buckets.items() if not v or now - v[-1] > 120.0]
        for k in stale:
            _telemetry_rate_buckets.pop(k, None)


def _require_telemetry_admin(request: Request) -> None:
    auth = request.headers.get("authorization", "").strip()
    token = ""
    if auth.lower().startswith("bearer "):
        token = auth[7:].strip()
    if not token:
        token = request.headers.get("x-admin-token", "").strip()
    ok, status_code, detail = check_admin_token(token)
    if not ok:
        raise HTTPException(status_code=status_code, detail=detail)


@app.post("/api/telemetry/events")
async def ingest_telemetry_events(request: Request, payload: TelemetryBatchRequest) -> dict[str, Any]:
    """Anonymous, strictly whitelisted product usage & quality event ingestion."""
    _enforce_telemetry_rate_limit(request)
    content_length = request.headers.get("content-length")
    if content_length and content_length.isdigit() and int(content_length) > 65536:
        raise HTTPException(status_code=413, detail="telemetry payload too large")
    if len(payload.events) > 50:
        raise HTTPException(status_code=400, detail="too many events in a single batch (max 50)")
    accepted, dropped = telemetry_store.ingest_batch(payload.events)
    return {"ok": True, "accepted": accepted, "dropped": dropped}


@app.get("/api/telemetry/overview")
async def telemetry_overview(
    request: Request,
    range: str = "7d",
    include_dev: bool = False,
) -> dict[str, Any]:
    _require_telemetry_admin(request)
    return telemetry_store.query_overview(range_key=range, include_dev=include_dev)


@app.get("/api/telemetry/events")
async def telemetry_events(
    request: Request,
    range: str = "7d",
    include_dev: bool = False,
    event_name: str = "",
    limit: int = 100,
) -> dict[str, Any]:
    _require_telemetry_admin(request)
    items = telemetry_store.query_events(
        range_key=range,
        include_dev=include_dev,
        event_name=event_name,
        limit=limit,
    )
    return {"events": items, "count": len(items)}


@app.delete("/api/telemetry/dev-events")
async def telemetry_purge_dev_events(request: Request) -> dict[str, Any]:
    _require_telemetry_admin(request)
    deleted = telemetry_store.purge_dev_events()
    return {"ok": True, "deleted": deleted}


@app.get("/admin/telemetry", response_class=HTMLResponse)
@app.get("/admin/telemetry/", response_class=HTMLResponse)
async def telemetry_admin_dashboard() -> HTMLResponse:
    if not ADMIN_DASHBOARD_HTML.is_file():
        raise HTTPException(status_code=404, detail="telemetry dashboard asset missing")
    return HTMLResponse(
        content=ADMIN_DASHBOARD_HTML.read_text(encoding="utf-8"),
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
    )
