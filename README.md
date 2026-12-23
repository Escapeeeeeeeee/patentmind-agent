# PatentMind · 专利检索与智能分析 Agent

[![离线测试](https://github.com/Escapeeeeeeeee/patentmind-agent/actions/workflows/tests.yml/badge.svg)](https://github.com/Escapeeeeeeeee/patentmind-agent/actions/workflows/tests.yml)

两份阅读架专利都提到「防滑条」。一份把它写进了第 2 项权利要求，另一份只在说明书里提到。检索能找到两份材料，**怎样让模型说清这项差异，并让读者回到原文核对？**

PatentMind 是我独立开发的专利分析桌面应用，运行于 Windows。它将检索与比对分成三个环节。**路由器**确定本轮任务和资料范围，**DeepSeek** 选择工具、阅读片段并提出特征对应关系，**证据引擎**逐条检查出处，把无法确认的内容留给人工核对。

[系统架构](#系统架构) · [一次工具调用过程](#一次工具调用过程) · [工具目录](#工具目录) · [快速体验](#快速体验) · [验证](#验证)

## 系统架构

```mermaid
flowchart TD
    A[问题与附件] --> B[任务路由与后台队列]
    B -->|需要查找文献| C[DeepSeek 规划下一步]
    C -->|工具名与参数| D[校验范围并执行工具]
    D -->|文献编号或原文片段| C
    C -->|提交比对计划| E[组装证据与生成特征对照]
    B -->|仅比对指定附件| E
    E --> F[程序核对引文与对应文献]
    F -->|有证据缺口时| G[补读原文]
    G --> E
    F -->|保留可定位的内容| H[模型复核并记录异议]
    H --> I[对照表与引用清单]
```

- **任务编排** · [桌面端](desktop.py)通过本机服务提交问题。[路由器](orchestrator.py)识别意图，并决定是否需要规划。明确要求只比对两份附件时，直接交给证据引擎。检索来源不明确时，先向用户澄清。[后台队列](worker.py)保存任务进度、调用记录与结果。
- **文献检索** · [解析器](sources.py)记录权利要求的项号、字符区间和前项引用。[本地库](storage.py)用 SQLite FTS5 与 BM25 排序，区分标题、申请人、权利要求等字段的权重。Agent 先取全文命中，尚有空位时可用[本地向量索引](vector_index.py)补充语义相似的候选。
- **证据核验** · [分析引擎](engine.py)把模型提交的对照拆成逐行可检查的记录。对照侧引文必须能逐字定位到权利要求，目标侧特征可以来自另一份文献的权利要求、摘要、说明书或用户提供的方案。引文缺失、OCR 待核验或特征过短时，程序会拒收相关行或标记「资料不足」。
- **复核与交付** · 同一模型在另一次请求中对照材料复核已通过检查的内容。程序保留异议和证据缺口，复核中断时将已定位的内容标为初步分析。用户可以把话题和引用材料[导出](reports.py)为 DOCX、PDF、XLSX、Markdown 或 JSON。

## 一次工具调用过程

> 在本地专利库检索阅读架，逐项比对托板的连接方式和防滑设计。

以下用[快速体验](#快速体验)的两份虚构材料演示一种可能的调用顺序。假设第一份文献的库内编号为 17，实际编号由本地库分配。

| 步骤 | 模型提出的调用 | 应用如何处理 |
| --- | --- | --- |
| 1. 找候选 | `patent_database_search`，参数 `{"query":"阅读架"}` | 返回文献 ID、标题、公开号和是否有权利要求等字段。完整文献留在应用端。 |
| 2. 查条文 | `patent_reread`，参数 `{"id":17,"field":"claims","start":0}` | 命中候选后，规划器才可回读该文献。应用校验 ID，按字符位置取回权利要求片段。 |
| 3. 交给比对流程 | `route`，参数 `{"intent":"compare","queries":["阅读架"]}` | 路由器检查意图和检索词，证据引擎汇集候选材料，生成并核验逐项对照。 |

例如，第二份材料的「托板表面可粘贴防滑条」来自说明书。它可以为目标特征提供依据，但不能作为该文献第 1 项权利要求的引文。程序能检查这段文字的出处，技术含义是否相同仍需人工判断。

[规划循环](agent.py)每轮根据最新候选重新生成工具列表。模型用 `tool_calls` 提交请求，应用校验参数，执行后用 `tool_call_id` 把结果关联回请求。一次规划最多进行 **4 轮**，相同工具与参数的重复调用会被拦截。这个上限只适用于规划阶段，后续生成与复核另行执行。

## 工具目录

[工具注册表](toolkit.py)收录 **24 项业务工具**，每项都有独立的 [JSON Schema](skills/)。通用规划器从下列 **7 项**中按任务筛选，实际可用集合由 [`tools_for`](agent.py) 在运行时计算。

| 模型可请求的工具 | 用途与限制 |
| --- | --- |
| [`patent_database_search`](skills/patent-database-search/schema.json) | 在允许查本地库的任务中，按技术关键词、申请人或公开号找候选。 |
| [`patent_reread`](skills/patent-reread/schema.json) | 按文献 ID、字段和起始位置回读指定材料或本轮候选。 |
| [`patent_library_review`](skills/patent-library-review/schema.json) | 查看文献统计、重复记录或整理预览，不能直接删除文献。 |
| [`patent_search`](skills/patent-search/schema.json) | 按检索式发现 Google Patents 文献并读取候选。 |
| [`patent_fetch`](skills/patent-fetch/schema.json) | 按用户问题中给出的完整公开号读取专利详情。 |
| [`standard_search`](skills/standard-search/schema.json) | 在涉及标准或法规的问题中查找官方资料。 |
| [`web_search`](skills/web-search/schema.json) | 为普通网页检索任务查找公开资料。 |

规划循环还提供 3 个控制接口。`skill_catalog` 查询工具说明，`tool_history` 查看当前话题的调用记录，`route` 结束规划并转交后续流程。它们单独定义，不计入上述 24 项。

<details>
<summary>其余 17 项由应用或专门流程调度</summary>

| 职责 | 注册名 |
| --- | --- |
| 文献导入和解析 | `patent_batch_import`、`patent_pdf_parse`、`patent_ocr` |
| 文本处理与检索 | `patent_keyword_extract`、`patent_normalize`、`patent_deduplicate`、`patent_semantic_search` |
| 权项与证据 | `patent_claim_extract`、`patent_claim_chart`、`patent_evidence_verify` |
| 分析与比对 | `patent_analyze`、`patent_compare`、`patent_risk_assess` |
| 改进候选与复核 | `patent_design_alternative`、`patent_design_verify` |
| 导出与用量 | `patent_report_export`、`patent_usage_statistics` |

这些接口需要应用提供对应的文件、数据库、任务队列或本次比对产生的上下文。模型不能通过在参数里填写路径或工具名来获得这些权限。

</details>

## 快速体验

准备 Windows x64、Python 3.11 和 Microsoft Edge WebView2 运行时。在仓库根目录打开 PowerShell，依次执行以下命令。

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe desktop.py
```

默认在桌面窗口中打开工作台。若希望使用独立浏览器，可在最后一条命令后加 `--browser`。服务只监听本机回环地址，不需要部署数据库或前端开发服务器。

### 在本地检索权利要求

把下面的虚构材料保存为 UTF-8 文本文件 `sample.txt`。

```text
标题：折叠式阅读架
权利要求书
1. 一种阅读架，包括底座、托板及连接二者的转轴。
2. 根据权利要求1所述的阅读架，其特征在于托板设有防滑条。
```

1. 点击 **导入专利**，选择 **仅导入本地专利库**，保持模型整理关闭，选取文件。
2. 等待导入完成，在 **专利库** 选择 **全文检索**，搜索 `防滑条`。
3. 打开「折叠式阅读架」，检查命中词所在的第 2 项，再回看它引用的第 1 项。第 1 项描述支架结构，第 2 项补充托板上的防滑条。

### 逐项比较两份附件

将第二份虚构材料保存为 `sample-b.txt`，按相同步骤导入。

```text
标题：桌面阅读架
权利要求书
1. 一种阅读架，包括底座和固定在底座上的托板。
说明书
托板表面可粘贴防滑条。
```

此步骤会调用模型并可能产生费用。配置 DeepSeek 后，新建话题，通过 **从专利库添加** 选中这两份材料，选择 **AI + 本地库** 和 **仅附件**，试着提问。

> 逐项比较两份附件中的托板连接方式和防滑设计。分别列出原文、所在章节及项号，标记没有证据的部分。

核对时留意第二份材料的「防滑条」仅出现在说明书中。若模型将它列为第 1 项的内容，应回到原文纠正。

除 TXT 外，还可导入 PDF、Markdown、Google Patents 导出的 CSV 和保存的详情 HTML。PDF 优先提取文字，必要时在本机进行 OCR。扫描件请对照原图核验。CSV 只导入著录信息，做技术比对前还需要补充权利要求原文。

### 语义检索

仓库不附带向量权重。可从 [MiniLM 的固定 ONNX 版本](https://huggingface.co/Xenova/paraphrase-multilingual-MiniLM-L12-v2/tree/2c4055b12046f11709e9df2c122e59ffbdc2f900) 获取 `tokenizer.json` 和 `onnx/model_quantized.onnx`，将两个文件直接放到仓库根目录下的 `models/` 中。重启应用，等待专利库中的语义索引建立后再选择 **语义相似**。

缺少模型文件时，界面会隐藏语义检索选项。加载时会核对文件摘要，若校验失败，请继续使用 **全文检索**。程序不会自动下载权重，也不会把向量计算转发给在线服务。

## 验证

安装依赖后，在仓库根目录执行以下命令。

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
.\.venv\Scripts\python.exe desktop.py --self-test
```

[资料库测试](tests/test_library.py)覆盖文献版本、权项定位、引文核验和报告导出。[Agent 测试](tests/test_agent.py)使用模拟响应验证工具调用、检索范围、分析复核与故障回退，无需真实 API 密钥。桌面自检另外验证本地服务、界面资源、OCR 初始化和报告生成。这些检查不衡量在线检索召回率或模型判断的准确率。

## 数据与费用

- **本机处理。** 本地导入与全文检索无需 API 密钥。需要资料留在本机时，对话选择「仅本地」，关闭导入时的模型整理和补检，并暂停定期监控。已保存密钥时请留意导入选项的默认值。
- **模型调用。** 「仅附件」和「仅本地库」限定资料来源。启用 DeepSeek 后，问题、部分历史消息、文献节选与工具反馈仍可能发送给模型并产生费用，实际金额以服务商账单为准。
- **外部检索。** 在线查找专利可能向 DeepSeek Search 发送检索式，获取详情时会向 Google Patents 请求相应页面。

默认数据目录是 `%LOCALAPPDATA%\PatentMind-Agent`。可通过 `--data-dir` 指定仓库外的独立目录。原始文件、文献库、会话、备份和导出报告可能包含敏感内容，请勿提交到版本库。
