from __future__ import annotations

from datetime import datetime, timedelta, timezone

from src.analyzer import (
    EnrichedBriefItem,
    extract_event_cluster_key,
    extract_story_tokens,
    filter_and_rank_candidates,
    get_source_tier,
    is_cluster_in_cooldown,
    score_breaking_item,
    score_daily_item,
    token_similarity,
    url_sha256_short,
)
from src.main import filter_post_fulltext_breaking
from src.sources import NewsItem, normalize_url
from src.wecom import mask_webhook_url, render_wecom_messages


def _make_item(
    title: str,
    url: str = "https://openai.com/news/1",
    source: str = "OpenAI Official",
    category: str = "ai_coding",
    minutes_ago: int = 20,
    summary: str = "Official announcement details.",
    is_official: bool = False,
    points: int = 0,
    from_google_news: bool = False,
    daily_only: bool = False,
    is_prerelease: bool = False,
    fetch_status: str = "fulltext",
    article_text: str = "Detailed official article content with benchmarks and technical specifications.",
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
        from_google_news=from_google_news,
        daily_only=daily_only,
        is_prerelease=is_prerelease,
        fetch_status=fetch_status,
        article_text=article_text,
    )


def test_normalize_url_strips_tracking_params() -> None:
    raw = "https://OpenAI.com//index/codex-update/?utm_source=twitter&at_campaign=rss&id=42&fbclid=abc/"
    assert normalize_url(raw) == "https://openai.com/index/codex-update?id=42"


def test_bilingual_and_cross_language_deduplication() -> None:
    t1 = extract_story_tokens("OpenAI resets ChatGPT Plus Codex usage quota for all users")
    t2 = extract_story_tokens("ChatGPT Plus Codex usage quota reset announced by OpenAI")
    assert token_similarity(t1, t2) >= 0.42

    z1 = extract_story_tokens("OpenAI 宣布重置 Codex 使用额度并放宽速率限制")
    z2 = extract_story_tokens("重磅：OpenAI 重置 Codex 使用额度，速率限制大幅放宽")
    assert token_similarity(z1, z2) >= 0.42

    # 跨语种实体对齐（中英对照同一大事件）
    c_zh = extract_story_tokens("DeepSeek 传 2500 亿美元估值冲上海 IPO")
    c_en = extract_story_tokens("EXCLUSIVE: DeepSeek weighs $250 billion IPO valuation")
    assert "deepseek" in (c_zh & c_en)
    assert "250b" in (c_zh & c_en)
    assert "ipo" in (c_zh & c_en)


def test_strict_authority_whitelist_blocks_spam_and_low_tier_domains() -> None:
    now = datetime.now(timezone.utc)

    gamsgo_seo = _make_item(
        title="Google Antigravity Limits: 5 Ways to Increase Your Quota",
        url="https://www.gamsgo.com/blog/google-antigravity-limits",
        source="GamsGo",
        from_google_news=True,
    )
    assert get_source_tier(gamsgo_seo) == "LOW"
    assert score_breaking_item(gamsgo_seo, now) == 0.0
    assert score_daily_item(gamsgo_seo, now) == 0.0

    italian_blog = _make_item(
        title="SGLang 1.0 Is Out, DeepSeek V4 Flash Runs on a 16 GB GPU",
        url="https://pasqualepillitteri.it/en/news/39357/sglang-1-0-deepseek-v4-flash-16gb-gpu",
        source="pasqualepillitteri.it",
        from_google_news=True,
    )
    assert get_source_tier(italian_blog) == "LOW"
    assert score_breaking_item(italian_blog, now) == 0.0
    assert score_daily_item(italian_blog, now) == 0.0

    reuters_item = _make_item(
        title="DeepSeek files for Shanghai IPO at $250 billion valuation",
        url="https://www.reuters.com/world/china/deepseek-ipo-2026",
        source="Reuters",
        category="ai_core",
        from_google_news=True,
    )
    assert get_source_tier(reuters_item) == "A"
    assert score_breaking_item(reuters_item, now) >= 82.0


