<h1 align="center">AI Daily 每日资讯推送系统</h1>

![AI Daily Banner](/resources/readme_banner.jpg)

<p align="center">AI 驱动的 RSS 新闻聚合与分领域推送系统 | 支持 400+ 信息源 | LLM 批量评分 | 推送到 Discord/飞书/Gmail</p>

## 核心功能

- **RSS 聚合**：从 `resources/rss.opml` 和自定义 RSS 源抓取内容，支持源级屏蔽和域名通配符屏蔽。
- **分领域评分**：LLM 按 `AI`、`Investment`、`Monetization` 等启用领域批量评分，并写入 `domain`、`score`、`tags`、`summary`。
- **即时推送**：配置了 `immediate_push` 的领域，达到 `hot_threshold` 的热点内容会立即生成快讯，避免错过高价值信息。
- **定时汇总**：按 cron 时间把近期高分内容按 domain 独立生成日报、投资摘要与变现精选。
- **多平台推送**：支持 Discord Webhook、飞书机器人和 Gmail SMTP。
- **本地归档**：抓取、即时推送和汇总推送都会保存在 `news-data/`，方便追溯和查重。

## 快速开始

### 环境要求

- Python 3.10+

### 1. 创建虚拟环境

```bash
python -m venv .venv
source .venv/bin/activate
```

Windows:

```bash
.venv\Scripts\activate
```

### 2. 安装依赖

```bash
pip install -r requirements.txt
```

### 3. 配置环境变量

在项目根目录创建 `.env` 文件。环境变量名由 `config.yaml` 的 `llm.apiKeyName` 和各推送平台的 `*KeyName` 字段决定：

```bash
# LLM API（OpenAI API 兼容接口）
RIGHT_CODE_API_KEY=your_api_key_here
# 可选兜底端点（llm.fallback.apiKeyName）
# OPENROUTER_API_KEY=your_fallback_key_here

# Gmail SMTP
GMAIL_USERNAME=your_email@gmail.com
GMAIL_APP_PASSWORD=your_16_digit_app_password
GMAIL_TO=receiver@example.com

# Discord Webhook（可选）
# DISCORD_WEBHOOK_URL=https://discord.com/api/webhooks/...

# 飞书 Webhook（可选）
# FEISHU_WEBHOOK_URL=https://open.feishu.cn/open-apis/bot/v2/hook/...
```

如果你使用 OpenRouter、OpenAI 或其他兼容服务，同步修改 `config.yaml` 中的 `llm.baseUrl`、`llm.models` 和 `llm.apiKeyName`。可选的 `llm.fallback` 是独立端点，必须自带 `model`、`baseUrl` 和 `apiKeyName`，不继承主接口。

### 4. 检查配置

当前配置示例：

```yaml
dedupe:
  fuzzy_enabled: false
  content_threshold: 90
  rejected_ttl_hours: 168   # 被拒链接在进程内存中的有效期，正整数小时

llm:
  provider: openai
  models:                  # 档位 -> 模型名，三档必须齐全
    low: gpt-5.4           # 评分、即时快讯
    medium: gpt-5.6-luna   # 定时汇总
    high: gpt-5.6-sol      # 预留升档位，当前无调用点
  fallback:                # 可选；独立兜底端点，须自带型号、地址和 Key 名
    model: grok-4.5
    baseUrl: https://openrouter.ai/api/v1
    apiKeyName: OPENROUTER_API_KEY
  baseUrl: https://www.rightapi.ai/codex/v1
  apiKeyName: RIGHT_CODE_API_KEY
  max_prompt_chars: 60000
  digest_max_input_tokens: 450000
  max_concurrent_batches: 3
  max_retries: 3
  startup_timeout_seconds: 15
  prompts:
    domains:
      AI:
        domain_standard: prompts/score/ai/domain_standard.md
        score_standard: prompts/score/ai/score_standard.md
        digest: prompts/digest/ai/digest.md
        immediate_push: prompts/immediate/ai/immediate_push.md
      Investment:
        domain_standard: prompts/score/investment/domain_standard.md
        score_standard: prompts/score/investment/score_standard.md
        digest: prompts/digest/investment/digest.md
        immediate_push: prompts/immediate/investment/immediate_push.md
      Monetization:
        domain_standard: prompts/score/monetization/domain_standard.md
        score_standard: prompts/score/monetization/score_standard.md
        digest: prompts/digest/monetization/digest.md
    score_batch: prompts/score/score_batch.md
push:
  discord:
    enabled: false
    apiKeyName: DISCORD_WEBHOOK_URL
  feishu:
    enabled: false
    apiKeyName: FEISHU_WEBHOOK_URL
  gmail:
    enabled: true
    usernameKeyName: GMAIL_USERNAME
    passwordKeyName: GMAIL_APP_PASSWORD
    toKeyName: GMAIL_TO
    fromName: AI Daily
```

