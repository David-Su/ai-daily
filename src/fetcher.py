"""RSS抓取模块"""

import asyncio
from datetime import datetime, timedelta
from typing import Dict, List, Optional

import aiohttp
import feedparser
from src.config import get_config


def parse_entry_time(entry) -> Optional[datetime]:
    """解析条目的发布时间 (返回带 UTC 时区的 datetime)"""
    from datetime import timezone

    published_parsed = getattr(entry, "published_parsed", None)
    if published_parsed is not None:
        return datetime(*published_parsed[:6], tzinfo=timezone.utc)

    updated_parsed = getattr(entry, "updated_parsed", None)
    if updated_parsed is not None:
        return datetime(*updated_parsed[:6], tzinfo=timezone.utc)

    return None


def _extract_entry_content(entry) -> str:
    """从 description、summary 与 content 中选取 strip 后原始长度最长的非空文本。"""
    raw_candidates = [
        getattr(entry, "description", None),
        getattr(entry, "summary", None),
    ]
    for item in getattr(entry, "content", None) or ():
        value = item.get("value") if isinstance(item, dict) else getattr(item, "value", None)
        raw_candidates.append(value)

    candidates = [
        value for value in raw_candidates if isinstance(value, str) and value.strip()
    ]
    return max(candidates, key=lambda text: len(text.strip()), default="")


async def fetch_single_feed_async(
    feed_info: Dict,
    cutoff_time: datetime,
    session: aiohttp.ClientSession = None,
) -> List[Dict]:
    """异步获取单个源的条目"""
    entries = []
    timeout = get_config().fetch.timeout
    try:
        url = feed_info["xmlUrl"]
        # 使用完整浏览器请求头，避免被识别为爬虫
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.5",
            "Accept-Encoding": "gzip, deflate",
            "Connection": "keep-alive",
        }

        # 使用 aiohttp 获取 RSS 内容（支持超时）
        if session:
            # 使用传入的 session
            async with session.get(
                url, headers=headers, timeout=aiohttp.ClientTimeout(total=timeout)
            ) as resp:
                if resp.status != 200:
                    print(f"⚠️ HTTP {resp.status}: {url}")
                    return []
                content = await resp.text()
        else:
            # 创建临时 session
            async with aiohttp.ClientSession() as sess:
                async with sess.get(
                    url, headers=headers, timeout=aiohttp.ClientTimeout(total=timeout)
                ) as resp:
                    if resp.status != 200:
                        print(f"⚠️ HTTP {resp.status}: {url}")
                        return []
                    content = await resp.text()

        # 使用 feedparser 解析内容
        feed = feedparser.parse(content)

        for entry in feed.entries:
            pub_date = parse_entry_time(entry)

            # 时间过滤 - RSS通常按时间倒序排列，一旦发现过期直接跳出
            if pub_date and pub_date < cutoff_time:
                break

            # 提取内容
            content = _extract_entry_content(entry)

            entries.append(
                {
                    "title": entry.get("title", "无标题"),
                    "link": entry.get("link", ""),
                    "published": pub_date,
                    "source": feed_info["title"],
                    "content": content,
                    "tags": [],
                    "score": 0,
                    "summary": "",
                }
            )
    except Exception as e:
        print(f"⚠️ 获取失败 {feed_info['title']}: {e}")

    return entries


async def fetch_all_feeds(
    feeds: List[Dict], cutoff_time: datetime
) -> List[Dict]:
    """并发获取所有源的条目"""
    all_entries = []
    fetch_config = get_config().fetch

    # 使用 asyncio.Semaphore 限制并发数
    semaphore = asyncio.Semaphore(fetch_config.max_workers)

    async def fetch_with_limit(feed):
        async with semaphore:
            return await fetch_single_feed_async(feed, cutoff_time)

    # 创建所有任务
    tasks = [fetch_with_limit(feed) for feed in feeds]

    # 并发执行所有任务
    results = await asyncio.gather(*tasks, return_exceptions=True)

    for feed, result in zip(feeds, results):
        if isinstance(result, Exception):
            print(f"⚠️ 获取失败 {feed['title']}: {result}")
        else:
            all_entries.extend(result)

    return all_entries
