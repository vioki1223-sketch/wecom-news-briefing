@echo off
chcp 65001 >nul
title 企业微信双引擎：Antigravity 追问桥接 + 3 分钟突发哨兵
echo ====================================================================
echo   正在一键启动企业微信双常驻引擎：
echo   1) 企微群 @Antigravity 双向追问桥接 (wecom-antigravity-bridge)
echo   2) 本机 3 分钟极速突发哨兵 (Codex/Gemini 重置与大厂突发监测)
echo ====================================================================
start "Antigravity企微追问桥接" cmd /k "cd /d C:\Users\VKI\.gemini\antigravity\scratch\wecom-antigravity-bridge && .venv\Scripts\python.exe bridge.py"
start "3分钟极速突发哨兵" cmd /k "cd /d C:\Users\VKI\.gemini\antigravity\scratch\wecom-news-briefing && python src\breaking_sentinel.py --interval 180"
echo 已在独立窗口启动两项常驻服务！
timeout /t 3 >nul
