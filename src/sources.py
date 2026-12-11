from __future__ import annotations

import calendar
import html
import logging
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Iterable, List, Optional, Tuple
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import feedparser
import requests
from bs4 import BeautifulSoup

logger = logging.getLogger("news_bot.sources")

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

TRACKING_QUERY_PREFIXES = ("utm_", "spm", "fbclid", "gclid", "mc_", "mkt_", "at_")
TRACKING_QUERY_KEYS = {"ref", "ref_src", "source", "from", "oc", "ved", "usg", "tlnk"}

PRERELEASE_TAG_RE = re.compile(
    r"(?:[-._]|^)(alpha|beta|rc\d*|nightly|canary|preview|dev\d*)(?:[-._\d]|$)",
    re.I,
)

# 进程级 DeepSeek GitHub 新仓库轮询缓存（避免未认证时频繁消耗 GitHub REST API 配额）
_DEEPSEEK_ORG_CACHE: Tuple[float, List["NewsItem"]] = (0.0, [])
_DEEPSEEK_ORG_TTL_SEC = 900.0  # 15 分钟


@dataclass(frozen=True)
class FeedConfig:
    name: str
    url: str
    category: str  # ai_core | ai_coding | ai_status | ai_general | hardware | world
    weight: int
    is_official: bool = False
    daily_only: bool = False


@dataclass
class NewsItem:
    title: str
    url: str
    canonical_url: str
    source_name: str
    category: str
    published_at: datetime
    summary_raw: str
    base_weight: int
    is_official: bool = False
    points: int = 0
    comments: int = 0
    article_text: str = ""
    fetch_status: str = "not_fetched"
    from_google_news: bool = False
    daily_only: bool = False
    is_prerelease: bool = False


