from __future__ import annotations

import calendar
import html
import logging
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Iterable, List, Optional
from urllib.parse import urlencode, urlparse, urlunparse, parse_qsl

import feedparser
import requests
from bs4 import BeautifulSoup

logger = logging.getLogger("news_bot.sources")

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "WeComTechBriefingBot/1.0 Safari/537.36"
)

TRACKING_QUERY_PREFIXES = ("utm_", "spm", "fbclid", "gclid", "mc_", "mkt_")
TRACKING_QUERY_KEYS = {"ref", "ref_src", "source", "from", "oc", "ved", "usg"}


@dataclass(frozen=True)
class FeedConfig:
    name: str
    url: str
    category: str  # ai_core | ai_coding | ai_status | ai_general | hardware | world
    weight: int
    is_official: bool = False
    breaking_only: bool = False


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


FEEDS: List[FeedConfig] = [
    # 1. OpenAI / ChatGPT / Codex / AI 编程工具核心一手源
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
        weight=94,
        is_official=True,
    ),
    FeedConfig(
        name="OpenAI Codex Releases",
        url="https://github.com/openai/codex/releases.atom",
        category="ai_coding",
        weight=97,
        is_official=True,
    ),
    FeedConfig(
        name="Gemini CLI Releases",
        url="https://github.com/google-gemini/gemini-cli/releases.atom",
        category="ai_coding",
        weight=95,
        is_official=True,
    ),
    FeedConfig(
        name="Claude Code Releases",
        url="https://github.com/anthropics/claude-code/releases.atom",
        category="ai_coding",
        weight=94,
        is_official=True,
    ),
    FeedConfig(
        name="Google AI Blog",
        url="https://blog.google/technology/ai/rss/",
        category="ai_core",
        weight=95,
        is_official=True,
    ),
    # 2. Google News 实时专项聚合（覆盖 Codex/Gemini 重置、DeepSeek、AI 编程工具）
    FeedConfig(
        name="Google News (OpenAI/Codex)",
        url="https://news.google.com/rss/search?q=(%22OpenAI%22+OR+%22ChatGPT%22+OR+%22OpenAI+Codex%22+OR+%22Codex+CLI%22)+when:1d&hl=en-US&gl=US&ceid=US:en",
        category="ai_core",
        weight=88,
    ),
    FeedConfig(
        name="Google News (Gemini/AI Coding)",
        url="https://news.google.com/rss/search?q=(%22Google+Gemini%22+OR+%22Gemini+API%22+OR+%22Claude+Code%22+OR+%22Cursor+AI%22+OR+%22Antigravity%22)+when:1d&hl=en-US&gl=US&ceid=US:en",
        category="ai_coding",
        weight=88,
    ),
    FeedConfig(
        name="Google News (DeepSeek)",
        url="https://news.google.com/rss/search?q=%22DeepSeek%22+when:1d&hl=en-US&gl=US&ceid=US:en",
        category="ai_core",
        weight=92,
    ),
    FeedConfig(
        name="Google News CN (AI 突发/重置监测)",
        url="https://news.google.com/rss/search?q=(Codex+OR+Gemini+OR+DeepSeek+OR+ChatGPT)+(重置+OR+额度+OR+配额+OR+发布+OR+更新+OR+恢复)+when:1d&hl=zh-CN&gl=CN&ceid=CN:zh-Hans",
        category="ai_coding",
        weight=90,
    ),
    # 3. 权威 AI 与科技媒体
    FeedConfig(
        name="TechCrunch AI",
        url="https://techcrunch.com/category/artificial-intelligence/feed/",
        category="ai_general",
        weight=84,
    ),
    FeedConfig(
        name="The Verge AI",
        url="https://www.theverge.com/rss/ai-artificial-intelligence/index.xml",
        category="ai_general",
        weight=84,
    ),
    # 4. 消费电子、电脑硬件及外设
    FeedConfig(
        name="Tom's Hardware",
        url="https://www.tomshardware.com/feeds/all",
        category="hardware",
        weight=85,
    ),
    FeedConfig(
        name="The Verge Tech",
        url="https://www.theverge.com/rss/tech/index.xml",
        category="hardware",
        weight=82,
    ),
    FeedConfig(
        name="Ars Technica",
        url="https://feeds.arstechnica.com/arstechnica/index",
        category="hardware",
        weight=82,
    ),
    FeedConfig(
        name="Phoronix Hardware",
        url="https://www.phoronix.com/rss.php",
        category="hardware",
        weight=78,
    ),
    # 5. 全球重大新闻
    FeedConfig(
        name="BBC World",
        url="https://feeds.bbci.co.uk/news/world/rss.xml",
        category="world",
        weight=80,
    ),
    FeedConfig(
        name="NYT World",
        url="https://rss.nytimes.com/services/xml/rss/nyt/World.xml",
        category="world",
        weight=80,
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
        path = parsed.path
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


def clean_html_text(raw: str, max_len: int = 520) -> str:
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
            headers={"User-Agent": USER_AGENT, "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml, */*"},
            timeout=timeout,
        )
        resp.raise_for_status()
        feed = feedparser.parse(resp.content)
        for entry in feed.entries[:25]:
            title = clean_html_text(entry.get("title", ""), max_len=200)
            link = (entry.get("link") or "").strip()
            if not title or not link:
                continue
            pub_dt = parse_entry_datetime(entry)
            if pub_dt is None:
                continue

            source_label = cfg.name
            # 提取 Google News 原始媒体名称（如 Reuters / The Verge）
            src_meta = entry.get("source")
            if isinstance(src_meta, dict) and src_meta.get("title"):
                origin_media = clean_html_text(src_meta["title"], max_len=50)
                if origin_media:
                    source_label = origin_media
                    # Google News 标题末尾常带 " - MediaName"，予以清理避免重复
                    suffix = f" - {origin_media}"
                    if title.endswith(suffix):
                        title = title[: -len(suffix)].strip()

            raw_desc = ""
            if entry.get("summary"):
                raw_desc = entry["summary"]
            elif entry.get("content") and isinstance(entry["content"], list):
                raw_desc = entry["content"][0].get("value", "")

            summary = clean_html_text(raw_desc, max_len=520)
            if summary == title:
                summary = ""

            weight = cfg.weight
            # GitHub Release 预发布版本降权，防止 alpha/nightly 刷屏
            if "releases.atom" in cfg.url and re.search(r"-(alpha|beta|rc|nightly|canary)\b", title, re.I):
                weight = max(40, weight - 45)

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
                    from_google_news=("news.google.com" in cfg.url),
                )
            )
    except Exception as exc:
        logger.warning("RSS 源抓取跳过 [%s]: %s", cfg.name, type(exc).__name__)
    return items


