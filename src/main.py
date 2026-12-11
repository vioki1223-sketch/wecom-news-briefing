from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Set

from dotenv import load_dotenv

from src.analyzer import (
    BJT,
    MAX_BREAKING_PER_DAY,
    EnrichedBriefItem,
    build_briefing_items,
    extract_event_cluster_key,
    filter_and_rank_candidates,
    url_sha256_short,
)
from src.article_fetcher import enrich_candidates_with_fulltext
from src.sources import NewsItem, fetch_all_news
from src.wecom import render_wecom_messages, send_wecom_markdown

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("news_bot.main")

RETENTION_DAYS = 14
REPO_ROOT = Path(__file__).resolve().parent.parent


def load_seen_state(state_path: Path) -> Dict:
    default = {
        "updated_at": "",
        "daily_sent_dates": {},
        "breaking_sent_counts": {},
        "event_clusters": {},
        "records": [],
    }
    if not state_path.exists():
        return default
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data.setdefault("records", [])
            data.setdefault("daily_sent_dates", {})
            data.setdefault("breaking_sent_counts", {})
            data.setdefault("event_clusters", {})
            return data
    except Exception as exc:
        logger.warning("读取历史去重库失败 (%s)，初始化为空状态。", type(exc).__name__)
    return default


def get_today_breaking_count(state_data: Dict, now_utc: Optional[datetime] = None) -> int:
    """获取北京自然日内已发送的突发条数，用于严格执行每日上限。"""
    now_utc = now_utc or datetime.now(timezone.utc)
    today_bjt = now_utc.astimezone(BJT).strftime("%Y-%m-%d")
    counts = state_data.get("breaking_sent_counts") or {}
    if today_bjt in counts:
        try:
            return int(counts[today_bjt])
        except Exception:
            pass
    # 兼容历史 state 文件：从 records 兜底统计当日突发条数
    total = 0
    for rec in state_data.get("records", []):
        if not isinstance(rec, dict) or rec.get("mode") != "breaking":
            continue
        sent_raw = str(rec.get("sent_at") or "")
        try:
            dt_bjt = datetime.fromisoformat(sent_raw.replace("Z", "+00:00")).astimezone(BJT)
            if dt_bjt.strftime("%Y-%m-%d") == today_bjt:
                total += 1
        except Exception:
            continue
    return total


def get_recent_breaking_recap(state_data: Dict, hours: int = 24, now_utc: Optional[datetime] = None) -> List[Dict]:
    """提取过去 N 小时内已发送的突发记录，用于早报底部极简一句话回看。"""
    now_utc = now_utc or datetime.now(timezone.utc)
    cutoff = now_utc - timedelta(hours=hours)
    recap: List[Dict] = []
    for rec in reversed(state_data.get("records", [])):
        if not isinstance(rec, dict) or rec.get("mode") != "breaking":
            continue
        sent_raw = str(rec.get("sent_at") or "")
        try:
            sent_dt = datetime.fromisoformat(sent_raw.replace("Z", "+00:00"))
            if sent_dt < cutoff:
                continue
        except Exception:
            continue
        recap.append(rec)
        if len(recap) >= 5:
            break
    recap.reverse()
    return recap


def filter_post_fulltext_breaking(candidates: Sequence[NewsItem]) -> List[NewsItem]:
    """突发模式正文抽取后二次风控：严禁放行预发布版或未拿到更新日志的 GitHub 空壳 Release。"""
    valid: List[NewsItem] = []
    for c in candidates:
        if c.is_prerelease or c.fetch_status == "prerelease_skipped":
            continue
        if "github.com/" in (c.url or "").lower() and "/releases/tag/" in (c.url or "").lower():
            if c.fetch_status != "fulltext" or len((c.article_text or "").strip()) < 80:
                logger.info("拦截空正文 GitHub Release，拒绝误发：%s", c.title)
                continue
        valid.append(c)
    return valid


