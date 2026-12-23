"""Google Patents detail pages and offline document ingestion.

Only the detail reader performs HTTP. Query links are for human navigation.
Web claims are the unedited visible text of the content node, alongside
the exact source bytes. Local claims are slices of the decoded text layer.
Derived annotations never replace either source.
"""

from __future__ import annotations

from collections import Counter
from contextlib import contextmanager
from contextvars import ContextVar
import csv
from email.utils import parsedate_to_datetime
from functools import lru_cache
import hashlib
import io
from pathlib import Path
import random
import re
import threading
import time
from urllib.parse import urlencode, urlsplit
import urllib.request

import requests
from bs4 import BeautifulSoup


_HOST = "https://patents.google.com"
_CODES = re.compile(r"[A-Z]{2}(?:RE|PP|[A-Z])?\d{3,15}[A-Z]\d{0,2}")
_DETAIL = re.compile(
    r"https://patents\.google\.com/patent/([A-Za-z0-9_-]+)(?:/([a-z]{2,3}))?/?(?:[?#].*)?"
)
_LANG = {
    "CN": "zh",
    "TW": "zh",
    "JP": "ja",
    "KR": "ko",
    "FR": "fr",
    "DE": "de",
    "RU": "ru",
    "ES": "es",
    "IT": "it",
    "BR": "pt",
    "PT": "pt",
    "AT": "de",
    "NL": "nl",
    "PL": "pl",
    "FI": "fi",
    "SE": "sv",
}
_PAGE_SIZE = 5
_PDF_LOCK = threading.Lock()  # PDFium and the shared OCR session are not reentrant.
_HTTP_LOCK = threading.Lock()
_NEXT_GET = 0.0
_DISCONNECTED_UNTIL = 0.0
_RESTRICTED_UNTIL = 0.0
_LAST_PROXY = None
PATENT_ROUTE = "system"
_PACING = ContextVar("patent_pacing", default=(2.0, 4.0, None, None))
_ROBOTS_UNTIL = 0.0
_ROBOTS = ""
_STOP = set(
    """the a an at of if for from it with this that in by on as or are was to and is
to its first second has each where comprising includes said wherein one having such
according claim claims method patent system apparatus provided 权利要求 所述 所有 根据
一种 以及 这样 多个 其特征在于 特征 在于 至少 其中 所以 一个 方法 组件 设置 包括
连接 可以 进行 以上 以下 通过 用于 一种 其他 相应 之间 方案 具有 发明 专利 本发明
提供 技术 上述 采用 第一 第二 第三 使得 检索 智能 分析 帮我 查询 相关 公司 有限公司
公开 实用新型 申请 说明书 申请人 发明人 权利要求书 权利 要求 摘要""".split()
)


def keywords(text: str) -> list[str]:
    """Rank local terms by repetition and first occurrence, no external calls."""
    text = (text or "")[:16000]
    terms = []
    if re.search(r"[\u3400-\u9fff]", text):
        import jieba

        jieba.setLogLevel(30)
        parts = jieba.cut(text, HMM=False)
    else:
        parts = re.findall(r"[A-Za-z][\w-]+", text)
    for part in parts:
        part = part.casefold()
        if (
            2 <= len(part) <= 44
            and part not in _STOP
            and re.fullmatch(r"[a-z\u3400-\u9fff][\w-]+", part)
            and not _CODES.fullmatch(part.upper())
        ):
            terms.append(part)
    counts = Counter(terms)
    return [term for term, _ in counts.most_common(12)]


def _number(value: str) -> str:
    value = value.strip()
    match = _DETAIL.fullmatch(value)
    if match:
        value = match[1]
    value = re.sub(r"[ ,，/\-]", "", value.upper())
    return value if _CODES.fullmatch(value) else ""


def _numbers(query: str) -> list[str]:
    # Recognize an all-number list, never parse arbitrary prose as a request.
    found = []
    for part in re.split(r"[,;，；、\s]+", query.strip()):
        if part:
            key = _number(part)
            if not key:
                key = _number(query)
                return [key] if key else []
            found.append(key)
    return list(dict.fromkeys(found))


def _url(number: str, lang: str = "") -> str:
    return f"{_HOST}/patent/{number}/{lang or _LANG.get(number[:2], 'en')}"


