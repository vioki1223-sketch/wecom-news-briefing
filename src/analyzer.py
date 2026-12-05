from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Sequence, Set, Tuple

import requests

from src.sources import NewsItem

logger = logging.getLogger("news_bot.analyzer")

BJT = timezone(timedelta(hours=8))

STOPWORDS = {
    "the", "a", "an", "to", "of", "in", "on", "for", "with", "and", "or", "at",
    "by", "from", "is", "are", "was", "were", "be", "has", "have", "new", "how",
    "why", "what", "its", "via", "after", "over", "into", "about", "more", "now",
    "launches", "launch", "released", "release", "announces", "update", "updates",
}

PRIORITY_AI_PATTERNS = re.compile(
    r"\b(openai|chatgpt|codex|gpt-4\w*|gpt-5\w*|o1|o3|o4|deepseek|gemini|claude|"
    r"claude\s*code|cursor|windsurf|antigravity|copilot|llm|agent|ai\s+coding)\b|"
    r"(人工智能|大模型|智能体|编程工具)",
    re.I,
)

HARDWARE_PATTERNS = re.compile(
    r"\b(nvidia|geforce|rtx|amd|radeon|ryzen|intel|apple|macbook|ipad|iphone|"
    r"qualcomm|snapdragon|oled|monitor|keyboard|mouse|gpu|cpu|ssd|ddr5|peripheral|steam\s*deck|switch\s*2)\b|"
    r"(显卡|处理器|芯片|外设|键盘|鼠标|显示器|笔记本|消费电子)",
    re.I,
)

# 专门捕捉 Codex 重置 / Gemini 重置 / 配额变更 / 新模型发布 / 重大故障恢复
BREAKING_SUBJECT_RE = re.compile(
    r"\b(codex|gemini|chatgpt|openai|deepseek|claude\s*code|claude|antigravity|cursor)\b",
    re.I,
)
BREAKING_RESET_OR_QUOTA_RE = re.compile(
    r"\b(reset|resets|resetting|quota|rate\s*limit|usage\s*limit|limits?\s+increased|"
    r"limits?\s+doubled|free\s+tier|credits?|plus\s+limit|pro\s+limit|restored|outage|"
    r"major\s+incident|degraded|down)\b|"
    r"(重置|额度|配额|限额|次数刷新|恢复正常|大面积故障|宕机|免费开放|提额)",
    re.I,
)
BREAKING_MAJOR_RELEASE_RE = re.compile(
    r"\b(introducing|announcing|launches|released|open[\s-]source[ds]?|gpt-5|o3|o4|"
    r"deepseek[-\s]?v\d|deepseek[-\s]?r\d|gemini\s*[23]\.\d|rtx\s*50\d\d|m[45]\s*(pro|max|ultra)?)\b|"
    r"(正式发布|重磅发布|开源|正式上线)",
    re.I,
)
QUESTION_NOISE_RE = re.compile(
    r"(\?\s*$|？\s*$|^(when|how|why|does\s+anyone|is\s+anyone|anyone\s+else|help|question|can\s+i|should\s+i)\b|"
    r"(请问|怎么|为什么|有人遇到|什么时候重置吗))",
    re.I,
)
PRERELEASE_NOISE_RE = re.compile(r"\b(alpha|beta|rc\d*|nightly|canary|dev-build)\b", re.I)

# 权威信源白名单分级（彻底拦截三流搬运站与个人博客挤掉顶流一手源）
TIER_S_SOURCE_KEYWORDS = (
    "openai official", "openai status", "openai codex releases", "gemini cli releases",
    "claude code releases", "google ai blog", "anthropic", "deepseek", "nvidia", "apple newsroom",
)
TIER_A_SOURCE_KEYWORDS = (
    "wsj", "wall street journal", "reuters", "bloomberg", "financial times", "the information",
    "the verge", "techcrunch", "ars technica", "tom's hardware", "wired", "phoronix",
    "videocardz", "bbc", "nyt", "new york times", "cnbc", "associated press", "ap news",
    "ieee spectrum", "mit technology review", "nature", "机器之心", "量子位", "少数派", "36氪",
)
LOW_QUALITY_SOURCES = {
    "howl.link", "biggo finance", "tech times", "msn", "yahoo", "yahoo finance", "aol",
    "devdiscourse", "analytics insight", "marktechpost", "benzinga", "seeking alpha",
    "the mac observer", "ai magazine", "jetstream.blog", "investing.com", "tipranks",
}


