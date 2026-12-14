"""数据存储模块 - JSON文件读写"""

import json
import os
import re
import tempfile
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Dict, List, Optional
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from rapidfuzz import fuzz

from src.config import get_config, get_timezone

DEFAULT_PUSH_DOMAIN = "未分类"


def get_fetch_file(d: date = None, data_dir: str = "news-data") -> str:
    """获取fetch文件路径 (使用配置时区)"""
    if d is None:
        d = datetime.now(get_timezone()).date()
    return f"{data_dir}/fetch-{d.isoformat()}.json"


def get_push_file(
    push_time: datetime = None, data_dir: str = "news-data", domain: str = None
) -> str:
    """生成使用配置时区的 push 文件路径。"""
    if push_time is None:
        push_time = datetime.now(get_timezone())
    time_str = push_time.strftime("%Y-%m-%d-%H-%M-%S")
    filename = f"push-{time_str}.md"
    domain_dir = domain or DEFAULT_PUSH_DOMAIN
    return str(Path(data_dir) / "push" / domain_dir / filename)


def get_notify_file(
    d: date = None, data_dir: str = "news-data", domain: str = None
) -> str:
    """获取notify文件路径 (使用配置时区)"""
    if d is None:
        d = datetime.now(get_timezone()).date()
    filename = f"notify-{d.isoformat()}.md"
    if not domain:
        return str(Path(data_dir) / filename)
    return str(Path(data_dir) / "notify" / domain / filename)


def save_notify_file(filepath: str, content: str, domain: str = None):
    """保存即时推送文件（Markdown格式），同一天的内容追加到同一文件"""
    path = Path(filepath)
    path.parent.mkdir(parents=True, exist_ok=True)

    notify_time = datetime.now(get_timezone()).isoformat()
    domain_line = f'domain: "{domain}"\n' if domain else ""

    new_content = f"""---
pushTime: "{notify_time}"
{domain_line}---

{content}

------
"""

    with open(path, "a", encoding="utf-8") as f:
        f.write(new_content)


_LEADING_NOISE_RE = re.compile(r"^[\W\d_]+", flags=re.UNICODE)
_WHITESPACE_RE = re.compile(r"\s+")
_TRACKING_QUERY_PARAMS = frozenset({"source", "feed_item_type", "ref", "fbclid", "gclid"})


def _clean_title(raw: str) -> str:
    """剥离标题前导的 emoji / 数字序号 / 标点，仅保留文字主体"""
    return _LEADING_NOISE_RE.sub("", raw).strip()


def normalize_url(url: str) -> str:
    """归一化链接用于去重：剥离锚点与常见追踪参数，统一大小写与尾斜杠。"""
    if not url:
        return ""
    raw = str(url).strip()
    parsed = urlparse(raw)
    if not parsed.scheme or not parsed.netloc:
        return raw
    query_pairs = [
        (key, value)
        for key, value in parse_qsl(parsed.query, keep_blank_values=True)
        if not (
            key.lower().startswith(("utm_", "syn-"))
            or key.lower() in _TRACKING_QUERY_PARAMS
        )
    ]
    return urlunparse(
        (
            parsed.scheme.lower(),
            parsed.netloc.lower(),
            parsed.path.rstrip("/"),
            "",
            urlencode(query_pairs),
            "",
        )
    )


def normalize_dedupe_text(value: str) -> str:
    """归一化标题/正文，用于判断重复内容"""
    if not value:
        return ""
    return _WHITESPACE_RE.sub(" ", str(value)).strip().casefold()


def build_dedupe_entry(entry: Dict) -> Dict[str, str]:
    """把普通条目转换为去重 entry"""
    return {
        "link": normalize_url(entry.get("link") or ""),
        "title": normalize_dedupe_text(entry.get("title", "")),
        "content": normalize_dedupe_text(entry.get("content", "")),
    }


