from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Sequence, Set, Tuple
from urllib.parse import urlparse

import requests

from src.sources import NewsItem

logger = logging.getLogger("news_bot.analyzer")

BJT = timezone(timedelta(hours=8))

MAX_BREAKING_PER_DAY = 4
OUTAGE_COOLDOWN_HOURS = 8.0
EVENT_COOLDOWN_HOURS = 24.0

STOPWORDS = {
    "the", "a", "an", "to", "of", "in", "on", "for", "with", "and", "or", "at",
    "by", "from", "is", "are", "was", "were", "be", "has", "have", "new", "how",
    "why", "what", "its", "via", "after", "over", "into", "about", "more", "now",
    "launches", "launch", "released", "release", "announces", "update", "updates",
    "says", "report", "reportedly", "exclusive", "sources", "today", "just",
}

# 中英文核心实体对齐表（打通跨语种去重，防止同一事件中英文各发一遍）
BILINGUAL_ENTITY_ALIASES = (
    (re.compile(r"英伟达|辉达"), " nvidia "),
    (re.compile(r"谷歌"), " google "),
    (re.compile(r"苹果"), " apple "),
    (re.compile(r"微软"), " microsoft "),
    (re.compile(r"华为"), " huawei "),
    (re.compile(r"昇腾"), " ascend "),
    (re.compile(r"特斯拉"), " tesla "),
    (re.compile(r"超微"), " supermicro "),
    (re.compile(r"三星"), " samsung "),
    (re.compile(r"台积电"), " tsmc "),
    (re.compile(r"内塔尼亚胡"), " netanyahu "),
    (re.compile(r"以色列"), " israel "),
    (re.compile(r"黄仁勋"), " jensen huang "),
    (re.compile(r"2500\s*亿|\$?250\s*b(?:illion)?", re.I), " 250b "),
    (re.compile(r"500\s*万|5\s*m(?:illion)?", re.I), " 5m "),
    (re.compile(r"宕机|崩溃|报错|故障|挂了|不可用"), " outage "),
    (re.compile(r"恢复正常|已恢复|修复完成"), " restored "),
    (re.compile(r"配额|额度|限额"), " quota "),
    (re.compile(r"重置|刷新"), " reset "),
    (re.compile(r"出口管制|禁令|走私"), " exportcontrol "),
)

PRIORITY_AI_PATTERNS = re.compile(
    r"\b(openai|chatgpt|codex|gpt-[4567]\w*|o1|o3|o4|deepseek|gemini|claude|"
    r"anthropic|claude\s*code|cursor|windsurf|antigravity|zed|copilot|qwen|kimi|minimax|"
    r"llm|agent|ai\s+coding|mcp|open[\s-]weight)\b|"
    r"(人工智能|大模型|智能体|编程工具|开源权重|深度求索|通义千问)",
    re.I,
)

HARDWARE_PATTERNS = re.compile(
    r"\b(nvidia|geforce|rtx|blackwell|rubin|amd|radeon|ryzen|rdna\s*\d|zen\s*\d|"
    r"intel|nova\s*lake|panther\s*lake|tsmc|apple|m[456]\s*(pro|max|ultra)?|"
    r"qualcomm|snapdragon|ascend|gpu|cpu|npu|hbm|ddr[56]|ssd|nand|pcie|usb4|chip|semiconductor)\b|"
    r"(显卡|处理器|芯片|架构|半导体|算力卡|显存|闪存|光刻|昇腾|外设)",
    re.I,
)

BREAKING_SUBJECT_RE = re.compile(
    r"\b(codex|gemini|chatgpt|openai|deepseek|claude\s*code|claude|anthropic|"
    r"antigravity|cursor|windsurf|qwen|kimi)\b",
    re.I,
)

BREAKING_RESET_OR_QUOTA_RE = re.compile(
    r"\b(reset|resets|resetting|quota|rate\s*limit|usage\s*limit|limits?\s+increased|"
    r"limits?\s+doubled|pricing\s+(cut|drop|change)|price\s+cut|free\s+tier|credits?\s+reset|"
    r"plus\s+limit|pro\s+limit|ultra\s+plan|major\s+outage|outage|major\s+incident|"
    r"elevated\s+error|service\s+disruption|restored|resolved|all\s+systems\s+operational)\b|"
    r"(重置|额度|配额|限额|降价|涨价|调价|次数刷新|恢复正常|大面积故障|全线宕机|宕机|提额)",
    re.I,
)

BREAKING_MAJOR_RELEASE_RE = re.compile(
    r"\b(introducing|announcing|unveils?|launches?|released?|open[\s-]source[ds]?|"
    r"gpt-[567](?:\.\d)?|o[345]|claude\s*[45](?:\.\d)?|gemini\s*[345](?:\.\d)?|"
    r"deepseek[-\s]?[vr]\d(?:\.\d)?|qwen\s*[34]|kimi\s*k\d|rtx\s*[56]0\d\d|"
    r"rx\s*[89]\d{3}|m[56]\s*(pro|max|ultra)?|blackwell|rubin|rdna\s*5)\b|"
    r"(正式发布|重磅发布|全面上线|正式开源|开源权重|首发)",
    re.I,
)

