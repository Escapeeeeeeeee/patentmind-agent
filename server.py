"""Authenticated loopback bridge for PatentMind. No remote listener."""

from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json, os, re, secrets, threading, subprocess
from urllib.parse import urlsplit, unquote
from storage import Library, MODES, DEFAULTS, sha, storefile, now, dumps, search_limit
from worker import Worker
import sources, engine, reports, discovery, library_ops, netsearch, orchestrator

ASSETS = Path(__file__).parent
VERSION = "3.1.0"


def open_direct(url, root, web_source=False):
    u = urlsplit(url)
    if u.scheme != "https" or (
        u.netloc
        not in (
            "patents.google.com",
            "patentimages.storage.googleapis.com",
            "api-docs.deepseek.com",
            "platform.deepseek.com",
        )
        and not discovery.official_url(url)
        and not (web_source and discovery.web_url(url))
    ):
        raise ValueError("不支持此来源")
    if any(c in url for c in '\r\n\\\0" '):
        raise ValueError("无效链接")
    for key in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA"):
        for exe in ("Microsoft/Edge/Application/msedge.exe", "Google/Chrome/Application/chrome.exe"):
            path = Path(os.environ.get(key, "")) / exe
            if path.is_absolute() and path.is_file():
                follow = (
                    u.netloc in ("patents.google.com", "patentimages.storage.googleapis.com")
                    and sources.PATENT_ROUTE == "system"
                )
                flags = [] if follow else ["--no-proxy-server"]
                profile = "patent-system-browser" if follow else "direct-browser"
                subprocess.Popen(
                    [
                        str(path),
                        *flags,
                        "--no-first-run",
                        "--no-default-browser-check",
                        "--disable-sync",
                        "--inprivate" if "Edge" in exe else "--incognito",
                        "--user-data-dir=" + str(root / "config" / profile),
                        url,
                    ]
                )
                return
    raise ValueError("未找到可保证直连的浏览器，可复制链接")


