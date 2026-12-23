"""Read-only planning loop. Host enforces scope, budget, evidence and write permissions."""

import json, re, time
from datetime import datetime, timedelta
import engine, toolkit, sources

SENSITIVE = re.compile(
    r"sk-[\w-]+|bearer\s+\S+|[\w.+-]+@[\w.-]+|"
    r"(?:密码|password|api[ _-]?key|(?<!\w)token)\s*[:=：]\s*\S+",
    re.I,
)


def redact(value):
    return SENSITIVE.sub("[已隐藏]", str(value))


# These guards only suppress actions. They never grant access to a tool.
_OPERATIONS = r"工具|技能|skill|查库|搜专利|查询|调用|检索|搜索|(?<![物互车])联网|上网|访问|查专利|google\s*pat(?:ent|ern)|谷歌专利|专利库"
_FORBID = r"(?:不需要|不许|禁止|别|不要|无需|停止|不能)(?:再|去|实际|执行|真的|进行|使用|用|做|发起)*\s*(?:检索|搜索|查库|调用|搜专利|查专利|工具|查资料)|(?:do not|don.t|never)\s+(?:search|use (?:any )?tools?)"
_EXPLAIN = r"原理|工作流程|工作机制|底层|架构|怎么实现|如何实现|怎么用|如何用|使用方法|操作步骤|操作说明|会不会|能否使用|支持哪些"
_QUESTION = r"(?:怎么|如何|怎样|为何|为什么|凭什么|通过什么|用什么|靠什么)"
_HISTORY = r"上一轮|上一次|上次|刚才|刚刚|之前|前面|方才|刚才那次|那次|刚查|刚搜|刚用|刚调用|到底|明明|实际上|绝对用|历史记录"


def local_fact(q):
    """Full matches only. A date word inside a research request is not a clock query."""
    q = re.sub(r"\s+", "", q).rstrip("。？！?!").lower()
    q = re.sub(r"^(?:请问|请告诉我|告诉我|请帮我看一下|请问一下)[，,]?", "", q)
    if re.fullmatch(r"你是谁|你叫什么(?:名字)?|你是什么(?:软件|助手)|whoareyou", q):
        return "identity"
    if re.fullmatch(
        r"(?:现在|目前)?(?:本地|当地)?(?:时间|几点(?:钟|了)?|是几点(?:钟|了)?)|现在(?:的)?时间是?多少|whattimeisit",
        q,
    ):
        return "time"
    if re.fullmatch(
        r"(?:今天|今日|现在|明天|后天|昨天|前天)?(?:的)?(?:日期|日子)?(?:是)?(?:星期几|周几|礼拜几|几号|几月几[号日]|哪一天|什么日期|多少号|哪天|哪年哪月哪日|几月几号星期几)|今天(?:的)?日期|whatdayisittoday",
        q,
    ):
        return "date"
    return ""


