"""LLM模块 - 评分和汇总"""

import asyncio
import json
import os
import re
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from urllib.parse import urlparse
from uuid import uuid4

from src.config import LLMConfig, ModelTier, get_config
from src.processor import clean_for_llm

SCORE_CONTENT_MAX_CHARS = 1000

# 仅重试临时性 HTTP 故障；认证、请求参数和上下文超限等 4xx 错误需要人工修复。
RETRYABLE_STATUS_CODES = frozenset(
    {
        408,  # Request Timeout
        429,  # Too Many Requests
        500,  # Internal Server Error
        502,  # Bad Gateway
        503,  # Service Unavailable
        504,  # Gateway Timeout
        520,  # Cloudflare: Unknown Error
        521,  # Cloudflare: Web Server Is Down
        522,  # Cloudflare: Connection Timed Out
        523,  # Cloudflare: Origin Is Unreachable
        524,  # Cloudflare: A Timeout Occurred
    }
)


def compact_json(data) -> str:
    """Serialize JSON for LLM prompts without whitespace overhead."""
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


def _count_digest_tokens(prompt: str) -> int:
    """使用 tiktoken 统计完整 digest prompt 的 token 数。"""
    import tiktoken

    return len(tiktoken.get_encoding("o200k_base").encode(prompt))


def _digest_entry_removal_key(entry: Dict) -> Tuple[float, str]:
    """超额时优先移除低分条目，同分时优先移除较旧条目。"""
    published = str(entry.get("published") or entry.get("fetched_at") or "")
    try:
        score = float(entry.get("score") or 0)
    except (TypeError, ValueError):
        score = 0
    return score, published


def load_prompt(prompt_path: str, **kwargs) -> str:
    """加载提示词模板并填充变量"""
    path = Path(prompt_path)
    if not path.exists():
        raise FileNotFoundError(f"提示词文件不存在: {prompt_path}")

    with open(path, "r", encoding="utf-8") as f:
        template = f.read()

    # 先把模板中的 {{ 和 }} 替换成占位符，避免与format冲突
    template = template.replace("{{", "\x00LEFT_BRACE\x00").replace(
        "}}", "\x00RIGHT_BRACE\x00"
    )

    # 替换变量
    for key, value in kwargs.items():
        template = template.replace(f"{{{key}}}", str(value))

    # 恢复 {{ 和 }}
    template = template.replace("\x00LEFT_BRACE\x00", "{").replace(
        "\x00RIGHT_BRACE\x00", "}"
    )

    return template


def _is_openrouter_url(url: str) -> bool:
    """判断请求目标是否为 OpenRouter 接口。"""
    host = (urlparse(url).hostname or "").lower()
    return host == "openrouter.ai" or host.endswith(".openrouter.ai")


