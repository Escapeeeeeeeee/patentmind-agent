"""Offline library maintenance. Mutations require a fresh, matching preview."""

from __future__ import annotations

from collections import Counter, defaultdict
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import secrets
import tempfile

from storage import dumps, index_document, now, sha, storefile

_READ = {"audit", "duplicates", "classify", "cleanup"}
_ACTIONS = dict(
    trash="移入回收站",
    restore="从回收站恢复",
    unlink="从当前项目移除",
    purge="彻底删除",
    merge="合并重复文献",
    repair="修复缺失索引和副本",
    organize="保存自动分类",
)
_COLUMNS = """docs.id,number,title,assignee,published,created,claimhash,original,snapshot,
    category,deleted,deleted_at,json_extract(data,'$.ipc') ipc,
    json_extract(data,'$.alternate_snapshots') alternate_snapshots,
    json_extract(data,'$.alternate_originals') alternate_originals,
    json_extract(data,'$.ocr') ocr,
    EXISTS(SELECT 1 FROM ft WHERE rowid=docs.id) has_ft,
    EXISTS(SELECT 1 FROM vectors WHERE doc=docs.id) has_vector,
    (SELECT count(*) FROM links WHERE doc=docs.id) projects"""
_BRIEF = "id number title assignee published created claimhash deleted deleted_at category".split()
_VALID_FILES = dict(
    originals=r"[0-9a-f]{64}\.(pdf|txt|csv|md|html?)",
    snapshots=r"[0-9a-f]{64}\.html",
    claims=r"[0-9a-f]{64}\.txt",
    structured=r"[1-9][0-9]*\.json",
)


def _stats(db, project):
    return db.one(
        """SELECT count(*) n,coalesce(sum(created>=?),0) added,
        coalesce(sum(claimhash!=''),0) claims,
        coalesce(sum(EXISTS(SELECT 1 FROM vectors WHERE doc=docs.id)),0) AS [indexed],
        coalesce(sum(NOT EXISTS(SELECT 1 FROM ft WHERE rowid=docs.id)),0) missing_index,
        coalesce(sum(NOT EXISTS(SELECT 1 FROM links WHERE doc=docs.id)),0) unlinked,
        coalesce(sum(EXISTS(SELECT 1 FROM links WHERE doc=docs.id AND project=?)),0) local,
        (SELECT count(*) FROM docs WHERE deleted=1) trash
        FROM docs WHERE deleted=0""",
        now()[:10],
        project,
    )


def _category(row):
    match = re.search(r"\b([A-HY]\d\d[A-Z])", str(row["ipc"] or "").upper())
    if match:
        return "IPC " + match.group(1)
    if not row["number"]:
        return "本地资料"
    return "待补充分类"


def _files(row):
    yield "structured", str(row["id"]) + ".json"
    if row["claimhash"]:
        yield "claims", row["claimhash"] + ".txt"
    if row["snapshot"]:
        yield "snapshots", row["snapshot"]
    for name in json.loads(row["alternate_snapshots"] or "[]"):
        yield "snapshots", name
    if row["original"]:
        yield "originals", row["original"]
    for name in json.loads(row["alternate_originals"] or "[]"):
        yield "originals", name


def _path(db, sub, name):
    if not isinstance(name, str) or not re.fullmatch(_VALID_FILES[sub], name):
        return None
    path = db.base / sub / name
    if path.is_symlink() or path.resolve() != path or not path.is_relative_to(db.base):
        return None
    return path


def _issues(db, row):
    issues, fixes = [], []
    if not row["claimhash"]:
        issues.append("缺少权利要求")
    if row["ocr"]:
        issues.append("OCR 文字待复核")
    if not row["projects"]:
        issues.append("未关联项目")
    if not row["has_ft"]:
        fixes.append("缺少全文索引")
    if not row["has_vector"]:
        issues.append("待建向量索引")
    for sub, name in _files(row):
        path = _path(db, sub, name)
        if not path:
            issues.append("文件名或路径异常")
        elif not path.is_file():
            if sub == "claims":
                fixes.append("缺少权利要求副本")
            elif sub == "structured":
                fixes.append("缺少结构化副本")
            else:
                issues.append("缺少原件" if sub == "originals" else "缺少网页快照")
    return issues, fixes


def _duplicate_reasons(rows):
    buckets = defaultdict(list)
    for r in rows:
        for key, label in [
            ("number", "公开号相同"),
            ("claimhash", "权利要求文本相同"),
            ("title", "标题相同"),
        ]:
            value = re.sub(r"\s+", "", r[key] or "").casefold()
            if value and value != "未命名资料":
                buckets[label, value].append(r["id"])
    reasons = defaultdict(list)
    for (label, _), group in buckets.items():
        if len(group) > 1:
            for i in group:
                reasons[i].append(f"{label}（组 #{min(group)}）")
    return reasons


