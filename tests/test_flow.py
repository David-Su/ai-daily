import asyncio
import json
import logging
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
load_dotenv(ROOT / ".env")

from src import config as config_module
from src.config import (
    AppConfig,
    LLMConfig,
    ModelTier,
    SourcesConfig,
    get_timezone,
    get_config,
    initialize_config,
    load_config,
    merge_sources,
)
from src.llm import (
    compose_digest,
    generate_immediate_push,
    score_batch,
)
from src.main import (
    collect_entries_for_domain_pushes,
    get_domain_order,
    run_fetch_job,
    sort_domains,
)
from src.processor import html_to_markdown
from src.push.gmail import GmailPlatform
from src.source_sync import dedupe_feeds, parse_opml_feeds, write_opml
from src.storage import (
    add_entry_dedupe_keys,
    append_entries,
    get_fetch_file,
    get_notify_file,
    get_push_file,
    load_recent_push_titles,
    is_duplicate_entry,
    find_rapidfuzz_duplicate_entry,
    load_existing_dedupe_keys,
    load_recent_notify_titles,
    read_entries,
    save_fetch_file,
    save_notify_file,
)


CONFIG_PATH = ROOT / "config.yaml"


def _config():
    """返回当前测试已初始化的全局配置。"""
    return get_config()


@pytest.fixture(autouse=True)
def initialized_app_config():
    """每个测试独立初始化一次全局 AppConfig。"""
    import src.main as main_module

    config_module._reset_config_for_tests()
    main_module._rejected_links.clear()
    initialize_config(str(CONFIG_PATH))
    yield
    main_module._rejected_links.clear()
    config_module._reset_config_for_tests()


def _install_config(config: AppConfig) -> AppConfig:
    """将测试专用配置安装到全局单例。"""
    config_module._app_config = config
    return config


def _llm_config(**overrides) -> LLMConfig:
    """构造测试用 LLMConfig，只覆盖当前用例关心的字段。"""
    data = _config().llm.model_dump()
    data.update(overrides)
    return LLMConfig.model_validate(data)


def _fallback_endpoint(**overrides) -> dict:
    data = {
        "model": "backup-model",
        "baseUrl": "https://fallback.example.com/v1",
        "apiKeyName": "TEST_FALLBACK_API_KEY",
    }
    data.update(overrides)
    return data


def _install_llm_http(monkeypatch, replies, **llm_overrides):
    """安装 HTTP 桩，响应队列或函数可返回 (status, body) 或异常。"""
    import aiohttp
    import src.llm as llm_module

    requests = []
    queue = None if callable(replies) else list(replies)
    overrides = dict(llm_overrides)
    overrides.setdefault("fallback", None)

    class FakeResponse:
        def __init__(self, status, body):
            self.status = status
            self._body = body

        async def text(self):
            return self._body if isinstance(self._body, str) else "error"

        async def json(self):
            if isinstance(self._body, dict):
                return self._body
            return {"choices": [{"message": {"content": self._body}}]}

    class FakeRequest:
        def __init__(self, response):
            self._response = response

        async def __aenter__(self):
            if isinstance(self._response, BaseException):
                raise self._response
            return self._response

        async def __aexit__(self, exc_type, exc, traceback):
            return False

    class FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, traceback):
            return False

        def post(self, *args, **kwargs):
            requests.append((args, kwargs))
            model = kwargs["json"]["model"]
            reply = replies(model) if queue is None else queue.pop(0)
            if isinstance(reply, BaseException):
                return FakeRequest(reply)
            status, body = reply
            return FakeRequest(FakeResponse(status, body))

    async def no_wait(_):
        return None

    monkeypatch.setitem(
        sys.modules,
        "aiohttp",
        SimpleNamespace(ClientSession=FakeSession, ClientError=aiohttp.ClientError),
    )
    monkeypatch.setattr(llm_module.asyncio, "sleep", no_wait)
    custom_llm = _llm_config(
        baseUrl="https://example.com/v1",
        apiKeyName="TEST_LLM_API_KEY",
        **overrides,
    )
    monkeypatch.setenv("TEST_LLM_API_KEY", "test-key")
    if custom_llm.fallback is not None:
        monkeypatch.setenv(custom_llm.fallback.apiKeyName, "fallback-key")
    _install_config(_config().model_copy(update={"llm": custom_llm}))
    return requests, custom_llm