async def call_llm(
        prompt: str,
        tier: ModelTier,
        response_format: Optional[Dict] = None,
        allow_fallback: bool = True,
        system_prompt: Optional[str] = None,
        session_id: Optional[str] = None,
) -> str:
    """调用LLM API - 统一使用OpenAI兼容接口

    Args:
        prompt: 用户提示词
        tier: 模型档位；调用方必须显式声明，失败不会跨档回落
        response_format: 可选的结构化输出配置
        allow_fallback: 主模型失败后是否改用 llm.fallback 再请求一次
        system_prompt: 可选的系统提示词，提供时拆分为 system/user 双消息以利前缀缓存
        session_id: 可选会话标识，OpenRouter 端点用于粘性路由以复用缓存
    """
    config = get_config().llm
    model = config.model_for(tier)
    fallback = config.fallback
    base_url = config.baseUrl
    max_retries = config.max_retries

    api_key = os.environ.get(config.apiKeyName)
    if not api_key:
        raise ValueError(f"未设置{config.apiKeyName}环境变量")

    import aiohttp

    def auth_headers(key: str) -> dict:
        return {
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
        }

    messages = []
    if system_prompt:
        messages.append({"role": "system", "content": system_prompt})
    messages.append({"role": "user", "content": prompt})

    payload = {
        "model": model,
        "messages": messages,
        "temperature": 0.3,
    }

    if tier == ModelTier.LOW:
        # 评分与即时快讯输出简单，默认推理会产生大量推理 token 并拖慢请求
        payload["reasoning_effort"] = "low"
    elif tier == ModelTier.MEDIUM:
        payload["temperature"] = 0.8

    if response_format is not None:
        payload["response_format"] = response_format

    url = f"{base_url}/chat/completions"
    headers = auth_headers(api_key)

    last_error = None

    def generate_error(msg):
        return RuntimeError(f"LLM API错误: {msg}")

    async def request_once(
        session,
        model_name: str,
        request_url: str,
        request_headers,
        use_session_id: bool = True,
    ):
        request_payload = {**payload, "model": model_name}
        if _is_openrouter_url(request_url):
            request_payload["provider"] = {"sort": "price"}
            if session_id and use_session_id:
                request_payload["session_id"] = session_id
        async with session.post(
                request_url, headers=request_headers, json=request_payload
        ) as resp:
            if resp.status != 200:
                text = await resp.text()
                return None, generate_error(f"{resp.status} - {text}"), resp.status
            data = await resp.json()
            print(
                f"📊 LLM usage | tier={tier.value} | model={model_name} | "
                f"usage={compact_json(data.get('usage'))}"
            )
            return data["choices"][0]["message"]["content"], None, resp.status

    async with aiohttp.ClientSession() as session:
        for attempt in range(max_retries):
            try:
                content, last_error, status = await request_once(
                    session, model, url, headers, use_session_id=(attempt == 0)
                )
            except (asyncio.TimeoutError, aiohttp.ClientError) as e:
                last_error = e
                if attempt < max_retries - 1:
                    print(f"⚠️ LLM API错误{type(e).__name__}: {e} | 第{attempt + 1}次重试")
                    await asyncio.sleep(2 ** attempt)
                    continue
                break
            if content is not None:
                return content
            if status in RETRYABLE_STATUS_CODES and attempt < max_retries - 1:
                print(f"⚠️ LLM API错误{status}: 第{attempt + 1}次重试")
                await asyncio.sleep(2 ** attempt)
                continue
            break

        if allow_fallback and fallback:
            fallback_key = os.environ.get(fallback.apiKeyName)
            if not fallback_key:
                raise ValueError(f"未设置{fallback.apiKeyName}环境变量")
            fallback_url = f"{fallback.baseUrl}/chat/completions"
            content, fallback_error, _ = await request_once(
                session,
                fallback.model,
                fallback_url,
                auth_headers(fallback_key),
                use_session_id=False,
            )
            if content is not None:
                print(
                    f"⚠️ LLM 已切换到兜底模型 | 档位: {tier.value}, "
                    f"主模型: {model}, 兜底: {fallback.model}, "
                    f"主地址: {base_url}, 兜底地址: {fallback.baseUrl}"
                )
                return content
            if fallback_error is not None:
                last_error = fallback_error

    raise last_error


async def _check_tier_available(tier: ModelTier, timeout_seconds: int) -> None:
    """探测单个档位；失败或超时都抛出带档位名的错误。"""
    try:
        response = await asyncio.wait_for(
            call_llm("Reply with OK only.", tier, allow_fallback=False),
            timeout=timeout_seconds,
        )
    except asyncio.TimeoutError as exc:
        raise RuntimeError(f"{tier.value} 档超时({timeout_seconds}s)") from exc
    except Exception as exc:
        raise RuntimeError(f"{tier.value} 档调用失败: {exc}") from exc

    if not response.strip():
        raise RuntimeError(f"{tier.value} 档返回空响应")


async def check_llm_available() -> None:
    """启动时检查所有档位可用性；任一档不可用即抛错中断启动。"""
    timeout_seconds = get_config().llm.startup_timeout_seconds

    results = await asyncio.gather(
        *(_check_tier_available(tier, timeout_seconds) for tier in ModelTier),
        return_exceptions=True,
    )

    failures = [str(r) for r in results if isinstance(r, BaseException)]
    if failures:
        raise RuntimeError("LLM可用性检查失败: " + "; ".join(failures))


def _format_score_entry(entry: Dict) -> Dict:
    """构建单条评分输入（仅保留必要字段；正文先清洗再截断）。"""
    return {
        "id": entry["id"],
        "title": entry.get("title", "无标题"),
        "source": entry.get("source", "未知来源"),
        "published": entry.get("published", ""),
        "content": clean_for_llm(entry.get("content", ""))[:SCORE_CONTENT_MAX_CHARS],
    }


