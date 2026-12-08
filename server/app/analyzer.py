"""Meeting statistics, optional OpenAI-compatible LLM analysis, and built-in Chinese heuristic analyzer."""

from __future__ import annotations

import json
import os
import re
from collections import Counter
from typing import Any

import httpx

STOPWORDS = {
    "我们",
    "你们",
    "他们",
    "这个",
    "那个",
    "什么",
    "怎么",
    "因为",
    "所以",
    "然后",
    "就是",
    "还是",
    "可以",
    "需要",
    "已经",
    "没有",
    "一个",
    "一下",
    "这里",
    "那里",
    "如果",
    "大家",
    "今天",
    "现在",
    "目前",
    "觉得",
    "应该",
    "问题",
    "方面",
    "时候",
    "情况",
    "进行",
    "出来",
    "起来",
    "一下",
}

DECISION_PATTERNS = re.compile(
    r"(决定|确定|结论|定下来|就按|同意|拍板|最终|确认采用|统一使用|先上线|按这个方案)"
)
ACTION_PATTERNS = re.compile(
    r"(负责|跟进|明天|后天|下周|周[一二三四五六日天]|提交|落实|确认|排期|完成|整理|同步|测试|联调|发送)"
)
DEADLINE_PATTERNS = re.compile(
    r"(今天|明天|后天|今晚|本周[一二三四五六日天]?|下周[一二三四五六日天]?|周[一二三四五六日天]|月底|\d+月\d+日|\d+号)"
)


