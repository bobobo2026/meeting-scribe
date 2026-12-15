"""Privacy-first anonymous product telemetry store (SQLite WAL) and analytics aggregator."""

from __future__ import annotations

import hmac
import json
import os
import re
import sqlite3
import threading
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

CST = timezone(timedelta(hours=8))

ALLOWED_EVENTS: set[str] = {
    "studio_open",
    "record_start",
    "record_stop",
    "transcribe_complete",
    "transcribe_failed",
    "voiceprint_save",
    "voiceprint_auto_hit",
    "summary_generated",
    "summary_failed",
    "export_clicked",
    "playback_seek",
    "feedback_submitted",
    "bootstrap_failed",
    "profession_selected",
    "custom_summary_generated",
}

ALLOWED_PLATFORMS: set[str] = {"macos", "windows", "chrome", "web", "unknown"}

ALLOWED_FEEDBACK_TAGS: set[str] = {
    "typos",
    "wrong_speaker",
    "missing_remote_audio",
    "missing_mic_audio",
    "slow_speed",
    "poor_summary",
    "other",
}

FEEDBACK_TAG_LABELS: dict[str, str] = {
    "typos": "错别字较多",
    "wrong_speaker": "说话人分错",
    "missing_remote_audio": "没录到对方声音",
    "missing_mic_audio": "没录到我的声音",
    "slow_speed": "速度较慢",
    "poor_summary": "纪要不够准",
    "other": "其他",
}

PROFESSION_LABELS: dict[str, str] = {
    "general": "通用办公",
    "teacher": "教师 / 教培",
    "product": "产品 / 研发",
    "sales": "销售 / 客户成功",
    "custom": "自定义职业",
}

# Strict per-key validation schema: (kind, bounds/allowed_set)
# Any key NOT listed here is unconditionally dropped so transcripts, audio, names, keys, or paths can never enter storage.
ALLOWED_PROP_SPEC: dict[str, tuple[str, Any]] = {
    "mode": ("enum", {"dual", "system_only", "mic_only", "import", "unknown"}),
    "trigger": ("enum", {"manual", "auto_tm", "tray", "menubar", "quick_banner", "unknown"}),
    "engine": (
        "enum",
        {
            "mlx-whisper",
            "faster-whisper-cuda",
            "faster-whisper-cpu",
            "faster-whisper",
            "cloud",
            "unknown",
        },
    ),
    "diarizer": ("enum", {"campplus-192", "mfcc-74", "none", "unknown"}),
    "provider": ("short_str", 48),
    "format": (
        "enum",
        {
            "md",
            "txt",
            "srt",
            "json",
            "wav",
            "webm",
            "wechat_summary",
            "wechat_actions",
            "wechat_custom",
            "custom_md",
            "custom_txt",
            "copy_all",
            "unknown",
        },
    ),
    "theme": ("enum", {"dark", "light", "system"}),
    "accent": ("enum", {"emerald", "blue", "violet", "amber", "rose"}),
    "live_mode": ("bool", None),
    "fast_finalized": ("bool", None),
    "auto_record": ("bool", None),
    "has_local_engine": ("bool", None),
    "model_cached": ("bool", None),
    "silent_warning": ("bool", None),
    "mic_silent": ("bool", None),
    "remote_silent": ("bool", None),
    "permission_error": ("bool", None),
    "audio_sec": ("float", (0.0, 86400.0)),
    "elapsed_sec": ("float", (0.0, 86400.0)),
    "summary_elapsed_sec": ("float", (0.0, 3600.0)),
    "rtf": ("float", (0.0, 100.0)),
    "segments_count": ("int", (0, 200000)),
    "speakers_count": ("int", (0, 200)),
    "echo_filtered": ("int", (0, 200000)),
    "action_items_count": ("int", (0, 500)),
    "decisions_count": ("int", (0, 500)),
    "vp_hits": ("int", (0, 200)),
    "vp_total_saved": ("int", (0, 1000)),
    "vp_upgraded": ("bool", None),
    "vp_is_merge": ("bool", None),
    "vp_source": ("enum", {"remote", "mic", "unknown"}),
    "stage": (
        "enum",
        {
            "recording",
            "mic",
            "remote",
            "transcribing",
            "diarizing",
            "analyzing",
            "bootstrap",
            "upload",
            "cancelled",
            "unknown",
        },
    ),
    "error_code": ("token", 64),
    "rating": ("enum", {"up", "down"}),
    "tags": ("tags", ALLOWED_FEEDBACK_TAGS),
    "note": ("feedback_note", 160),
    # Profession picker: only the preset id (never custom labels, prompts or summary text)
    "profession": ("enum", {"general", "teacher", "product", "sales", "custom", "unknown"}),
    "success": ("bool", None),
}

