from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Set

from dotenv import load_dotenv

from src.analyzer import EnrichedBriefItem, build_briefing_items, filter_and_rank_candidates
from src.sources import fetch_all_news
from src.wecom import render_wecom_messages, send_wecom_markdown

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("news_bot.main")

RETENTION_DAYS = 14


def load_seen_state(state_path: Path) -> Dict:
    if not state_path.exists():
        return {"updated_at": "", "records": []}
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("records"), list):
            return data
    except Exception as exc:
        logger.warning("读取历史去重库失败 (%s)，初始化为空状态。", type(exc).__name__)
    return {"updated_at": "", "records": []}


def save_seen_state(state_path: Path, existing_records: List[Dict], new_items: List[EnrichedBriefItem], mode: str) -> None:
    now_utc = datetime.now(timezone.utc)
    cutoff = now_utc - timedelta(days=RETENTION_DAYS)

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
        if it.url_hash in seen_hashes:
            continue
        seen_hashes.add(it.url_hash)
        pruned.append(
            {
                "url_hash": it.url_hash,
                "canonical_url": it.canonical_url,
                "title": it.raw_title,
                "title_zh": it.title_zh,
                "mode": mode,
                "sent_at": now_utc.isoformat(),
            }
        )

    state_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "updated_at": now_utc.isoformat(),
        "records": pruned[-500:],
    }
    state_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def write_github_output(key: str, value: str) -> None:
    gh_out = os.environ.get("GITHUB_OUTPUT")
    if gh_out:
        with open(gh_out, "a", encoding="utf-8") as f:
            f.write(f"{key}={value}\n")


def run(args: argparse.Namespace) -> int:
    load_dotenv()
    mode = "daily" if args.mode in ("daily", "test") else "breaking"
    is_test = args.mode == "test"
    hours_lookback = 4 if mode == "breaking" else 30

    state_path = Path(args.state_file)
    state_data = load_seen_state(state_path)
    records = state_data.get("records", [])

    seen_hashes: Set[str] = {str(r.get("url_hash")) for r in records if r.get("url_hash")}
    seen_titles: List[str] = []
    for r in records:
        if r.get("title"):
            seen_titles.append(str(r["title"]))
        if r.get("title_zh"):
            seen_titles.append(str(r["title_zh"]))

    raw_items = fetch_all_news(hours_lookback=hours_lookback)
    candidates = filter_and_rank_candidates(
        items=raw_items,
        seen_hashes=set() if is_test else seen_hashes,
        seen_titles=[] if is_test else seen_titles,
        mode=mode,
    )

    if not candidates:
        logger.info("当前无符合条件的新增新闻（mode=%s），静默结束。", args.mode)
        write_github_output("state_updated", "false")
        return 0

    enriched = build_briefing_items(
        candidates=candidates,
        mode=mode,
        recent_seen_titles=[] if is_test else seen_titles,
        max_items=args.max_items,
    )

    if not enriched:
        logger.info("经 AI 核验后无值得打扰的高优动态（mode=%s），静默结束。", args.mode)
        write_github_output("state_updated", "false")
        return 0

    messages = render_wecom_messages(enriched, mode=mode, is_test=is_test)

    if args.dry_run:
        for idx, msg in enumerate(messages, start=1):
            print(f"\n===== DRY-RUN PREVIEW ({idx}/{len(messages)}, {len(msg.encode('utf-8'))} bytes) =====")
            print(msg)
        write_github_output("state_updated", "false")
        return 0

    webhook_url = (os.environ.get("WECOM_WEBHOOK_URL") or "").strip()
    if not webhook_url:
        logger.error("未设置环境变量 WECOM_WEBHOOK_URL，无法推送至企业微信群！")
        return 1

    for msg in messages:
        send_wecom_markdown(webhook_url, msg)

    if not args.no_save_state and not is_test:
        save_seen_state(state_path, records, enriched, mode=mode)
        write_github_output("state_updated", "true")
    else:
        write_github_output("state_updated", "false")

    logger.info("本次任务执行完毕：共推送 %d 条精选资讯（分 %d 条消息）。", len(enriched), len(messages))
    return 0


def parse_args(argv: List[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="企业微信每日新闻简报与实时突发快讯推送机器人")
    parser.add_argument(
        "--mode",
        choices=["daily", "breaking", "test"],
        default="daily",
        help="运行模式：daily=早8点日报，breaking=实时突发巡检，test=连通实测（不污染去重库）",
    )
    parser.add_argument(
        "--max-items",
        type=int,
        default=5,
        help="单次精选最大新闻条数（默认 5）",
    )
    parser.add_argument(
        "--state-file",
        default="state/seen_history.json",
        help="去重历史记录 JSON 文件路径",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="仅在终端打印生成的 Markdown 预览，不实际调用企业微信 Webhook",
    )
    parser.add_argument(
        "--no-save-state",
        action="store_true",
        help="推送后不更新去重状态文件",
    )
    return parser.parse_args(argv)


if __name__ == "__main__":
    sys.exit(run(parse_args()))