def search_url(query: str) -> str:
    """Prepare a Google Patents browser URL, preserving explicit field filters."""
    query = query.strip()
    if key := _number(query):
        return _url(key)
    params = []

    def field(m):
        params.append((m[1].lower(), m[2].strip('"')))
        return " "

    q = re.sub(
        r'(?<!\S)(assignee|inventor|country|status|language|before|after|cpc):("[^"]+"|\S+)',
        field,
        query,
        flags=re.I,
    ).strip()
    if q:
        key = (
            "assignee"
            if re.search(r"(?:公司|集团|研究院|大学|\b(?:inc|gmbh|ltd|corp)\.?)$", q, re.I)
            else "q"
        )
        params.insert(0, (key, q))
    return _HOST + "/?" + urlencode(params)


def search(query: str, page: int = 1) -> dict:
    """Fetch a page of explicit numbers. No programmatic Google search-page access."""
    if not query.strip() or page < 1:
        raise ValueError("请输入检索条件，页码从 1 开始。")
    nums = _numbers(query)
    start = (page - 1) * _PAGE_SIZE
    items, errors = [], []
    if not nums:
        errors.append(
            "未执行关键词自动采集。请打开 Google Patents 检索页，下载 CSV 后导入，或输入完整公开号（含类型码）。"
        )
    for num in nums[start : start + _PAGE_SIZE]:
        try:
            items.append(fetch(num))
        except (ValueError, RuntimeError) as exc:
            errors.append(f"{num}：{exc}")
    return {
        "items": items,
        "url": search_url(query),
        "more": start + _PAGE_SIZE < len(nums),
        "total": len(nums) or None,
        "warning": "；".join(errors),
    }


def direct_session() -> requests.Session:
    """Never inherit HTTP(S)_PROXY, WinINET, netrc or a proxy fallback."""
    session = requests.Session()
    session.trust_env = False
    session.proxies = {}
    return session


def _windows_proxy_exceptions():
    """Return the current user's exception list without resolving a remote hostname."""
    try:
        import winreg
    except ImportError:
        return ""
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"
        ) as key:
            value, _ = winreg.QueryValueEx(key, "ProxyOverride")
        return str(value or "")
    except FileNotFoundError:
        return ""


def _bypass_patent_host(host, exceptions):
    # urllib's Windows bypass helper runs blocking DNS and reverse DNS before
    # testing even a literal hostname. The proxy should resolve the remote host.
    from fnmatch import fnmatchcase

    target = host.casefold().rstrip(".")
    for entry in exceptions.split(";"):
        pattern = entry.strip().casefold()
        if not pattern:
            continue
        if pattern == "<local>":
            if "." not in target:
                return True
            continue
        pattern = pattern.removeprefix("https://").rstrip("/").rstrip(".")
        if fnmatchcase(target, pattern) or fnmatchcase(target + ":443", pattern):
            return True
    return False


def patent_proxy(host="patents.google.com"):
    """Read Windows' live manual proxy switch, even when the desktop shell uses NO_PROXY."""
    if PATENT_ROUTE != "system" or not hasattr(urllib.request, "getproxies_registry"):
        return ""
    try:
        proxies = urllib.request.getproxies_registry()
        if not proxies or _bypass_patent_host(host, _windows_proxy_exceptions()):
            return ""
        value = proxies.get("https", "")
        if not value:
            return ""
        u = urlsplit(value)
        if (
            u.scheme not in ("http", "https")
            or not u.hostname
            or u.port == 0
            or "@" in u.netloc
            or u.path not in ("", "/")
            or u.query
            or u.fragment
            or re.search(r"[\s\\?#]", value)
        ):
            raise ValueError
    except (ValueError, TypeError, OSError, re.error):
        raise ValueError(
            "Windows 系统代理连接失败，请检查 HTTP/HTTPS 地址、端口和绕过列表，代理地址不得包含凭据。"
        ) from None
    return value


@contextmanager
def pacing(settings, cancel=None, progress=None):
    """Keep timing and job callbacks scoped to this caller, including translated pages."""
    lo, hi = float(settings.get("delay_min", 2)), float(settings.get("delay_max", 4))
    if not 2 <= lo <= hi <= 60:
        raise ValueError("详情间隔应为 2 到 60 秒，最小值不能大于最大值。")
    token = _PACING.set((lo, hi, cancel, progress))
    try:
        yield
    finally:
        _PACING.reset(token)