def _sources_config(**overrides) -> SourcesConfig:
    """构造测试用 SourcesConfig，未指定的字段用最小合法值填充。"""
    sync = {
        "enabled": False,
        "cron": "0 4 * * 0",
        "backup": False,
        "timeout": 30,
        "title": "AI Daily RSS Sources",
        "urls": [],
    }
    sync.update(overrides.pop("sync", {}))
    data = {
        "base_opml": "resources/rss.opml",
        "sync": sync,
        "add": [],
        "block": [],
        "block_domains": [],
    }
    data.update(overrides)
    return SourcesConfig.model_validate(data)


def _app_config_with_sources(**overrides) -> AppConfig:
    """基于真实 config.yaml 替换 sources，用于只关心 sources 的测试。"""
    return _config().model_copy(update={"sources": _sources_config(**overrides)})


def _domain(config):
    """选择测试用 domain：取配置里的第一个活跃 domain。"""
    return next(iter(config.llm.prompts.domains))


def _sample_entries(domain):
    """构造两条最小新闻样本，用于测试评分、digest 和推送筛选流程。"""
    now = datetime.now(timezone.utc).isoformat()
    return [
        {
            "title": "Sample model release",
            "link": "https://example.com/model-release",
            "published": now,
            "fetched_at": now,
            "source": "Example Feed",
            "content": "A new model was released with useful benchmark details.",
            "tags": [],
            "domain": domain,
            "score": 0,
            "summary": "",
        },
        {
            "title": "Sample funding news",
            "link": "https://example.com/funding-news",
            "published": now,
            "fetched_at": now,
            "source": "Example Feed",
            "content": "A company raised funding for AI infrastructure.",
            "tags": [],
            "domain": domain,
            "score": 0,
            "summary": "",
        },
    ]


async def run_push_job_with_fetch_file(
    fetch_file: str,
    monkeypatch,
    data_dir: str,
    restamp: bool = True,
) -> list[str]:
    """用指定 fetch 文件跑一遍 run_push_job，输入输出都隔离在 data_dir 下。

    Args:
        fetch_file: fetch JSON 路径，相对路径按仓库根目录解析。
        monkeypatch: pytest fixture，用于把主流程的读写重定向到 data_dir。
        data_dir: 临时数据目录，承载 fetch 副本和生成的 push 文件。
        restamp: 把 fetched_at 改写为当前时间，让历史条目也进入待推送集合。

    Returns:
        本次生成的 push 文件路径列表。
    """
    import src.main as main_module

    source = Path(fetch_file)
    if not source.is_absolute():
        source = ROOT / source
    entries = read_entries(str(source))
    print(f"📄 读取 {source} | {len(entries)} 条")

    now = datetime.now(get_timezone())
    if restamp:
        for entry in entries:
            entry["fetched_at"] = now.isoformat()

    save_fetch_file(
        get_fetch_file(now.date(), data_dir),
        {"date": now.date().isoformat()},
        entries,
    )

    push_files: list[str] = []

    def fake_get_push_file(**kwargs):
        push_file = get_push_file(data_dir=data_dir, **kwargs)
        push_files.append(push_file)
        return push_file

    async def fake_send_to_platforms(content, title=None):
        print(f"\n--- send_to_platforms | title={title} ---\n{content}\n")

    monkeypatch.setattr(
        main_module,
        "collect_entries_for_domain_pushes",
        lambda **_kwargs: collect_entries_for_domain_pushes(data_dir=data_dir),
    )
    monkeypatch.setattr(
        main_module,
        "load_recent_push_titles",
        lambda **kwargs: load_recent_push_titles(data_dir=data_dir, **kwargs),
    )
    monkeypatch.setattr(main_module, "get_push_file", fake_get_push_file)
    monkeypatch.setattr(main_module, "send_to_platforms", fake_send_to_platforms)

    await main_module.run_push_job()
    return push_files


@pytest.mark.asyncio
async def test_run_push_job_from_fetch_file(tmp_path, monkeypatch):
    """用 fake LLM 验证 fetch 文件能驱动完整 run_push_job 并落盘 push 文件。"""
    import src.main as main_module

    domain = _domain(_config())
    entries = _sample_entries(domain)
    entries[0]["score"] = 88
    entries[1]["score"] = 75

    fetch_file = tmp_path / "fetch-input.json"
    save_fetch_file(str(fetch_file), {"date": "2026-08-16"}, entries)

    async def fake_compose_digest(to_push, context, recent_push_context="", domain=None):
        return f"# Digest {domain}\n\n- {len(to_push)} 条待推送"

    monkeypatch.setattr(main_module, "compose_digest", fake_compose_digest)

    push_files = await run_push_job_with_fetch_file(
        str(fetch_file), monkeypatch, data_dir=str(tmp_path / "data")
    )

    assert len(push_files) == 1
    content = Path(push_files[0]).read_text(encoding="utf-8")
    assert f'domain: "{domain}"' in content
    assert f"# Digest {domain}" in content