def meta(text):
    """Capability and provenance questions have local, verifiable answers."""
    q = text.strip().lower().rstrip("。?？!！ ")
    fact = local_fact(q)
    if fact:
        return fact
    if re.search(r"调试模式|(?:看|读|查看|打开|如何|怎么).{0,8}(payload|请求体|调试日志)|^诊断一下$", q):
        return "debug"
    if "codex" in q and re.search(r"如何问|怎么问|怎样问", q):
        return "help"
    # Referring to an earlier document is distinct from asking how it was found.
    follow = re.search(r"分析|比对|对比|解读|提取|解释.{0,8}权利要求|再查|继续检索|重新检索", q)
    if not follow and (
        re.search(_HISTORY, q)
        and re.search(_OPERATIONS + r"|查了|查的|搜的|用了|失败|做了什么|执行|来源|怎么来的", q)
        or re.search(
            r"你.{0,6}(?:用过|使用过|调用过).{0,6}工具|没(?:有)?(?:搞懂|理解|听懂).{0,8}(?:问题|意思)|答非所问",
            q,
        )
    ):
        return "history"
    if re.search(
        r"^(?:skills?|工具|技能|功能)(?:呢|列表|目录)?$|有哪些.{0,5}(?:工具|技能|功能|skill)|你.{0,15}(?:哪些|什么|多少|几个)(?:工具|技能|功能|能力|skill)|你(?:都)?(?:能做什么|会什么)|(?:what|which) .*(?:tools|skills)|can you (?:browse|search)(?: the web)?$",
        q,
    ):
        return "capability"
    if re.search(r"附件|这[份篇项]专利|上传的文件|原文中", q) and re.search(
        r"解释|分析|对比|比对|解读|描述|归纳|概括|提取|技术|是怎么实现|位置|特点|找出", q
    ):
        return "no_action" if re.search(_FORBID, q) else ""
    if re.search(_OPERATIONS, q):
        if re.search(
            r"只(?:是想知道|解释|说明|介绍).{0,10}(?:怎么|如何|工具|功能|原理)|(?:并不|没)有?让你(?:查|搜|检索)",
            q,
        ):
            return "capability"
        capability = re.search(
            r"^(?:请问|那|你|这个软件|助手|现在|目前|当前|到底)*(?:能不能|能否|可以|能|会|支持|有没有|是否|会不会)(?:够)?(?:使用|直接|自己|自动|调用)?(?:联网|上网|搜|查|搜索|检索|使用|访问|调用|读取|工具|skill|专利库|本地|google|谷歌)",
            q,
        )
        if (
            re.search(_QUESTION + r".{0,20}(?:" + _OPERATIONS + ")", q)
            or (
                re.search(_EXPLAIN, q)
                and not re.search(
                    r"(?:检索|查询|搜索|查找).{1,40}(?:专利|文献)|(?:请|帮我|给我).{0,18}(?:检索|查询|搜索|查找)",
                    q,
                )
            )
            or re.search(
                r"只(?:是想知道|想知道|解释|介绍|说明)|(?:工具|技能|搜索|检索)是什么|(?:工具|技能|联网|搜索|检索|查询|访问|调用|专利库).{0,8}(?:吗|么|呢)$",
                q,
            )
            or capability
            and not re.search(r"帮我|给我|替我|为我|一下|查找.{1,10}专利|查.{1,8}篇", q)
        ):
            if not re.search(
                r"(?:请|帮我|给我|替我|为我|再)(?:马上|直接|实际|在.{0,20}?)?(?:查找|查询|检索|搜索|搜一下|查一下)",
                q,
            ):
                return "capability"
        if re.search(_FORBID, q):
            return "no_action"
    return ""


def useful(q, *, prompt=False):
    if (
        not isinstance(q, str)
        or (not prompt and not engine._query(q))
        or re.search(r"密码|令牌|api.?key|\btoken\b|bearer|password", q, re.I)
    ):
        return False
    v = re.sub(
        r"google\s*pat(?:ent|ern)s?|google|专利库|专利|文献|本地|数据库|谷歌|怎么|如何|怎样|查询|检索|工具|联网|帮我|给我|搜索|查找|搜一下|查一下|一下|调用|相关|请|的|技能|几篇|一些|skill[s]?|patents?|search|\W",
        "",
        q,
        flags=re.I,
    )
    return len(v) >= 2


def relevant(q, doc):
    if sources._numbers(q):
        return doc.get("number", "").upper() in sources._numbers(q)
    text = " ".join(
        str(doc.get(k) or "")
        for k in ("number", "title", "abstract", "assignee", "claims", "ipc", "inventor")
    ).lower()
    terms = [
        w
        for w in re.findall(r"[a-z0-9]{3,}|[\u3400-\u9fff]{2,}", q.lower())
        if useful(w) and w not in ("and", "the", "for", "with", "assignee", "inventor")
    ]
    return any(
        w in text
        or re.fullmatch("[\u3400-\u9fff]+", w)
        and any(w[i : i + 2] in text for i in range(len(w) - 1) if useful(w[i : i + 2]))
        for w in terms
    )


