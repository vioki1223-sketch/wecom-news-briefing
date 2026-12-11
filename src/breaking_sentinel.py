#!/usr/bin/env python3
"""
本机 3 分钟极度克制实时突发哨兵（Zero-Waste Breaking Sentinel V2）：
- 24 小时全天候直推，但严格执行 Tier-S/A 顶流白名单、每日 4 条硬上限、事件级冷却与 GitHub API 完整日志抽取；
- 内置 6 小时「已拒候选本地缓存」（state/sentinel_rejected.json），彻底根治每 3 分钟反复抓旧文刷 LLM 的空转顽疾；
- 优先调用本机 Antigravity SDK 亲审（记录清晰错误原因并在 HTTP 402/额度耗尽时自动冷却 30 分钟），
  不可用时无缝切至 deepseek-reasoner 深度推理模型按「深度内参流」严苛复核，绝不回退弱模型或空壳兜底。
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Set

from dotenv import load_dotenv

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src.analyzer import (  # noqa: E402
    BJT,
    MAX_BREAKING_PER_DAY,
    EnrichedBriefItem,
    build_briefing_items,
    extract_event_cluster_key,
    filter_and_rank_candidates,
    get_source_tier,
    url_sha256_short,
)
from src.article_fetcher import enrich_candidates_with_fulltext  # noqa: E402
from src.main import (  # noqa: E402
    filter_post_fulltext_breaking,
    get_today_breaking_count,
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
ANTIGRAVITY_APP_DATA_DIR = Path.home() / ".gemini" / "antigravity"
REJECTED_CACHE_PATH = REPO_ROOT / "state" / "sentinel_rejected.json"
REJECTED_TTL_SEC = 6 * 3600.0  # 被模型拒发的候选 6 小时内不再重复抓取和审核
SDK_COOLDOWN_SEC = 1800.0  # SDK 遇 402 / 额度不足 / 鉴权失败时静默冷却 30 分钟
_HEX32_RE = re.compile(r"^[0-9a-f]{32}$")

_SDK_COOLDOWN_UNTIL: float = 0.0
_SDK_LAST_FAIL_REASON: str = ""


def load_rejected_cache(cache_path: Path = REJECTED_CACHE_PATH) -> Dict[str, float]:
    now_ts = time.time()
    if not cache_path.exists():
        return {}
    try:
        raw = json.loads(cache_path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return {
                str(k): float(v)
                for k, v in raw.items()
                if isinstance(v, (int, float)) and (now_ts - float(v)) < REJECTED_TTL_SEC
            }
    except Exception:
        pass
    return {}


def save_rejected_cache(rejected: Dict[str, float], cache_path: Path = REJECTED_CACHE_PATH) -> None:
    now_ts = time.time()
    pruned = {k: v for k, v in rejected.items() if (now_ts - v) < REJECTED_TTL_SEC}
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(json.dumps(pruned, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as exc:
        logger.debug("写入已拒候选缓存跳过: %s", type(exc).__name__)


def _try_delete_conversation_api(conv_id: str) -> None:
    """尝试通过本地 Language Server ConversationService.DeleteConversation 移除临时会话记录。"""
    if not _HEX32_RE.match(conv_id):
        return
    ls_addr = (os.environ.get("ANTIGRAVITY_LS_ADDRESS") or "").strip()
    csrf_token = (os.environ.get("ANTIGRAVITY_CSRF_TOKEN") or "").strip()
    if not (ls_addr and csrf_token):
        daemon_dir = ANTIGRAVITY_APP_DATA_DIR / "daemon"
        if daemon_dir.is_dir():
            hubs = sorted(daemon_dir.glob("hub_*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
            for hub_file in hubs[:2]:
                try:
                    info = json.loads(hub_file.read_text(encoding="utf-8"))
                    addr = info.get("address") or (f"127.0.0.1:{info['port']}" if info.get("port") else "")
                    tok = info.get("csrfToken") or info.get("csrf_token") or ""
                    if addr and tok:
                        ls_addr, csrf_token = str(addr), str(tok)
                        break
                except Exception:
                    continue
    if not (ls_addr and csrf_token):
        return
    ls_addr = ls_addr.replace("localhost", "127.0.0.1")
    url = f"http://{ls_addr}/product.v1.ConversationService/DeleteConversation"
    req = urllib.request.Request(
        url,
        data=json.dumps({"conversationId": conv_id}).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": csrf_token,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=2.5):
            pass
    except Exception:
        pass


def _cleanup_ephemeral_antigravity_session(
    conv_ids: Set[str],
    temp_save_dir: Optional[Path] = None,
) -> None:
    """幂等清理单轮突发核验产生的 32-hex 临时会话（API + brain/<32-hex> + .pb/.db + 临时 save_dir）。"""
    discovered: Set[str] = {c.strip() for c in conv_ids if c and _HEX32_RE.match(c.strip())}
    if temp_save_dir and temp_save_dir.exists():
        try:
            cid_marker = temp_save_dir / ".conv_id"
            if cid_marker.is_file():
                for line in cid_marker.read_text(encoding="utf-8", errors="ignore").splitlines():
                    s = line.strip()
                    if _HEX32_RE.match(s):
                        discovered.add(s)
            for entry in temp_save_dir.iterdir():
                stem = entry.name.split(".")[0]
                if _HEX32_RE.match(stem):
                    discovered.add(stem)
        except Exception:
            pass

    for cid in discovered:
        _try_delete_conversation_api(cid)
        brain_target = ANTIGRAVITY_APP_DATA_DIR / "brain" / cid
        for _ in range(3):
            if not brain_target.exists():
                break
            shutil.rmtree(brain_target, ignore_errors=True)
            if brain_target.exists():
                time.sleep(0.1)
        for sub_dir, exts in (
            ("conversations", (".pb", ".db", ".db-shm", ".db-wal")),
            ("annotations", (".pbtxt", ".pb")),
            ("chapter_titles", (".pb",)),
        ):
            base = ANTIGRAVITY_APP_DATA_DIR / sub_dir
            if base.is_dir():
                for ext in exts:
                    fp = base / f"{cid}{ext}"
                    try:
                        if fp.exists():
                            fp.unlink()
                    except Exception:
                        pass

    if temp_save_dir and temp_save_dir.exists():
        for _ in range(3):
            shutil.rmtree(temp_save_dir, ignore_errors=True)
            if not temp_save_dir.exists():
                break
            time.sleep(0.1)


def _extract_concise_stderr(stderr_text: str) -> str:
    """提取子进程 stderr 中最具诊断价值的一行错误摘要（禁止吞掉真实报错）。"""
    if not stderr_text:
        return "无 stderr 输出"
    for line in stderr_text.splitlines():
        s = line.strip()
        if any(tok in s for tok in ("Error 402", "RESOURCE_EXHAUSTED", "ValueError:", "RuntimeError:", "HTTP 40", "API key")):
            return s[:200]
    lines = [ln.strip() for ln in stderr_text.splitlines() if ln.strip()]
    return lines[-1][:200] if lines else "未知错误"


def _analyze_with_local_antigravity(
    candidates: Sequence[NewsItem],
    recent_seen_titles: Sequence[str],
    max_pick: int = 2,
) -> Optional[List[EnrichedBriefItem]]:
    """通过本机 google-antigravity SDK 唤起 Antigravity 亲读正文核实突发并执笔。"""
    global _SDK_COOLDOWN_UNTIL, _SDK_LAST_FAIL_REASON

    if not BRIDGE_VENV_PYTHON.exists():
        return None

    now_mono = time.monotonic()
    if now_mono < _SDK_COOLDOWN_UNTIL:
        logger.info("本机 Antigravity SDK 处于冷却期（上次原因：%s），直接由推理模型接管复核。", _SDK_LAST_FAIL_REASON)
        return None

    payload = [
        {
            "index": idx,
            "source": c.source_name,
            "tier": get_source_tier(c),
            "is_official": c.is_official,
            "published_bjt": c.published_at.astimezone(BJT).strftime("%Y-%m-%d %H:%M"),
            "title": c.title,
            "url": c.url,
            "fetch_status": c.fetch_status,
            "article_text": (c.article_text or c.summary_raw)[:2400],
        }
        for idx, c in enumerate(candidates)
    ]

    prompt = (
        f"你是用户的资深科技内参总编（Antigravity）。当前为【24 小时极度克制实时突发哨兵核验模式】（全天总预算仅 0~3 条，本轮最多选 {max_pick} 条）。\n"
        "【唯一允许放行的 4 类真突发】：\n"
        "1. Codex / Gemini / Antigravity / ChatGPT / Claude / DeepSeek 出现实锤的配额重置、额度大变或定价大改；\n"
        "2. 主力大模型或主流 AI 编程工具的正式大版本/重磅新能力发布（且拿到完整正文，绝非小修补 patch 或预发布）；\n"
        "3. OpenAI / Anthropic / Google 核心服务大面积宕机（同一次事故仅首报与恢复各发 1 次）；\n"
        "4. 行业地震级芯片/GPU 发布、重大出口管制/监管重罚，或全球头版特大突发事件。\n"
        "【绝对拦截】：常规小补丁、普通评测、导购、公关慈善、普通人事、社会花边、未经证实的单帖传闻，以及与近期已推重复的同一事件——全部不达标时必须返回 {\"items\": []}。\n"
        "【深度内参流写作要求】：保留三段式深度结构（核心事实 80~160 字 / 连锁影响 60~120 字 / 深度观点 70~140 字），用真实参数、价格与技术机制说话，彻底清除公关腔与强行假毒舌。\n"
        f"近期已推送标题（严禁重复）：{json.dumps(list(recent_seen_titles)[-30:], ensure_ascii=False)}\n"
        f"突发候选列表：{json.dumps(payload, ensure_ascii=False)}\n\n"
        "请只输出合法纯 JSON（不要任何前后解释或 Markdown 围栏）：\n"
        '{"items":[{"index":0,"tag":"突发重置|AI 编程|服务状态|人工智能|硬件数码|全球要闻","title_zh":"...","summary_zh":"...","impact_zh":"...","opinion_zh":"..."}]}'
    )

    helper_code = r"""
