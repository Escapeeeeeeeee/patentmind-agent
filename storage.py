"""Local, transaction-backed patent evidence store."""

from __future__ import annotations
import ctypes, hashlib, json, re, sqlite3, threading, zipfile, os, uuid, shutil, tempfile
from pathlib import Path
from contextlib import contextmanager
from datetime import datetime
from ctypes import wintypes


def now():
    return datetime.now().isoformat(timespec="milliseconds")


def search_limit(value):
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,3}", value.strip()):
        value = int(value)
    if type(value) is not int or not 1 <= value <= 500:
        raise ValueError("检索数量须为 1 至 500 的整数")
    return value


def dumps(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def sha(b):
    return hashlib.sha256(b).hexdigest()


def protect(data: bytes, decrypt=False):
    class Blob(ctypes.Structure):
        _fields_ = [("n", wintypes.DWORD), ("b", ctypes.c_void_p)]

    buf = ctypes.create_string_buffer(data)
    arg, result = Blob(len(data), ctypes.addressof(buf)), Blob()
    func = getattr(ctypes.windll.crypt32, "CryptUnprotectData" if decrypt else "CryptProtectData")
    if not func(ctypes.byref(arg), None, None, None, None, 1, ctypes.byref(result)):
        raise ValueError("Windows 无法解锁凭据，请在当前账户重新保存密钥")
    try:
        return ctypes.string_at(result.b, result.n)
    finally:
        ctypes.windll.kernel32.LocalFree(ctypes.c_void_p(result.b))


DEFAULTS = dict(
    model="deepseek-flash",
    policy="balanced",
    patent_route="system",
    temperature=0.15,
    max_tokens=4096,
    timeout=100,
    budget=0,
    daily=0,
    limit=6,
    theme="light",
    region="中国大陆",
    delay_min=2,
    delay_max=4,
    page_delay=4,
)
MODES = {"chat": "AI 对话", "analyze": "专利分析", "compare": "专利比对与改进"}
SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS prefs(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS projects(id INTEGER PRIMARY KEY, title TEXT UNIQUE);
INSERT OR IGNORE INTO projects VALUES (1,'默认项目');
CREATE TABLE IF NOT EXISTS topics(id INTEGER PRIMARY KEY,project INTEGER,mode TEXT,title TEXT,draft TEXT DEFAULT '',
 attached TEXT DEFAULT '[]', revision INTEGER DEFAULT 0, updated TEXT,created TEXT,region TEXT,day TEXT);
CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY,topic INTEGER,role TEXT,content TEXT,created TEXT,
 refs TEXT DEFAULT '[]',state TEXT DEFAULT 'done',model TEXT);
CREATE INDEX IF NOT EXISTS thread_idx ON messages(topic,id);
CREATE TABLE IF NOT EXISTS docs(id INTEGER PRIMARY KEY,identity TEXT UNIQUE,number TEXT,title TEXT,assignee TEXT,
 published TEXT,created TEXT,claimhash TEXT,original TEXT,snapshot TEXT,data TEXT);
CREATE INDEX IF NOT EXISTS number_idx ON docs(number);
CREATE TABLE IF NOT EXISTS vectors(doc INTEGER,part INTEGER,vector BLOB,PRIMARY KEY(doc,part));
CREATE VIRTUAL TABLE IF NOT EXISTS ft USING fts5(number,title,assignee,claims,body,tokenize='unicode61');
CREATE TABLE IF NOT EXISTS links(project INTEGER,doc INTEGER,PRIMARY KEY(project,doc));
CREATE INDEX IF NOT EXISTS links_doc_idx ON links(doc);
CREATE TABLE IF NOT EXISTS trash_attachments(doc INTEGER,topic INTEGER,position INTEGER,PRIMARY KEY(doc,topic));
CREATE TABLE IF NOT EXISTS tasks(id INTEGER PRIMARY KEY,title TEXT,type TEXT,project INTEGER,topic INTEGER,
 state TEXT,detail TEXT,args TEXT,created TEXT,updated TEXT,results TEXT DEFAULT '[]',events TEXT DEFAULT '[]');
CREATE TABLE IF NOT EXISTS usage(id INTEGER PRIMARY KEY,task INTEGER,model TEXT,input INTEGER,output INTEGER,
 cached INTEGER,cost REAL,estimated INTEGER,created TEXT,rates TEXT);
CREATE TABLE IF NOT EXISTS watches(id INTEGER PRIMARY KEY,query TEXT,project INTEGER,last TEXT,days INTEGER,enabled INTEGER);
"""


def _migrate(c):
    # Both the live database and pre-2.0 archives go through this path.
    c.executescript(SCHEMA)
    with c:
        fields = {row[1] for row in c.execute("PRAGMA table_info(docs)")}
        for field, definition in [
            ("deleted", "INTEGER NOT NULL DEFAULT 0"),
            ("deleted_at", "TEXT NOT NULL DEFAULT ''"),
            ("category", "TEXT NOT NULL DEFAULT ''"),
        ]:
            if field not in fields:
                c.execute(f"ALTER TABLE docs ADD COLUMN {field} {definition}")
        c.execute("CREATE INDEX IF NOT EXISTS docs_trash_idx ON docs(deleted,deleted_at)")


def indextext(t):
    t = str(t or "").lower()
    return " ".join(re.findall(r"[a-z0-9]+|[\u3400-\u9fff]", t))


def index_document(c, i, d):
    parts = [d.get(k) for k in ("number", "title", "assignee", "claims")]
    parts.append(
        " ".join(
            str(d.get(k) or "")
            for k in ("abstract", "description", "inventor", "keywords", "ipc", "family", "application")
        )
    )
    c.execute("DELETE FROM ft WHERE rowid=?", (i,))
    c.execute(
        "INSERT INTO ft(rowid,number,title,assignee,claims,body) VALUES(?,?,?,?,?,?)",
        (i, *map(indextext, parts)),
    )


def storefile(path, b):
    if not path.is_file():
        tmp = path.with_suffix("." + uuid.uuid4().hex + ".part")
        tmp.write_bytes(b)
        os.replace(tmp, path)
    return path.name


def _keep_sources(data, primary, extra):
    """Keep a reference to each content-addressed copy of an imported document."""
    for kind, old, new in zip(("originals", "snapshots"), primary, extra):
        if old and new and old != new:
            key = "alternate_" + kind
            data[key] = list(dict.fromkeys(data.get(key, []) + [new]))


class Library:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.base = self.root / "patents"
        for name in ["originals", "snapshots", "claims", "backups", "structured", "inbox"]:
            (self.base / name).mkdir(parents=True, exist_ok=True)
        self.path = self.base / "patents.sqlite3"
        self.lock = threading.RLock()
        self._previews = {}
        self.c = sqlite3.connect(self.path, timeout=20, check_same_thread=False)
        self.c.row_factory = sqlite3.Row
        _migrate(self.c)
        self.write(
            "UPDATE tasks SET state='interrupted',detail='程序已退出，已保留进度' WHERE state IN ('queued','running','paused')"
        )
        self.write("UPDATE messages SET state='interrupted' WHERE state='running'")

    @contextmanager
    def tx(self):
        with self.lock, self.c:
            yield self.c

    def rows(self, sql, *args):
        with self.lock:
            return [dict(r) for r in self.c.execute(sql, args)]

    def one(self, sql, *args):
        values = self.rows(sql, *args)
        return values[0] if values else {}

    def write(self, sql, *args):
        with self.tx() as c:
            return c.execute(sql, args).lastrowid

    def pref(self, k, default=None):
        v = self.one("SELECT v FROM prefs WHERE k=?", k)
        return json.loads(v["v"]) if v else default

    def save(self, k, v):
        self.write("INSERT OR REPLACE INTO prefs VALUES(?,?)", k, dumps(v))

    def next_id(self, table):
        # Called inside tx. Older databases use INTEGER PRIMARY KEY without AUTOINCREMENT.
        # Don't recycle IDs referenced by late worker callbacks, usage or clients.
        if table not in ("topics", "tasks", "messages", "docs"):
            raise ValueError("无效数据表")
        return 1 + max(
            self.pref("floor_" + table, 0), self.one(f"SELECT coalesce(max(id),0) n FROM {table}")["n"]
        )

    def delete_topic(self, project, topic):
        with self.tx() as c:
            if not self.one("SELECT id FROM topics WHERE id=? AND project=?", topic, project):
                raise ValueError("当前项目中找不到该话题")
            if self.one(
                "SELECT 1 FROM tasks WHERE topic=? AND state IN ('running','queued','paused')", topic
            ):
                raise ValueError("话题仍有任务，请先停止任务或等待完成后再删除")
            for table in ("messages", "tasks", "topics"):
                c.execute(
                    "INSERT OR REPLACE INTO prefs VALUES(?,?)",
                    ("floor_" + table, dumps(self.next_id(table) - 1)),
                )
            c.execute("DELETE FROM messages WHERE topic=?", (topic,))
            c.execute("DELETE FROM tasks WHERE topic=?", (topic,))
            c.execute("DELETE FROM trash_attachments WHERE topic=?", (topic,))
            c.execute("DELETE FROM topics WHERE id=? AND project=?", (topic, project))
            if self.pref("last", {}).get("id") == topic:
                c.execute("DELETE FROM prefs WHERE k='last'")

    def key(self):
        f = self.root / "config" / "account.bin"
        return protect(f.read_bytes(), True).decode() if f.exists() else ""

    def configure(self, d):
        settings = {**DEFAULTS, **self.pref("settings", {})}
        for k in DEFAULTS:
            if k in d:
                settings[k] = d[k]
        for k, allowed in dict(
            model=["deepseek-flash", "deepseek-v4-pro"],
            policy=["economy", "balanced", "deep"],
            theme=["light", "dark"],
            patent_route=["direct", "system"],
        ).items():
            if settings[k] not in allowed:
                raise ValueError("配置无效")
        settings["limit"] = search_limit(settings["limit"])
        for k, lo, hi in [
            ("temperature", 0, 2),
            ("max_tokens", 512, 131072),
            ("timeout", 10, 900),
            ("budget", 0, 100000),
            ("daily", 0, 100000),
            ("delay_min", 2, 60),
            ("delay_max", 2, 60),
            ("page_delay", 4, 120),
        ]:
            try:
                v = float(settings[k])
            except (ValueError, TypeError, OverflowError):
                raise ValueError(f"{k} 须为数字") from None
            if not lo <= v <= hi:
                raise ValueError(f"{k} 取值范围 {lo} – {hi}")
            settings[k] = int(v) if k in ["max_tokens", "timeout", "limit"] else v
        if settings["delay_min"] > settings["delay_max"]:
            raise ValueError("最小间隔不能大于最大间隔")
        if d.get("key") or d.get("forget"):
            f = self.root / "config" / "account.bin"
            f.parent.mkdir(exist_ok=True)
            if d.get("forget"):
                f.unlink(missing_ok=True)
            else:
                token = d["key"].strip()
                if not re.fullmatch(r"[\x21-\x7e]{6,512}", token):
                    raise ValueError("请检查 API Key 格式")
                tmp = f.with_suffix(".new")
                tmp.write_bytes(protect(token.encode()))
                os.replace(tmp, f)
        self.save("settings", settings)
        return settings

    def topic(self, i):
        t = self.one("SELECT * FROM topics WHERE id=?", i)
        if not t:
            raise ValueError("话题不存在")
        t["attached"] = json.loads(t["attached"])
        t["messages"] = self.rows("SELECT * FROM messages WHERE topic=? ORDER BY id", i)
        ids = set(t["attached"])
        for m in t["messages"]:
            m["refs"] = json.loads(m["refs"])
            ids.update(m["refs"])
        t["docs"] = [self.brief(n) for n in sorted(ids)]
        return t

    def brief(self, i):
        row = self.one(
            "select id,number,title,assignee,published,created,claimhash,deleted,deleted_at,category from docs where id=?",
            i,
        )
        if row:
            row["deleted"] = bool(row["deleted"])
        return row

    def doc(self, n):
        r = self.one("select * from docs where id=?", n)
        if not r:
            raise ValueError("未找到文献")
        r["deleted"] = bool(r["deleted"])
        return {**json.loads(r.pop("data")), **r}

    def active_doc(self, n):
        d = self.doc(n)
        if d["deleted"]:
            raise ValueError("文献已在回收站，请先恢复")
        return d

    def ingest(self, doc, project=1, original=""):
        with self.lock:
            return self._ingest(doc, project, original)

    def _ingest(self, doc, project, original):
        d = doc.copy()
        raw = d.pop("snapshot", b"")
        if isinstance(raw, str):
            raw = raw.encode()
        snap = sha(raw) + ".html" if raw else ""
        claims = d.get("claims") or ""
        ch = sha(claims.encode()) if claims else ""
        num = re.sub(r"\s", "", str(d.get("number") or "")).upper()
        title = d.get("title") or num or "未命名资料"
        d.update(title=title, number=num, claims=claims)
        identity = (num or "file-" + (original or sha(dumps(d).encode()))) + "|" + ch
        with self.tx() as c:
            r = self.one("SELECT * FROM docs WHERE identity=?", identity)
            if r:
                if r["deleted"]:
                    raise ValueError("相同版本已在回收站，请先恢复")
                i = r["id"]
                prev = json.loads(r["data"])
                _keep_sources(prev, (r["original"], r["snapshot"]), (original, snap))
                d = {
                    **prev,
                    **{
                        k: v
                        for k, v in d.items()
                        if v
                        and (
                            not prev.get(k) or (snap and k in ["url", "status", "related", "published"])
                        )
                    },
                }
                original = r["original"] or original
                snap = r["snapshot"] or snap
                title = d["title"]
            else:
                i = self.next_id("docs")
                c.execute("INSERT INTO docs(id,identity,created) VALUES(?,?,?)", (i, identity, now()))
            # Separate extracted versions are immutable. A metadata-only row may be enriched.
            if ch and num:
                stub = self.one("SELECT * FROM docs WHERE identity=? AND deleted=0", num + "|")
                if stub and not r:
                    if not self.one(
                        "SELECT 1 FROM messages WHERE EXISTS (SELECT 1 FROM json_each(refs) WHERE value=?)",
                        stub["id"],
                    ):
                        c.execute("DELETE FROM docs WHERE id=?", (i,))
                        i = stub["id"]
                        c.execute("UPDATE docs SET identity=? WHERE id=?", (identity, i))
                        prev = json.loads(stub["data"])
                        _keep_sources(prev, (original, snap), (stub["original"], stub["snapshot"]))
                        d = {**prev, **{k: v for k, v in d.items() if v or not prev.get(k)}}
                        original = original or stub["original"]
                        snap = snap or stub["snapshot"]
                        c.execute("DELETE FROM vectors WHERE doc=?", (i,))
                        r = stub
            elif num and not ch and not r:
                complete = self.one(
                    "SELECT * FROM docs WHERE number=? AND claimhash!='' AND deleted=0 ORDER BY id LIMIT 1",
                    num,
                )
                if complete:
                    c.execute("DELETE FROM docs WHERE id=?", (i,))
                    i = complete["id"]
                    if original or snap:
                        prev = json.loads(complete["data"])
                        _keep_sources(
                            prev, (complete["original"], complete["snapshot"]), (original, snap)
                        )
                        if snap:
                            storefile(self.base / "snapshots" / snap, raw)
                        c.execute(
                            "UPDATE docs SET original=?,snapshot=?,data=? WHERE id=?",
                            (
                                complete["original"] or original,
                                complete["snapshot"] or snap,
                                dumps(prev),
                                i,
                            ),
                        )
                        (self.base / "structured" / f"{i}.json").write_text(dumps(prev), encoding="utf8")
                    c.execute("INSERT OR IGNORE INTO links VALUES(?,?)", (project, i))
                    return i, False
            if snap and raw:
                storefile(self.base / "snapshots" / (sha(raw) + ".html"), raw)
            if ch:
                storefile(self.base / "claims" / (ch + ".txt"), claims.encode())
            c.execute(
                "UPDATE docs SET number=?,title=?,assignee=?,published=?,claimhash=?,original=?,snapshot=?,data=? WHERE id=?",
                (
                    num,
                    title,
                    d.get("assignee", ""),
                    d.get("published", ""),
                    ch,
                    original,
                    snap,
                    dumps(d),
                    i,
                ),
            )
            c.execute("INSERT OR IGNORE INTO links VALUES(?,?)", (project, i))
            index_document(c, i, d)
            (self.base / "structured" / f"{i}.json").write_text(dumps(d), encoding="utf8")
        return i, not bool(r)

    def _search(self, query, project, deleted=False):
        terms = re.findall(r"[a-zA-Z0-9]+|[\u3400-\u9fff]+", query)[:24]
        filters, params = ["docs.deleted=?"], [int(deleted)]
        if project:
            filters.append("id IN (SELECT doc FROM links WHERE project=?)")
            params.append(project)
        table = "docs"
        order = "deleted_at DESC,id DESC" if deleted else "id DESC"
        if terms:
            table += " JOIN ft ON ft.rowid=docs.id"
            filters.append("ft MATCH ?")
            params.append(" OR ".join('"' + indextext(t) + '"' for t in terms))
            order = "bm25(ft,20,8,6,4,1),id DESC"
        return table + " WHERE " + " AND ".join(filters), params, order, bool(terms)

    def find(self, query="", project=0, limit=40, offset=0, semantic=False, *, deleted=False):
        source, params, order, terms = self._search(query, project, deleted)
        if terms and semantic and not deleted:
            return self.similar(query, project, limit, offset)
        fields = 'docs.id,docs.number,docs.title,docs.assignee,published,created,claimhash,category,deleted,deleted_at,json_extract(data,"$.ocr") as ocr,substr(json_extract(data,"$.abstract"),1,160) as abstract'
        with self.lock:
            total = self.one("SELECT count(*) n FROM " + source, *params)["n"]
            items = self.rows(
                f"SELECT {fields} FROM {source} ORDER BY {order} LIMIT ? OFFSET ?",
                *params,
                limit,
                offset,
            )
            for item in items:
                item["deleted"] = bool(item["deleted"])
            return dict(total=total, items=items)

    def matching_ids(self, query, project, semantic=False, deleted=False):
        source, params, order, terms = self._search(query, project, deleted)
        if query.strip() and not terms:
            raise ValueError("检索条件中没有可搜索的文字或数字")
        if terms and semantic and not deleted:
            return list(self._scores(query, project))
        return [r["id"] for r in self.rows(f"SELECT docs.id FROM {source} ORDER BY {order}", *params)]

    def _scores(self, query, project):
        import vector_index

        sql = "SELECT doc,vector FROM vectors JOIN docs ON docs.id=vectors.doc WHERE docs.deleted=0"
        if project:
            sql += " AND doc IN (SELECT doc FROM links WHERE project=?)"
        with self.lock:
            data = [tuple(r) for r in self.c.execute(sql, (project,) if project else ())]
        ranks = vector_index.rank(query, data) if data else []
        scores = {}
        for i, sim in ranks:
            scores[i] = max(float(sim), scores.get(i, -1))
        return scores

    def similar(self, query, project, limit, offset=0):
        scores = self._scores(query, project)
        items = []
        with self.lock:
            for i in sorted(scores, key=scores.get, reverse=True)[offset : offset + limit]:
                row = self.brief(i)
                if row and not row["deleted"]:
                    items.append(dict(row, score=scores[i]))
        return dict(total=len(scores), items=items)

    def index_next(self, cancel=None):
        with self.lock:
            v = self.one(
                "SELECT id FROM docs WHERE deleted=0 AND NOT EXISTS (SELECT 1 FROM vectors WHERE doc=docs.id) LIMIT 1"
            )
            if not v:
                return False
            d = self.doc(v["id"])
        import vector_index

        parts = [d["title"] + " " + str(d.get("abstract", ""))[:500] + " " + str(d.get("keywords", ""))]
        if d["claims"]:
            spans = d.get("claim_spans", [])[:12]
            parts.extend(d["claims"][s["start"] : s["end"]][:650] for s in spans)
            if not spans:
                parts.append(d["claims"][:650])
        vecs = []
        for part in parts:
            if cancel and cancel():
                return False
            vecs.append(vector_index.embed(part))
        if cancel and cancel():
            return False
        if not all(vecs):
            raise ValueError("本地模型不可用，仍可使用全文检索")
        with self.tx() as c:
            if not self.one(
                "SELECT 1 FROM docs WHERE id=? AND identity=? AND deleted=0", d["id"], d["identity"]
            ):
                return True
            for n, b in enumerate(vecs):
                c.execute("INSERT OR REPLACE INTO vectors VALUES(?,?,?)", (d["id"], n, b))
        return True

    def usage(self):
        fields = "count(*) calls,coalesce(sum(input),0) input,coalesce(sum(output),0) output,coalesce(sum(cached),0) cached,coalesce(sum(cost),0) cost,coalesce(sum(estimated),0) estimated"
        day = now()[:10]
        return dict(
            today=self.one("SELECT " + fields + " FROM usage WHERE created>=?", day),
            month=self.one("SELECT " + fields + " FROM usage WHERE created>=?", day[:7]),
            total=self.one("SELECT " + fields + " FROM usage"),
            models=self.rows("SELECT model," + fields + " FROM usage GROUP BY model"),
            recent=self.rows("SELECT * FROM usage ORDER BY id DESC LIMIT 100"),
        )

    def backup(self):
        target = (
            self.base / "backups" / ("专利智研-" + datetime.now().strftime("%Y%m%d-%H%M%S-%f") + ".zip")
        )
        with self.lock, tempfile.TemporaryDirectory(dir=self.base / "backups") as temp:
            dbfile = Path(temp) / self.path.name
            db = sqlite3.connect(dbfile)
            try:
                self.c.backup(db)
            finally:
                db.close()
            with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=2) as z:
                z.write(dbfile, self.path.name)
                for sub in ["originals", "claims", "snapshots", "structured", "inbox"]:
                    for p in (self.base / sub).iterdir():
                        if p.is_file():
                            z.write(p, sub + "/" + p.name)
        return target

    def restore(self, name):
        if not re.fullmatch(r"专利智研-\d+-\d+-\d+\.zip", name):
            raise ValueError("备份名无效")
        with (
            self.lock,
            zipfile.ZipFile(self.base / "backups" / name) as z,
            tempfile.TemporaryDirectory(dir=self.base / "backups") as temp,
        ):
            for p in z.namelist():
                if (
                    not re.fullmatch(
                        r'patents\.sqlite3|(?:originals|claims|snapshots|structured|inbox)/[^\\/:<>*?"|]+',
                        p,
                    )
                    or ".." in p
                ):
                    raise ValueError("存档内容无效")
            z.extractall(temp)
            db = sqlite3.connect(Path(temp) / self.path.name)
            try:
                if db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                    raise ValueError("备份校验不通过")
                db.execute("SELECT number,claimhash FROM docs LIMIT 1")
                _migrate(db)
                self.backup()
                for p in Path(temp).glob("*/*"):
                    shutil.copy2(p, self.base / p.parent.name / p.name)
                db.backup(self.c)
                self._previews.clear()
            finally:
                db.close()
            self.write(
                "UPDATE tasks SET state='interrupted' WHERE state IN ('running','paused','queued')"
            )
            self.write("UPDATE messages SET state='interrupted' WHERE state='running'")
