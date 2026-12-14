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
from src.fetcher import fetch_all_feeds
from src.llm import (
    RETRYABLE_STATUS_CODES,
    check_llm_available,
    compose_digest,
    generate_immediate_push,
    score_batch,
)
from src.main import (
    collect_entries_for_domain_pushes,
    get_domain_order,
    run_fetch_job,
    run_push_job,
    sort_domains,
)
from src.processor import html_to_markdown
from src.push import send_to_platforms
from src.push.gmail import GmailPlatform
from src.source_sync import dedupe_feeds, parse_opml_feeds, sync_opml_sources, write_opml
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


# 调试开关：需要访问真实 RSS、LLM 或推送服务时，直接把对应值改成 True。
CONFIG_PATH = ROOT / "config.yaml"
DEBUG_DOMAIN = ""
REAL_SOURCE_LIMIT = 3
REAL_FETCH_MINUTES = 120
RUN_REAL_RSS_FETCH = False
RUN_REAL_LLM_SCORE = False
RUN_REAL_LLM_DIGEST = False
RUN_REAL_PUSH = False
# 指定一个 fetch 文件路径（相对仓库根目录或绝对路径），配合 RUN_REAL_PUSH_JOB 走真实 digest 流程。
DEBUG_FETCH_FILE = "news-data/fetch-2026-08-16.json"
RUN_REAL_PUSH_JOB = False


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
    overrides.setdefault("baseUrl", "https://example.com/v1")
    overrides.setdefault("apiKeyName", "TEST_LLM_API_KEY")
    custom_llm = _llm_config(**overrides)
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
    """选择测试用 domain；默认取配置里的第一个活跃 domain，可用 DEBUG_DOMAIN 手动指定。"""
    if DEBUG_DOMAIN:
        return DEBUG_DOMAIN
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
    send_push: bool = False,
) -> list[str]:
    """用指定 fetch 文件跑一遍 run_push_job，输入输出都隔离在 data_dir 下。

    Args:
        fetch_file: fetch JSON 路径，相对路径按仓库根目录解析。
        monkeypatch: pytest fixture，用于把主流程的读写重定向到 data_dir。
        data_dir: 临时数据目录，承载 fetch 副本和生成的 push 文件。
        restamp: 把 fetched_at 改写为当前时间，让历史条目也进入待推送集合。
        send_push: 是否真的发送到推送平台；默认只打印内容。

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
    if not send_push:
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


@pytest.mark.skipif(not RUN_REAL_PUSH_JOB, reason="real push job debug is off")
@pytest.mark.asyncio
async def test_debug_real_push_job_from_fetch_file(tmp_path, monkeypatch):
    """真实 digest 调试：读取 DEBUG_FETCH_FILE 跑 run_push_job，默认不发送到平台。"""
    push_files = await run_push_job_with_fetch_file(
        DEBUG_FETCH_FILE,
        monkeypatch,
        data_dir=str(tmp_path / "data"),
        send_push=RUN_REAL_PUSH,
    )

    for push_file in push_files:
        print(f"\n===== {push_file} =====")
        print(Path(push_file).read_text(encoding="utf-8"))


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


def test_load_config_rejects_legacy_domain_schema(tmp_path, caplog):
    raw = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8"))
    raw["llm"]["prompts"]["domain"] = {"activity_domains": ["AI"]}
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")

    with caplog.at_level(logging.ERROR):
        with pytest.raises(SystemExit):
            load_config(str(path))

    assert "llm.prompts.domain" in caplog.text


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


def test_load_config_rejects_unknown_field(tmp_path, caplog):
    """未知字段视为配置错误，避免拼写错误被静默忽略。"""
    raw = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8"))
    raw["filter"]["min_scores"] = 60
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")

    with caplog.at_level(logging.ERROR):
        with pytest.raises(SystemExit):
            load_config(str(path))

    assert "filter.min_scores" in caplog.text


def test_config_cross_field_validation_rejects_invalid_schedule(tmp_path, caplog):
    """业务约束在初始化前校验，不在主循环中修正。"""
    raw = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8"))
    raw["schedule"]["fetch_lookback_minutes"] = 1
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")

    with caplog.at_level(logging.ERROR):
        with pytest.raises(SystemExit) as exc_info:
            load_config(str(path))

    assert exc_info.value.code == 1
    assert "fetch_lookback_minutes" in caplog.text


def test_global_config_is_initialized_once_and_is_read_only():
    """业务模块只能读取已经初始化的全局 AppConfig。"""
    config_module._reset_config_for_tests()
    with pytest.raises(RuntimeError, match="尚未初始化"):
        get_config()

    config = initialize_config(str(CONFIG_PATH))
    assert get_config() is config
    with pytest.raises(Exception):
        config.filter.min_score = 70
    with pytest.raises(RuntimeError, match="不能重复初始化"):
        initialize_config(str(CONFIG_PATH))


def test_retryable_llm_status_codes_include_transient_gateway_failures():
    """临时网关故障可重试，配置和认证类错误不应盲目重试。"""
    assert {
        408,
        429,
        500,
        502,
        503,
        504,
        520,
        521,
        522,
        523,
        524,
    }.issubset(RETRYABLE_STATUS_CODES)
    assert RETRYABLE_STATUS_CODES.isdisjoint({400, 401, 403, 404, 413, 422})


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
@pytest.mark.parametrize(
    "usage_fields, expected_usage",
    [
        ({}, "null"),
        ({"usage": None}, "null"),
        ({"usage": {"prompt_tokens": 0}}, '{"prompt_tokens":0}'),
        (
            {"usage": {
                "prompt_tokens": 20,
                "completion_tokens": 5,
                "total_tokens": 25,
                "prompt_tokens_details": {"cached_tokens": 10},
                "completion_tokens_details": {"reasoning_tokens": 2},
                "provider_note": "line1\nline2",
            }},
            '{"prompt_tokens":20,"completion_tokens":5,"total_tokens":25,'
            '"prompt_tokens_details":{"cached_tokens":10},'
            '"completion_tokens_details":{"reasoning_tokens":2},'
            '"provider_note":"line1\\nline2"}',
        ),
    ],
    ids=["missing", "null", "zero", "nested-details"],
)
async def test_call_llm_logs_usage(monkeypatch, capsys, usage_fields, expected_usage):
    import src.llm as llm_module

    content = "  private response\nwith whitespace  "
    requests, _ = _install_llm_http(
        monkeypatch,
        [(200, {"choices": [{"message": {"content": content}}], **usage_fields})],
        models=_distinct_tier_models(),
    )

    result = await llm_module.call_llm("private prompt", ModelTier.MEDIUM)

    assert result == content
    assert capsys.readouterr().out.splitlines() == [
        f"📊 LLM usage | tier=medium | model=medium-model | usage={expected_usage}"
    ]
    assert len(requests) == 1
    assert requests[0][1]["json"] == {
        "model": "medium-model",
        "messages": [{"role": "user", "content": "private prompt"}],
        "temperature": 0.3,
    }


@pytest.mark.asyncio
async def test_check_llm_available_logs_usage_for_all_tiers(monkeypatch, capsys):
    _install_llm_http(
        monkeypatch,
        lambda model: (200, {
            "choices": [{"message": {"content": "OK"}}],
            "usage": {"total_tokens": 3},
        }),
        models=_distinct_tier_models(),
    )

    await check_llm_available()

    assert set(capsys.readouterr().out.splitlines()) == {
        '📊 LLM usage | tier=low | model=low-model | usage={"total_tokens":3}',
        '📊 LLM usage | tier=medium | model=medium-model | usage={"total_tokens":3}',
        '📊 LLM usage | tier=high | model=high-model | usage={"total_tokens":3}',
    }


@pytest.mark.asyncio
async def test_score_failure_keeps_usage_log(monkeypatch, capsys):
    import src.llm as llm_module

    _, custom_llm = _install_llm_http(
        monkeypatch,
        [(200, {
            "choices": [{"message": {"content": "invalid score JSON"}}],
            "usage": {"total_tokens": 25},
        })],
        models=_distinct_tier_models(),
    )

    assert await llm_module._score_single_batch([], custom_llm) is None

    log = capsys.readouterr().out
    usage_line = 'LLM usage | tier=low | model=low-model | usage={"total_tokens":25}'
    assert log.count(usage_line) == 1
    assert log.index(usage_line) < log.index("评分失败")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tier, expected_effort",
    [(ModelTier.LOW, "low"), (ModelTier.MEDIUM, None), (ModelTier.HIGH, None)],
)
async def test_call_llm_sets_reasoning_effort_only_for_low_tier(
        monkeypatch, tier, expected_effort
):
    """low 档主模型和兜底都传 reasoning_effort=low，其他档位不传。"""
    import src.llm as llm_module

    requests, _ = _install_llm_http(
        monkeypatch,
        [(503, "busy"), (200, "fallback ok")],
        models=_distinct_tier_models(),
        fallback=_fallback_endpoint(),
        max_retries=1,
    )

    assert await llm_module.call_llm("test", tier) == "fallback ok"
    assert len(requests) == 2
    assert all(
        kwargs["json"].get("reasoning_effort") == expected_effort
        for _, kwargs in requests
    )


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
@pytest.mark.parametrize("failure_kind", ["timeout", "connection"])
async def test_call_llm_retries_transient_exception(monkeypatch, capsys, failure_kind):
    import aiohttp
    import src.llm as llm_module

    error = (
        asyncio.TimeoutError()
        if failure_kind == "timeout"
        else aiohttp.ClientConnectionError("connection lost")
    )
    requests, _ = _install_llm_http(
        monkeypatch,
        [error, (200, "primary recovered")],
        models=_distinct_tier_models(),
        fallback=_fallback_endpoint(),
        max_retries=3,
    )
    delays = []

    async def record_sleep(delay):
        delays.append(delay)

    monkeypatch.setattr(llm_module.asyncio, "sleep", record_sleep)

    assert await llm_module.call_llm("test", ModelTier.MEDIUM) == "primary recovered"
    assert [kwargs["json"]["model"] for _, kwargs in requests] == [
        "medium-model", "medium-model"
    ]
    assert delays == [1]
    log = capsys.readouterr().out
    assert f"{type(error).__name__}" in log
    assert "第1次重试" in log


@pytest.mark.asyncio
async def test_call_llm_falls_back_once_after_transient_exhausted(monkeypatch):
    import aiohttp
    import src.llm as llm_module

    requests, _ = _install_llm_http(
        monkeypatch,
        [asyncio.TimeoutError(), aiohttp.ClientConnectionError(), (200, "fallback ok")],
        models=_distinct_tier_models(),
        fallback=_fallback_endpoint(),
        max_retries=2,
    )

    assert await llm_module.call_llm("test", ModelTier.MEDIUM) == "fallback ok"
    assert [kwargs["json"]["model"] for _, kwargs in requests] == [
        "medium-model", "medium-model", "backup-model"
    ]
    assert requests[-1][0][0] == "https://fallback.example.com/v1/chat/completions"


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_kind", ["timeout", "connection"])
async def test_call_llm_propagates_fallback_transient_error(monkeypatch, failure_kind):
    import aiohttp
    import src.llm as llm_module

    fallback_error = (
        asyncio.TimeoutError("fallback timeout")
        if failure_kind == "timeout"
        else aiohttp.ClientConnectionError("fallback connection")
    )
    requests, _ = _install_llm_http(
        monkeypatch,
        [asyncio.TimeoutError(), asyncio.TimeoutError(), fallback_error],
        models=_distinct_tier_models(),
        fallback=_fallback_endpoint(),
        max_retries=2,
    )

    with pytest.raises(type(fallback_error)) as exc_info:
        await llm_module.call_llm("test", ModelTier.MEDIUM)

    assert exc_info.value is fallback_error
    assert [kwargs["json"]["model"] for _, kwargs in requests] == [
        "medium-model", "medium-model", "backup-model"
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("allow_fallback", [True, False])
async def test_call_llm_raises_last_transient_error_without_fallback(
    monkeypatch, allow_fallback
):
    import aiohttp
    import src.llm as llm_module

    last_error = aiohttp.ClientConnectionError("last connection error")
    requests, _ = _install_llm_http(
        monkeypatch,
        [asyncio.TimeoutError(), last_error],
        models=_distinct_tier_models(),
        fallback=None if allow_fallback else _fallback_endpoint(),
        max_retries=2,
    )

    with pytest.raises(aiohttp.ClientError) as exc_info:
        await llm_module.call_llm("test", ModelTier.MEDIUM, allow_fallback=allow_fallback)

    assert exc_info.value is last_error
    assert len(requests) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_kind", ["timeout", "parse"])
async def test_score_failure_log_includes_exception_type(monkeypatch, capsys, failure_kind):
    import src.llm as llm_module

    async def fail_call(*args, **kwargs):
        if failure_kind == "timeout":
            raise asyncio.TimeoutError()
        return "invalid score JSON"

    monkeypatch.setattr(llm_module, "call_llm", fail_call)
    await llm_module._score_single_batch([], _config().llm)

    log = capsys.readouterr().out
    error_name = "TimeoutError" if failure_kind == "timeout" else "ValueError"
    assert f"评分失败: {error_name}: " in log


@pytest.mark.asyncio
async def test_immediate_failure_error_matches_typed_log(monkeypatch, capsys):
    import src.llm as llm_module

    async def fail_call(*args, **kwargs):
        raise asyncio.TimeoutError()

    monkeypatch.setattr(llm_module, "call_llm", fail_call)
    content, error = await generate_immediate_push([], domain=_domain(_config()))

    assert content == ""
    assert error == "生成即时推送失败: TimeoutError: "
    assert error in capsys.readouterr().out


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
@pytest.mark.parametrize("status", [404, 401], ids=["404", "401"])
async def test_call_llm_falls_back_immediately_on_non_retryable(monkeypatch, status):
    import src.llm as llm_module

    requests, _ = _install_llm_http(
        monkeypatch,
        [(status, "fail"), (200, "fallback ok")],
        models=_distinct_tier_models(),
        fallback=_fallback_endpoint(),
        max_retries=3,
    )

    result = await llm_module.call_llm("test prompt", ModelTier.MEDIUM)

    sent_models = [kwargs["json"]["model"] for _, kwargs in requests]
    assert result == "fallback ok"
    assert sent_models == ["medium-model", "backup-model"]


@pytest.mark.asyncio
async def test_call_llm_does_not_retry_failed_fallback(monkeypatch, capsys):
    import src.llm as llm_module

    requests, _ = _install_llm_http(
        monkeypatch,
        [(404, "missing"), (500, "fallback down")],
        models=_distinct_tier_models(),
        fallback=_fallback_endpoint(),
        max_retries=3,
    )

    with pytest.raises(RuntimeError, match="LLM API错误: 500"):
        await llm_module.call_llm("test prompt", ModelTier.MEDIUM)

    sent_models = [kwargs["json"]["model"] for _, kwargs in requests]
    assert sent_models == ["medium-model", "backup-model"]
    assert "LLM usage" not in capsys.readouterr().out


@pytest.mark.asyncio
async def test_call_llm_does_not_switch_when_fallback_missing(monkeypatch):
    import src.llm as llm_module

    requests, _ = _install_llm_http(
        monkeypatch,
        [(404, "missing")],
        models=_distinct_tier_models(),
        fallback=None,
        max_retries=3,
    )

    with pytest.raises(RuntimeError, match="LLM API错误: 404"):
        await llm_module.call_llm("test prompt", ModelTier.MEDIUM)

    sent_models = [kwargs["json"]["model"] for _, kwargs in requests]
    assert sent_models == ["medium-model"]


@pytest.mark.asyncio
async def test_call_llm_falls_back_when_model_name_matches(monkeypatch):
    import src.llm as llm_module

    requests, _ = _install_llm_http(
        monkeypatch,
        [(404, "missing"), (200, "fallback ok")],
        models=_distinct_tier_models(),
        fallback=_fallback_endpoint(model="medium-model"),
        max_retries=3,
    )

    result = await llm_module.call_llm("test prompt", ModelTier.MEDIUM)

    urls = [args[0] for args, _ in requests]
    sent_models = [kwargs["json"]["model"] for _, kwargs in requests]
    assert result == "fallback ok"
    assert sent_models == ["medium-model", "medium-model"]
    assert urls == [
        "https://example.com/v1/chat/completions",
        "https://fallback.example.com/v1/chat/completions",
    ]


@pytest.mark.asyncio
async def test_call_llm_always_starts_with_primary_model(monkeypatch):
    import src.llm as llm_module

    requests, _ = _install_llm_http(
        monkeypatch,
        [(404, "missing"), (200, "first"), (404, "missing"), (200, "second")],
        models=_distinct_tier_models(),
        fallback=_fallback_endpoint(),
        max_retries=2,
    )

    first = await llm_module.call_llm("first", ModelTier.MEDIUM)
    second = await llm_module.call_llm("second", ModelTier.MEDIUM)

    sent_models = [kwargs["json"]["model"] for _, kwargs in requests]
    urls = [args[0] for args, _ in requests]
    assert (first, second) == ("first", "second")
    assert sent_models == [
        "medium-model",
        "backup-model",
        "medium-model",
        "backup-model",
    ]
    assert urls[0] == urls[2] == "https://example.com/v1/chat/completions"


@pytest.mark.asyncio
async def test_call_llm_missing_primary_key_skips_fallback(monkeypatch):
    import src.llm as llm_module

    requests, _ = _install_llm_http(
        monkeypatch,
        [(200, "should not run")],
        models=_distinct_tier_models(),
        fallback=_fallback_endpoint(),
    )
    monkeypatch.delenv("TEST_LLM_API_KEY", raising=False)

    with pytest.raises(ValueError, match="TEST_LLM_API_KEY"):
        await llm_module.call_llm("test prompt", ModelTier.MEDIUM)

    assert requests == []


@pytest.mark.asyncio
async def test_call_llm_missing_fallback_key_skips_fallback_http(monkeypatch):
    import src.llm as llm_module

    requests, _ = _install_llm_http(
        monkeypatch,
        [(404, "missing")],
        models=_distinct_tier_models(),
        fallback=_fallback_endpoint(),
        max_retries=2,
    )
    monkeypatch.delenv("TEST_FALLBACK_API_KEY", raising=False)

    with pytest.raises(ValueError, match="TEST_FALLBACK_API_KEY"):
        await llm_module.call_llm("test prompt", ModelTier.MEDIUM)

    sent_models = [kwargs["json"]["model"] for _, kwargs in requests]
    assert sent_models == ["medium-model"]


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

    async def fake_call_llm(
        prompt, tier, response_format=None, system_prompt=None, session_id=None
    ):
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


@pytest.mark.asyncio
async def test_check_llm_available_probes_every_tier_silently(monkeypatch):
    """三档全部可用时静默通过，且每档都被探测过一次。"""
    import src.llm as llm_module

    probed = []

    async def fake_call_llm(prompt, tier, allow_fallback=True):
        assert allow_fallback is False
        probed.append(tier)
        return "OK"

    monkeypatch.setattr(llm_module, "call_llm", fake_call_llm)

    assert await check_llm_available() is None
    assert set(probed) == set(ModelTier)


@pytest.mark.asyncio
async def test_check_llm_available_aborts_on_single_tier_failure(monkeypatch):
    """单档不可用即中断启动，错误信息含该档位名。"""
    import src.llm as llm_module

    async def fake_call_llm(prompt, tier, allow_fallback=True):
        if tier is ModelTier.HIGH:
            raise RuntimeError("模型不存在")
        return "OK"

    monkeypatch.setattr(llm_module, "call_llm", fake_call_llm)

    with pytest.raises(RuntimeError) as excinfo:
        await check_llm_available()

    message = str(excinfo.value)
    assert "high" in message
    assert "模型不存在" in message
    assert "low" not in message


@pytest.mark.asyncio
async def test_check_llm_available_reports_timeout_and_all_failed_tiers(monkeypatch):
    """超时按档位报告；多档失败时错误信息覆盖全部失败档位。"""
    import src.llm as llm_module

    async def fake_call_llm(prompt, tier, allow_fallback=True):
        if tier is ModelTier.LOW:
            raise asyncio.TimeoutError()
        if tier is ModelTier.MEDIUM:
            raise RuntimeError("凭据无效")
        return "OK"

    monkeypatch.setattr(llm_module, "call_llm", fake_call_llm)

    with pytest.raises(RuntimeError) as excinfo:
        await check_llm_available()

    message = str(excinfo.value)
    assert "low" in message and "medium" in message
    assert "超时" in message
    assert "凭据无效" in message


@pytest.mark.asyncio
async def test_check_llm_available_rejects_empty_response(monkeypatch):
    """某档返回空响应视为不可用。"""
    import src.llm as llm_module

    async def fake_call_llm(prompt, tier, allow_fallback=True):
        return "   " if tier is ModelTier.MEDIUM else "OK"

    monkeypatch.setattr(llm_module, "call_llm", fake_call_llm)

    with pytest.raises(RuntimeError, match="medium"):
        await check_llm_available()


@pytest.mark.asyncio
async def test_check_llm_available_does_not_use_fallback(monkeypatch):
    """已配置兜底时，某档主模型探测失败仍中断启动，且请求不含兜底名。"""
    requests, _ = _install_llm_http(
        monkeypatch,
        lambda model: (404, "missing") if model == "high-model" else (200, "OK"),
        models=_distinct_tier_models(),
        fallback=_fallback_endpoint(),
        max_retries=2,
    )

    with pytest.raises(RuntimeError) as excinfo:
        await check_llm_available()

    sent_models = [kwargs["json"]["model"] for _, kwargs in requests]
    sent_urls = [args[0] for args, _ in requests]
    assert "high" in str(excinfo.value)
    assert "high-model" in sent_models
    assert "backup-model" not in sent_models
    assert all("fallback.example.com" not in url for url in sent_urls)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "task, expected_primary",
    [
        ("score", "low-model"),
        ("immediate", "low-model"),
        ("digest", "medium-model"),
    ],
)
async def test_runtime_call_sites_use_fallback_by_default(
    monkeypatch, task, expected_primary
):
    """评分、快讯、汇总只传 prompt 与档位，主模型失败后会打到兜底。"""
    import src.llm as llm_module

    domain = _domain(_config())
    entries = _sample_entries(domain)
    entries[0]["score"] = 95
    entries[0]["summary"] = "Release summary"
    score_body = {
        "items": [
            {
                "id": 0,
                "link": entries[0]["link"],
                "tags": ["release"],
                "domain": domain,
                "score": 88,
                "summary": "ok",
            }
        ]
    }

    def replies(model):
        if model == "backup-model":
            return 200, json.dumps(score_body) if task == "score" else "# ok"
        return 404, "missing"

    requests, _ = _install_llm_http(
        monkeypatch,
        replies,
        models=_distinct_tier_models(),
        fallback=_fallback_endpoint(),
        max_retries=2,
    )
    monkeypatch.setattr(llm_module, "_count_digest_tokens", lambda prompt: 0)

    if task == "score":
        result, rejected = await score_batch(entries)
        assert result[0]["score"] == 88
        assert rejected == [entries[1]["link"]]
    elif task == "immediate":
        content, error = await generate_immediate_push([entries[0]], domain=domain)
        assert error is None
        assert content == "# ok"
    else:
        content = await compose_digest([entries[0]], [], domain=domain)
        assert content == "# ok"

    sent_models = [kwargs["json"]["model"] for _, kwargs in requests]
    sent_urls = [args[0] for args, _ in requests]
    assert sent_models[0] == expected_primary
    assert sent_models[-1] == "backup-model"
    assert sent_urls[-1] == "https://fallback.example.com/v1/chat/completions"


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


def test_llm_config_accepts_missing_fallback():
    raw = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8"))
    raw["llm"].pop("fallback", None)

    config = AppConfig.model_validate(raw)

    assert config.llm.fallback is None
    assert config.llm.model_for(ModelTier.LOW) == config.llm.models[ModelTier.LOW]


def test_llm_config_accepts_complete_fallback_object():
    raw = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8"))
    raw["llm"]["fallback"] = _fallback_endpoint()

    config = AppConfig.model_validate(raw)

    assert config.llm.fallback is not None
    assert config.llm.fallback.model
    assert config.llm.fallback.baseUrl != config.llm.baseUrl
    assert config.llm.fallback.apiKeyName != config.llm.apiKeyName


def test_llm_config_rejects_string_fallback():
    from pydantic import ValidationError

    raw = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8"))
    raw["llm"]["fallback"] = "grok-4.5"

    with pytest.raises(ValidationError) as excinfo:
        AppConfig.model_validate(raw)

    assert "llm.fallback" in str(excinfo.value)


@pytest.mark.parametrize(
    "mutate",
    [
        lambda fb: fb.pop("model"),
        lambda fb: fb.pop("baseUrl"),
        lambda fb: fb.pop("apiKeyName"),
        lambda fb: fb.update(model="  "),
        lambda fb: fb.update(baseUrl="  "),
        lambda fb: fb.update(apiKeyName="  "),
    ],
    ids=["missing_model", "missing_url", "missing_key", "blank_model", "blank_url", "blank_key"],
)
def test_llm_config_rejects_incomplete_or_blank_fallback(mutate):
    from pydantic import ValidationError

    raw = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8"))
    mutate(raw["llm"]["fallback"])

    with pytest.raises(ValidationError) as excinfo:
        AppConfig.model_validate(raw)

    assert "llm.fallback" in str(excinfo.value)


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


def test_source_sync_repairs_invalid_opml_attribute_text():
    """上游 OPML 属性里的裸 & 或内嵌 HTML 不应导致整次同步失败。"""
    opml = """<?xml version="1.0" encoding="UTF-8"?>