def test_config_interface_and_prompt_files():
    """验证 config.yaml 能通过模型校验，并检查当前启用 domain 的 prompt 文件都可访问。"""
    config = _config()

    prompts = config.llm.prompts
    assert Path(prompts.score_batch).exists()

    assert list(prompts.domains) == ["AI", "Investment", "Monetization"]
    for domain_config in prompts.domains.values():
        assert Path(domain_config.domain_standard).exists()
        assert Path(domain_config.score_standard).exists()
        assert Path(domain_config.digest).exists()
        if domain_config.immediate_push:
            assert Path(domain_config.immediate_push).exists()
    assert prompts.domains["Monetization"].immediate_push is None


def test_load_config_rejects_incomplete_domain_prompt_mapping(tmp_path, caplog):
    raw = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8"))
    del raw["llm"]["prompts"]["domains"]["AI"]["digest"]
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")

    with caplog.at_level(logging.ERROR):
        with pytest.raises(SystemExit):
            load_config(str(path))

    assert "llm.prompts.domains.AI.digest" in caplog.text


def test_domain_without_immediate_push_passes_validation(tmp_path):
    from src.config import _validate_local_resources

    raw = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8"))
    del raw["llm"]["prompts"]["domains"]["AI"]["immediate_push"]
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")

    config = _validate_local_resources(load_config(str(path)), ROOT)

    assert config.llm.prompts.domains["AI"].immediate_push is None


def test_declared_domain_order_controls_processing_order():
    assert get_domain_order() == ["AI", "Investment", "Monetization"]
    assert sort_domains(["Monetization", "Investment", "AI"]) == [
        "AI", "Investment", "Monetization"
    ]


@pytest.mark.parametrize(
    "content",
    [
        pytest.param(None, id="missing_file"),
        pytest.param("filter: [", id="invalid_yaml"),
        pytest.param("- a\n- b\n", id="not_a_mapping"),
        pytest.param("filter: {}\n", id="missing_sections"),
    ],
)
def test_load_config_exits_on_unusable_config(tmp_path, caplog, content):
    """配置缺失或非法时立即退出，并记录错误日志。"""
    path = tmp_path / "config.yaml"
    if content is not None:
        path.write_text(content, encoding="utf-8")

    with caplog.at_level(logging.ERROR):
        with pytest.raises(SystemExit) as exc_info:
            load_config(str(path))

    assert exc_info.value.code == 1
    assert "配置加载失败" in caplog.text


def test_load_config_rejects_illegal_field_values(tmp_path, caplog):
    """字段值越界时报错并指出具体位置。"""
    raw = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8"))
    raw["filter"]["min_score"] = 120
    raw["schedule"]["push_cron"] = ["not a cron"]
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")

    with caplog.at_level(logging.ERROR):
        with pytest.raises(SystemExit):
            load_config(str(path))

    assert "filter.min_score" in caplog.text
    assert "schedule.push_cron" in caplog.text


@pytest.mark.asyncio
async def test_call_llm_retries_cloudflare_524(monkeypatch):
    """524 后应重试，并使用后续成功响应。"""
    import src.llm as llm_module

    statuses = [524, 200]
    requests = []

    class FakeResponse:
        def __init__(self, status):
            self.status = status

        async def text(self):
            return "timeout"

        async def json(self):
            return {"choices": [{"message": {"content": "retry succeeded"}}]}

    class FakeRequest:
        async def __aenter__(self):
            return FakeResponse(statuses.pop(0))

        async def __aexit__(self, exc_type, exc, traceback):
            return False

    class FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, traceback):
            return False

        def post(self, *args, **kwargs):
            requests.append((args, kwargs))
            return FakeRequest()

    async def no_wait(_):
        return None

    monkeypatch.setenv("TEST_LLM_API_KEY", "test-key")
    monkeypatch.setitem(
        sys.modules, "aiohttp", SimpleNamespace(ClientSession=FakeSession)
    )
    monkeypatch.setattr(llm_module.asyncio, "sleep", no_wait)

    custom_llm = _llm_config(
        baseUrl="https://example.com/v1",
        apiKeyName="TEST_LLM_API_KEY",
        max_retries=2,
    )
    _install_config(_config().model_copy(update={"llm": custom_llm}))
    result = await llm_module.call_llm("test prompt", ModelTier.MEDIUM)

    assert result == "retry succeeded"
    assert len(requests) == 2
    # 重试不跨档：两次请求都用 medium 档模型
    sent_models = [kwargs["json"]["model"] for _, kwargs in requests]
    assert sent_models == [custom_llm.models[ModelTier.MEDIUM]] * 2


