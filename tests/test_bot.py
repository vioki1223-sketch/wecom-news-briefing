from __future__ import annotations

from datetime import datetime, timedelta, timezone

from src.analyzer import (
    EnrichedBriefItem,
    extract_story_tokens,
    filter_and_rank_candidates,
    score_breaking_item,
    token_similarity,
    url_sha256_short,
)
from src.sources import NewsItem, normalize_url
from src.wecom import mask_webhook_url, render_wecom_messages


def _make_item(
    title: str,
    url: str = "https://example.com/news/1",
    source: str = "OpenAI Official",
    category: str = "ai_coding",
    minutes_ago: int = 20,
    summary: str = "Official announcement details.",
    is_official: bool = False,
    points: int = 0,
) -> NewsItem:
    now = datetime.now(timezone.utc)
    return NewsItem(
        title=title,
        url=url,
        canonical_url=normalize_url(url),
        source_name=source,
        category=category,
        published_at=now - timedelta(minutes=minutes_ago),
        summary_raw=summary,
        base_weight=90,
        is_official=is_official,
        points=points,
    )


def test_normalize_url_strips_tracking_params() -> None:
    raw = "https://OpenAI.com/index/codex-update/?utm_source=twitter&utm_medium=social&id=42&fbclid=abc/"
    assert normalize_url(raw) == "https://openai.com/index/codex-update?id=42"


def test_bilingual_story_deduplication() -> None:
    t1 = extract_story_tokens("OpenAI resets ChatGPT Plus Codex usage quota for all users")
    t2 = extract_story_tokens("ChatGPT Plus Codex usage quota reset announced by OpenAI")
    assert token_similarity(t1, t2) >= 0.48

    z1 = extract_story_tokens("OpenAI 宣布重置 Codex 使用额度并放宽速率限制")
    z2 = extract_story_tokens("重磅：OpenAI 重置 Codex 使用额度，速率限制大幅放宽")
    assert token_similarity(z1, z2) >= 0.48


def test_breaking_detects_codex_and_gemini_reset_while_blocking_questions() -> None:
    now = datetime.now(timezone.utc)

    real_codex_reset = _make_item(
        title="OpenAI resets Codex CLI & Web usage limits after rate-limit bug",
        source="Reddit r/codex",
        is_official=False,
        points=45,
        minutes_ago=35,
    )
    assert score_breaking_item(real_codex_reset, now) >= 80.0

    real_gemini_reset = _make_item(
        title="Google Gemini API & AI Studio quota limits updated and reset globally",
        source="Google AI Blog",
        is_official=True,
        minutes_ago=40,
    )
    assert score_breaking_item(real_gemini_reset, now) >= 85.0

    user_question_noise = _make_item(
        title="When does my Codex quota reset for ChatGPT Plus?",
        source="Reddit r/codex",
        is_official=False,
        points=30,
        minutes_ago=15,
    )
    assert score_breaking_item(user_question_noise, now) == 0.0

    prerelease_noise = _make_item(
        title="rust-v0.49.0-alpha.3",
        url="https://github.com/openai/codex/releases/tag/rust-v0.49.0-alpha.3",
        source="OpenAI Codex Releases",
        is_official=True,
        minutes_ago=10,
    )
    assert score_breaking_item(prerelease_noise, now) == 0.0


def test_filter_and_rank_respects_seen_hashes() -> None:
    it1 = _make_item("OpenAI introduces Codex cloud agent", url="https://openai.com/news/a", is_official=True)
    it2 = _make_item("NVIDIA launches RTX 5090 desktop GPU", url="https://tomshardware.com/b", category="hardware")
    seen = {url_sha256_short(it1.canonical_url)}

    cands = filter_and_rank_candidates([it1, it2], seen_hashes=seen, seen_titles=[], mode="daily")
    assert len(cands) == 1
    assert cands[0].canonical_url == it2.canonical_url


def test_wecom_markdown_utf8_byte_guard_and_masking() -> None:
    now = datetime.now(timezone.utc)
    long_items = [
        EnrichedBriefItem(
            tag="AI 编程",
            title_zh=f"测试超长新闻标题第 {i} 条：OpenAI 与 Gemini 最新能力演进",
            summary_zh="这是一段非常详实的中文核心事实摘要，用于验证企业微信机器人在多条长文本场景下的 UTF-8 字节上限自动分页能力。" * 4,
            impact_zh="对 AI 编程工具用户、API 开发者及硬件算力生态具有重要指导意义。" * 3,
            opinion_zh="别被宣传跑分带节奏，看清真实配额与本地推理显存门槛再决定是否切换主力栈。" * 2,
            url=f"https://openai.com/news/item-{i}",
            canonical_url=f"https://openai.com/news/item-{i}",
            source_name="OpenAI Official",
            published_at=now,
            url_hash=f"hash{i}",
            raw_title=f"Raw Title {i}",
        )
        for i in range(1, 6)
    ]
    msgs = render_wecom_messages(long_items, mode="daily", now_utc=now)
    assert len(msgs) >= 2
    for m in msgs:
        assert len(m.encode("utf-8")) <= 4096

    masked = mask_webhook_url("https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=12345678-abcd-efgh-ijkl-9876543210ab")
    assert "1234****10ab" in masked
    assert "abcd-efgh" not in masked
