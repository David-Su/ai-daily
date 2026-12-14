import json
import logging
import re
import sys
from pathlib import Path

import pytest
import yaml


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src import config as config_module
from src.config import initialize_config, load_config, merge_sources
from src.llm import (
    SCORE_CONTENT_MAX_CHARS,
    _build_score_system_prompt,
    _build_score_user_prompt,
    _parse_score_response,
)


CONFIG_PATH = ROOT / "config.yaml"
BLOCKED_DATELESS_FEEDS = {
    "http://engineering.khanacademy.org/rss",
    "https://browser.engineering/rss.xml",
}


@pytest.fixture
def initialized_config():
    config_module._reset_config_for_tests()
    config = initialize_config(str(CONFIG_PATH))
    yield config
    config_module._reset_config_for_tests()


def test_load_config_requires_rejected_ttl_hours(tmp_path, caplog):
    raw = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8"))
    raw["dedupe"].pop("rejected_ttl_hours", None)
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")

    with caplog.at_level(logging.ERROR):
        with pytest.raises(SystemExit) as exc_info:
            load_config(str(path))

    assert exc_info.value.code == 1
    assert "dedupe.rejected_ttl_hours: Field required" in caplog.text


@pytest.mark.parametrize(
    "value, error_message",
    [
        (0, "Input should be greater than 0"),
        (-1, "Input should be greater than 0"),
        (1.5, "Input should be a valid integer"),
    ],
    ids=["zero", "negative", "fractional"],
)
def test_load_config_rejects_invalid_rejected_ttl_hours(
    tmp_path, caplog, value, error_message
):
    raw = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8"))
    raw["dedupe"]["rejected_ttl_hours"] = value
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")

    with caplog.at_level(logging.ERROR):
        with pytest.raises(SystemExit) as exc_info:
            load_config(str(path))

    assert exc_info.value.code == 1
    assert f"dedupe.rejected_ttl_hours: {error_message}" in caplog.text


def test_real_config_loads_scoring_limits(initialized_config):
    assert initialized_config.filter.min_score == 75
    assert initialized_config.dedupe.rejected_ttl_hours == 168
    assert initialized_config.llm.max_prompt_chars == 60000


def test_rendered_score_prompt_has_compact_ordered_json_example(initialized_config):
    prompt = _build_score_system_prompt(
        initialized_config.llm, initialized_config.filter.min_score
    )
    example = re.search(r'(?m)^\{"items":.*\}$', prompt)

    assert example is not None
    parsed = json.loads(example.group())
    assert list(parsed) == ["items"]
    assert list(parsed["items"][0]) == ["id", "domain", "score", "tags", "summary"]
    assert example.group() == json.dumps(
        parsed, ensure_ascii=False, separators=(",", ":")
    )
    assert "score >= 75" in prompt
    assert "{min_score}" not in prompt
    assert "{entries_json}" not in prompt


def test_score_user_prompt_truncates_content_to_1000_chars():
    long_content = "x" * 1500
    payload = _build_score_user_prompt(
        [
            {
                "id": 0,
                "title": "Long article",
                "source": "Example",
                "published": "2026-12-03",
                "content": long_content,
            }
        ]
    )
    parsed = json.loads(payload)
    assert SCORE_CONTENT_MAX_CHARS == 1000
    assert len(parsed[0]["content"]) == 1000


def test_load_config_requires_domain_standard(tmp_path, caplog):
    raw = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8"))
    raw["llm"]["prompts"]["domains"]["AI"].pop("domain_standard", None)
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")

    with caplog.at_level(logging.ERROR):
        with pytest.raises(SystemExit):
            load_config(str(path))

    assert "llm.prompts.domains.AI.domain_standard: Field required" in caplog.text


def test_missing_domain_standard_file_is_rejected_at_startup(tmp_path, caplog):
    raw = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8"))
    raw["llm"]["prompts"]["domains"]["AI"]["domain_standard"] = "prompts/missing.md"
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")
    config = load_config(str(path))

    with caplog.at_level(logging.ERROR):
        with pytest.raises(SystemExit):
            config_module._validate_local_resources(config, ROOT)

    assert "配置引用的文件不存在: llm.prompts.domains.AI.domain_standard" in caplog.text


def test_rendered_score_prompt_embeds_each_domain_standard(initialized_config, tmp_path):
    domains = {}
    for name, item in initialized_config.llm.prompts.domains.items():
        standard = tmp_path / f"{name}.md"
        standard.write_text(f"{name} 领域范围\n", encoding="utf-8")
        domains[name] = item.model_copy(update={"domain_standard": str(standard)})
    prompts = initialized_config.llm.prompts.model_copy(update={"domains": domains})
    llm = initialized_config.llm.model_copy(update={"prompts": prompts})

    prompt = _build_score_system_prompt(llm, initialized_config.filter.min_score)

    assert "### AI\nAI 领域范围" in prompt
    assert "### Investment\nInvestment 领域范围" in prompt
    assert "{domain_standard}" not in prompt


def test_rendered_score_prompt_declares_json_only_output_once(initialized_config):
    prompt = _build_score_system_prompt(
        initialized_config.llm, initialized_config.filter.min_score
    )
    instructions = [
        line for line in prompt.splitlines() if re.search(r"JSON\s*\u5bf9\u8c61", line)
    ]

    assert len(instructions) == 1
    assert "\u53ea\u8f93\u51fa" in instructions[0]


def test_parse_score_response_accepts_formatted_and_compact_json():
    items = [
        {
            "id": 1,
            "domain": "AI",
            "score": 95,
            "tags": ["Model"],
            "summary": "A new model was released.",
        }
    ]
    response = {"items": items}
    formatted = json.dumps(response, indent=2)
    compact = json.dumps(response, separators=(",", ":"))

    assert _parse_score_response(formatted) == items
    assert _parse_score_response(compact) == items


def test_real_source_merge_excludes_dateless_feeds(initialized_config):
    blocked_urls = {item.xmlUrl for item in initialized_config.sources.block}
    merged_urls = {source["xmlUrl"] for source in merge_sources()}

    assert BLOCKED_DATELESS_FEEDS.issubset(blocked_urls)
    assert BLOCKED_DATELESS_FEEDS.isdisjoint(merged_urls)
    assert "https://openai.com/news/rss.xml" in merged_urls


def test_monetization_sources_are_merged(initialized_config):
    urls = {feed["xmlUrl"] for feed in merge_sources() if feed["category"] == "Monetization"}

    assert {
        "https://www.v2ex.com/feed/create.xml",
        "https://levels.io/rss/",
        "https://www.reddit.com/r/SideProject/.rss",
        "https://feeds.transistor.fm/the-saas-podcast-real-lessons-on-growing-profitable-saas",
        "https://feeds.castos.com/8vqr",
    } <= urls
    assert len(urls) == 18