def _fetch_hacker_news(hours_lookback: int = 30, timeout: int = 10) -> List[NewsItem]:
    """通过 Hacker News Algolia API 获取高赞科技要闻与 AI 实时突发信号。"""
    now_ts = int(datetime.now(timezone.utc).timestamp())
    since_ts = now_ts - hours_lookback * 3600
    breaking_since_ts = now_ts - 4 * 3600
    items: List[NewsItem] = []

    queries = [
        # 全站过去 N 小时高分科技热帖
        (
            f"https://hn.algolia.com/api/v1/search_by_date?tags=story&numericFilters=created_at_i>{since_ts},points>=65&hitsPerPage=25",
            "ai_general",
            85,
        ),
        # 近 4 小时针对 Codex / Gemini / OpenAI / DeepSeek 的敏锐升温帖
        (
            f"https://hn.algolia.com/api/v1/search_by_date?query=codex%20OR%20gemini%20OR%20openai%20OR%20deepseek&tags=story&numericFilters=created_at_i>{breaking_since_ts},points>=12&hitsPerPage=20",
            "ai_coding",
            89,
        ),
    ]

    seen_ids = set()
    for api_url, cat, base_w in queries:
        try:
            resp = requests.get(api_url, headers={"User-Agent": USER_AGENT}, timeout=timeout)
            resp.raise_for_status()
            hits = resp.json().get("hits", [])
            for h in hits:
                oid = str(h.get("objectID") or "")
                if not oid or oid in seen_ids:
                    continue
                seen_ids.add(oid)
                title = clean_html_text(h.get("title") or "", max_len=200)
                created_i = h.get("created_at_i")
                if not title or not created_i:
                    continue
                pub_dt = datetime.fromtimestamp(int(created_i), tz=timezone.utc)
                hn_link = f"https://news.ycombinator.com/item?id={oid}"
                target_url = (h.get("url") or "").strip() or hn_link
                pts = int(h.get("points") or 0)
                cmts = int(h.get("num_comments") or 0)
                summary = clean_html_text(h.get("story_text") or "", max_len=360)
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
                        base_weight=min(96, base_w + min(10, pts // 40)),
                        is_official=False,
                        points=pts,
                        comments=cmts,
                    )
                )
        except Exception as exc:
            logger.warning("Hacker News API 抓取跳过: %s", type(exc).__name__)
    return items