BREAKING_SECURITY_OR_POLICY_RE = re.compile(
    r"\b(zero[\s-]day|rce|critical\s+vulnerabilit|breach|compromised|supply[\s-]chain\s+attack|"
    r"cryptograph|export\s+(ban|control|fine|sanction)|antitrust|indicted|"
    r"ipo\s+filing|files?\s+for\s+(?:[a-z]+\s+){0,2}ipo|weighs\s+\$\d+\s*(?:b|billion)\s+ipo)\b|"
    r"(零日漏洞|高危漏洞|遭入侵|供应链攻击|出口管制|禁令|重罚|递交\s*ipo|冲刺\s*ipo)",
    re.I,
)

HARDWARE_SEISMIC_SUBJECT_RE = re.compile(
    r"\b(nvidia|amd|intel|tsmc|apple|asml|huawei|ascend|rtx\s*[56]0\d\d|blackwell|rubin|rdna\s*5|zen\s*6|m[56])\b|"
    r"(英伟达|台积电|阿斯麦|华为昇腾|显卡|芯片)",
    re.I,
)

HARDWARE_SEISMIC_EVENT_RE = re.compile(
    r"\b(launches?|unveils?|announces?|export\s+(ban|control|fine)|sanction|tariff|"
    r"recall|indicted|subpoena|acquires?|acquisition|architecture|tape[\s-]out|2nm|1\.4nm)\b|"
    r"(正式发布|首发|架构公布|出口管制|禁令|召回|罚款|收购|流片)",
    re.I,
)

WORLD_SEISMIC_RE = re.compile(
    r"\b(ousted|resigns?|impeached|assassinated|ceasefire|declares\s+war|invades?|airstrikes?|"
    r"missile\s+strike|martial\s+law|coup|fed\s+(cuts?|hikes?|raises?|holds?)\s+rates?|"
    r"interest\s+rate\s+(cut|hike)|tariffs?\s+(on|hit|imposed)|trade\s+war|emergency\s+summit|"
    r"magnitude\s+[789]|nuclear|sanctions?\s+on|market\s+crash|default)\b|"
    r"(下台|辞职|弹劾|停火|空袭|宣战|政变|美联储降息|美联储加息|关税|制裁|地震|崩盘)",
    re.I,
)

QUESTION_NOISE_RE = re.compile(
    r"(\?\s*$|？\s*$|^(when|how|why|does\s+anyone|is\s+anyone|anyone\s+else|help|question|can\s+i|should\s+i|has\s+anyone)\b|"
    r"(请问|怎么|为什么|有人遇到|什么时候重置吗|求推荐|求助))",
    re.I,
)

PRERELEASE_NOISE_RE = re.compile(
    r"(?:[-._\s]|^)(alpha|beta|rc\d*|nightly|canary|preview|dev[\s-]?build)(?:[-._\s\d]|$)",
    re.I,
)

# 彻底拉黑的内容噪声：导购促销、单品常规测评、SEO 攻略、企业公关慈善、普通人事、社会花边
NOISE_CONTENT_RE = re.compile(
    r"\b(slashes\s+\$|best\s+buy|amazon\s+prime|black\s+friday|cyber\s+monday|"
    r"on\s+sale|save\s+\$\d+|lowest\s+price|coupon\s+code|buying\s+guide|"
    r"best\s+(gaming\s+)?(laptops?|ssds?|monitors?|keyboards?|mice|gpus?|cpus?|routers?)\s+(in|of|for)|"
    r"^\s*.*?\breview:\s*|hands[\s-]on:|5\s+ways\s+to|7\s+ways\s+to|how\s+to\s+increase\s+your\s+quota|"
    r"investing\s+in\s+san\s+francisco|human\s+rights\s+defenders?|privacy\s+information\s+for\s+\w+\s+users|"
    r"college\s+planner|gold[\s-]plated|dropped\s+and\s+broken|spots\s+man\s+is\s+having|"
    r"car\s+owner\s+uses|connected\s+domain\s+search|end[\s-]of[\s-]year\s+analytics|"
    r"ask\s+advisor\s+in\s+google\s+analytics|"
    r"hires\s+.{1,40}\s+as\s+(?:its\s+)?(?:marketing|communications|brand|pr|sales)\s+chief|"
    r"named\s+chief\s+marketing\s+officer|appoints\s+new\s+cmo|"
    r"appy\s+pie\s+launches|compiler\s+performance\s+on)\b|"
    r"(直降\s*\d+|促销|特价|优惠券|导购|史低|选购指南|实测上手|开箱评测|怎么提高额度|"
    r"年度认知|公益贷款|慈善|隐私声明|华强北师傅|中风|花边)",
    re.I,
)

# 权威信源严格分级：Google News 仅放行 Tier-S/A，彻底消灭野鸡站/合租站/搬运站
TIER_S_SOURCE_KEYWORDS = (
    "openai official", "openai status", "openai codex releases",
    "anthropic official", "anthropic status", "claude status", "claude code releases",
    "google ai blog", "gemini cli releases", "zed editor releases",
    "deepseek github", "deepseek v3 releases", "huggingface blog",
    "nvidia newsroom", "apple newsroom", "cloudflare blog",
)