def _distinct_tier_models():
    return {
        ModelTier.LOW: "low-model",
        ModelTier.MEDIUM: "medium-model",
        ModelTier.HIGH: "high-model",
    }


@pytest.mark.asyncio
async def test_call_llm_skips_fallback_when_primary_succeeds(monkeypatch, capsys):
    import src.llm as llm_module

    requests, _ = _install_llm_http(
        monkeypatch,
        [(200, "primary ok")],
        models=_distinct_tier_models(),
        fallback=_fallback_endpoint(),
        max_retries=2,
    )

    result = await llm_module.call_llm("test prompt", ModelTier.MEDIUM)

    sent_models = [kwargs["json"]["model"] for _, kwargs in requests]
    sent_urls = [args[0] for args, _ in requests]
    assert result == "primary ok"
    assert sent_models == ["medium-model"]
    assert all("fallback.example.com" not in url for url in sent_urls)
    assert "兜底" not in capsys.readouterr().out


@pytest.mark.asyncio
async def test_call_llm_falls_back_once_after_retryable_exhausted(monkeypatch, capsys):
    import src.llm as llm_module

    requests, custom_llm = _install_llm_http(
        monkeypatch,
        [(500, "boom"), (500, "boom"), (200, {
            "choices": [{"message": {"content": "fallback ok"}}],
            "usage": {"total_tokens": 7},
        })],
        models=_distinct_tier_models(),
        fallback=_fallback_endpoint(),
        max_retries=2,
    )

    result = await llm_module.call_llm("test prompt", ModelTier.MEDIUM)

    sent_models = [kwargs["json"]["model"] for _, kwargs in requests]
    urls = [args[0] for args, _ in requests]
    auths = [kwargs["headers"]["Authorization"] for _, kwargs in requests]
    assert result == "fallback ok"
    assert sent_models == ["medium-model", "medium-model", "backup-model"]
    assert sent_models[-1] != custom_llm.models[ModelTier.LOW]
    assert urls[-1] == "https://fallback.example.com/v1/chat/completions"
    assert urls[0] != urls[-1]
    assert auths[0] != auths[-1]
    log = capsys.readouterr().out
    assert "medium" in log and "medium-model" in log and "backup-model" in log
    assert "https://example.com/v1" in log
    assert "https://fallback.example.com/v1" in log
    assert [line for line in log.splitlines() if "LLM usage |" in line] == [
        '📊 LLM usage | tier=medium | model=backup-model | usage={"total_tokens":7}'
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "task, expected_tier",
    [
        ("score", ModelTier.LOW),
        ("immediate", ModelTier.LOW),
        ("digest", ModelTier.MEDIUM),
    ],
)
async def test_call_sites_use_expected_model_tier(monkeypatch, task, expected_tier):
    """三个调用点各自按约定档位取模型：评分与快讯用 low，汇总用 medium。"""
    import src.llm as llm_module

    config = _config()
    domain = _domain(config)
    entries = _sample_entries(domain)
    entries[0]["score"] = 95
    entries[0]["summary"] = "Release summary"
    captured = {}

    async def fake_call_llm(prompt, tier, response_format=None):
        captured["tier"] = tier
        if response_format:
            return json.dumps({"items": []})
        return "# Content"

    monkeypatch.setattr(llm_module, "call_llm", fake_call_llm)
    monkeypatch.setattr(llm_module, "_count_digest_tokens", lambda prompt: 0)

    if task == "score":
        await score_batch(entries)
    elif task == "immediate":
        await generate_immediate_push([entries[0]], domain=domain)
    else:
        await compose_digest([entries[0]], [], domain=domain)

    assert captured["tier"] is expected_tier
    # 档位映射到配置中该档的模型名
    assert config.llm.model_for(captured["tier"]) == config.llm.models[expected_tier]