def test_noise_blacklist_and_patch_release_filtering() -> None:
    now = datetime.now(timezone.utc)

    deal_item = _make_item(
        title="Best Buy slashes $890 off the RTX 5070-powered HP HyperX Omen 15 gaming laptop",
        url="https://www.tomshardware.com/laptops/best-buy-deal",
        source="Tom's Hardware",
        category="hardware",
    )
    assert score_breaking_item(deal_item, now) == 0.0
    assert score_daily_item(deal_item, now) == 0.0

    ssd_review = _make_item(
        title="Samsung Portable SSD P7 1TB review: A bursty, good first impression",
        url="https://www.tomshardware.com/pc-components/external-ssds/samsung-p7-review",
        source="Tom's Hardware",
        category="hardware",
    )
    assert score_breaking_item(ssd_review, now) == 0.0
    assert score_daily_item(ssd_review, now) == 0.0

    charity_pr = _make_item(
        title="Investing in San Francisco",
        url="https://openai.com/index/investing-in-san-francisco-housing",
        source="OpenAI Official",
        category="ai_core",
        is_official=True,
    )
    assert score_breaking_item(charity_pr, now) == 0.0
    assert score_daily_item(charity_pr, now) == 0.0

    cmo_hire = _make_item(
        title="OpenAI Hires Uber’s Georgie Jeffreys as Its Marketing Chief",
        url="https://www.bloomberg.com/news/articles/2026-12-10/openai-hires-cmo",
        source="Bloomberg",
        category="ai_core",
    )
    assert score_breaking_item(cmo_hire, now) == 0.0
    assert score_daily_item(cmo_hire, now) == 0.0

    # GitHub patch 小版本（如 v2.1.345）不得触发突发；.0 主次大版本才放行突发初筛
    claude_patch = _make_item(
        title="v2.1.345",
        url="https://github.com/anthropics/claude-code/releases/tag/v2.1.345",
        source="Claude Code Releases",
        category="ai_coding",
        is_official=True,
        summary="Fixed minor CLI display glitch.",
    )
    assert score_breaking_item(claude_patch, now) == 0.0

    codex_minor = _make_item(
        title="rust-v0.178.0",
        url="https://github.com/openai/codex/releases/tag/rust-v0.178.0",
        source="OpenAI Codex Releases",
        category="ai_coding",
        is_official=True,
        summary="New MCP remote runner and native Windows sandbox support.",
    )
    assert score_breaking_item(codex_minor, now) >= 85.0


def test_breaking_detects_real_reset_and_blocks_questions_and_prereleases() -> None:
    now = datetime.now(timezone.utc)

    real_codex_reset = _make_item(
        title="OpenAI resets Codex CLI & Web usage limits after rate-limit bug",
        url="https://www.reddit.com/r/codex/comments/abc/reset/",
        source="Reddit r/codex",
        is_official=False,
        points=75,
        minutes_ago=35,
    )
    assert score_breaking_item(real_codex_reset, now) >= 82.0

    real_gemini_reset = _make_item(
        title="Google Gemini API & AI Studio quota limits updated and reset globally",
        url="https://blog.google/technology/ai/gemini-quota-reset",
        source="Google AI Blog",
        is_official=True,
        minutes_ago=40,
    )
    assert score_breaking_item(real_gemini_reset, now) >= 90.0

    user_question_noise = _make_item(
        title="When does my Codex quota reset for ChatGPT Plus?",
        url="https://www.reddit.com/r/codex/comments/xyz/question/",
        source="Reddit r/codex",
        is_official=False,
        points=80,
        minutes_ago=15,
    )
    assert score_breaking_item(user_question_noise, now) == 0.0

    prerelease_noise = _make_item(
        title="rust-v0.178.0-alpha.2",
        url="https://github.com/openai/codex/releases/tag/rust-v0.178.0-alpha.2",
        source="OpenAI Codex Releases",
        is_official=True,
        is_prerelease=True,
        minutes_ago=10,
    )
    assert score_breaking_item(prerelease_noise, now) == 0.0


