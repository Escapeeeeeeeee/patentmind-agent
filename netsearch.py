"""Bounded, lazy patent discovery. The host owns each paid request and its budget.

DeepSeek Search documents 1–50 results and no cursor. Use distinct queries, not
undocumented page parameters or Google search endpoints. An adapter that actually
supplies next_cursor may opt into fetch_page(query, count, cursor=token).
"""

from __future__ import annotations

from datetime import date
import math
import re
import time

import requests

import sources
from sources import _wait


# Replace one technical expression at a time. Retain the rest of the user's query,
# including field filters, exclusions and quoted phrases.
_TERMS = (
    ("散热", "冷却", "thermal management"),
    ("电机", "马达", "electric motor"),
    ("电池", "蓄电池", "battery"),
    ("光伏", "太阳能电池", "photovoltaic"),
    ("传感器", "感测器", "sensor"),
    ("控制器", "控制装置", "controller"),
    ("机器人", "机械人", "robot"),
    ("夹具", "夹持装置", "clamping device"),
    ("固定", "紧固", "fastening"),
    ("连接器", "接插件", "connector"),
    ("密封", "封闭", "sealing"),
    ("检测", "测量", "detection"),
    ("过滤", "滤清", "filtration"),
    ("图像识别", "影像识别", "image recognition"),
    ("无线充电", "无线电能传输", "wireless charging"),
)
_PROTECTED = re.compile(r'((?:^|\s)(?:-|\w+:)(?:"[^"]*"|\S+)|"[^"]*")')


def _variants(query):
    parts = _PROTECTED.split(query)
    for group in _TERMS:
        for term in group:
            pattern = re.compile(
                r"\b" + re.escape(term) + r"\b" if term.isascii() else re.escape(term), re.I
            )
            if not any(pattern.search(s) for s in parts[::2]):
                continue
            for synonym in group:
                if synonym != term:
                    replacement = f" {synonym} " if synonym.isascii() else synonym
                    yield "".join(
                        s if i % 2 else pattern.sub(replacement, s) for i, s in enumerate(parts)
                    ).strip()
    # For topics outside the small local glossary, emphasize technical words
    # from the query without dropping the other terms or weakening filters.
    text = " ".join(parts[::2])
    for word in sources.keywords(text)[:3]:
        if word not in {"and", "or", "not"}:
            pattern = re.compile(
                r"\b" + re.escape(word) + r"\b" if word.isascii() else re.escape(word), re.I
            )
            yield "".join(
                s if i % 2 else pattern.sub(r' "\g<0>" ', s) for i, s in enumerate(parts)
            ).strip()


def expand(query, expand_keywords=True):
    """Yield distinct provider queries in descending priority, starting with the input."""

    def planned():
        yield query
        variants = iter(_variants(query)) if expand_keywords else iter(())
        first = next(variants, None)
        if first:
            yield first
        # DeepSeek's documented filters refer to indexed web pages, never
        # represent legal patent publication dates. Respect explicit bounds.
        dated = not re.search(r"(?i)(?:^|\s)(?:before|after):", query)
        year = date.today().year
        if dated:
            yield f"{query} after:{year - 2}-12-31 before:{year + 1}-01-01"
        if not re.search(r"(?i)(?:^|\s)(?:language|lang):", query):
            for lang in ("zh", "en"):
                yield query + " lang:" + lang
        yield from variants
        if dated:
            for start in range(year - 3, year - 41, -2):
                yield f"{query} after:{start - 1}-12-31 before:{start + 2}-01-01"
            yield f"{query} before:{year - 39}-01-01"

    used = set()
    for item in planned():
        identity = " ".join(item.casefold().split())
        if identity and identity not in used:
            used.add(identity)
            yield item