def pull_remote_state(state_path: Path) -> bool:
    """从远端 GitHub 孤立分支 bot-state 同步最新去重状态、事件冷却与当日早报互斥锁。"""
    try:
        r = subprocess.run(
            ["git", "fetch", "origin", "bot-state", "--depth=1"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=20,
        )
        if r.returncode != 0:
            return False
        show = subprocess.run(
            ["git", "show", "origin/bot-state:seen_history.json"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=10,
        )
        if show.returncode == 0 and show.stdout.strip():
            state_path.parent.mkdir(parents=True, exist_ok=True)
            state_path.write_text(show.stdout, encoding="utf-8")
            logger.info("已从远端 origin/bot-state 同步最新共享去重与互斥锁状态。")
            return True
    except Exception as exc:
        logger.warning("同步远端 bot-state 跳过: %s", type(exc).__name__)
    return False


def push_remote_state(state_path: Path) -> bool:
    """将更新后的 seen_history.json 推送至远端孤立分支 bot-state（零污染 main 分支）。"""
    if not state_path.exists():
        return False
    try:
        origin_url = subprocess.check_output(
            ["git", "remote", "get-url", "origin"],
            cwd=str(REPO_ROOT),
            text=True,
            timeout=10,
        ).strip()
        if not origin_url:
            return False
        with tempfile.TemporaryDirectory() as tmp:
            shutil.copy2(state_path, Path(tmp) / "seen_history.json")
            cmds = [
                ["git", "init", "-b", "bot-state"],
                ["git", "config", "user.name", "wecom-news-bot"],
                ["git", "config", "user.email", "bot@users.noreply.github.com"],
                ["git", "add", "seen_history.json"],
                ["git", "commit", "-m", "chore(state): sync seen history & daily lock [skip ci]"],
                ["git", "remote", "add", "origin", origin_url],
                ["git", "push", "--force", "origin", "bot-state"],
            ]
            for cmd in cmds:
                res = subprocess.run(cmd, cwd=tmp, capture_output=True, text=True, timeout=25)
                if res.returncode != 0:
                    logger.warning("推送远端 bot-state 失败 (%s): %s", cmd[1], res.stderr.strip()[:160])
                    return False
        logger.info("已同步最新状态至远端 origin/bot-state，云端将自动避重。")
        return True
    except Exception as exc:
        logger.warning("推送远端 bot-state 异常: %s", type(exc).__name__)
        return False


def save_seen_state(
    state_path: Path,
    state_data: Dict,
    new_items: Sequence[EnrichedBriefItem],
    mode: str,
    editor: str = "cloud-fallback",
) -> None:
    now_utc = datetime.now(timezone.utc)
    cutoff = now_utc - timedelta(days=RETENTION_DAYS)
    cluster_cutoff = now_utc - timedelta(hours=48)
    today_bjt = now_utc.astimezone(BJT).strftime("%Y-%m-%d")

    existing_records = state_data.get("records", [])
    daily_sent_dates = dict(state_data.get("daily_sent_dates") or {})
    breaking_sent_counts = dict(state_data.get("breaking_sent_counts") or {})
    event_clusters = dict(state_data.get("event_clusters") or {})

    cutoff_date_str = cutoff.astimezone(BJT).strftime("%Y-%m-%d")
    daily_sent_dates = {d: v for d, v in daily_sent_dates.items() if d >= cutoff_date_str}
    breaking_sent_counts = {d: v for d, v in breaking_sent_counts.items() if d >= cutoff_date_str}

    # 清理 48 小时前的事件冷却键
    fresh_clusters: Dict[str, str] = {}
    for k, ts_str in event_clusters.items():
        try:
            dt = datetime.fromisoformat(str(ts_str).replace("Z", "+00:00"))
            if dt >= cluster_cutoff:
                fresh_clusters[k] = ts_str
        except Exception:
            continue

    if mode == "daily" and new_items:
        daily_sent_dates[today_bjt] = {
            "by": editor,
            "at": now_utc.astimezone(BJT).isoformat(),
            "count": len(new_items),
        }
    elif mode == "breaking" and new_items:
        prev_cnt = get_today_breaking_count(state_data, now_utc=now_utc)
        breaking_sent_counts[today_bjt] = prev_cnt + len(new_items)

    pruned: List[Dict] = []
    seen_hashes: Set[str] = set()

    for rec in existing_records:
        if not isinstance(rec, dict):
            continue
        uh = str(rec.get("url_hash") or "")
        sent_str = str(rec.get("sent_at") or "")
        try:
            sent_dt = datetime.fromisoformat(sent_str.replace("Z", "+00:00"))
            if sent_dt < cutoff:
                continue
        except Exception:
            pass
        if uh and uh not in seen_hashes:
            seen_hashes.add(uh)
            pruned.append(rec)

    for it in new_items:
        cluster_key = it.event_cluster or extract_event_cluster_key(it.raw_title, it.summary_zh, it.url)
        if cluster_key:
            fresh_clusters[cluster_key] = now_utc.isoformat()
        if it.url_hash in seen_hashes:
            continue
        seen_hashes.add(it.url_hash)
        pruned.append(
            {
                "url_hash": it.url_hash,
                "canonical_url": it.canonical_url,
                "url": it.url,
                "source_name": it.source_name,
                "title": it.raw_title,
                "title_zh": it.title_zh,
                "mode": mode,
                "editor": editor,
                "event_cluster": cluster_key,
                "sent_at": now_utc.isoformat(),
            }
        )

    state_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "updated_at": now_utc.isoformat(),
        "daily_sent_dates": daily_sent_dates,
        "breaking_sent_counts": breaking_sent_counts,
        "event_clusters": fresh_clusters,
        "records": pruned[-500:],
    }
    state_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def save_latest_briefing_cache(
    cache_path: Path,
    items: Sequence[EnrichedBriefItem],
    mode: str,
    editor: str,
    article_map: Optional[Dict[str, str]] = None,
) -> None:
    """持久化最近一期推送的完整简报及原文正文，供企业微信群 @Antigravity 随时展开追问深挖。"""
    now_bjt = datetime.now(timezone.utc).astimezone(BJT)
    article_map = article_map or {}
    entries = []
    for idx, it in enumerate(items, start=1):
        entries.append(
            {
                "index": idx,
                "tag": it.tag,
                "title_zh": it.title_zh,
                "raw_title": it.raw_title,
                "summary_zh": it.summary_zh,
                "impact_zh": it.impact_zh,
                "opinion_zh": it.opinion_zh,
                "source_name": it.source_name,
                "url": it.url,
                "published_bjt": it.published_at.astimezone(BJT).strftime("%Y-%m-%d %H:%M"),
                "article_text": article_map.get(it.canonical_url, ""),
            }
        )

    cache_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "published_at_bjt": now_bjt.strftime("%Y-%m-%d %H:%M:%S"),
        "date_bjt": now_bjt.strftime("%Y-%m-%d"),
        "mode": mode,
        "editor": editor,
        "items": entries,
    }
    cache_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    logger.info("已更新企微追问上下文缓存：%s（%d 条）", cache_path, len(entries))


