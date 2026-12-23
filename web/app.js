"use strict";
const $ = (s) => document.querySelector(s),
  $$ = (s) => [...document.querySelectorAll(s)],
  page = $("#page"),
  modal = $("#modal"),
  token = location.hash.slice(1);
const h = (x) =>
  String(x ?? "").replace(
    /[&<>"']/g,
    (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c],
  );
const ic = (name, size = 18) => `<i data-lucide="${name}" width="${size}" height="${size}"></i>`;
function icons() {
  lucide.createIcons({ attrs: { "stroke-width": 1.8 } });
}
const modes = {
  chat: ["messages-square", "AI 助手", "聊一聊，或让助手为你检索文献"],
  analyze: ["file-search-2", "专利分析", "拆解权利要求，读懂技术方案"],
  compare: ["git-compare-arrows", "专利比对", "定位冲突风险，按需生成改进方案"],
};
const nav = {
  home: ["layout-dashboard", "工作台"],
  search: ["search", "专利检索"],
  library: ["library-big", "专利库"],
  ...modes,
  metrics: ["chart-no-axes-combined", "技术地图"],
  tasks: ["list-checks", "任务中心"],
  usage: ["chart-pie", "用量统计"],
  settings: ["settings-2", "系统设置"],
};
const states = {
  done: "已完成",
  running: "进行中",
  paused: "已暂停",
  queued: "排队中",
  partial: "检索不完整",
  cancelled: "已取消",
  interrupted: "未完成",
  failed: "执行失败",
};
const active = (t) => ["running", "paused", "queued"].includes(t.state),
  num = (n) => Number(n || 0).toLocaleString(),
  money = (n) => "¥" + Number(n || 0).toFixed(n && n < 0.01 ? 6 : 2);
const btn = (label, action = "", icon = "", cls = "", title = "") =>
  `<button type="button" class="${cls}" data-a="${h(action)}" ${title ? `title="${h(title)}" aria-label="${h(title)}"` : ""}>${icon ? ic(icon) : ""}${h(label)}</button>`;
const small = (action, icon, title) => btn("", action, icon, "icon", title);
const empty = (icon, text, sub = "") =>
  `<div class="empty">${ic(icon, 32)}<b>${text}</b><span>${sub}</span></div>`;
const options = (data, selected) =>
  Object.entries(data)
    .map(
      ([k, v]) => `<option value="${h(k)}" ${String(selected) === k ? "selected" : ""}>${h(v)}</option>`,
    )
    .join("");
const cash = (u) => `${num(u.input + u.output)} tokens · ${money(u.cost)}`;
let S,
  T,
  P = "home",
  seq = 0,
  timer,
  query = "",
  chosen = new Set(),
  lastDraft = 0,
  saving = Promise.resolve(),
  filesFor = null,
  filter = "",
  approved = new Set(),
  scrollEnd = true,
  busy = false;
function toast(txt) {
  clearTimeout(timer);
  $("#toast").textContent = txt;
  $("#toast").classList.add("on");
  timer = setTimeout(() => $("#toast").classList.remove("on"), 4500);
}
async function api(op, d = {}, upload) {
  const res = await fetch("/" + op, {
    method: "POST",
    cache: "no-store",
    headers: { "X-PM": token, ...(upload ? d : { "Content-Type": "application/json" }) },
    body: upload || JSON.stringify(d),
    keepalive: op === "draft" && d.draft.length < 15000,
  });
  const r = await res.json();
  if (!res.ok || r.error) throw Error(r.error || "请求未完成");
  return r.result;
}
function dialog(title, body, wide = false) {
  modal.className = wide ? "wide" : "";
  modal.innerHTML = `<div class="row"><h2>${h(title)}</h2>${small("close", "x", "关闭")}</div><div class="modalbody">${body}</div>`;
  if (!modal.open) modal.showModal();
  icons();
}
function rail() {
  const section = (keys) =>
    keys.map((k) => btn(nav[k][1], "go:" + k, nav[k][0], P === k ? "current" : "")).join("");
  const proj = S.projects.find((o) => o.id === S.project);
  $("#rail").innerHTML =
    `<div class="brand"><img src="PatentMind.png"><div>专利智研<small>PatentMind</small></div></div>
 <button class="project" data-a="projects">${ic("folder-open")}<span>${h(proj?.title)}</span>${ic("chevrons-up-down", 15)}</button>
 <nav>${section(["home", "search", "library"])}<label>智能研究</label>${section(["chat"])}
 <label>管理与统计</label>${section(["metrics", "tasks", "usage"])}</nav>
 <div class="bottom"><div class="daily"><div class="row"><b>今日用量</b><span>${money(S.usage.today.cost)}</span></div>${num(S.usage.today.input + S.usage.today.output)} tokens</div>${section(["settings"])}
 <div class="helpLinks">${btn("使用说明", "guide", "book-open", "quiet")}${btn("关于", "about", "info", "quiet")}</div></div>`;
  document.documentElement.dataset.theme = S.settings.theme;
  $("#bar").innerHTML =
    `<div class="row"><b>${nav[P][1]}${P === "compare" ? "与改进" : ""}</b>${modes[P] ? `<span class="sep">/</span><span class="dim ellip">${h(T?.title || "新话题")}</span>` : ""}</div><div class="actions">
 ${btn(S.hasKey ? "DeepSeek 已配置" : "本地模式", "go:settings", S.hasKey ? "cpu" : "hard-drive", "quiet")}
 ${small("theme", S.settings.theme === "light" ? "moon" : "sun", "切换主题")}${btn("导入专利", "import", "upload", "primary")}</div>`;
  icons();
}
function removeTopicButton(id) {
  return btn("", "delete:" + id, "trash-2", "icon remove-topic", "删除话题");
}
async function deleteTopic(id, button) {
  if (button.disabled) return;
  button.disabled = true;
  try {
    await saveDraft();
    await api("delete_topic", { id });
    approved.delete(id + "-web");
    approved.delete(id + "-ai");
    modal.close();
    S = await api("state");
    if (T?.id === id) {
      const next = S.topics[0];
      T = null;
      await go(next ? P : "home", next?.id);
    } else if (P === "home") {
      home();
      icons();
    } else if (T) renderHistory();
    toast("话题已删除，专利文献和用量记录已保留");
  } catch (e) {
    modal.close();
    throw e;
  }
}
function confirmDelete(id) {
  const topic = S.topics.find((x) => x.id === id);
  if (!topic) throw Error("无法找到该话题，请刷新后再试");
  if (S.tasks.some((t) => t.topic === id && active(t))) {
    return dialog(
      "话题还有未结束的任务",
      `<p>请先停止任务或等待任务完成，再删除「${h(topic.title)}」。</p><div class="actions end">${btn("返回", "close")}${btn("查看任务", "go:tasks", "list-checks", "primary")}</div>`,
    );
  }
  dialog(
    "删除话题",
    `<p>确定删除「<b>${h(topic.title)}</b>」吗？</p><p>将删除 ${topic.n} 条消息、草稿和相关任务日志。专利库文献、用量记录、备份和已导出的报告会保留。</p><p>此操作无法撤销。</p><div class="actions end">${btn("取消", "close")}${btn("确认删除", "confirmDelete:" + id, "trash-2", "danger")}</div>`,
  );
  modal.querySelector(".end button").focus();
}
function topicRows(a, mini = false) {
  return a
    .map(
      (t) =>
        `<div class="history ${t.id === T?.id ? "selected" : ""}" data-a="topic:${t.id}">${mini ? "" : `<span class="tile ${t.mode}">${ic(modes[t.mode][0], 19)}</span>`}<div class="grow"><b>${h(t.title)}</b><small>${mini ? "" : modes[t.mode][1] + " · "}${t.n} 条消息${t.draftsize ? " · 草稿" : ""} ${mini ? " · " + t.updated.slice(5, 10) : ""}</small></div>${mini ? "" : `<time>${t.updated.slice(5, 16).replace("T", " ")}</time>`}${small("rename:" + t.id, "pencil-line", "重命名")}${removeTopicButton(t.id)}</div>`,
    )
    .join("");
}
function home() {
  page.innerHTML = `<div class="wrap">
 <section class="hero"><div class="art"></div><div class="intro"><div class="brow">${ic("scan-search", 17)} GOOGLE PATENTS</div>
 <h1>探索专利，读懂技术</h1><p>检索公开文献，建立自己的专利知识库。</p>
 ${searchInput("")}<div class="mini">${btn("用专利 PDF 检索", "importSearch", "file-up", "link")}<span>或直接输入一个或多个公开号</span></div></div></section>
 <div class="sectionTitle"><h2>开始研究</h2><div class="dim">${ic("database", 15)} 专利库共 ${num(S.stats.n)} 篇</div></div>
 <div class="launch">${Object.entries(modes)
   .map(
     ([m, [icon, label, sub]]) =>
       `<button class="panel" data-a="new:${m}"><div class="row"><span class="tile ${m}">${ic(icon, 23)}</span>${ic("arrow-up-right", 19)}</div><strong>${label}${m === "compare" ? "与改进" : ""}</strong><span>${sub}</span></button>`,
   )
   .join("")}</div>
 <div class="sectionTitle"><h2>最近话题</h2><small>所有研究记录集中在 AI 助手</small></div>
 <div class="panel list">${topicRows(S.topics.slice(0, 12)) || empty("history", "还没有话题", "开始研究后，话题和草稿会自动保存在这里。")}</div></div>`;
}
let currentLimit;
function countBox(id, value = S.settings.limit) {
  return `<label class="countBox" title="可设 1–500 篇，实际数量取决于命中情况">最多<input type="number" min="1" max="500" step="1" required id="${id}" aria-label="检索数量" value="${h(value)}">篇</label>`;
}
function countOf(id) {
  const field = $("#" + id);
  if (!field) return S.settings.limit;
  if (!field.checkValidity()) {
    field.focus();
    field.reportValidity();
    throw Error("请输入 1 至 500 的整数");
  }
  return field.valueAsNumber;
}
function searchInput(q) {
  return `<div class="searchbox"><select id="kind">${options({ q: "关键词", assignee: "申请人", inventor: "发明人", num: "公开号", cpc: "分类号" })}</select><input placeholder="输入关键词、公司名称或公开号" id="query" value="${h(q)}">${countBox("searchCount", currentLimit)}${btn("检索", "lookup", "search", "primary")}</div>`;
}
function searchPage() {
  page.innerHTML = `<div class="wrap"><div class="row"><h1>检索公开专利</h1>${btn("用 AI 检索", "new:chat", "sparkles")}</div>
 <section class="panel pad">${searchInput(query)}<p class="hint">Google Patents · ${S.settings.patent_route === "system" ? "跟随 Windows 系统代理" : "仅直连"}。关键词检索使用 DeepSeek Search 定位该站链接，每次可选 1–500 篇。单批最多 50 条，未满时更换检索式分批查找并去重，不能保证穷尽。多个公开号按输入顺序去重后截取，实际结果可能少于上限。</p>
 <div class="actions wraprow">${btn("打开官网检索", "official", "external-link")}${btn("上传 PDF 检索", "importSearch", "file-up")}${btn("导入官网 CSV", "importSearch", "sheet")}${btn("定期监控", "watch", "bell-plus")}</div>
 ${!S.hasKey ? `<p class="note">输入完整公开号可直接采集。使用关键词自动查找链接前，请先配置 DeepSeek 密钥。${btn("去设置", "go:settings", "", "link")}</p>` : ""}</section>
 ${S.watches.length ? "<h2>定期监控</h2>" + S.watches.map((w) => `<div class="panel row pad"><b>${h(w.query)}</b>应用运行时每 ${w.days} 天检查 · 最多 ${w.search_limit} 篇${btn(w.enabled ? "暂停" : "启用", "toggleWatch:" + w.id)}</div>`).join("") : ""}
 <div class="sectionTitle"><h2>检索历史</h2>${btn("全部任务", "go:tasks", "list-checks", "quiet")}</div><div id="tasklist"></div></div>`;
  renderTasks();
}
function renderTasks() {
  const ts = S.tasks.filter((t) => P !== "search" || t.type === "search");
  $("#tasklist").innerHTML =
    ts
      .map(
        (t) => `<section class="panel pad task">
 <div class="row"><strong class="ellip">${h(t.title)}</strong><span class="pill ${t.state}">${states[t.state]}</span></div>
 <p>${t.type === "search" && t.search_limit ? `<b class="target">已获取 ${t.results.length} / 上限 ${t.search_limit} 篇</b>　` : ""}${h(t.detail)}</p><div class="row"><small>${t.created.slice(0, 16).replace("T", " ")} · ${num(t.tokens)} tokens · ${money(t.cost)}</small>
 <div class="actions wraprow">${t.topic ? btn("话题", "topic:" + t.topic) : ""}${t.results.length ? btn(`${t.results.length} 篇文献`, "results:" + t.id) : ""}
 ${btn("日志", "log:" + t.id)}${active(t) ? (t.state === "queued" ? "" : btn(t.state === "paused" ? "继续" : "暂停", "control:" + t.id + ":" + (t.state === "paused" ? "resume" : "pause"))) + btn("取消", "control:" + t.id + ":cancel") : btn(t.state === "done" ? "再执行" : "重试", "control:" + t.id + ":retry")}</div></div></section>`,
      )
      .join("") || empty("list-checks", "暂无任务", "检索、导入和分析进度会在这里显示。");
}
function cards(docs, choose = false) {
  return (
    docs
      .map(
        (
          d,
        ) => `<article class="doc" data-a="doc:${d.id}">${choose ? `<input type="checkbox" class="pick" value="${d.id}" ${chosen.has(d.id) ? "checked" : ""}>` : ""}
 <div class="grow"><div class="row start"><span class="ident">${h(d.number || "本地资料 #" + d.id)}</span><span class="pill">${d.ocr ? "OCR 待核验" : d.claimhash ? "含权利要求" : "待补权利要求"}</span>${d.score != null ? `<small>相似度 ${d.score.toFixed(3)}</small>` : ""}</div><strong>${h(d.title)}</strong><small>${h(d.assignee || "未注明申请人")} · ${h(d.published || d.created?.slice(0, 10) || "")}</small>
 ${d.abstract ? `<p>${h(d.abstract)}</p>` : ""}</div>${ic("chevron-right")}</article>`,
      )
      .join("") || empty("files", "没有匹配的文献", "可更换关键词，或导入 PDF、文本和 CSV。")
  );
}
async function docView(id) {
  const d = await api("doc", { id }),
    tags = [
      ["申请人", "assignee"],
      ["发明人", "inventor"],
      ["公开日", "published"],
      ["申请日", "filing"],
      ["状态（仅供核查）", "status"],
      ["分类号", "ipc"],
      ["同族", "family"],
      ["语言", "lang"],
      ["资料入库", "created"],
    ];
  dialog(
    d.number || "本地资料 #" + id,
    `<h2>${h(d.title)}</h2><div class="facts">${tags.map(([k, v]) => (d[v] ? `<div><small>${k}</small>${h(d[v])}</div>` : "")).join("")}</div>
 <div class="actions wraprow">${d.deleted ? btn("恢复", "lib-restore:" + id, "archive-restore") : btn("分析", "start:analyze:" + id, "file-search-2") + btn("比对", "start:compare:" + id, "git-compare-arrows") + btn("移入回收站", "lib-trash:" + id, "trash-2")}${d.original ? btn("查看原件", "original:" + id, "file") : ""}
 ${d.url ? btn("Google Patents", "out:" + encodeURIComponent(d.url), "external-link") : ""}${d.claimhash ? btn("原文文件", "claims:" + id, "file-text") : ""}</div>
 ${(d.warnings || []).length ? `<div class="note">${h(d.warnings.join(" · "))}</div>` : ""}
 ${d.ai_summary ? `<h3>AI 技术概述</h3><p>${h(d.ai_summary)}</p>` : ""}<h3>权利要求 ${d.ocr ? "· OCR 待核验" : ""}</h3><small>请以原始文献为准。下方编号定位和引用关系仅作辅助。</small>
 <div class="actions wraprow">${(d.claim_spans || []).map((c) => btn(c.number + (c.references?.length ? " → " + c.references.join(",") : ""), "claim:" + c.start, "", "number")).join("")}</div>
 <pre id="claims">${h(d.claims || "未提取到权利要求，请核对原始文件。")}</pre>
 <small>SHA-256　${h(d.claimhash || "—")}</small><h3>摘要</h3><p>${h(d.abstract || "未提取到摘要")}</p>
 <details><summary>说明书与技术内容</summary><pre>${h(d.description)}</pre></details>
 <h3>相关文献</h3><div class="actions wraprow">${(d.related || []).map((n) => btn(n, "related:" + n, "", "number")).join("") || "暂无关联"}</div>`,
    true,
  );
}
function markdown(text) {
  const safe = DOMPurify.sanitize(marked.parse(text || "", { breaks: true }), {
    ALLOWED_TAGS: [
      "p",
      "br",
      "table",
      "thead",
      "tbody",
      "tr",
      "th",
      "td",
      "em",
      "strong",
      "h1",
      "h2",
      "h3",
      "h4",
      "blockquote",
      "ul",
      "ol",
      "li",
      "code",
      "pre",
      "hr",
      "a",
      "del",
    ],
    ALLOWED_ATTR: ["href"],
    ALLOW_DATA_ATTR: false,
    ALLOWED_URI_REGEXP: /^(?:https:\/\/|patent:\d+$)/i,
  });
  const tmp = document.createElement("div");
  tmp.innerHTML = safe;
  tmp.querySelectorAll("a").forEach((el) => {
    const href = el.getAttribute("href") || "";
    el.removeAttribute("href");
    el.dataset.a = href.startsWith("patent:")
      ? "doc:" + href.slice(7)
      : "out:" + encodeURIComponent(href);
  });
  return tmp.innerHTML;
}

const lib = libraryUI({
  $,
  $$,
  page,
  h,
  ic,
  btn,
  small,
  options,
  empty,
  icons,
  api,
  dialog,
  toast,
  modal,
  fail,
  docView,
  getState: () => S,
  refresh,
  importDialog,
  cards,
  go,
  create,
  chosen,
  getQuery: () => query,
  setQuery: (q) => {
    query = q;
  },
});
const library = () => lib.render();
const modelNames = { "deepseek-flash": "DeepSeek Flash", "deepseek-v4-pro": "DeepSeek V4 Pro" };
const scopes = {
  auto: "自动选择来源",
  attached: "仅附件",
  local: "仅本地库",
  google: "Google Patents",
  both: "本地库 + Google",
};
const examples = [
  "帮我查找电机散热相关的专利",
  "解释附件的独立权利要求和技术特点",
  "逐项比对附件，仅对已核实的冲突提出改进建议",
  "检查专利库，找出需要清理的文献",
];
let streaming = null;
function thread() {
  page.innerHTML = `<section class="workspace"><div class="threads">${btn("新建话题", "new:chat", "plus", "primary")}
 <input placeholder="筛选历史话题" id="filter" value="${h(filter)}"><div id="hist"></div></div>
 <div class="conversation"><div class="row topichead"><div class="actions"><strong class="ellip">${h(T.title)}</strong>${small("rename:" + T.id, "pencil-line", "重命名")}${removeTopicButton(T.id)}</div>
 <div class="actions"><small id="saved">已保存至本地</small>${btn("导出", "export", "download")}</div></div>
 <div id="messages"></div><div id="compose">
 <div class="actions wraprow contextbar"><select id="model" aria-label="对话模型" title="仅影响后续调用">${options(modelNames, T.model)}</select>
 <select id="strategy" aria-label="联网权限" title="允许联网后，按提问需要调用网络。解读和比对附件默认不扩展检索。">${options({ off: "仅本地", ai: "AI + 本地库", web: "允许联网" }, S.hasKey ? "web" : "off")}</select>
 <select id="scopeChoice" aria-label="专利检索来源" title="选择「仅附件」限制分析范围。如需查找其他专利，请指定来源并在问题中说明需要补检。">${options(scopes, "auto")}</select>
 ${countBox("aiCount")}${small("options", "sliders-horizontal", "评估地区及日期")}</div>
 <div class="actions scope" id="regionOptions" hidden>评估地区<input id="region" value="${h(T.region)}">评估日<input id="date" type="date" value="${h(T.day)}"></div>
 <div class="composer"><div id="chips"></div><textarea id="draft" rows="3" placeholder="提问、检索专利或比对多份文件。比对时请说明待分析对象。">${h(T.draft)}</textarea>
 <div class="row"><div class="actions">${small("attachFile", "paperclip", "添加文件")}${btn("从专利库添加", "pick", "database", "quiet")}</div><div id="sendArea"></div></div>
 </div><div class="row subline"><small id="estimate"></small><small>Enter 发送 · Shift + Enter 换行</small></div></div></div></section>`;
  renderHistory();
  renderThread(true);
  estimate();
}
function renderHistory() {
  $("#hist").innerHTML = topicRows(
    S.topics.filter((x) => x.title.toLowerCase().includes(filter.toLowerCase())),
    true,
  );
  icons();
}
function trace(job, opened) {
  if (!job) return "";
  const rows = job.events || [];
  const activeNow = active(job);
  const pending = job.pending ? btn("查看待确认候选", "pending:" + job.id, "list-checks", "quiet") : "";
  const review = job.review
    ? btn("查看专利库检查结果", "review:" + job.review, "library-big", "quiet")
    : "";
  return `<details class="trace ${activeNow ? "running" : ""}" data-id="${job.id}" ${opened.has(job.id) ? "open" : ""}><summary>${h(activeNow ? job.detail : `处理记录 · ${rows.length} 步`)} · ${money(job.cost)}</summary><pre>${h(rows.join("\n"))}</pre></details>${review}${pending}`;
}
function renderThread(force = false) {
  const msgs = $("#messages");
  if (!msgs) return;
  $(".topichead strong").textContent = T.title;
  if ($("#bar .ellip")) $("#bar .ellip").textContent = T.title;
  const bottom = force || msgs.scrollHeight - msgs.scrollTop - msgs.clientHeight < 65;
  const jobs = S.tasks.filter((x) => x.topic === T.id),
    j = jobs.find(active);
  const opened = new Set($$("details.trace[open]").map((el) => +el.dataset.id));
  const positions = new Map(
    $$("details.trace[open] pre").map((el) => [+el.parentElement.dataset.id, el.scrollTop]),
  );
  msgs.innerHTML =
    T.messages
      .map(
        (
          x,
        ) => `<div class="msg ${x.role}"><div class="row start">${ic(x.role === "user" ? "user-round" : "sparkles", 16)} <b>${x.role === "user" ? "我" : h(x.model || "专利智研")}</b><small>${x.created.slice(11, 16)} ${x.state !== "done" ? states[x.state] : ""}</small>${x.content ? small("copy:" + x.id, "copy", "复制") : ""}</div>
 ${
   x.role === "assistant"
     ? trace(
         jobs.find((v) => v.answer_id === x.id),
         opened,
       )
     : ""
 }
 <div class="content">${x.role === "user" ? `<div class="usertext">${h(x.content)}</div>` : markdown(x.content)}</div>
 <div class="actions wraprow">${x.refs
   .map((id) => {
     const d = T.docs.find((v) => v.id === id);
     return btn((d?.number || "#" + id) + (d?.deleted ? " · 回收站" : ""), "doc:" + id, "", "number");
   })
   .join("")}</div></div>`,
      )
      .join("") ||
    `<div class="welcome"><span class="tile chat">${ic("messages-square", 26)}</span><h2>想一起研究什么？</h2><p>直接聊天，或添加文献进行检索、分析与比对。</p>${!S.hasKey ? btn("连接 DeepSeek", "go:settings", "settings-2") : ""}
 <div class="prompts">${examples.map((v, i) => btn(v, "prompt:" + i, "corner-down-right", "quiet")).join("")}</div></div>`;
  if (j && !j.answer_id) msgs.innerHTML += `<div class="note">${h(j.detail)} · ${money(j.cost)}</div>`;
  for (const el of $$("details.trace[open] pre"))
    el.scrollTop = positions.get(+el.parentElement.dataset.id) || 0;
  if (bottom) msgs.scrollTop = msgs.scrollHeight;
  $("#chips").innerHTML = T.attached
    .map((id, i) => {
      let d = T.docs.find((v) => v.id === id);
      return btn(
        (i === 0 && T.attached.length > 1 ? "首份 · " : "") + (d?.number || d?.title || id) + " ×",
        "detach:" + id,
        "",
        "number",
        "移除附件",
      );
    })
    .join("");
  $("#sendArea").innerHTML = j
    ? btn("停止", "control:" + j.id + ":cancel", "square")
    : btn("发送", "send", "arrow-up", "primary");
  icons();
  if (j?.answer_id && streaming?.id !== j.id) listen(j.id);
}
async function listen(id) {
  streaming?.abort();
  const controller = new AbortController();
  controller.id = id;
  streaming = controller;
  try {
    const res = await fetch("/stream", {
      method: "POST",
      headers: { "X-PM": token, "Content-Type": "application/json" },
      body: JSON.stringify({ id }),
      signal: controller.signal,
    });
    if (!res.ok || !res.body) return;
    const reader = res.body.pipeThrough(new TextDecoderStream()).getReader();
    let buffer = "";
    while (!controller.signal.aborted) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += value;
      const lines = buffer.split("\n");
      buffer = lines.pop();
      for (const line of lines) {
        const e = JSON.parse(line),
          job = S.tasks.find((x) => x.id === id),
          msg = T?.messages.find((x) => x.id === e.mid);
        if (!job || !msg || msg.state !== "running" || !active(job)) return;
        if (e.events) job.events = e.events;
        job.detail = e.detail;
        msg.content = Array.from(msg.content).slice(0, e.offset).join("") + e.delta;
        renderThread();
      }
    }
  } catch (err) {
    if (!controller.signal.aborted) console.warn("已切换到轮询更新");
  } finally {
    if (streaming === controller) {
      streaming = null;
      if (!controller.signal.aborted) setTimeout(() => refresh().catch(fail), 350);
    }
  }
}
function estimate() {
  let n = $("#draft").value.length,
    r = S.prices[$("#model").value],
    local = $("#strategy").value === "off";
  let cost = (n * r.input + S.settings.max_tokens * r.output) / 1e6;
  $("#estimate").textContent = local
    ? "仅本地检索和原文摘录 · 不调用模型"
    : `约 ${n} 输入 tokens · 单次满额约 ${money(cost)}，不含历史、补检及复核`;
}
function saveDraft() {
  if (!$("#draft") || !T) return saving;
  const draft = $("#draft").value,
    region = $("#region")?.value || T.region,
    date = $("#date")?.value || T.day;
  if (T.draft === draft && T.region === region && date === T.day) return saving;
  const id = T.id,
    revision = (lastDraft = Math.max(Date.now(), lastDraft + 1, T.revision + 1));
  Object.assign(T, { draft, region, day: date, revision });
  $("#saved").textContent = "保存中…";
  saving = saving
    .catch(() => {})
    .then(() => api("draft", { id, draft, region, date, revision }))
    .then(() => {
      if (T?.revision === revision && $("#saved")) $("#saved").textContent = "已保存至本地";
    })
    .catch((e) => {
      if (T?.id === id) {
        T.draft = null;
        if ($("#saved")) $("#saved").textContent = "未保存";
      }
      toast(e.message);
      throw e;
    });
  return saving;
}
window.flushDraftOnExit = saveDraft;
window.addEventListener("pagehide", saveDraft);