import asyncio, os, pathlib, re, shutil, sys, tempfile
import google.antigravity as ga

_HEX32 = re.compile(r"^[0-9a-f]{32}$")

async def run():
    prompt = sys.stdin.read()
    save_dir = os.environ.get("AG_SENTINEL_SAVE_DIR") or tempfile.mkdtemp(prefix="ag_sentinel_")
    model = (os.environ.get("ANTIGRAVITY_SENTINEL_MODEL") or "").strip() or None
    marker = pathlib.Path(save_dir) / ".conv_id"
    conv_id = ""
    try:
        cfg = ga.LocalAgentConfig(
            system_instructions="严格按用户要求的 JSON 结构输出，不输出任何多余文字。",
            capabilities=ga.CapabilitiesConfig(enable_subagents=False),
            save_dir=save_dir,
            model=model,
        )
        async with ga.Agent(cfg) as agent:
            conv_id = agent.conversation_id or ""
            if conv_id:
                marker.write_text(conv_id, encoding="utf-8")
            resp = await agent.chat(prompt)
            conv_id = agent.conversation_id or conv_id
            if conv_id:
                marker.write_text(conv_id, encoding="utf-8")
            chunks = []
            async for tok in resp:
                chunks.append(tok)
            sys.stdout.write("".join(chunks))
    finally:
        if conv_id and _HEX32.match(conv_id):
            brain_dir = pathlib.Path.home() / ".gemini" / "antigravity" / "brain" / conv_id
            shutil.rmtree(brain_dir, ignore_errors=True)