@pytest.mark.parametrize(
    "mutate, expected_error",
    [
        (lambda llm: llm.update(model="gpt-5.6-luna"), "Extra inputs are not permitted"),
        (lambda llm: llm["models"].pop("high"), "缺少模型档位: high"),
        (lambda llm: llm["models"].update(low="  "), "at least 1 character"),
        (lambda llm: llm["models"].update(ultra="x"), "'low', 'medium' or 'high'"),
    ],
    ids=["legacy_model_field", "missing_tier", "blank_model_name", "unknown_tier"],
)
def test_llm_config_rejects_invalid_tier_configurations(mutate, expected_error):
    """旧的单一模型字段、缺档、空模型名和未知档位都必须校验失败。"""
    from pydantic import ValidationError

    raw = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8"))
    mutate(raw["llm"])

    with pytest.raises(ValidationError) as excinfo:
        AppConfig.model_validate(raw)

    assert expected_error in str(excinfo.value)


def test_sources_merge_and_html_processing():
    """验证 RSS 源合并、去重、屏蔽配置，以及 HTML 到 Markdown 的基础转换。"""
    config = _config()
    sources = merge_sources()

    assert sources
    urls = [source["xmlUrl"] for source in sources]
    assert len(urls) == len(set(urls))

    blocked_urls = {item.xmlUrl for item in config.sources.block}
    assert blocked_urls.isdisjoint(urls)

    markdown = html_to_markdown(
        '<p>Hello <a href="more.html">more</a></p><img src="img.png">',
        "https://example.com/articles/start",
    )
    assert "[more](https://example.com/articles/more.html)" in markdown
    assert "![](https://example.com/articles/img.png)" in markdown


def test_source_sync_opml_parse_dedupe_and_write(tmp_path):
    """验证远端 OPML 解析、跨源去重和写回后仍能被现有 merge_sources 读取。"""
    opml = """<?xml version="1.0" encoding="UTF-8"?>
<opml version="2.0">
  <body>
    <outline text="AI">
      <outline text="Feed A" title="Feed A" type="rss" xmlUrl="https://example.com/a.xml" />
      <outline text="Feed A Duplicate" title="Feed A Duplicate" type="rss" xmlUrl="https://example.com/a.xml" />
    </outline>
    <outline text="Feed B" type="rss" xmlUrl="https://example.com/b.xml" category="Tech" />
  </body>
</opml>
"""
    feeds = dedupe_feeds(parse_opml_feeds(opml))

    assert [feed["xmlUrl"] for feed in feeds] == [
        "https://example.com/a.xml",
        "https://example.com/b.xml",
    ]
    assert feeds[0]["category"] == "AI"

    target = tmp_path / "rss.opml"
    write_opml(
        str(target), feeds, backup=True, title="AI Daily RSS Sources"
    )

    _install_config(
        _app_config_with_sources(
            base_opml=str(target),
            add=[
                {
                    "title": "Manual",
                    "xmlUrl": "https://example.com/manual.xml",
                    "category": "Manual",
                }
            ],
            block=[{"xmlUrl": "https://example.com/b.xml"}],
        )
    )
    sources = merge_sources()

    assert [source["xmlUrl"] for source in sources] == [
        "https://example.com/a.xml",
        "https://example.com/manual.xml",
    ]


@pytest.mark.asyncio
async def test_score_step_with_fake_llm(monkeypatch):
    """用 fake LLM 测评分步骤，确认 LLM JSON 结果能按 link 合并回原始 entries。"""
    import src.llm as llm_module

    config = _config()
    domain = _domain(config)
    entries = _sample_entries(domain)

    async def fake_call_llm(prompt, tier, response_format=None):
        assert entries[0]["title"] in prompt
        assert response_format == {"type": "json_object"}
        return json.dumps(
            {
                "items": [
                    {
                        "id": 0,
                        "link": entries[0]["link"],
                        "tags": ["release"],
                        "domain": domain,
                        "score": 88,
                        "summary": "Release summary",
                    },
                    {
                        "id": 1,
                        "link": entries[1]["link"],
                        "tags": ["funding"],
                        "domain": domain,
                        "score": 71,
                        "summary": "Funding summary",
                    },
                ]
            }
        )

    monkeypatch.setattr(llm_module, "call_llm", fake_call_llm)

    scored, rejected = await score_batch(entries)

    assert scored[0]["score"] == 88
    assert scored[0]["domain"] == domain
    assert scored[1]["summary"] == "Funding summary"
    assert rejected == []