def _wait(seconds, cancel=None):
    """Wait cooperatively so pausing and cancelling work during long intervals."""
    while seconds > 0:
        if cancel and cancel():
            raise InterruptedError("任务已中断")
        step = min(seconds, 0.25) if cancel else seconds
        time.sleep(step)
        seconds -= step
    if cancel and cancel():
        raise InterruptedError("任务已中断")


def retry_after(response):
    """Interpret Retry-After as seconds or an HTTP date."""
    raw = response.headers.get("Retry-After", "").strip()
    if raw.isascii() and raw.isdigit():
        return int(raw) if len(raw) <= 10 else 10**10
    try:
        return max(0, parsedate_to_datetime(raw).timestamp() - time.time())
    except (ValueError, TypeError, OverflowError, OSError):
        return 0


def network_issue(exc):
    """Never display the raw exception, which can include proxy credentials."""
    if isinstance(exc, requests.exceptions.ProxyError):
        return "代理连接失败，请检查 Windows 代理开关、端口、认证和代理程序运行状态"
    if isinstance(exc, requests.exceptions.SSLError):
        return "TLS 证书校验或握手失败，请检查系统时间与证书链"
    if isinstance(exc, requests.ConnectTimeout):
        return "建立连接超时，请检查网络线路与防火墙"
    if isinstance(exc, requests.Timeout):
        return "读取响应超时"
    if isinstance(exc, requests.ConnectionError):
        return "无法连接或连接中断，请检查域名解析及网络线路"
    return "网络请求异常"


def _get(path: str, max_bytes: int, *, probe=False) -> bytes:
    """Only called under _HTTP_LOCK. Never switch route on failure or retry access denials."""
    global _NEXT_GET, _DISCONNECTED_UNTIL, _LAST_PROXY, _RESTRICTED_UNTIL
    proxy = patent_proxy()
    if proxy != _LAST_PROXY:
        _LAST_PROXY = proxy
        _DISCONNECTED_UNTIL = 0
    route = "系统代理连接" if proxy else "直连"
    stage = "robots.txt" if path == "/robots.txt" else "详情"
    label = f"Google Patents {route}失败（{stage}）"
    if time.monotonic() < _RESTRICTED_UNTIL:
        raise RuntimeError("Google Patents 暂时限制请求，请稍后重试。")
    if not probe and time.monotonic() < _DISCONNECTED_UNTIL:
        raise RuntimeError(label + "，已暂停网络请求一分钟，请运行网络诊断。")
    lo, hi, cancel, progress = _PACING.get()
    attempts = 1 if probe else 3
    delay = 0
    for attempt in range(attempts):
        delay = max(delay, _NEXT_GET - time.monotonic())
        if progress and delay > 0:
            progress(
                f"Google Patents · {stage} · 等待 {delay:.1f} 秒"
                + (f"后重试（第 {attempt} 次）" if attempt else "")
            )
        _wait(delay, cancel)
        delay = 2 ** (attempt + 1)
        try:
            with (
                direct_session() as session,
                session.get(
                    _HOST + path,
                    headers={"User-Agent": "PatentMind/2.0 (interactive desktop patent research)"},
                    proxies={"https": proxy} if proxy else {},
                    timeout=(5, 8) if probe else (12, 32),
                    stream=True,
                    allow_redirects=False,
                ) as response,
            ):
                status = response.status_code
                if status != 200:
                    pause = retry_after(response)
                    if status in {403, 429, 503} or pause > 30:
                        pause = max(60, pause)
                        _RESTRICTED_UNTIL = time.monotonic() + pause
                        raise RuntimeError(
                            f"{label}，站点限制请求或暂停服务（HTTP {status}），暂停 {pause:.0f} 秒。"
                        )
                    if status in {408, 500, 502, 504} and attempt + 1 < attempts:
                        delay = max(delay, pause)
                        continue
                    if status == 407:
                        raise RuntimeError(
                            label + "，代理要求身份验证（HTTP 407），请检查 Windows 系统代理。"
                        )
                    if stage == "详情" and status in {400, 404, 410}:
                        raise RuntimeError(f"Google Patents 详情不可用（HTTP {status}），请核对公开号。")
                    raise RuntimeError(f"{label}，HTTP {status}，请检查公开号和网络。")
                out = bytearray()
                for chunk in response.iter_content(65536):
                    if len(out) + len(chunk) > max_bytes:
                        raise RuntimeError(f"{stage} 超过在线解析大小限制，已停止读取。")
                    out.extend(chunk)
                _DISCONNECTED_UNTIL = 0
                return bytes(out)
        except requests.RequestException as exc:
            # A failed TCP handshake or proxy setup usually needs user intervention.
            if (
                attempt + 1 < attempts
                and isinstance(
                    exc,
                    (
                        requests.ReadTimeout,
                        requests.ConnectionError,
                        requests.exceptions.ChunkedEncodingError,
                    ),
                )
                and not isinstance(
                    exc,
                    (
                        requests.ConnectTimeout,
                        requests.exceptions.SSLError,
                        requests.exceptions.ProxyError,
                    ),
                )
            ):
                continue
            _DISCONNECTED_UNTIL = time.monotonic() + 60
            raise RuntimeError(f"{label}，{network_issue(exc)}。已暂停网络请求一分钟。") from None
        finally:
            _NEXT_GET = time.monotonic() + random.uniform(lo, hi)


