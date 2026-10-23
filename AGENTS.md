# AI 每日资讯推送系统

AI 驱动的 RSS 新闻聚合与分领域推送系统，支持 400+ 信息源，使用 LLM 批量评分筛选，按 domain 生成 AI / Investment 等汇总，并推送到 Discord/飞书/Gmail。

当前阶段：MVP 已完成，支持 RSS 抓取、HTML 转 Markdown、分领域 LLM 评分、即时推送、定时汇总、Gmail SMTP 和本地归档。

## 技术栈

- 语言：Python 3.10+
- 框架：asyncio
- 依赖：feedparser, aiohttp, croniter, markdownify, markdown, python-dotenv, pyyaml, pydantic
- 构建：pip
- 测试：pytest（`pip install -r requirements-dev.txt` 后运行 `pytest -q`）

## 开发规则
- 任何代码改动如果与 docs/ 下的文档不一致，必须同步更新对应文档
- 产品决策变更（功能取舍、交互调整、设计修改）和任务进度写入 docs/plan.md 的 `## 技术决策` 和 `## 开发进度`
- 不确定的产品问题先问用户，不要自行决定
- 敏感信息（API Keys、Webhook URLs）通过环境变量管理，不硬编码
- config 有更新需要即时更新对应文档 `docs/tech-spec.md` 中的`## 配置详解`
- 新增或修改 domain prompt 时，同步更新 README 和技术规格中的 prompt 路径说明
- 当需要增加兼容性代码的时候，先询问用户是否需要
- 测试只保留核心逻辑，供改代码后自检：
    - 修改 `src/` 后运行 `pytest -q`
    - 有意改变行为时同步更新对应测试，不为日志格式、请求参数等细节新增测试
    - 测试失败且无法判断是代码 bug 还是测试过期时，先询问用户，不要擅自把代码改回去迎合测试
- 代码生成规范:
    - 代码美观、精简与易读性是优先级最高
    - 不需要考虑特别极端的情况
    - 遵守Python代码规范
- 对 `/prompts` 中的提示词修改规范：
  - 对生成内容的同一种要求只需要声明一次
  - 修改不能像打补丁一样禁止生成以往错误的内容，而应该是修改成明确的要求

## 文档索引

- 使用说明 → [README.md](README.md)
- 技术架构 → [docs/tech-spec.md](docs/tech-spec.md)