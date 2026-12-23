"""Cancellable serial queue. All operations are checkpointed before publication."""

import json, threading, queue, time, re, traceback
from datetime import datetime
from storage import now, dumps, MODES, DEFAULTS, search_limit
import agent
import vector_index
import sources, engine, netsearch, discovery, library_ops, toolkit, orchestrator, ingest


class Worker:
    def __init__(self, db):
        self.db = db
        self.stop = threading.Event()
        self.q = queue.Queue()
        self.vec_error = (
            "" if vector_index.assets_present() else "未配置可选的本地语义模型，当前使用全文检索。"
        )
        self.thread = threading.Thread(target=self.loop, daemon=True)
        self.vector = threading.Thread(target=self.background, daemon=True)
        self.thread.start()
        self.vector.start()

    def background(self):
        next_check = 0
        while not self.stop.is_set():
            try:
                if time.time() > next_check:
                    next_check = time.time() + 60
                    for w in self.db.rows("SELECT * FROM watches WHERE enabled=1"):
                        if (datetime.now() - datetime.fromisoformat(w["last"])).days >= w["days"]:
                            args = {"query": w["query"], "online": True, "watch": w["id"]}
                            limit = self.db.pref("watch_limit_" + str(w["id"]))
                            if limit is not None:
                                args["limit"] = limit
                            self.queue("search", w["project"], args)
                            self.db.write("UPDATE watches SET last=? WHERE id=?", now(), w["id"])
                if not self.vec_error and self.db.index_next(self.stop.is_set):
                    continue
            except Exception as exc:
                self.vec_error = "向量索引暂停 · " + str(exc)[:150]
            self.stop.wait(1.2)

    def queue(self, kind, project, args, topic=0):
        db = self.db
        if kind not in ("turn", "import", "search"):
            raise ValueError("不支持的任务")
        with db.tx() as c:
            args = dict(args)
            for k in ("pending", "steps", "review", "web_sources"):
                args.pop(k, None)
            args["limit"] = search_limit(args.get("limit", db.pref("settings", DEFAULTS)["limit"]))
            args.setdefault("model", db.pref("settings", DEFAULTS)["model"])
            if args["model"] not in (engine.FLASH, engine.PRO):
                raise ValueError("不支持该模型")
            if topic and not db.one("SELECT id FROM topics WHERE id=? AND project=?", topic, project):
                raise ValueError("当前项目中找不到该话题")
            if kind == "turn":
                t = db.topic(topic)
                if db.one(
                    "SELECT id FROM tasks WHERE topic=? AND state IN ('queued','running','paused')",
                    topic,
                ):
                    raise ValueError("话题正在处理任务，请稍后再发")
                message = str(args["prompt"]).strip()
                if not message:
                    raise ValueError("请输入内容")
                refs = args.get("ids", t["attached"])
                for i in refs:
                    db.active_doc(int(i))
                title = t["title"] if t["title"] != "新话题" else " ".join(message.split())[:32]
                c.execute(
                    "UPDATE topics SET title=?,draft='',attached=?,updated=?,region=?,day=?,revision=max(revision,?) WHERE id=?",
                    (
                        title,
                        dumps(refs),
                        now(),
                        args.get("region", t["region"]),
                        args.get("date", ""),
                        args.get("revision", 0),
                        topic,
                    ),
                )
                c.execute(
                    "INSERT INTO messages(id,topic,role,content,created,refs,state) VALUES(?,?,?,?,?,?,?)",
                    (db.next_id("messages"), topic, "user", message, now(), dumps(refs), "done"),
                )
                model = args["model"] if args.get("ai") else "本地"
                mid = c.execute(
                    "INSERT INTO messages(topic,role,content,created,state,model) VALUES(?,?,?,?,?,?)",
                    (topic, "assistant", "", now(), "running", model),
                ).lastrowid
                args.update(mid=mid, ids=refs)
                title = MODES[t["mode"]] + " · " + title
                project = t["project"]
            elif kind == "search":
                if not str(args.get("query", "")).strip():
                    raise ValueError("请输入检索条件")
                title = ("定期监控" if args.get("watch") else "专利检索") + " · " + args["query"][:80]
            else:
                title = "导入文献 · " + str(args.get("name", "文件"))[:75]
            jid = c.execute(
                "INSERT INTO tasks(id,title,type,project,topic,state,detail,args,created,updated) VALUES(?,?,?,?,?,'queued','等待处理',?,?,?)",
                (db.next_id("tasks"), title, kind, project, topic, dumps(args), now(), now()),
            ).lastrowid
        self.q.put(jid)
        return jid

    def control(self, i, action):
        db = self.db
        with db.tx() as c:
            r = db.one("SELECT * FROM tasks WHERE id=?", i)
            if not r:
                raise ValueError("任务不存在")
            state = r["state"]
            a = json.loads(r["args"])
            if action == "retry" and state in ["failed", "partial", "cancelled", "interrupted", "done"]:
                if r["type"] == "turn":
                    if a.get("auto"):
                        # Re-evaluate legacy 3.0 tasks before a user-initiated retry.
                        for k in ("meta", "intent", "focused", "exact", "no_tools"):
                            a.pop(k, None)
                        t = db.topic(r["topic"])
                        t["attached"] = a.get("ids", t["attached"])
                        if orchestrator.preflight(a, t):
                            raise ValueError("请回到话题选择本轮检索来源后重新发送。")
                    return self.queue("turn", r["project"], a, r["topic"])
                a["completed"] = json.loads(r["results"]) if state != "done" else []
                return self.queue(r["type"], r["project"], a, r["topic"])
            if state not in ("queued", "running", "paused"):
                return
            if action == "cancel":
                c.execute(
                    "UPDATE tasks SET state='cancelled',detail='已取消',updated=? WHERE id=?", (now(), i)
                )
                if a.get("mid"):
                    c.execute("UPDATE messages SET state='cancelled' WHERE id=?", (a["mid"],))
            elif action == "pause" and state == "running":
                c.execute("UPDATE tasks SET state='paused' WHERE id=?", (i,))
            elif action == "resume" and state == "paused":
                c.execute("UPDATE tasks SET state='running' WHERE id=?", (i,))

    def loop(self):
        while not self.stop.is_set():
            try:
                i = self.q.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                r = self.db.one("SELECT * FROM tasks WHERE id=?", i)
                if r.get("state") == "queued":
                    Job(self, r).execute()
            except Exception as error:
                if not self.stop.is_set():
                    self.db.write(
                        "UPDATE tasks SET state='failed',detail=? WHERE id=?", (str(error)[:160]), i
                    )

    def close(self):
        self.stop.set()
        self.thread.join(1)
        self.vector.join(5)
        with self.db.tx() as c:
            c.execute(
                "UPDATE tasks SET state='interrupted',detail='上次退出时未完成，可重新执行' WHERE state in ('running','queued','paused')"
            )
            c.execute("UPDATE messages SET state='interrupted' WHERE state='running'")

        # A native embedding call or a network read may outlast the window.
        # In that case keep ownership of the handle until both workers finish.
        def release():
            self.thread.join()
            self.vector.join()
            with self.db.lock:
                self.db.c.close()

        if self.thread.is_alive() or self.vector.is_alive():
            threading.Thread(target=release, daemon=True).start()
        else:
            release()