def _allowed(robots: str, path: str) -> bool:
    """Require explicit permission for details. Do not infer consent from errors."""
    agents, generic, specific = set(), [], []
    in_rules = has_specific = False
    for line in robots.splitlines():
        name, _, value = line.split("#")[0].partition(":")
        name, value = name.strip().lower(), value.strip()
        if name == "user-agent":
            if in_rules:
                agents.clear()
            agents.add(value.lower())
            has_specific |= value.lower() == "patentmind"
            in_rules = False
        elif name in {"allow", "disallow"}:
            in_rules = True
            if not value or not agents.intersection({"*", "patentmind"}):
                continue
            pattern = re.escape(value.removesuffix("$")).replace(r"\*", ".*")
            if re.match(pattern + ("$" if value.endswith("$") else ""), path):
                rules = specific if "patentmind" in agents else generic
                rules.append((len(value), name == "allow"))
    rules = specific if has_specific else generic
    return bool(rules and max(rules)[1])


def _check_robots(path, *, probe=False):
    global _ROBOTS, _ROBOTS_UNTIL
    if probe or time.monotonic() >= _ROBOTS_UNTIL:
        _ROBOTS_UNTIL = 0
        try:
            _ROBOTS = _get("/robots.txt", 512000, probe=probe).decode("utf-8-sig")
        except UnicodeDecodeError:
            raise RuntimeError("无法解析 Google Patents robots.txt，已限制请求。") from None
        _ROBOTS_UNTIL = time.monotonic() + 3600
    if not _allowed(_ROBOTS, path):
        raise RuntimeError("Google Patents robots.txt 未确认允许读取详情，已限制请求并停止自动采集。")


def probe_google():
    """Test the selected route and verify live permission without downloading a patent."""
    with _HTTP_LOCK:
        _check_robots("/patent/CN000000000B/zh", probe=True)


def _detail(number: str, lang: str):
    path = _url(number, lang)[len(_HOST) :]
    with _HTTP_LOCK:
        _check_robots(path)
        return _get(path, 32 * 1024 * 1024)


def fetch(number: str) -> dict:
    key = _number(number)
    if not key:
        raise ValueError("需输入含国家及类型码的公开号，格式示例 CN000000000B、US00000000B2。")
    doc = _html(_detail(key, ""), expected=key)
    # WO and EP numbers in particular cannot predict the source language.
    if doc["translated"] and doc["original_language"] and doc["lang"] != doc["original_language"]:
        doc = _html(_detail(key, doc["original_language"]), expected=key)
    return doc


def _asset(url: str) -> str:
    if re.fullmatch(r"https://patentimages\.storage\.googleapis\.com/[a-zA-Z0-9_./-]+", url):
        return url
    return ""