def _build_score_system_prompt(config: LLMConfig, min_score: int) -> str:
    """构建批量评分静态 system prompt，同一轮所有批次保持字节一致。"""
    domain_standard = _build_domain_sections(config, "domain_standard")
    score_standard = _build_domain_sections(config, "score_standard")
    domain_list = _build_domain_list(config)
    return load_prompt(
        config.prompts.score_batch,
        domain_standard=domain_standard,
        score_standard=score_standard,
        domain_list=domain_list,
        min_score=min_score,
    )


def _build_score_user_prompt(entries: List[Dict]) -> str:
    """构建批量评分动态 user prompt（单批紧凑 JSON 数组）。"""
    return compact_json([_format_score_entry(e) for e in entries])


def _build_domain_list(config: LLMConfig) -> str:
    return compact_json(list(config.prompts.domains))


def _build_domain_sections(config: LLMConfig, field_name: str) -> str:
    """按 domain 拼接指定 prompt 字段的文件内容。"""
    return "\n".join(
        f"### {domain}\n{load_prompt(getattr(prompts, field_name)).strip()}"
        for domain, prompts in config.prompts.domains.items()
    )


def _parse_score_response(response: str) -> List[Dict]:
    """解析评分响应，兼容 json_object 模式和旧数组格式。"""
    text = response.strip()

    if text.startswith("```json"):
        text = text[7:]
    elif text.startswith("```"):
        text = text[3:]

    if text.endswith("```"):
        text = text[:-3]

    text = text.strip()

    parsed = None
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        for pattern in (r"\{.*\}", r"\[.*\]"):
            match = re.search(pattern, text, re.DOTALL)
            if not match:
                continue
            try:
                parsed = json.loads(match.group())
                break
            except json.JSONDecodeError:
                continue

    if parsed is None:
        print(f"无法从响应中解析JSON: {response}")
        raise ValueError(f"无法从响应中解析JSON: {response[:200]}...")

    if isinstance(parsed, list):
        return parsed

    if isinstance(parsed, dict):
        for key in ("items", "results", "data", "scores"):
            if isinstance(parsed.get(key), list):
                return parsed[key]

        list_values = [v for v in parsed.values() if isinstance(v, list)]
        if len(list_values) == 1:
            return list_values[0]

    print(f"无法从响应中提取评分数组: {response}")
    raise ValueError(f"无法从响应中提取评分数组: {response[:200]}...")


def _split_entries_for_batch(
        entries: List[Dict],
        max_prompt_chars: int,
        prompt_chars: int,
) -> List[List[Dict]]:
    """将entries分成多个批次，每批不超过max_prompt_chars字符"""
    if not entries:
        return []

    batches = []
    current_batch = []
    current_chars = 0

    # 预留prompt模板和JSON包装的空间
    overhead = prompt_chars + 500

    for index, entry in enumerate(entries):
        new_entry = {
            **entry,
            "id": index,
        }
        # 估算该entry在JSON中的字符数（与评分输入同样先清洗截断）
        entry_chars = len(compact_json(_format_score_entry(new_entry)))

        # 如果当前批次加上这个entry会超出限制，且当前批次不为空，则创建新批次
        if current_chars + entry_chars + overhead > max_prompt_chars and current_batch:
            batches.append(current_batch)
            current_batch = [new_entry]
            current_chars = entry_chars
        else:
            current_batch.append(new_entry)
            current_chars += entry_chars

    # 添加最后一个批次
    if current_batch:
        batches.append(current_batch)

    return batches


def _reconcile_batch_results(
        entries: List[Dict], results: List[Dict], batch_index: int
) -> Tuple[List[Dict], List[str]]:
    """对单批评分结果按 link 过滤，保留可回收结果"""
    entry_links = {entry.get("link") for entry in entries if entry.get("link")}
    error_links = set()
    matched_results = []

    for item in results:
        if not isinstance(item, dict):
            continue
        link = item.get("link")
        if link in entry_links:
            matched_results.append(item)
        else:
            error_links.add(link)

    errors = []
    if error_links:
        error_message = (
            f"批次{batch_index + 1} 评分结果异常:"
            f"生成不存在的链接{error_links}"
        )
        errors.append(error_message)

    return matched_results, errors


