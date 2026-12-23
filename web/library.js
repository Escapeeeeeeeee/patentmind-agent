"use strict";
function libraryUI(ctx) {
  const {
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
    getState,
    refresh,
    go,
    chosen,
    getQuery,
    setQuery,
  } = ctx;
  const tabs = {
    docs: ["全部文献", "library-big"],
    duplicates: ["查重", "copy-check"],
    audit: ["清查修复", "list-checks"],
    classify: ["分类整理", "folders"],
    cleanup: ["清理建议", "list-filter"],
    trash_list: ["回收站", "trash-2"],
  };
  const ops = {
    trash: "移入回收站",
    restore: "恢复文献",
    purge: "彻底删除",
    unlink: "从当前项目移除",
    merge: "合并重复文献",
    repair: "修复缺失索引和副本",
    organize: "保存分类",
  };
  const count = (n) => Number(n || 0).toLocaleString();
  const perPage = 40;
  let view = "docs",
    offset = 0,
    local = false,
    semantic = false,
    opening = false,
    loading = 0;
  let result = {},
    pending = null,
    previewRequest = 0;
  const trash = () => view === "trash_list";
  const scope = () => ({ query: getQuery().trim(), local, semantic: view === "docs" && semantic });
  const manage = (action, params = {}) => api("manage", { action, ...params });
  const ident = (d) => d.number || "本地资料 #" + d.id;
  const checkbox = (d) =>
    `<input class="lib-check" type="checkbox" aria-label="选择 ${h(ident(d))}" value="${d.id}" ${chosen.has(d.id) ? "checked" : ""}>`;
  function header() {
    const { stats: s, indexError } = getState();
    if (indexError) semantic = false;
    return `<div class="row wraprow lib-head"><div><h1>本地专利库</h1>
   <div class="lib-stats">全库 <b>${count(s.n)}</b> 篇　当前项目 <b>${count(s.local)}</b> 篇　含权利要求 <b>${count(s.claims)}</b> 篇　语义索引 <b>${count(s.indexed)} / ${count(s.n)}</b></div></div>
   <div class="actions wraprow">${small("lib-reload", "refresh-cw", "刷新文献库")}${btn("打开文件夹", "folder:patents", "folder-open")}
    ${trash() ? "" : btn("导出", "exportLib", "download")}</div></div>
   <nav class="lib-tabs" aria-label="专利库视图">${Object.entries(tabs)
     .map(([k, [title, icon]]) =>
       btn(
         title + (k === "trash_list" ? " " + count(s.trash) : ""),
         "lib-view:" + k,
         icon,
         k === view ? "on" : "",
       ),
     )
     .join("")}</nav>
   <form class="lib-search" id="lib-filter"><input type="search" id="lib-query" aria-label="专利库检索" class="grow" value="${h(getQuery())}" placeholder="按名称、权利要求、申请人或公开号检索">
   <select id="lib-scope" aria-label="项目范围">${options({ 0: "全部项目", 1: "当前项目" }, +local)}</select>
   ${view === "docs" ? `<select id="lib-method" aria-label="检索方式">${options(indexError ? { 0: "全文检索" } : { 0: "全文检索", 1: "语义相似" }, +semantic)}</select>` : ""}
   ${btn("查询", "lib-search", "search", "primary")}${getQuery() || local ? btn("重置", "lib-reset", "", "quiet") : ""}</form>
   ${indexError ? `<p class="hint">${h(indexError)}</p>` : ""}`;
  }
  function report() {
    if (view === "docs") return "";
    if (trash())
      return `<p class="hint">回收站中的文献已从常规检索中隐藏。恢复可找回项目关联和附件，历史消息仍可查看原文。</p>`;
    const notes = {
      duplicates: "同名或同公开号可能对应不同版本，请核对权利要求后再合并。",
      audit: "仅修复缺失的全文索引、结构化副本和权利要求副本。原件或快照缺失时请从备份找回。",
      classify: "根据文献的首个 IPC 小类分组。保存分类只更新本地标签。",
      cleanup: "本地规则根据重复特征、原件和著录信息标记候选。请复核后勾选要处理的文献。",
    };
    const groups = result.groups || [];
    const labels = (rows) => rows.map((g) => `<span>${h(g.label)} <b>${count(g.n)}</b></span>`).join("");
    return `<section class="lib-report"><div class="row wraprow"><div class="grow">
    <b>${h(result.summary)}</b><p>${notes[view]}</p></div>
    ${view === "audit" && result.total ? btn("预览修复", "lib-repair", "wrench") : ""}
    ${view === "classify" && result.total ? btn("保存分类", "lib-organize", "folders") : ""}</div>
    ${groups.length ? `<div class="lib-groups">${labels(groups.slice(0, 8))}</div>` : ""}
    ${groups.length > 8 ? `<details><summary>展开其余 ${count(groups.length - 8)} 组</summary><div class="lib-groups">${labels(groups.slice(8))}</div></details>` : ""}
   </section>`;
  }
  function item(d) {
    const status = d.ocr ? "OCR 待核验" : d.claimhash ? "含权利要求" : "待补权利要求";
    const actions = trash()
      ? btn("恢复", "lib-restore:" + d.id, "archive-restore", "quiet") +
        small("lib-purge:" + d.id, "trash-2", "彻底删除")
      : (local ? small("lib-unlink:" + d.id, "folder-minus", "从当前项目移除") : "") +
        small("lib-trash:" + d.id, "trash-2", "移入回收站");
    return `<article class="doc lib-row" data-a="doc:${d.id}">
    ${checkbox(d)}<div class="grow"><div class="row start wraprow">
    <span class="ident">${h(ident(d))}</span><span class="pill">${status}</span>
    ${d.category && view !== "classify" ? `<span class="pill">${h(d.category)}</span>` : ""}
    ${d.score != null ? `<small>相似度 ${Number(d.score).toFixed(3)}</small>` : ""}
    ${d.deleted_at ? `<small>移入时间 ${h(d.deleted_at.slice(0, 16).replace("T", " "))}</small>` : ""}</div>
    <strong>${h(d.title)}</strong><small>${h(d.assignee || "未注明申请人")} · ${h(d.published || d.created?.slice(0, 10) || "")} · #${d.id}</small>
    ${d.reason ? `<p class="lib-reason">${ic("info", 15)} ${h(d.reason)}</p>` : ""}
    ${d.abstract ? `<p>${h(d.abstract)}</p>` : ""}</div>
    <div class="actions lib-row-tools">${actions}${small("doc:" + d.id, "chevron-right", "查看详情")}</div></article>`;
  }
  function toolbar() {
    const size = chosen.size;
    const criteria = [local ? "当前项目" : "全部项目", getQuery() ? "“" + getQuery() + "”" : ""]
      .filter(Boolean)
      .join(" · ");
    const controls = trash()
      ? btn("恢复", "lib-restore", "archive-restore") +
        btn("彻底删除", "lib-purge", "trash-2", "lib-remove")
      : btn("分析", "use:analyze", "file-search-2") +
        btn("比对", "use:compare", "git-compare-arrows") +
        (size > 1 ? btn("合并", "lib-merge", "combine") : "") +
        btn("移出项目", "lib-unlink", "folder-minus", "", "从当前项目移除") +
        btn("移入回收站", "lib-trash", "trash-2", "lib-remove");
    return `<div class="row wraprow"><div class="lib-count" aria-live="polite">
     <strong>共 ${count(result.total)} 篇</strong> <span class="hint">${h(criteria)}</span></div>
     ${
       result.total
         ? `<div class="actions wraprow">${btn("选择本页", "lib-page", "", "quiet")}
      ${btn("全选检索结果", "lib-all", "", "quiet")}${size ? btn("清空选择", "lib-clear", "", "link") : ""}</div>`
         : ""
     }</div>
   ${
     size
       ? `<div class="lib-selection row wraprow"><strong>已选 ${count(size)} 篇</strong>
     <div class="actions wraprow">${controls}</div></div>`
       : ""
   }`;
  }
  function sync() {
    if (!$("#lib-toolbar")) return;
    $$(".lib-check").forEach((box) => {
      box.checked = chosen.has(+box.value);
    });
    $("#lib-toolbar").innerHTML = toolbar();
    icons();
  }
  function blank() {
    const msg = {
      docs: "没有匹配的文献",
      duplicates: "未发现重复候选",
      audit: "未发现待核查文献",
      classify: "没有可分类的文献",
      cleanup: "未发现清理候选",
      trash_list: "回收站中没有匹配的文献",
    };
    return (
      empty(
        tabs[view][1],
        msg[view],
        getQuery() || local
          ? "试试其他关键词，或重置检索范围。"
          : view === "docs"
            ? "可导入 PDF、文本或 CSV。"
            : "",
      ) +
      (!getQuery() && !local && view === "docs"
        ? `<div class="lib-start">${btn("导入资料", "import", "upload")}</div>`
        : "")
    );
  }
  function pager() {
    if (result.total <= perPage) return "";
    return `<div id="pager" class="actions">${offset ? btn("上一页", "lib-prev", "chevron-left") : ""}
   <small>第 ${Math.floor(offset / perPage) + 1} / ${Math.ceil(result.total / perPage)} 页</small>
   ${offset + perPage < result.total ? btn("下一页", "lib-next", "chevron-right") : ""}</div>`;
  }
  async function render() {
    if (!$("#lib-shell") && !opening) {
      view = "docs";
      local = false;
      semantic = false;
      offset = 0;
      chosen.clear();
    }
    opening = false;
    const request = ++loading;
    page.innerHTML = `<div id="lib-shell" class="wrap">${header()}<div id="lib-body"><p>正在查询…</p></div></div>`;
    const body = $("#lib-body");
    $("#lib-filter").addEventListener("submit", (e) => {
      e.preventDefault();
      action("lib-search").catch(fail);
    });
    $(".lib-tabs")?.querySelector(".on")?.setAttribute("aria-current", "page");
    icons();
    const params = { ...scope(), offset };
    let data;
    try {
      data = view === "docs" ? await api("library", params) : await manage(view, params);
    } catch (e) {
      if (body.isConnected) body.innerHTML = `<p>${h(e.message)}</p>${btn("重新加载", "lib-reload")}`;
      return;
    }
    if (request !== loading || !body.isConnected) return;
    if (offset > 0 && offset >= data.total) {
      offset = Math.floor(Math.max(0, data.total - 1) / perPage) * perPage;
      return render();
    }
    result = data;
    body.innerHTML = `${report()}<div id="lib-toolbar">${toolbar()}</div>
    <div id="results" class="panel list">${data.items.map(item).join("") || blank()}</div>${pager()}`;
    body.addEventListener("change", (e) => {
      if (!e.target.matches(".lib-check")) return;
      const id = Number(e.target.value);
      if (e.target.checked) chosen.add(id);
      else chosen.delete(id);
      sync();
    });
    icons();
  }
  function open(name = "docs") {
    if (!Object.hasOwn(tabs, name)) throw Error("未知的文献库视图");
    opening = true;
    view = name;
    local = false;
    semantic = false;
    offset = 0;
    setQuery("");
    chosen.clear();
    return go("library");
  }
  function navigate(clear = true) {
    if (clear) {
      offset = 0;
      chosen.clear();
    }
    page.scrollTop = 0;
    return render();
  }
  function showError(e) {
    const error = $("#lib-error");
    if (modal.open && error) error.textContent = e.message || String(e);
    else fail(e);
  }
  async function chooseKeep() {
    if (chosen.size < 2) throw Error("请至少勾选两篇文献");
    const ids = [...chosen];
    const { items } = await api("library", { ids });
    if (items.length !== ids.length) throw Error("文献已更改，请刷新后重新选择");
    const keep =
      items.find((d) => d.number && d.claimhash) || items.find((d) => d.claimhash) || items[0];
    dialog(
      "选择保留版本",
      `<p>请选择合并后保留的文献。其余版本会移入回收站，已引用的原文仍可查看。不同公开号或权利要求的版本将分别保留。</p>
   <div class="lib-review">${items
     .map(
       (
         d,
       ) => `<label><input type="radio" name="lib-keep" value="${d.id}" ${d.id === keep.id ? "checked" : ""}>
    <span>#${d.id}　${h(ident(d))} · ${h(d.title)}<small>${d.claimhash ? "权利要求指纹 " + h(d.claimhash.slice(0, 12)) : "缺少权利要求"}</small></span></label>`,
     )
     .join("")}</div>
   <div class="lib-error" id="lib-error" role="alert"></div>
   <div class="actions end">${btn("取消", "close")}${btn("预览合并", "lib-merge-preview", "combine", "primary")}</div>`,
    );
  }
  async function preview(action, id) {
    const request = ++previewRequest;
    const ids = id ? [id] : [...chosen];
    const batch = ["repair", "organize"].includes(action);
    if (!ids.length && batch) ids.push(...(result.ids || []));
    if (!ids.length) throw Error("请先勾选文献");
    const params = { ids };
    if (action === "merge") params.keep = Number($('input[name="lib-keep"]:checked')?.value);
    const p = await manage(action, params);
    if (request !== previewRequest) return;
    pending = { action, params, token: p.token };
    const destructive = ["trash", "purge", "merge"].includes(action);
    const confirmLabel = action === "purge" ? "确认彻底删除" : "确认" + ops[action];
    const note = {
      trash: "移入回收站会影响所有关联项目。只想让文献从当前项目消失时，请选择“移出项目”。",
      restore: "文献将重新出现在原项目、检索结果和原话题的附件中。",
      purge: "将删除本地文献记录及不再共享的文件。历史备份和用量记录会保留。",
      unlink: "移除后仍可在“全部项目”中检索这份资料。",
      merge: "其他版本的原件保留在回收站。恢复后可再次独立查看。",
      repair: "不会修改原件或覆盖已存在的文件。",
      organize: "分类来自 IPC 小类，未提供分类号的资料单独标记。",
    }[action];
    dialog(
      ops[action] + "预览",
      `<div class="lib-preview">
    <h3>${h(p.summary)}</h3><p>${note}</p>
    <div class="lib-impact"><span>文献 <b>${count(p.count)}</b></span><span>关联项目 <b>${count(p.projects)}</b></span>
     <span>关联话题 <b>${count(p.topics)}</b></span><span>引用消息 <b>${count(p.messages)}</b></span></div>
    ${p.items.length ? `<div class="lib-review">${p.items.map((d) => `<div>#${d.id}　${h(ident(d))} · ${h(d.title)}</div>`).join("")}</div>` : ""}
    ${p.count > p.items.length ? `<small>仅显示前 ${p.items.length} 篇。本次将处理全部 ${count(p.count)} 篇文献。</small>` : ""}
    <div class="lib-error" id="lib-error" role="alert">${h(p.blocked)}</div>
    <div class="actions end">${btn(p.blocked ? "关闭" : "取消", "close")}${p.blocked ? "" : btn(confirmLabel, "lib-confirm", action === "purge" ? "trash-2" : "check", destructive ? "danger" : "primary")}</div>
   </div>`,
    );
    modal.scrollTop = 0;
  }
  async function confirm(el) {
    if (!pending || el.disabled) return;
    const { action, params, token } = pending;
    el.disabled = true;
    const request = ++previewRequest;
    try {
      const done = await manage(action, { ...params, confirm: true, token });
      if (request === previewRequest) {
        pending = null;
        if (el.isConnected) modal.close();
      }
      chosen.clear();
      toast(`已${ops[action]} · ${count(done.count)} 篇`);
      await refresh(true);
      if ($("#lib-shell")) await render();
    } catch (e) {
      showError(e);
      el.disabled = false;
    }
  }
  async function action(key, el) {
    const [name, value] = key.slice(4).split(":");
    switch (name) {
      case "view":
        view = value;
        return navigate();
      case "search":
        setQuery($("#lib-query").value.trim());
        local = $("#lib-scope").value === "1";
        semantic = $("#lib-method")?.value === "1";
        return navigate();
      case "reset":
        setQuery("");
        local = false;
        semantic = false;
        return navigate();
      case "reload":
        await refresh(true);
        if ($("#lib-shell")) return navigate();
        return;
      case "prev":
        offset = Math.max(0, offset - perPage);
        return navigate(false);
      case "next":
        offset += perPage;
        return navigate(false);
      case "page":
        result.items.forEach((d) => chosen.add(d.id));
        return sync();
      case "all": {
        const request = loading;
        const ids = result.ids || (await manage("selection", scope())).ids;
        if (request !== loading || !$("#lib-shell")) return;
        if (ids.length !== result.total) {
          toast("检索结果有变动，请刷新后重新选择");
          return;
        }
        ids.forEach((id) => chosen.add(id));
        return sync();
      }
      case "clear":
        chosen.clear();
        return sync();
      case "merge":
        return chooseKeep();
      case "merge-preview":
        return preview("merge").catch(showError);
      case "confirm":
        return confirm(el);
      default:
        if (Object.hasOwn(ops, name)) return preview(name, Number(value)).catch(showError);
    }
  }
  return { render, action, open };
}