TIER_A_SOURCE_KEYWORDS = (
    "wsj", "wall street journal", "reuters", "bloomberg", "financial times", "the information",
    "the verge", "techcrunch", "ars technica", "tom's hardware", "techpowerup",
    "chips and cheese", "servethehome", "semianalysis", "simon willison", "wired",
    "phoronix", "videocardz", "anandtech", "lwn", "the new stack",
    "bbc", "nyt", "new york times", "cnbc", "associated press", "ap news",
    "the economist", "ieee spectrum", "mit technology review", "nature", "science",
    "量子位", "qbitai", "机器之心", "少数派", "sspai", "36氪", "财新", "澎湃", "界面", "第一财经", "新华社",
)

BLOCKED_DOMAINS = {
    "gamsgo.com", "pasqualepillitteri.it", "bestmediainfo.com", "maccus.fr",
    "theoptimist.news", "mlq.ai", "bastillepost.com", "digg.com", "fox5atlanta.com",
    "dealroom.co", "hackernoon.com", "dataconomy.com", "inkl.com", "tikr.com",
    "androidpolice.com", "mashable.com", "notebookcheck.net", "xda-developers.com",
    "hwbusters.com", "thekeyword.co", "the-decoder.com", "cryptobriefing.com",
    "dynamicbusiness.com", "breakingthenews.net", "futunn.com", "tradingview.com",
    "devdiscourse.com", "marktechpost.com", "benzinga.com", "seekingalpha.com",
    "investing.com", "tipranks.com", "techtimes.com", "msn.com", "yahoo.com",
    "finance.yahoo.com", "aol.com", "analyticsinsight.net", "howl.link",
    "macobserver.com", "aimagazine.com", "substack.com",
}

SOCIAL_ONLY_DOMAINS = {"twitter.com", "x.com", "t.co", "youtube.com", "youtu.be", "tiktok.com", "reddit.com"}

LOW_QUALITY_SOURCES = {
    "howl.link", "biggo finance", "tech times", "msn", "yahoo", "yahoo finance", "aol",
    "devdiscourse", "analytics insight", "marktechpost", "benzinga", "seeking alpha",
    "the mac observer", "ai magazine", "jetstream.blog", "investing.com", "tipranks",
    "gamsgo", "digg", "bestmediainfo", "maccus", "the optimist", "mlq.ai", "bastille post",
    "hackernoon", "dataconomy", "inkl", "tikr", "android police", "mashable", "notebookcheck",
    "xda", "xda developers", "hardware busters", "the decoder", "crypto briefing",
    "dynamic business", "breaking the news", "futunn", "富途牛牛", "tradingview",
    "fox 5 atlanta", "substack", "dealroom",
}


def _url_domain(url: str) -> str:
    try:
        host = (urlparse(url).netloc or "").lower()
        if host.startswith("www."):
            host = host[4:]
        return host
    except Exception:
        return ""


def _domain_matches(host: str, domain_set: Set[str]) -> bool:
    if not host:
        return False
    return any(host == d or host.endswith("." + d) for d in domain_set)


def get_source_tier(item: NewsItem) -> str:
    """将信源严格分为 S（一手官方）、A（顶流权威媒体）、COMMUNITY（HN/Reddit）、LOW（野鸡/未知站）。"""
    src = (item.source_name or "").strip().lower()
    dom = _url_domain(item.url)

    if item.is_official or any(k in src for k in TIER_S_SOURCE_KEYWORDS):
        return "S"

    if src == "hacker news" or src.startswith("reddit "):
        if src == "hacker news" and _domain_matches(dom, BLOCKED_DOMAINS):
            return "LOW"
        return "COMMUNITY"

    if src in LOW_QUALITY_SOURCES or _domain_matches(dom, BLOCKED_DOMAINS):
        return "LOW"

    if any(k in src for k in TIER_A_SOURCE_KEYWORDS):
        return "A"

    # 来自 Google News 但不在 Tier-S / Tier-A 白名单里的陌生媒体一律降为 LOW
    if getattr(item, "from_google_news", False):
        return "LOW"

    return "LOW"


def source_authority_adjustment(item: NewsItem) -> float:
    tier = get_source_tier(item)
    if tier == "S":
        return 24.0
    if tier == "A":
        return 16.0
    if tier == "COMMUNITY":
        if (item.source_name or "").lower() == "hacker news":
            return 10.0 if item.points >= 150 else 2.0
        return 2.0 if item.points >= 80 else -12.0
    return -50.0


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
    event_cluster: str = ""


def url_sha256_short(canonical_url: str) -> str:
    return hashlib.sha256(canonical_url.encode("utf-8")).hexdigest()[:16]


def _normalize_bilingual_text(text: str) -> str:
    out = (text or "").lower()
    for pat, repl in BILINGUAL_ENTITY_ALIASES:
        out = pat.sub(repl, out)
    return out