<opml version="1.0">
  <body>
    <outline text="Business & Economy" title="Business & Economy">
      <outline text="Podcast" title="Podcast" description="Stories with <em data-kind="italic">markup</em>" xmlUrl="https://example.com/feed.xml" type="rss" />
      <outline text="Kitces" title="Kitces" description="Personal Finance News & Advice" xmlUrl="http://feeds.feedblitz.com/kitcesnerdseyeview&x=1" type="rss" />
    </outline>
  </body>
</opml>
"""
    feeds = parse_opml_feeds(opml)

    assert [feed["xmlUrl"] for feed in feeds] == [
        "https://example.com/feed.xml",
        "http://feeds.feedblitz.com/kitcesnerdseyeview&x=1",
    ]
    assert feeds[0]["category"] == "Business & Economy"


@pytest.mark.asyncio
async def test_source_sync_skips_invalid_urls(tmp_path, monkeypatch):
    """同步配置里的非法 URL 直接跳过，只请求合法 http(s) URL。"""
    import src.source_sync as source_sync

    requested_urls = []

    async def fake_fetch_opml(session, url, timeout):
        requested_urls.append(url)
        return """<?xml version="1.0" encoding="UTF-8"?>
<opml version="2.0">
  <body>
    <outline text="Feed A" title="Feed A" type="rss" xmlUrl="https://example.com/a.xml" />
    <outline text="Invalid Feed" title="Invalid Feed" type="rss" xmlUrl="not-a-feed-url" />
  </body>
