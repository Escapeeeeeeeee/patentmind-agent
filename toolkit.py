"""PatentMind's in-process skill registry.

    toolkit.execute("patent_database_search", {"query": "转子"}, db=app.db)
    toolkit.execute("patent_analyze", {"topic_id": 1, "prompt": "分析独立项"},
                    db=app.db, worker=app.w, ai=True, online=True)

The first two arguments are data. Only the application supplies keyword-only
capabilities such as db, uploads, worker, or the existing job's call method.
Model calls must use the call= path, not a host context. The filesystem is
not scanned for plugins and no Python code is loaded from skill directories.
"""

from __future__ import annotations

from copy import deepcopy
from functools import lru_cache
import hashlib
import json
from pathlib import Path
import re

_BASE = Path(__file__).resolve().parent / "skills"
_READ = ("patent_database_search",)
_ONLINE = ("patent_search", "patent_fetch", "standard_search")
_DESIGN = ("patent_design_alternative", "patent_design_verify")
_TOPIC = ("patent_analyze", "patent_compare", "patent_risk_assess")
_EXTRA = ("patent_reread", "patent_library_review", "web_search")
NAMES = (
    _EXTRA
    + _READ
    + _ONLINE
    + _DESIGN
    + _TOPIC
    + (
        "patent_batch_import",
        "patent_pdf_parse",
        "patent_ocr",
        "patent_keyword_extract",
        "patent_claim_extract",
        "patent_normalize",
        "patent_deduplicate",
        "patent_semantic_search",
        "patent_claim_chart",
        "patent_evidence_verify",
        "patent_report_export",
        "patent_usage_statistics",
    )
)


@lru_cache(maxsize=32)
def _schema(name):
    if name not in NAMES:
        raise ValueError("技能未注册")
    path = _BASE / name.replace("_", "-") / "schema.json"
    data = json.loads(path.read_text("utf-8"))
    if data["type"] != "function" or data["function"]["name"] != name:
        raise ValueError("技能接口与注册名不匹配")
    return data


def schema(name):
    return deepcopy(_schema(name))


def functions(online=False):
    """The small subset of functions exposed to the remote planner."""
    return [schema(name) for name in _READ + (_ONLINE if online else ())]


def _matches(spec, value):
    kind = spec["type"]
    if "enum" in spec and value not in spec["enum"]:
        return False
    if kind == "string":
        return (
            isinstance(value, str)
            and bool(value.strip())
            and spec.get("minLength", 1) <= len(value) <= spec.get("maxLength", 500000)
            and ("pattern" not in spec or re.fullmatch(spec["pattern"], value))
        )
    if kind == "integer":
        return type(value) is int and spec["minimum"] <= value <= spec.get("maximum", 2**63 - 1)
    if kind == "array":
        return (
            isinstance(value, list)
            and spec["minItems"] <= len(value) <= spec["maxItems"]
            and all(_matches(spec["items"], item) for item in value)
            and len(value) == len(set(value))
        )
    return False


def validate(name, args):
    """Validate the subset of JSON Schema used by the bundled definitions."""
    spec = _schema(name)["function"]["parameters"]
    if (
        not isinstance(args, dict)
        or not set(spec["required"]) <= args.keys() <= spec["properties"].keys()
    ):
        raise ValueError("技能参数缺失或包含未授权字段")
    for key, value in args.items():
        if not _matches(spec["properties"][key], value):
            raise ValueError(f"技能参数无效 · {key}")


class _DesignReview:
    """One comparison only. Proposed designs cannot be supplied via JSON arguments."""

    def __init__(self, conflicts, draft, review):
        if not conflicts or not all(
            r.get("relation") in ("对应", "可能等同") and r.get("quote") and r.get("feature")
            for r in conflicts
        ):
            raise PermissionError("尚未确认具体冲突点")
        self._draft, self._review = draft, review
        self._options = None
        self._done = set()

    def invoke(self, name, args):
        if name == "patent_design_alternative":
            if self._options is not None:
                raise RuntimeError("本轮已生成候选")
            candidates = self._draft().get("options")
            self._options = (
                [x for x in candidates if isinstance(x, dict)][:3]
                if isinstance(candidates, list)
                else []
            )
            return {"count": len(self._options)}
        i = args["index"]
        if not self._options or i >= len(self._options) or i in self._done:
            raise PermissionError("缺少本轮可复核的候选")
        self._done.add(i)
        return self._review(self._options[i])