def _html(raw: bytes, expected: str = "") -> dict:
    soup = BeautifulSoup(
        raw.decode("utf-8-sig"), "html.parser", preserve_whitespace_tags={"section", "pre", "textarea"}
    )
    root = soup.select_one("article.result") or soup

    def text(selector, parent=root):
        node = parent.select_one(selector)
        return node.get_text().strip() if node else ""

    def all_values(selector):
        return list(
            dict.fromkeys(v.get_text().strip() for v in root.select(selector) if v.get_text().strip())
        )

    def content(kind):
        tag = root.select_one(f'section[itemprop="{kind}"] [itemprop="content"]')
        return tag.get_text() if tag else ""

    key = _number(text("dd[itemprop=publicationNumber]"))
    canonical = soup.select_one("link[rel=canonical]")
    url = canonical.get("href", "") if canonical else ""
    if not key or key != _number(url) or (expected and key != expected):
        raise ValueError("未找到与公开号一致的 Google Patents 详情页，已拒绝导入。")
    lang = _DETAIL.fullmatch(url)[2] or ""
    translated_from = text("[itemprop=translatedLanguage]")
    translated = bool(translated_from or root.select_one("section[itemprop=claims] .google-src-text"))
    original = ""
    for option in root.select("dd[itemprop=otherLanguages]"):
        code = text("[itemprop=code]", option)
        if translated_from == text("[itemprop=name]", option) and re.fullmatch("[a-z]{2,3}", code):
            original = code
            break

    def refs(*types):
        rows = root.find_all(attrs={"itemprop": types})
        values = (
            n.get_text()
            for row in rows
            for n in row.select("[itemprop=publicationNumber], [itemprop=representativePublication]")
        )
        return list(dict.fromkeys(k for v in values if (k := _number(v)) and k != key))

    links = {
        "similar": refs("similarDocuments"),
        "versions": refs("directAssociations", "pubs"),
        "family": refs("docdbFamily", "applications"),
        "cites": refs("backwardReferences", "backwardReferencesOrig", "backwardReferencesFamily"),
        "cited_by": refs("forwardReferences", "forwardReferencesOrig", "forwardReferencesFamily"),
    }
    grant = ""
    for event in root.select("dd[itemprop=events]"):
        if text("[itemprop=type]", event) == "granted":
            grant = text("time[itemprop=date]", event)
            break
    family = re.search(r"ID\s*=\s*(\d+)", text("section[itemprop=family] h2"))
    pdf = root.select_one("a[itemprop=pdfLink]")
    claims = "" if translated else content("claims")
    classification = [n for n in all_values("[itemprop=Code]") if "/" in n]
    warnings = []
    if translated:
        warnings.append("此页面含译文，权利要求未作原文入库，请获取原文版本。")
    elif not claims.strip():
        warnings.append("详情页未提供可提取的权利要求，请核对原始 PDF。")
    if root.select_one('section[itemprop="claims"] img, section[itemprop="claims"] math'):
        warnings.append("权利要求含图片或公式，文本层可能不完整，须回查原件。")
    return _annotate(
        dict(
            number=key,
            title=text("[itemprop=title]"),
            lang=lang,
            url=_url(key, lang),
            application=text("dd[itemprop=applicationNumber]"),
            assignee="、".join(
                all_values("dd[itemprop=assigneeOriginal]") or all_values("dd[itemprop=assigneeCurrent]")
            ),
            assignee_current="、".join(all_values("dd[itemprop=assigneeCurrent]")),
            inventor="、".join(all_values("dd[itemprop=inventor]")),
            published=text("time[itemprop=publicationDate]"),
            priority=text("time[itemprop=priorityDate]"),
            filing=text("time[itemprop=filingDate]"),
            grant=grant,
            family=family[1] if family else "",
            status=text("[itemprop=legalStatusIfi] [itemprop=status]"),
            ipc="、".join(classification),
            keywords=all_values("dd[itemprop=priorArtKeywords]"),
            abstract=content("abstract").strip(),
            description=content("description").strip(),
            claims=claims,
            pdf_url=_asset(pdf.get("href", "")) if pdf else "",
            images=[
                u for n in root.select("meta[itemprop=full]") if (u := _asset(n.get("content", "")))
            ],
            related=list(dict.fromkeys(k for refs_ in links.values() for k in refs_)),
            links=links,
            snapshot=raw,
            source_kind="google" if expected else "html",
            translated=translated,
            original_language=original,
            warnings=warnings,
        )
    )