def _report(db, action, rows, offset, limit):
    counts = Counter()
    items = []
    duplicates = _duplicate_reasons(rows) if action in ("duplicates", "cleanup") else {}
    for r in rows:
        reasons = list(duplicates.get(r["id"], []))
        category = _category(r)
        if action == "classify":
            reasons = [category]
        elif action in ("audit", "cleanup"):
            issues, fixes = _issues(db, r)
            if action == "cleanup":
                issues = [s for s in issues if s != "待建向量索引"]
            reasons.extend(issues + fixes)
        if not reasons:
            continue
        counts.update(dict.fromkeys((s.split("（组 #")[0] for s in reasons), 1))
        item = {k: r[k] for k in _BRIEF}
        item.update(category=category, reason="、".join(reasons), deleted=bool(r["deleted"]))
        items.append(item)
    label = dict(
        classify="分类预览",
        cleanup="本地清理候选，需逐篇复核",
        audit="发现待核查文献",
        duplicates="可能重复或存在多个版本",
    )[action]
    return dict(
        items=items[offset : offset + limit],
        total=len(items),
        ids=[r["id"] for r in items],
        groups=[dict(label=k, n=n) for k, n in counts.most_common()],
        summary=f"{label}，共 {len(items)} 篇。未修改文献。",
    )


def _references(db, ids):
    data = dumps(ids)
    links = db.rows(
        "SELECT project,doc FROM links WHERE doc IN (SELECT value FROM json_each(?)) ORDER BY project,doc",
        data,
    )
    attached = db.rows(
        """SELECT DISTINCT t.id,t.attached FROM topics t,json_each(t.attached) a
                          WHERE a.value IN (SELECT value FROM json_each(?)) ORDER BY t.id""",
        data,
    )
    saved = db.rows(
        """SELECT topic,doc,position FROM trash_attachments
                      WHERE doc IN (SELECT value FROM json_each(?)) ORDER BY topic,position""",
        data,
    )
    refs = db.rows(
        """SELECT DISTINCT m.id,m.topic FROM messages m,json_each(m.refs) r
                    WHERE r.value IN (SELECT value FROM json_each(?)) ORDER BY m.id""",
        data,
    )
    return links, attached, saved, refs


def _purge_files(db, ids, rows):
    names = set(pair for row in rows for pair in _files(row))
    shared = set()
    others = db.c.execute(
        """SELECT id,claimhash,snapshot,original,
                          json_extract(data,'$.alternate_snapshots') alternate_snapshots,
                          json_extract(data,'$.alternate_originals') alternate_originals
                          FROM docs WHERE id NOT IN (SELECT value FROM json_each(?))""",
        (dumps(ids),),
    )
    for row in others:
        shared.update(names.intersection(_files(row)))
    paths = []
    for sub, name in sorted(names - shared):
        path = _path(db, sub, name)
        if path is None:
            raise ValueError("文献包含异常路径，请核查原件后操作")
        if path.is_file():
            paths.append(path)
    return paths, len(shared)


@contextmanager
def _stage(db, paths):
    """Put files back if either a move or the subsequent SQLite commit fails."""
    if not paths:
        yield
        return
    tmp = Path(tempfile.mkdtemp(prefix=".purge-", dir=db.base))
    moved = []
    try:
        for path in paths:
            target = tmp / (path.parent.name + "-" + path.name)
            os.replace(path, target)
            moved.append((path, target))
        yield
    except BaseException:
        for path, target in reversed(moved):
            os.replace(target, path)
        tmp.rmdir()
        raise
    for _, target in moved:
        target.unlink()
    tmp.rmdir()


def _trash(c, ids, attached):
    selected = set(ids)
    for topic in attached:
        old = json.loads(topic["attached"])
        # Positions include previously removed entries, even across separate trash operations.
        absent = {
            r[0]
            for r in c.execute("SELECT position FROM trash_attachments WHERE topic=?", (topic["id"],))
        }
        pos = 0
        for i in old:
            while pos in absent:
                pos += 1
            if i in selected:
                c.execute(
                    "INSERT OR REPLACE INTO trash_attachments VALUES(?,?,?)", (i, topic["id"], pos)
                )
            pos += 1
        c.execute(
            "UPDATE topics SET attached=? WHERE id=?",
            (dumps([i for i in old if i not in selected]), topic["id"]),
        )
    c.execute(
        "UPDATE docs SET deleted=1,deleted_at=? WHERE id IN (SELECT value FROM json_each(?))",
        (now(), dumps(ids)),
    )