def extract_story_tokens(text: str) -> Set[str]:
    """混合提取英文实词、跨语种对齐实体与中文 2-gram，用于跨媒体/跨语言同事件去重。"""
    if not text:
        return set()
    normalized = _normalize_bilingual_text(text)
    tokens: Set[str] = set()
    for word in re.findall(r"[a-z0-9][a-z0-9.\-+]{1,24}", normalized):
        w = word.strip(".-+")
        if len(w) >= 2 and w not in STOPWORDS:
            tokens.add(w)
    zh_chunks = re.findall(r"[\u4e00-\u9fff]{2,}", normalized)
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
    overlap = inter / smaller if smaller >= 3 else jaccard
    return max(jaccard, overlap * 0.85)


def is_similar_to_any(tokens: Set[str], existing_token_sets: Sequence[Set[str]], threshold: float = 0.42) -> bool:
    for ex in existing_token_sets:
        if token_similarity(tokens, ex) >= threshold:
            return True
    return False


def extract_event_cluster_key(title: str, summary: str = "", url: str = "") -> str:
    """
    为高发重复事件生成稳定的事件聚类键，用于突发报事件级冷却锁：
    - 故障类（8h 冷却）：outage:<service>:down / outage:<service>:resolved
    - 配额重置类（24h 冷却）：quota:<product>
    - GitHub 工具发布（24h 冷却）：release:<repo>
    """
    blob = _normalize_bilingual_text(f"{title} {summary}")
    url_l = (url or "").lower()

    # 1. GitHub Releases 按仓库聚类
    gh_m = re.search(r"github\.com/([^/]+/[^/]+)/releases/tag/", url_l)
    if gh_m:
        return f"release:{gh_m.group(1)}"

    # 2. 核心服务故障/恢复聚类（确保同一次宕机只报首报 + 恢复各 1 次）
    is_outage_evt = bool(
        re.search(
            r"\b(outage|down|elevated\s+errors?|incidents?|degraded|disruption|restored|resolved|"
            r"returned\s+to\s+normal|all\s+systems\s+operational)\b",
            blob,
        )
    )
    if is_outage_evt:
        service = ""
        for svc, pat in (
            ("chatgpt", r"\b(chatgpt|codex|openai)\b"),
            ("claude", r"\b(claude|anthropic)\b"),
            ("gemini", r"\b(gemini|antigravity)\b"),
            ("deepseek", r"\bdeepseek\b"),
            ("github", r"\bgithub\b"),
            ("cloudflare", r"\bcloudflare\b"),
        ):
            if re.search(pat, blob):
                service = svc
                break
        if service:
            is_resolved = bool(re.search(r"\b(restored|resolved|returned\s+to\s+normal|recovered|operational)\b", blob))
            phase = "resolved" if is_resolved else "down"
            return f"outage:{service}:{phase}"

    # 3. 配额/额度重置聚类
    if re.search(r"\b(quota|reset|rate\s*limit|usage\s*limit)\b", blob):
        for prod in ("antigravity", "codex", "claude", "gemini", "chatgpt", "cursor", "deepseek"):
            if re.search(rf"\b{prod}\b", blob):
                return f"quota:{prod}"

    return ""


def _is_github_patch_release(item: NewsItem) -> bool:
    """识别常规小修补 patch 版本（如 v2.1.345），避免高频 patch 刷屏突发报。"""
    if "releases/tag/" not in (item.url or "").lower():
        return False
    m = re.search(r"v?(\d+)\.(\d+)\.(\d+)", item.title)
    if not m:
        return False
    patch_num = int(m.group(3))
    if patch_num == 0:
        return False
    # 除非标题/摘要明确提及旗舰新模型或重大架构更新，否则视为普通 patch
    blob = f"{item.title} {item.summary_raw}"
    if re.search(r"\b(gpt-[567]|claude\s*[45]|gemini\s*[345]|opus\s*[45]|sonnet\s*[45]|quota|breaking\s+change)\b", blob, re.I):
        return False
    return True


def is_cluster_in_cooldown(
    cluster_key: str,
    recent_clusters: Dict[str, str],
    now_utc: datetime,
) -> bool:
    if not cluster_key or not recent_clusters:
        return False
    last_iso = recent_clusters.get(cluster_key)
    if not last_iso:
        return False
    try:
        last_dt = datetime.fromisoformat(last_iso.replace("Z", "+00:00"))
        cooldown_h = OUTAGE_COOLDOWN_HOURS if cluster_key.startswith("outage:") else EVENT_COOLDOWN_HOURS
        return (now_utc - last_dt).total_seconds() < cooldown_h * 3600.0
    except Exception:
        return False