def write_github_output(key: str, value: str) -> None:
    gh_out = os.environ.get("GITHUB_OUTPUT")
    if gh_out:
        with open(gh_out, "a", encoding="utf-8") as f:
            f.write(f"{key}={value}\n")


def _export_digest(args: argparse.Namespace, state_data: Dict) -> int:
    mode = "breaking" if args.mode == "breaking" else "daily"
    hours_lookback = 4 if mode == "breaking" else 30
    records = state_data.get("records", [])
    seen_hashes: Set[str] = {str(r.get("url_hash")) for r in records if r.get("url_hash")}
    seen_titles = [str(r.get("title") or "") for r in records] + [str(r.get("title_zh") or "") for r in records]
    recent_clusters = dict(state_data.get("event_clusters") or {})

    raw_items = fetch_all_news(hours_lookback=hours_lookback)
    candidates = filter_and_rank_candidates(
        items=raw_items,
        seen_hashes=set() if args.ignore_seen else seen_hashes,
        seen_titles=[] if args.ignore_seen else seen_titles,
        mode=mode,
        recent_clusters={} if args.ignore_seen else recent_clusters,
    )

    pool_limit = 6 if mode == "breaking" else 20
    if candidates:
        enrich_candidates_with_fulltext(candidates[:pool_limit], max_workers=6, max_chars=3000)

    final_candidates = (
        filter_post_fulltext_breaking(candidates[:pool_limit])
        if mode == "breaking"
        else [c for c in candidates[:pool_limit] if not c.is_prerelease and c.fetch_status != "prerelease_skipped"]
    )

    out_path = Path(args.export_digest)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    export_payload = {
        "exported_at_bjt": datetime.now(timezone.utc).astimezone(BJT).strftime("%Y-%m-%d %H:%M:%S"),
        "mode": mode,
        "recent_sent_titles": [str(r.get("title_zh") or r.get("title") or "") for r in records[-30:]],
        "recent_breaking_24h": get_recent_breaking_recap(state_data, hours=24),
        "candidates": [
            {
                "index": idx,
                "source_name": c.source_name,
                "category": c.category,
                "is_official": c.is_official,
                "points": c.points,
                "published_at_utc": c.published_at.isoformat(),
                "published_bjt": c.published_at.astimezone(BJT).strftime("%Y-%m-%d %H:%M"),
                "title": c.title,
                "url": c.url,
                "canonical_url": c.canonical_url,
                "fetch_status": c.fetch_status,
                "summary_raw": c.summary_raw,
                "article_text": c.article_text,
            }
            for idx, c in enumerate(final_candidates)
        ],
    }
    out_path.write_text(json.dumps(export_payload, ensure_ascii=False, indent=2), encoding="utf-8")
    logger.info("已导出含全文正文的采编素材包：%s（%d 条高信噪候选）", out_path, len(export_payload["candidates"]))
    return 0