class App:
    def __init__(self, root):
        self.db = Library(root)
        sources.PATENT_ROUTE = self.db.pref("settings", {}).get("patent_route", "system")
        self.w = Worker(self.db)

    def tasklist(self, project=0):
        base = """SELECT tasks.id,title,type,project,topic,state,detail,results,events,tasks.created,updated,
         coalesce(sum(cost),0) cost,coalesce(sum(input+output),0) tokens,json_extract(args,'$.query') query,
         json_extract(args,'$.pending') pending,json_extract(args,'$.review') review,json_extract(args,'$.mid') answer_id,json_extract(args,'$.limit') search_limit
         FROM tasks LEFT JOIN usage ON task=tasks.id"""
        rows = self.db.rows(
            base
            + (" WHERE project=?" if project else "")
            + " GROUP BY tasks.id ORDER BY tasks.id DESC LIMIT 150",
            *([project] if project else []),
        )
        for r in rows:
            r["results"] = json.loads(r["results"])
            r["events"] = json.loads(r["events"])
        return rows

    def state(self):
        db = self.db
        p = db.pref("project", 1)
        settings = {**DEFAULTS, **db.pref("settings", {})}
        topics = db.rows(
            """SELECT id,mode,title,updated,length(draft) draftsize,
          (select count(*) from messages where topic=topics.id) n FROM topics WHERE project=? ORDER BY updated DESC,id DESC""",
            p,
        )
        return dict(
            version=VERSION,
            project=p,
            projects=db.rows("select * from projects"),
            topics=topics,
            tasks=self.tasklist(p),
            settings=settings,
            hasKey=(db.root / "config" / "account.bin").exists(),
            usage=db.usage(),
            prices=engine.prices(),
            last=db.pref("last", {}),
            stats=library_ops.run(db, p, "stats"),
            dir=str(db.base),
            indexError=self.w.vec_error,
            watches=db.rows(
                """SELECT w.*,coalesce(cast(prefs.v AS INTEGER),?) search_limit FROM watches w
                         LEFT JOIN prefs ON prefs.k='watch_limit_'||w.id WHERE project=?""",
                settings["limit"],
                p,
            ),
            backups=[f.name for f in sorted((db.base / "backups").glob("*.zip"), reverse=True)],
        )

    def api(self, op, d):
        db = self.db
        p = db.pref("project", 1)
        i = int(d.get("id") or 0)
        q = str(d.get("query", "")).strip()
        if op == "local_only":
            # Use the same decision as send. A message that mentions "no search"
            # can still require a paid analysis of the selected attachments.
            probe = dict(
                prompt=str(d.get("prompt", "")),
                scope=d.get("scope", "auto"),
                online=bool(d.get("online")),
                ai=True,
            )
            if not orchestrator.agent.meta(probe["prompt"]) and probe["scope"] != "attached":
                return False
            orchestrator.preflight(probe, db.topic(i) if i else {"attached": []})
            return bool(probe.get("meta"))
        if op == "state":
            return self.state()
        if op == "topic":
            topic = db.topic(i)
            topic["model"] = db.pref("topic_model_" + str(i), db.pref("settings", DEFAULTS)["model"])
            return topic
        if op == "model":
            if d["model"] not in (engine.FLASH, engine.PRO):
                raise ValueError("不支持该模型")
            if db.topic(i)["project"] != p:
                raise ValueError("话题不属于当前项目")
            db.save("topic_model_" + str(i), d["model"])
            db.configure({"model": d["model"]})
            return d["model"]
        if op == "diagnose":
            return netsearch.diagnose()
        if op == "manage":
            kwargs = {
                k: d[k]
                for k in (
                    "ids",
                    "local",
                    "semantic",
                    "all",
                    "offset",
                    "limit",
                    "confirm",
                    "token",
                    "keep",
                )
                if k in d
            }
            result = library_ops.run(db, p, d["action"], query=q, **kwargs)
            if d["action"] == "repair" and not result["preview"]:
                self.w.vec_error = ""
            return result
        if op == "new":
            if d["mode"] not in MODES:
                raise ValueError("话题类型无效")
            with db.tx() as c:
                for n in d.get("ids", []):
                    db.active_doc(int(n))
                tid = c.execute(
                    "INSERT INTO topics(id,project,mode,title,created,updated,region,day,attached) VALUES(?,?,?,?,?,?,?,?,?)",
                    (
                        db.next_id("topics"),
                        p,
                        d["mode"],
                        "新话题",
                        now(),
                        now(),
                        db.pref("settings", DEFAULTS)["region"],
                        "",
                        dumps(d.get("ids", [])),
                    ),
                ).lastrowid
                c.execute(
                    "INSERT OR REPLACE INTO prefs VALUES(?,?)",
                    ("topic_model_" + str(tid), dumps(db.pref("settings", DEFAULTS)["model"])),
                )
                return tid
        if op == "delete_topic":
            db.delete_topic(p, i)
            db.write("DELETE FROM prefs WHERE k=?", "topic_model_" + str(i))
            return
        if op == "last":
            db.save("last", d)
            return
        if op == "draft":
            with db.tx() as c:
                if len(d["draft"]) > 500000:
                    raise ValueError("建议将长文保存为 TXT 再导入")
                c.execute(
                    """UPDATE topics SET draft=?,revision=?,updated=?,region=?,day=?
                    WHERE id=? AND revision<?""",
                    (
                        d["draft"],
                        int(d["revision"]),
                        now(),
                        d["region"][:100],
                        d["date"][:10],
                        i,
                        int(d["revision"]),
                    ),
                )
            return
        if op == "attach":
            with db.tx() as c:
                t = db.topic(i)
                ids = [int(n) for n in d["ids"]]
                for n in ids:
                    db.active_doc(n)
                if d.get("remove"):
                    new = [v for v in t["attached"] if v not in ids]
                else:
                    new = list(dict.fromkeys(t["attached"] + ids))
                c.execute("UPDATE topics SET attached=?,updated=? WHERE id=?", (dumps(new), now(), i))
            return
        if op == "rename":
            if not q:
                raise ValueError("名称不能为空")
            db.write("UPDATE topics SET title=? WHERE id=?", q[:100], i)
            return
        if op == "send":
            args = {
                k: d[k]
                for k in (
                    "prompt",
                    "ai",
                    "online",
                    "region",
                    "date",
                    "revision",
                    "limit",
                    "auto",
                    "model",
                    "scope",
                )
                if k in d
            }
            if args.get("auto"):
                t = db.topic(i)
                if t["project"] != p:
                    raise ValueError("话题不属于当前项目")
                args.setdefault(
                    "model", db.pref("topic_model_" + str(i), db.pref("settings", DEFAULTS)["model"])
                )
                decision = orchestrator.preflight(args, t)
                if decision:
                    return decision
            return self.w.queue("turn", p, args, i)
        if op == "project":
            if q:
                i = db.write("INSERT INTO projects(title) VALUES(?)", q[:60])
            if not db.one("select * from projects where id=?", i):
                raise ValueError("找不到项目")
            db.save("project", i)
            db.save("last", {})
            return i
        if op == "settings":
            settings = db.configure(d)
            sources.PATENT_ROUTE = settings["patent_route"]
            return settings
        if op == "test":
            return engine.test_key(
                d.get("key") or db.key(), d.get("model") or db.pref("settings", DEFAULTS)["model"]
            )
        if op == "search":
            args = dict(query=q, online=True)
            if "limit" in d:
                args["limit"] = d["limit"]
            return self.w.queue("search", p, args)
        if op == "watch":
            if i:
                db.write("UPDATE watches SET enabled=1-enabled WHERE id=?", i)
            elif q:
                if not db.key():
                    raise ValueError("请先配置密钥，定期检索将产生费用")
                limit = search_limit(d.get("limit", db.pref("settings", DEFAULTS)["limit"]))
                with db.tx() as c:
                    wid = c.execute(
                        "INSERT INTO watches(query,project,last,days,enabled) VALUES(?,?,?,?,1)",
                        (q, p, now(), max(1, int(d["days"]))),
                    ).lastrowid
                    c.execute("INSERT INTO prefs VALUES(?,?)", ("watch_limit_" + str(wid), dumps(limit)))
            return
        if op == "library":
            if d.get("ids"):
                items = [r for n in d["ids"] if (r := db.brief(n)) and not r["deleted"]]
                return dict(items=items, total=len(items))
            return db.find(
                q,
                p if d.get("local") else 0,
                40,
                max(0, int(d.get("offset", 0))),
                bool(d.get("semantic")),
            )
        if op == "doc":
            return db.doc(i)
        if op == "metrics":
            by = {}
            for field, expr in dict(
                year="substr(published,1,4)",
                company="assignee",
                country="substr(number,1,2)",
                ipc="substr(json_extract(data,'$.ipc'),1,4)",
                family="json_extract(data,'$.family')",
            ).items():
                by[field] = db.rows(
                    f"SELECT {expr} label,count(*) n FROM docs WHERE deleted=0 AND length({expr})>0 GROUP BY {expr} ORDER BY n DESC LIMIT 12"
                )
            by["refs"] = (
                db.rows("""SELECT docs.number label,count(*) n FROM docs,json_each(json_extract(data,'$.related'))
                 WHERE docs.deleted=0 AND docs.number!='' GROUP BY docs.id ORDER BY n DESC LIMIT 12""")
            )
            return by
        if op == "control":
            return self.w.control(i, d["action"])
        if op == "url":
            return sources.search_url(q)
        if op == "link":
            web_source = bool(
                db.one(
                    """SELECT 1 FROM tasks,json_each(json_extract(args,'$.web_sources'))
                WHERE tasks.project=? AND json_each.value=? LIMIT 1""",
                    p,
                    d["url"],
                )
            )
            return open_direct(d["url"], db.root, web_source)
        if op == "file":
            folder = d.get("folder")
            if folder in ["patents", "reports", "backups"]:
                path = {
                    "patents": db.base,
                    "reports": db.root / "reports",
                    "backups": db.base / "backups",
                }[folder]
                path.mkdir(exist_ok=True)
            else:
                doc = db.doc(i)
                if folder == "claims" and doc["claimhash"]:
                    path = db.base / "claims" / (doc["claimhash"] + ".txt")
                    if sha(path.read_bytes()) != doc["claimhash"]:
                        raise ValueError("文件校验不通过")
                elif doc["original"] and re.fullmatch(
                    r"[0-9a-f]{64}\.(pdf|txt|csv|md)", doc["original"]
                ):
                    path = db.base / "originals" / doc["original"]
                    if sha(path.read_bytes()) != path.stem:
                        raise ValueError("原件校验失败")
                    if path.suffix != ".pdf":
                        return subprocess.Popen(["notepad.exe", str(path)]) and None
                elif doc.get("url"):
                    return open_direct(doc["url"], db.root)
                else:
                    raise ValueError("请在专利目录中查看网页快照")
            os.startfile(path)
            return
        if op == "export":
            msgs = []
            title = "专利清单"
            ids = d.get("ids") or []
            if i:
                t = db.topic(i)
                msgs = t["messages"]
                title = t["title"]
                ids = [x["id"] for x in t["docs"]]
            elif not ids:
                ids = [x["id"] for x in db.rows("SELECT id FROM docs WHERE deleted=0")]
            folder = db.root / "reports"
            folder.mkdir(exist_ok=True)
            return str(
                reports.export(
                    folder,
                    d["fmt"],
                    title,
                    msgs,
                    [db.active_doc(n) for n in ids if db.brief(n) and not db.brief(n)["deleted"]],
                )
            )
        if op in ("backup", "restore"):
            if db.one("SELECT id FROM tasks WHERE state in ('queued','running','paused')"):
                raise ValueError("请在任务完成后操作")
            if op == "backup":
                return str(db.backup())
            db.restore(d["name"])
            return
        raise ValueError("无效操作")

    def upload(self, name, raw, topic, online, limit=None, ai=False, model=None):
        ext = Path(name).suffix.lower()
        if ext not in (".txt", ".md", ".pdf", ".csv", ".html", ".htm") or not raw:
            raise ValueError("不支持此文件或内容为空")
        args = dict(name=Path(name).name[:200], online=online, ai=ai)
        if model:
            args["model"] = model
        if limit is not None:
            args["limit"] = search_limit(limit)
        with self.db.lock:
            args["file"] = storefile(self.db.base / "originals" / (sha(raw) + ext), raw)
            return self.w.queue("import", self.db.pref("project", 1), args, topic)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def valid(self):
        return (
            self.headers.get("Host") == self.server.host
            and self.headers.get("Origin", self.server.origin) == self.server.origin
        )

    def send(self, body, status=200, mime="application/json; charset=utf-8"):
        if isinstance(body, str):
            body = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'",
        )
        self.end_headers()
        try:
            self.wfile.write(body)
        except (ConnectionError, OSError):
            pass

    def do_GET(self):
        path = urlsplit(self.path).path[1:] or "index.html"
        if not self.valid() or not re.fullmatch(r"[\w.-]+\.(html|css|js|png|svg)", path):
            return self.send("", 403)
        f = ASSETS / "web" / path
        if not f.is_file():
            return self.send("", 404)
        self.send(
            f.read_bytes(),
            mime={
                "js": "text/javascript",
                "html": "text/html; charset=utf-8",
                "css": "text/css",
                "png": "image/png",
                "svg": "image/svg+xml",
            }[f.suffix[1:]],
        )

    def stream(self, i):
        """Authenticated NDJSON with bounded lifetime. Reconnects replay the saved text."""
        from time import monotonic

        app = self.server.app
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        last = None
        length = 0
        deadline = monotonic() + 90
        try:
            while not app.w.stop.is_set() and monotonic() < deadline:
                row = app.db.one(
                    """SELECT t.id,t.detail,t.state,t.events,m.content,m.id mid
                    FROM tasks t JOIN messages m ON m.id=json_extract(t.args,'$.mid') WHERE t.id=?""",
                    i,
                )
                if not row:
                    break
                if row != last:
                    body = row["content"]
                    if last and not body.startswith(last["content"]):
                        length = 0
                    event = dict(
                        mid=row["mid"],
                        offset=length,
                        delta=body[length:],
                        detail=row["detail"],
                        state=row["state"],
                    )
                    if not last or row["events"] != last["events"]:
                        event["events"] = json.loads(row["events"])
                    self.wfile.write((dumps(event) + "\n").encode())
                    self.wfile.flush()
                    length = len(body)
                    last = row
                if row["state"] not in ("queued", "running", "paused"):
                    break
                app.w.stop.wait(0.12)
        except (OSError, RuntimeError):
            pass
        self.close_connection = True

    def do_POST(self):
        if not self.valid() or not secrets.compare_digest(
            self.headers.get("X-PM", "").encode(), self.server.token.encode()
        ):
            # On Windows, closing a socket with an unread POST body can discard
            # the 403 response. Never parse failed requests or wait on uploads.
            self.close_connection = True
            self.send("", 403)
            try:
                self.connection.settimeout(0.1)
                size = int(self.headers.get("Content-Length", "0"))
                if 0 < size <= 8192:
                    self.rfile.read(size)
            except (OSError, ValueError):
                pass
            return
        try:
            count = int(self.headers["Content-Length"])
            if not 0 <= count <= 200 * 1024**2:
                raise ValueError("单个文件上限 200 MB")
            b = self.rfile.read(count)
            if self.path == "/upload":
                value = self.server.app.upload(
                    unquote(self.headers["X-Name"]),
                    b,
                    int(self.headers["X-Topic"]),
                    self.headers["X-Online"] == "1",
                    self.headers.get("X-Limit"),
                    self.headers.get("X-AI") == "1",
                    self.headers.get("X-Model"),
                )
            elif self.path == "/stream":
                return self.stream(int(json.loads(b)["id"]))
            else:
                value = self.server.app.api(self.path[1:], json.loads(b))
            self.send(dumps({"result": value}))
        except Exception as err:
            self.send(dumps({"error": str(err)[:350] or "操作失败，请核对输入"}), 400)


class Service(ThreadingHTTPServer):
    daemon_threads = True

    def close(self):
        self.shutdown()
        self.server_close()
        self.app.w.close()


def start(root):
    service = Service(("127.0.0.1", 0), Handler)
    service.token = secrets.token_urlsafe(32)
    service.host = "127.0.0.1:" + str(service.server_port)
    service.origin = "http://" + service.host
    service.url = service.origin + "/#" + service.token
    service.app = App(root)
    threading.Thread(target=service.serve_forever, daemon=True).start()
    return service