def _extract_notify_titles(content: str) -> List[tuple]:
    """从单个 notify 文件内容解析事件清单

    notify 文件结构：多个推送块用 `------` 分隔，每块含
        ---
        pushTime: "..."
        ---
        # 🚨 AI Daily 快讯 | YYYY-MM-DD
        ## 🔥 <标题>
        ## 🌟 <标题>     # 可能有第二条

    返回 [(time_str, title), ...]，time_str 形如 "MM-DD HH:MM"
    """
    results = []
    for block in content.split("------"):
        block = block.strip()
        if not block:
            continue

        time_str = ""
        time_match = re.search(r'pushTime:\s*"([^"]+)"', block)
        if time_match:
            try:
                dt = datetime.fromisoformat(time_match.group(1))
                time_str = dt.strftime("%m-%d %H:%M")
            except (ValueError, TypeError):
                time_str = ""

        for title_match in re.finditer(r"^##\s+(.+)$", block, flags=re.MULTILINE):
            title = _clean_title(title_match.group(1))
            if title:
                results.append((time_str, title))

    return results


def _extract_push_titles(content: str) -> List[tuple]:
    """从单个 push 文件内容解析事件清单

    push 文件结构：
        ---
        pushDate: "..."
        ---
        # 📰 AI Daily 每日精选 | YYYY-MM-DD
        *引言*
        ### 1️⃣ <emoji> <标题>
        ### 2️⃣ <emoji> <标题>

    返回 [(time_str, title), ...]
    """
    results = []
    time_str = ""
    time_match = re.search(r'pushDate:\s*"([^"]+)"', content)
    if time_match:
        try:
            dt = datetime.fromisoformat(time_match.group(1))
            time_str = dt.strftime("%m-%d %H:%M")
        except (ValueError, TypeError):
            time_str = ""

    for title_match in re.finditer(r"^###\s+(.+)$", content, flags=re.MULTILINE):
        title = _clean_title(title_match.group(1))
        if title:
            results.append((time_str, title))

    return results


def _push_file_sort_key(filepath: Path):
    push_time = extract_push_time(str(filepath))
    return (push_time or datetime.min.replace(tzinfo=get_timezone()), str(filepath))


def load_recent_notify_titles(data_dir: str = "news-data", domain: str = None) -> str:
    """加载最近 context_days 天 notify 文件的事件标题清单（仅供 LLM 查重）

    返回紧凑的纯文本清单，每行一条事件，避免把成品推送当成风格范例传回 LLM。
    """
    context_days = get_config().filter.context_days
    data_path = Path(data_dir)
    if not data_path.exists():
        return ""

    tz = get_timezone()
    today = datetime.now(tz).date()

    items = []
    loaded_files = []
    for i in range(context_days):
        d = today - timedelta(days=i)
        notify_file = Path(get_notify_file(d, str(data_path), domain=domain))
        if not notify_file.exists() or notify_file.stat().st_size == 0:
            continue
        try:
            with open(notify_file, "r", encoding="utf-8") as f:
                items.extend(_extract_notify_titles(f.read()))
                loaded_files.append(str(notify_file.relative_to(data_path)))
        except Exception as e:
            print(f"⚠️ 解析 notify 文件失败: {notify_file} | {type(e).__name__}: {e}")
            continue

    if loaded_files:
        scope = f" domain={domain}" if domain else ""
        print(
            f"   📂 已加载 {len(loaded_files)} 个 notify 文件 (titles{scope}): {', '.join(loaded_files)}"
        )

    return "\n".join(f"- [{t}] {title}" if t else f"- {title}" for t, title in items)


def _load_recent_push_titles(
    context_days: int, data_dir: str = "news-data", domain: str = None
) -> str:
    """加载最近 context_days 天 push 文件的事件标题清单（仅供 LLM 查重）"""
    data_path = Path(data_dir)
    if not data_path.exists():
        return ""

    tz = get_timezone()
    today = datetime.now(tz).date()

    items = []
    loaded_files = []
    for i in range(context_days):
        d = today - timedelta(days=i)
        if domain:
            pattern = f"push/{domain}/push-{d.isoformat()}-*.md"
        else:
            pattern = f"push/*/push-{d.isoformat()}-*.md"

        push_files = list(data_path.glob(pattern))
        for push_file in sorted(push_files, key=_push_file_sort_key):
            if push_file.stat().st_size == 0:
                continue
            try:
                with open(push_file, "r", encoding="utf-8") as f:
                    content = f.read()
                    items.extend(_extract_push_titles(content))
                    loaded_files.append(str(push_file.relative_to(data_path)))
            except Exception as e:
                print(f"⚠️ 解析 push 文件失败: {push_file} | {type(e).__name__}: {e}")
                continue

    if loaded_files:
        scope = f" domain={domain}" if domain else ""
        print(
            f"   📂 已加载 {len(loaded_files)} 个 push 文件 (titles{scope}): {', '.join(loaded_files)}"
        )

    return "\n".join(f"- [{t}] {title}" if t else f"- {title}" for t, title in items)