def _restore(db, c, ids, saved):
    for row in saved:
        t = db.one("SELECT attached FROM topics WHERE id=?", row["topic"])
        if t:
            old = json.loads(t["attached"])
            if row["doc"] not in old:
                missing = db.one(
                    "SELECT count(*) n FROM trash_attachments WHERE topic=? AND position<?",
                    row["topic"],
                    row["position"],
                )["n"]
                old.insert(max(0, row["position"] - missing), row["doc"])
                c.execute("UPDATE topics SET attached=? WHERE id=?", (dumps(old), row["topic"]))
        c.execute("DELETE FROM trash_attachments WHERE doc=? AND topic=?", (row["doc"], row["topic"]))
    c.execute(
        "UPDATE docs SET deleted=0,deleted_at='' WHERE id IN (SELECT value FROM json_each(?))",
        (dumps(ids),),
    )


def _purge(db, c, ids):
    c.execute("INSERT OR REPLACE INTO prefs VALUES(?,?)", ("floor_docs", dumps(db.next_id("docs") - 1)))
    for row in db.rows(
        """SELECT topic,position FROM trash_attachments
                         WHERE doc IN (SELECT value FROM json_each(?)) ORDER BY position DESC""",
        dumps(ids),
    ):
        c.execute(
            "UPDATE trash_attachments SET position=position-1 WHERE topic=? AND position>?",
            (row["topic"], row["position"]),
        )
    for table, field in [
        ("trash_attachments", "doc"),
        ("links", "doc"),
        ("vectors", "doc"),
        ("ft", "rowid"),
        ("docs", "id"),
    ]:
        c.execute(
            f"DELETE FROM {table} WHERE {field} IN (SELECT value FROM json_each(?))", (dumps(ids),)
        )
    selected = set(ids)
    for task in db.rows(
        """SELECT DISTINCT t.id,t.results FROM tasks t,json_each(t.results) r
                          WHERE r.value IN (SELECT value FROM json_each(?))""",
        dumps(ids),
    ):
        remaining = [i for i in json.loads(task["results"]) if i not in selected]
        c.execute("UPDATE tasks SET results=? WHERE id=?", (dumps(remaining), task["id"]))


def _repair(db, c, row):
    i = row["id"]
    doc = json.loads(db.one("SELECT data FROM docs WHERE id=?", i)["data"])
    if not row["has_ft"]:
        index_document(c, i, doc)
    for sub, name in _files(row):
        if sub not in ("structured", "claims"):
            continue
        path = _path(db, sub, name)
        if not path or path.exists():
            continue
        data = (doc["claims"] if sub == "claims" else dumps(doc)).encode()
        if sub == "claims" and sha(data) != row["claimhash"]:
            raise ValueError("权利要求校验失败，无法重建副本")
        storefile(path, data)


def _merge_error(rows, keep):
    if type(keep) is not int or len(rows) < 2 or keep not in {r["id"] for r in rows}:
        return "请从至少两篇文献中指定要保留的版本"
    target = next(r for r in rows if r["id"] == keep)
    for row in rows:
        if row["claimhash"] and row["claimhash"] != target["claimhash"]:
            return "权利要求不同或保留版本不完整，请分别保留"
        if row["number"] and row["number"] != target["number"]:
            return "请分别保留不同公开号的文献"
        if not row["number"] and not row["claimhash"]:
            return "缺少公开号和权利要求，无法核实重复关系"
    return ""


def run(
    db,
    project,
    action,
    ids=None,
    query="",
    *,
    local=False,
    semantic=False,
    all=False,
    offset=0,
    limit=40,
    confirm=False,
    token="",
    keep=None,
):
    """Compute the exact affected set again at confirmation time, under the database lock."""
    if action not in _READ | set(_ACTIONS) | {"stats", "trash_list", "selection"}:
        raise ValueError("无效的文献库操作")
    if any(type(v) is not bool for v in (local, semantic, all, confirm)):
        raise ValueError("操作选项应为布尔值")
    if ids is None:
        ids = []
    if not isinstance(ids, list) or any(type(i) is not int or i <= 0 or i >= 2**63 for i in ids):
        raise ValueError("文献编号无效")
    ids = list(dict.fromkeys(ids))
    if all and ids:
        raise ValueError("请选择指定文献或全部结果中的一种范围")
    limit, offset = max(1, min(500, int(limit))), max(0, int(offset))
    with db.lock:
        if action == "stats":
            return _stats(db, project)
        scope = project if local or action == "unlink" else 0
        if action == "selection":
            found = db.matching_ids(query, scope, semantic)
            return dict(ids=found, total=len(found))
        if action == "trash_list":
            result = db.find(query, scope, limit, offset, deleted=True)
            result["ids"] = db.matching_ids(query, scope, False, True)
            return result
        deleted = action in ("restore", "purge")
        if action == "merge" and all:
            raise ValueError("合并须明确选择文献")
        if not ids and (all or action in _READ):
            ids = db.matching_ids(query, scope, semantic, deleted)
        elif not ids:
            raise ValueError("请先选择文献")
        where = "deleted=? AND id IN (SELECT value FROM json_each(?))"
        params = [int(deleted), dumps(ids)]
        if scope:
            where += " AND id IN (SELECT doc FROM links WHERE project=?)"
            params.append(scope)
        rows = db.rows(f"SELECT {_COLUMNS} FROM docs WHERE {where} ORDER BY id DESC", *params)
        if len(rows) != len(ids):
            if action == "unlink":
                raise ValueError("部分文献未关联当前项目，请切换到“当前项目”后再选择")
            raise ValueError("所选文献已变更或不在当前范围，请刷新")
        if action in _READ:
            return _report(db, action, rows, offset, limit)
        return _mutate(db, project, action, rows, keep, confirm, token)


