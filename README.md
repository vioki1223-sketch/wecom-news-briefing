# 企业微信每日新闻简报与实时突发快讯服务 (`wecom-news-briefing`)

基于 **GitHub Actions 免费额度 + GitHub Models 免费 AI 推理 + 企业微信群机器人 Webhook** 的云端全自动资讯简报服务，无需本地电脑开机即可 7×24 小时运行。

## 核心特性

1. **双模式全天候调度**
   - **每日早报（北京时间每天 `08:00`，UTC `00:00`）**：汇总过去 24 小时一手信源，精选**最多 5 条**高价值新闻，生成中文**标题、核心摘要、深度影响分析及原始权威链接**。
   - **实时突发快讯（错峰每 15 分钟巡检）**：定向监控 **Codex 重置 / 配额变动、Gemini 重置 / 限额更新、OpenAI / DeepSeek / Claude Code 新版本发布与服务状态故障**，以及行业与全球特大突发；平时无事 `0` 打扰、`0` 垃圾提交，命中真突发立即推送群通知。
2. **关注领域权重**
   - **最高优先**：OpenAI、ChatGPT、Codex、DeepSeek、Google Gemini、Claude Code、AI 编程工具、前沿人工智能。
   - **均衡兼顾**：消费电子、PC 电脑硬件与键鼠显示器外设、全球头版重大新闻。
3. **三层时效核验与防重复机制**
   - 强制校验 UTC 发布时间戳，剔除无日期页与陈旧资讯；
   - 清洗追踪参数后的 URL SHA-256 指纹 + 中英文混合词法相似度聚类 + LLM 近期已发标题语义对照；
   - 已推送记录自动持久化至独立孤立分支 `bot-state`（保留 14 天滑动窗口），不污染 `main` 分支提交历史。
4. **安全与零成本架构**
   - 默认通过工作流 `permissions: models: read` 使用内置 `GITHUB_TOKEN` 免费调用 GitHub Models (`openai/gpt-4o-mini`)，同时兼容自定义 `LLM_API_KEY`（OpenAI / DeepSeek）与 `GEMINI_API_KEY`；
   - 所有敏感凭据均通过环境变量与 **GitHub Secrets** 注入，日志内置密钥脱敏与企业微信 `4096` UTF-8 字节自动分页守卫。

## GitHub Secrets 配置项

| Secret 名称 | 是否必填 | 说明 |
|---|---|---|
| `WECOM_WEBHOOK_URL` | **必填** | 企业微信群机器人完整 Webhook 地址 |
| `LLM_API_KEY` | 可选 | 默认无需配置（自动使用免费 GitHub Models）；如需切至 DeepSeek / OpenAI 可选填 |
| `LLM_BASE_URL` | 可选 | 自定义兼容接口地址（如 `https://api.deepseek.com/v1/chat/completions`） |
| `LLM_MODEL` | 可选 | 自定义模型名（如 `deepseek-chat`） |
| `GEMINI_API_KEY` | 可选 | Google AI Studio 免费 API Key 备选通道 |

## 本地运行与测试

```bash
# 安装依赖
pip install -r requirements.txt

# 运行单元测试
pytest -v

# 本地预览（不发送企微消息）
python -m src.main --mode daily --dry-run

# 发送实测消息到企业微信群（不污染去重状态库）
python -m src.main --mode test
```