</opml>
"""

    monkeypatch.setattr(source_sync, "_fetch_opml", fake_fetch_opml)

    _install_config(
        _app_config_with_sources(
            base_opml=str(tmp_path / "rss.opml"),
            sync={"urls": ["https://example.com/rss.opml"]},
        )
    )
    result = await sync_opml_sources()

    assert result.updated
    assert result.source_count == 1
    assert requested_urls == ["https://example.com/rss.opml"]
    assert result.feed_count == 1


@pytest.mark.asyncio
async def test_startup_source_sync_runs_when_sync_enabled(monkeypatch):
    """远端 OPML 同步启用后，启动同步固定执行。"""
    import src.main as main_module

    calls = []
    config = _app_config_with_sources(
        sync={"enabled": True, "urls": ["https://example.com/rss.opml"]}
    )

    async def fake_run_source_sync_job():
        calls.append("startup_sync")

    _install_config(config)
    monkeypatch.setattr(main_module, "run_source_sync_job", fake_run_source_sync_job)

    await main_module.run_startup_source_sync_if_needed()

    assert calls == ["startup_sync"]


@pytest.mark.asyncio
async def test_main_runs_startup_source_sync_before_loops(monkeypatch):
    """启动同步完成后，才进入抓取/推送/后续定时同步循环。"""
    import src.main as main_module

    calls = []
    config = _app_config_with_sources(
        sync={"enabled": True, "urls": ["https://example.com/rss.opml"]}
    )

    async def fake_check_llm_available():
        calls.append("llm_check")

    async def fake_run_startup_source_sync_if_needed():
        calls.append("startup_sync")

    async def fake_fetch_loop():
        calls.append("fetch_loop")

    async def fake_push_loop():
        calls.append("push_loop")

    async def fake_source_sync_loop():
        calls.append("source_sync_loop")

    _install_config(config)
    monkeypatch.setattr(main_module, "initialize_config", lambda: config)
    monkeypatch.setattr(main_module, "check_llm_available", fake_check_llm_available)
    monkeypatch.setattr(
        main_module,
        "run_startup_source_sync_if_needed",
        fake_run_startup_source_sync_if_needed,
    )
    monkeypatch.setattr(main_module, "fetch_loop", fake_fetch_loop)
    monkeypatch.setattr(main_module, "push_loop", fake_push_loop)
    monkeypatch.setattr(main_module, "source_sync_loop", fake_source_sync_loop)

    await main_module.main()

    assert calls.index("startup_sync") < calls.index("fetch_loop")
    assert calls.index("startup_sync") < calls.index("push_loop")
    assert calls.index("startup_sync") < calls.index("source_sync_loop")


@pytest.mark.asyncio
async def test_score_step_with_fake_llm(monkeypatch):
    """用 fake LLM 测评分步骤，确认 LLM JSON 结果能按 link 合并回原始 entries。"""
    import src.llm as llm_module

    config = _config()
    domain = _domain(config)
    entries = _sample_entries(domain)

    async def fake_call_llm(
        prompt, tier, response_format=None, system_prompt=None, session_id=None
    ):
        assert entries[0]["title"] in prompt
        assert system_prompt
        assert session_id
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
@pytest.mark.parametrize("max_prompt_chars", [100000, 1], ids=["single", "multiple"])
async def test_score_batch_reports_successful_omissions(monkeypatch, max_prompt_chars):
    import src.llm as llm_module

    domain = _domain(_config())
    entries = _sample_entries(domain)
    custom_llm = _llm_config(max_prompt_chars=max_prompt_chars)
    _install_config(_config().model_copy(update={"llm": custom_llm}))

    async def fake_call(
        prompt, tier, response_format=None, system_prompt=None, session_id=None
    ):
        items = []
        if entries[0]["title"] in prompt:
            items.append({"id": 0, "domain": domain, "score": 88})
        return json.dumps({"items": items})

    monkeypatch.setattr(llm_module, "call_llm", fake_call)
    scored, rejected = await score_batch(entries)

    assert [entry["link"] for entry in scored] == ["https://example.com/model-release"]
    assert scored[0]["score"] == 88
    assert "id" not in scored[0]
    assert rejected == ["https://example.com/funding-news"]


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
async def test_score_batch_failed_first_batch_preserves_ids_and_filter_log(monkeypatch, capsys):
    import src.llm as llm_module

    domain = _domain(_config())
    entries = _sample_entries(domain)
    entries.append({
        **entries[1],
        "title": "Rejected successful article",
        "link": "https://example.com/rejected",
    })
    _install_config(_config().model_copy(update={"llm": _llm_config(max_prompt_chars=1)}))

    async def fake_call(
        prompt, tier, response_format=None, system_prompt=None, session_id=None
    ):
        if entries[0]["title"] in prompt:
            raise asyncio.TimeoutError()
        if entries[1]["title"] in prompt:
            return json.dumps({"items": [{"id": 1, "domain": domain, "score": 71}]})
        return '{"items":[]}'

    monkeypatch.setattr(llm_module, "call_llm", fake_call)
    scored, rejected = await score_batch(entries)

    assert [entry["link"] for entry in scored] == ["https://example.com/funding-news"]
    assert scored[0]["score"] == 71
    assert rejected == ["https://example.com/rejected"]
    log = capsys.readouterr().out
    assert "评分过滤链接共 1 条" in log
    assert "https://example.com/rejected" in log
    assert "https://example.com/model-release" not in log


@pytest.mark.asyncio
async def test_score_batch_empty_input_has_no_rejected_links():
    assert await score_batch([]) == ([], [])


def test_parse_score_response_accepts_legacy_array():
    """评分解析器仍兼容迁移前的顶层数组输出。"""
    import src.llm as llm_module

    response = json.dumps(
        [
            {
                "link": "https://example.com/article",
                "tags": ["release"],
                "domain": "AI",
                "score": 88,
                "summary": "Release summary",
            }
        ]
    )

    assert llm_module._parse_score_response(response)[0]["score"] == 88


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

    keys = load_existing_dedupe_keys(today_file, keep_days=7)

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


def test_cross_day_dedupe_loads_keep_days_and_normalizes_urls(tmp_path):
    """跨天去重加载最近 keep_days 天文件，并按归一化 URL 识别 #replyN 和追踪参数重复。"""
    from src.storage import normalize_url

    assert normalize_url("https://www.v2ex.com/t/1251072#reply3") == "https://www.v2ex.com/t/1251072"
    assert (
        normalize_url("https://seekingalpha.com/news/1?utm_source=rss&feed_item_type=news")
        == "https://seekingalpha.com/news/1"
    )
    assert (
        normalize_url("https://news.ycombinator.com/item?id=50195095")
        == "https://news.ycombinator.com/item?id=50195095"
    )

    now = datetime.now(get_timezone())
    today_file = get_fetch_file(now.date(), str(tmp_path))
    five_days_ago_file = get_fetch_file((now - timedelta(days=5)).date(), str(tmp_path))
    eight_days_ago_file = get_fetch_file((now - timedelta(days=8)).date(), str(tmp_path))

    save_fetch_file(
        five_days_ago_file,
        {"date": (now - timedelta(days=5)).date().isoformat()},
        [
            {
                "title": "Dateless Google Post",
                "link": "https://developers.googleblog.com/post-a/?utm_source=rss#top",
                "content": "Body A",
            }
        ],
    )
    save_fetch_file(
        eight_days_ago_file,
        {"date": (now - timedelta(days=8)).date().isoformat()},
        [
            {
                "title": "Expired Post",
                "link": "https://example.com/too-old",
                "content": "Body old",
            }
        ],
    )

    keys = load_existing_dedupe_keys(today_file, keep_days=7)
    assert is_duplicate_entry(
        {
            "title": "Different Title",
            "link": "https://developers.googleblog.com/post-a",
            "content": "Different Body",
        },
        keys,
    )
    assert not is_duplicate_entry(
        {
            "title": "Another Title",
            "link": "https://example.com/too-old",
            "content": "Different Body",
        },
        keys,
    )

    # append_entries 按归一化链接去重，但保留原始链接
    append_entries(
        today_file,
        [
            {"title": "T1", "link": "https://www.v2ex.com/t/100#reply0", "content": "C1"},
            {"title": "T1", "link": "https://www.v2ex.com/t/100#reply4", "content": "C1"},
        ],
    )
    saved = read_entries(today_file)
    assert [item["link"] for item in saved] == ["https://www.v2ex.com/t/100#reply0"]