function usage() {
  let u = S.usage;
  page.innerHTML = `<div class="wrap"><h1>用量与费用</h1><div class="launch">${["today", "month", "total"].map((k, i) => `<div class="panel pad"><small>${["今日", "本月", "累计"][i]}费用</small><h2>${money(u[k].cost)}</h2>${num(u[k].input + u[k].output)} tokens · ${u[k].calls} 次</div>`).join("")}</div>
 <h2>预估费率</h2><p class="hint">根据内置费率估算，实际费用请核对服务商账单。</p><div class="panel pad">${Object.entries(
   S.prices,
 )
   .map(
     ([name, r]) =>
       `<p><b>${name}</b>　${r.peak ? "高峰" : "空闲"}　输入 ¥${r.input}　缓存 ¥${r.cached}　输出 ¥${r.output} / 百万 tokens</p>`,
   )
   .join("")}
 <small>采用北京时间时段及 2026–2027 节假日表。Search 有结果每次 ¥0.005。费用按调用时单价估算，实际以官方账单为准。</small></div>
 ${["models", "recent"].map((k, i) => `<h2>${i ? "最近 100 次调用" : "按模型汇总"}</h2><div class="panel pad"><table><thead><tr><th>${i ? "调用时间" : "次数"}</th><th>模型</th><th>输入</th><th>缓存命中</th><th>输出</th><th>金额</th></tr></thead><tbody>${u[k].map((x) => `<tr><td>${i ? x.created.slice(0, 19).replace("T", " ") : x.calls}</td><td>${h(x.model)}</td><td>${x.input}</td><td>${x.cached}</td><td>${x.output}</td><td>${x.estimated ? "≈" : ""}${money(x.cost)}</td></tr>`).join("")}</tbody></table>${u[k].length ? "" : empty("chart-pie", "还没有调用记录")}</div>`).join("")}</div>`;
}
async function metrics() {
  let d = await api("metrics");
  if (P !== "metrics") return;
  page.innerHTML = `<div class="wrap"><h1>技术地图</h1><p>按本地 ${S.stats.n} 篇文献统计，未识别字段不计入对应图表。每组显示前 12 项。</p><div class="grid">${Object.entries(
    d,
  )
    .map(
      ([k, rows]) =>
        `<div class="panel pad"><h2>${{ year: "公开年份", company: "主要申请人", country: "公开地区代码", ipc: "技术分类", family: "同族文献分布", refs: "关联文献数量" }[k]}</h2>${rows.map((r) => `<div class="chart"><div class="row"><span class="ellip">${h(r.label)}</span><b>${r.n}</b></div><div style="width:${(100 * r.n) / rows[0].n}%"></div></div>`).join("") || empty("chart-column", "暂无可统计的资料")}</div>`,
    )
    .join("")}</div></div>`;
}
function settings() {
  const s = S.settings;
  page.innerHTML = `<div class="wrap"><div class="row"><h1>系统设置</h1>${btn("保存设置", "save", "check", "primary")}</div>
 <form id="config" class="panel pad"><h2>DeepSeek</h2><p>https://api.deepseek.com · 仅直连 · ${S.hasKey ? "凭据已加密保存" : "未连接"}</p>
 <label>API Key</label><div class="actions"><input name="key" type="password" autocomplete="off" class="grow" placeholder="${S.hasKey ? "留空保持不变" : "仅保存在本机 Windows 账户下"}">${btn("测试连接", "test", "plug-zap")}${S.hasKey ? btn("清除密钥", "forget") : ""}</div>
 <div class="grid">${[
   ["delay_min", "详情最短间隔（2–60 秒）"],
   ["delay_max", "详情最长间隔（2–60 秒）"],
   ["page_delay", "检索批次间隔（4–120 秒）"],
   [
     "patent_route",
     "Google Patents 连接方式",
     { system: "跟随 Windows 系统代理（默认）", direct: "仅直连" },
   ],
   ["region", "默认评估地区"],
   ["limit", "默认检索数量（1–500 篇）"],
   ["daily", "每日预算 ¥（0 不限）"],
   ["budget", "单任务预算 ¥（0 不限）"],
   ["temperature", "温度（0–2）"],
   ["timeout", "超时秒数（10–900）"],
   ["max_tokens", "最大输出 Token（512–131072）"],
   ["theme", "外观", { light: "浅色", dark: "深色" }],
 ]
   .map(
     ([k, l, o]) =>
       `<label>${l}${o ? `<select name="${k}">${options(o, s[k])}</select>` : `<input name="${k}" type="${k === "region" ? "text" : "number"}" step="any" value="${h(s[k])}" ${k === "limit" ? 'min="1" max="500" required' : ""}>`}</label>`,
   )
   .join("")}</div>
 <div class="actions">${btn("诊断网络", "diagnose", "activity")}<small>使用已保存的连接方式，无需密钥。</small></div><p class="hint">预算在请求前估算检查，流式中断时可能缺少实际用量。密钥仅用于官方接口。未公开资料请优先选择仅本地。</p></form>
 <section class="panel pad"><h2>资料与备份</h2><p>${h(S.dir)}</p><div class="actions wraprow">${btn("创建备份", "backup", "archive")}${btn("查看备份", "folder:backups", "folder-open")}${btn("报告目录", "folder:reports", "folder-open")}</div>
 <p>备份含专利库、会话、附件和用量，不含密钥。请妥善保管。</p>${S.backups.length ? `<div class="actions"><select id="backupName">${options(Object.fromEntries(S.backups.map((x) => [x, x])))}</select>${btn("恢复备份", "restore")}</div>` : ""}</section></div>`;
}
async function go(p, id = 0) {
  streaming?.abort();
  streaming = null;
  const priorBox = $("#draft");
  if (priorBox) priorBox.disabled = true;
  const n = ++seq;
  try {
    await saveDraft();
    if (seq !== n) return;
    S = await api("state");
    if (n !== seq) return;
    if (modes[p]) {
      let tid = id || S.topics[0]?.id;
      if (!tid) {
        tid = await api("new", { mode: p });
        S = await api("state");
      }
      const incoming = await api("topic", { id: tid });
      if (seq !== n) return;
      T = incoming;
      p = "chat";
    } else T = null;
    if (n !== seq) return;
    P = p;
    modal.close();
    filter = "";
    page.innerHTML = "";
    page.scrollTop = 0;
    rail();
    if (modes[P]) thread();
    else if (P === "home") home();
    else if (P === "search") searchPage();
    else if (P === "library") await library();
    else if (P === "metrics") await metrics();
    else if (P === "usage") usage();
    else if (P === "settings") settings();
    else {
      page.innerHTML = `<div class="wrap"><h1>任务中心</h1><div id="tasklist"></div></div>`;
      renderTasks();
    }
    icons();
    await api("last", { p, id: T?.id || 0 });
  } finally {
    if (priorBox && n === seq) priorBox.disabled = false;
  }
}
async function create(mode, ids = []) {
  const box = $("#draft");
  if (box) box.disabled = true;
  try {
    await saveDraft();
    let id = await api("new", { mode, ids });
    await go(mode, id);
    if (mode !== "chat" && T?.id === id) {
      $("#draft").value = examples[mode === "compare" ? 2 : 1];
      estimate();
      await saveDraft();
    }
  } finally {
    if (box) box.disabled = false;
  }
}
function importDialog(to, online = false) {
  filesFor = to;
  dialog(
    "添加资料",
    `<p>支持批量导入 PDF、TXT、Markdown 及 Google Patents 导出的 CSV 或保存的详情网页。</p>
 <select id="importMode">${options({ 0: to ? "导入并附加到当前话题" : "仅导入本地专利库", 1: "导入并补检相关专利" }, +online)}</select>
 <label class="importChoice"><input type="checkbox" id="importAI" ${S.hasKey ? "checked" : "disabled"}> 用 ${h(modelNames[T?.model || S.settings.model])} 整理文件</label>
 <small>${S.hasKey ? "勾选后将文件文字节选直连发送至 DeepSeek，按用量计费。权利要求仅从原文截取。" : "连接 DeepSeek 后可启用 AI 整理。"} CSV 只导入著录信息，可选补检。</small>
 <div id="importCountRow" class="limitRow" ${online ? "" : "hidden"}>每份资料的关联检索 ${countBox("importCount", $("#searchCount")?.valueAsNumber || S.settings.limit)}</div><p class="hint">补检会向 DeepSeek Search 发送提取的检索词，按次计费。CSV 逐行补全指定公开号，不受关联检索上限影响。关闭 AI 整理和补检后，资料只在本机处理。</p>
 <div class="drop" id="drop" data-a="files">${ic("upload-cloud", 32)}<b>选择文件或拖到这里</b><small>单个文件不超过 200 MB</small></div>
 <textarea id="paste" rows="5" placeholder="也可以在这里粘贴专利文本或技术方案…"></textarea>${btn("保存文本", "paste", "file-text", "primary")}`,
  );
}
async function upload(files) {
  const useAI = $("#importAI").checked,
    online = $("#importMode").value,
    target = filesFor || 0,
    limit = online === "1" ? countOf("importCount") : S.settings.limit;
  modal.close();
  for (const file of files)
    await api(
      "upload",
      {
        "X-AI": useAI ? "1" : "0",
        "X-Model": T?.model || S.settings.model,
        "X-Name": encodeURIComponent(file.name),
        "X-Online": online,
        "X-Limit": String(limit),
        "X-Topic": String(target),
      },
      file,
    );
  toast("已加入导入队列");
  if (target) await refresh(true);
  else await go("tasks");
}
function getQuery() {
  let v = $("#query").value.trim(),
    k = $("#kind").value;
  if (!v) throw Error("请先输入检索内容");
  return ["q", "num"].includes(k) ? v : k + ':"' + v.replaceAll('"', "") + '"';
}
async function doSend() {
  if (busy) return;
  let prompt = $("#draft").value.trim();
  if (!prompt) throw Error("请先输入问题");
  let type = $("#strategy").value,
    ai = type !== "off",
    online = type === "web",
    limit = countOf("aiCount");
  if (ai && (!S.hasKey || !approved.has(T.id + "-" + type))) {
    const target = T.id;
    const scope = $("#scopeChoice").value;
    const free = await api("local_only", { id: target, prompt, scope, online });
    if (
      busy ||
      target !== T?.id ||
      $("#draft").value.trim() !== prompt ||
      $("#scopeChoice").value !== scope ||
      $("#strategy").value !== type
    )
      return;
    if (!free) {
      if (!S.hasKey) return toast("请先在系统设置中连接 DeepSeek");
      dialog(
        "确认本话题的模型调用",
        `<p>将当前问题、历史消息、附件及本地命中文献节选直连发送至 DeepSeek，按用量计费。${online && !["local", "attached"].includes(scope) ? "如需额外检索，程序会发送检索词。默认解读、比对附件不访问 Google Patents。" : ""}</p><p>涉及未公开发明时，请确认具有上传权限。授权仅适用于本次运行中本话题的所选模式。</p>${btn("同意并发送", "authorize", "check", "primary")}`,
      );
      return;
    }
  }
  busy = true;
  try {
    const id = T.id;
    await saveDraft();
    if (T?.id !== id || $("#draft").value.trim() !== prompt) return;
    const rev = (lastDraft = Math.max(Date.now(), lastDraft + 1, T.revision + 1));
    $("#draft").disabled = true;
    const choice = $("#scopeChoice"),
      model = $("#model").value;
    const result = await api("send", {
      id,
      prompt,
      auto: true,
      scope: choice.value,
      model,
      ai,
      online,
      limit,
      revision: rev,
      region: T.region,
      date: T.day,
    });
    if (result?.clarify) {
      dialog(
        "选择检索来源",
        `<p>${h(result.message)}</p><div class="actions wraprow">${["local", "google", "both"].map((k) => btn(scopes[k], "source:" + k, k === "local" ? "database" : "globe-2", k === "both" ? "primary" : "")).join("")}</div><p class="hint">选择联网来源时需要 DeepSeek 密钥。本次最多采集 ${limit} 篇在线文献。</p>`,
      );
      return;
    }
    choice.value = "auto";
    if (T?.id === id) {
      T.draft = "";
      T.revision = rev;
      $("#draft").value = "";
      estimate();
      await refresh(true);
    }
  } finally {
    busy = false;
    if ($("#draft")) $("#draft").disabled = false;
  }
}
async function picker() {
  const q = $("#pickq").value;
  const r = await api("library", { query: q });
  if (!$("#picklist")) return;
  $("#picklist").innerHTML =
    r.items
      .map(
        (d) =>
          `<label class="doc"><input type="checkbox" value="${d.id}"> ${h(d.number)} ${h(d.title)}</label>`,
      )
      .join("") || empty("library", "暂无文献");
  icons();
}
async function action(key, el) {
  if (key.startsWith("lib-")) return lib.action(key, el);
  let [a, b, c] = key.split(":"),
    id = Number(b);
  switch (a) {
    case "pending":
      return pendingPreview(id);
    case "pendingSave": {
      const list = $$("#modal input:checked").map((e) => e.value);
      if (!list.length) return toast("请先选择文献");
      await api("search", { query: list.join(" "), limit: list.length });
      return go("tasks");
    }
    case "options":
      $("#regionOptions").hidden = !$("#regionOptions").hidden;
      return;
    case "source":
      $("#scopeChoice").value = b;
      if (b !== "local") $("#strategy").value = "web";
      estimate();
      modal.close();
      return doSend();
    case "review":
      return lib.open(b === "stats" ? "docs" : b);
    case "diagnose":
      el.disabled = true;
      try {
        toast("正在分别检测 DeepSeek 和 Google Patents…");
        const r = await api("diagnose");
        dialog("网络诊断", `<pre>${h(r.message)}</pre>`);
      } finally {
        el.disabled = false;
      }
      return;
    case "guide":
      return showGuide();
    case "about":
      return showAbout();
    case "close":
      return modal.close();
    case "go":
      query = "";
      currentLimit = undefined;
      return go(b);
    case "delete":
      return confirmDelete(id);
    case "confirmDelete":
      return deleteTopic(id, el);
    case "new":
      return create(b);
    case "start":
      return create(b, [+c]);
    case "topic":
      return go("chat", id);
    case "projects":
      return dialog(
        "切换项目",
        S.projects
          .map((p) => btn(p.title, "project:" + p.id, p.id === S.project ? "check" : "folder", "block"))
          .join("") +
          `<div class="actions"><input class="grow" id="projectname" placeholder="新项目名称">${btn("新建", "project:0", "plus", "primary")}</div>`,
      );
    case "project":
      await saveDraft();
      await api("project", { id, query: id ? "" : $("#projectname").value });
      chosen.clear();
      return go("home");
    case "rename":
      return dialog(
        "重命名话题",
        `<input id="name" value="${h(S.topics.find((x) => x.id === id)?.title)}">${btn("保存", "name:" + id, "check", "primary")}`,
      );
    case "name":
      await api("rename", { id, query: $("#name").value });
      return go(P, T?.id);
    case "theme":
      await api("settings", { theme: S.settings.theme === "dark" ? "light" : "dark" });
      S = await api("state");
      rail();
      if ($("#config")) $("#config").elements.theme.value = S.settings.theme;
      return;
    case "lookup": {
      let q = getQuery();
      currentLimit = countOf("searchCount");
      query = q;
      if (
        !S.hasKey &&
        !/^[A-Z]{2}[\s-]*\d/i.test(q) &&
        !q.startsWith("https://patents.google.com/patent/")
      )
        return dialog(
          "使用 Google Patents 官网",
          `<p>自动定位关键词链接需要 DeepSeek 密钥。可在官网检索后导入 CSV，或使用完整公开号直接采集。</p>${btn("打开官网检索", "official", "external-link", "primary")} ${btn("设置密钥", "go:settings")}`,
        );
      await api("search", { query: q, limit: currentLimit });
      return go("search");
    }
    case "official":
      return api("link", { url: await api("url", { query: getQuery() }) });
    case "watch":
      return dialog(
        "新建定期监控",
        `<p>仅在程序运行时检查，使用 DeepSeek Search 时会计费。</p><input id="watchq" value="${h(getQuery())}"><div class="limitRow">每次监控 ${countBox("watchCount", countOf("searchCount"))}</div><select id="watchdays">${options({ 1: "每天", 7: "每周", 30: "每 30 天" }, 7)}</select>${btn("启用", "addwatch", "bell", "primary")}`,
      );
    case "addwatch":
      await api("watch", {
        query: $("#watchq").value,
        days: $("#watchdays").value,
        limit: countOf("watchCount"),
      });
      return go("search");
    case "toggleWatch":
      await api("watch", { id });
      return go("search");
    case "use":
      if (!chosen.size) throw Error("请勾选文献，首份为比对对象");
      return create(b, [...chosen]);
    case "doc":
      return docView(id);
    case "claim": {
      let box = $("#claims"),
        text = box.textContent;
      box.innerHTML =
        h(text.slice(0, id)) +
        "<mark>" +
        h(text.slice(id, id + 35)) +
        "</mark>" +
        h(text.slice(id + 35));
      return $("#claims mark").scrollIntoView({ block: "center" });
    }
    case "related":
      query = b;
      return go("search");
    case "original":
    case "claims":
    case "folder":
      return api("file", { id: id || 0, folder: a === "folder" ? b : a });
    case "out":
      return api("link", { url: decodeURIComponent(b) });
    case "importSearch":
      return importDialog(0, true);
    case "import":
    case "attachFile":
      await saveDraft();
      return importDialog(T?.id);
    case "files":
      $("#files").value = "";
      return $("#files").click();
    case "paste":
      if (!$("#paste").value.trim()) throw Error("请输入内容");
      return upload([new File([$("#paste").value], "技术资料-" + Date.now() + ".txt")]);
    case "pick":
      dialog(
        "从专利库添加",
        `<div class="actions"><input id="pickq" class="grow" placeholder="按关键词查询">${btn("检索", "pickquery")}</div><div id="picklist"></div>${btn("添加到话题", "attach", "plus", "primary")}`,
      );
      return picker();
    case "pickquery":
      return picker();
    case "attach":
    case "detach":
      await api("attach", {
        id: T.id,
        ids: a === "detach" ? [id] : $$("#picklist input:checked").map((x) => +x.value),
        remove: a === "detach",
      });
      modal.close();
      return refresh(true);
    case "prompt":
      $("#draft").value = el.textContent.trim();
      estimate();
      return saveDraft();
    case "copy":
      await navigator.clipboard.writeText(T.messages.find((m) => m.id === id).content);
      return toast("已复制");
    case "authorize":
      approved.add(T.id + "-" + $("#strategy").value);
      modal.close();
      return doSend();
    case "send":
      return doSend();
    case "control":
      if (c === "retry" && S.tasks.find((t) => t.id === id)?.type === "turn") {
        const task = S.tasks.find((t) => t.id === id),
          old = await api("topic", { id: task.topic });
        if (old.draft) throw Error("原话题有草稿，请先处理草稿后再试");
        const question = old.messages[old.messages.findIndex((m) => m.id === task.answer_id) - 1];
        if (!question) throw Error("未找到原问题，请返回话题查看");
        await go(old.mode, old.id);
        $("#draft").value = question.content;
        estimate();
        await saveDraft();
        return toast("已恢复至草稿，请检查附件和调用模式后发送");
      }
      await api("control", { id, action: c });
      return refresh(true);
    case "log":
      return dialog(
        "任务日志",
        `<pre>${h(S.tasks.find((t) => t.id === id).events.join("\n") || "暂无步骤记录")}</pre>`,
      );
    case "results":
      return dialog(
        "任务文献",
        cards((await api("library", { ids: S.tasks.find((t) => t.id === id).results })).items),
        true,
      );
    case "exportLib":
    case "export":
      return dialog(
        a === "export"
          ? "导出话题与引用文献"
          : chosen.size
            ? `导出所选 ${chosen.size} 篇`
            : "导出全部文献",
        `<div class="actions wraprow">${["docx", "pdf", "xlsx", "md", "json"].map((f) => btn(f.toUpperCase(), "fmt:" + f, "file-down")).join("")}</div>`,
      );
    case "fmt": {
      modal.close();
      toast("正在生成报告…");
      let path = await api("export", { id: T?.id || 0, ids: [...chosen], fmt: b });
      return dialog(
        "导出完成",
        `<p>${h(path)}</p>${btn("打开报告目录", "folder:reports", "folder-open")}`,
      );
    }
    case "test":
      toast("正在直连官方接口…");
      return toast(
        (await api("test", {
          ...Object.fromEntries(new FormData($("#config"))),
          model: S.settings.model,
        })) || "连接成功",
      );
    case "save":
    case "forget":
      await api(
        "settings",
        a === "forget" ? { forget: true } : Object.fromEntries(new FormData($("#config"))),
      );
      approved.clear();
      toast("设置已保存");
      return go("settings");
    case "backup":
      toast("备份中…");
      toast(await api("backup"));
      return go("settings");
    case "restore":
      return dialog(
        "恢复历史数据",
        `<p>将先备份当前资料，再恢复到 ${h($("#backupName").value)}。请勿中断。</p>${btn("确认恢复", "confirmRestore", "archive-restore", "primary")}`,
      );
    case "confirmRestore":
      await api("restore", { name: $("#backupName").value });
      chosen.clear();
      approved.clear();
      return go("home");
  }
}
async function refresh(force = false) {
  const n = seq,
    was = S.tasks.some(active),
    latest = await api("state");
  if (seq !== n) return;
  const changed = was || latest.tasks.some(active) || latest.tasks[0]?.updated !== S.tasks[0]?.updated;
  S = latest;
  if (force || changed) {
    rail();
    if (
      modes[P] &&
      T &&
      (!streaming || force || !S.tasks.some((j) => j.id === streaming.id && active(j)))
    ) {
      const t = await api("topic", { id: T.id });
      if (seq !== n) return;
      Object.assign(T, { title: t.title, attached: t.attached, docs: t.docs, messages: t.messages });
      renderHistory();
      renderThread(force);
    }
    if ($("#tasklist")) renderTasks();
    if (P === "usage") usage();
    if (
      P === "home" &&
      !$("#query")?.value &&
      !$("#searchCount")?.matches(":focus") &&
      $("#searchCount")?.valueAsNumber === S.settings.limit
    )
      home();
    icons();
  }
}
function fail(e) {
  toast(e.message || String(e));
}
document.addEventListener("click", (e) => {
  if (e.target.closest("input,textarea,select")) return;
  const el = e.target.closest("[data-a]");
  if (el) {
    e.preventDefault();
    action(el.dataset.a, el).catch(fail);
  }
});
document.addEventListener("input", (e) => {
  if (["draft", "date", "region"].includes(e.target.id)) {
    estimate();
    saveDraft().catch(fail);
  }
  if (e.target.id === "filter") {
    filter = e.target.value;
    renderHistory();
  }
});
document.addEventListener("change", (e) => {
  let x = e.target;
  if (x.id === "strategy") estimate();
  if (x.id === "model") {
    T.model = x.value;
    S.settings.model = x.value;
    estimate();
    api("model", { id: T.id, model: x.value }).catch(fail);
  }
  if (x.id === "importMode") $("#importCountRow").hidden = x.value !== "1";
  if (x.id === "files" && x.files.length) upload([...x.files]).catch(fail);
});
document.addEventListener("keydown", (e) => {
  if (e.key !== "Enter" || e.isComposing || e.shiftKey) return;
  let k = {
    draft: "send",
    query: "lookup",
    searchCount: "lookup",
    libq: "libsearch",
    pickq: "pickquery",
  }[e.target.id];
  if (k) {
    e.preventDefault();
    action(k).catch(fail);
  }
});
document.addEventListener("submit", (e) => e.preventDefault());
for (let event of ["dragover", "drop"])
  document.addEventListener(event, (e) => {
    e.preventDefault();
    if (event === "drop" && $("#drop")) upload([...e.dataTransfer.files]).catch(fail);
  });
