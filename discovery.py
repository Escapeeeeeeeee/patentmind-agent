"""Optional direct DeepSeek Search requests for locating source documents.

API schema and pricing https://api-docs.deepseek.com/zh-cn/guides/search/
Patent search returns identifiers only. Evidence must come from sources.fetch.
"""

from __future__ import annotations

import re
import time
from urllib.parse import urlsplit

import requests

from sources import direct_session, network_issue, retry_after, _DETAIL, _number

_API = "https://api.deepseek.com/v1/tools/search"
_STANDARD_DOMAINS = (
    "gov.cn",
    "court.gov.cn",
    "iso.org",
    "iec.ch",
    "gov",
    "europa.eu",
    "wipo.int",
    "epo.org",
    "gov.uk",
    "go.jp",
)
PRICE = 0.005  # CNY for HTTP 200 with at least one result before local filtering.


def web_url(value: str) -> bool:
    """Accept a plain HTTPS link with a DNS name for display. Never fetch returned URLs."""
    if (
        not isinstance(value, str)
        or len(value) > 4096
        or not value.startswith("https://")
        or re.search(r'[\s\x00-\x1f\x7f\\<>()[\]"\x60]', value)
    ):
        return False
    try:
        parsed = urlsplit(value)
    except ValueError:
        return False
    host = parsed.netloc.lower()
    return bool(
        len(host) <= 253
        and re.fullmatch(r"(?:[a-z0-9][a-z0-9-]{0,62}\.)+[a-z]{2,63}", host)
        and not host.endswith((".localhost", ".local", ".internal", ".lan", ".home", ".invalid"))
    )


def official_url(value: str) -> bool:
    """Restrict standard and regulation citations to HTTPS official hosts."""
    if not web_url(value):
        return False
    host = urlsplit(value).netloc.lower()
    return any(host == domain or host.endswith("." + domain) for domain in _STANDARD_DOMAINS)


_PATENT = re.compile(
    r"专利|專利|公开号|授权公告号|权利要求|發明人|申请号|实用新型|patents?\b|"
    r"(?<![a-z0-9])[a-z]{2}[ -]?(?:re|pp|[a-z])?[0-9]{5,15}[ -]?[a-z]\d{0,2}(?![a-z0-9])",
    re.I,
)


def _entry(item, general=False):
    title = item.get("title")
    summary = item.get("summary") or item.get("snippet")
    url = item.get("url")
    if not isinstance(summary, str) or not summary.strip():
        return None
    if general:
        if not web_url(url) or _PATENT.search(url) or _PATENT.search(str(title)):
            return None
    elif not official_url(url):
        return None
    return {
        "title": title.strip()[:240]
        if isinstance(title, str) and title.strip()
        else urlsplit(url).hostname,
        "url": url,
        "summary": summary[:1500],
    }


def find(query: str, key: str, count: int = 8, standards: bool = False) -> dict:
    return _search(query, key, count, "standards" if standards else "patents")


def web(query: str, key: str, count: int = 8) -> dict:
    """Search non-patent topics. Results are untrusted excerpts, never patent evidence."""
    return _search(query, key, count, "web")


def _search(query, key, count, mode):
    result = {"numbers": [], "items": [], "cost": 0.0, "warning": ""}

    def warn(note, *, error=False):
        result["warning"] = note
        if error:
            result["error"] = True
        return result

    if not isinstance(key, str) or not key.strip():
        return warn("未设置 DeepSeek API Key，未执行联网发现。", error=True)
    if not re.fullmatch(r"[!-~]{1,512}", key.strip()):
        return warn("DeepSeek API Key 格式错误，未发送请求。", error=True)
    if not isinstance(count, int) or isinstance(count, bool) or not 1 <= count <= 50:
        return warn("单次搜索请求请设置 1 到 50 条候选。", error=True)
    query = query.strip() if isinstance(query, str) else ""
    if not query or re.search(r"(?i)(?<![a-z0-9_])site\s*[:：]", query):
        return warn("请提供有效关键词，来源域名由应用限定。", error=True)
    if mode == "patents":
        # The search provider does not implement Google Patents field operators.
        query = re.sub(r"(?i)(?<!\S)(?:assignee|inventor|cpc|country|status):", "", query)
        query = re.sub(r"(?i)(?<!\S)language:", "lang:", query)
        scoped = query + " site:patents.google.com"
    elif mode == "standards":
        scoped = query + " " + " OR ".join(f"site:{d}" for d in _STANDARD_DOMAINS)
    elif _PATENT.search(query) or _number(query):
        return warn("专利问题请使用 Google Patents 专利检索，普通网页检索未执行。", error=True)
    else:
        scoped = query
    if len(scoped) > 10000:
        return warn("检索词过长，请缩短后重试。", error=True)
    try:
        with direct_session() as session:
            for attempt in range(3):
                # Retry only definitive, non-billable HTTP errors. A lost response is ambiguous.
                with session.post(
                    _API,
                    headers={"Authorization": f"Bearer {key.strip()}"},
                    json={"query": scoped, "count": count, "need_content": False},
                    proxies={},
                    allow_redirects=False,
                    timeout=(8, 28),
                ) as response:
                    status = response.status_code
                    if status == 200:
                        payload = response.json()
                        break
                    delay = max(2**attempt, retry_after(response))
                    if attempt < 2 and delay <= 8 and (status in (408, 429) or 500 <= status <= 599):
                        time.sleep(delay)
                        continue
                    issue = {
                        400: "参数无效",
                        401: "密钥不可用",
                        402: "余额不足",
                        403: "访问被拒绝",
                        408: "请求超时",
                        429: "请求频率过高",
                    }.get(status, "未完成检索")
                    wait = f"请至少等待 {delay:.0f} 秒。" if delay > 8 else ""
                    return warn(f"DeepSeek Search 直连{issue}（HTTP {status}）。{wait}", error=True)
    except ValueError:
        return warn("DeepSeek Search 直连响应格式无效，用量请核对官方账单。", error=True)
    except requests.RequestException as exc:
        return warn(f"DeepSeek Search 直连失败，{network_issue(exc)}。未使用代理。", error=True)
    rows = payload.get("results") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        return warn("DeepSeek Search 响应格式异常，用量请核对官方账单。", error=True)
    if not rows:
        return warn("未命中候选资料，不代表不存在相关文献。")
    result["cost"] = PRICE
    seen = set()
    for row in rows[:count]:
        if not isinstance(row, dict) or not isinstance(row.get("url"), str):
            continue
        url = row["url"]
        if mode != "patents":
            if url not in seen and (entry := _entry(row, mode == "web")):
                result["items"].append(entry)
                seen.add(url)
        elif _DETAIL.fullmatch(url) and (number := _number(url)) and number not in seen:
            result["numbers"].append(number)
            seen.add(number)
    if not seen:
        return warn("未找到满足来源要求的有效链接，已忽略其他结果。")
    if mode == "standards":
        return warn("法规与标准摘要仅供定位，须核对正式文本、版本和适用范围。")
    if mode == "web":
        return warn("普通网页摘要仅供参考，请核对原文和发布日期。")
    return warn(f"仅发现 {len(seen)} 个 Google Patents 候选公开号，非穷尽检索。")