def source_authority_adjustment(item: NewsItem) -> float:
    src = (item.source_name or "").strip().lower()
    if item.is_official or any(k in src for k in TIER_S_SOURCE_KEYWORDS):
        return 20.0
    if src in LOW_QUALITY_SOURCES:
        return -36.0
    if any(k in src for k in TIER_A_SOURCE_KEYWORDS):
        return 14.0
    if src == "hacker news":
        return 10.0 if item.points >= 120 else 4.0
    if src.startswith("reddit "):
        return 4.0 if item.points >= 40 else -8.0
    # Google News 抓到的陌生个人博客或非知名小站降权，防止挤占顶流原发媒体名额
    if getattr(item, "from_google_news", False):
        return -18.0
    return 0.0


@dataclass
class EnrichedBriefItem:
    tag: str
    title_zh: str
    summary_zh: str
    impact_zh: str
    url: str
    canonical_url: str
    source_name: str
    published_at: datetime
    url_hash: str
    raw_title: str
    opinion_zh: str = ""


def url_sha256_short(canonical_url: str) -> str:
    return hashlib.sha256(canonical_url.encode("utf-8")).hexdigest()[:16]


def extract_story_tokens(text: str) -> Set[str]:
    """混合提取英文实词与中文双字词（2-gram），用于跨媒体同事件去重。"""
    if not text:
        return set()
    lower = text.lower()
    tokens: Set[str] = set()
    for word in re.findall(r"[a-z0-9][a-z0-9.\-+]{1,24}", lower):
        w = word.strip(".-+")
        if len(w) >= 2 and w not in STOPWORDS:
            tokens.add(w)
    zh_chunks = re.findall(r"[\u4e00-\u9fff]{2,}", lower)
    for chunk in zh_chunks:
        if len(chunk) == 2:
            tokens.add(chunk)
        else:
            for i in range(len(chunk) - 1):
                tokens.add(chunk[i : i + 2])
    return tokens


def token_similarity(a: Set[str], b: Set[str]) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    if inter == 0:
        return 0.0
    union = len(a | b)
    jaccard = inter / union
    smaller = min(len(a), len(b))
    overlap = inter / smaller if smaller >= 4 else jaccard
    return max(jaccard, overlap * 0.82)


def is_similar_to_any(tokens: Set[str], existing_token_sets: Sequence[Set[str]], threshold: float = 0.48) -> bool:
    for ex in existing_token_sets:
        if token_similarity(tokens, ex) >= threshold:
            return True
    return False


def score_daily_item(item: NewsItem, now_utc: datetime) -> float:
    age_hours = max(0.0, (now_utc - item.published_at).total_seconds() / 3600.0)
    freshness_bonus = max(0.0, 18.0 - age_hours * 0.6)
    score = float(item.base_weight) + freshness_bonus + source_authority_adjustment(item)

    blob = f"{item.title} {item.summary_raw}"
    if PRIORITY_AI_PATTERNS.search(blob):
        score += 24.0
    elif HARDWARE_PATTERNS.search(blob):
        score += 14.0
    elif item.category == "world":
        score += 12.0

    if item.points >= 100:
        score += min(15.0, item.points / 30.0)
    if not item.is_official and QUESTION_NOISE_RE.search(item.title):
        score -= 40.0
    if PRERELEASE_NOISE_RE.search(item.title):
        score -= 35.0
    return score