def stream(query, limit, fetch_page, progress=None, cancel=None, settings=None):
    """Yield unique normalized publications on demand. Only the host fetches detail pages."""
    settings = settings or {}
    progress = progress or (lambda message: None)

    def check():
        if cancel and cancel():
            raise InterruptedError("任务已中断")

    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 500:
        raise ValueError("检索上限须为 1 到 500 的整数。")
    if not isinstance(query, str) or not query.strip():
        raise ValueError("请输入检索条件。")
    query = query.strip()
    check()
    numbers = sources._numbers(query)
    if numbers:
        progress(f"输入了 {len(numbers)} 个不重复公开号，按顺序读取前 {min(limit, len(numbers))} 个。")
        for number in numbers[:limit]:
            check()
            yield number
        return

    interval = float(settings.get("page_delay", 4))
    if not 4 <= interval <= 120:
        raise ValueError("检索批次间隔须为 4 到 120 秒。")
    # Leave room for deduplication while capping cost even when there is no budget.
    maximum = 2 + 2 * math.ceil(limit / 50)
    maximum = max(1, min(maximum, int(settings.get("max_batches", maximum))))
    variants = expand(query, settings.get("expand_keywords", True))
    seen, cursors = set(), set()
    batch, stagnant, earliest = 0, 0, 0.0
    cursor = None
    while batch < maximum and len(seen) < limit:
        check()
        if cursor is None:
            term = next(variants, None)
            if term is None:
                break
            cursors.clear()
            if batch == 1:
                progress(
                    "搜索接口未提供下一页游标，按不同检索式分批检索并去重。日期按网页筛选，专利公开日期需核对原文。"
                )
        delay = earliest - time.monotonic()
        if delay > 0:
            progress(f"等待 {delay:.1f} 秒再检索下一批。")
            _wait(delay, cancel)
        batch += 1
        count = min(50, limit)
        method = "游标翻页" if cursor is not None else "分批检索"
        progress(
            f"Google Patents 候选 · {method}第 {batch} 批 · 已去重 {len(seen)}/{limit} · {term[:240]}"
        )
        check()
        page = fetch_page(term, count) if cursor is None else fetch_page(term, count, cursor=cursor)
        earliest = time.monotonic() + interval
        check()
        if page.get("error"):
            progress(page.get("warning") or "候选检索失败，本次停止。")
            return
        before = len(seen)
        for raw in page.get("numbers", []):
            check()
            number = sources._number(raw) if isinstance(raw, str) else ""
            if number and number not in seen:
                seen.add(number)
                yield number
                if len(seen) == limit:
                    break
        added = len(seen) - before
        progress(f"第 {batch} 批新增 {added} 个公开号，累计 {len(seen)}/{limit}。")
        stagnant = 0 if added else stagnant + 1
        if stagnant >= 2:
            progress("连续两批没有新增公开号，已停止补检。")
            break
        cursor = page.get("next_cursor")
        if cursor is not None:
            if not isinstance(cursor, str) or not cursor.strip() or cursor in cursors:
                progress("下一页游标无效或重复，已停止翻页。")
                break
            cursors.add(cursor)
    progress(f"共检索 {batch} 批，去重后 {len(seen)} 个候选公开号，上限 {limit}。结果可能不完整。")


def diagnose():
    """No key, prompt, paid endpoint or database. Report the actual selected routes."""

    def probe(kind):
        start = time.monotonic()
        route = "直连" if kind == "deepseek" or sources.PATENT_ROUTE == "direct" else "系统代理"
        ok = False
        try:
            if kind == "deepseek":
                with (
                    sources.direct_session() as session,
                    session.get(
                        "https://api.deepseek.com/models",
                        proxies={},
                        timeout=(5, 8),
                        allow_redirects=False,
                        stream=True,
                    ) as response,
                ):
                    code = response.status_code
                    ok = code in {200, 401}
                    message = (
                        f"网络可达（HTTP {code}），未验证密钥。"
                        if ok
                        else f"模型列表接口返回 HTTP {code}，请检查网络与服务状态。"
                    )
            else:
                route = "系统代理" if sources.patent_proxy() else "直连"
                sources.probe_google()
                ok = True
                message = "robots.txt 可达，允许读取示例专利详情路径。"
        except requests.RequestException as exc:
            message = sources.network_issue(exc)
        except (RuntimeError, ValueError) as exc:
            message = str(exc)
        return dict(ok=ok, route=route, message=message, ms=round((time.monotonic() - start) * 1000))

    deepseek, google = probe("deepseek"), probe("google")
    message = "\n".join(
        f"{name} · {item['route']} · {item['ms']} ms · {item['message']}"
        for name, item in (("DeepSeek", deepseek), ("Google Patents", google))
    )
    return dict(ok=deepseek["ok"] and google["ok"], message=message, deepseek=deepseek, google=google)