@pytest.mark.asyncio
@pytest.mark.parametrize("failed", [False, True], ids=["successful-empty", "failed"])
async def test_score_batch_distinguishes_failure_from_all_rejected(monkeypatch, failed):
    import src.llm as llm_module

    entries = _sample_entries(_domain(_config()))

    async def fake_call(*args, **kwargs):
        if failed:
            raise asyncio.TimeoutError()
        return '{"items":[]}'

    monkeypatch.setattr(llm_module, "call_llm", fake_call)

    assert await score_batch(entries) == (
        [], [] if failed else ["https://example.com/model-release", "https://example.com/funding-news"]
    )


@pytest.mark.asyncio
async def test_digest_step_with_fake_llm(monkeypatch):
    """用 fake LLM 测 digest 步骤，确认 domain prompt、待推送内容和近期上下文会进入调用链。"""
    import src.llm as llm_module

    config = _config()
    domain = _domain(config)
    entries = _sample_entries(domain)
    entries[0]["score"] = 88
    entries[0]["summary"] = "Release summary"

    async def fake_call_llm(prompt, tier):
        assert entries[0]["title"] in prompt
        assert "recent item" in prompt
        return "# Digest\n\n- Ready"

    monkeypatch.setattr(llm_module, "_count_digest_tokens", lambda prompt: 0)
    monkeypatch.setattr(llm_module, "call_llm", fake_call_llm)

    content = await compose_digest(
        [entries[0]],
        [entries[1]],
        recent_push_context="- recent item",
        domain=domain,
    )

    assert content.startswith("# Digest")


@pytest.mark.asyncio
async def test_immediate_push_uses_domain_prompt(monkeypatch):
    """确认即时推送会使用 domain 专属 prompt。"""
    import src.llm as llm_module

    config = _config()
    domains = config.llm.prompts.domains
    domain = "Investment" if "Investment" in domains else _domain(config)
    entries = _sample_entries(domain)
    entries[0]["score"] = 95

    async def fake_call_llm(prompt, tier):
        assert entries[0]["title"] in prompt
        assert "recent item" in prompt
        if domain == "Investment":
            assert "不构成投资建议" in prompt
        return "# Immediate\n\n- Ready"

    monkeypatch.setattr(llm_module, "call_llm", fake_call_llm)

    content, error = await generate_immediate_push(
        [entries[0]],
        recent_push_context="- recent item",
        domain=domain,
    )

    assert error is None
    assert content.startswith("# Immediate")


@pytest.mark.asyncio
async def test_fetch_job_excludes_unconfigured_domain_results(tmp_path, monkeypatch):
    import src.main as main_module

    configured_domain = _domain(_config())
    raw_entries = [
        {
            "title": "Configured entry",
            "link": "https://example.com/configured",
            "published": datetime.now(timezone.utc),
            "source": "Example",
            "content": "Configured content",
        },
        {
            "title": "Unknown entry",
            "link": "https://example.com/unknown",
            "published": datetime.now(timezone.utc),
            "source": "Example",
            "content": "Unknown content",
        },
    ]
    fetch_file = tmp_path / "fetch.json"

    async def fake_fetch_all_feeds(_sources, _cutoff):
        return raw_entries

    async def fake_score_batch(entries):
        return [
            {
                **entries[0],
                "domain": configured_domain,
                "score": 80,
                "summary": "Configured summary",
                "tags": [],
            },
            {
                **entries[1],
                "domain": "Unknown",
                "score": 80,
                "summary": "Unknown summary",
                "tags": [],
            },
        ], []

    monkeypatch.setattr(
        main_module,
        "merge_sources",
        lambda: [{"xmlUrl": "https://example.com/feed"}],
    )
    monkeypatch.setattr(main_module, "fetch_all_feeds", fake_fetch_all_feeds)
    monkeypatch.setattr(main_module, "score_batch", fake_score_batch)
    monkeypatch.setattr(main_module, "get_fetch_file", lambda: str(fetch_file))
    monkeypatch.setattr(main_module, "cleanup_old_files", lambda **_kwargs: None)

    await run_fetch_job()

    assert [entry["domain"] for entry in read_entries(str(fetch_file))] == [
        configured_domain
    ]