FEEDS: List[FeedConfig] = [
    # 1. Tier-S 顶级 AI 实验室与编程工具官方一手源
    FeedConfig(
        name="OpenAI Official",
        url="https://openai.com/news/rss.xml",
        category="ai_core",
        weight=98,
        is_official=True,
    ),
    FeedConfig(
        name="OpenAI Status",
        url="https://status.openai.com/history.rss",
        category="ai_status",
        weight=95,
        is_official=True,
    ),
    FeedConfig(
        name="Anthropic Status",
        url="https://status.anthropic.com/history.rss",
        category="ai_status",
        weight=95,
        is_official=True,
    ),
    FeedConfig(
        name="Anthropic Official",
        url="https://news.google.com/rss/search?q=site:anthropic.com+when:2d&hl=en-US&gl=US&ceid=US:en",
        category="ai_core",
        weight=97,
        is_official=True,
    ),
    FeedConfig(
        name="Google AI Blog",
        url="https://blog.google/technology/ai/rss/",
        category="ai_core",
        weight=95,
        is_official=True,
    ),
    FeedConfig(
        name="OpenAI Codex Releases",
        url="https://github.com/openai/codex/releases.atom",
        category="ai_coding",
        weight=96,
        is_official=True,
    ),
    FeedConfig(
        name="Claude Code Releases",
        url="https://github.com/anthropics/claude-code/releases.atom",
        category="ai_coding",
        weight=95,
        is_official=True,
    ),
    FeedConfig(
        name="Gemini CLI Releases",
        url="https://github.com/google-gemini/gemini-cli/releases.atom",
        category="ai_coding",
        weight=94,
        is_official=True,
    ),
    FeedConfig(
        name="Zed Editor Releases",
        url="https://github.com/zed-industries/zed/releases.atom",
        category="ai_coding",
        weight=86,
        is_official=True,
        daily_only=True,
    ),
    FeedConfig(
        name="DeepSeek V3 Releases",
        url="https://github.com/deepseek-ai/DeepSeek-V3/releases.atom",
        category="ai_core",
        weight=97,
        is_official=True,
    ),
    FeedConfig(
        name="HuggingFace Blog",
        url="https://huggingface.co/blog/feed.xml",
        category="ai_core",
        weight=88,
        is_official=True,
        daily_only=True,
    ),
    # 2. Google News 专项聚合（后端将强制执行 Tier-S/A 顶级权威媒体白名单，彻底封杀野鸡站与搬运站）
    FeedConfig(
        name="Google News (OpenAI/Anthropic/Codex)",
        url="https://news.google.com/rss/search?q=(%22OpenAI%22+OR+%22Anthropic%22+OR+%22ChatGPT%22+OR+%22OpenAI+Codex%22+OR+%22Claude+Code%22+OR+%22Cursor+AI%22)+when:1d&hl=en-US&gl=US&ceid=US:en",
        category="ai_core",
        weight=88,
    ),
    FeedConfig(
        name="Google News (Gemini/AI Coding)",
        url="https://news.google.com/rss/search?q=(%22Google+Gemini%22+OR+%22Gemini+API%22+OR+%22Antigravity%22+OR+%22Windsurf%22+OR+%22GitHub+Copilot%22)+when:1d&hl=en-US&gl=US&ceid=US:en",
        category="ai_coding",
        weight=88,
    ),
    FeedConfig(
        name="Google News (DeepSeek/国产前沿模型)",
        url="https://news.google.com/rss/search?q=(%22DeepSeek%22+OR+%22Qwen%22+OR+%22Kimi%22+OR+%22MiniMax%22)+when:1d&hl=en-US&gl=US&ceid=US:en",
        category="ai_core",
        weight=90,
    ),
    FeedConfig(
        name="Google News CN (AI 突发与配额监测)",
        url="https://news.google.com/rss/search?q=(Codex+OR+Gemini+OR+DeepSeek+OR+ChatGPT+OR+Claude+OR+Qwen)+(重置+OR+额度+OR+配额+OR+发布+OR+开源+OR+宕机+OR+恢复)+when:1d&hl=zh-CN&gl=CN&ceid=CN:zh-Hans",
        category="ai_coding",
        weight=88,
    ),
    # 3. 顶流 AI / 深度工程媒体（英文 + 精选中文硬核源）
    FeedConfig(
        name="TechCrunch AI",
        url="https://techcrunch.com/category/artificial-intelligence/feed/",
        category="ai_general",
        weight=85,
    ),
    FeedConfig(
        name="The Verge AI",
        url="https://www.theverge.com/rss/ai-artificial-intelligence/index.xml",
        category="ai_general",
        weight=85,
    ),
    FeedConfig(
        name="MIT Tech Review AI",
        url="https://www.technologyreview.com/topic/artificial-intelligence/feed",
        category="ai_general",
        weight=88,
        daily_only=True,
    ),
    FeedConfig(
        name="SemiAnalysis",
        url="https://semianalysis.com/feed/",
        category="hardware",
        weight=90,
        daily_only=True,
    ),
    FeedConfig(
        name="Simon Willison",
        url="https://simonwillison.net/atom/everything/",
        category="ai_coding",
        weight=86,
        daily_only=True,
    ),
    FeedConfig(
        name="量子位 QbitAI",
        url="https://www.qbitai.com/feed",
        category="ai_general",
        weight=84,
    ),
    FeedConfig(
        name="少数派 Sspai",
        url="https://sspai.com/feed",
        category="hardware",
        weight=78,
        daily_only=True,
    ),
    # 4. 硬核电脑硬件、芯片架构与算力基础设施
    FeedConfig(
        name="Tom's Hardware",
        url="https://www.tomshardware.com/feeds/all",
        category="hardware",
        weight=85,
    ),
    FeedConfig(
        name="TechPowerUp",
        url="https://www.techpowerup.com/rss/news",
        category="hardware",
        weight=85,
    ),
    FeedConfig(
        name="Chips and Cheese",
        url="https://chipsandcheese.com/feed/",
        category="hardware",
        weight=88,
        daily_only=True,
    ),
    FeedConfig(
        name="ServeTheHome",
        url="https://www.servethehome.com/feed/",
        category="hardware",
        weight=84,
        daily_only=True,
    ),
    FeedConfig(
        name="Ars Technica",
        url="https://feeds.arstechnica.com/arstechnica/index",
        category="hardware",
        weight=83,
    ),
    FeedConfig(
        name="Phoronix Hardware",
        url="https://www.phoronix.com/rss.php",
        category="hardware",
        weight=76,
        daily_only=True,
    ),
    # 5. 全球顶级头版要闻
    FeedConfig(
        name="BBC World",
        url="https://feeds.bbci.co.uk/news/world/rss.xml",
        category="world",
        weight=82,
    ),
    FeedConfig(
        name="NYT World",
        url="https://rss.nytimes.com/services/xml/rss/nyt/World.xml",
        category="world",
        weight=82,
    ),
    FeedConfig(
        name="Reuters World",
        url="https://news.google.com/rss/search?q=site:reuters.com+when:1d&hl=en-US&gl=US&ceid=US:en",
        category="world",
        weight=86,
    ),
    FeedConfig(
        name="AP Top News",
        url="https://news.google.com/rss/search?q=site:apnews.com+when:1d&hl=en-US&gl=US&ceid=US:en",
        category="world",
        weight=84,
    ),
]