def load_recent_push_titles(data_dir: str = "news-data", domain: str = None) -> str:
    """加载汇总推送的历史标题，使用全局配置的 push_context_days。"""
    return _load_recent_push_titles(
        get_config().filter.push_context_days,
        data_dir=data_dir,
        domain=domain,
    )


def load_recent_push_titles_for_immediate_push(
    data_dir: str = "news-data", domain: str = None
) -> str:
    """加载即时推送查重所需的历史汇总标题，使用 context_days。"""
    return _load_recent_push_titles(
        get_config().filter.context_days,
        data_dir=data_dir,
        domain=domain,
    )


def get_last_push_file(data_dir: str = "news-data", domain: str = None) -> Optional[str]:
    """从news-data目录找到最新的push文件"""
    data_path = Path(data_dir)
    if not data_path.exists():
        return None

    if domain:
        push_files = list((data_path / "push" / domain).glob("push-*.md"))
    else:
        push_files = list(data_path.glob("push/*/push-*.md"))

    return str(max(push_files, key=_push_file_sort_key)) if push_files else None


def extract_push_time(filepath: str) -> Optional[datetime]:
    """从使用配置时区生成的 push 文件名提取时间。"""
    try:
        basename = Path(filepath).name
        match = re.match(
            r"^push-(\d{4}-\d{2}-\d{2}-\d{2}-\d{2}-\d{2})\.md$",
            basename,
        )
        if not match:
            return None
        time_str = match.group(1)
        dt = datetime.strptime(time_str, "%Y-%m-%d-%H-%M-%S")
        return dt.replace(tzinfo=get_timezone())
    except (ValueError, AttributeError):
        return None


def read_entries(filepath: str) -> List[Dict]:
    """读取fetch文件，返回entries列表"""
    path = Path(filepath)
    if not path.exists():
        return []

    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)

    return data.get("entries", [])


def read_fetch_data(filepath: str) -> Dict:
    """读取完整的fetch文件数据（包含meta和entries）"""
    path = Path(filepath)
    if not path.exists():
        return {"meta": {}, "entries": []}

    # 检查文件是否为空
    if path.stat().st_size == 0:
        return {"meta": {}, "entries": []}

    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def save_fetch_file(filepath: str, meta: Dict, entries: List[Dict]):
    """保存fetch文件（JSON格式）"""
    path = Path(filepath)
    path.parent.mkdir(parents=True, exist_ok=True)

    data = {"meta": meta, "entries": entries}
    temp_path = None

    try:
        with tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as f:
            temp_path = Path(f.name)
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())

        temp_path.replace(path)
    except Exception:
        if temp_path and temp_path.exists():
            temp_path.unlink()
        raise


def append_entries(filepath: str, new_entries: List[Dict], meta: Dict = None):
    """追加条目到fetch文件"""
    path = Path(filepath)

    # 读取现有数据
    if path.exists():
        data = read_fetch_data(filepath)
    else:
        data = {"meta": meta or {}, "entries": []}

    # 更新meta（如果提供了）
    if meta:
        data["meta"].update(meta)

    # 去重：基于归一化 link 字段，保留原始 link 原样入库
    existing_links = {normalize_url(e.get("link") or "") for e in data["entries"]}
    for entry in new_entries:
        norm_link = normalize_url(entry.get("link") or "")
        if norm_link not in existing_links:
            data["entries"].append(entry)
            existing_links.add(norm_link)

    # 保存
    save_fetch_file(filepath, data["meta"], data["entries"])
    return len(new_entries)


def save_push_file(
    filepath: str,
    content: str,
    source_count: int,
    total_entries: int,
    domain: str = None,
    push_time: datetime = None,
):
    """保存推送文件（Markdown格式）"""
    path = Path(filepath)
    path.parent.mkdir(parents=True, exist_ok=True)

    if push_time is None:
        push_time = datetime.now(get_timezone())
    frontmatter_lines = [
        "---",
        f'pushDate: "{push_time.isoformat()}"',
    ]
    frontmatter_lines.append(f'domain: "{domain or DEFAULT_PUSH_DOMAIN}"')
    frontmatter_lines.extend(
        [
            f"sourceCount: {source_count}",
            f"totalEntries: {total_entries}",
            "---",
            "",
            "",
        ]
    )
    frontmatter = "\n".join(frontmatter_lines)

    with open(path, "w", encoding="utf-8") as f:
        f.write(frontmatter + content)