_CLAIM_START = re.compile(
    r"(?im)(?:^|(?<=\f))[ \t]*(?:[A-Z]{2}\s?\d{4,15}\s?[A-Z]\d?\s+)?(?:#{1,4}[ \t]*)?"
    r"(?:权[ \t]*利[ \t]*要[ \t]*求(?:[ \t]*书)?|權利要求書|claims?|what is claimed(?: is)?|we claim|i claim|"
    r"patentansprüche|revendications|特許請求の範囲|청구범위)"
    r"[ \t]*(?:[（(]\d+[）)]|\d+[ \t]*/[ \t]*\d+[ \t]*页)?[ \t]*"
    r"(?:[:：][ \t]*(?:\r?\n)?|\r?\n)"
)
_CLAIM_END = re.compile(
    r"(?im)(?:^|(?<=\f))[ \t]*(?:[A-Z]{2}\s?\d{4,15}\s?[A-Z]\d?\s+)?(?:#{1,4}[ \t]*)?"
    r"(?:说[ \t]*明[ \t]*书(?:[ \t]*附[ \t]*图)?|附图|摘[ \t]*要|技术领域|背景技术|"
    r"description|abstract|drawings|technical field|background(?: of the invention)?|references cited)"
    r"[ \t]*(?:\d+[ \t]*/[ \t]*\d+[ \t]*页)?[ \t]*(?:[:：]|\r?$)"
)
_CLAIM_NUMBER = re.compile(
    r"(?im)(?:^|(?<=\f))[ \t]*(?:[【\[(（]?(?:权利要求|請求項|claim)[ \t]*)?(\d{1,4})[ \t]*[.．、】\])）：:](?!\d)"
)
_REFERENCE = re.compile(
    r"(?i)(?:权利要求|claims?|請求項)[ \t]*((?:\d+[ \t]*(?:(?:or|and|to|至|和|及|或|、|,|，|~|～|–|-)[ \t]*)?)+)"
)
_NUMBER_TEXT = re.compile(
    r"(?i)(?<![a-z0-9])(?:[A-Z]{2})[ \t-]*(?:RE|PP|[A-Z])?[ \t]*\d(?:[ ,/-]?\d){2,14}[ \t-]*[A-Z]\d{0,2}(?![a-z0-9])"
)


def _annotate(doc):
    """All offsets refer to the unmodified claims string. References are hints."""
    for key in (
        "number title assignee inventor published abstract claims description status url "
        "pdf_url lang family ipc filing priority grant application"
    ).split():
        doc.setdefault(key, "")
    doc.setdefault("ocr", False)
    doc.setdefault("related", [])
    doc.setdefault("warnings", [])
    doc.setdefault("snapshot", "")
    if not doc.get("keywords"):
        doc["keywords"] = keywords(
            " ".join(
                [doc["title"]] * 3 + [doc["abstract"], doc["claims"][:2500], doc["description"][:600]]
            )
        )
    claims = doc["claims"]
    doc["claims_sha256"] = hashlib.sha256(claims.encode("utf-8")).hexdigest() if claims else ""
    starts = list(_CLAIM_NUMBER.finditer(claims))
    index = []
    for i, match in enumerate(starts):
        n = int(match[1])
        end = starts[i + 1].start() if i + 1 < len(starts) else len(claims)
        refs = set()
        for ref in _REFERENCE.finditer(claims, match.end(), min(end, match.end() + 600)):
            refs.update(int(x) for x in re.findall(r"\d{1,4}", ref[1]) if 0 < int(x) < n)
            for a, b in re.findall(r"(\d{1,4})\s*(?:to|至|~|～|–|-)\s*(\d{1,4})", ref[1]):
                if 0 < int(a) < int(b) < n and int(b) - int(a) < 100:
                    refs.update(range(int(a), int(b) + 1))
        index.append(
            {
                "number": n,
                "start": match.start(),
                "end": end,
                "references": sorted(refs),
                "type_hint": "从属候选" if refs else "独立候选",
            }
        )
    doc["claim_spans"] = index
    return doc


def _claim_slice(text):
    start = _CLAIM_START.search(text)
    if not start:
        return "", []
    end = _CLAIM_END.search(text, start.end())
    lo, hi = start.end(), end.start() if end else len(text)
    return text[lo:hi], [
        text.count("\f", 0, lo) + 1,
        text.count("\f", 0, hi - (text[hi - 1 : hi] == "\f")) + 1,
    ]