def _publish_authored_json(args: argparse.Namespace, state_path: Path, state_data: Dict) -> int:
    authored_path = Path(args.publish_json)
    if not authored_path.exists():
        logger.error("未找到主编定稿文件：%s", authored_path)
        return 1

    authored = json.loads(authored_path.read_text(encoding="utf-8"))
    digest_path = Path(args.digest_source)
    digest_map: Dict[int, Dict] = {}
    if digest_path.exists():
        d_raw = json.loads(digest_path.read_text(encoding="utf-8"))
        for c in d_raw.get("candidates", []):
            digest_map[int(c["index"])] = c

    mode = str(authored.get("mode") or ("breaking" if args.mode == "breaking" else "daily"))
    editor = str(authored.get("editor") or "antigravity-local")
    is_test = args.mode == "test"

    enriched: List[EnrichedBriefItem] = []
    article_map: Dict[str, str] = {}

    for entry in authored.get("items", []):
        idx = entry.get("index")
        src = digest_map.get(int(idx)) if idx is not None and int(idx) in digest_map else {}
        url = str(entry.get("url") or src.get("url") or "").strip()
        canonical = str(entry.get("canonical_url") or src.get("canonical_url") or url).strip()
        source_name = str(entry.get("source_name") or src.get("source_name") or "权威来源").strip()
        raw_title = str(entry.get("raw_title") or src.get("title") or entry.get("title_zh") or "").strip()
        pub_raw = str(entry.get("published_at_utc") or src.get("published_at_utc") or "")
        try:
            pub_dt = datetime.fromisoformat(pub_raw.replace("Z", "+00:00")) if pub_raw else datetime.now(timezone.utc)
        except Exception:
            pub_dt = datetime.now(timezone.utc)

        if src.get("article_text"):
            article_map[canonical] = str(src["article_text"])

        enriched.append(
            EnrichedBriefItem(
                tag=str(entry.get("tag") or "人工智能").strip(),
                title_zh=str(entry.get("title_zh") or raw_title).strip(),
                summary_zh=str(entry.get("summary_zh") or "").strip(),
                impact_zh=str(entry.get("impact_zh") or "").strip(),
                opinion_zh=str(entry.get("opinion_zh") or "").strip(),
                url=url,
                canonical_url=canonical,
                source_name=source_name,
                published_at=pub_dt,
                url_hash=url_sha256_short(canonical),
                raw_title=raw_title,
                event_cluster=extract_event_cluster_key(raw_title, str(entry.get("summary_zh") or ""), url),
            )
        )

    if not enriched:
        logger.info("定稿列表为空，静默退出。")
        return 0

    badge = (
        "🧠 本期由 Antigravity 亲读原文核实执笔 · 深度科技内参"
        if "antigravity" in editor.lower()
        else "☁️ 云端深度推理自动生成 · 深度科技内参"
    )
    breaking_recap = get_recent_breaking_recap(state_data, hours=24) if mode == "daily" else None
    messages = render_wecom_messages(
        enriched,
        mode=mode,
        is_test=is_test,
        editor_badge=badge,
        breaking_recap=breaking_recap,
    )

    if args.dry_run:
        for idx, msg in enumerate(messages, start=1):
            print(f"\n===== AUTHORED PREVIEW ({idx}/{len(messages)}, {len(msg.encode('utf-8'))} bytes) =====")
            print(msg)
        return 0

    webhook_url = (os.environ.get("WECOM_WEBHOOK_URL") or "").lstrip("\ufeff").strip()
    if not webhook_url:
        logger.error("未设置 WECOM_WEBHOOK_URL，无法推送至企业微信群！")
        return 1

    for msg in messages:
        send_wecom_markdown(webhook_url, msg)

    save_latest_briefing_cache(
        Path(args.latest_cache),
        enriched,
        mode=mode,
        editor=editor,
        article_map=article_map,
    )

    if not args.no_save_state and not is_test:
        save_seen_state(state_path, state_data, enriched, mode=mode, editor=editor)
        write_github_output("state_updated", "true")
        if args.sync_remote_state:
            push_remote_state(state_path)
    else:
        write_github_output("state_updated", "false")

    logger.info("主编定稿推送完成：共 %d 条（分 %d 条企微消息，editor=%s）。", len(enriched), len(messages), editor)
    return 0