> **配置迁移**：旧的 `llm.prompts.domain.activity_domains` 与
> `llm.prompts.domain.domains` 已不再支持。将每个 `{key, ...}` 列表项改为
> `llm.prompts.domains.<key>` 映射项即可；映射声明顺序即为处理顺序。

### 5. 运行程序

```bash
python -m src.main
```

首次运行会自动创建 `news-data/` 目录。启动时会先检查 LLM 接口可用性，检查失败则退出。启用远端 OPML 同步后，系统会在抓取循环开始前强制完成一次 RSS 源同步。

也可以使用 Docker：

```bash
docker compose up -d --build
```

## 配置详解

配置文件是根目录的 `config.yaml`，启动时用 Pydantic 模型完整校验。

下表所有字段都是必填，程序不会替你补默认值。配置文件缺失、YAML 写错、少字段、多写了不认识的字段，或者值不合法（比如分数超出 `0-100`、cron 表达式无效、`hot_threshold` 低于 `min_score`），启动时会打印具体的错误位置并直接退出。`base_opml` 与所有 prompt 路径相对 `config.yaml` 解析，也会在初始化时检查是否可读。

### sources - 订阅源管理

| 字段 | 类型 | 说明 |
|------|------|------|
| `base_opml` | string | 基础 OPML 文件路径，启动时必须存在 |
| `sync.enabled` | boolean | 是否启用远端 OPML 同步 |
| `sync.urls` | array | 远端 OPML 地址数组，每周拉取后合并去重 |
| `sync.cron` | string | RSS 源列表同步 cron |
| `sync.backup` | boolean | 替换前是否生成 `.bak` 备份 |
| `sync.timeout` | number | 单个远端 OPML 请求超时时间，单位秒 |
| `sync.title` | string | 写入生成 OPML 的标题 |
| `add` | array | 自定义添加的 RSS 源，结构为 `{title, xmlUrl, category}` |
| `block` | array | 手动屏蔽的 RSS 源，按 `xmlUrl` 精确匹配 |
| `block_domains` | array | 域名屏蔽，支持 `*.substack.com` 这类通配符 |

`sources.sync` 会把多个远端 OPML 合并去重后写入 `resources/rss.opml`。启用后，程序启动时会先同步一次，并继续按 `sync.cron` 定时同步。只有所有远端 OPML 都成功解析时才会替换现有文件；如果同步失败，抓取流程继续使用已有 OPML。`sources.add`、`sources.block` 和 `sources.block_domains` 仍会在生成后的 OPML 之上继续生效。

当前 `sources.block` 还屏蔽 `http://engineering.khanacademy.org/rss` 和 `https://browser.engineering/rss.xml`，按 OPML 中的 `xmlUrl` 精确匹配，避免发布日期无效或缺失的旧条目反复进入评分。

### filter - 内容过滤

| 字段 | 类型 | 说明 |
|------|------|------|
| `min_score` | number | 定时汇总最低评分阈值（当前配置为 `75`），同步注入批量评分 prompt 仅输出不低于该分数的条目 |
| `hot_threshold` | number | 即时推送阈值 |
| `context_days` | number | 汇总和即时推送查重时读取的近期天数 |
| `keep_days` | number | `news-data/` 旧文件保留天数 |
| `push_context_days` | number | 定时汇总读取历史推送标题的天数 |
| `no_content_marker` | string | LLM 判定无新内容时返回的标记 |

### dedupe - 去重配置

| 字段 | 类型 | 说明 |
|------|------|------|
| `fuzzy_enabled` | boolean | 是否启用内容模糊去重 |
| `content_threshold` | number | 模糊去重相似度阈值，范围 `0-100` |
| `rejected_ttl_hours` | PositiveInt | 必填的被拒链接有效期，单位小时；当前配置为 `168`（7 天），缺失或非正整数会校验失败 |