def _local(text, filename, kind, ocr_pages=(), cover=""):
    if not text.strip():
        raise ValueError("未提取到有效文字，请核对文档是否清晰、完整。")
    # Front matter can be extracted by columns. Claims always use the raw text layer.
    head = (cover or text.partition("\f")[0])[:5500]

    def field(pattern):
        match = re.search(r"(?im)(?:" + pattern + r")[ \t.:：]*(?:\r?\n)?[ \t]*([^\r\n\f]{1,240})", head)
        return match[1].strip() if match else ""

    def date(pattern):
        value = field(pattern)
        found = re.search(r"(\d{4})[./年-](\d{1,2})[./月-](\d{1,2})", value)
        if found:
            return f"{found[1]}-{found[2].zfill(2)}-{found[3].zfill(2)}"
        months = "jan feb mar apr may jun jul aug sep oct nov dec".split()
        found = re.search(r"([a-z]{3})[a-z.]* +(\d{1,2}),? +(\d{4})", value.lower())
        if found and found[1] in months:
            return f"{found[3]}-{months.index(found[1]) + 1:02d}-{int(found[2]):02d}"
        return ""

    title = field(r"发明名称|实用新型名称|外观设计名称|专利名称|^标题|^title") or field(r"[（(]54[）)]")
    if cover:
        multiline = re.search(r"(?s)\(54\)(.+?)\(\d{2}\)", head)
        if multiline:
            title = " ".join(multiline[1].split())[:240]
    assignee = field(r"申请人|专利权人|assignees?|applicants?") or field(r"[（(](?:71|73)[）)]")
    inventor = field(r"发明人|inventors?") or field(r"[（(](?:72|75)[）)]")
    key_match = _NUMBER_TEXT.search(field(r"公告号|公开号|专利号|patent no|pub\. no|publication number"))
    if not key_match:
        key_match = _NUMBER_TEXT.search(filename) or _NUMBER_TEXT.match(head.lstrip())
    key = _number(key_match.group(0)) if key_match else ""
    abstract = ""
    marker = re.search(r"(?im)(?:^|[（(]57[）)])[ \t]*(?:摘要|abstract)[ \t:：]*", head)
    if marker:
        abstract = re.split(
            r"(?mi)^[ \t]*(?:权\s*利\s*要\s*求(?:书)?|说明书|(?:\d+ )?claims|description)\s*[:：,\r\n]",
            head[marker.end() :],
            1,
        )[0].strip()
    claims, pages = _claim_slice(text)
    if not claims and kind == "txt" and _CLAIM_NUMBER.match(text.lstrip()):
        claims = text
    warnings = []
    if not claims.strip():
        warnings.append("未定位权利要求，请提供含权利要求标题的文件或原文。")
    if ocr_pages:
        warnings.append("扫描件识别结果待核验，须与原始页面逐字核对。")
    elif kind == "pdf":
        warnings.append("PDF 文本层的栏序、公式和断行请与原件核对。")
    lang = (
        "zh"
        if re.search(r"[\u3400-\u9fff]", text[:5000])
        else "en"
        if re.search("[A-Za-z]{3}", text[:5000])
        else ""
    )
    return _annotate(
        dict(
            number=key,
            title=title or filename,
            assignee=assignee,
            inventor=inventor,
            published=date(r"公开日|公告日|publication date|pub\. date|date of patent"),
            priority=date(r"优先权日|priority date"),
            grant=date(r"授权公告日|grant date|date of patent"),
            filing=date(r"申请日|filing date|filed:"),
            application=field(r"申请号|application no|appl\. no"),
            claims=claims,
            description=text,
            abstract=abstract,
            lang=lang,
            ocr=bool(ocr_pages),
            ocr_pages=list(ocr_pages),
            claim_pages=pages if kind == "pdf" else [],
            warnings=warnings,
            source_kind=kind,
        )
    )


@lru_cache(maxsize=1)
def _ocr():
    from rapidocr_onnxruntime import RapidOCR

    return RapidOCR(intra_op_num_threads=3, inter_op_num_threads=1)


def _needs_ocr(page, text):
    if not text.strip() or text.count("\ufffd") > len(text) / 12:
        return True
    # A scanned page may contain an electronic page number or stamp only.
    if len(text.strip()) < 40:
        from pypdfium2.raw import FPDF_PAGEOBJ_IMAGE

        width, height = page.get_size()
        for image in page.get_objects(filter=[FPDF_PAGEOBJ_IMAGE]):
            left, bottom, right, top = image.get_bounds()
            if abs((right - left) * (top - bottom)) > 0.5 * width * height:
                return True
    return False