def normalize_url(raw_url: str) -> str:
    """剥离常见追踪参数并统一 URL 格式，用于精确去重。"""
    if not raw_url:
        return ""
    raw_url = raw_url.strip()
    try:
        parsed = urlparse(raw_url)
        if not parsed.scheme or not parsed.netloc:
            return raw_url
        clean_query = []
        for k, v in parse_qsl(parsed.query, keep_blank_values=False):
            kl = k.lower()
            if kl in TRACKING_QUERY_KEYS or any(kl.startswith(p) for p in TRACKING_QUERY_PREFIXES):
                continue
            clean_query.append((k, v))
        clean_query.sort()
        path = re.sub(r"/{2,}", "/", parsed.path)
        if path != "/" and path.endswith("/"):
            path = path.rstrip("/")
        return urlunparse(
            (
                parsed.scheme.lower(),
                parsed.netloc.lower(),
                path,
                "",
                urlencode(clean_query, doseq=True),
                "",
            )
        )
    except Exception:
        return raw_url


def clean_html_text(raw: str, max_len: int = 800) -> str:
    """去除 HTML 标签与多余空白，提取纯文本摘要。"""
    if not raw:
        return ""
    try:
        text = BeautifulSoup(raw, "html.parser").get_text(" ", strip=True)
    except Exception:
        text = re.sub(r"<[^>]+>", " ", raw)
    text = html.unescape(text)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > max_len:
        return text[: max_len - 1].rstrip() + "…"
    return text


def parse_entry_datetime(entry: dict) -> Optional[datetime]:
    """严格将 RSS/Atom 时间解析为 UTC aware datetime，无法核实时间则返回 None。"""
    for key in ("published_parsed", "updated_parsed", "created_parsed"):
        st = entry.get(key)
        if st:
            try:
                ts = calendar.timegm(st)
                return datetime.fromtimestamp(ts, tz=timezone.utc)
            except Exception:
                continue

    for key in ("published", "updated", "created"):
        val = entry.get(key)
        if not val or not isinstance(val, str):
            continue
        val_str = val.strip()
        try:
            dt = parsedate_to_datetime(val_str)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        except Exception:
            pass
        try:
            iso = val_str.replace("Z", "+00:00")
            dt = datetime.fromisoformat(iso)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        except Exception:
            continue
    return None