def memory(job):
    rows = job.db.rows(
        """SELECT id,state,detail,args,events,results FROM tasks
        WHERE topic=? AND project=? AND id<? AND json_extract(args,'$.meta') IS NULL
        ORDER BY id DESC LIMIT 50""",
        job.task["topic"],
        job.project,
        job.id,
    )
    out = []
    for row in rows:
        a = json.loads(row["args"])
        if a.get("meta"):
            continue
        steps = a.get("steps", [])
        if not steps:
            steps = [
                e[10:]
                for e in json.loads(row["events"])
                if re.search(
                    r"使用.*检索|读取 Google|搜索公开网页|查询本地库|联网发现|直连失败|连接失败", e
                )
            ]
        ids = json.loads(row["results"])
        if a.get("mid") and steps and not ids:
            m = job.db.one(
                "SELECT refs FROM messages WHERE id=? AND topic=?", a["mid"], job.task["topic"]
            )
            ids = [i for i in json.loads((m or {}).get("refs", "[]")) if i not in a.get("ids", [])]
        if steps or ids or row["state"] == "failed":
            out.append(
                dict(
                    task=row["id"],
                    state=row["state"],
                    detail=redact(row["detail"])[:160],
                    steps=steps[:8],
                    ids=ids[:30],
                )
            )
        if len(out) >= 3:
            break
    return out


def info(job, kind):
    online = job.args.get("online")
    if kind == "identity":
        return "我是专利智研（PatentMind）的 AI 助手。你可以和我聊天，或发来专利让我解读权利要求、逐项比对。需要找新文献时，告诉我想查的技术或公司就行。"
    if kind in ("date", "time"):
        now = datetime.now().astimezone()
        if kind == "time":
            return f"按本机时间，现在是 {now:%H:%M:%S}。"
        word = next((w for w in ("昨天", "前天", "明天", "后天") if w in job.args["prompt"]), "今天")
        day = now + timedelta(days={"昨天": -1, "前天": -2, "明天": 1, "后天": 2}.get(word, 0))
        return f"{word}是星期{'一二三四五六日'[day.weekday()]}，{day.year}年{day.month}月{day.day}日（按本机日期）。"
    if kind == "needs_attachment":
        return "当前话题没有可读附件。请先附上文件或选择在库文献，我会只依据这些材料回答。"
    if kind == "missing":
        return "请提供要检索的技术关键词、公司或公开号。我还没有发起检索。"
    if kind == "no_action":
        return "已遵守本轮限制，没有发起检索或调用业务工具。"
    if kind == "debug":
        return "公开版不记录请求体或调试日志。请在任务中心查看任务状态和执行步骤，勿发送密码或密钥。"
    if kind == "help":
        return "请在任务中心查看工具选择、执行状态及结果，再核对本轮引用的文献。"
    if kind == "history":
        rows = memory(job)
        if not rows:
            return "本话题中没有找到此前业务工具的执行记录。请指出要核对的那条消息。"
        r = rows[0]
        body = [f"最近一次有业务记录的任务是 #{r['task']}，{r['detail']}。"]
        for step in r["steps"]:
            body.append(
                "- "
                + (
                    step
                    if isinstance(step, str)
                    else f"{step['name']} · {step['args']} · {step['result']}"
                )
            )
        if r["ids"]:
            body.append("任务记录中的文献编号为 " + ", ".join(map(str, r["ids"])))
        if re.search(r"检索 · (?:怎么|如何) googlepatents", str(r), re.I):
            body.append(
                "这次把操作原理的提问误当成了检索指令。文献确实由程序检索得到，不能据此认为它们与问题相关。"
            )
        return "\n".join(body)
    q = job.args["prompt"]
    if re.search(r"原理|机制|怎么|如何|怎样|底层|调用过程", q):
        desc = "本地检索支持全文搜索，配置本地模型后可启用语义索引。查 Google Patents 时，助手用短检索词定位文献链接，程序再读取专利原文并核对权利要求。模型只能调用本轮授权的工具，应用会把实际结果交还模型。本轮没有检索。"
    else:
        desc = "我可以帮你查专利、读懂权利要求、逐项比对文件，也可以检查专利库里的重复记录。你可以直接问我问题，或先附上文件。整理或删除文献前，会请你确认变更。"
    desc += (
        "\n\n"
        + ("本轮允许联网。" if online else "本轮未开启联网。")
        + "我支持普通网页搜索和 Google Patents 检索。解读附件时默认只看选定材料。"
    )
    if re.search(r"工具|skill|技能列表|技能目录|列出|全部技能", q, re.I):
        desc += "\n\n**应用技能目录（含界面专用功能）**\n" + "\n".join(
            "- " + "\x60" + n + "\x60 · " + toolkit.schema(n)["function"]["description"]
            for n in toolkit.NAMES
        )
    return desc


