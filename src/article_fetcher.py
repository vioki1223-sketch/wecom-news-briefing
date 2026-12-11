from __future__ import annotations

import logging
import os
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Optional, Sequence, Tuple
from urllib.parse import urlparse

import requests
from bs4 import BeautifulSoup

from src.sources import NewsItem, PRERELEASE_TAG_RE, USER_AGENT, normalize_url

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
    "sign in to github",
    "log in to view",
    "register to continue",
    "enable javascript and cookies to continue",
    "access to this page has been denied",
    "please verify you are a human",
    "why did this happen?",
    "just a moment...",
)

GITHUB_RELEASE_TAG_RE = re.compile(
    r"^https?://github\.com/([^/]+)/([^/]+)/releases/tag/([^/?#]+)",
    re.I,
)
GITHUB_REPO_ROOT_RE = re.compile(
    r"^https?://github\.com/([^/]+)/([^/?#]+)/?$",
    re.I,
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


def _github_headers() -> dict:
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/vnd.github+json",
    }
    gh_token = (os.environ.get("GITHUB_TOKEN") or os.environ.get("MODELS_TOKEN") or "").strip()
    if gh_token:
        headers["Authorization"] = f"Bearer {gh_token}"
    return headers


def _fetch_github_release_via_api(url: str, max_chars: int = 3200) -> Optional[Tuple[str, str, bool]]:
    """
    通过 GitHub REST API 直接获取完整 Markdown Release Notes 与 prerelease 标记，
    彻底根治抓 GitHub HTML 页撞登录墙的顽疾。
    返回 (article_text, fetch_status, is_prerelease) 或 None（非 Release URL）。
    """
    m = GITHUB_RELEASE_TAG_RE.match(url.strip())
    if not m:
        return None
    owner, repo, tag = m.group(1), m.group(2), m.group(3)
    api_url = f"https://api.github.com/repos/{owner}/{repo}/releases/tags/{tag}"
    try:
        resp = requests.get(api_url, headers=_github_headers(), timeout=10)
        if resp.status_code != 200:
            logger.debug("GitHub Release API 返回 HTTP %d (%s/%s@%s)", resp.status_code, owner, repo, tag)
            return "", "paywall_or_short", bool(PRERELEASE_TAG_RE.search(tag))
        data = resp.json()
        is_pre = bool(data.get("prerelease")) or bool(PRERELEASE_TAG_RE.search(tag))
        if is_pre:
            return "", "prerelease_skipped", True
        rel_name = str(data.get("name") or tag).strip()
        body = str(data.get("body") or "").strip()
        if len(body) < 60:
            return body, "paywall_or_short", False
        text = f"GitHub Release {owner}/{repo} {rel_name} (tag: {tag})\n\n{body}"
        if len(text) > max_chars:
            text = text[: max_chars - 1].rstrip() + "…"
        return text, "fulltext", False
    except Exception as exc:
        logger.debug("GitHub Release API 异常 (%s): %s", tag, type(exc).__name__)
        return "", "paywall_or_short", bool(PRERELEASE_TAG_RE.search(tag))


def _fetch_github_readme_via_api(url: str, max_chars: int = 3000) -> Optional[Tuple[str, str]]:
    """为 DeepSeek 等官方新开源仓库拉取 README 原文，避免 HTML 壳页缺信息。"""
    m = GITHUB_REPO_ROOT_RE.match(url.strip())
    if not m:
        return None
    owner, repo = m.group(1), m.group(2)
    api_url = f"https://api.github.com/repos/{owner}/{repo}/readme"
    headers = _github_headers()
    headers["Accept"] = "application/vnd.github.raw+json"
    try:
        resp = requests.get(api_url, headers=headers, timeout=10)
        if resp.status_code != 200:
            return None
        text = resp.text.strip()
        if len(text) >= 120:
            if len(text) > max_chars:
                text = text[: max_chars - 1].rstrip() + "…"
            return text, "fulltext"
    except Exception:
        return None
    return None


def _extract_with_bs4(html_text: str) -> str:
    soup = BeautifulSoup(html_text, "html.parser")
    for tag in soup(["script", "style", "nav", "footer", "header", "aside", "noscript", "svg", "form"]):
        tag.decompose()

    container = soup.find("article") or soup.find("main") or soup.body
    paragraphs = []
    if container is not None:
        for p in container.find_all(["p", "li"]):
            txt = re.sub(r"\s+", " ", p.get_text(" ", strip=True)).strip()
            if len(txt) >= 30:
                paragraphs.append(txt)
            if sum(len(x) for x in paragraphs) >= 3400:
                break

    if paragraphs:
        return "\n".join(paragraphs)

    for attr_name, attr_val in (("property", "og:description"), ("name", "description")):
        meta = soup.find("meta", attrs={attr_name: attr_val})
        if meta and meta.get("content"):
            return re.sub(r"\s+", " ", str(meta["content"])).strip()
    return ""


def fetch_article_text(url: str, timeout: int = 10, max_chars: int = 3000) -> Tuple[str, str]:
    """
    下载并提取目标新闻网页的正文纯文本。
    返回 (article_text, fetch_status)，其中 fetch_status 为:
    - 'fulltext': 成功提取 >= 180 字真实正文
    - 'paywall_or_short': 遇到付费墙、反爬或仅含极短摘要（需交叉核实或拦截）
    - 'prerelease_skipped': GitHub 预发布版本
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
        lower_sample = cleaned[:600].lower()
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

    # 1. GitHub Releases 统一优先走 REST API 拿完整 Markdown Release Notes，绝不碰 HTML 登录墙
    gh_rel = _fetch_github_release_via_api(item.url, max_chars=max_chars)
    if gh_rel is not None:
        text, status, is_pre = gh_rel
        item.is_prerelease = item.is_prerelease or is_pre
        if status == "fulltext" and text:
            item.article_text = text
            item.fetch_status = "fulltext"
            return
        if status == "prerelease_skipped":
            item.article_text = ""
            item.fetch_status = "prerelease_skipped"
            return
        # 若 API 不可用或内容过短，仅在 Atom 本身已有充实更新日志时才认可为 fulltext
        if len(item.summary_raw) >= 220:
            item.article_text = item.summary_raw
            item.fetch_status = "fulltext"
        else:
            item.article_text = ""
            item.fetch_status = "paywall_or_short"
        return

    # 2. GitHub 新仓库首页直取 README
    gh_readme = _fetch_github_readme_via_api(item.url, max_chars=max_chars)
    if gh_readme is not None:
        item.article_text, item.fetch_status = gh_readme
        return

    # 3. 官方状态页（OpenAI / Anthropic Status）RSS 本身已含完整故障时间线
    if item.is_official and len(item.summary_raw) >= 160 and ("status.openai.com" in item.url or "status.anthropic.com" in item.url or "status.claude.com" in item.url):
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
    max_chars: int = 3000,
) -> None:
    """并发解码 Google News 真实链接并抽取网页全文正文（GitHub 走 REST API），杜绝看标题脑补。"""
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
    logger.info("全文正文抽取完成：%d/%d 篇拿到真实正文，其余标注摘要/付费墙或预发布。", full_cnt, len(candidates))
