from __future__ import annotations

import logging
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Sequence, Tuple
from urllib.parse import urlparse

import requests
from bs4 import BeautifulSoup

from src.sources import NewsItem, USER_AGENT, normalize_url

logger = logging.getLogger("news_bot.article_fetcher")

try:
    import trafilatura
except Exception:
    trafilatura = None  # type: ignore[assignment]

try:
    from googlenewsdecoder import gnewsdecoder
except Exception:
    gnewsdecoder = None  # type: ignore[assignment]

BINARY_EXTENSIONS = (".pdf", ".zip", ".tar", ".gz", ".png", ".jpg", ".jpeg", ".mp4", ".mp3", ".exe", ".dmg")
PAYWALL_HINTS = (
    "subscribe to continue reading",
    "already a subscriber",
    "sign in to read",
    "enable javascript and cookies to continue",
    "access to this page has been denied",
    "please verify you are a human",
    "why did this happen?",
)


def resolve_real_url(url: str) -> str:
    """将 Google News 中转链接还原为原始媒体直连 URL。"""
    if not url:
        return ""
    if "news.google.com/rss/articles/" in url or "news.google.com/articles/" in url:
        if gnewsdecoder is not None:
            try:
                res = gnewsdecoder(url, interval=0.15)
                if isinstance(res, dict) and res.get("status") and res.get("decoded_url"):
                    return str(res["decoded_url"]).strip()
                if isinstance(res, dict) and res.get("success") and res.get("decoded_url"):
                    return str(res["decoded_url"]).strip()
            except Exception as exc:
                logger.debug("Google News URL 解码失败: %s", type(exc).__name__)
    return url


def _extract_with_bs4(html_text: str) -> str:
    soup = BeautifulSoup(html_text, "html.parser")
    for tag in soup(["script", "style", "nav", "footer", "header", "aside", "noscript", "svg", "form"]):
        tag.decompose()

    container = soup.find("article") or soup.find("main") or soup.body
    paragraphs = []
    if container is not None:
        for p in container.find_all(["p", "li"]):
            txt = re.sub(r"\s+", " ", p.get_text(" ", strip=True)).strip()
            if len(txt) >= 35:
                paragraphs.append(txt)
            if sum(len(x) for x in paragraphs) >= 2800:
                break

    if paragraphs:
        return "\n".join(paragraphs)

    for attr_name, attr_val in (("property", "og:description"), ("name", "description")):
        meta = soup.find("meta", attrs={attr_name: attr_val})
        if meta and meta.get("content"):
            return re.sub(r"\s+", " ", str(meta["content"])).strip()
    return ""


def fetch_article_text(url: str, timeout: int = 10, max_chars: int = 2400) -> Tuple[str, str]:
    """
    下载并提取目标新闻网页的正文纯文本。
    返回 (article_text, fetch_status)，其中 fetch_status 为:
    - 'fulltext': 成功提取 >= 180 字真实正文
    - 'paywall_or_short': 遇到付费墙、反爬或仅含极短摘要（需联网交叉核实）
    - 'binary_or_skipped': PDF/音视频等非 HTML 资源
    """
    if not url:
        return "", "paywall_or_short"

    parsed = urlparse(url)
    if parsed.path.lower().endswith(BINARY_EXTENSIONS):
        return "", "binary_or_skipped"

    try:
        resp = requests.get(
            url,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "zh-CN,zh;q=0.9,en-US;q=0.8,en;q=0.7",
            },
            timeout=timeout,
            allow_redirects=True,
        )
        if resp.status_code >= 400:
            return "", "paywall_or_short"

        ctype = (resp.headers.get("Content-Type") or "").lower()
        if "html" not in ctype and "xml" not in ctype and "text" not in ctype:
            return "", "binary_or_skipped"

        html_text = resp.text[:1_200_000]
        extracted = ""
        if trafilatura is not None:
            try:
                extracted = trafilatura.extract(
                    html_text,
                    include_comments=False,
                    include_tables=False,
                    favor_precision=True,
                ) or ""
            except Exception:
                extracted = ""

        if len(extracted.strip()) < 160:
            fallback = _extract_with_bs4(html_text)
            if len(fallback) > len(extracted):
                extracted = fallback

        cleaned = re.sub(r"\n{3,}", "\n\n", extracted.strip())
        lower_sample = cleaned[:500].lower()
        if any(hint in lower_sample for hint in PAYWALL_HINTS):
            return "", "paywall_or_short"

        if len(cleaned) > max_chars:
            cleaned = cleaned[: max_chars - 1].rstrip() + "…"

        if len(cleaned) >= 180:
            return cleaned, "fulltext"
        return cleaned, "paywall_or_short"
    except Exception:
        return "", "paywall_or_short"


def _process_single_candidate(item: NewsItem, max_chars: int) -> None:
    real_url = resolve_real_url(item.url)
    if real_url and real_url != item.url:
        item.url = real_url
        item.canonical_url = normalize_url(real_url)

    # GitHub Releases / OpenAI Status RSS 本身已带完整更新日志，避免重复抓 HTML 壳页
    if item.is_official and len(item.summary_raw) >= 240 and ("github.com/" in item.url or "status.openai.com" in item.url):
        item.article_text = item.summary_raw
        item.fetch_status = "fulltext"
        return

    text, status = fetch_article_text(item.url, timeout=10, max_chars=max_chars)
    if text:
        item.article_text = text
        item.fetch_status = status
    else:
        item.article_text = item.summary_raw
        item.fetch_status = status


def enrich_candidates_with_fulltext(
    candidates: Sequence[NewsItem],
    max_workers: int = 6,
    max_chars: int = 2200,
) -> None:
    """并发解码 Google News 真实链接并抽取网页全文正文，杜绝看标题脑补。"""
    if not candidates:
        return
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futs = [pool.submit(_process_single_candidate, c, max_chars) for c in candidates]
        for fut in as_completed(futs):
            try:
                fut.result()
            except Exception as exc:
                logger.debug("正文抽取跳过: %s", type(exc).__name__)

    full_cnt = sum(1 for c in candidates if c.fetch_status == "fulltext")
    logger.info("全文正文抽取完成：%d/%d 篇拿到真实正文，其余标注摘要/付费墙待交叉核实。", full_cnt, len(candidates))