class Job:
    def __init__(self, w, r):
        self.worker = w
        self.db = w.db
        self.id = r["id"]
        self.task = r
        self.project = r["project"]
        self.args = json.loads(r["args"])
        self.mid = self.args.get("mid")
        self.log = []
        self.ids = list(self.args.get("completed", []))
        self.seen = {}
        self.allowed_docs = None
        self.started = time.monotonic()
        self.model_requests = 0
        self.attempted = set()
        self.warnings = []
        self.new = self.dup = 0
        self.settings = {**DEFAULTS, **self.db.pref("settings", {})}
        self.settings.update(model=self.args.get("model", self.settings["model"]), policy="balanced")
        self.limit = search_limit(self.args.get("limit", self.settings["limit"]))
        self.spent = 0
        self.settings["_trace"] = self.trace
        self.cache = {}
        self.key = ""

    def persist(self):
        self.db.write("UPDATE tasks SET args=? WHERE id=?", dumps(self.args), self.id)

    def trace(self, kind, item):
        if kind == "request":
            self.model_requests += 1

    def cancelled(self):
        while not self.worker.stop.is_set():
            state = self.db.one("SELECT state FROM tasks WHERE id=?", self.id).get("state")
            if state != "paused":
                return state != "running"
            self.worker.stop.wait(0.2)
        return True

    def check(self):
        if self.cancelled():
            raise InterruptedError("任务已中断")

    def emit(self, kind, value):
        if kind == "usage":
            self.spent += value["cost"]
            self.trace("usage", value)
            self.db.write(
                "INSERT INTO usage(task,model,input,output,cached,cost,estimated,created,rates) VALUES(?,?,?,?,?,?,?,?,?)",
                self.id,
                value["model"],
                value["input"],
                value["output"],
                value["cached"],
                value["cost"],
                bool(value["estimated"]),
                now(),
                dumps(value.get("rates", {})),
            )
            return
        self.check()
        if kind == "delta":
            self.db.write(
                "UPDATE messages SET content=content||? WHERE id=? AND state='running'",
                str(value),
                self.mid,
            )
        else:
            self.log.append(now()[11:19] + "  " + str(value))
            self.db.write(
                "UPDATE tasks SET detail=?,events=?,updated=? WHERE id=?",
                str(value),
                dumps(self.log[-1000:]),
                now(),
                self.id,
            )

    def progress(self, s):
        self.emit("progress", s)

    def warn(self, s):
        if s:
            self.warnings.append(s)
            self.progress(s)

    def save(self, doc, original=""):
        self.check()
        i, fresh = self.db.ingest(doc, self.project, original)
        self.new += int(fresh)
        self.dup += int(not fresh)
        if i not in self.ids:
            self.ids.append(i)
            self.db.write("UPDATE tasks SET results=? WHERE id=?", dumps(self.ids), self.id)
        return self.db.doc(i)

    def fetch(self, n, query=""):
        self.check()
        if n in self.seen:
            return self.db.doc(self.seen[n])
        if self.args.get("auto"):
            if n in self.attempted or len(self.attempted) >= self.limit:
                if query:
                    return None
                raise ValueError("已尝试读取该原文或已达本轮采集上限")
            self.attempted.add(n)
        route = "系统代理" if sources.patent_proxy() else "直连"
        self.progress("读取 Google Patents 原文 · " + n + " · " + route)
        with sources.pacing(self.settings, self.cancelled, self.progress):
            raw = sources.fetch(n)
        self.trace("network", dict(service="Google Patents", route=route, number=n, received=bool(raw)))
        if self.args.get("auto") and query and not agent.relevant(query, raw):
            self.args.setdefault("pending", {})[n] = raw.get("title", n)[:180]
            self.persist()
            self.progress(n + " · 相关性不足，暂存候选编号，未入库")
            return None
        doc = self.save(raw)
        self.seen[n] = doc["id"]
        if not doc.get("claims"):
            self.warn(n + " 缺少权利要求，待核验")
        return doc

    def discover(self, q, standard=False, count=None, web=False):
        self.check()
        cap = self.settings["budget"]
        if cap and self.spent + 0.005 > cap:
            raise ValueError("本次预算不足以补检")
        self.progress(
            (
                "搜索公开网页"
                if web
                else "检索官方法规和标准"
                if standard
                else "查找 patents.google.com 详情链接"
            )
            + " · "
            + q
        )
        r = (
            discovery.web(q, self.key, 8)
            if web
            else discovery.find(q, self.key, min(50, count or self.limit), standard)
        )
        self.trace(
            "network",
            dict(
                service="DeepSeek Search",
                route="直连",
                warning=r.get("warning", ""),
                results=len(r.get("numbers") or r.get("items") or []),
            ),
        )
        if r.get("cost"):
            self.emit(
                "usage",
                dict(
                    cost=r["cost"],
                    model="DeepSeek Search",
                    input=0,
                    output=0,
                    cached=0,
                    estimated=False,
                    rates={"request": 0.005},
                ),
            )
        return r

    def online(self, q):
        self.check()
        msgs = []
        before = self.spent

        def page(term, count):
            result = self.discover(term, count=count)
            if result.get("error"):
                msgs.append(result["warning"])
            return result

        items = []
        remaining = self.limit - len(self.attempted)
        if remaining <= 0:
            return dict(items=[], url=sources.search_url(q), warning="已达本轮采集上限", cost=0)
        for n in netsearch.stream(q, remaining, page, self.progress, self.cancelled, self.settings):
            try:
                doc = self.fetch(n, q)
                if doc:
                    items.append(doc)
            except InterruptedError:
                raise
            except (RuntimeError, ValueError, OSError) as e:
                msgs.append(n + " " + str(e))
                if any(s in str(e) for s in ("限制请求", "冷却", "连接失败", "直连失败", "代理不可用")):
                    break
        if not items and not msgs:
            msgs.append("未发现可用详情，可换检索词或导入官网 CSV。")
        for s in msgs:
            self.warn(s)
        return dict(
            items=items, url=sources.search_url(q), warning="；".join(msgs), cost=self.spent - before
        )

    def call(self, name, args):
        if not self.args.get("auto"):
            return self._call(name, args)
        self.check()
        scope = self.args.get("scope")
        if scope == "attached" or self.allowed_docs is not None:
            ids = self.allowed_docs if self.allowed_docs is not None else self.args.get("ids", [])
            if name != "patent_reread" or args.get("id") not in ids:
                raise ValueError("仅允许阅读本轮指定的文献")
        if name in ("patent_fetch", "patent_search") and scope not in ("google", "both"):
            if not (
                scope == "auto"
                and name == "patent_fetch"
                and args.get("number") in self.args.get("exact", [])
            ):
                raise ValueError("本轮没有要求扩展专利检索")
        if scope == "google" and name in ("patent_database_search", "patent_library_review"):
            raise ValueError("未授权本地检索")
        if scope == "local" and name in (
            "patent_fetch",
            "patent_search",
            "web_search",
            "standard_search",
        ):
            raise ValueError("未授权联网")
        if name in (
            "patent_search",
            "patent_database_search",
            "web_search",
            "standard_search",
        ) and not agent.useful(args["query"]):
            raise ValueError("缺少有效检索主题")
        key = (name, dumps(args).casefold())
        if key in self.cache:
            return {**self.cache[key], "cost": 0}
        result = agent.audit(self, name, args, lambda: self._call(name, args))
        self.cache[key] = result
        return result

    def _call(self, name, args):
        self.check()
        if name == "patent_reread":
            toolkit.validate(name, args)
            self.progress(f"回读文献 #{args['id']} · {args['field']} · 从字符 {args['start']} 开始")
            return toolkit.excerpt(self.db.active_doc(args["id"]), args)
        if name == "patent_library_review":
            return toolkit.execute(name, args, db=self.db, project=self.project)
        if name == "patent_database_search":
            q = args["query"]
            if q in self.args.get("exact", []):
                d = self.db.one(
                    """SELECT id FROM docs WHERE deleted=0 AND number=?
                    ORDER BY (claimhash!='') DESC,id DESC LIMIT 1""",
                    q,
                )
                return dict(items=[self.db.doc(d["id"])] if d else [], warning="", url="")
            hits = self.db.find(q, limit=self.limit)["items"]
            ids = [d["id"] for d in hits]
            try:
                for s in self.db.similar(q, 0, 5)["items"]:
                    if s["score"] >= 0.43 and s["id"] not in ids:
                        ids.append(s["id"])
            except Exception:
                pass
            return dict(items=[self.db.doc(i) for i in ids[: self.limit]], warning="", url="")
        if not self.args.get("online"):
            raise ValueError("未启用联网")
        if name == "web_search":
            return self.discover(args["query"], web=True)
        if name == "patent_fetch":
            return self.fetch(args["number"])
        if name == "patent_search":
            return self.online(args["query"])
        if name == "standard_search":
            return self.discover(args["query"], True)
        raise ValueError("不支持的工具")

    def run_turn(self):
        a = self.args
        t = self.db.topic(self.task["topic"])
        need_docs = not a.get("auto") or a.get("intent") in ("search", "analyze", "compare")
        docs = [self.db.active_doc(i) for i in a["ids"]] if need_docs else []
        if a.get("ai") and not a.get("meta") and not self.key and a.get("intent") != "library":
            raise ValueError("请在设置中配置 DeepSeek API Key 或切换为本地模式")
        past = [
            {"role": m["role"], "content": m["content"]}
            for m in t["messages"][:-2]
            if m["state"] == "done"
        ]
        self.settings.update(
            key=self.key if a.get("ai") else "",
            online=bool(a.get("online")),
            region=t["region"],
            date=t["day"],
        )
        if a.get("auto"):
            if (
                not docs
                and need_docs
                and (a.get("scope") != "google" or "补检后复核" in a["prompt"])
                and re.search(orchestrator._REFS, a["prompt"])
            ):
                previous = next(
                    (
                        m
                        for m in reversed(t["messages"][:-2])
                        if m["role"] == "assistant" and m["state"] == "done" and m["refs"]
                    ),
                    None,
                )
                if previous:
                    docs = [
                        self.db.active_doc(i)
                        for i in previous["refs"]
                        if (d := self.db.brief(i)) and not d.get("deleted")
                    ]
                    if docs:
                        self.progress(f"沿用上一轮引用的 {len(docs)} 份在库文献")
            text = orchestrator.run(self, past, docs)
        else:
            text = engine.run(
                a.get("mode", t["mode"]),
                a["prompt"],
                past,
                docs,
                self.settings,
                self.call,
                self.emit,
                self.cancelled,
            )
        self.check()
        refs = list(
            dict.fromkeys(
                (a["ids"] if need_docs else [])
                + self.ids
                + [int(n) for n in re.findall(r"patent:(\d+)", text) if self.db.brief(int(n))]
            )
        )
        self.db.write(
            "UPDATE messages SET content=?,state='done',refs=? WHERE id=? AND state='running'",
            text,
            dumps(refs),
            self.mid,
        )

    def run_import(self):
        a = self.args
        path = self.db.base / "originals" / a["file"]
        self.progress("解析文件 · " + a["name"])
        docs = sources.parse_file(str(path), lambda i, n: self.progress(f"读取第 {i} / {n} 页"))
        related = []
        bulk_stopped = False
        for n, d in enumerate(docs):
            if d.get("title") == path.stem:
                d["title"] = a["name"].rsplit(".", 1)[0]
            if len(docs) > 1:
                self.progress(f"整理文献 {n + 1} / {len(docs)}")
            d["filename"] = a["name"]
            if a.get("ai") and d.get("source_kind") != "csv":
                old = self.db.one(
                    "SELECT id FROM docs WHERE original=? AND deleted=0 AND json_extract(data,'$.ai_import')=1",
                    path.name,
                )
                if old:
                    self.progress("原件已完成 AI 整理 · 直接复用，不重复计费")
                    d = self.db.doc(old["id"])
                    for field in (
                        "snapshot",
                        "original",
                        "id",
                        "identity",
                        "created",
                        "deleted",
                        "deleted_at",
                        "category",
                        "claimhash",
                    ):
                        d.pop(field, None)
                else:
                    try:
                        ingest.enrich(d, self)
                    except InterruptedError:
                        raise
                    except (ValueError, RuntimeError) as exc:
                        self.warn("AI 整理未完成，保留本地提取结果 · " + str(exc))
            x = self.save(d, path.name)
            related.append(x["id"])
            if a.get("online"):
                if d.get("source_kind") == "csv":
                    if d.get("number") and not bulk_stopped:
                        result = self.online(d["number"])
                        if any(
                            mark in result.get("warning", "")
                            for mark in ("直连失败", "连接失败", "限制请求", "限制访问", "冷却")
                        ):
                            bulk_stopped = True
                            self.warn("连接受限，余下 CSV 记录仅保存著录信息。可稍后重试补全。")
                else:
                    query = " ".join((d.get("keywords") or [])[:3]) or d.get("assignee") or d["title"]
                    self.online(query)
        if self.task["topic"]:
            with self.db.tx() as c:
                t = self.db.topic(self.task["topic"])
                c.execute(
                    "UPDATE topics SET attached=?,updated=? WHERE id=?",
                    (dumps(list(dict.fromkeys(t["attached"] + related))), now(), t["id"]),
                )

    def execute(self):
        db = self.db
        self.seen = {db.brief(i).get("number"): i for i in self.ids if db.brief(i).get("claimhash")}
        db.write("UPDATE tasks SET state='running' WHERE id=? AND state='queued'", self.id)
        state = "done"
        try:
            self.check()
            if (
                not self.args.get("meta")
                and self.args.get("intent") != "library"
                and (self.args.get("ai") or self.args.get("online"))
            ):
                self.key = db.key()
            if self.key and self.settings["daily"]:
                left = self.settings["daily"] - db.usage()["today"]["cost"]
                if left <= 0:
                    raise ValueError("已达到当日预算")
                self.settings["budget"] = min(self.settings["budget"] or left, left)
            if self.task["type"] == "turn":
                self.run_turn()
            elif self.task["type"] == "import":
                self.run_import()
            else:
                self.progress(f"本次检索上限 {self.limit} 篇")
                self.online(self.args["query"])
            self.check()
            msg = f"新增 {self.new} 篇，已存在或更新 {self.dup} 篇"
            if self.mid and not self.ids:
                msg = "本轮回答已保存"
            if self.warnings:
                state = "partial"
                msg += " · " + self.warnings[0][:150]
        except InterruptedError:
            return
        except Exception as exc:
            state = "failed"
            msg = (str(exc) or type(exc).__name__)[:350]
            if self.key:
                msg = msg.replace(self.key, "***")
            if self.mid:
                db.write(
                    "UPDATE messages SET state='failed',content=content||? WHERE id=?",
                    "\n\n任务中断 · " + msg,
                    self.mid,
                )
        self.trace(
            "finish",
            dict(
                state=state,
                cost=self.spent,
                results=len(self.ids),
                detail=msg[:160],
                duration_ms=round(1000 * (time.monotonic() - self.started)),
                model_requests=self.model_requests,
                tool_count=len(self.args.get("steps", [])),
            ),
        )
        if self.task["topic"]:
            db.write("UPDATE topics SET updated=? WHERE id=?", now(), self.task["topic"])
        db.write(
            "UPDATE tasks SET state=?,detail=?,updated=? WHERE id=? AND state='running'",
            state,
            msg,
            now(),
            self.id,
        )