def _load_recent_fetch_entries(filepath: str, keep_days: int = 7) -> List[Dict]:
    """加载当前文件及最近 keep_days 天内的 fetch 条目用于跨天去重。"""
    tz = get_timezone()
    today = datetime.now(tz).date()
    data_dir = str(Path(filepath).parent) if filepath else "news-data"

    files = [filepath] if filepath else []
    for offset in range(keep_days):
        day = today - timedelta(days=offset)
        files.append(get_fetch_file(day, data_dir))

    entries = []
    seen_files = set()
    for file in files:
        if not file:
            continue
        path = Path(file)
        resolved = str(path.resolve())
        if resolved in seen_files or not path.exists():
            continue
        seen_files.add(resolved)
        entries.extend(read_entries(file))

    return entries


def load_existing_dedupe_keys(filepath: str, keep_days: int = 7) -> List[Dict[str, str]]:
    """加载近期条目的去重指纹 entry"""
    entries = _load_recent_fetch_entries(filepath, keep_days)
    dedupe_entries = []
    for entry in entries:
        dedupe_entry = build_dedupe_entry(entry)
        if dedupe_entry["link"] or dedupe_entry["title"] or dedupe_entry["content"]:
            dedupe_entries.append(dedupe_entry)
    return dedupe_entries


def is_duplicate_entry(entry: Dict, dedupe_keys: List[Dict[str, str]]) -> bool:
    """判断条目是否命中链接、标题或内容去重 entry"""
    current = build_dedupe_entry(entry)

    return any(
        bool(current["link"] and current["link"] == existing.get("link"))
        or bool(current["title"] and current["title"] == existing.get("title"))
        or bool(current["content"] and current["content"] == existing.get("content"))
        for existing in dedupe_keys
    )


def find_rapidfuzz_duplicate_entry(
        entry: Dict,
        dedupe_keys: List[Dict[str, str]],
        threshold: int,
):
    """用 RapidFuzz 按正文内容相似度判断重复。"""
    content_key = normalize_dedupe_text(entry.get("content", ""))
    if not content_key:
        return None

    for existing in dedupe_keys:
        existing_content = existing.get("content")
        if existing_content and fuzz.ratio(content_key, existing_content) >= threshold:
            return existing
    return None


def add_entry_dedupe_keys(entry: Dict, dedupe_keys: List[Dict[str, str]]):
    """把条目的链接、标题和内容指纹作为单个 entry 加入去重数组"""
    dedupe_entry = build_dedupe_entry(entry)
    if dedupe_entry["link"] or dedupe_entry["title"] or dedupe_entry["content"]:
        dedupe_keys.append(dedupe_entry)


def cleanup_old_files(days: int = 7, data_dir: str = "news-data"):
    """清理超过days天的旧文件"""
    data_path = Path(data_dir)
    if not data_path.exists():
        return

    cutoff = datetime.now() - timedelta(days=days)
    deleted_count = 0

    for pattern in [
        "fetch-*.json",
        "fetch-*.md",
        "push/*/*.md",
        "notify/*/*.md",
        "notify-*.md",
    ]:
        for file in data_path.glob(pattern):
            try:
                date_str = (
                    file.name.replace("fetch-", "")
                    .replace("push-", "")
                    .replace("notify-", "")
                    .replace(".json", "")
                    .replace(".md", "")
                )
                date_parts = date_str.split("-")
                if len(date_parts) >= 3:
                    file_date = date(
                        int(date_parts[0]), int(date_parts[1]), int(date_parts[2])
                    )
                    if file_date < cutoff.date():
                        file.unlink()
                        deleted_count += 1
                        print(f"   🗑️ 删除旧文件: {file.name}")
                        parent = file.parent
                        if parent != data_path and not any(parent.iterdir()):
                            parent.rmdir()
            except (ValueError, OSError):
                continue

    if deleted_count > 0:
        print(f"   ✅ 清理完成: 删除了 {deleted_count} 个旧文件")