async function boot() {
  S = await api("state");
  let { p, id } = S.last;
  if (id && !S.topics.some((t) => t.id === id)) p = "home";
  await go(nav[p] ? p : "home", id);
  async function poll() {
    try {
      await refresh();
    } catch (e) {
      fail(e);
    } finally {
      setTimeout(poll, streaming ? 2000 : S.tasks.some(active) ? 600 : 5000);
    }
  }
  poll();
}
boot().catch((e) => {
  page.textContent = "未能打开专利库 · " + e.message;
});

function showGuide() {
  dialog(
    "快速开始",
    `<h3>本地检索</h3>
 <p>在右上角选择「导入专利」，选取有权使用的文献。关闭 AI 整理和联网补检后，在任务中心查看导入状态。进入专利库可按标题、申请人、公开号或权利要求全文检索。</p>
 <h3>核对证据</h3>
 <p>打开文献查看权利要求原文。需调用模型时，请先在系统设置中配置 DeepSeek，再从助手中选择附件。提交前确认材料允许发送给第三方。</p>
 <h3>保存结果</h3>
 <p>在专利库导出清单，或在话题内导出报告。报告中的风险提示仅供筛查，重要结论应对照原件复核。</p>`,
  );
}
function showAbout() {
  dialog(
    "关于专利智研",
    `<section class="aboutBrand"><img src="PatentMind.png" alt=""><div><h2>专利智研 <span>PatentMind</span></h2>
 <small>Windows 版　v${h(S.version)}</small></div></section>
 <p>以本地文献库为基础，支持专利检索、证据核验、权利要求比对与报告导出。</p>
 <p>本地数据目录会保留文献、历史记录和导出文件。请避免将该目录同步到公开仓库。</p>`,
  );
}
function pendingPreview(id) {
  const pending = JSON.parse(S.tasks.find((t) => t.id === id).pending);
  dialog(
    "待确认的文献",
    "<p>未能确认与检索词的相关性。勾选后按公开号重新读取原文并入库。</p>" +
      Object.entries(pending)
        .map(
          ([n, t]) =>
            '<p><label><input type="checkbox" value="' +
            h(n) +
            '"> ' +
            h(n) +
            " · " +
            h(t) +
            "</label></p>",
        )
        .join("") +
      btn("采集所选文献", "pendingSave", "download", "primary"),
  );
}