评分成功批次中未返回结果的条目，以及评分结果的 domain 未配置的条目，其归一化链接（剥离 `#fragment` 与常见追踪参数）会在评分完成时记为被拒；评分失败批次和已入库条目不记录。已入库精确去重会读取最近 `filter.keep_days` 天的 `fetch-*.json`，避免无发布日期源跨天重复抓取；原始 `entry.link` 仍原样保存。有效期内的被拒链接在去重前跳过，不评分也不入库，跳过数与精确、模糊去重分开记录。距被拒时间达到或超过有效期时删除记录，重新评分后再次被拒会刷新时间。记录仅保存在进程内存中，重启后清空，不改变 fetch 文件结构。

### schedule - 调度配置

| 字段 | 类型 | 说明 |
|------|------|------|
| `fetch_interval_minutes` | number | RSS 抓取间隔，单位分钟 |
| `fetch_lookback_minutes` | number | 抓取回看窗口，必须不小于抓取间隔，用于降低 RSS 延迟漏读 |
| `push_cron` | array | 定时推送 cron 表达式数组 |
| `timezone_hours` | number | 展示和归档使用的时区偏移，`8` 表示 UTC+8 |

配置示例中的推送时间：

| 表达式 | 含义 |
|--------|------|
| `0 8 * * *` | 每天 08:00 |
| `40 16 * * *` | 每天 16:40 |

cron 格式：`minute hour day month weekday`。

### fetch - 抓取配置

| 字段 | 类型 | 说明 |
|------|------|------|
| `max_workers` | number | 并发抓取 RSS 源数量 |
| `timeout` | number | 单个 RSS 请求超时时间，单位秒 |

### llm - 大语言模型配置

| 字段 | 类型 | 说明 |
|------|------|------|
| `provider` | string | 供应商标识；当前调用统一走 OpenAI 兼容接口 |
| `models` | mapping | 档位 `low` / `medium` / `high` 到主模型名；三档必须齐全 |
| `fallback` | mapping | 可选的独立兜底端点，三档共用，不进 `models` |
| `fallback.model` | string | 兜底模型名 |
| `fallback.baseUrl` | string | 兜底 OpenAI 兼容接口地址，不包含 `/chat/completions` |
| `fallback.apiKeyName` | string | 兜底 API Key 所在环境变量名 |
| `baseUrl` | string | OpenAI 兼容接口地址，不包含 `/chat/completions` |
| `apiKeyName` | string | API Key 所在环境变量名 |
| `max_prompt_chars` | number | 单个评分批次 prompt 最大字符数；当前配置为 `60000`（单条正文清洗后截断至 `1000` 字符） |
| `max_concurrent_batches` | number | 批量评分最大并发批次数 |
| `max_retries` | number | 主模型请求的总尝试次数，包含首次请求 |
| `startup_timeout_seconds` | number | 启动 LLM 可用性检查超时时间，单位秒 |
| `prompts.score_batch` | string | 批量评分 prompt 路径 |
| `prompts.domains` | mapping | 所有声明的领域均启用；映射声明顺序决定处理和推送顺序，每项配置领域归类、评分和汇总 prompt 路径，`immediate_push` 可选，未配置的领域不做即时推送；`domain_standard` 与 `score_standard` 在运行时按领域拼入 `score_batch` |

主模型发生 `asyncio.TimeoutError` 或 `aiohttp.ClientError` 时，沿用可重试 HTTP 状态码的 `max_retries` 与指数退避策略；尝试耗尽后，允许兜底且配置了 `llm.fallback` 时请求该端点一次。兜底超时或网络异常不会重试；`401`、`404` 等不可重试状态码仍直接结束主模型尝试。当请求目标为 `openrouter.ai` 时，系统会自动附加 `provider: {"sort": "price"}` 价格优先路由；批量评分还会把静态规则拆入 `system` 消息，同一轮抓取共用 `session_id` 并先跑第 1 批预热缓存，再并发其余批次。评分、即时快讯和汇总的失败文本统一为 `异常类型名: 消息`，即时快讯和汇总的异常通知复用日志中的错误文本。

### push - 推送平台配置