def score_daily_item(item: NewsItem, now_utc: datetime) -> float:
    if item.is_prerelease or PRERELEASE_NOISE_RE.search(item.title):
        return 0.0

    tier = get_source_tier(item)
    if tier == "LOW":
        return 0.0

    blob = f"{item.title} {item.summary_raw}"
    if NOISE_CONTENT_RE.search(blob):
        return 0.0
    if not item.is_official and QUESTION_NOISE_RE.search(item.title):
        return 0.0

    # 社区纯推特/短视频转贴不进早报
    if tier == "COMMUNITY" and _domain_matches(_url_domain(item.url), SOCIAL_ONLY_DOMAINS):
        return 0.0

    age_hours = max(0.0, (now_utc - item.published_at).total_seconds() / 3600.0)
    freshness_bonus = max(0.0, 16.0 - age_hours * 0.5)
    score = float(item.base_weight) + freshness_bonus + source_authority_adjustment(item)

    if PRIORITY_AI_PATTERNS.search(blob):
        score += 24.0
    elif HARDWARE_PATTERNS.search(blob):
        score += 15.0
    elif item.category == "world":
        score += 12.0

    if item.points >= 120:
        score += min(14.0, item.points / 35.0)
    # 常规 patch release 在早报里温和降权，让位给实质新闻，但若含重磅特性仍可进池
    if _is_github_patch_release(item):
        score -= 18.0
    return score


def score_breaking_item(item: NewsItem, now_utc: datetime) -> float:
    """
    极度克制的突发新闻打分漏斗（目标：日均 0~3 条真突发，24h 实时直推）：
    严格限定 Tier-S/A 或高共鸣社区实锤，彻底拦截野鸡站、导购、小补丁、公关水文。
    """
    age_hours = (now_utc - item.published_at).total_seconds() / 3600.0
    if age_hours < -0.35 or age_hours > 3.5:
        return 0.0

    if item.daily_only or item.is_prerelease or PRERELEASE_NOISE_RE.search(item.title):
        return 0.0
    if not item.is_official and QUESTION_NOISE_RE.search(item.title):
        return 0.0

    blob = f"{item.title} {item.summary_raw}"
    if NOISE_CONTENT_RE.search(blob):
        return 0.0

    tier = get_source_tier(item)
    if tier == "LOW":
        return 0.0

    # 社区源（HN / Reddit）禁止直接放行社交媒体单帖传闻
    if tier == "COMMUNITY" and _domain_matches(_url_domain(item.url), SOCIAL_ONLY_DOMAINS):
        if not (item.source_name or "").startswith("Reddit "):
            return 0.0

    has_subject = bool(BREAKING_SUBJECT_RE.search(blob))
    has_reset_quota = bool(BREAKING_RESET_OR_QUOTA_RE.search(blob))
    has_major_release = bool(BREAKING_MAJOR_RELEASE_RE.search(blob))
    has_sec_policy = bool(BREAKING_SECURITY_OR_POLICY_RE.search(blob))

    score = 0.0

    # 1. 核心目标（Codex / Gemini / ChatGPT / Claude / DeepSeek / Antigravity）配额重置、调价或核心故障/恢复
    if has_subject and has_reset_quota:
        if tier == "S":
            score = max(score, 94.0)
        elif tier == "A":
            score = max(score, 88.0)
        elif tier == "COMMUNITY":
            is_reddit_hot = (item.source_name or "").startswith("Reddit ") and item.points >= 60
            is_hn_hot = (item.source_name or "") == "Hacker News" and item.points >= 120
            if is_reddit_hot or is_hn_hot:
                score = max(score, 84.0)

    # 2. 官方状态页（OpenAI Status / Anthropic Status）仅放行重大报错/宕机/恢复
    if tier == "S" and item.category == "ai_status":
        if re.search(r"\b(outage|major|elevated\s+error|down|unavailable|degraded|resolved|restored)\b", blob, re.I):
            score = max(score, 90.0)

    # 3. 官方 GitHub Releases：严格屏蔽 patch 小修补（如 v2.1.345），仅放行 .0 主次版本大更或含旗舰模型更新
    if tier == "S" and "releases/tag/" in (item.url or "").lower():
        if not _is_github_patch_release(item):
            score = max(score, 86.0)

    # 4. Tier-S 官方实验室博客 / DeepSeek 新开源仓库：必须命中重磅发布、配额或安全事件，拒绝公关软文
    if tier == "S" and item.category in ("ai_core", "ai_coding") and "releases/tag/" not in (item.url or "").lower():
        if (item.source_name or "") == "DeepSeek GitHub" or has_major_release or has_reset_quota or has_sec_policy:
            score = max(score, 91.0)

    # 5. Tier-A 顶流媒体报道的旗舰发布、地震级硬件/芯片事件或全球头版特大突发
    if tier == "A":
        if has_subject and (has_major_release or has_sec_policy):
            score = max(score, 85.0)
        if HARDWARE_SEISMIC_SUBJECT_RE.search(blob) and (has_major_release or HARDWARE_SEISMIC_EVENT_RE.search(blob)):
            score = max(score, 84.0)
        if item.category == "world" and WORLD_SEISMIC_RE.search(blob):
            score = max(score, 83.0)

    # 6. Hacker News 极短时间内爆发的现象级大新闻（高门槛 >= 220 分）
    if item.source_name == "Hacker News" and item.points >= 220:
        score = max(score, 84.0)

    return score