_CLIENT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
_SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
_VERSION_RE = re.compile(r"^[A-Za-z0-9._-]{0,32}$")

# Redact accidental secrets, paths, emails, or phone numbers in optional user feedback notes
_SECRET_PATTERNS = [
    re.compile(r"sk-[A-Za-z0-9_-]{8,}"),
    re.compile(r"gh[pousr]_[A-Za-z0-9_]{12,}"),
    re.compile(r"(?i)bearer\s+[A-Za-z0-9._-]{10,}"),
    re.compile(r"/Users/[^\s,;]+"),
    re.compile(r"/home/[^\s,;]+"),
    re.compile(r"[A-Za-z]:\\Users\\[^\s,;]+"),
    re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"),
    re.compile(r"\b1[3-9]\d{9}\b"),
]


def _sanitize_feedback_note(raw: Any, max_len: int = 160) -> str:
    if not isinstance(raw, str):
        return ""
    cleaned = " ".join(raw.replace("\r", " ").replace("\n", " ").split()).strip()
    if not cleaned:
        return ""
    for pat in _SECRET_PATTERNS:
        cleaned = pat.sub("[redacted]", cleaned)
    return cleaned[:max_len]


def _sanitize_short_str(raw: Any, max_len: int = 48) -> str:
    if not isinstance(raw, str):
        return "unknown"
    cleaned = raw.strip()[:max_len]
    for pat in _SECRET_PATTERNS:
        cleaned = pat.sub("", cleaned)
    return cleaned or "unknown"