def audit(job, name, args, fn):
    start = time.monotonic()
    status = "执行失败"
    r = {}
    try:
        r = fn()
        status = (
            r.get("summary")
            or r.get("warning")
            or (f"返回 {len(r['items'])} 条" if "items" in r else "完成")
        )
        return r
    except Exception as e:
        status = "失败 · " + type(e).__name__
        raise
    finally:
        if status == "完成" and isinstance(r, dict) and r.get("number"):
            status += " · " + r["number"]
        item = dict(
            name=name,
            args=redact(str(args))[:200],
            result=redact(status)[:200],
            ms=round(1000 * (time.monotonic() - start)),
        )
        job.args.setdefault("steps", []).append(item)
        job.persist()
        details = dict(item)
        if isinstance(r, dict):
            details["output"] = {
                "fields": list(r)[:30],
                "ids": [d.get("id") for d in r.get("items", [])[:24] if d.get("id")],
                "count": len(r.get("items", [])),
                "cost": r.get("cost", 0),
            }
        job.trace("tool", details)


def descriptor(name, description, properties=None, required=None):
    return dict(
        type="function",
        function=dict(
            name=name,
            description=description,
            parameters=dict(
                type="object",
                properties=properties or {},
                required=required or [],
                additionalProperties=False,
            ),
        ),
    )


def tools_for(job, docs):
    scope = job.args["scope"]
    names = []
    if scope not in ("attached", "google") and job.args["intent"] in (
        "analyze",
        "search",
        "compare",
        "library",
    ):
        names.append("patent_library_review")
    if (docs or getattr(job, "hits", {})) and job.args["intent"] in ("analyze", "compare", "search"):
        names.append("patent_reread")
    patent_task = job.args["intent"] in ("analyze", "search", "compare")
    if patent_task and scope in ("local", "both"):
        names.append("patent_database_search")
    if job.args.get("online"):
        if patent_task and scope in ("both", "google"):
            names.extend(["patent_fetch", "patent_search"])
        if job.args["intent"] == "web" and scope != "local":
            names.append("web_search")
        if re.search(r"标准|法规|专利法|法律|合规|司法|ISO|GB/?T|IEC", job.args["prompt"], re.I):
            names.append("standard_search")
    return [toolkit.schema(n) for n in names] + [
        descriptor(
            "skill_catalog",
            "读取软件完整技能目录，可按名称查看参数。仅本轮 tools 中的工具能直接调用。",
            {"name": {"type": "string", "maxLength": 80}},
        ),
        descriptor("tool_history", "只读查看当前话题最近几次业务调用记录，不发起新的检索。"),
        descriptor(
            "route",
            "结束本轮工具选择，交给回答或证据核验流程。仅解释或聊天选 chat，专利检索来源不明选 search 询问。",
            dict(
                intent=dict(
                    type="string", enum=["chat", "web", "search", "library", "compare", "analyze"]
                ),
                queries=dict(type="array", items=dict(type="string"), maxItems=2),
            ),
            ["intent", "queries"],
        ),
    ]


def summarize(name, r, job):
    """Only send bounded, valid structured results. Keep complete documents in the host."""
    if name in ("web_search", "standard_search"):
        for row in r.get("items", [])[:6]:
            if all(isinstance(row.get(k), str) for k in ("url", "title", "summary")) and row[
                "url"
            ] not in {d["url"] for d in job.pages}:
                job.pages.append(row)
        return dict(
            items=[
                dict(title=d["title"][:160], url=d["url"][:350], summary=d["summary"][:600])
                for d in job.pages[:6]
            ],
            warning=r.get("warning"),
        )
    if name in ("patent_fetch", "patent_search", "patent_database_search"):
        items = [r] if name == "patent_fetch" else r.get("items", [])
        job.hits.update({d["id"]: d for d in items})
        return dict(
            items=[
                dict(
                    id=d["id"],
                    title=str(d.get("title", ""))[:140],
                    number=d.get("number", ""),
                    assignee=str(d.get("assignee", ""))[:90],
                    claims=bool(d.get("claims")),
                )
                for d in items[:15]
            ],
            total=len(items),
            warning=r.get("warning", ""),
            pending=len(job.args.get("pending", {})),
        )
    if name == "patent_library_review":
        return {k: v[:8] if isinstance(v, list) else v for k, v in r.items() if k != "ids"}
    if name == "patent_reread":
        return {**r, "text": r["text"][:4800]}
    return r