@pytest.mark.asyncio
async def test_fetch_job_skips_immediate_push_for_domain_without_prompt(
    tmp_path, monkeypatch
):
    import src.main as main_module

    config = _config()
    domains = dict(config.llm.prompts.domains)
    domain = next(iter(domains))
    domains[domain] = domains[domain].model_copy(update={"immediate_push": None})
    prompts = config.llm.prompts.model_copy(update={"domains": domains})
    llm = config.llm.model_copy(update={"prompts": prompts})
    _install_config(config.model_copy(update={"llm": llm}))

    raw_entry = {
        "title": "Hot entry",
        "link": "https://example.com/hot",
        "published": datetime.now(timezone.utc),
        "source": "Example",
        "content": "Hot content",
    }
    fetch_file = tmp_path / "fetch.json"

    async def fake_fetch_all_feeds(_sources, _cutoff):
        return [raw_entry]

    async def fake_score_batch(entries):
        return [
            {**entries[0], "domain": domain, "score": 100, "summary": "Hot", "tags": []}
        ], []

    async def fail_generate_immediate_push(*_args, **_kwargs):
        raise AssertionError("未配置 immediate_push 的 domain 不应生成即时推送")

    monkeypatch.setattr(
        main_module,
        "merge_sources",
        lambda: [{"xmlUrl": "https://example.com/feed"}],
    )
    monkeypatch.setattr(main_module, "fetch_all_feeds", fake_fetch_all_feeds)
    monkeypatch.setattr(main_module, "score_batch", fake_score_batch)
    monkeypatch.setattr(main_module, "get_fetch_file", lambda: str(fetch_file))
    monkeypatch.setattr(main_module, "cleanup_old_files", lambda **_kwargs: None)
    monkeypatch.setattr(main_module, "is_immediate_push_forbidden", lambda: False)
    monkeypatch.setattr(
        main_module, "generate_immediate_push", fail_generate_immediate_push
    )

    await run_fetch_job()

    assert [entry["domain"] for entry in read_entries(str(fetch_file))] == [domain]


def test_notify_titles_are_scoped_by_domain(tmp_path):
    """即时推送历史按 domain 读写，避免 AI 和 Investment 查重上下文混在一起。"""
    ai_file = get_notify_file(data_dir=str(tmp_path), domain="AI")
    investment_file = get_notify_file(data_dir=str(tmp_path), domain="Investment")

    save_notify_file(
        ai_file,
        "# 🚨 AI Daily 快讯 | 2026-05-26\n\n## 🔥 AI model release",
        domain="AI",
    )
    save_notify_file(
        investment_file,
        "# 🚨 AI Daily 投资快讯 | 2026-05-26\n\n## 🔥 Earnings surprise",
        domain="Investment",
    )

    ai_titles = load_recent_notify_titles(data_dir=str(tmp_path), domain="AI")
    investment_titles = load_recent_notify_titles(
        data_dir=str(tmp_path), domain="Investment"
    )

    assert "AI model release" in ai_titles
    assert "Earnings surprise" not in ai_titles
    assert "Earnings surprise" in investment_titles
    assert "AI model release" not in investment_titles


def test_storage_and_push_candidate_selection(tmp_path):
    """写入临时 fetch 文件后，验证主流程能按 domain、分数和时间筛出待推送与上下文。"""
    config = _config()
    domain = _domain(config)
    tz = get_timezone()
    now = datetime.now(tz)
    old_time = now - timedelta(days=2)

    entries = [
        {
            "title": "Fresh item",
            "link": "https://example.com/fresh",
            "published": now.isoformat(),
            "fetched_at": now.isoformat(),
            "source": "Example",
            "content": "Fresh content",
            "tags": ["fresh"],
            "domain": domain,
            "score": 80,
            "summary": "Fresh summary",
        },
        {
            "title": "Context item",
            "link": "https://example.com/context",
            "published": old_time.isoformat(),
            "fetched_at": old_time.isoformat(),
            "source": "Example",
            "content": "Context content",
            "tags": ["context"],
            "domain": domain,
            "score": 75,
            "summary": "Context summary",
        },
        {
            "title": "Low score item",
            "link": "https://example.com/low",
            "published": now.isoformat(),
            "fetched_at": now.isoformat(),
            "source": "Example",
            "content": "Low score content",
            "tags": [],
            "domain": domain,
            "score": 10,
            "summary": "",
        },
    ]

    fetch_file = get_fetch_file(now.date(), str(tmp_path))
    save_fetch_file(fetch_file, {"date": now.date().isoformat()}, entries)

    groups = collect_entries_for_domain_pushes(data_dir=str(tmp_path))

    assert [item["title"] for item in groups[domain]["to_push"]] == ["Fresh item"]
    assert [item["title"] for item in groups[domain]["context"]] == ["Context item"]