def validate_and_sanitize_event(raw: dict[str, Any], now_ts: int | None = None) -> dict[str, Any] | None:
    """Validate and strictly sanitize a single incoming telemetry event."""
    if not isinstance(raw, dict):
        return None

    now = int(now_ts if now_ts is not None else time.time())
    event_name = str(raw.get("event_name") or raw.get("event") or "").strip()
    if event_name not in ALLOWED_EVENTS:
        return None

    client_id = str(raw.get("client_id") or "").strip()
    if not _CLIENT_ID_RE.fullmatch(client_id):
        return None

    session_id = str(raw.get("session_id") or "").strip()
    if session_id and not _CLIENT_ID_RE.fullmatch(session_id):
        session_id = ""

    platform = str(raw.get("platform") or "unknown").strip().lower()
    if platform not in ALLOWED_PLATFORMS:
        platform = "unknown"

    app_version = str(raw.get("app_version") or "").strip()
    if not _VERSION_RE.fullmatch(app_version):
        app_version = ""

    is_dev = 1 if bool(raw.get("is_dev")) else 0

    raw_ts = raw.get("ts")
    event_ts = now
    if isinstance(raw_ts, (int, float)):
        val = int(raw_ts / 1000) if raw_ts > 1e12 else int(raw_ts)
        # Clamp client clock skew to [now - 7d, now + 10m]
        if now - 7 * 86400 <= val <= now + 600:
            event_ts = val

    raw_props = raw.get("props")
    sanitized_props: dict[str, Any] = {}
    if isinstance(raw_props, dict):
        for key, value in raw_props.items():
            if not isinstance(key, str) or key not in ALLOWED_PROP_SPEC:
                continue
            if key == "note" and event_name != "feedback_submitted":
                continue
            kind, rule = ALLOWED_PROP_SPEC[key]
            if kind == "bool":
                sanitized_props[key] = bool(value)
            elif kind == "int":
                if isinstance(value, bool):
                    continue
                try:
                    iv = int(round(float(value)))
                except (TypeError, ValueError):
                    continue
                lo, hi = rule
                sanitized_props[key] = max(lo, min(hi, iv))
            elif kind == "float":
                if isinstance(value, bool):
                    continue
                try:
                    fv = float(value)
                except (TypeError, ValueError):
                    continue
                if fv != fv:  # NaN check
                    continue
                lo, hi = rule
                sanitized_props[key] = round(max(lo, min(hi, fv)), 3)
            elif kind == "enum":
                sv = str(value).strip().lower()
                if sv in rule:
                    sanitized_props[key] = sv
            elif kind == "token":
                sv = str(value).strip()[:rule]
                if _SAFE_TOKEN_RE.fullmatch(sv):
                    sanitized_props[key] = sv
            elif kind == "short_str":
                sanitized_props[key] = _sanitize_short_str(value, rule)
            elif kind == "tags":
                if isinstance(value, list):
                    valid_tags: list[str] = []
                    for item in value:
                        t = str(item).strip().lower()
                        if t in rule and t not in valid_tags:
                            valid_tags.append(t)
                        if len(valid_tags) >= 6:
                            break
                    sanitized_props[key] = valid_tags
            elif kind == "feedback_note":
                note = _sanitize_feedback_note(value, rule)
                if note:
                    sanitized_props[key] = note

    return {
        "received_at": now,
        "event_ts": event_ts,
        "event_name": event_name,
        "client_id": client_id,
        "session_id": session_id,
        "platform": platform,
        "app_version": app_version,
        "is_dev": is_dev,
        "props": sanitized_props,
    }


def check_admin_token(supplied_token: str | None) -> tuple[bool, int, str]:
    """Fail-closed constant-time admin token check."""
    expected = os.getenv("TELEMETRY_ADMIN_TOKEN", "").strip()
    if not expected:
        return False, 503, "服务端尚未配置 TELEMETRY_ADMIN_TOKEN，监控查询已锁定"
    supplied = (supplied_token or "").strip()
    if not supplied or not hmac.compare_digest(supplied, expected):
        return False, 401, "管理员 Token 无效或缺失"
    return True, 200, "ok"


def _range_to_seconds(range_key: str) -> tuple[str, int]:
    key = (range_key or "7d").strip().lower()
    if key == "24h":
        return "24h", 86400
    if key == "30d":
        return "30d", 30 * 86400
    return "7d", 7 * 86400