def _fetch_single_rss(cfg: FeedConfig, timeout: int = 12) -> List[NewsItem]:
    items: List[NewsItem] = []
    try:
        resp = requests.get(
            cfg.url,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml, */*",
            },
            timeout=timeout,
        )
        resp.raise_for_status()
        feed = feedparser.parse(resp.content)
        is_gnews = "news.google.com" in cfg.url
        is_github_rel = "releases.atom" in cfg.url

        for entry in feed.entries[:25]:
            title = clean_html_text(entry.get("title", ""), max_len=220)
            link = (entry.get("link") or "").strip()
            if not title or not link:
                continue
            pub_dt = parse_entry_datetime(entry)
            if pub_dt is None:
                continue

            source_label = cfg.name
            src_meta = entry.get("source")
            if isinstance(src_meta, dict) and src_meta.get("title"):
                origin_media = clean_html_text(src_meta["title"], max_len=60)
                if origin_media:
                    # 站点限定官方源保留自身官方标识，普通聚合源还原真实原始媒体名
                    if not cfg.is_official:
                        source_label = origin_media
                    suffix = f" - {origin_media}"
                    if title.endswith(suffix):
                        title = title[: -len(suffix)].strip()

            raw_desc = ""
            if entry.get("content") and isinstance(entry["content"], list):
                raw_desc = entry["content"][0].get("value", "")
            elif entry.get("summary"):
                raw_desc = entry["summary"]

            summary = clean_html_text(raw_desc, max_len=900 if is_github_rel else 600)
            if summary == title:
                summary = ""

            is_pre = bool(is_github_rel and PRERELEASE_TAG_RE.search(title))
            weight = cfg.weight
            if is_pre:
                # 预发布版本直接标灰，后续突发和早报均直接屏蔽
                weight = max(20, weight - 60)

            items.append(
                NewsItem(
                    title=title,
                    url=link,
                    canonical_url=normalize_url(link),
                    source_name=source_label,
                    category=cfg.category,
                    published_at=pub_dt,
                    summary_raw=summary,
                    base_weight=weight,
                    is_official=cfg.is_official,
                    from_google_news=is_gnews,
                    daily_only=cfg.daily_only,
                    is_prerelease=is_pre,
                )
            )
    except Exception as exc:
        logger.warning("RSS 源抓取跳过 [%s]: %s", cfg.name, type(exc).__name__)
    return items


def _fetch_deepseek_org_repos(timeout: int = 8) -> List[NewsItem]:
    """监测 deepseek-ai GitHub 组织新发布仓库（15 分钟进程缓存，避免触发未认证 API 限流）。"""
    global _DEEPSEEK_ORG_CACHE
    now_mono = time.monotonic()
    cached_ts, cached_items = _DEEPSEEK_ORG_CACHE
    if cached_ts > 0 and (now_mono - cached_ts) < _DEEPSEEK_ORG_TTL_SEC:
        return list(cached_items)

    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/vnd.github+json",
    }
    gh_token = (os.environ.get("GITHUB_TOKEN") or os.environ.get("MODELS_TOKEN") or "").strip()
    if gh_token:
        headers["Authorization"] = f"Bearer {gh_token}"

    items: List[NewsItem] = []
    try:
        resp = requests.get(
            "https://api.github.com/orgs/deepseek-ai/repos?sort=created&direction=desc&per_page=6",
            headers=headers,
            timeout=timeout,
        )
        if resp.status_code != 200:
            return []
        for repo in resp.json():
            if not isinstance(repo, dict):
                continue
            name = (repo.get("name") or "").strip()
            html_url = (repo.get("html_url") or "").strip()
            created_str = (repo.get("created_at") or "").strip()
            desc = (repo.get("description") or "").strip()
            if not name or not html_url or not created_str:
                continue
            try:
                pub_dt = datetime.fromisoformat(created_str.replace("Z", "+00:00")).astimezone(timezone.utc)
            except Exception:
                continue
            items.append(
                NewsItem(
                    title=f"DeepSeek releases new open-source repo: {name}",
                    url=html_url,
                    canonical_url=normalize_url(html_url),
                    source_name="DeepSeek GitHub",
                    category="ai_core",
                    published_at=pub_dt,
                    summary_raw=desc or f"DeepSeek 官方在 GitHub 开源全新仓库 {name}。",
                    base_weight=99,
                    is_official=True,
                    points=int(repo.get("stargazers_count") or 0),
                )
            )
        _DEEPSEEK_ORG_CACHE = (now_mono, items)
    except Exception as exc:
        logger.debug("DeepSeek GitHub 组织检测跳过: %s", type(exc).__name__)
    return items


def _fetch_hacker_news(hours_lookback: int = 30, timeout: int = 8) -> List[NewsItem]:
    """通过 Hacker News FrontPage + 关键词 Algolia API 获取高赞科技要闻，超时时自动切换 hnrss 兜底。"""
    now_ts = int(datetime.now(timezone.utc).timestamp())
    breaking_since_ts = now_ts - min(hours_lookback, 6) * 3600
    items: List[NewsItem] = []
    seen_ids = set()

    queries = [
        # Frontpage 稳定快速，无复杂 numericFilters 超时问题
        ("https://hn.algolia.com/api/v1/search?tags=front_page&hitsPerPage=25", "ai_general", 85),
        # 近 6 小时高热 AI 编程 / 模型讨论帖（提高赞数门槛至 >= 35）
        (
            f"https://hn.algolia.com/api/v1/search_by_date?query=codex%20OR%20gemini%20OR%20openai%20OR%20deepseek%20OR%20claude&tags=story&numericFilters=created_at_i>{breaking_since_ts},points>=35&hitsPerPage=15",
            "ai_coding",
            88,
        ),
    ]

    algolia_ok = False
    for api_url, cat, base_w in queries:
        try:
            resp = requests.get(api_url, headers={"User-Agent": USER_AGENT}, timeout=timeout)
            resp.raise_for_status()
            algolia_ok = True
            hits = resp.json().get("hits", [])
            for h in hits:
                oid = str(h.get("objectID") or "")
                if not oid or oid in seen_ids:
                    continue
                seen_ids.add(oid)
                pts = int(h.get("points") or 0)
                if pts < 35:
                    continue
                title = clean_html_text(h.get("title") or "", max_len=220)
                created_i = h.get("created_at_i")
                if not title or not created_i:
                    continue
                pub_dt = datetime.fromtimestamp(int(created_i), tz=timezone.utc)
                hn_link = f"https://news.ycombinator.com/item?id={oid}"
                target_url = (h.get("url") or "").strip() or hn_link
                cmts = int(h.get("num_comments") or 0)
                summary = clean_html_text(h.get("story_text") or "", max_len=420)
                meta_note = f"Hacker News 热度 {pts} 分 / {cmts} 评论。"
                summary = f"{meta_note} {summary}".strip()

                items.append(
                    NewsItem(
                        title=title,
                        url=target_url,
                        canonical_url=normalize_url(target_url),
                        source_name="Hacker News",
                        category=cat,
                        published_at=pub_dt,
                        summary_raw=summary,
                        base_weight=min(94, base_w + min(8, pts // 60)),
                        is_official=False,
                        points=pts,
                        comments=cmts,
                    )
                )
        except Exception as exc:
            logger.warning("Hacker News Algolia 抓取跳过: %s", type(exc).__name__)

    if not algolia_ok:
        try:
            resp = requests.get(
                "https://hnrss.org/frontpage?points=120",
                headers={"User-Agent": USER_AGENT},
                timeout=timeout,
            )
            resp.raise_for_status()
            feed = feedparser.parse(resp.content)
            for entry in feed.entries[:20]:
                title = clean_html_text(entry.get("title", ""), max_len=220)
                link = (entry.get("link") or "").strip()
                pub_dt = parse_entry_datetime(entry)
                if not title or not link or pub_dt is None:
                    continue
                items.append(
                    NewsItem(
                        title=title,
                        url=link,
                        canonical_url=normalize_url(link),
                        source_name="Hacker News",
                        category="ai_general",
                        published_at=pub_dt,
                        summary_raw=clean_html_text(entry.get("summary", ""), max_len=360),
                        base_weight=86,
                        is_official=False,
                        points=130,
                    )
                )
        except Exception as exc:
            logger.warning("Hacker News 备用 hnrss 抓取跳过: %s", type(exc).__name__)

    return items


def _fetch_reddit_watch(timeout: int = 8) -> List[NewsItem]:
    """监测 Reddit 核心 AI 社区（仅高共鸣热帖，防个人求助水帖污染）。"""
    subreddits = [
        ("codex", "ai_coding", 86),
        ("OpenAI", "ai_core", 85),
        ("ClaudeAI", "ai_coding", 85),
        ("Bard", "ai_coding", 85),
        ("LocalLLaMA", "ai_core", 84),
    ]
    items: List[NewsItem] = []
    for sub, cat, weight in subreddits:
        url = f"https://www.reddit.com/r/{sub}/hot.json?limit=15"
        try:
            resp = requests.get(
                url,
                headers={"User-Agent": "windows:wecom-news-briefing:v2.0 (by /u/techbriefbot)"},
                timeout=timeout,
            )
            if resp.status_code != 200:
                continue
            children = resp.json().get("data", {}).get("children", [])
            for child in children:
                d = child.get("data", {})
                if d.get("stickied"):
                    continue
                score = int(d.get("score") or 0)
                cmts = int(d.get("num_comments") or 0)
                # 提高社区共鸣门槛，过滤零星发帖和未证实牢骚
                if score < 50 and cmts < 35:
                    continue
                title = clean_html_text(d.get("title") or "", max_len=220)
                created_utc = d.get("created_utc")
                permalink = d.get("permalink") or ""
                if not title or not created_utc or not permalink:
                    continue
                pub_dt = datetime.fromtimestamp(float(created_utc), tz=timezone.utc)
                full_link = f"https://www.reddit.com{permalink}"
                selftext = clean_html_text(d.get("selftext") or "", max_len=480)
                items.append(
                    NewsItem(
                        title=title,
                        url=full_link,
                        canonical_url=normalize_url(full_link),
                        source_name=f"Reddit r/{sub}",
                        category=cat,
                        published_at=pub_dt,
                        summary_raw=f"[社区热议 {score} 赞 / {cmts} 评] {selftext}".strip(),
                        base_weight=weight,
                        is_official=False,
                        points=score,
                        comments=cmts,
                    )
                )
        except Exception:
            continue
    return items


def fetch_all_news(hours_lookback: int = 30) -> List[NewsItem]:
    """并发拉取所有权威 RSS、GitHub Releases、DeepSeek 仓库、HN 与高热社区源，严格校验时效。"""
    all_items: List[NewsItem] = []
    now_utc = datetime.now(timezone.utc)
    cutoff_utc = now_utc - timedelta(hours=hours_lookback)
    future_skew = now_utc + timedelta(minutes=20)

    with ThreadPoolExecutor(max_workers=12) as pool:
        futures = [pool.submit(_fetch_single_rss, cfg) for cfg in FEEDS]
        futures.append(pool.submit(_fetch_hacker_news, hours_lookback))
        futures.append(pool.submit(_fetch_reddit_watch))
        futures.append(pool.submit(_fetch_deepseek_org_repos))
        for fut in as_completed(futures):
            try:
                all_items.extend(fut.result())
            except Exception as exc:
                logger.warning("采集任务异常跳过: %s", type(exc).__name__)

    fresh_items: List[NewsItem] = []
    for it in all_items:
        if cutoff_utc <= it.published_at <= future_skew:
            fresh_items.append(it)

    logger.info(
        "多源并发采集完成：原始 %d 条，时效核验通过（近 %dh）%d 条",
        len(all_items),
        hours_lookback,
        len(fresh_items),
    )
    return fresh_items
