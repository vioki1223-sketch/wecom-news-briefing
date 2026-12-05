from __future__ import annotations

import logging
import re
import time
from datetime import datetime, timedelta, timezone
from typing import List, Sequence

import requests

from src.analyzer import EnrichedBriefItem

logger = logging.getLogger("news_bot.wecom")

BJT = timezone(timedelta(hours=8))
# 企业微信群机器人 Markdown 单条最大限制为 4096 UTF-8 字节，预留安全余量设为 3900 字节
MAX_WECOM_UTF8_BYTES = 3900


def mask_webhook_url(url: str) -> str:
    """对 Webhook Key 进行安全脱敏，防止在公开 CI 日志中泄露任何密钥片段。"""
    if not url:
        return "<empty>"
    return re.sub(
        r"(key=)([A-Za-z0-9\-]{4})[A-Za-z0-9\-]+([A-Za-z0-9\-]{4})",
        r"\1\2****\3",
        url,
    )


def _format_single_item_block(idx: int, item: EnrichedBriefItem) -> str:
    pub_bjt = item.published_at.astimezone(BJT).strftime("%m-%d %H:%M")
    lines = [
        f"**{idx}.** <font color=\"info\">【{item.tag}】</font>**{item.title_zh}**",
        f"> **速览**：{item.summary_zh}",
        f"> **影响**：{item.impact_zh}",
    ]
    if item.opinion_zh:
        lines.append(f"> **锐评**：{item.opinion_zh}")
    lines.append(
        f"> <font color=\"comment\">来源：</font>[{item.source_name}]({item.url}) <font color=\"comment\">· {pub_bjt} BJT</font>"
    )
    return "\n".join(lines)


def render_wecom_messages(
    items: Sequence[EnrichedBriefItem],
    mode: str,
    now_utc: datetime | None = None,
    is_test: bool = False,
    editor_badge: str = "",
) -> List[str]:
    """将新闻列表渲染为符合企业微信 4096 UTF-8 字节硬上限的 Markdown 消息切片列表。"""
    if not items:
        return []

    now_bjt = (now_utc or datetime.now(timezone.utc)).astimezone(BJT)
    date_str = now_bjt.strftime("%Y-%m-%d")
    time_str = now_bjt.strftime("%H:%M")

    if mode == "breaking":
        title_prefix = "🧪 【连通实测 · 实时突发快讯】" if is_test else "🚨 【实时突发快讯】"
        sub = editor_badge or f"监测时间：{date_str} {time_str}（北京时间）· 高优动态直达"
        header_base = (
            f"## {title_prefix}\n"
            f"<font color=\"comment\">{sub}</font>\n"
        )
    else:
        title_prefix = f"🧪 【部署实测】每日科技与全球早报（{date_str}）" if is_test else f"📰 每日科技与全球早报（{date_str}）"
        sub = editor_badge or "聚焦 OpenAI / Codex / Gemini / DeepSeek · 硬件外设 · 全球要闻"
        header_base = (
            f"## {title_prefix}\n"
            f"<font color=\"comment\">{sub}</font>\n"
        )

    footer = (
        "\n<font color=\"comment\">—— 群内 @Antigravity + 编号可就任意条目展开深聊 · 全文核验防重复</font>"
    )

    blocks = [_format_single_item_block(i + 1, it) for i, it in enumerate(items)]
    full_candidate = header_base + "\n" + "\n\n".join(blocks) + "\n" + footer
    if len(full_candidate.encode("utf-8")) <= MAX_WECOM_UTF8_BYTES:
        return [full_candidate]

    # 超出单条 UTF-8 字节水位时，按完整条目优雅拆分为多页发送，绝不截断链接
    chunks: List[List[str]] = []
    current_chunk: List[str] = []
    overhead_bytes = len(header_base.encode("utf-8")) + len(footer.encode("utf-8")) + 80

    for blk in blocks:
        test_join = "\n\n".join(current_chunk + [blk])
        if current_chunk and (len(test_join.encode("utf-8")) + overhead_bytes > MAX_WECOM_UTF8_BYTES):
            chunks.append(current_chunk)
            current_chunk = [blk]
        else:
            current_chunk.append(blk)
    if current_chunk:
        chunks.append(current_chunk)

    total_pages = len(chunks)
    messages: List[str] = []
    for page_idx, grp in enumerate(chunks, start=1):
        page_header = header_base.replace("\n", f" ({page_idx}/{total_pages})\n", 1)
        msg = page_header + "\n" + "\n\n".join(grp) + "\n" + footer
        messages.append(msg)
    return messages


def send_wecom_markdown(webhook_url: str, markdown_content: str, max_retries: int = 3) -> None:
    """推送单条 Markdown 消息至企业微信群机器人并严格校验 errcode == 0。"""
    webhook_url = (webhook_url or "").strip()
    if not webhook_url.startswith("https://qyapi.weixin.qq.com/cgi-bin/webhook/send"):
        raise ValueError("WECOM_WEBHOOK_URL 格式无效，请检查企业微信机器人 Webhook 配置。")

    utf8_len = len(markdown_content.encode("utf-8"))
    if utf8_len > 4096:
        raise ValueError(f"Markdown 消息超出企业微信 4096 字节上限（当前 {utf8_len} 字节）。")

    payload = {
        "msgtype": "markdown",
        "markdown": {"content": markdown_content},
    }

    last_err: Exception | None = None
    for attempt in range(1, max_retries + 1):
        try:
            resp = requests.post(webhook_url, json=payload, timeout=12)
            resp.raise_for_status()
            data = resp.json()
            errcode = data.get("errcode", -1)
            errmsg = data.get("errmsg", "unknown")
            if errcode == 0:
                logger.info(
                    "企业微信群推送成功（UTF-8 %d 字节，目标=%s）。",
                    utf8_len,
                    mask_webhook_url(webhook_url),
                )
                return
            raise RuntimeError(f"企业微信接口返回错误码 errcode={errcode}, errmsg={errmsg}")
        except Exception as exc:
            last_err = exc
            logger.warning("企业微信推送第 %d/%d 次尝试失败：%s", attempt, max_retries, exc)
            if attempt < max_retries:
                time.sleep(1.5 * attempt)

    raise RuntimeError(f"企业微信推送最终失败：{last_err}")