def filter_and_rank_candidates(
    items: Sequence[NewsItem],
    seen_hashes: Set[str],
    seen_titles: Sequence[str],
    mode: str,
    now_utc: Optional[datetime] = None,
    recent_clusters: Optional[Dict[str, str]] = None,
    rejected_hashes: Optional[Set[str]] = None,
) -> List[NewsItem]:
    """执行权威分级过滤、噪声拦截、URL 哈希/跨语种词法/事件冷却去重与领域均衡排序。"""
    now_utc = now_utc or datetime.now(timezone.utc)
    recent_clusters = recent_clusters or {}
    rejected_hashes = rejected_hashes or set()
    seen_token_sets = [extract_story_tokens(t) for t in seen_titles if t]

    scored: List[Tuple[float, NewsItem]] = []
    for it in items:
        uhash = url_sha256_short(it.canonical_url)
        if uhash in seen_hashes:
            continue
        if mode == "breaking" and uhash in rejected_hashes:
            continue
        if mode == "breaking":
            cluster_key = extract_event_cluster_key(it.title, it.summary_raw, it.url)
            if is_cluster_in_cooldown(cluster_key, recent_clusters, now_utc):
                continue
            sc = score_breaking_item(it, now_utc)
            if sc < 82.0:
                continue
        else:
            sc = score_daily_item(it, now_utc)
            if sc < 72.0:
                continue
        scored.append((sc, it))

    scored.sort(key=lambda x: x[0], reverse=True)

    deduped: List[NewsItem] = []
    accepted_tokens: List[Set[str]] = list(seen_token_sets)
    accepted_urls: Set[str] = set()
    accepted_clusters: Set[str] = set()
    source_counts: Dict[str, int] = {}

    for sc, it in scored:
        if it.canonical_url in accepted_urls:
            continue
        cluster_key = extract_event_cluster_key(it.title, it.summary_raw, it.url)
        if mode == "breaking" and cluster_key and cluster_key in accepted_clusters:
            continue
        src_key = (it.source_name or "").strip().lower()
        # 早报单信源候选池上限 3 条，防止单一厂商博客垄断候选席位
        if mode != "breaking" and src_key and source_counts.get(src_key, 0) >= 3:
            continue
        toks = extract_story_tokens(it.title)
        if is_similar_to_any(toks, accepted_tokens, threshold=0.42):
            continue
        accepted_urls.add(it.canonical_url)
        accepted_tokens.append(toks)
        if cluster_key:
            accepted_clusters.add(cluster_key)
        if src_key:
            source_counts[src_key] = source_counts.get(src_key, 0) + 1
        deduped.append(it)

    if mode == "breaking":
        return deduped[:6]

    # Daily 模式：输出高信号均衡候选池（最多 20 条），供主编按 65% AI / 20% 硬件 / 15% 全球大事深度精选
    ai_pool = [x for x in deduped if x.category.startswith("ai") or PRIORITY_AI_PATTERNS.search(x.title)]
    hw_pool = [x for x in deduped if x not in ai_pool and (x.category == "hardware" or HARDWARE_PATTERNS.search(x.title))]
    world_pool = [x for x in deduped if x not in ai_pool and x not in hw_pool]

    balanced: List[NewsItem] = []
    balanced.extend(ai_pool[:12])
    balanced.extend(hw_pool[:5])
    balanced.extend(world_pool[:4])
    return balanced[:20]


def _call_gemini_native(api_key: str, system_prompt: str, user_prompt: str, model: str = "gemini-flash-latest") -> Optional[str]:
    """调用 Google Gemini 原生 generateContent JSON 接口。"""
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


