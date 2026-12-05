#!/usr/bin/env python3
"""
本机 3 分钟极速突发哨兵（Zero-Cost Idle Breaking Sentinel）：
- 每 180 秒零 Token 成本扫描 OpenAI/Codex/Gemini/DeepSeek 官方状态、Releases、HN 与社区高危突发信号；
- 平时无突发时静默休眠；一旦捕捉到真实突发候选，立刻抓取网页正文，优先调用本机 Antigravity SDK
  （使用 Gemini 4 亲笔核实真伪并撰写深度锐评），不可用时自动无缝回退 DeepSeek 读全文复核；
- 推送企业微信群后同步更新 latest_briefing.json（供群内 @Antigravity 追问）与远端 bot-state 防云端重发。
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Set

from dotenv import load_dotenv

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src.analyzer import (  # noqa: E402
    BJT,
    EnrichedBriefItem,
    build_briefing_items,
    filter_and_rank_candidates,
    url_sha256_short,
)
from src.article_fetcher import enrich_candidates_with_fulltext  # noqa: E402
from src.main import (  # noqa: E402
    load_seen_state,
    pull_remote_state,
    push_remote_state,
    save_latest_briefing_cache,
    save_seen_state,
)
from src.sources import NewsItem, fetch_all_news  # noqa: E402
from src.wecom import render_wecom_messages, send_wecom_markdown  # noqa: E402

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("news_bot.sentinel")

BRIDGE_VENV_PYTHON = Path(r"C:\Users\VKI\.gemini\antigravity\scratch\wecom-antigravity-bridge\.venv\Scripts\python.exe")


def _analyze_with_local_antigravity(
    candidates: Sequence[NewsItem],
    recent_seen_titles: Sequence[str],
) -> Optional[List[EnrichedBriefItem]]:
    """通过本机已登录的 google-antigravity SDK 唤起 Antigravity 亲读正文核实突发并执笔。"""
    if not BRIDGE_VENV_PYTHON.exists():
        return None

    payload = [
        {
            "index": idx,
            "source": c.source_name,
            "is_official": c.is_official,
            "published_bjt": c.published_at.astimezone(BJT).strftime("%Y-%m-%d %H:%M"),
            "title": c.title,
            "url": c.url,
            "fetch_status": c.fetch_status,
            "article_text": (c.article_text or c.summary_raw)[:2000],
        }
        for idx, c in enumerate(candidates)
    ]

    prompt = (
        "你是用户的私人资深科技总编（Antigravity）。当前为【3 分钟实时突发哨兵核验模式】。\n"
        "请仔细阅读下方候选的完整正文，并严格甄别：只有真正属于突发重磅动态（如 Codex / Gemini / ChatGPT / DeepSeek "
        "配额或限额重置、新模型或正式版工具突袭发布、官方重大故障/恢复、特大硬件或全球突发）才入选（最多 2 条）。\n"
        "若只是网友提问求助、搬运旧闻、标题党或无实质进展，请直接返回 {\"items\": []}，绝不误报！\n"
        "若入选，请严格基于正文内容给出犀利、有实操价值的中文速览、深层影响与你的独立锐评（严禁套话空话）。\n"
        f"近期已推送标题（禁重复）：{json.dumps(list(recent_seen_titles)[-20:], ensure_ascii=False)}\n"
        f"突发候选列表：{json.dumps(payload, ensure_ascii=False)}\n\n"
        "请只输出纯 JSON（不要任何前后解释或 Markdown 围栏）：\n"
        '{"items":[{"index":0,"tag":"突发重置|AI 编程|服务状态|人工智能|硬件数码|全球要闻","title_zh":"...","summary_zh":"...","impact_zh":"...","opinion_zh":"..."}]}'
    )

    helper_code = r"""
import asyncio, json, sys
import google.antigravity as ga

async def run():
    prompt = sys.stdin.read()
    cfg = ga.LocalAgentConfig(
        system_instructions="严格按用户要求的 JSON 结构输出，不输出任何多余文字。",
        capabilities=ga.CapabilitiesConfig(),
    )
    async with ga.Agent(cfg) as agent:
        resp = await agent.chat(prompt)
        chunks = []
        async for tok in resp:
            chunks.append(tok)
        sys.stdout.write("".join(chunks))