@pytest.mark.asyncio
async def test_call_llm_injects_openrouter_fields_only_for_openrouter_host(monkeypatch):
    import src.llm as llm_module

    # 1) 非 OpenRouter 主接口不注入 provider / session_id；OpenRouter 兜底只注入 provider（不带 session_id）
    requests, _ = _install_llm_http(
        monkeypatch,
        [(404, "missing"), (200, "fallback ok")],
        baseUrl="https://example.com/v1",
        fallback=_fallback_endpoint(baseUrl="https://openrouter.ai/api/v1"),
        max_retries=1,
    )

    result = await llm_module.call_llm(
        "user payload",
        ModelTier.LOW,
        system_prompt="system rules",
        session_id="score-session-1",
    )

    assert result == "fallback ok"
    non_or_payload = requests[0][1]["json"]
    or_fallback_payload = requests[1][1]["json"]
    assert non_or_payload["messages"] == [
        {"role": "system", "content": "system rules"},
        {"role": "user", "content": "user payload"},
    ]
    assert "provider" not in non_or_payload
    assert "session_id" not in non_or_payload
    assert or_fallback_payload["provider"] == {"sort": "price"}
    assert "session_id" not in or_fallback_payload

    # 2) OpenRouter 主接口首尝试带 session_id，重试时剥离 session_id 避免粘滞故障节点
    or_requests, _ = _install_llm_http(
        monkeypatch,
        [(503, "upstream down"), (200, "retry ok")],
        baseUrl="https://openrouter.ai/api/v1",
        max_retries=2,
    )

    retry_result = await llm_module.call_llm(
        "user payload",
        ModelTier.LOW,
        system_prompt="system rules",
        session_id="score-session-2",
    )

    assert retry_result == "retry ok"
    first_try = or_requests[0][1]["json"]
    second_try = or_requests[1][1]["json"]
    assert first_try["provider"] == {"sort": "price"}
    assert first_try["session_id"] == "score-session-2"
    assert second_try["provider"] == {"sort": "price"}
    assert "session_id" not in second_try