def run(args: argparse.Namespace) -> int:
    load_dotenv(REPO_ROOT / ".env")
    state_path = Path(args.state_file)
    if args.sync_remote_state:
        pull_remote_state(state_path)
    state_data = load_seen_state(state_path)

    # 1. 导出带全文正文的采编素材包给 Antigravity 亲自咀嚼
    if args.export_digest:
        return _export_digest(args, state_data)

    # 2. 发布 Antigravity 亲笔定稿 JSON 并同步去重锁与追问缓存
    if args.publish_json:
        return _publish_authored_json(args, state_path, state_data)

    mode = "daily" if args.mode in ("daily", "test") else "breaking"
    is_test = args.mode == "test"
    hours_lookback = 4 if mode == "breaking" else 30

    # 每日早报互斥锁校验：若本机 Antigravity 08:00 已亲笔发完，08:15 云端自动静默跳过防重复
    today_bjt = datetime.now(timezone.utc).astimezone(BJT).strftime("%Y-%m-%d")
    daily_locks = state_data.get("daily_sent_dates") or {}
    if mode == "daily" and not is_test and not args.force and today_bjt in daily_locks:
        lock_info = daily_locks[today_bjt]
        logger.info(
            "今日（%s）早报已由 [%s] 于 %s 发送完毕，云端兜底任务自动静默跳过。",
            today_bjt,
            lock_info.get("by", "unknown"),
            lock_info.get("at", ""),
        )
        write_github_output("state_updated", "false")
        return 0

    # 突发模式每日硬上限守卫（上限 4 条/天，防止任何场景下刷屏）
    remaining_breaking_budget = MAX_BREAKING_PER_DAY
    if mode == "breaking" and not is_test and not args.force:
        today_breaking = get_today_breaking_count(state_data)
        remaining_breaking_budget = max(0, MAX_BREAKING_PER_DAY - today_breaking)
        if remaining_breaking_budget <= 0:
            logger.info("今日突发推送已达硬上限（%d/%d 条），自动静默保护。", today_breaking, MAX_BREAKING_PER_DAY)
            write_github_output("state_updated", "false")
            return 0

    records = state_data.get("records", [])
    seen_hashes: Set[str] = {str(r.get("url_hash")) for r in records if r.get("url_hash")}
    seen_titles: List[str] = []
    for r in records:
        if r.get("title"):
            seen_titles.append(str(r["title"]))
        if r.get("title_zh"):
            seen_titles.append(str(r["title_zh"]))
    recent_clusters = dict(state_data.get("event_clusters") or {})

    raw_items = fetch_all_news(hours_lookback=hours_lookback)
    candidates = filter_and_rank_candidates(
        items=raw_items,
        seen_hashes=set() if (is_test or args.ignore_seen) else seen_hashes,
        seen_titles=[] if (is_test or args.ignore_seen) else seen_titles,
        mode=mode,
        recent_clusters={} if (is_test or args.ignore_seen) else recent_clusters,
    )

    if not candidates:
        logger.info("当前无符合条件的新增高信噪新闻（mode=%s），静默结束。", args.mode)
        write_github_output("state_updated", "false")
        return 0

    fetch_limit = 6 if mode == "breaking" else 16
    enrich_candidates_with_fulltext(candidates[:fetch_limit], max_workers=6, max_chars=3000)

    if mode == "breaking":
        candidates = filter_post_fulltext_breaking(candidates[:fetch_limit])
    else:
        candidates = [c for c in candidates[:fetch_limit] if not c.is_prerelease and c.fetch_status != "prerelease_skipped"]

    if not candidates:
        logger.info("正文复核后无有效候选（mode=%s），静默结束。", args.mode)
        write_github_output("state_updated", "false")
        return 0

    article_map = {c.canonical_url: c.article_text for c in candidates if c.article_text}

    effective_max = min(args.max_items, remaining_breaking_budget, 2) if mode == "breaking" else args.max_items
    enriched = build_briefing_items(
        candidates=candidates,
        mode=mode,
        recent_seen_titles=[] if is_test else seen_titles,
        max_items=effective_max,
    )

    if not enriched:
        logger.info("经深度模型核验后无值得打扰的高优动态（mode=%s），静默结束。", args.mode)
        write_github_output("state_updated", "false")
        return 0

    badge = (
        "☁️ 云端深度推理自动接管 · 每日科技深度内参"
        if mode == "daily"
        else "⚡ 云端深度推理复核 · 严选突发直达"
    )
    breaking_recap = get_recent_breaking_recap(state_data, hours=24) if mode == "daily" else None
    messages = render_wecom_messages(
        enriched,
        mode=mode,
        is_test=is_test,
        editor_badge=badge,
        breaking_recap=breaking_recap,
    )

    if args.dry_run:
        for idx, msg in enumerate(messages, start=1):
            print(f"\n===== WECOM MESSAGE PREVIEW ({idx}/{len(messages)}, {len(msg.encode('utf-8'))} bytes) =====")
            print(msg)
        write_github_output("state_updated", "false")
        return 0

    webhook_url = (os.environ.get("WECOM_WEBHOOK_URL") or "").lstrip("\ufeff").strip()
    if not webhook_url:
        logger.error("未设置环境变量 WECOM_WEBHOOK_URL，无法推送至企业微信群！")
        return 1

    for msg in messages:
        send_wecom_markdown(webhook_url, msg)

    save_latest_briefing_cache(
        Path(args.latest_cache),
        enriched,
        mode=mode,
        editor="cloud-reasoner",
        article_map=article_map,
    )

    if not args.no_save_state and not is_test:
        save_seen_state(state_path, state_data, enriched, mode=mode, editor="cloud-reasoner")
        write_github_output("state_updated", "true")
        if args.sync_remote_state:
            push_remote_state(state_path)
    else:
        write_github_output("state_updated", "false")

    logger.info("简报任务完成：推送 %d 条新闻，共发送 %d 条企微消息（mode=%s）。", len(enriched), len(messages), args.mode)
    return 0


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="企业微信每日科技深度内参 & 严选突发快讯机器人")
    parser.add_argument(
        "--mode",
        choices=("daily", "breaking", "test"),
        default="daily",
        help="运行模式：daily（早 8 点深度内参）、breaking（严选实时突发）、test（实测不写状态）",
    )
    parser.add_argument("--max-items", type=int, default=8, help="早报弹性上限条数（宁缺毋滥，默认 8）")
    parser.add_argument("--state-file", default="state/seen_history.json", help="历史已推送去重状态文件")
    parser.add_argument("--latest-cache", default="state/latest_briefing.json", help="企微追问上下文缓存路径")
    parser.add_argument("--export-digest", default="", help="导出含全文正文的采编素材 JSON 路径（供 Antigravity 亲读）")
    parser.add_argument("--publish-json", default="", help="直接发布 Antigravity 亲笔撰写的定稿 JSON 路径")
    parser.add_argument("--digest-source", default="state/pending_digest.json", help="配合 --publish-json 回填原文链接与正文")
    parser.add_argument("--sync-remote-state", action="store_true", help="运行前后与远端 origin/bot-state 双向同步去重与互斥锁")
    parser.add_argument("--force", action="store_true", help="忽略当日早报互斥锁或突发上限强制执行")
    parser.add_argument("--dry-run", action="store_true", help="仅渲染预览不实际推送企业微信")
    parser.add_argument("--no-save-state", action="store_true", help="不写回本地状态文件")
    parser.add_argument("--ignore-seen", action="store_true", help="测试时忽略历史去重记录")
    return parser.parse_args(argv)


if __name__ == "__main__":
    sys.exit(run(parse_args()))