async def _score_single_batch(
        entries: List[Dict],
        system_prompt: str,
        batch_index: int = 0,
        session_id: Optional[str] = None,
) -> Optional[List[Dict]]:
    """对单批entries进行评分"""
    user_prompt = _build_score_user_prompt(entries)

    try:
        response = await call_llm(
            user_prompt,
            ModelTier.LOW,
            response_format={"type": "json_object"},
            system_prompt=system_prompt,
            session_id=session_id,
        )
        results = _parse_score_response(response)

        if not isinstance(results, list):
            raise ValueError(f"LLM返回的不是数组: {type(results)}")

        return results

    except Exception as e:
        error_message = f"批次{batch_index + 1} 评分失败: {type(e).__name__}: {e}"
        print(f"⚠️ {error_message}")
        return None


async def score_batch(entries: List[Dict]) -> Tuple[List[Dict], List[str]]:
    """
    批量评分 - 智能分批处理

    根据数据量自动决定分批策略：
    - 小批量：一次性发送
    - 大批量：先发第 1 批预热前缀缓存，再共用同一 session_id 并行处理其余批次

    返回评分结果与成功批次中未入选的链接；失败批次不计入被拒。
    """
    app_config = get_config()
    config = app_config.llm

    if not entries:
        return [], []

    # 获取分批配置
    max_prompt_chars = config.max_prompt_chars
    max_concurrent_batches = config.max_concurrent_batches
    system_prompt = _build_score_system_prompt(config, app_config.filter.min_score)
    batches = _split_entries_for_batch(entries, max_prompt_chars, len(system_prompt))
    print(f"📦 分成 {len(batches)} 个批次评分 (共 {len(entries)} 条)")

    session_id = f"score-{uuid4().hex}"
    first_result = await _score_single_batch(
        batches[0], system_prompt, batch_index=0, session_id=session_id
    )

    if len(batches) == 1:
        batch_results = [first_result]
    else:
        if first_result is None:
            session_id = f"score-{uuid4().hex}"
        semaphore = asyncio.Semaphore(max_concurrent_batches)

        async def score_with_limit(batch_index: int, batch: List[Dict]):
            async with semaphore:
                return await _score_single_batch(
                    batch,
                    system_prompt,
                    batch_index=batch_index,
                    session_id=session_id,
                )

        rest_results = await asyncio.gather(
            *(
                score_with_limit(batch_index, batch)
                for batch_index, batch in enumerate(batches[1:], start=1)
            )
        )
        batch_results = [first_result, *rest_results]

    all_scores = []
    # 评分失败的新闻id
    failure_ids = set()
    for batch, scores in zip(batches, batch_results):
        if scores is None:
            failure_ids.update(entry["id"] for entry in batch)
            continue
        all_scores.extend(scores)

    return _merge_scores(entries, all_scores, failure_ids)


def _merge_scores(
        entries: List[Dict], scores: List[Dict], failure_ids: set[int]
) -> Tuple[List[Dict], List[str]]:
    """将评分结果合并到原始entries中"""
    # 构建 id:score 映射
    score_map = {
        _id: s
        for s in scores
        if (_id := s.get("id")) is not None and isinstance(_id, int)
    }

    merged = []
    exclude_link = []
    for index, entry in enumerate(entries):
        if index in failure_ids:
            continue
        link = entry.get("link")
        score_data = score_map.get(index)
        if not score_data:
            exclude_link.append(link)
            continue
        # 确保 score 为整数类型
        score_value = score_data.get("score", entry.get("score"))
        if isinstance(score_value, str):
            try:
                score_value = int(score_value)
            except (ValueError, TypeError):
                score_value = 0

        merged.append(
            {
                **entry,
                "tags": score_data.get("tags", entry.get("tags", [])),
                "domain": score_data.get("domain", entry.get("domain", "")),
                "score": score_value,
                "summary": score_data.get("summary", entry.get("summary", "")),
            }
        )
    if exclude_link:
        print(f"🧹 评分过滤链接共 {len(exclude_link)} 条 | 无效 id : {len(scores) - len(score_map)} 条 : ")
        print("\n".join(exclude_link))
    return merged, exclude_link