def _mutate(db, project, action, rows, keep, confirm, token):
    blocked = ""
    if action == "merge":
        blocked = _merge_error(rows, keep)
    work = [r for r in rows if action != "merge" or r["id"] != keep]
    if action == "repair":
        for r in work:
            r["fixes"] = _issues(db, r)[1]
            if not r["has_vector"]:
                r["fixes"].append("请求后台补建向量索引")
        work = [r for r in work if r["fixes"]]
    if action == "organize":
        work = [r for r in work if r["category"] != _category(r)]
    ids = [r["id"] for r in work]
    links, attached, saved, refs = _references(db, ids)
    topics = {r["id"] for r in attached} | {r["topic"] for r in refs + saved}
    paths, shared = [], 0
    if action == "purge":
        if refs or attached:
            blocked = "仍有话题引用这些文献，无法彻底删除。请保留在回收站。"
        paths, shared = _purge_files(db, ids, work)
    if not ids and not blocked:
        blocked = "没有需要处理的文献"
    if db.one("SELECT 1 FROM tasks WHERE state IN ('running','queued','paused') LIMIT 1"):
        blocked = "有任务尚未完成，请先停止任务或等待任务完成"
    count = len(ids)
    summary = f"{_ACTIONS[action]}，共 {count} 篇。"
    if action == "merge":
        summary += f"保留 #{keep} 并汇集项目关联，其余版本移入回收站，历史引用保持原样。"
    elif action == "trash":
        summary += "保留原件和历史引用，暂时移除待发送附件。"
    elif action == "purge":
        summary += f"永久移除 {len(paths)} 个文件，保留 {shared} 个共享文件。此操作无法撤销。"
    elif action == "unlink":
        summary += "保留全库文献、原件和历史引用。"
    elif action == "repair":
        summary += "仅补建全文索引和缺失副本，向量由后台继续补建。"
    projects = len({r["project"] for r in links})
    # Keep the signature local to this process and independent of routine vector indexing.
    state = [{k: v for k, v in r.items() if k != "has_vector"} for r in rows]
    signature = sha(
        dumps(
            [
                project,
                action,
                keep,
                state,
                links,
                attached,
                saved,
                refs,
                [str(p) for p in paths],
                shared,
                blocked,
            ]
        ).encode()
    )
    if not confirm:
        token = secrets.token_urlsafe(32)
        if len(db._previews) >= 32:
            db._previews.pop(next(iter(db._previews)))
        db._previews[token] = signature
        items = [{k: r[k] for k in _BRIEF} for r in work[:40]]
        return dict(
            action=action,
            preview=True,
            token=token,
            count=count,
            ids=ids,
            items=items,
            projects=projects,
            topics=len(topics),
            messages=len(refs),
            shared=shared,
            files=len(paths),
            blocked=blocked,
            summary=summary,
        )
    if blocked:
        raise ValueError(blocked)
    if not isinstance(token, str) or db._previews.pop(token, None) != signature:
        raise ValueError("请先预览并确认，文献或关联信息变更后须重新预览")
    with _stage(db, paths), db.tx() as c:
        if action == "unlink":
            c.execute(
                "DELETE FROM links WHERE project=? AND doc IN (SELECT value FROM json_each(?))",
                (project, dumps(ids)),
            )
        elif action in ("merge", "trash"):
            if action == "merge":
                c.executemany(
                    "INSERT OR IGNORE INTO links VALUES(?,?)", [(r["project"], keep) for r in links]
                )
            _trash(c, ids, attached)
        elif action == "restore":
            _restore(db, c, ids, saved)
        elif action == "purge":
            _purge(db, c, ids)
        elif action == "organize":
            c.executemany(
                "UPDATE docs SET category=? WHERE id=?", [(_category(r), r["id"]) for r in work]
            )
        elif action == "repair":
            for row in work:
                _repair(db, c, row)
    return dict(action=action, preview=False, count=count, ids=ids, summary=summary)