def _format_mmss(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    mm, ss = divmod(total, 60)
    return f"{mm:02d}:{ss:02d}"


def compute_speaker_stats(
    segments: list[dict[str, Any]], total_duration: float | None = None
) -> list[dict[str, Any]]:
    """Aggregate speaking duration, share percentage, turn count, and character count."""
    if not segments:
        return []

    buckets: dict[str, dict[str, Any]] = {}
    max_end = 0.0
    for seg in segments:
        speaker = str(seg.get("speaker") or "未知发言人")
        start = float(seg.get("start", 0.0))
        end = float(seg.get("end", start))
        dur = max(0.2, end - start)
        max_end = max(max_end, end)
        text = str(seg.get("text", "")).strip()

        entry = buckets.setdefault(
            speaker,
            {
                "speaker": speaker,
                "durationSec": 0.0,
                "segmentCount": 0,
                "charCount": 0,
                "source": seg.get("source", "remote"),
            },
        )
        entry["durationSec"] += dur
        entry["segmentCount"] += 1
        entry["charCount"] += len(text)

    sum_speaking = sum(item["durationSec"] for item in buckets.values()) or max(max_end, 1.0)
    if total_duration is None or total_duration <= 0:
        total_duration = max_end

    stats = []
    for item in buckets.values():
        share = round((item["durationSec"] / sum_speaking) * 100.0, 1)
        stats.append(
            {
                "speaker": item["speaker"],
                "durationSec": round(item["durationSec"], 1),
                "sharePercent": share,
                "segmentCount": item["segmentCount"],
                "charCount": item["charCount"],
                "source": item["source"],
            }
        )
    stats.sort(key=lambda x: x["durationSec"], reverse=True)
    return stats


def _extract_keywords(segments: list[dict[str, Any]], limit: int = 8) -> list[str]:
    tokens: list[str] = []
    for seg in segments:
        text = str(seg.get("text", ""))
        # Extract Chinese 2-4 char sequences and English technical words
        for word in re.findall(r"[\u4e00-\u9fff]{2,4}|[A-Za-z][A-Za-z0-9_+-]{1,18}", text):
            if word in STOPWORDS or len(word) < 2:
                continue
            tokens.append(word)
    counts = Counter(tokens)
    return [w for w, _ in counts.most_common(limit)]


def _analyze_heuristic(
    title: str, segments: list[dict[str, Any]], duration: float
) -> dict[str, Any]:
    """Zero-dependency Chinese meeting analyzer when no external LLM key is configured."""
    if not segments:
        return {
            "provider": "local-heuristic",
            "summary": f"「{title}」未检测到有效人声内容。",
            "keyDecisions": [],
            "actionItems": [],
            "topics": [],
            "keywords": [],
        }

    keywords = _extract_keywords(segments, limit=8)
    speakers = list(dict.fromkeys(str(s.get("speaker", "参会人")) for s in segments))

    key_decisions: list[str] = []
    action_items: list[dict[str, str]] = []

    for seg in segments:
        text = str(seg.get("text", "")).strip()
        speaker = str(seg.get("speaker", "参会人"))
        if not text:
            continue
        clauses = [c.strip() for c in re.split(r"[。！？；\n]+", text) if c.strip()]
        for clause in clauses:
            if DECISION_PATTERNS.search(clause) and len(clause) >= 6:
                if clause not in key_decisions:
                    key_decisions.append(clause)
            if ACTION_PATTERNS.search(clause) and len(clause) >= 6:
                dl_match = DEADLINE_PATTERNS.search(clause)
                deadline = dl_match.group(1) if dl_match else "待定"
                action_items.append(
                    {
                        "owner": speaker,
                        "task": clause,
                        "deadline": deadline,
                    }
                )

    # Deduplicate action items preserving order
    seen_tasks: set[str] = set()
    unique_actions: list[dict[str, str]] = []
    for item in action_items:
        if item["task"] not in seen_tasks:
            seen_tasks.add(item["task"])
            unique_actions.append(item)

    # Group timeline into 2-4 topic blocks
    n = len(segments)
    group_count = min(4, max(1, (n + 2) // 3))
    chunk_size = max(1, (n + group_count - 1) // group_count)
    topics: list[dict[str, Any]] = []
    for idx in range(0, n, chunk_size):
        group = segments[idx : idx + chunk_size]
        t_start = _format_mmss(float(group[0].get("start", 0.0)))
        t_end = _format_mmss(float(group[-1].get("end", 0.0)))
        group_kw = _extract_keywords(group, limit=3)
        topic_title = " / ".join(group_kw) if group_kw else f"讨论片段 {len(topics) + 1}"
        points = [
            f"{s.get('speaker', '参会人')}：{str(s.get('text', '')).strip()[:90]}"
            for s in group[:4]
            if str(s.get("text", "")).strip()
        ]
        topics.append(
            {
                "timeRange": f"{t_start} - {t_end}",
                "title": topic_title,
                "points": points,
            }
        )

    dur_str = _format_mmss(duration)
    kw_str = "、".join(keywords[:5]) if keywords else "常规工作同步"
    summary_parts = [
        f"本次会议「{title}」总时长 {dur_str}，共有 {len(speakers)} 位发言人参与（{'、'.join(speakers)}），累计记录 {len(segments)} 条对话。",
        f"核心讨论围绕 {kw_str} 展开。",
    ]
    if key_decisions:
        summary_parts.append(f"会议明确了 {len(key_decisions)} 项主要结论：{key_decisions[0]}。")
    if unique_actions:
        summary_parts.append(f"共梳理出 {len(unique_actions)} 项后续待办事项。")

    return {
        "provider": "local-heuristic",
        "summary": "".join(summary_parts),
        "keyDecisions": key_decisions[:8],
        "actionItems": unique_actions[:12],
        "topics": topics,
        "keywords": keywords,
    }


async def _analyze_with_llm(
    title: str,
    segments: list[dict[str, Any]],
    duration: float,
    api_base: str,
    api_key: str,
    model: str,
) -> dict[str, Any]:
    transcript_lines = [
        f"[{_format_mmss(float(s.get('start', 0.0)))}] {s.get('speaker', '未知')}: {s.get('text', '')}"
        for s in segments
    ]
    transcript_text = "\n".join(transcript_lines)
    if len(transcript_text) > 28000:
        transcript_text = transcript_text[:28000] + "\n...(后续内容已截断)"

    system_prompt = (
        "你是专业中文会议纪要分析助手。请根据带发言人和时间戳的逐字稿，"
        "严格输出合法 JSON（不要 markdown 代码块），包含以下字段：\n"
        '{"summary":"200字以内中文总结","keyDecisions":["关键决议1"],'
        '"actionItems":[{"owner":"责任人","task":"具体待办","deadline":"时间节点或待定"}],'
        '"topics":[{"timeRange":"00:00 - 03:20","title":"议题名称","points":["要点1"]}],'
        '"keywords":["关键词1"]}'
    )
    user_prompt = f"会议主题：{title}\n会议时长：{_format_mmss(duration)}\n\n逐字稿：\n{transcript_text}"

    url = api_base.rstrip("/") + "/chat/completions"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    body = {
        "model": model,
        "temperature": 0.2,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
    }

    async with httpx.AsyncClient(timeout=60.0) as client:
        resp = await client.post(url, headers=headers, json=body)
        resp.raise_for_status()
        data = resp.json()

    content = data["choices"][0]["message"]["content"].strip()
    if content.startswith("```"):
        content = re.sub(r"^```(?:json)?\s*", "", content)
        content = re.sub(r"\s*```$", "", content)
    parsed = json.loads(content)
    return {
        "provider": f"llm:{model}",
        "summary": str(parsed.get("summary", "")),
        "keyDecisions": list(parsed.get("keyDecisions") or []),
        "actionItems": list(parsed.get("actionItems") or []),
        "topics": list(parsed.get("topics") or []),
        "keywords": list(parsed.get("keywords") or []),
    }


async def analyze_meeting(
    title: str,
    segments: list[dict[str, Any]],
    duration: float,
    llm_config: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Use configured OpenAI-compatible LLM if credentials exist, otherwise fallback to local analyzer."""
    cfg = llm_config or {}
    api_base = (cfg.get("apiBase") or os.getenv("MEETING_LLM_API_BASE") or "").strip()
    api_key = (cfg.get("apiKey") or os.getenv("MEETING_LLM_API_KEY") or "").strip()
    model = (cfg.get("model") or os.getenv("MEETING_LLM_MODEL") or "deepseek-chat").strip()

    if api_base and api_key and segments:
        try:
            return await _analyze_with_llm(
                title=title,
                segments=segments,
                duration=duration,
                api_base=api_base,
                api_key=api_key,
                model=model,
            )
        except Exception:
            # Smooth fallback to local heuristic analyzer on network/API errors
            pass

    return _analyze_heuristic(title=title, segments=segments, duration=duration)