def test_event_cooldown_and_post_fulltext_empty_github_guard() -> None:
    now = datetime.now(timezone.utc)
    down_key = extract_event_cluster_key("Elevated errors in ChatGPT conversations", url="https://status.openai.com/incidents/1")
    resolved_key = extract_event_cluster_key("ChatGPT error rates have returned to normal", url="https://status.openai.com/incidents/1")
    assert down_key == "outage:chatgpt:down"
    assert resolved_key == "outage:chatgpt:resolved"

    clusters = {down_key: (now - timedelta(hours=2)).isoformat()}
    assert is_cluster_in_cooldown(down_key, clusters, now) is True
    assert is_cluster_in_cooldown(resolved_key, clusters, now) is False

    # 同故障二次报道直接被事件冷却拦截
    dup_outage = _make_item(
        title="ChatGPT outage hits thousands of users worldwide",
        url="https://www.theverge.com/news/chatgpt-outage-2",
        source="The Verge AI",
        category="ai_core",
    )
    cands = filter_and_rank_candidates([dup_outage], seen_hashes=set(), seen_titles=[], mode="breaking", now_utc=now, recent_clusters=clusters)
    assert cands == []

    # 空正文 GitHub Release 被二次风控硬拦截
    empty_rel = _make_item(
        title="rust-v0.177.0",
        url="https://github.com/openai/codex/releases/tag/rust-v0.177.0",
        source="OpenAI Codex Releases",
        is_official=True,
        fetch_status="paywall_or_short",
        article_text="",
    )
    assert filter_post_fulltext_breaking([empty_rel]) == []


def test_filter_and_rank_respects_seen_hashes_and_rejected_cache() -> None:
    it1 = _make_item("OpenAI introduces Codex cloud agent", url="https://openai.com/news/a", is_official=True)
    it2 = _make_item("NVIDIA launches RTX 6090 desktop GPU architecture", url="https://www.tomshardware.com/b", source="Tom's Hardware", category="hardware")
    seen = {url_sha256_short(it1.canonical_url)}

    cands = filter_and_rank_candidates([it1, it2], seen_hashes=seen, seen_titles=[], mode="daily")
    assert len(cands) == 1
    assert cands[0].canonical_url == it2.canonical_url

    rejected = {url_sha256_short(it2.canonical_url)}
    b_cands = filter_and_rank_candidates([it2], seen_hashes=set(), seen_titles=[], mode="breaking", rejected_hashes=rejected)
    assert b_cands == []


def test_wecom_deep_memo_and_breaking_recap_pagination() -> None:
    now = datetime.now(timezone.utc)
    long_items = [
        EnrichedBriefItem(
            tag="AI 编程",
            title_zh=f"深度内参测试第 {i} 条：OpenAI 与 Gemini 最新工程演进",
            summary_zh="这是一段详实的中文核心事实拆解，包含版本号、实测参数、价格变动与架构机制说明，用于验证深度内参三段式排版。" * 3,
            impact_zh="直接改变 AI 编程工具链的工作流范式与企业 API 推理成本结构，影响后续选型决策。" * 2,
            opinion_zh="从工程实测视角看，核心增量在于长程任务可恢复性而非单纯跑分提升，建议先在测试分支小规模验证。" * 2,
            url=f"https://openai.com/news/item-{i}",
            canonical_url=f"https://openai.com/news/item-{i}",
            source_name="OpenAI Official",
            published_at=now,
            url_hash=f"hash{i}",
            raw_title=f"Raw Title {i}",
        )
        for i in range(1, 6)
    ]
    recap = [
        {
            "title_zh": "OpenAI 发布 Codex 0.178 正式版",
            "url": "https://github.com/openai/codex/releases/tag/rust-v0.178.0",
            "source_name": "OpenAI Codex Releases",
            "sent_at": (now - timedelta(hours=3)).isoformat(),
        }
    ]
    msgs = render_wecom_messages(long_items, mode="daily", now_utc=now, breaking_recap=recap)
    assert len(msgs) >= 2
    full_joined = "\n".join(msgs)
    assert "核心事实" in full_joined
    assert "连锁影响" in full_joined
    assert "深度观点" in full_joined
    assert "近 24 小时已推突发一句话回看" in full_joined
    for m in msgs:
        assert len(m.encode("utf-8")) <= 4096

    masked = mask_webhook_url("https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=12345678-abcd-efgh-ijkl-9876543210ab")
    assert "1234****10ab" in masked
    assert "abcd-efgh" not in masked
