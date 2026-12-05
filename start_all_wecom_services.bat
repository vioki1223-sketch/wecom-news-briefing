@echo off
title WeCom Antigravity Bridge + 3-Min Breaking Sentinel
echo ====================================================================
echo   Starting WeCom Antigravity Dual Services...
echo   1) WeCom @Antigravity Q&A Bridge (WebSocket)
echo   2) 3-Minute Breaking News Sentinel (Codex/Gemini Reset Watch)
echo ====================================================================
echo.

start "WeCom-Antigravity-Bridge" /D "C:\Users\VKI\.gemini\antigravity\scratch\wecom-antigravity-bridge" cmd /k "C:\Users\VKI\.gemini\antigravity\scratch\wecom-antigravity-bridge\.venv\Scripts\python.exe" bridge.py

start "WeCom-Breaking-Sentinel" /D "C:\Users\VKI\.gemini\antigravity\scratch\wecom-news-briefing" cmd /k set PYTHONPATH=. ^&^& "C:\Users\VKI\AppData\Local\Programs\Python\Python312\python.exe" src\breaking_sentinel.py --interval 180

echo Both service windows have been launched!
timeout /t 3 >nul