def score_breaking_item(item: NewsItem, now_utc: datetime) -> float:
    """评估是否为过去 3.5 小时内值得立即推送的突发新闻（如 Codex/Gemini 重置、重磅发布、大故障）。"""
    age_hours = (now_utc - item.published_at).total_seconds() / 3600.0
    if age_hours < -0.35 or age_hours > 3.5:
        return 0.0

    if PRERELEASE_NOISE_RE.search(item.title):
        return 0.0
    if not item.is_official and QUESTION_NOISE_RE.search(item.title):
        return 0.0

    blob = f"{item.title} {item.summary_raw}"
    score = 0.0

    has_subject = bool(BREAKING_SUBJECT_RE.search(blob))
    has_reset_quota = bool(BREAKING_RESET_OR_QUOTA_RE.search(blob))
    has_major_release = bool(BREAKING_MAJOR_RELEASE_RE.search(blob))

    # 1. 核心目标（Codex / Gemini / OpenAI / DeepSeek）配额重置、故障或恢复
    if has_subject and has_reset_quota:
        score = max(score, 90.0 if item.is_official or item.points >= 18 else 82.0)

    # 2. 官方一手源发布的正式版 / 新模型公告 / 状态变更
    if item.is_official:
        if item.category in ("ai_core", "ai_coding", "ai_status"):
            score = max(score, 86.0)

    # 3. 旗舰模型或重磅硬件突发发布
    if has_major_release and (has_subject or HARDWARE_PATTERNS.search(blob)):
        score = max(score, 83.0)

    # 4. Hacker News 极短时间内爆发的现象级大新闻
    if item.source_name == "Hacker News" and item.points >= 140:
        score = max(score, 84.0)

    return score


def filter_and_rank_candidates(
    items: Sequence[NewsItem],
    seen_hashes: Set[str],
    seen_titles: Sequence[str],
    mode: str,
    now_utc: Optional[datetime] = None,
) -> List[NewsItem]:
    """执行 URL 哈希去重、跨源同事件词法去重、时效过滤与领域均衡排序。"""
    now_utc = now_utc or datetime.now(timezone.utc)
    seen_token_sets = [extract_story_tokens(t) for t in seen_titles if t]

    scored: List[Tuple[float, NewsItem]] = []
    for it in items:
        uhash = url_sha256_short(it.canonical_url)
        if uhash in seen_hashes:
            continue
        if mode == "breaking":
            sc = score_breaking_item(it, now_utc)
            if sc < 80.0:
                continue
        else:
            sc = score_daily_item(it, now_utc)
            if sc < 60.0:
                continue
        scored.append((sc, it))

    scored.sort(key=lambda x: x[0], reverse=True)

    deduped: List[NewsItem] = []
    accepted_tokens: List[Set[str]] = list(seen_token_sets)
    accepted_urls: Set[str] = set()

    for sc, it in scored:
        if it.canonical_url in accepted_urls:
            continue
        toks = extract_story_tokens(it.title)
        if is_similar_to_any(toks, accepted_tokens, threshold=0.48):
            continue
        accepted_urls.add(it.canonical_url)
        accepted_tokens.append(toks)
        deduped.append(it)

    if mode == "breaking":
        return deduped[:8]

    # Daily 模式：保障 AI 优先的同时，兼顾电脑硬件/消费电子与全球重大新闻进入候选池供 LLM 精选 Top 5
    ai_pool = [x for x in deduped if x.category.startswith("ai") or PRIORITY_AI_PATTERNS.search(x.title)]
    hw_pool = [x for x in deduped if x not in ai_pool and (x.category == "hardware" or HARDWARE_PATTERNS.search(x.title))]
    world_pool = [x for x in deduped if x not in ai_pool and x not in hw_pool]

    balanced: List[NewsItem] = []
    balanced.extend(ai_pool[:10])
    balanced.extend(hw_pool[:4])
    balanced.extend(world_pool[:4])
    return balanced[:16]


def _call_gemini_native(api_key: str, system_prompt: str, user_prompt: str, model: str = "gemini-flash-latest") -> Optional[str]:
    """调用 Google Gemini 原生 generateContent JSON 接口（免费层高兼容通道）。"""
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    resp = requests.post(
        url,
        params={"key": api_key},
        headers={"Content-Type": "application/json"},
        json={
            "systemInstruction": {"parts": [{"text": system_prompt}]},
            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
            "generationConfig": {
                "temperature": 0.2,
                "responseMimeType": "application/json",
            },
        },
        timeout=45,
    )
    if resp.status_code != 200:
        logger.warning("Gemini 原生接口 [%s] 返回 HTTP %d", model, resp.status_code)
        return None
    data = resp.json()
    candidates = data.get("candidates") or []
    if not candidates:
        return None
    parts = candidates[0].get("content", {}).get("parts") or []
    if not parts:
        return None
    non_thought = [str(p.get("text") or "") for p in parts if not p.get("thought") and p.get("text")]
    return non_thought[-1] if non_thought else str(parts[-1].get("text") or "")