class TelemetryStore:
    """Lightweight SQLite WAL store for anonymous product telemetry."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        self._explicit_path = Path(db_path) if db_path else None
        self._lock = threading.Lock()
        self._initialized_path: Path | None = None

    @property
    def db_path(self) -> Path:
        if self._explicit_path is not None:
            return self._explicit_path
        env_path = os.getenv("MEETING_SCRIBE_TELEMETRY_DB", "").strip()
        if env_path:
            return Path(env_path)
        return Path("/opt/meeting-scribe-cloud/data/telemetry.db")

    def _connect(self) -> sqlite3.Connection:
        path = self.db_path
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        if self._initialized_path != path:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA busy_timeout=5000;")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS telemetry_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    received_at INTEGER NOT NULL,
                    event_ts INTEGER NOT NULL,
                    event_name TEXT NOT NULL,
                    client_id TEXT NOT NULL,
                    session_id TEXT NOT NULL DEFAULT '',
                    platform TEXT NOT NULL DEFAULT 'unknown',
                    app_version TEXT NOT NULL DEFAULT '',
                    is_dev INTEGER NOT NULL DEFAULT 0,
                    props_json TEXT NOT NULL DEFAULT '{}'
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_tel_ts ON telemetry_events(received_at)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_tel_name_ts ON telemetry_events(event_name, received_at)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_tel_client_ts ON telemetry_events(client_id, received_at)")
            conn.commit()
            self._initialized_path = path
        return conn

    def ingest_batch(self, raw_events: list[dict[str, Any]], now_ts: int | None = None) -> tuple[int, int]:
        now = int(now_ts if now_ts is not None else time.time())
        accepted: list[tuple[Any, ...]] = []
        dropped = 0
        for raw in raw_events:
            clean = validate_and_sanitize_event(raw, now_ts=now)
            if clean is None:
                dropped += 1
                continue
            accepted.append(
                (
                    clean["received_at"],
                    clean["event_ts"],
                    clean["event_name"],
                    clean["client_id"],
                    clean["session_id"],
                    clean["platform"],
                    clean["app_version"],
                    clean["is_dev"],
                    json.dumps(clean["props"], ensure_ascii=False, separators=(",", ":")),
                )
            )
        if not accepted:
            return 0, dropped

        with self._lock:
            conn = self._connect()
            try:
                conn.executemany(
                    """
                    INSERT INTO telemetry_events
                    (received_at, event_ts, event_name, client_id, session_id, platform, app_version, is_dev, props_json)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    accepted,
                )
                # Keep database compact: prune records older than 180 days
                cutoff = now - 180 * 86400
                conn.execute("DELETE FROM telemetry_events WHERE received_at < ?", (cutoff,))
                conn.commit()
            finally:
                conn.close()
        return len(accepted), dropped

    def purge_dev_events(self) -> int:
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute("DELETE FROM telemetry_events WHERE is_dev = 1")
                conn.commit()
                return int(cur.rowcount or 0)
            finally:
                conn.close()

    def query_events(
        self,
        *,
        range_key: str = "7d",
        include_dev: bool = False,
        event_name: str = "",
        limit: int = 100,
        now_ts: int | None = None,
    ) -> list[dict[str, Any]]:
        now = int(now_ts if now_ts is not None else time.time())
        _, span = _range_to_seconds(range_key)
        since = now - span
        safe_limit = max(1, min(500, int(limit)))

        sql = [
            "SELECT id, received_at, event_ts, event_name, client_id, session_id, platform, app_version, is_dev, props_json",
            "FROM telemetry_events WHERE received_at >= ?",
        ]
        params: list[Any] = [since]
        if not include_dev:
            sql.append("AND is_dev = 0")
        ev = event_name.strip()
        if ev and ev in ALLOWED_EVENTS:
            sql.append("AND event_name = ?")
            params.append(ev)
        sql.append("ORDER BY received_at DESC, id DESC LIMIT ?")
        params.append(safe_limit)

        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(" ".join(sql), params).fetchall()
            finally:
                conn.close()

        out: list[dict[str, Any]] = []
        for r in rows:
            try:
                props = json.loads(r["props_json"] or "{}")
            except Exception:
                props = {}
            dt_cst = datetime.fromtimestamp(int(r["event_ts"]), tz=CST).strftime("%Y-%m-%d %H:%M:%S")
            out.append(
                {
                    "id": int(r["id"]),
                    "receivedAt": int(r["received_at"]),
                    "eventTs": int(r["event_ts"]),
                    "timeCst": dt_cst,
                    "eventName": str(r["event_name"]),
                    "clientIdShort": str(r["client_id"])[:8],
                    "platform": str(r["platform"]),
                    "appVersion": str(r["app_version"]),
                    "isDev": bool(r["is_dev"]),
                    "props": props,
                }
            )
        return out

    def query_overview(
        self,
        *,
        range_key: str = "7d",
        include_dev: bool = False,
        now_ts: int | None = None,
    ) -> dict[str, Any]:
        now = int(now_ts if now_ts is not None else time.time())
        norm_range, span = _range_to_seconds(range_key)
        since_range = now - span
        since_7d = now - 7 * 86400
        since_24h = now - 86400
        query_since = min(since_range, since_7d)

        dev_clause = "" if include_dev else "AND is_dev = 0"
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    f"""
                    SELECT id, received_at, event_ts, event_name, client_id, platform, app_version, is_dev, props_json
                    FROM telemetry_events
                    WHERE received_at >= ? {dev_clause}
                    ORDER BY received_at ASC, id ASC
                    """,
                    (query_since,),
                ).fetchall()
            finally:
                conn.close()

        dau_clients: set[str] = set()
        wau_clients: set[str] = set()
        range_clients: set[str] = set()

        total_events = 0
        record_starts = 0
        record_stops = 0
        silent_warnings = 0
        total_audio_sec = 0.0
        transcribe_ok = 0
        transcribe_fail = 0
        rtf_values: list[float] = []
        transcribe_elapsed_values: list[float] = []
        summary_ok = 0
        summary_fail = 0
        vp_saves = 0
        vp_auto_hits = 0
        feedback_up = 0
        feedback_down = 0

        # Per-client latest platform/version so device distributions count unique devices cleanly
        client_platform: dict[str, str] = {}
        client_version: dict[str, str] = {}

        record_modes: Counter[str] = Counter()
        record_triggers: Counter[str] = Counter()
        asr_engines: Counter[str] = Counter()
        export_formats: Counter[str] = Counter()
        summary_providers: Counter[str] = Counter()
        error_reasons: Counter[str] = Counter()
        feedback_tags: Counter[str] = Counter()
        profession_selections: Counter[str] = Counter()
        custom_summary_by_profession: Counter[str] = Counter()
        custom_summary_ok = 0
        custom_summary_fail = 0

        # Hourly buckets (0..23 CST)
        hourly_events = [0] * 24
        hourly_recordings = [0] * 24
        hourly_clients: list[set[str]] = [set() for _ in range(24)]

        # Daily buckets in CST covering selected range
        now_cst = datetime.fromtimestamp(now, tz=CST)
        day_count = 1 if norm_range == "24h" else (7 if norm_range == "7d" else 30)
        day_keys = [
            (now_cst - timedelta(days=offset)).strftime("%Y-%m-%d")
            for offset in range(day_count - 1, -1, -1)
        ]
        daily_map: dict[str, dict[str, Any]] = {
            dk: {
                "date": dk,
                "clients": set(),
                "recordings": 0,
                "audioSec": 0.0,
                "transcribeOk": 0,
                "transcribeFail": 0,
                "events": 0,
            }
            for dk in day_keys
        }

        recent_issues: list[dict[str, Any]] = []
        recent_feedback: list[dict[str, Any]] = []

        for r in rows:
            recv = int(r["received_at"])
            ev_ts = int(r["event_ts"])
            cid = str(r["client_id"])
            if recv >= since_24h:
                dau_clients.add(cid)
            if recv >= since_7d:
                wau_clients.add(cid)
            if recv < since_range:
                continue

            total_events += 1
            range_clients.add(cid)
            ev_name = str(r["event_name"])
            plat = str(r["platform"] or "unknown")
            ver = str(r["app_version"] or "unknown")
            client_platform[cid] = plat
            if ver:
                client_version[cid] = ver

            try:
                props = json.loads(r["props_json"] or "{}")
            except Exception:
                props = {}

            dt_cst = datetime.fromtimestamp(ev_ts, tz=CST)
            hr = dt_cst.hour
            hourly_events[hr] += 1
            hourly_clients[hr].add(cid)

            day_key = dt_cst.strftime("%Y-%m-%d")
            d_bucket = daily_map.get(day_key)
            if d_bucket is not None:
                d_bucket["events"] += 1
                d_bucket["clients"].add(cid)

            time_str = dt_cst.strftime("%m-%d %H:%M")

            if ev_name == "record_start":
                record_starts += 1
                record_modes[str(props.get("mode") or "unknown")] += 1
                record_triggers[str(props.get("trigger") or "manual")] += 1
            elif ev_name == "record_stop":
                record_stops += 1
                hourly_recordings[hr] += 1
                dur = float(props.get("elapsed_sec") or props.get("audio_sec") or 0.0)
                if dur > 0:
                    total_audio_sec += dur
                    if d_bucket is not None:
                        d_bucket["audioSec"] += dur
                if d_bucket is not None:
                    d_bucket["recordings"] += 1
                if props.get("silent_warning"):
                    silent_warnings += 1
                    recent_issues.append(
                        {
                            "timeCst": time_str,
                            "type": "silent_warning",
                            "stage": "recording",
                            "errorCode": "mic_and_remote_silent"
                            if (props.get("mic_silent") and props.get("remote_silent"))
                            else ("remote_silent" if props.get("remote_silent") else "mic_silent"),
                            "platform": plat,
                            "appVersion": ver,
                            "clientIdShort": cid[:8],
                            "audioSec": round(dur, 1),
                        }
                    )
            elif ev_name == "transcribe_complete":
                transcribe_ok += 1
                if d_bucket is not None:
                    d_bucket["transcribeOk"] += 1
                eng = str(props.get("engine") or "unknown")
                asr_engines[eng] += 1
                if props.get("mode") == "import":
                    record_modes["import"] += 1
                    hourly_recordings[hr] += 1
                    dur_imp = float(props.get("audio_sec") or 0.0)
                    if dur_imp > 0:
                        total_audio_sec += dur_imp
                        if d_bucket is not None:
                            d_bucket["audioSec"] += dur_imp
                    if d_bucket is not None:
                        d_bucket["recordings"] += 1
                rtf = props.get("rtf")
                if isinstance(rtf, (int, float)) and rtf > 0:
                    rtf_values.append(float(rtf))
                el = props.get("elapsed_sec")
                if isinstance(el, (int, float)) and el > 0:
                    transcribe_elapsed_values.append(float(el))
                hits = int(props.get("vp_hits") or 0)
                if hits > 0:
                    vp_auto_hits += hits
            elif ev_name == "transcribe_failed":
                transcribe_fail += 1
                if d_bucket is not None:
                    d_bucket["transcribeFail"] += 1
                stage = str(props.get("stage") or "transcribing")
                code = str(props.get("error_code") or "unknown")
                error_reasons[f"{stage}:{code}"] += 1
                recent_issues.append(
                    {
                        "timeCst": time_str,
                        "type": "transcribe_failed",
                        "stage": stage,
                        "errorCode": code,
                        "platform": plat,
                        "appVersion": ver,
                        "clientIdShort": cid[:8],
                        "engine": str(props.get("engine") or ""),
                    }
                )
            elif ev_name == "voiceprint_save":
                vp_saves += 1
            elif ev_name == "voiceprint_auto_hit":
                vp_auto_hits += max(1, int(props.get("vp_hits") or 1))
            elif ev_name == "summary_generated":
                summary_ok += 1
                summary_providers[str(props.get("provider") or "unknown")] += 1
            elif ev_name == "summary_failed":
                summary_fail += 1
                code = str(props.get("error_code") or "unknown")
                error_reasons[f"analyzing:{code}"] += 1
                recent_issues.append(
                    {
                        "timeCst": time_str,
                        "type": "summary_failed",
                        "stage": "analyzing",
                        "errorCode": code,
                        "platform": plat,
                        "appVersion": ver,
                        "clientIdShort": cid[:8],
                    }
                )
            elif ev_name == "bootstrap_failed":
                code = str(props.get("error_code") or "unknown")
                error_reasons[f"bootstrap:{code}"] += 1
                recent_issues.append(
                    {
                        "timeCst": time_str,
                        "type": "bootstrap_failed",
                        "stage": "bootstrap",
                        "errorCode": code,
                        "platform": plat,
                        "appVersion": ver,
                        "clientIdShort": cid[:8],
                    }
                )
            elif ev_name == "export_clicked":
                export_formats[str(props.get("format") or "unknown")] += 1
            elif ev_name == "profession_selected":
                profession_selections[str(props.get("profession") or "unknown")] += 1
            elif ev_name == "custom_summary_generated":
                if props.get("success"):
                    custom_summary_ok += 1
                    custom_summary_by_profession[str(props.get("profession") or "unknown")] += 1
                else:
                    custom_summary_fail += 1
            elif ev_name == "feedback_submitted":
                rating = str(props.get("rating") or "")
                if rating == "up":
                    feedback_up += 1
                elif rating == "down":
                    feedback_down += 1
                raw_tags = props.get("tags") or []
                if isinstance(raw_tags, list):
                    for t in raw_tags:
                        feedback_tags[str(t)] += 1
                recent_feedback.append(
                    {
                        "timeCst": time_str,
                        "rating": rating,
                        "tags": [FEEDBACK_TAG_LABELS.get(str(t), str(t)) for t in raw_tags]
                        if isinstance(raw_tags, list)
                        else [],
                        "note": str(props.get("note") or ""),
                        "platform": plat,
                        "appVersion": ver,
                        "engine": str(props.get("engine") or ""),
                        "mode": str(props.get("mode") or ""),
                        "audioSec": props.get("audio_sec"),
                        "speakersCount": props.get("speakers_count"),
                        "clientIdShort": cid[:8],
                    }
                )

        # Avoid double-counting vp_auto_hits if both transcribe_complete.vp_hits and voiceprint_auto_hit fire:
        # Frontend sends vp_hits ONLY inside voiceprint_auto_hit (or transcribe_complete if standalone).

        total_transcribe = transcribe_ok + transcribe_fail
        transcribe_success_rate = (
            round((transcribe_ok / total_transcribe) * 100.0, 1) if total_transcribe > 0 else None
        )
        total_summary = summary_ok + summary_fail
        summary_success_rate = (
            round((summary_ok / total_summary) * 100.0, 1) if total_summary > 0 else None
        )
        total_feedback = feedback_up + feedback_down
        feedback_positive_rate = (
            round((feedback_up / total_feedback) * 100.0, 1) if total_feedback > 0 else None
        )
        avg_rtf = round(sum(rtf_values) / len(rtf_values), 3) if rtf_values else None
        sorted_el = sorted(transcribe_elapsed_values)
        median_transcribe_sec = (
            round(sorted_el[len(sorted_el) // 2], 1) if sorted_el else None
        )

        def _counter_list(counter: Counter[str], label_map: dict[str, str] | None = None, top_n: int = 12) -> list[dict[str, Any]]:
            items = []
            for k, v in counter.most_common(top_n):
                items.append(
                    {
                        "key": k,
                        "label": label_map.get(k, k) if label_map else k,
                        "count": int(v),
                    }
                )
            return items

        platform_counts = Counter(client_platform.values())
        version_counts = Counter(client_version.values())

        activity_by_hour = [
            {
                "hour": f"{h:02d}",
                "events": hourly_events[h],
                "recordings": hourly_recordings[h],
                "activeClients": len(hourly_clients[h]),
            }
            for h in range(24)
        ]

        activity_by_day = [
            {
                "date": dk,
                "activeClients": len(daily_map[dk]["clients"]),
                "recordings": daily_map[dk]["recordings"],
                "audioMinutes": round(daily_map[dk]["audioSec"] / 60.0, 1),
                "transcribeOk": daily_map[dk]["transcribeOk"],
                "transcribeFail": daily_map[dk]["transcribeFail"],
                "events": daily_map[dk]["events"],
            }
            for dk in day_keys
        ]

        return {
            "range": norm_range,
            "includeDev": include_dev,
            "generatedAtCst": now_cst.strftime("%Y-%m-%d %H:%M:%S"),
            "kpi": {
                "dau": len(dau_clients),
                "wau": len(wau_clients),
                "activeClients": len(range_clients),
                "totalEvents": total_events,
                "recordStarts": record_starts,
                "totalRecordings": record_stops,
                "totalAudioMinutes": round(total_audio_sec / 60.0, 1),
                "transcribeComplete": transcribe_ok,
                "transcribeFailed": transcribe_fail,
                "transcribeSuccessRate": transcribe_success_rate,
                "avgRtf": avg_rtf,
                "medianTranscribeSec": median_transcribe_sec,
                "summaryGenerated": summary_ok,
                "summaryFailed": summary_fail,
                "summarySuccessRate": summary_success_rate,
                "voiceprintSaves": vp_saves,
                "voiceprintAutoHits": vp_auto_hits,
                "silentWarnings": silent_warnings,
                "feedbackUp": feedback_up,
                "feedbackDown": feedback_down,
                "feedbackTotal": total_feedback,
                "feedbackPositiveRate": feedback_positive_rate,
                "customSummaryGenerated": custom_summary_ok,
                "customSummaryFailed": custom_summary_fail,
            },
            "activityByHour": activity_by_hour,
            "activityByDay": activity_by_day,
            "distributions": {
                "platforms": _counter_list(
                    platform_counts,
                    {"macos": "macOS 原生版", "windows": "Windows 原生版", "chrome": "Chrome 插件", "web": "网页端", "unknown": "未知"},
                ),
                "appVersions": _counter_list(version_counts),
                "recordModes": _counter_list(
                    record_modes,
                    {"dual": "双轨全量", "system_only": "仅系统音", "mic_only": "仅麦克风", "import": "导入音视频"},
                ),
                "recordTriggers": _counter_list(
                    record_triggers,
                    {"manual": "手动点击", "auto_tm": "进腾讯会议自动录", "tray": "系统托盘", "menubar": "菜单栏", "quick_banner": "通话横幅快捷开录"},
                ),
                "asrEngines": _counter_list(
                    asr_engines,
                    {
                        "mlx-whisper": "Mac 本地 MLX Whisper",
                        "faster-whisper-cuda": "Win 本地 CUDA Whisper",
                        "faster-whisper-cpu": "Win 本地 CPU Whisper",
                        "faster-whisper": "本地 faster-whisper",
                        "cloud": "云端语音识别",
                    },
                ),
                "exports": _counter_list(
                    export_formats,
                    {
                        "wechat_summary": "复制纪要发微信",
                        "wechat_actions": "复制待办发微信",
                        "md": "导出 Markdown (.md)",
                        "txt": "导出纯文本 (.txt)",
                        "srt": "导出字幕 (.srt)",
                        "json": "导出 JSON",
                        "wav": "导出原始录音 (.wav)",
                        "copy_all": "复制全文",
                        "wechat_custom": "复制专属总结",
                        "custom_md": "导出专属总结 (.md)",
                        "custom_txt": "导出专属总结 (.txt)",
                    },
                ),
                "professions": _counter_list(profession_selections, PROFESSION_LABELS),
                "customSummaryByProfession": _counter_list(custom_summary_by_profession, PROFESSION_LABELS),
                "summaryProviders": _counter_list(summary_providers),
                "errorReasons": _counter_list(error_reasons),
                "feedbackTags": _counter_list(feedback_tags, FEEDBACK_TAG_LABELS),
            },
            "recentIssues": list(reversed(recent_issues[-30:])),
            "recentFeedback": list(reversed(recent_feedback[-30:])),
        }


telemetry_store = TelemetryStore()