def _read_pdf(path, progress):
    import pypdfium2 as pdfium

    pages, ocr_pages = [], []
    cover = ""
    with _PDF_LOCK:
        try:
            doc = pdfium.PdfDocument(path)
        except pdfium.PdfiumError as exc:
            raise ValueError("无法打开 PDF，请检查文件格式、损坏或密码保护。") from exc
        try:
            for i in range(len(doc)):
                if progress:
                    progress(i + 1, len(doc))
                page = doc[i]
                try:
                    layer = page.get_textpage()
                    txt = layer.get_text_bounded(errors="replace")
                    if i == 0 and "United States Patent" in txt[:200]:
                        middle = page.get_width() / 2
                        cover = (
                            layer.get_text_bounded(right=middle)
                            + "\n"
                            + layer.get_text_bounded(left=middle)
                        )
                    layer.close()
                    if _needs_ocr(page, txt):
                        bmp = page.render(scale=min(2.25, 2100.0 / max(page.get_size())))
                        try:
                            lines, _ = _ocr()(bmp.to_numpy(), use_cls=False)
                            rendered = "\n".join(line[1] for line in lines or [])
                            if rendered and (len(rendered) > len(txt.strip()) or "\ufffd" in txt):
                                txt = rendered
                                ocr_pages.append(i + 1)
                        finally:
                            bmp.close()
                    pages.append(txt)
                finally:
                    page.close()
        finally:
            doc.close()
    return _local("\f".join(pages), path.stem, "pdf", ocr_pages, cover)


def _decode(raw):
    encodings = ["utf-16"] if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else ["utf-8-sig", "gb18030"]
    for encoding in encodings:
        try:
            result = raw.decode(encoding)
            if "\x00" not in result:
                return result
        except UnicodeDecodeError:
            pass
    raise ValueError("文本编码无法识别，请上传 UTF-8、UTF-16 或 GB18030 文本。")


def _csv(text):
    """Read Google Patents CSV, including the optional 'search URL' preamble."""

    def norm(v):
        return re.sub(r"[\s_/-]+", "", v.casefold().lstrip("\ufeff"))

    rows = csv.reader(io.StringIO(text, newline=""))
    identifiers = {
        "id",
        "patentnumber",
        "publicationnumber",
        "公开号",
        "专利号",
        "公开公告号",
        "resultlink",
        "结果链接",
    }
    for row in rows:
        headers = [norm(s) for s in row]
        if identifiers.intersection(headers):
            break
    else:
        raise ValueError("CSV 缺少公开号或结果链接列，请导入 Google Patents 的原始导出文件。")
    docs, skipped = [], 0
    for row in rows:
        values = dict(zip(headers, row))
        if not any(row):
            continue

        def value(*names):
            return next((values[name].strip() for name in names if values.get(name)), "")

        key = _number(value("id", "patentnumber", "publicationnumber", "公开号", "专利号", "公开公告号"))
        link = value("resultlink", "结果链接")
        linked_key = _number(link)
        if (link and (not linked_key or key and linked_key != key)) or not (key or linked_key):
            skipped += 1
            continue
        key = key or linked_key
        docs.append(
            _annotate(
                dict(
                    number=key,
                    title=value("title", "标题", "名称") or key,
                    url=_url(key),
                    assignee=value("assignee", "申请人", "受让人"),
                    inventor=value("inventorauthor", "inventor", "发明人"),
                    published=value("publicationdate", "公开日"),
                    filing=value("filingcreationdate", "filingdate", "申请日"),
                    priority=value("prioritydate", "优先权日"),
                    grant=value("grantdate", "授权日"),
                    abstract=value("abstract", "摘要"),
                    source_kind="csv",
                    warnings=["CSV 仅有著录数据，需按公开号补充详情。"],
                )
            )
        )
    if not docs:
        raise ValueError("CSV 中未发现含国家及类型码的有效公开号，请核对数据。")
    if skipped:
        docs[0]["warnings"].append(f"已跳过 {skipped} 条无效公开号或来源不匹配的数据。")
    return docs


def parse_file(path: str, progress=None) -> list[dict]:
    path = Path(path)
    ext = path.suffix.casefold()
    if ext == ".pdf":
        return [_read_pdf(path, progress)]
    if ext in {".html", ".htm"}:
        return [_html(path.read_bytes())]
    if ext == ".csv":
        return _csv(_decode(path.read_bytes()))
    if ext in {".txt", ".md"}:
        return [_local(_decode(path.read_bytes()), path.stem, "txt")]
    raise ValueError("请选择 PDF、TXT、Markdown 或 Google Patents 的 CSV、HTML 文件。")