asyncio.run(run())
"""
    try:
        proc = subprocess.run(
            [str(BRIDGE_VENV_PYTHON), "-c", helper_code],
            input=prompt,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=90,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            logger.warning("本机 Antigravity SDK 核验未返回结果，回退 DeepSeek 复核。")
            return None

        raw_out = proc.stdout.strip()
        m = re.search(r"\{[\s\S]*\}", raw_out)
        if not m:
            return None
        parsed = json.loads(m.group(0))
        items_raw = parsed.get("items")
        if not isinstance(items_raw, list):
            return None

        enriched: List[EnrichedBriefItem] = []
        used: Set[int] = set()
        for entry in items_raw:
            if not isinstance(entry, dict):
                continue
            idx = entry.get("index")
            if not isinstance(idx, int) or idx < 0 or idx >= len(candidates) or idx in used:
                continue
            used.add(idx)
            c = candidates[idx]
            enriched.append(
                EnrichedBriefItem(
                    tag=str(entry.get("tag") or "实时突发").strip(),
                    title_zh=str(entry.get("title_zh") or c.title).strip(),
                    summary_zh=str(entry.get("summary_zh") or c.summary_raw).strip(),
                    impact_zh=str(entry.get("impact_zh") or "").strip(),
                    opinion_zh=str(entry.get("opinion_zh") or "").strip(),
                    url=c.url,
                    canonical_url=c.canonical_url,
                    source_name=c.source_name,
                    published_at=c.published_at,
                    url_hash=url_sha256_short(c.canonical_url),
                    raw_title=c.title,
                )
            )
            if len(enriched) >= 2:
                break
        logger.info("本机 Antigravity SDK 完成突发复核：确认真突发 %d 条。", len(enriched))
        return enriched
    except Exception as exc:
        logger.warning("本机 Antigravity SDK 复核异常 (%s)，回退 DeepSeek。", type(exc).__name__)
        return None


def scan_once(state_path: Path, cache_path: Path, sync_remote: bool, dry_run: bool) -> int:
    if sync_remote:
        pull_remote_state(state_path)
    state_data = load_seen_state(state_path)
    records = state_data.get("records", [])
    seen_hashes = {str(r.get("url_hash")) for r in records if r.get("url_hash")}
    seen_titles = [str(r.get("title") or "") for r in records] + [str(r.get("title_zh") or "") for r in records]

    raw_items = fetch_all_news(hours_lookback=4)
    candidates = filter_and_rank_candidates(
        items=raw_items,
        seen_hashes=seen_hashes,
        seen_titles=seen_titles,
        mode="breaking",
    )
    if not candidates:
        logger.info("[哨兵巡检] 近 4 小时无高危突发候选，静默待命。")
        return 0

    logger.info("[哨兵告警] 捕获 %d 条高危突发候选，正在抓取全文并唤起 Antigravity 深度复核...", len(candidates))
    enrich_candidates_with_fulltext(candidates[:6], max_workers=6, max_chars=2200)
    article_map = {c.canonical_url: c.article_text for c in candidates if c.article_text}

    editor = "antigravity-sentinel"
    enriched = _analyze_with_local_antigravity(candidates[:6], seen_titles)
    if enriched is None:
        editor = "sentinel-deepseek"
        enriched = build_briefing_items(candidates[:6], mode="breaking", recent_seen_titles=seen_titles, max_items=2)

    if not enriched:
        logger.info("[哨兵复核] 经深度核验均非真突发，静默拦截防误报。")
        return 0

    badge = (
        "🧠 Antigravity 3 分钟极速哨兵亲读原文核实并执笔"
        if editor == "antigravity-sentinel"
        else "⚡ 本地 3 分钟极速哨兵读正文核实"
    )
    messages = render_wecom_messages(enriched, mode="breaking", editor_badge=badge)

    if dry_run:
        for m in messages:
            print("\n===== SENTINEL DRY-RUN =====")
            print(m)
        return len(enriched)

    webhook_url = (os.environ.get("WECOM_WEBHOOK_URL") or "").lstrip("\ufeff").strip()
    if not webhook_url:
        logger.error("未配置 WECOM_WEBHOOK_URL，无法发送突发快讯！")
        return 0

    for msg in messages:
        send_wecom_markdown(webhook_url, msg)

    save_latest_briefing_cache(cache_path, enriched, mode="breaking", editor=editor, article_map=article_map)
    save_seen_state(state_path, state_data, enriched, mode="breaking", editor=editor)
    if sync_remote:
        push_remote_state(state_path)

    logger.info("[哨兵推送成功] 已秒推 %d 条真突发快讯并同步云端去重库。", len(enriched))
    return len(enriched)


def main() -> None:
    load_dotenv(REPO_ROOT / ".env")
    parser = argparse.ArgumentParser(description="本机 3 分钟极速突发新闻哨兵")
    parser.add_argument("--interval", type=int, default=180, help="巡检间隔秒数（默认 180 秒 = 3 分钟）")
    parser.add_argument("--once", action="store_true", help="仅执行一次巡检后退出")
    parser.add_argument("--dry-run", action="store_true", help="仅打印不实际发送")
    parser.add_argument("--no-remote-sync", action="store_true", help="跳过远端 bot-state 同步")
    args = parser.parse_args()

    state_path = REPO_ROOT / "state" / "seen_history.json"
    cache_path = REPO_ROOT / "state" / "latest_briefing.json"
    sync_remote = not args.no_remote_sync

    if args.once:
        scan_once(state_path, cache_path, sync_remote=sync_remote, dry_run=args.dry_run)
        return

    logger.info("🚨 3 分钟极速突发哨兵已启动（间隔 %ds，目标：Codex/Gemini 重置、大厂突发与重大故障）...", args.interval)
    while True:
        try:
            scan_once(state_path, cache_path, sync_remote=sync_remote, dry_run=args.dry_run)
        except KeyboardInterrupt:
            logger.info("哨兵已手动停止。")
            break
        except Exception as exc:
            logger.warning("本轮巡检异常，下轮自动重试: %s", exc)
        time.sleep(max(30, args.interval))


if __name__ == "__main__":
    main()