asyncio.run(run())
"""
    temp_save_dir = Path(tempfile.mkdtemp(prefix="ag_sentinel_"))
    conv_ids: Set[str] = set()
    child_env = os.environ.copy()
    child_env["AG_SENTINEL_SAVE_DIR"] = str(temp_save_dir)
    try:
        proc = subprocess.run(
            [str(BRIDGE_VENV_PYTHON), "-c", helper_code],
            input=prompt,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=90,
            env=child_env,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            reason = _extract_concise_stderr(proc.stderr)
            _SDK_LAST_FAIL_REASON = reason
            if any(k in reason for k in ("402", "RESOURCE_EXHAUSTED", "prepayment", "API key")):
                _SDK_COOLDOWN_UNTIL = time.monotonic() + SDK_COOLDOWN_SEC
                logger.warning(
                    "本机 Antigravity SDK 暂不可用（%s），自动冷却 30 分钟并切至 DeepSeek 推理模型复核。",
                    reason,
                )
            else:
                logger.warning("本机 Antigravity SDK 核验未返回结果（%s），回退推理模型复核。", reason)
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
                    event_cluster=extract_event_cluster_key(c.title, c.summary_raw, c.url),
                )
            )
            if len(enriched) >= max_pick:
                break
        logger.info("本机 Antigravity SDK 完成突发复核：确认真突发 %d 条。", len(enriched))
        return enriched
    except Exception as exc:
        logger.warning("本机 Antigravity SDK 复核异常 (%s)，回退推理模型。", type(exc).__name__)
        return None
    finally:
        _cleanup_ephemeral_antigravity_session(conv_ids, temp_save_dir)


def scan_once(state_path: Path, cache_path: Path, sync_remote: bool, dry_run: bool) -> int:
    if sync_remote:
        pull_remote_state(state_path)
    state_data = load_seen_state(state_path)

    today_breaking = get_today_breaking_count(state_data)
    remaining_budget = max(0, MAX_BREAKING_PER_DAY - today_breaking)
    if remaining_budget <= 0 and not dry_run:
        logger.info("[哨兵守护] 今日突发已达硬上限（%d/%d 条），静默待命防刷屏。", today_breaking, MAX_BREAKING_PER_DAY)
        return 0
    max_pick = min(2, max(1, remaining_budget)) if not dry_run else 2

    records = state_data.get("records", [])
    seen_hashes = {str(r.get("url_hash")) for r in records if r.get("url_hash")}
    seen_titles = [str(r.get("title") or "") for r in records] + [str(r.get("title_zh") or "") for r in records]
    recent_clusters = dict(state_data.get("event_clusters") or {})
    rejected_map = load_rejected_cache() if not dry_run else {}
    rejected_hashes = set(rejected_map.keys())

    raw_items = fetch_all_news(hours_lookback=4)
    candidates = filter_and_rank_candidates(
        items=raw_items,
        seen_hashes=seen_hashes,
        seen_titles=seen_titles,
        mode="breaking",
        recent_clusters=recent_clusters,
        rejected_hashes=rejected_hashes,
    )
    if not candidates:
        logger.info("[哨兵巡检] 近 4 小时无新增顶流突发候选，零消耗静默待命。")
        return 0

    logger.info("[哨兵告警] 捕获 %d 条顶流突发候选（今日额度 %d/%d），正在拉取完整正文与 GitHub API 日志...", len(candidates), today_breaking, MAX_BREAKING_PER_DAY)
    enrich_candidates_with_fulltext(candidates[:6], max_workers=6, max_chars=3000)

    before_hashes = {url_sha256_short(c.canonical_url) for c in candidates[:6]}
    valid_candidates = filter_post_fulltext_breaking(candidates[:6])
    valid_hashes = {url_sha256_short(c.canonical_url) for c in valid_candidates}

    # 空正文 Release 或预发布直接打入短期拒绝缓存，避免下轮重复抓
    now_ts = time.time()
    dropped_hashes = before_hashes - valid_hashes
    if dropped_hashes and not dry_run:
        for h in dropped_hashes:
            rejected_map[h] = now_ts
        save_rejected_cache(rejected_map)

    if not valid_candidates:
        logger.info("[哨兵拦截] 候选均为预发布或未拿到真实正文，已写入拒绝缓存静默拦截。")
        return 0

    article_map = {c.canonical_url: c.article_text for c in valid_candidates if c.article_text}

    editor = "antigravity-sentinel"
    enriched = _analyze_with_local_antigravity(valid_candidates, seen_titles, max_pick=max_pick)
    if enriched is None:
        editor = "sentinel-reasoner"
        enriched = build_briefing_items(
            valid_candidates,
            mode="breaking",
            recent_seen_titles=seen_titles,
            max_items=max_pick,
        )

    # 将本轮模型审查过但未入选的候选写入 6 小时拒绝缓存，杜绝每 3 分钟反复空烧接口
    accepted_hashes = {it.url_hash for it in enriched}
    if not dry_run:
        for c in valid_candidates:
            ch = url_sha256_short(c.canonical_url)
            if ch not in accepted_hashes:
                rejected_map[ch] = now_ts
        save_rejected_cache(rejected_map)

    if not enriched:
        logger.info("[哨兵复核] 经深度核验均未达到真突发门槛，已缓存并静默拦截。")
        return 0

    badge = (
        "🧠 Antigravity 亲读核实 · 深度突发内参"
        if editor == "antigravity-sentinel"
        else "⚡ 深度推理哨兵读正文核实 · 严选突发内参"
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

    logger.info("[哨兵推送成功] 已推送 %d 条真突发深度内参（今日 %d/%d）并同步云端去重库。", len(enriched), today_breaking + len(enriched), MAX_BREAKING_PER_DAY)
    return len(enriched)


def main() -> None:
    load_dotenv(REPO_ROOT / ".env")
    parser = argparse.ArgumentParser(description="本机 3 分钟极度克制实时突发哨兵 V2")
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

    logger.info("🚨 3 分钟极度克制突发哨兵 V2 已启动（24h 监测，上限 %d 条/天，已拒候选 6h 缓存）...", MAX_BREAKING_PER_DAY)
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