def _resolve_llm_endpoints(mode: str = "daily") -> List[Tuple[str, str, str, str]]:
    """
    按优先级解析可用大模型端点（(provider_type, api_url, api_key, model_name)）：
    1. 自定义兼容接口（DeepSeek 自动优先升级至 deepseek-reasoner 深度推理模型，deepseek-chat 作备选）
    2. GitHub Models 免费内置端点（GITHUB_TOKEN -> models.github.ai）
    3. Google Gemini 原生接口（GEMINI_API_KEY）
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

        mode_override = (
            os.environ.get("BREAKING_LLM_MODEL") if mode == "breaking" else os.environ.get("DAILY_LLM_MODEL")
        )
        configured_model = (mode_override or os.environ.get("LLM_MODEL") or "gpt-4o-mini").strip()

        # DeepSeek 端点默认优先使用深度推理模型 deepseek-reasoner 严格把关真突发与深度内参质量
        if "deepseek.com" in base_url.lower() and configured_model == "deepseek-chat" and not mode_override:
            endpoints.append(("openai_compat", base_url, custom_key, "deepseek-reasoner"))
            endpoints.append(("openai_compat", base_url, custom_key, "deepseek-chat"))
        else:
            endpoints.append(("openai_compat", base_url, custom_key, configured_model))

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
    if re.search(r"\b(codex|claude\s*code|cursor|windsurf|gemini\s*cli|antigravity|zed|copilot)\b", blob, re.I):
        return "AI 编程"
    if item.category == "ai_status":
        return "服务状态"
    if item.category.startswith("ai") or PRIORITY_AI_PATTERNS.search(blob):
        return "人工智能"
    if item.category == "hardware" or HARDWARE_PATTERNS.search(blob):
        return "硬件数码"
    return "全球要闻"


def _fallback_enrich(candidates: Sequence[NewsItem], max_items: int) -> List[EnrichedBriefItem]:
    """仅限早报在所有 LLM 均不可用时的最后防线兜底；突发模式绝不盲推兜底文本。"""
    results: List[EnrichedBriefItem] = []
    for it in candidates[:max_items]:
        tag = _category_default_tag(it)
        summary = it.summary_raw or f"来自 {it.source_name} 的最新报道：{it.title}。"
        if len(summary) > 160:
            summary = summary[:159].rstrip() + "…"
        results.append(
            EnrichedBriefItem(
                tag=tag,
                title_zh=it.title,
                summary_zh=summary,
                impact_zh="模型接口暂不可用，当前仅展示一手来源原文摘要，建议点击原文链接查阅完整技术细节。",
                opinion_zh="待模型恢复后可在企业微信群 @Antigravity 展开深度解读。",
                url=it.url,
                canonical_url=it.canonical_url,
                source_name=it.source_name,
                published_at=it.published_at,
                url_hash=url_sha256_short(it.canonical_url),
                raw_title=it.title,
                event_cluster=extract_event_cluster_key(it.title, it.summary_raw, it.url),
            )
        )
    return results


def build_briefing_items(
    candidates: Sequence[NewsItem],
    mode: str,
    recent_seen_titles: Sequence[str],
    max_items: int = 8,
) -> List[EnrichedBriefItem]:
    """调用深度推理大模型执行严格选稿与【深度内参流】三段式撰写。"""
    if not candidates:
        return []

    limit = min(max_items, 2 if mode == "breaking" else 8)
    endpoints = _resolve_llm_endpoints(mode=mode)
    if not endpoints:
        if mode == "breaking":
            logger.warning("突发模式未检测到可用模型接口，静默拦截防误报。")
            return []
        logger.warning("未检测到可用模型接口，早报启用本地兜底模式。")
        return _fallback_enrich(candidates, min(limit, 5))

    cand_payload = []
    for idx, c in enumerate(candidates):
        body_excerpt = (c.article_text or c.summary_raw or "")[:2400]
        cand_payload.append(
            {
                "index": idx,
                "source": c.source_name,
                "tier": get_source_tier(c),
                "category": c.category,
                "is_official": c.is_official,
                "fetch_status": c.fetch_status,
                "published_bjt": c.published_at.astimezone(BJT).strftime("%Y-%m-%d %H:%M"),
                "title": c.title,
                "article_excerpt": body_excerpt,
            }
        )

    recent_list_text = "\n".join(f"- {t}" for t in list(recent_seen_titles)[-35:]) or "（暂无）"

    if mode == "breaking":
        task_prompt = (
            f"当前运行在【24 小时极度克制实时突发模式】（全天总预算仅 0~3 条，本轮最多选 {limit} 条，宁缺毋滥）。\n"
            "【唯一允许放行的 4 类真突发】：\n"
            "1. Codex / Gemini / Antigravity / ChatGPT / Claude / DeepSeek 出现实锤的配额重置、额度大幅变动、API 定价大改；\n"
            "2. 主力大模型或主流 AI 编程工具的正式大版本/重磅新能力发布（且已拿到真实发布正文，绝非常规小修补 patch 或预发布）；\n"
            "3. OpenAI / Anthropic / Google 核心服务大面积宕机（同一次事故只报首报与恢复，绝不重复追踪同一故障）；\n"
            "4. 行业地震级芯片/GPU 架构发布、重大出口管制/监管重罚，或全球头版特大突发事件。\n"
            "【绝对拦截红线（命中任何一条立刻剔除，若全部不达标必须返回 {\"items\": []}）】：\n"
            "- 常规软件小版本 bugfix、普通单品评测、降价导购、企业公关慈善、普通高管跳槽、社会花边、未经证实的单一传闻；\n"
            "- GitHub Release 未拿到真实更新日志（`fetch_status` 非 `fulltext`）的空壳条目；\n"
            "- 与【近期已推送新闻】属于同一事件的不同媒体转述或次日复读！\n"
        )
    else:
        task_prompt = (
            f"当前运行在【北京时间早 8 点每日深度科技内参模式】（上限 {limit} 条，宁缺毋滥；若今天真正硬核的重磅多，可按质量选 5~{limit} 条，若今天新闻偏淡只选 3~4 条，绝不拿边角料凑数）。\n"
            "1. 领域权重与多样性目标：硬核 AI 与 AI 编程工具约 65%（OpenAI / Codex / Anthropic / Claude Code / Google Gemini / Antigravity / DeepSeek / Cursor / 国产前沿模型与高价值开源），**单一厂商/实验室最多入选 2 条**以防一家独大；重磅 PC 硬件/芯片架构/算力供应链约 20%；真正影响宏观格局的全球头版大事约 15%（无大事可为 0 条）。\n"
            "2. 坚决剔除：单品常规测评、促销导购、企业公关/慈善/区域隐私条款、普通市场/公关高管变动、标题党软文、社会花边。\n"
            "3. 严禁与【近期已推送新闻】重复报道同一事件（昨日已发过的突发会由系统在早报底部自动汇总一行回看，正文请留给未读的真正重磅）。\n"
        )

    system_prompt = (
        "你是一位兼具一线系统架构/AI 工程功底与深度商业洞察的资深科技内参主笔，服务于重度使用 AI 编程工具的开发者与硬核硬件玩家。\n"
        "【写作铁律 —— 深度内参流】：\n"
        "1. 保留清晰的三段式深度结构（核心事实 / 连锁影响 / 深度观点），每一段必须言之有物、用具体参数、价格、架构机制、数据与时间线说话。\n"
        "2. 彻底清除公关腔与正确废话（严禁出现“值得持续关注 / 具有深远意义 / 推动行业高质量发展 / 让我们拭目以待 / 里程碑式突破”等空洞套话）。\n"
        "3. 彻底清除强行抖机灵的“假毒舌”（不要为了显得犀利而尬喷“割韭菜 / 画大饼 / 老老实实……”）；观点必须冷静、专业、克制、有理有据，直指技术本质、商业算盘或具体可落地的开发/采购决策。\n"
        "4. 严禁看标题臆测：一切数字、基准、版本改动必须严格源自 `article_excerpt` 正文；若 `fetch_status` 为 `paywall_or_short`，严禁脑补未出现的数字或细节，优先采用拿到 `fulltext` 的一手权威信源。\n"
        "5. 语言使用凝练自然的简体中文，专有名词与型号（OpenAI、Codex、Claude Code、Gemini、DeepSeek、RTX 5090 等）保留原名，中英文间加空格；正文若提及 HTML/XML 标签或代码标识符（如 `<path>`），必须用反引号包裹以免被企业微信 Markdown 吞掉。\n"
        "你只能输出合法的纯 JSON 对象，禁止包裹 Markdown 代码围栏或前后说明：\n"
        "{\n"
        '  "items": [\n'
        "    {\n"
        '      "index": 0,\n'
        '      "tag": "突发重置 | AI 编程 | 服务状态 | 人工智能 | 硬件数码 | 全球要闻 之一",\n'
        '      "title_zh": "直击核心事实的中文标题（不超过 30 字，拒绝标题党与情绪化感叹）",\n'
        '      "summary_zh": "核心事实（80～160 字：剥离公关辞令，交代清楚主体、实质动作、关键参数/版本变化/价格或限额数字）",\n'
        '      "impact_zh": "连锁影响（60～120 字：拆解对大模型格局、AI 编程生态、算力/硬件供应链或开发者日常成本的具体传导路径）",\n'
        '      "opinion_zh": "深度观点（70～140 字：冷静专业的技术/商业判断、潜在局限或盲区拆解，以及直接可落地的实操建议）"\n'
        "    }\n"
        "  ]\n"
        "}"
    )

    user_prompt = (
        f"{task_prompt}\n"
        f"【近期已推送新闻标题（严禁重复报道同一事件）】：\n{recent_list_text}\n\n"
        f"【待审候选新闻池（JSON）】：\n{json.dumps(cand_payload, ensure_ascii=False, indent=2)}"
    )

    for provider_type, api_url, api_key, model_name in endpoints:
        try:
            if provider_type == "gemini_native":
                content = _call_gemini_native(api_key, system_prompt, user_prompt, model=model_name)
                if not content:
                    continue
            else:
                req_body: Dict = {
                    "model": model_name,
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt},
                    ],
                }
                is_reasoner = "reasoner" in model_name.lower() or model_name.lower().startswith(("o1", "o3", "o4"))
                if not is_reasoner:
                    req_body["temperature"] = 0.2
                    req_body["response_format"] = {"type": "json_object"}
                resp = requests.post(
                    api_url,
                    headers={
                        "Authorization": f"Bearer {api_key}",
                        "Content-Type": "application/json",
                    },
                    json=req_body,
                    timeout=120 if is_reasoner else 50,
                )
                if resp.status_code != 200:
                    logger.warning("LLM 接口 [%s] 返回 HTTP %d，尝试下一备选。", model_name, resp.status_code)
                    continue
                content = resp.json()["choices"][0]["message"]["content"]

            content_clean = re.sub(r"^```(?:json)?\s*|\s*```$", "", (content or "").strip(), flags=re.I)
            m_obj = re.search(r"\{[\s\S]*\}", content_clean)
            if not m_obj:
                logger.warning("LLM [%s] 未输出合法 JSON，尝试下一备选。", model_name)
                continue
            parsed = json.loads(m_obj.group(0))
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
                        event_cluster=extract_event_cluster_key(src_item.title, src_item.summary_raw, src_item.url),
                    )
                )
                if len(enriched) >= limit:
                    break

            logger.info("LLM [%s] 完成精选并生成 %d 条深度内参（mode=%s）。", model_name, len(enriched), mode)
            return enriched
        except Exception as exc:
            logger.warning("LLM [%s] 调用异常 (%s)，尝试备选方案。", model_name, type(exc).__name__)

    if mode == "breaking":
        logger.warning("所有突发审核 LLM 均不可用，安全静默跳过，绝不盲推兜底快讯。")
        return []
    return _fallback_enrich(candidates, min(limit, 5))