| 字段 | 类型 | 说明 |
|------|------|------|
| `discord.enabled` | boolean | 是否启用 Discord 推送 |
| `discord.apiKeyName` | string | Discord Webhook 环境变量名 |
| `feishu.enabled` | boolean | 是否启用飞书推送 |
| `feishu.apiKeyName` | string | 飞书 Webhook 环境变量名 |
| `gmail.enabled` | boolean | 是否启用 Gmail SMTP 推送 |
| `gmail.usernameKeyName` | string | Gmail 发件账号环境变量名 |
| `gmail.passwordKeyName` | string | Gmail App Password 环境变量名 |
| `gmail.toKeyName` | string | 收件人邮箱环境变量名，值支持逗号分隔多个地址 |
| `gmail.fromName` | string | 发件人显示名称 |

Gmail 会发送 `multipart/alternative` 邮件：纯文本部分保留 Markdown，HTML 部分渲染为可读邮件正文。SMTP 端点固定为 `smtp.gmail.com:587`（STARTTLS），不通过配置暴露。

## 工作流程

```mermaid
flowchart TD
    A["RSS 源"] --> B["Fetch Loop"]
    B --> C["HTML 转 Markdown"]
    C --> D["LLM 分领域批量评分"]
    D --> E["news-data/fetch-*.json"]
    D --> F{"已配置 immediate_push 且 score >= hot_threshold?"}
    F -->|是| G["生成即时快讯"]
    G --> H["推送到启用平台"]
    G --> I["news-data/notify/<domain>/notify-*.md"]
    E --> J["Push Loop"]
    J --> K["按 domain 收集高分条目"]
    K --> L["加载历史标题查重"]
    L --> M["生成 domain 专属汇总"]
    M --> H
    M --> N["news-data/push/<domain>/push-*.md"]
```

## 数据文件

### `news-data/fetch-*.json`

```json
{
  "meta": { "date": "2026-05-26" },
  "entries": [
    {
      "title": "Sample model release",
      "link": "https://example.com/model-release",
      "published": "2026-05-26T08:10:00+08:00",
      "fetched_at": "2026-05-26T08:30:05+08:00",
      "source": "Example Feed",
      "content": "...",
      "tags": ["模型", "发布"],
      "domain": "AI",
      "score": 88,
      "summary": "某模型发布并公布关键能力。"
    }
  ]
}
```

### `news-data/notify/<domain>/notify-*.md`

即时推送按 domain 和日期追加保存，每个推送块包含 `pushTime` 与 `domain` frontmatter，并用 `------` 分隔。

### `news-data/push/<domain>/push-*.md`

```markdown
---
pushDate: "2026-05-26T16:40:05+08:00"
domain: "AI"
sourceCount: 8
totalEntries: 8
---

# AI Daily AI精选 | 2026-05-26
```

## 测试

运行主流程轻量测试：

```bash
pytest tests/test_flow.py -v
```

`tests/test_flow.py` 默认读取根目录 `config.yaml`，覆盖配置校验、非法配置退出、RSS 源合并、HTML 转 Markdown、fake LLM 评分、domain digest、存储筛选和 Gmail 邮件构建。

真实 RSS、LLM 和推送调试默认关闭。需要调试时直接修改 `tests/test_flow.py` 顶部开关：

```python
RUN_REAL_RSS_FETCH = True
RUN_REAL_LLM_SCORE = True
RUN_REAL_LLM_DIGEST = True
RUN_REAL_PUSH = True
DEBUG_DOMAIN = "AI"
```

### 用指定 fetch 文件跑汇总推送

`run_push_job_with_fetch_file(fetch_file, monkeypatch, data_dir)` 把任意 fetch JSON 复制到临时目录，重写 `fetched_at` 让全部条目进入待推送集合，再执行一次完整 `run_push_job()`，返回生成的 push 文件路径。fetch 读取、push 写入都隔离在 `data_dir`，不会污染 `news-data/`。

调试真实 digest 时改 `tests/test_flow.py` 顶部：

```python
DEBUG_FETCH_FILE = "news-data/fetch-2026-08-16.json"
RUN_REAL_PUSH_JOB = True
```

只有 `RUN_REAL_PUSH = True` 时才会真正发送到推送平台，否则推送内容仅打印到控制台。

## 扩展指南

### 添加 RSS 源