@pytest.mark.asyncio
async def test_score_batch_warms_first_batch_and_shares_system_and_session(monkeypatch):
    import src.llm as llm_module

    domain = _domain(_config())
    entries = [
        {**_sample_entries(domain)[0], "title": f"Entry {i}", "link": f"https://example.com/{i}"}
        for i in range(3)
    ]
    _install_config(_config().model_copy(update={"llm": _llm_config(max_prompt_chars=1)}))

    events = []
    seen_system_prompts = []
    seen_session_ids = []

    async def fake_call_llm(
        prompt, tier, response_format=None, system_prompt=None, session_id=None
    ):
        batch_idx = len(seen_system_prompts)
        events.append(("start", batch_idx))
        seen_system_prompts.append(system_prompt)
        seen_session_ids.append(session_id)
        await asyncio.sleep(0.01)
        events.append(("end", batch_idx))
        parsed = json.loads(prompt)
        item_id = parsed[0]["id"]
        return json.dumps(
            {"items": [{"id": item_id, "domain": domain, "score": 80, "tags": [], "summary": "ok"}]}
        )

    monkeypatch.setattr(llm_module, "call_llm", fake_call_llm)

    scored, rejected = await score_batch(entries)

    assert len(scored) == 3
    assert rejected == []
    # 第 1 批必须先结束预热缓存，后续批次才会启动
    assert events.index(("end", 0)) < events.index(("start", 1))
    assert events.index(("end", 0)) < events.index(("start", 2))
    assert len(set(seen_system_prompts)) == 1
    assert len(set(seen_session_ids)) == 1
    assert seen_session_ids[0].startswith("score-")