def _upload(files, token):
    if not files or token not in files:
        raise PermissionError("未授权该上传文件")
    path = Path(files[token])
    if path.suffix.lower() not in (".txt", ".md", ".pdf", ".csv", ".html", ".htm"):
        raise ValueError("不支持的上传格式")
    if not path.is_file() or not 0 < path.stat().st_size <= 200 * 1024**2:
        raise ValueError("文件不存在、为空或超过 200 MB")
    return path


def _project_doc(db, project, i):
    if not db.one("SELECT 1 FROM links WHERE project=? AND doc=?", project, i):
        raise PermissionError("当前项目未关联该文献")
    return db.active_doc(i)


def _parts(doc):
    text = doc.get("claims") or ""
    digest = hashlib.sha256(text.encode()).hexdigest() if text else ""
    return dict(
        claims=text,
        claim_spans=doc.get("claim_spans", []),
        claim_pages=doc.get("claim_pages", []),
        ocr=bool(doc.get("ocr")),
        digest=digest,
        intact=bool(digest and digest == doc.get("claimhash")),
        number=doc.get("number", ""),
        warnings=doc.get("warnings", []),
    )


def _chart(db, project, ids):
    rows = []
    for i in ids:
        data = _parts(_project_doc(db, project, i))
        common = dict(doc_id=i, number=data["number"], ocr=data["ocr"], intact=data["intact"])
        if not data["claim_spans"]:
            rows.append(dict(**common, claim=None, text=data["claims"], references=[]))
        for item in data["claim_spans"]:
            rows.append(
                dict(
                    **common,
                    claim=item["number"],
                    text=data["claims"][item["start"] : item["end"]],
                    references=item.get("references", []),
                )
            )
    return {"rows": rows}


def _related(db, project, doc):
    rows = db.rows(
        """SELECT docs.id, docs.number, claimhash, original, json_extract(data,'$.family') family
                      FROM docs JOIN links ON links.doc=docs.id WHERE links.project=? AND docs.deleted=0 AND docs.id!=?""",
        project,
        doc["id"],
    )
    out = []
    for row in rows:
        reasons = [
            label
            for k, label in (
                ("claimhash", "相同权利要求"),
                ("original", "相同原件"),
                ("number", "相同公开号"),
                ("family", "相同专利族"),
            )
            if doc.get(k) and doc[k] == row[k]
        ]
        if reasons:
            out.append(dict(doc_id=row["id"], number=row["number"], reasons=reasons))
    return {"items": out}