def _fetch_reddit_watch(timeout: int = 8) -> List[NewsItem]:
    """监测 Reddit 核心 AI 社区（如 Codex / Gemini 突发配额重置或故障实锤），遇限流优雅静默跳过。"""
    subreddits = [
        ("codex", "ai_coding", 88),
        ("OpenAI", "ai_core", 86),
        ("Bard", "ai_coding", 86),  # Reddit 主力 Google Gemini 社区
    ]
    items: List[NewsItem] = []
    for sub, cat, weight in subreddits:
        url = f"https://www.reddit.com/r/{sub}/new.json?limit=15"
        try:
            resp = requests.get(
                url,
                headers={"User-Agent": "windows:wecom-news-briefing:v1.0 (by /u/techbriefbot)"},
                timeout=timeout,
            )
            if resp.status_code != 200:
                continue
            children = resp.json().get("data", {}).get("children", [])
            for child in children:
                d = child.get("data", {})
                score = int(d.get("score") or 0)
                cmts = int(d.get("num_comments") or 0)
                # 仅采纳短时间内已有显著社区共鸣的热帖，过滤个人零赞求助水帖
                if score < 18 and cmts < 12:
                    continue
                title = clean_html_text(d.get("title") or "", max_len=200)
                created_utc = d.get("created_utc")
                permalink = d.get("permalink") or ""
                if not title or not created_utc or not permalink:
                    continue
                pub_dt = datetime.fromtimestamp(float(created_utc), tz=timezone.utc)
                full_link = f"https://www.reddit.com{permalink}"
                selftext = clean_html_text(d.get("selftext") or "", max_len=360)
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
    """并发拉取所有 RSS、GitHub Releases、HN 与社区突发源，过滤无效时间戳。"""
    all_items: List[NewsItem] = []
    now_utc = datetime.now(timezone.utc)
    max_future = now_utc + timedelta(minutes=20)
    min_past = now_utc - timedelta(hours=hours_lookback)

    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = [pool.submit(_fetch_single_rss, cfg) for cfg in FEEDS]
        futures.append(pool.submit(_fetch_hacker_news, hours_lookback))
        futures.append(pool.submit(_fetch_reddit_watch))

        for fut in as_completed(futures):
            try:
                batch = fut.result()
                all_items.extend(batch)
            except Exception as exc:
                logger.warning("采集任务异常: %s", type(exc).__name__)

    valid_items: List[NewsItem] = []
    for it in all_items:
        if it.published_at > max_future:
            continue
        if it.published_at < min_past:
            continue
        valid_items.append(it)

    logger.info("多源并发采集完成：原始 %d 条，时效核验通过（近 %dh）%d 条", len(all_items), hours_lookback, len(valid_items))
    return valid_items