def _resolve_llm_endpoints() -> List[Tuple[str, str, str, str]]:
    """
    按优先级解析可用大模型端点（(provider_type, api_url, api_key, model_name)）：
    1. 自定义兼容接口（LLM_API_KEY + LLM_BASE_URL + LLM_MODEL）
    2. GitHub Models 免费内置端点（GITHUB_TOKEN -> models.github.ai）
    3. Google Gemini 免费层原生接口（GEMINI_API_KEY）
    """
    endpoints: List[Tuple[str, str, str, str]] = []

    custom_key = (os.environ.get("LLM_API_KEY") or "").strip()
    if custom_key:
        base_url = (
            os.environ.get("LLM_BASE_URL")
            or "https://api.openai.com/v1/chat/completions"
        ).strip()
        if not base_url.endswith("/chat/completions"):
            base_url = base_url.rstrip("/") + "/chat/completions"
        model = (os.environ.get("LLM_MODEL") or "gpt-4o-mini").strip()
        endpoints.append(("openai_compat", base_url, custom_key, model))

    gh_token = (os.environ.get("MODELS_TOKEN") or os.environ.get("GITHUB_TOKEN") or "").strip()
    if gh_token:
        endpoints.append(
            (
                "openai_compat",
                "https://models.github.ai/inference/chat/completions",
                gh_token,
                "openai/gpt-4o-mini",
            )
        )

    gemini_key = (os.environ.get("GEMINI_API_KEY") or "").strip()
    if gemini_key:
        endpoints.append(("gemini_native", "", gemini_key, "gemini-flash-latest"))

    return endpoints


def _category_default_tag(item: NewsItem) -> str:
    blob = f"{item.title} {item.summary_raw}"
    if re.search(r"\b(codex|claude\s*code|cursor|gemini\s*cli|antigravity|copilot)\b", blob, re.I):
        return "AI 编程"
    if item.category == "ai_status":
        return "服务状态"
    if item.category.startswith("ai") or PRIORITY_AI_PATTERNS.search(blob):
        return "人工智能"
    if item.category == "hardware" or HARDWARE_PATTERNS.search(blob):
        return "硬件数码"
    return "全球要闻"


def _fallback_enrich(candidates: Sequence[NewsItem], max_items: int) -> List[EnrichedBriefItem]:
    """当未配置任何模型 Token 或接口瞬时限流时的高可靠结构化兜底生成。"""
    results: List[EnrichedBriefItem] = []
    for it in candidates[:max_items]:
        tag = _category_default_tag(it)
        summary = it.summary_raw or f"来自 {it.source_name} 的最新报道：{it.title}。"
        if len(summary) > 130:
            summary = summary[:129].rstrip() + "…"
        if tag == "AI 编程":
            impact = "直接关系 AI 编程工具链可用性、模型配额或开发工作流效率，建议开发者关注版本与限额变动。"
            opinion = "工具迭代太快，建议优先看实测稳定性与配额性价比，别盲目跟风迁移主力环境。"
        elif tag in ("人工智能", "服务状态"):
            impact = "反映主流大模型能力迭代或平台服务状态变化，可能影响相关 API 接入与应用体验。"
            opinion = "大厂动作频繁，重点盯住价格、推理延迟和开源可用性，营销口径听一半看一半。"
        elif tag == "硬件数码":
            impact = "影响 PC 硬件、外设或消费电子选购与次世代性能预期，值得硬件玩家与装机用户留意。"
            opinion = "硬件买新不买旧但更忌首发当冤大头，等第三方实测跑分和渠道价格稳定再出手更稳。"
        else:
            impact = "属于近期具有广泛国际影响力的宏观动态，建议关注其对全球市场与科技供应链的后续传导。"
            opinion = "这类宏观事件往往先冲击市场预期再传导至科技供应链，短期波动不宜过度解读。"

        results.append(
            EnrichedBriefItem(
                tag=tag,
                title_zh=it.title,
                summary_zh=summary,
                impact_zh=impact,
                opinion_zh=opinion,
                url=it.url,
                canonical_url=it.canonical_url,
                source_name=it.source_name,
                published_at=it.published_at,
                url_hash=url_sha256_short(it.canonical_url),
                raw_title=it.title,
            )
        )
    return results