```yaml
sources:
  base_opml: resources/rss.opml
  sync:
    enabled: true
    cron: "0 4 * * 0"
    urls:
      - https://raw.githubusercontent.com/JackyST0/awesome-rsshub-routes/main/feeds.opml
  add:
    - title: OpenAI News
      xmlUrl: https://openai.com/news/rss.xml
      category: AI
```

### 添加新的领域

1. 在 `prompts/score/<domain>/domain_standard.md` 写领域归类标准，在 `prompts/score/<domain>/score_standard.md` 写评分标准。
2. 在 `prompts/digest/<domain>/digest.md` 写该领域的汇总 prompt。
3. 需要即时推送时，在 `prompts/immediate/<domain>/immediate_push.md` 写该领域的即时推送 prompt。
4. 在 `config.yaml` 的 `llm.prompts.domains` 增加以领域名为键的映射项，配置 `domain_standard`、`score_standard`、`digest`，需要即时推送时再配置 `immediate_push`。

### 添加新的推送平台

1. 在 `src/push/` 创建新平台文件，继承 `PushPlatform`。
2. 实现 `validate_config()` 和 `send()`。
3. 在 `src/push/__init__.py` 的 `create_platform()` 中注册。

### 修改评分逻辑

- 通用评分输出格式：`prompts/score/score_batch.md`
- AI 领域归类标准：`prompts/score/ai/domain_standard.md`
- AI 评分标准：`prompts/score/ai/score_standard.md`
- 投资领域归类标准：`prompts/score/investment/domain_standard.md`
- 投资评分标准：`prompts/score/investment/score_standard.md`
- 变现领域归类标准：`prompts/score/monetization/domain_standard.md`
- 变现评分标准：`prompts/score/monetization/score_standard.md`

## 常见问题

### 如何只抓取不推送？

把所有推送平台的 `enabled` 改为 `false`。抓取结果仍会写入 `news-data/fetch-*.json`。

### LLM API 配额不足怎么办？

- 增大 `schedule.fetch_interval_minutes`
- 减小 `fetch.max_workers`
- 减小 `llm.max_concurrent_batches`
- 提高 `filter.min_score`，减少定时汇总内容

### 即时推送没有触发？

检查：

1. 该领域是否配置了 `immediate_push`。
2. `filter.hot_threshold` 是否过高。
3. 抓取结果中是否有条目的 `score` 达到阈值。
4. 推送内容是否被 LLM 判定为重复并返回 `[NO_NEW_CONTENT]`。
5. 推送平台是否启用且环境变量存在。

### 定时推送没有收到？

检查：

1. `schedule.push_cron` 是否有效。
2. `schedule.timezone_hours` 是否符合你的时区。
3. `news-data/push/<domain>/` 下是否生成了 Markdown 文件。
4. 日志中是否出现推送平台错误。

## 目录结构

```text
ai-daily/
├── src/
│   ├── main.py          # 入口 + fetch/push 双循环
│   ├── config.py        # 配置模型与校验、OPML 解析、源合并
│   ├── fetcher.py       # RSS 抓取
│   ├── llm.py           # LLM 评分、即时推送、domain 汇总
│   ├── processor.py     # HTML 转 Markdown
│   ├── storage.py       # JSON/Markdown 数据读写
│   └── push/
│       ├── base.py
│       ├── discord.py
│       ├── feishu.py
│       └── gmail.py
├── prompts/
│   ├── immediate/
│   │   ├── ai/immediate_push.md
│   │   └── investment/immediate_push.md
│   ├── score/
│   │   ├── score_batch.md
│   │   ├── ai/domain_standard.md
│   │   ├── ai/score_standard.md
│   │   ├── investment/domain_standard.md
│   │   ├── investment/score_standard.md
│   │   ├── monetization/domain_standard.md
│   │   └── monetization/score_standard.md
│   └── digest/
│       ├── ai/digest.md
│       ├── investment/digest.md
│       └── monetization/digest.md
├── tests/
│   └── test_flow.py
├── resources/
│   └── rss.opml
├── config.yaml
├── docker-compose.yml
├── Dockerfile
└── requirements.txt
```

## RSS 源说明

`resources/rss.opml` 包含约 420 个订阅源，初始整理自 [ginobefun/BestBlogs](https://github.com/ginobefun/BestBlogs)。你可以通过 `sources.add`、`sources.block` 和 `sources.block_domains` 在不修改 OPML 的情况下增删源。

## License

MIT License - see [LICENSE](LICENSE) file for details.
