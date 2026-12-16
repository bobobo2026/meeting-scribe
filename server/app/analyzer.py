"""Meeting statistics, executive-grade OpenAI-compatible LLM analysis (with Map-Reduce), and upgraded Chinese offline analyzer."""

from __future__ import annotations

import asyncio
import json
import os
import re
import sys
from collections import Counter
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

import httpx


def _resolve_app_support_dir() -> Path:
    override = os.environ.get("MEETING_SCRIBE_DATA_DIR", "").strip()
    if override:
        return Path(override)
    if sys.platform == "win32":
        local_app = os.environ.get("LOCALAPPDATA", "").strip()
        base = Path(local_app) if local_app else (Path.home() / "AppData" / "Local")
        return base / "MeetingScribe"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "MeetingScribe"
    return Path.home() / ".local" / "share" / "MeetingScribe"


APP_SUPPORT_DIR = _resolve_app_support_dir()
DEFAULT_LLM_CONFIG_PATH = APP_SUPPORT_DIR / "llm_config.json"
DEFAULT_CLOUD_HUB_URL = "https://spacebit.cn/meeting-scribe"

STOPWORDS = {
    "我们", "你们", "他们", "她们", "它们", "自己", "大家", "别人", "咱们",
    "这个", "那个", "这些", "那些", "这样", "那样", "这里", "那里", "这边", "那边",
    "什么", "怎么", "怎样", "为什么", "多少", "哪里", "哪个", "什么时候", "啥时候",
    "因为", "所以", "但是", "不过", "而且", "并且", "然后", "接着", "同时", "另外",
    "虽然", "如果", "假如", "只要", "只有", "无论", "不管", "或者", "还是", "以及",
    "就是", "就是说", "其实", "反正", "基本上", "基本", "大概", "可能", "应该", "需要",
    "可以", "能够", "已经", "没有", "不是", "不会", "不能", "不要", "不用", "没事",
    "一个", "一些", "一下", "一点", "一起", "一样", "一直", "一般", "一定", "所有",
    "其他", "还有", "的话", "方面", "情况", "时候", "东西", "事情", "地方", "问题",
    "觉得", "感觉", "认为", "知道", "看到", "听到", "希望", "意思", "发现", "出来",
    "起来", "进去", "过去", "回来", "下来", "上去", "进行", "开展", "做到", "拿到",
    "今天", "明天", "后天", "昨天", "现在", "目前", "之前", "之后", "以后", "刚才",
    "开始", "结束", "比较", "非常", "特别", "主要", "具体", "直接", "确实", "当然",
    "好的", "好吧", "没问题", "可以的", "对对", "嗯嗯", "哈哈", "哈喽", "你好",
    "听得到", "听得见", "声音", "麦克风", "耳机",
}

DECISION_PATTERNS = re.compile(
    r"(决定|确定|结论|定下来|定稿|拍板|达成一致|确认采用|统一使用|先上线|优先做|就按.{0,8}(方案|来|走|做)|最终.{0,6}(方案|采用|确定|决定)|同意.{0,6}(方案|采用|先))"
)

ACTION_VERB_PATTERNS = re.compile(
    r"(负责|跟进|提交|交付|输出|整理|梳理|修改|修复|排查|对接|联系|发给|发送|同步|安排|上线|发布|部署|更新|补充|完善|推进|评估|调研|核对|联调|验收|准备|制定|拉会|确认|完成|落实|排期|核实|改一下|写一下|测一下|发一下)"
)

ACTION_INTENT_PATTERNS = re.compile(
    r"(我|咱们|我们|这边|你|请|麻烦|让|由|需要|待会|回头|今天|明天|后天|今晚|本周|下周|周[一二三四五六日天]|月底|\d+月|\d+号|尽快|优先|先|接下来|后续|会后|散会后)"
)

DEADLINE_PATTERNS = re.compile(
    r"(今天[上下晚]?[午上]?|明天[上下晚]?[午上]?|后天[上下晚]?[午上]?|今晚|本周[一二三四五六日天]?前?|下周[一二三四五六日天]?前?|周[一二三四五六日天][前后]?|月底前?|会后|散会后|今天内|两天内|本周内|\d+月\d+[日号]前?|\d+号前?)"
)

NOISE_CLAUSE_PATTERNS = re.compile(
    r"(听得到|听得见|听不清|听不见|声音太小|声音太大|开一下麦|关一下麦|静音了|网卡了|有点卡|掉线了|重进一下|共享屏幕|看得到吗|看得清吗|测试一下|喂喂|哈喽|hello\s*hello)",
    re.IGNORECASE,
)

QUESTION_PATTERNS = re.compile(
    r"([?？]$|(吗|呢|嘛|么)[。！]?$|^(是不是|有没有|能不能|要不要|可不可以|为什么|怎么|啥时候|什么时候|哪里|哪个|谁来|对不对|行不行))"
)

PAST_DONE_PATTERNS = re.compile(
    r"(已经|昨天|上周|之前|早就|刚刚|刚才).{0,8}(完成了|提交了|发了|改好了|做好了|测完了|上线了|搞定了|确认过了|同步过了)"
)