def build_briefing_items(
    candidates: Sequence[NewsItem],
    mode: str,
    recent_seen_titles: Sequence[str],
    max_items: int = 5,
) -> List[EnrichedBriefItem]:
    """调用免费 GitHub Models（或兼容 LLM）生成中文精选标题、摘要与影响分析。"""
    if not candidates:
        return []

    limit = min(max_items, 3 if mode == "breaking" else 5)
    endpoints = _resolve_llm_endpoints()
    if not endpoints:
        logger.warning("未检测到 GITHUB_TOKEN / LLM_API_KEY，启用本地结构化规则引擎生成简报。")
        return _fallback_enrich(candidates, limit)

    cand_payload = []
    for idx, c in enumerate(candidates):
        body_excerpt = (c.article_text or c.summary_raw or "")[:1800]
        cand_payload.append(
            {
                "index": idx,
                "source": c.source_name,
                "category": c.category,
                "is_official": c.is_official,
                "fetch_status": c.fetch_status,
                "published_bjt": c.published_at.astimezone(BJT).strftime("%Y-%m-%d %H:%M"),
                "title": c.title,
                "article_excerpt": body_excerpt,
            }
        )

    recent_list_text = "\n".join(f"- {t}" for t in list(recent_seen_titles)[-30:]) or "（暂无）"

    if mode == "breaking":
        task_prompt = (
            "当前运行在【实时突发快讯监测模式】。请从候选列表中严格甄别真正值得立即推送群通知的突发事件（最多选 3 条）：\n"
            "1. 重点放行：OpenAI / ChatGPT / Codex / Google Gemini / DeepSeek / Claude Code 等出现【配额/额度重置、限额规则变更、重磅新模型或正式版工具发布、重大服务宕机或恢复】，以及特大硬件发布或全球头版级突发事件。\n"
            "2. 严格拦截：若候选只是网友提问求助（如询问何时重置）、普通测评水文、预测传闻或小修补，绝不可入选！若无真正突发新闻，请直接返回 {\"items\": []}。\n"
        )
    else:
        task_prompt = (
            f"当前运行在【北京时间早 8 点每日新闻简报模式】。请从候选列表中精选最多 {limit} 条最高价值的最新新闻：\n"
            "1. 领域优先级：优先精选 OpenAI、ChatGPT、Codex、DeepSeek、Google Gemini、AI 编程工具及前沿人工智能动态（占 2~4 条），同时兼顾高价值消费电子/电脑硬件及外设、全球重大新闻（占 1~2 条）。\n"
            "2. 严禁重复：若多条候选报道同一事件，只选来源最权威的一条；若与【近期已推送新闻】属于同一事件后续水文则直接剔除。\n"
        )

    system_prompt = (
        "你是一位既懂一线代码与算力、又洞察商业与硬件规律的毒舌资深科技主笔，负责为中文极客团队撰写企业微信简报。\n"
        "你绝对不能做干巴巴的新闻搬运工！必须把每条入选新闻彻底「咀嚼消化」，看透 PR 辞令背后的真实动机、技术含金量或商业算盘，再带着鲜明的独立判断与实操看法输出。\n"
        "所有输出必须使用犀利、自然、信息密度极高的简体中文（专有名词如 OpenAI、Codex、Gemini、DeepSeek、RTX 5090 保留原名）。\n"
        "【严禁空话黑名单】：绝不允许出现“值得持续关注 / 具有深远意义 / 让我们拭目以待 / 推动行业高质量发展”等正确废话！\n"
        "【严禁看标题臆测红线】：必须严格基于提供的 `article_excerpt` 正文内容提炼事实；若 `fetch_status` 标为 `paywall_or_short` 且缺少正文细节，严禁编造具体跑分、金额或未出现的原话，只基于确定事实做精准分析，并优先选择拿到完整正文（`fulltext`）的权威信源！\n"
        "你只能输出合法的 JSON 对象，格式严格如下，不要包裹多余解释：\n"
        "{\n"
        '  "items": [\n'
        "    {\n"
        '      "index": 0,\n'
        '      "tag": "AI 编程 | 人工智能 | 突发重置 | 服务状态 | 硬件数码 | 全球要闻 之一",\n'
        '      "title_zh": "一针见血的中文标题（不超过 28 个字，直击要害不标题党）",\n'
        '      "summary_zh": "核心事实速览（50～85 字，剥离公关废话，讲清主体、动作与关键数字）",\n'
        '      "impact_zh": "深层连锁影响（45～75 字，点透对大厂博弈、开发生态、硬件价格或用户配额的实际传导）",\n'
        '      "opinion_zh": "独立锐评与看法（50～85 字，给出鲜明立场：拆穿炒作/点破本质/直给开发者或玩家该怎么应对的实操建议）"\n'
        "    }\n"
        "  ]\n"
        "}"
    )

    user_prompt = (
        f"{task_prompt}\n"
        f"【近期已推送新闻标题（严禁重复报道同一事件）】：\n{recent_list_text}\n\n"
        f"【今日候选新闻池（JSON）】：\n{json.dumps(cand_payload, ensure_ascii=False, indent=2)}"
    )

    for provider_type, api_url, api_key, model_name in endpoints:
        try:
            if provider_type == "gemini_native":
                content = _call_gemini_native(api_key, system_prompt, user_prompt, model=model_name)
                if not content:
                    continue
            else:
                req_body = {
                    "model": model_name,
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt},
                    ],
                }
                # deepseek-reasoner 等深度推理模型不支持显式 temperature/response_format，自动兼容
                if "reasoner" not in model_name.lower():
                    req_body["temperature"] = 0.2
                    req_body["response_format"] = {"type": "json_object"}
                resp = requests.post(
                    api_url,
                    headers={
                        "Authorization": f"Bearer {api_key}",
                        "Content-Type": "application/json",
                    },
                    json=req_body,
                    timeout=90 if "reasoner" in model_name.lower() else 45,
                )
                if resp.status_code != 200:
                    logger.warning("LLM 接口 [%s] 返回 HTTP %d，尝试下一备选。", model_name, resp.status_code)
                    continue
                content = resp.json()["choices"][0]["message"]["content"]

            content_clean = re.sub(r"^```(?:json)?\s*|\s*```$", "", content.strip(), flags=re.I)
            parsed = json.loads(content_clean)
            raw_items = parsed.get("items", [])
            if not isinstance(raw_items, list):
                continue

            enriched: List[EnrichedBriefItem] = []
            used_indices: Set[int] = set()
            for entry in raw_items:
                if not isinstance(entry, dict):
                    continue
                idx = entry.get("index")
                if not isinstance(idx, int) or idx < 0 or idx >= len(candidates) or idx in used_indices:
                    continue
                used_indices.add(idx)
                src_item = candidates[idx]
                title_zh = str(entry.get("title_zh") or src_item.title).strip()
                summary_zh = str(entry.get("summary_zh") or src_item.summary_raw).strip()
                impact_zh = str(entry.get("impact_zh") or "").strip()
                opinion_zh = str(entry.get("opinion_zh") or "").strip()
                tag = str(entry.get("tag") or _category_default_tag(src_item)).strip()
                if not title_zh or not summary_zh or not impact_zh:
                    continue

                enriched.append(
                    EnrichedBriefItem(
                        tag=tag,
                        title_zh=title_zh,
                        summary_zh=summary_zh,
                        impact_zh=impact_zh,
                        opinion_zh=opinion_zh,
                        url=src_item.url,
                        canonical_url=src_item.canonical_url,
                        source_name=src_item.source_name,
                        published_at=src_item.published_at,
                        url_hash=url_sha256_short(src_item.canonical_url),
                        raw_title=src_item.title,
                    )
                )
                if len(enriched) >= limit:
                    break

            logger.info("LLM [%s] 成功精选并生成 %d 条中文简报（mode=%s）。", model_name, len(enriched), mode)
            return enriched
        except Exception as exc:
            logger.warning("LLM [%s] 调用异常 (%s)，尝试备选方案。", model_name, type(exc).__name__)

    if mode == "breaking":
        # 突发模式下若所有 LLM 均不可用，仅放行官方一手源高确定性更新，绝不盲推社区帖防误报
        official_only = [c for c in candidates if c.is_official]
        return _fallback_enrich(official_only, limit)
    return _fallback_enrich(candidates, limit)