def invoke(job, docs, name, a, allowed, visited):
    if not isinstance(a, dict) or name not in allowed:
        raise ValueError("工具不可用")
    sig = (name, json.dumps(a, sort_keys=True).casefold())
    if sig in visited or len(visited) >= 6:
        raise ValueError("重复或超限")
    visited.add(sig)
    if name == "skill_catalog":
        if set(a) - {"name"} or "name" in a and a["name"] not in toolkit.NAMES:
            raise ValueError
        if a:
            return toolkit.schema(a["name"])
        return {
            "available": sorted(allowed),
            "skills": {n: toolkit.schema(n)["function"]["description"] for n in toolkit.NAMES},
        }
    if name == "tool_history":
        if a:
            raise ValueError
        return {"previous": memory(job)}
    toolkit.validate(name, a)
    q = a.get("query") or a.get("number", "")
    if q and not useful(q):
        raise ValueError
    if name == "patent_reread" and a["id"] not in {d["id"] for d in docs + list(job.hits.values())}:
        raise ValueError
    if name == "patent_fetch" and q not in engine._numbers(job.args["prompt"]):
        raise ValueError
    if name in ("patent_fetch", "patent_search", "patent_database_search"):
        if job.args["intent"] not in ("search", "analyze", "compare"):
            raise ValueError
        requested = engine._numbers(job.args["prompt"])
        if requested and not set(sources._numbers(q)).issubset(requested[: job.limit]):
            raise ValueError
        if job.args["intent"] == "search" and requested and not sources._numbers(q):
            raise ValueError
        if not requested and sources._numbers(q):
            raise ValueError
    job.progress("调用 " + name + " · " + q)
    result = summarize(name, job.call(name, a), job)
    job.extra.append((name, q))
    return result


def loop(job, client, messages, docs):
    visited = set()
    job.trail = []
    job.hits = {}
    job.pages = []
    job.extra = []
    client.cfg["_agent"] = True
    for _ in range(4):
        tools = tools_for(job, docs)
        allowed = {t["function"]["name"] for t in tools}
        client.spent = job.spent
        reply = client.complete(messages + job.trail, tools=tools)
        calls = reply.get("tool_calls") or []
        if not calls:
            try:
                r = json.loads(reply.get("content", ""))
            except (ValueError, TypeError):
                return dict(intent="chat", queries=[])
            return r if isinstance(r, dict) else {}
        if not isinstance(calls, list) or any(
            not isinstance(c, dict)
            or not isinstance(c.get("id"), str)
            or not isinstance(c.get("function"), dict)
            for c in calls
        ):
            raise engine.ModelError("模型返回的工具调用缺少标识或参数，已停止。")
        if len(calls) > 6:
            raise ValueError("一次请求的工具数量过多")
        turn = dict(role="assistant", content=reply.get("content") or "", tool_calls=calls)
        job.trail.append(turn)
        final = None
        for c in calls:
            f = c["function"]
            name = f.get("name", "")
            try:
                a = json.loads(f["arguments"])
                if not isinstance(a, dict) or name not in allowed:
                    raise ValueError
                if name == "route":
                    final = a
                    result = {"status": "转交回答流程"}
                else:
                    result = invoke(job, docs, name, a, allowed, visited)
            except (KeyError, TypeError, ValueError):
                job.trace("blocked", {"tool": name, "reason": "参数、范围或重复调用受限"})
                result = dict(error="工具参数、范围或重复调用受限，请停止或询问用户")
            body = json.dumps(result, ensure_ascii=False)
            if len(body) > 14000:
                body = json.dumps({"truncated": True, "summary": body[:6500]}, ensure_ascii=False)
            job.trail.append(dict(role="tool", tool_call_id=c["id"], content=body))
        if final:
            if final.get("intent") not in ("chat", "web", "library", "analyze", "compare", "search"):
                return dict(intent="chat", queries=[])
            return final
    return dict(intent="chat", queries=[])