@pytest.mark.asyncio
async def test_score_batch_rotates_session_id_when_first_batch_fails(monkeypatch):
    import src.llm as llm_module

    domain = _domain(_config())
    entries = [
        {**_sample_entries(domain)[0], "title": f"Entry {i}", "link": f"https://example.com/{i}"}
        for i in range(3)
    ]
    _install_config(_config().model_copy(update={"llm": _llm_config(max_prompt_chars=1)}))

    seen_session_ids = []

    async def fake_call_llm(
        prompt, tier, response_format=None, system_prompt=None, session_id=None
    ):
        seen_session_ids.append(session_id)
        parsed = json.loads(prompt)
        item_id = parsed[0]["id"]
        if item_id == 0:
            raise asyncio.TimeoutError()
        return json.dumps(
            {"items": [{"id": item_id, "domain": domain, "score": 80, "tags": [], "summary": "ok"}]}
        )

    monkeypatch.setattr(llm_module, "call_llm", fake_call_llm)

    scored, rejected = await score_batch(entries)

    assert len(scored) == 2
    assert rejected == []
    assert seen_session_ids[0] != seen_session_ids[1]
    assert seen_session_ids[1] == seen_session_ids[2]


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


@pytest.mark.skipif(not RUN_REAL_RSS_FETCH, reason="real RSS debug is off")
@pytest.mark.asyncio
async def test_debug_real_rss_fetch_step():
    """真实 RSS 抓取调试；默认跳过，打开 RUN_REAL_RSS_FETCH 后才访问网络。"""
    config = _config()
    sources = merge_sources()[:REAL_SOURCE_LIMIT]
    cutoff = datetime.now(timezone.utc) - timedelta(minutes=REAL_FETCH_MINUTES)

    entries = await fetch_all_feeds(sources, cutoff)

    for entry in entries:
        entry["content"] = html_to_markdown(entry.get("content", ""), entry["link"])

    print(f"Fetched {len(entries)} entries from {len(sources)} sources")
    assert isinstance(entries, list)