def test_fetch_dedupe_keys_cover_title_content_and_append(tmp_path):
    """验证 fetch 去重能覆盖 link、title、content，并能处理本批次内重复。"""
    now = datetime.now(get_timezone())
    yesterday = now - timedelta(days=1)
    today_file = get_fetch_file(now.date(), str(tmp_path))
    yesterday_file = get_fetch_file(yesterday.date(), str(tmp_path))

    save_fetch_file(
        today_file,
        {"date": now.date().isoformat()},
        [
            {
                "title": "Same Title",
                "link": "https://example.com/original",
                "content": "Same content body",
            }
        ],
    )
    save_fetch_file(
        yesterday_file,
        {"date": yesterday.date().isoformat()},
        [
            {
                "title": "Yesterday Title",
                "link": "https://example.com/yesterday",
                "content": "Yesterday content",
            }
        ],
    )

    keys = load_existing_dedupe_keys(today_file, threshold=24 * 60 + 1)

    assert keys == [
        {
            "link": "https://example.com/original",
            "title": "same title",
            "content": "same content body",
        },
        {
            "link": "https://example.com/yesterday",
            "title": "yesterday title",
            "content": "yesterday content",
        },
    ]
    assert is_duplicate_entry(
        {
            "title": " same   title ",
            "link": "https://example.com/new-title",
            "content": "Fresh body",
        },
        keys,
    )
    assert is_duplicate_entry(
        {
            "title": "Fresh title",
            "link": "https://example.com/new-content",
            "content": "same content body",
        },
        keys,
    )
    assert is_duplicate_entry(
        {
            "title": "Fresh title",
            "link": "https://example.com/yesterday",
            "content": "Fresh body",
        },
        keys,
    )

    fresh = {
        "title": "Fresh Title",
        "link": "https://example.com/fresh",
        "content": "Fresh body",
    }
    assert not is_duplicate_entry(fresh, keys)
    add_entry_dedupe_keys(fresh, keys)
    assert is_duplicate_entry(
        {
            "title": "Another title",
            "link": "https://example.com/another",
            "content": "fresh body",
        },
        keys,
    )

    append_entries(
        today_file,
        [
            {
                "title": "Same Title",
                "link": "https://example.com/duplicate-title",
                "content": "Different body",
            },
            {
                "title": "Unique Title",
                "link": "https://example.com/unique",
                "content": "Unique body",
            },
            {
                "title": "Another Unique Title",
                "link": "https://example.com/another-unique",
                "content": "unique body",
            },
        ],
    )

    entries = read_entries(today_file)
    assert [entry["title"] for entry in entries] == [
        "Same Title",
        "Same Title",
        "Unique Title",
        "Another Unique Title",
    ]


def test_rapidfuzz_content_dedupe_detects_near_duplicate():
    keys = [
        {
            "link": "",
            "title": "",
            "content": "google released a new local ai model with faster inference and better tool use.",
        }
    ]

    assert find_rapidfuzz_duplicate_entry(
        {
            "title": "Different title",
            "link": "https://example.com/new",
            "content": "Google released a new local AI model with faster inference and better tool use!",
        },
        keys,
        get_config().dedupe.content_threshold,
    )


def test_push_message_can_be_built_from_config(monkeypatch):
    """基于 config.yaml 的 Gmail 配置构建邮件消息，只验证格式，不发送真实邮件。"""
    config = _config()
    gmail_config = config.push.gmail

    monkeypatch.setenv(gmail_config.usernameKeyName, "sender@example.com")
    monkeypatch.setenv(gmail_config.passwordKeyName, "app-password")
    monkeypatch.setenv(gmail_config.toKeyName, "receiver@example.com")

    platform = GmailPlatform(gmail_config)
    message = platform._build_message("# Test\n\nHello", "AI Daily Test")

    assert platform.is_ready()
    assert message["Subject"] == "AI Daily Test"
    assert message["To"] == "receiver@example.com"
    assert "sender@example.com" in message["From"]