LEADING_FILLER_RE = re.compile(
    r"^(?:嗯+|啊+|呃+|哦+|噢+|哎+|对+|行了?|好的?|没问题|可以|然后|就是说?|那这样|那咱们|那我这边|那么|所以|其实|另外|还有|那个|这个|反正|OK|ok)[，,、。\s]*"
)

DELEGATE_OWNER_PATTERNS = [
    re.compile(r"由([\u4e00-\u9fffA-Za-z0-9]{2,6}?)(?:这边|同学|老师|总)?(?:负责|跟进|主导|牵头|处理|整理|对接)"),
    re.compile(r"(?:让|请|麻烦)([\u4e00-\u9fffA-Za-z0-9]{2,6}?)(?:这边|同学|老师|总)?(?:帮忙)?(?:去|来|负责|跟进|处理|整理|对接|确认|核对|发|写|改|测)"),
]

INVALID_OWNER_WORDS = {
    "大家", "我们", "咱们", "你们", "他们", "她们", "这边", "那边", "自己",
    "系统", "产品", "项目", "接口", "方案", "文档", "数据", "页面", "模型",
    "一下", "一起", "明天", "今天", "下周", "后续", "主要", "先", "再",
}


def _format_mmss(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    mm, ss = divmod(total, 60)
    return f"{mm:02d}:{ss:02d}"


def _clean_clause(text: str) -> str:
    cleaned = text.strip()
    for _ in range(4):
        nxt = LEADING_FILLER_RE.sub("", cleaned).strip()
        if nxt == cleaned:
            break
        cleaned = nxt
    return cleaned.strip("，,、；; ")


def _is_noise_or_backchannel(text: str) -> bool:
    s = _clean_clause(text)
    if len(s) < 4:
        return True
    if NOISE_CLAUSE_PATTERNS.search(text):
        return True
    return False


def _similar_in_list(candidate: str, existing: list[str], threshold: float = 0.68) -> bool:
    for item in existing:
        if SequenceMatcher(None, candidate, item).ratio() >= threshold:
            return True
    return False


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


def _extract_terms(text: str) -> list[str]:
    """Extract informative Chinese 2-4 char phrases and English technical tokens."""
    out: list[str] = []
    for en in re.findall(r"[A-Za-z][A-Za-z0-9_+-]{1,18}", text):
        low = en.lower()
        if low in {"ok", "hello", "yeah", "yes", "no", "um", "uh", "ha"}:
            continue
        out.append(en)
    for chunk in re.findall(r"[\u4e00-\u9fff]{2,}", text):
        if len(chunk) <= 4:
            if chunk not in STOPWORDS:
                out.append(chunk)
        else:
            # Sliding 2-char and 3-char meaningful n-grams
            for n in (3, 2):
                for i in range(0, len(chunk) - n + 1):
                    gram = chunk[i : i + n]
                    if gram in STOPWORDS:
                        continue
                    # Skip grams that start or end with pure filler/particle chars
                    if gram[0] in "的了呢吗吧呀啊哦嗯就都也和与在把被给让对从向到" or gram[-1] in "的了呢吗吧呀啊哦嗯着过":
                        continue
                    out.append(gram)
    return out


def _extract_keywords(segments: list[dict[str, Any]], limit: int = 8) -> list[str]:
    counts: Counter[str] = Counter()
    for seg in segments:
        text = str(seg.get("text", ""))
        if NOISE_CLAUSE_PATTERNS.search(text):
            continue
        for term in _extract_terms(text):
            weight = 2 if len(term) >= 3 else 1
            counts[term] += weight

    selected: list[str] = []
    for word, _score in counts.most_common(limit * 4):
        if any(word in existing or existing in word for existing in selected):
            continue
        selected.append(word)
        if len(selected) >= limit:
            break
    return selected


def _infer_action_owner(clause: str, speaker: str, known_speakers: list[str]) -> str:
    for spk in known_speakers:
        if spk and spk != "我" and not spk.startswith("参会人") and spk in clause:
            if re.search(rf"(让|请|麻烦|由)?{re.escape(spk)}.{{0,4}}(负责|跟进|处理|整理|提交|确认|对接|完成|看|改|发)", clause):
                return spk
    for pat in DELEGATE_OWNER_PATTERNS:
        m = pat.search(clause)
        if m:
            cand = m.group(1).strip()
            if cand and cand not in INVALID_OWNER_WORDS and not any(sw in cand for sw in ("这", "那", "什", "怎", "没", "不")):
                return cand
    return speaker


def _score_sentence(clause: str, keyword_weights: dict[str, int]) -> float:
    if len(clause) < 8 or _is_noise_or_backchannel(clause) or QUESTION_PATTERNS.search(clause):
        return -1.0
    score = 0.0
    for kw, w in keyword_weights.items():
        if kw in clause:
            score += min(4.0, 1.2 + w * 0.25)
    if DECISION_PATTERNS.search(clause):
        score += 3.5
    if ACTION_VERB_PATTERNS.search(clause) and ACTION_INTENT_PATTERNS.search(clause):
        score += 2.2
    if re.search(r"(核心|重点|目标|方案|结论|风险|问题在于|关键|计划|排期|上线|交付|优化|架构|需求)", clause):
        score += 2.0
    if re.search(r"\d+(?:%|个|天|周|月|万|元|小时|分钟)", clause):
        score += 1.2
    # Favor concise, information-dense sentences (14..75 chars)
    if 14 <= len(clause) <= 75:
        score += 1.5
    elif len(clause) > 110:
        score -= 1.0
    return score


def _segment_topics_semantically(
    segments: list[dict[str, Any]], keyword_weights: dict[str, int]
) -> list[dict[str, Any]]:
    substantive = [s for s in segments if not _is_noise_or_backchannel(str(s.get("text", "")))]
    work_segs = substantive if substantive else segments
    if not work_segs:
        return []

    # Build topic groups by detecting long pauses (>=20s) or topic shift after >=6 segments
    groups: list[list[dict[str, Any]]] = [[work_segs[0]]]
    for seg in work_segs[1:]:
        cur_group = groups[-1]
        gap = float(seg.get("start", 0.0)) - float(cur_group[-1].get("end", 0.0))
        cur_span = float(cur_group[-1].get("end", 0.0)) - float(cur_group[0].get("start", 0.0))
        should_split = False
        if gap >= 20.0 and len(cur_group) >= 3 and len(groups) < 6:
            should_split = True
        elif len(cur_group) >= 8 and cur_span >= 75.0 and len(groups) < 5:
            prev_terms = set(_extract_terms(" ".join(str(x.get("text", "")) for x in cur_group[-4:])))
            next_terms = set(_extract_terms(str(seg.get("text", ""))))
            if prev_terms and next_terms and len(prev_terms & next_terms) == 0:
                should_split = True
        if should_split:
            groups.append([seg])
        else:
            cur_group.append(seg)

    # If everything fell into 1 big group on a long meeting, split gently into 2-4 balanced blocks
    if len(groups) == 1 and len(work_segs) >= 10:
        target = min(4, max(2, len(work_segs) // 5))
        chunk = (len(work_segs) + target - 1) // target
        groups = [work_segs[i : i + chunk] for i in range(0, len(work_segs), chunk)]

    topics: list[dict[str, Any]] = []
    for idx, group in enumerate(groups):
        t_start = _format_mmss(float(group[0].get("start", 0.0)))
        t_end = _format_mmss(float(group[-1].get("end", 0.0)))
        group_kw = _extract_keywords(group, limit=3)
        topic_title = " · ".join(group_kw) if group_kw else f"议题讨论 {idx + 1}"

        # Rank clauses inside this group and pick top 3-4 informative points
        ranked: list[tuple[float, int, str, str]] = []
        for pos, s in enumerate(group):
            spk = str(s.get("speaker", "参会人"))
            raw = str(s.get("text", "")).strip()
            for cl in re.split(r"[。！？；\n]+", raw):
                cleaned = _clean_clause(cl)
                sc = _score_sentence(cleaned, keyword_weights)
                if sc > 0:
                    ranked.append((sc, pos, spk, cleaned))

        ranked.sort(key=lambda item: item[0], reverse=True)
        picked: list[tuple[int, str]] = []
        picked_texts: list[str] = []
        for _sc, pos, spk, cl in ranked:
            if _similar_in_list(cl, picked_texts, threshold=0.62):
                continue
            picked_texts.append(cl)
            picked.append((pos, f"{spk}：{cl[:100]}"))
            if len(picked) >= 4:
                break
        picked.sort(key=lambda item: item[0])
        points = [p for _, p in picked]
        if not points:
            points = [
                f"{s.get('speaker', '参会人')}：{_clean_clause(str(s.get('text', '')))[:90]}"
                for s in group[:3]
                if _clean_clause(str(s.get("text", "")))
            ]

        topics.append(
            {
                "timeRange": f"{t_start} - {t_end}",
                "title": topic_title,
                "points": points,
            }
        )
    return topics


def _analyze_heuristic(
    title: str, segments: list[dict[str, Any]], duration: float
) -> dict[str, Any]:
    """Upgraded offline Chinese meeting analyzer (substantive extractive summary + strict action/decision filters)."""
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
    keyword_weights = {kw: max(1, 8 - i) for i, kw in enumerate(keywords)}
    speakers = list(dict.fromkeys(str(s.get("speaker", "参会人")) for s in segments))

    key_decisions: list[str] = []
    action_items: list[dict[str, str]] = []
    action_texts: list[str] = []
    scored_clauses: list[tuple[float, int, str, str]] = []

    clause_idx = 0
    for seg in segments:
        text = str(seg.get("text", "")).strip()
        speaker = str(seg.get("speaker", "参会人"))
        if not text or NOISE_CLAUSE_PATTERNS.search(text):
            continue
        clauses = [c.strip() for c in re.split(r"[。！？；\n]+", text) if c.strip()]
        for raw_clause in clauses:
            clause_idx += 1
            cleaned = _clean_clause(raw_clause)
            if len(cleaned) < 6 or NOISE_CLAUSE_PATTERNS.search(cleaned):
                continue

            is_question = bool(QUESTION_PATTERNS.search(raw_clause) or QUESTION_PATTERNS.search(cleaned))
            sc = _score_sentence(cleaned, keyword_weights)
            if sc > 0:
                scored_clauses.append((sc, clause_idx, speaker, cleaned))

            if not is_question and DECISION_PATTERNS.search(cleaned) and len(cleaned) >= 8:
                if not _similar_in_list(cleaned, key_decisions, threshold=0.70):
                    key_decisions.append(cleaned)

            if (
                not is_question
                and not PAST_DONE_PATTERNS.search(cleaned)
                and len(cleaned) >= 8
                and ACTION_VERB_PATTERNS.search(cleaned)
                and ACTION_INTENT_PATTERNS.search(cleaned)
            ):
                dl_match = DEADLINE_PATTERNS.search(cleaned)
                deadline = dl_match.group(1) if dl_match else "待定"
                owner = _infer_action_owner(cleaned, speaker, speakers)
                if not _similar_in_list(cleaned, action_texts, threshold=0.68):
                    action_texts.append(cleaned)
                    action_items.append(
                        {
                            "owner": owner,
                            "task": cleaned,
                            "deadline": deadline,
                        }
                    )

    topics = _segment_topics_semantically(segments, keyword_weights)

    # Compose extractive executive summary from highest-signal substantive clauses
    scored_clauses.sort(key=lambda item: item[0], reverse=True)
    top_points: list[tuple[int, str]] = []
    top_texts: list[str] = []
    for _sc, idx_pos, _spk, cl in scored_clauses:
        if _similar_in_list(cl, top_texts, threshold=0.55):
            continue
        top_texts.append(cl)
        top_points.append((idx_pos, cl))
        if len(top_points) >= 3:
            break
    top_points.sort(key=lambda item: item[0])

    dur_str = _format_mmss(duration)
    kw_str = "、".join(keywords[:5]) if keywords else "核心工作进展"
    summary_parts = [f"「{title}」（{dur_str}，{len(speakers)}人参与）围绕 {kw_str} 展开讨论。"]
    if top_points:
        highlights = "；".join(pt[:70] for _, pt in top_points)
        summary_parts.append(f"核心要点：{highlights}。")
    if key_decisions:
        summary_parts.append(f"明确决议 {len(key_decisions)} 项（如：{key_decisions[0][:60]}）。")
    if action_items:
        owners = list(dict.fromkeys(a["owner"] for a in action_items))[:4]
        summary_parts.append(f"梳理出 {len(action_items)} 项待办，由 {'、'.join(owners)} 等跟进落实。")

    return {
        "provider": "local-heuristic",
        "summary": "".join(summary_parts),
        "keyDecisions": key_decisions[:8],
        "actionItems": action_items[:12],
        "topics": topics,
        "keywords": keywords,
    }


def _parse_llm_json(raw_content: str) -> dict[str, Any]:
    content = raw_content.strip()
    if content.startswith("```"):
        content = re.sub(r"^```(?:json)?\s*", "", content)
        content = re.sub(r"\s*```$", "", content)
    # Extract outermost JSON object if LLM wrapped it with prose
    first_brace = content.find("{")
    last_brace = content.rfind("}")
    if first_brace != -1 and last_brace > first_brace:
        content = content[first_brace : last_brace + 1]
    return json.loads(content)


def _resolve_chat_completions_url(api_base: str) -> str:
    base = (api_base or "").strip().rstrip("/")
    lower = base.lower()
    if lower.endswith("/chat/completions"):
        return base
    if "generativelanguage.googleapis.com" in lower and "/openai" not in lower:
        root = base.split("?", 1)[0].rstrip("/")
        if root.lower().endswith("/models"):
            root = root[: -len("/models")]
        if not re.search(r"/v\d+(?:alpha|beta\d*)?$", root, re.IGNORECASE):
            root = root + "/v1beta"
        return root + "/openai/chat/completions"
    return base + "/chat/completions"


async def _call_chat_completion(
    *,
    api_base: str,
    api_key: str,
    model: str,
    system_prompt: str,
    user_prompt: str,
    timeout: float = 90.0,
) -> dict[str, Any]:
    url = _resolve_chat_completions_url(api_base)
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    body: dict[str, Any] = {
        "model": model,
        "temperature": 0.15,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
    }
    if any(
        k in api_base.lower()
        for k in ("deepseek.com", "openai.com", "dashscope.aliyuncs.com", "generativelanguage.googleapis.com")
    ):
        body["response_format"] = {"type": "json_object"}
    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.post(url, headers=headers, json=body)
        if resp.status_code == 400 and "response_format" in body:
            body.pop("response_format", None)
            resp = await client.post(url, headers=headers, json=body)
        resp.raise_for_status()
        data = resp.json()
    raw = data["choices"][0]["message"]["content"]
    return _parse_llm_json(raw)


_EXECUTIVE_SYSTEM_PROMPT = """你是资深中文会议纪要专家。请阅读带时间戳与发言人的会议逐字稿，深度理解讨论脉络后，严格输出合法 JSON（不要 markdown 代码块或额外解释）。

核心质量要求：
1. summary（会议核心摘要）：用 3~5 句凝练、流畅的书面中文概括本次会议的背景、核心结论、关键分歧与下一步重点（严禁写成“本次会议时长XX、共有X人发言”的流水账模板）。
2. keyDecisions（关键决议）：仅提取真正拍板/达成共识的结论，每条写清“决定了什么 + 关键范围/条件”，过滤寒暄与未定闲聊。
3. actionItems（待办行动项）：
   - 严格过滤测试声音（如“听得到吗”）、纯疑问句、已完成事项与客套话；
   - 将口语化表达提炼为清晰可执行的工作任务（动宾结构，如“补充接口鉴权文档并同步开发群”）；
   - 精准识别真正责任人（注意区分“张三你明天跟进”的责任人是张三而非说话人）；
   - 尽量提取明确截止时间，未提及填“待定”。
4. topics（议题讨论脉络）：按真实话题切换归纳 2~6 个议题，标明起止时间段，每个议题给凝练标题与 2~5 条结构化要点（不要照抄口语原句）。
5. keywords（关键词）：5~8 个高信息量的业务/产品/技术名词。

输出 JSON 结构：
{
  "summary": "",
  "keyDecisions": [""],
  "actionItems": [{"owner": "", "task": "", "deadline": ""}],
  "topics": [{"timeRange": "00:00 - 05:20", "title": "", "points": [""]}],
  "keywords": [""]
}"""


def _chunk_transcript_lines(lines: list[str], max_chars: int = 16000) -> list[str]:
    chunks: list[str] = []
    cur: list[str] = []
    cur_len = 0
    for line in lines:
        if cur and cur_len + len(line) + 1 > max_chars:
            chunks.append("\n".join(cur))
            cur = []
            cur_len = 0
        cur.append(line)
        cur_len += len(line) + 1
    if cur:
        chunks.append("\n".join(cur))
    return chunks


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
        if str(s.get("text", "")).strip() and not NOISE_CLAUSE_PATTERNS.search(str(s.get("text", "")))
    ]
    if not transcript_lines:
        transcript_lines = [
            f"[{_format_mmss(float(s.get('start', 0.0)))}] {s.get('speaker', '未知')}: {s.get('text', '')}"
            for s in segments
        ]

    transcript_text = "\n".join(transcript_lines)

    if len(transcript_text) <= 22000:
        parsed = await _call_chat_completion(
            api_base=api_base,
            api_key=api_key,
            model=model,
            system_prompt=_EXECUTIVE_SYSTEM_PROMPT,
            user_prompt=f"会议主题：{title}\n会议时长：{_format_mmss(duration)}\n\n逐字稿：\n{transcript_text}",
        )
    else:
        # Map-Reduce for long meetings (60~180 min) so zero content is truncated
        chunks = _chunk_transcript_lines(transcript_lines, max_chars=16000)
        sem = asyncio.Semaphore(2)

        async def _map_chunk(idx: int, chunk_text: str) -> dict[str, Any]:
            async with sem:
                return await _call_chat_completion(
                    api_base=api_base,
                    api_key=api_key,
                    model=model,
                    system_prompt=_EXECUTIVE_SYSTEM_PROMPT,
                    user_prompt=(
                        f"会议主题：{title}（第 {idx + 1}/{len(chunks)} 分段，总时长 {_format_mmss(duration)}）\n"
                        f"请提炼本分段内的关键讨论、决议与待办：\n\n{chunk_text}"
                    ),
                )

        partial_notes = await asyncio.gather(*[_map_chunk(i, c) for i, c in enumerate(chunks)])
        reduce_input = json.dumps(partial_notes, ensure_ascii=False, indent=2)
        parsed = await _call_chat_completion(
            api_base=api_base,
            api_key=api_key,
            model=model,
            system_prompt=_EXECUTIVE_SYSTEM_PROMPT,
            user_prompt=(
                f"会议主题：{title}\n会议总时长：{_format_mmss(duration)}\n"
                f"以下是整场会议各分段的初步纪要，请合并去重，输出一份连贯、结构清晰的最终会议纪要 JSON：\n\n{reduce_input}"
            ),
        )

    cleaned_actions: list[dict[str, str]] = []
    for item in parsed.get("actionItems") or []:
        if isinstance(item, dict) and str(item.get("task", "")).strip():
            cleaned_actions.append(
                {
                    "owner": str(item.get("owner") or "待定").strip(),
                    "task": str(item.get("task") or "").strip(),
                    "deadline": str(item.get("deadline") or "待定").strip(),
                }
            )

    cleaned_topics: list[dict[str, Any]] = []
    for t in parsed.get("topics") or []:
        if isinstance(t, dict) and str(t.get("title", "")).strip():
            cleaned_topics.append(
                {
                    "timeRange": str(t.get("timeRange") or "").strip(),
                    "title": str(t.get("title") or "").strip(),
                    "points": [str(p).strip() for p in (t.get("points") or []) if str(p).strip()],
                }
            )

    return {
        "provider": f"llm:{model}",
        "summary": str(parsed.get("summary", "")).strip(),
        "keyDecisions": [str(d).strip() for d in (parsed.get("keyDecisions") or []) if str(d).strip()],
        "actionItems": cleaned_actions,
        "topics": cleaned_topics,
        "keywords": [str(k).strip() for k in (parsed.get("keywords") or []) if str(k).strip()],
    }


def _is_local_llm_url(api_base: str) -> bool:
    low = api_base.lower()
    return "127.0.0.1" in low or "localhost" in low


def load_saved_llm_config() -> dict[str, str]:
    """Load local server-side LLM configuration from ~/Library/Application Support/MeetingScribe/llm_config.json."""
    path = DEFAULT_LLM_CONFIG_PATH
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return {}
        return {
            "apiBase": str(raw.get("apiBase") or "").strip(),
            "apiKey": str(raw.get("apiKey") or "").strip(),
            "model": str(raw.get("model") or "").strip(),
        }
    except (OSError, json.JSONDecodeError):
        return {}


def get_llm_config_status() -> dict[str, Any]:
    """Return non-sensitive LLM configuration status for UI display (never exposes raw API key)."""
    saved = load_saved_llm_config()
    api_base = (os.getenv("MEETING_LLM_API_BASE") or saved.get("apiBase") or "").strip()
    api_key = (os.getenv("MEETING_LLM_API_KEY") or saved.get("apiKey") or "").strip()
    model = (os.getenv("MEETING_LLM_MODEL") or saved.get("model") or "deepseek-chat").strip()
    configured = bool(api_base and (api_key or _is_local_llm_url(api_base)))
    masked = ""
    if api_key:
        masked = f"{api_key[:3]}****{api_key[-4:]}" if len(api_key) >= 8 else "****"
    return {
        "llmConfigured": configured,
        "llmModel": model if configured else "",
        "llmApiBase": api_base if configured else "",
        "llmMaskedKey": masked,
    }


async def analyze_meeting(
    title: str,
    segments: list[dict[str, Any]],
    duration: float,
    llm_config: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Use configured OpenAI-compatible LLM (UI override -> env -> local llm_config.json), otherwise upgraded offline analyzer."""
    cfg = llm_config or {}
    saved = load_saved_llm_config()

    req_base = (cfg.get("apiBase") or "").strip()
    req_key = (cfg.get("apiKey") or "").strip()
    req_model = (cfg.get("model") or "").strip()
    has_req_llm = bool(req_base and (req_key or _is_local_llm_url(req_base)))

    if has_req_llm:
        api_base = req_base
        api_key = req_key
        model = req_model or "deepseek-chat"
    else:
        api_base = (os.getenv("MEETING_LLM_API_BASE") or saved.get("apiBase") or "").strip()
        api_key = (os.getenv("MEETING_LLM_API_KEY") or saved.get("apiKey") or "").strip()
        model = (os.getenv("MEETING_LLM_MODEL") or saved.get("model") or "deepseek-chat").strip()

    can_call_llm = bool(api_base and segments and (api_key or _is_local_llm_url(api_base)))
    if can_call_llm:
        try:
            return await _analyze_with_llm(
                title=title,
                segments=segments,
                duration=duration,
                api_base=api_base,
                api_key=api_key,
                model=model,
            )
        except Exception as exc:
            print(f"[analyzer] LLM analysis failed ({model}), falling back: {exc}", flush=True)

    # Smart cloud hub fallback so distributed users get DeepSeek executive summaries with zero API key setup
    if segments and os.getenv("MEETING_SCRIBE_DISABLE_CLOUD_ANALYZE", "").strip() != "1":
        cloud_base = (os.getenv("MEETING_SCRIBE_CLOUD_URL") or DEFAULT_CLOUD_HUB_URL).strip().rstrip("/")
        if cloud_base:
            try:
                headers = {"Content-Type": "application/json"}
                access_code = os.getenv("MEETING_SCRIBE_ACCESS_CODE", "").strip()
                if access_code:
                    headers["X-Access-Code"] = access_code
                async with httpx.AsyncClient(timeout=95.0) as client:
                    resp = await client.post(
                        f"{cloud_base}/api/analyze",
                        headers=headers,
                        json={
                            "title": title,
                            "duration": duration,
                            "segments": segments,
                        },
                    )
                    if resp.status_code == 200:
                        data = resp.json()
                        analysis = data.get("analysis") if isinstance(data, dict) else None
                        if isinstance(analysis, dict) and analysis.get("summary"):
                            return analysis
            except Exception as exc:
                print(f"[analyzer] Cloud hub analysis unavailable, using local heuristic: {exc}", flush=True)

    return _analyze_heuristic(title=title, segments=segments, duration=duration)


# ==================== Profession template (custom) summary ====================

CUSTOM_SUMMARY_MAX_PROMPT_CHARS = 4000
CUSTOM_SUMMARY_MAX_NAME_CHARS = 40
CUSTOM_SUMMARY_MAX_SEGMENTS = 4000
CUSTOM_SUMMARY_SINGLE_PASS_CHARS = 22000
CUSTOM_SUMMARY_MAX_TRANSCRIPT_CHARS = 120000
CUSTOM_SUMMARY_MAX_OUTPUT_TOKENS = 1800

# Keep in sync with extension/src/shared/customSummary.ts (CUSTOM_SUMMARY_SYSTEM_PROMPT)
CUSTOM_SUMMARY_SYSTEM_PROMPT = """你是一位细致、可靠的中文写作助手。用户会提供一段录音的逐字稿，以及一份“总结模板要求”。请严格按照模板要求的板块、顺序、语气与字数，基于逐字稿写出总结。

必须遵守：
1. 只输出总结正文本身，不要任何开场白、解释或结束语，不要输出 JSON 或代码块。
2. 输出为适合直接粘贴到微信的纯文本：板块标题使用【】，列表使用“1. ”或“- ”，不要使用 #、**、> 等 Markdown 符号。
3. 逐字稿中没有的信息绝不编造；模板要求但缺失的信息，按模板说明留空或写“____（待补充）”。
4. 逐字稿由语音识别生成，可能有同音错别字，请结合上下文理解并在总结中使用正确的用词。"""

_CUSTOM_MAP_SYSTEM_PROMPT = (
    "你是中文录音整理助手。请把用户给出的这一段逐字稿提炼成详尽的要点笔记（纯文本、分条列出），"
    "保留人名、时间、数字、任务、结论等关键事实，不要编造，不要写开场白。"
)


class CustomSummaryError(Exception):
    """Raised when no LLM route can produce a custom summary (callers map it to HTTP 503)."""


def _clean_custom_output(raw: str) -> str:
    text = str(raw or "").replace("\r\n", "\n").strip()
    text = re.sub(r"^```[a-zA-Z]*\s*\n?", "", text)
    text = re.sub(r"\n?```\s*$", "", text)
    lines: list[str] = []
    for line in text.split("\n"):
        cur = line.rstrip()
        md = re.match(r"^\s{0,3}#{1,6}\s+(.+?)\s*#*$", cur)
        if md:
            inner = md.group(1).replace("**", "").strip().strip("【】")
            cur = f"【{inner}】"
        cur = re.sub(r"\*\*(.+?)\*\*", r"\1", cur)
        lines.append(cur)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def _custom_transcript_lines(segments: list[dict[str, Any]]) -> list[str]:
    lines: list[str] = []
    total = 0
    for s in segments:
        text = str(s.get("text", "")).strip()
        if not text:
            continue
        line = f"[{_format_mmss(float(s.get('start', 0.0) or 0.0))}] {s.get('speaker') or '发言人'}: {text}"
        if total + len(line) + 1 > CUSTOM_SUMMARY_MAX_TRANSCRIPT_CHARS:
            break
        lines.append(line)
        total += len(line) + 1
    return lines


def build_custom_summary_user_prompt(
    *,
    title: str,
    recorded_at: str,
    duration: float,
    template_name: str,
    template_prompt: str,
    transcript: str,
) -> str:
    """Mirror of buildCustomSummaryUserPrompt() in extension/src/shared/customSummary.ts."""
    meta = [f"标题：{title or '未命名录音'}"]
    if recorded_at:
        meta.append(f"录音开始时间：{recorded_at}")
    if duration and duration > 0:
        meta.append(f"录音时长：约 {max(1, round(duration / 60))} 分钟")
    return "\n".join(
        [
            f"【总结模板：{template_name or '自定义总结'}】",
            template_prompt.strip(),
            "",
            "【录音信息】",
            *meta,
            "",
            "【逐字稿】",
            transcript,
        ]
    )


async def _call_chat_text(
    *,
    api_base: str,
    api_key: str,
    model: str,
    system_prompt: str,
    user_prompt: str,
    temperature: float = 0.4,
    max_tokens: int = CUSTOM_SUMMARY_MAX_OUTPUT_TOKENS,
    timeout: float = 120.0,
) -> str:
    url = _resolve_chat_completions_url(api_base)
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    body: dict[str, Any] = {
        "model": model,
        "temperature": temperature,
        "max_tokens": max_tokens,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
    }
    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.post(url, headers=headers, json=body)
        resp.raise_for_status()
        data = resp.json()
    return str(data["choices"][0]["message"]["content"] or "")


async def _custom_summary_with_llm(
    *,
    title: str,
    segments: list[dict[str, Any]],
    duration: float,
    recorded_at: str,
    template_name: str,
    template_prompt: str,
    api_base: str,
    api_key: str,
    model: str,
) -> str:
    lines = _custom_transcript_lines(segments)
    transcript = "\n".join(lines)
    if len(transcript) > CUSTOM_SUMMARY_SINGLE_PASS_CHARS:
        # Long recordings: condense each chunk into factual notes first, then apply the template once.
        chunks = _chunk_transcript_lines(lines, max_chars=16000)
        sem = asyncio.Semaphore(2)

        async def _map(idx: int, chunk: str) -> str:
            async with sem:
                return await _call_chat_text(
                    api_base=api_base,
                    api_key=api_key,
                    model=model,
                    system_prompt=_CUSTOM_MAP_SYSTEM_PROMPT,
                    user_prompt=f"录音「{title}」第 {idx + 1}/{len(chunks)} 段逐字稿：\n{chunk}",
                    temperature=0.2,
                    max_tokens=1200,
                )

        notes = await asyncio.gather(*[_map(i, c) for i, c in enumerate(chunks)])
        transcript = "（录音较长，以下为按时间顺序整理的分段要点笔记）\n" + "\n\n".join(
            f"第 {i + 1} 段：\n{n.strip()}" for i, n in enumerate(notes)
        )
    raw = await _call_chat_text(
        api_base=api_base,
        api_key=api_key,
        model=model,
        system_prompt=CUSTOM_SUMMARY_SYSTEM_PROMPT,
        user_prompt=build_custom_summary_user_prompt(
            title=title,
            recorded_at=recorded_at,
            duration=duration,
            template_name=template_name,
            template_prompt=template_prompt,
            transcript=transcript,
        ),
    )
    return _clean_custom_output(raw)


def validate_custom_summary_input(
    template_prompt: str, segments: list[dict[str, Any]], template_name: str = ""
) -> str | None:
    """Return a user-facing error message when the request is invalid, else None."""
    prompt = (template_prompt or "").strip()
    if not prompt:
        return "模板内容不能为空"
    if len(prompt) > CUSTOM_SUMMARY_MAX_PROMPT_CHARS:
        return f"模板不能超过 {CUSTOM_SUMMARY_MAX_PROMPT_CHARS} 字"
    if len(template_name or "") > CUSTOM_SUMMARY_MAX_NAME_CHARS:
        return f"模板名称不能超过 {CUSTOM_SUMMARY_MAX_NAME_CHARS} 字"
    if len(segments) > CUSTOM_SUMMARY_MAX_SEGMENTS:
        return "单次生成的逐字稿分段数超限"
    text_chars = sum(len(str(s.get("text", "")).strip()) for s in segments if isinstance(s, dict))
    if text_chars < 4:
        return "这场录音没有可用的逐字稿"
    return None


async def generate_custom_summary(
    *,
    title: str,
    segments: list[dict[str, Any]],
    duration: float,
    template_prompt: str,
    template_name: str = "",
    recorded_at: str = "",
    llm_config: dict[str, str] | None = None,
) -> dict[str, str]:
    """Generate a plain-text summary following a user-editable template.

    Route order mirrors analyze_meeting(): request LLM -> env / saved llm_config.json -> shared cloud hub.
    Unlike the standard minutes there is no heuristic fallback: a fake "template summary" would mislead
    (e.g. a parent receiving invented homework), so CustomSummaryError is raised instead.
    """
    cfg = llm_config or {}
    saved = load_saved_llm_config()
    req_base = (cfg.get("apiBase") or "").strip()
    req_key = (cfg.get("apiKey") or "").strip()
    req_model = (cfg.get("model") or "").strip()
    if req_base and (req_key or _is_local_llm_url(req_base)):
        api_base, api_key, model = req_base, req_key, req_model or "deepseek-chat"
    else:
        api_base = (os.getenv("MEETING_LLM_API_BASE") or saved.get("apiBase") or "").strip()
        api_key = (os.getenv("MEETING_LLM_API_KEY") or saved.get("apiKey") or "").strip()
        model = (os.getenv("MEETING_LLM_MODEL") or saved.get("model") or "deepseek-chat").strip()

    last_error = ""
    if api_base and (api_key or _is_local_llm_url(api_base)):
        try:
            content = await _custom_summary_with_llm(
                title=title,
                segments=segments,
                duration=duration,
                recorded_at=recorded_at,
                template_name=template_name,
                template_prompt=template_prompt,
                api_base=api_base,
                api_key=api_key,
                model=model,
            )
            if content:
                return {"content": content, "provider": f"llm:{model}"}
            last_error = "大模型返回空内容"
        except Exception as exc:  # noqa: BLE001 - never leak keys/URLs, just log type
            last_error = "大模型调用失败"
            print(f"[analyzer] custom summary LLM failed ({model}): {type(exc).__name__}", flush=True)

    if os.getenv("MEETING_SCRIBE_DISABLE_CLOUD_ANALYZE", "").strip() != "1":
        cloud_base = (os.getenv("MEETING_SCRIBE_CLOUD_URL") or DEFAULT_CLOUD_HUB_URL).strip().rstrip("/")
        if cloud_base:
            try:
                headers = {"Content-Type": "application/json"}
                access_code = os.getenv("MEETING_SCRIBE_ACCESS_CODE", "").strip()
                if access_code:
                    headers["X-Access-Code"] = access_code
                async with httpx.AsyncClient(timeout=150.0) as client:
                    resp = await client.post(
                        f"{cloud_base}/api/custom-summary",
                        headers=headers,
                        json={
                            "title": title,
                            "duration": duration,
                            "recordedAt": recorded_at,
                            "segments": segments,
                            "templateName": template_name,
                            "templatePrompt": template_prompt,
                        },
                    )
                if resp.status_code == 200:
                    data = resp.json()
                    content = _clean_custom_output(str((data or {}).get("content") or ""))
                    if content:
                        return {"content": content, "provider": str(data.get("provider") or "cloud")}
                last_error = f"云端服务返回 {resp.status_code}"
            except Exception as exc:  # noqa: BLE001
                last_error = "云端服务暂不可用"
                print(f"[analyzer] cloud custom summary unavailable: {type(exc).__name__}", flush=True)

    raise CustomSummaryError(last_error or "未配置可用的大模型")