@pytest.mark.skipif(not RUN_REAL_LLM_SCORE, reason="real LLM score debug is off")
@pytest.mark.asyncio
async def test_debug_real_llm_score_step():
    """真实 LLM 评分调试；默认跳过，打开 RUN_REAL_LLM_SCORE 后才调用接口。"""
    config = _config()
    scored, rejected = await score_batch(_sample_entries(_domain(config)))

    print(json.dumps(scored, ensure_ascii=False, indent=2))
    print(f"Rejected links: {rejected}")
    assert scored


@pytest.mark.skipif(not RUN_REAL_LLM_DIGEST, reason="real LLM digest debug is off")
@pytest.mark.asyncio
async def test_debug_real_llm_digest_step():
    """真实 LLM digest 调试；默认跳过，打开 RUN_REAL_LLM_DIGEST 后才调用接口。"""
    config = _config()
    domain = _domain(config)
    entries = _sample_entries(domain)
    entries[0]["score"] = 88
    entries[0]["summary"] = "Release summary"

    content = await compose_digest([entries[0]], [entries[1]], domain=domain)

    print(content)
    assert content.strip()


@pytest.mark.skipif(not RUN_REAL_PUSH, reason="real push debug is off")
@pytest.mark.asyncio
async def test_debug_real_push_step():
    """真实推送调试；默认跳过，打开 RUN_REAL_PUSH 后会发送测试消息。"""
    config = _config()

    await send_to_platforms(
        "# AI Daily Test\n\nThis is a manual push test.",
        title="AI Daily Test",
    )