def execute(
    name,
    args,
    *,
    db=None,
    worker=None,
    call=None,
    uploads=None,
    online=False,
    ai=False,
    project=1,
    _review=None,
):
    """Dispatch one validated request. Never unpack untrusted data as host kwargs."""
    validate(name, args)
    if name in _ONLINE + ("web_search",) and online is not True:
        raise PermissionError("当前任务未授权联网")
    if call is not None:
        if name not in _READ + _ONLINE + _EXTRA:
            raise PermissionError("当前模型不能直接调用此技能")
        return call(name, args)
    if name in _DESIGN:
        if not isinstance(_review, _DesignReview):
            raise PermissionError("此步骤仅在比对话题核实冲突后执行")
        return _review.invoke(name, args)
    if name in ("web_search", "standard_search"):
        raise PermissionError("官方法规检索需使用已授权任务的检索及计费接口")
    if name == "patent_keyword_extract":
        from sources import keywords

        return {"keywords": keywords(args["text"])}
    if name in ("patent_pdf_parse", "patent_ocr"):
        import sources

        path = _upload(uploads, args["upload"])
        if path.suffix.lower() != ".pdf":
            raise ValueError("仅接受 PDF")
        doc = sources.parse_file(path)[0]
        return {"document": doc, "ocr_pages": doc.get("ocr_pages", [])}
    if db is None:
        raise PermissionError("此技能需要应用提供本地数据库")
    if worker is not None and worker.db is not db:
        raise PermissionError("工作队列与数据库不匹配")
    if name == "patent_fetch":
        import sources

        i, _ = db.ingest(sources.fetch(args["number"]), project)
        return db.active_doc(i)
    if name == "patent_reread":
        return excerpt(_project_doc(db, project, args["id"]), args)
    if name == "patent_library_review":
        import library_ops

        return library_ops.run(db, project, args["action"], query=args.get("query", ""), limit=15)
    if name == "patent_database_search":
        return db.find(args["query"], project)
    if name == "patent_semantic_search":
        return db.similar(args["query"], project, 40)
    if name == "patent_usage_statistics":
        return db.usage()
    if name == "patent_claim_chart":
        return _chart(db, project, args["doc_ids"])
    if "doc_id" in args:
        doc = _project_doc(db, project, args["doc_id"])
        data = _parts(doc)
        if name == "patent_claim_extract":
            return data
        if name == "patent_normalize":
            import sources

            number = doc["number"]
            doc["number"] = sources._number(number) or number
            return {"document": sources._annotate(doc), "original_number": number}
        if name == "patent_deduplicate":
            return _related(db, project, doc)
        if name == "patent_evidence_verify":
            field = args["field"]
            offset = (doc.get(field) or "").find(args["quote"])
            warnings = []
            if data["ocr"]:
                warnings.append("OCR 文字待核验")
            if field == "claims" and not data["intact"]:
                warnings.append("权利要求缺失或校验失败")
            return dict(
                matched=offset >= 0,
                verified=offset >= 0 and not warnings,
                offset=offset,
                number=data["number"],
                warnings=warnings,
                url=doc.get("url", ""),
            )
    if "topic_id" in args:
        t = db.topic(args["topic_id"])
        if t["project"] != project:
            raise PermissionError("所选话题不属于当前项目")
        if name == "patent_report_export":
            import reports

            docs = [db.doc(d["id"]) for d in t["docs"] if d.get("id")]
            path = reports.export(db.root / "reports", args["format"], t["title"], t["messages"], docs)
            return {"file": path.name}
    if worker is None:
        raise PermissionError("此技能需要应用提供任务队列")
    if name == "patent_search":
        return {"task_id": worker.queue("search", project, dict(query=args["query"], online=True))}
    if name == "patent_batch_import":
        from storage import sha, storefile

        paths = [_upload(uploads, token) for token in args["uploads"]]
        jobs = []
        for path in paths:
            raw = path.read_bytes()
            with db.lock:
                file = storefile(db.base / "originals" / (sha(raw) + path.suffix.lower()), raw)
                job = dict(name=path.name[:200], file=file, online=online is True, ai=ai is True)
                jobs.append(worker.queue("import", project, job))
        return {"task_ids": jobs}
    if name in _TOPIC:
        mode = "analyze" if name == "patent_analyze" else "compare"
        if t["mode"] not in (mode, "chat"):
            raise ValueError("话题与技能类型不符")
        job = dict(
            prompt=args["prompt"],
            mode=mode,
            ai=ai is True,
            online=online is True,
            region=t["region"],
            date=t["day"],
            revision=t["revision"],
        )
        return {"task_id": worker.queue("turn", project, job, t["id"])}
    raise ValueError("技能未注册")


def excerpt(doc, args):
    field = args["field"]
    start = args["start"]
    value = doc.get(field) or ""
    return dict(
        id=doc["id"], field=field, start=start, total=len(value), text=value[start : start + 6000]
    )