def _get_push_prompt_entries(entries: List[Dict]) -> List[Dict]:
    """正文为空，用summary内容替代，同时移除summary；正文统一清洗"""
    result = []
    for entry in entries:
        content = entry.get("content", "")
        summary = entry.get("summary")
        new_entry = {**entry}
        if not content:
            new_entry["content"] = summary
        new_entry["content"] = clean_for_llm(new_entry.get("content", ""))
        new_entry.pop("summary", None)
        result.append(new_entry)
    return result


async def generate_immediate_push(
        entries: List[Dict],
        recent_push_context: str = "",
        domain: str = None,
) -> Tuple[str, Optional[str]]:
    """生成即时推送内容

    Args:
        entries: 原始entries列表（调用方已筛选好高分条目）
        recent_push_context: 近期推送上下文，用于去重
        domain: 当前快讯所属 domain，用于选择 domain 专属即时推送 prompt
    """
    config = get_config().llm
    try:
        prompts = config.prompts.domains.get((domain or "").strip())
        if not prompts or not prompts.immediate_push:
            raise ValueError(f"未配置 domain={domain or ''} 的 immediate_push prompt")

        new_entries = _get_push_prompt_entries(entries)

        # 直接使用传入的entries，转为JSON格式传给prompt
        prompt = load_prompt(
            prompts.immediate_push,
            count=len(new_entries),
            entries=compact_json(new_entries),
            recent_push_context=recent_push_context,
        )

        return await call_llm(prompt, ModelTier.LOW), None
    except Exception as e:
        error_message = f"生成即时推送失败: {type(e).__name__}: {e}"
        print(f"⚠️ {error_message}")
        return "", error_message


async def compose_digest(
        entries: List[Dict],
        context: List[Dict],
        recent_push_context: str = "",
        domain: str = None,
) -> str:
    """生成定时汇总推送内容

    Args:
        entries: 原始entries列表
        context: 历史碎片化信息（用于去重参考），只保留 title, published, tags, summary, source
        recent_push_context: 近期汇总推送上下文，用于去重
        domain: 当前汇总所属 domain，用于选择 domain 专属 digest prompt
    """
    config = get_config().llm
    prompts = config.prompts.domains.get((domain or "").strip())
    if not prompts:
        raise ValueError(f"未配置 domain={domain or ''} 的 digest prompt")

    # context 只保留必要字段，拼接成字符串
    context_text = []
    for c in context:
        tags_str = ", ".join(c.get("tags", [])) if c.get("tags") else ""
        context_text.append(
            f"[score: {c.get('score', 0)}] title:{c.get('title', '')}\n"
            f"published: {c.get('published', '')}\n"
            f"tags: {tags_str}\n"
            f"source: {c.get('source', '')}\n"
            f"summary: {c.get('summary', '')}"
        )

    # 裁剪字符数
    digest_entries = list(entries)
    original_entry_count = len(digest_entries)
    max_input_tokens = config.digest_max_input_tokens

    while True:
        new_entries = _get_push_prompt_entries(digest_entries)
        prompt = load_prompt(
            prompts.digest,
            count=len(new_entries),
            entries=compact_json(new_entries),
            context="\n\n".join(context_text),
            recent_push_context=recent_push_context,
            date=datetime.now().strftime("%Y-%m-%d"),
        )

        input_tokens = _count_digest_tokens(prompt)
        if input_tokens <= max_input_tokens:
            break

        if not digest_entries:
            raise ValueError(
                f"digest prompt 超过 token 上限: {max_input_tokens}"
            )

        digest_entries.remove(
            min(digest_entries, key=_digest_entry_removal_key)
        )

    removed_entry_count = original_entry_count - len(digest_entries)
    if removed_entry_count:
        print(
            f"✂️ [{domain or 'digest'}] token裁剪 | 上限: {max_input_tokens}, "
            f"最终: {input_tokens}, 保留: {len(digest_entries)} 条, "
            f"移除: {removed_entry_count} 条"
        )

    try:
        return await call_llm(prompt, ModelTier.MEDIUM)
    except Exception:
        raise
