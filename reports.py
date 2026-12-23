"""Offline report writers. Only presentation is reformatted, never source data."""

from __future__ import annotations

import json
import os
import re
import threading
from datetime import datetime
from pathlib import Path
from xml.sax.saxutils import escape

from markdown_it import MarkdownIt

_MARKDOWN = MarkdownIt("commonmark", {"html": False}).enable("table")
_FONT_LOCK = threading.Lock()
_OFFICE_CONTROLS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")
_ROLE = {"user": "用户", "assistant": "专利智研", "system": "系统"}
_META = (
    ("number", "公开号"),
    ("title", "专利名称"),
    ("assignee", "申请人"),
    ("inventor", "发明人"),
    ("filing", "申请日"),
    ("published", "公开日"),
    ("status", "来源所列状态"),
    ("lang", "语言"),
    ("keywords", "关键词"),
    ("abstract", "摘要"),
    ("url", "来源"),
    ("claimhash", "权利要求 SHA-256"),
)
_NOTE = "请结合原始文献、适用地区及评估日期核验结论。风险提示仅供技术初筛。"
_INK, _TEAL, _MUTED, _TINT = "173345", "007A75", "536B77", "ECF6F6"


def _text(value):
    if isinstance(value, (list, tuple)):
        return "、".join(map(str, value))
    return "" if value is None else str(value)


def _clean(text):
    return _OFFICE_CONTROLS.sub("", _text(text))


def _author(message):
    role = _ROLE.get(message.get("role"), "记录")
    timestamp = _text(message.get("created")).replace("T", " ")[:19]
    return "  ·  ".join(filter(None, (role, timestamp, message.get("model"))))


def _inline(token):
    # Retain link destinations as printable references without fetching them.
    parts, href = [], ""
    for child in token.children or []:
        if child.type == "link_open":
            href = child.attrGet("href") or ""
        elif child.type == "link_close" and href:
            if not parts or parts[-1] != href:
                parts.append(" (" + href + ")")
            href = ""
        elif child.type in ("hardbreak", "softbreak"):
            parts.append("\n")
        else:
            parts.append(child.content)
    return "".join(parts)


def _parsed(content):
    table = None
    pending, heading = "", False
    for token in _MARKDOWN.parse(content):
        kind = token.type
        if kind == "table_open":
            table = []
        elif kind == "tr_open":
            table.append([])
        elif kind == "table_close":
            if table:
                yield "table", table
            table = None
        elif kind == "heading_open":
            heading = True
        elif kind == "list_item_open":
            pending = token.info + ". " if token.info else "•  "
        elif kind in ("fence", "code_block"):
            yield "source", token.content
        elif kind == "inline":
            value = _inline(token)
            if table is not None:
                table[-1].append(value)
            elif value:
                yield ("sub" if heading else "body"), pending + value
            pending, heading = "", False


def _blocks(messages, docs, markdown=False):
    for msg in messages:
        yield "section", _author(msg)
        content = _text(msg.get("content"))
        if markdown:
            yield "markdown", content
        else:
            yield from _parsed(content)
        if msg.get("state") in {"interrupted", "failed", "cancelled", "running"}:
            yield "sub", "当前记录尚未完成，请勿作为最终结论使用。"
    if docs:
        yield "section", f"专利资料  ·  {len(docs)} 份"
    for idx, doc in enumerate(docs, 1):
        yield "sub", f"{idx:02d}   {doc.get('number') or ''}   {doc.get('title') or '未命名资料'}"
        for key, label in _META[2:]:
            if doc.get(key):
                yield "body", label + "    " + _text(doc[key])
        if doc.get("claims"):
            yield "sub", "权利要求  ·  OCR 待核验" if doc.get("ocr") else "权利要求"
            yield "source", _text(doc["claims"])
        else:
            yield "body", "未取得权利要求文本。"


def _markdown(title, stamp, messages, docs):
    lines = ["# " + title, stamp, _NOTE]
    for kind, body in _blocks(messages, docs, markdown=True):
        if kind == "source":
            fence = "`" * max(3, 1 + max((len(s) for s in re.findall(r"`+", body)), default=0))
            body = fence + "text\n" + body + "\n" + fence
        elif kind == "section":
            body = "## " + body
        elif kind == "sub":
            body = "### " + body
        elif kind == "body":
            body = escape(body)
        lines.append(body)
    return "\n\n".join(lines) + "\n"


def _widths(table):
    lengths = [max(len(line) for line in col) for col in zip(*table)]
    raw = [min(27, max(9, size**0.6 * 3)) for size in lengths]
    return [size / sum(raw) for size in raw]


def _print_blocks(messages, docs):
    # Very wide tables and taller-than-page cells are printed as labelled records.
    for kind, body in _blocks(messages, docs):
        if kind == "table" and (
            len(body[0]) > 6 or any(len(v) > 320 or v.count("\n") > 10 for row in body for v in row)
        ):
            for index, row in enumerate(body[1:], 1):
                yield "sub", f"第 {index} 项"
                for label, value in zip(body[0], row):
                    yield "body", label + "    " + value
        else:
            yield kind, body


def _word(file, title, stamp, messages, docs):
    from docx import Document
    from docx.shared import Cm, Pt, RGBColor
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    doc = Document()
    sec = doc.sections[0]
    sec.page_width, sec.page_height = Cm(21), Cm(29.7)
    sec.left_margin = sec.right_margin = Cm(2)
    sec.top_margin = sec.bottom_margin = Cm(2.2)
    doc.core_properties.title = _clean(title)
    doc.core_properties.author = "PatentMind"

    def styled(p, value, size=11, color=_INK, bold=False):
        run = p.add_run(_clean(value))
        run.font.name = "Microsoft YaHei"
        run._element.rPr.rFonts.set(qn("w:eastAsia"), "微软雅黑")
        run.font.size, run.font.bold = Pt(size), bold
        run.font.color.rgb = RGBColor.from_string(color)
        p.paragraph_format.line_spacing = 1.28
        p.paragraph_format.space_after = Pt(6)

    styled(sec.header.paragraphs[0], "PatentMind     /     专利智研", 10, _TEAL, True)
    footer = sec.footer.paragraphs[0]
    styled(footer, "专利资料   ·   仅供内部复核                                          ", 9, _MUTED)
    page = OxmlElement("w:fldSimple")
    page.set(qn("w:instr"), "PAGE")
    footer._p.append(page)
    styled(doc.add_paragraph(style="Title"), title, 21, _INK, True)
    styled(doc.add_paragraph(), stamp + "\n" + _NOTE, 9, _MUTED)
    for kind, body in _print_blocks(messages, docs):
        if kind == "table":
            tbl = doc.add_table(rows=len(body), cols=len(body[0]))
            tbl.autofit = False
            widths = [Cm(17 * v) for v in _widths(body)]
            for col, width in zip(tbl.columns, widths):
                col.width = width
            tbl.rows[0]._tr.get_or_add_trPr().append(OxmlElement("w:tblHeader"))
            for i, (row, values) in enumerate(zip(tbl.rows, body)):
                for cell, width, value in zip(row.cells, widths, values):
                    cell.width = width
                    fill = OxmlElement("w:shd")
                    fill.set(qn("w:fill"), _INK if i == 0 else _TINT if i % 2 else "F7FAFB")
                    cell._tc.get_or_add_tcPr().append(fill)
                    styled(cell.paragraphs[0], value, 9, "FFFFFF" if not i else _INK, i == 0)
            doc.add_paragraph().paragraph_format.space_after = Pt(1)
        elif kind in ("section", "sub"):
            level = 1 if kind == "section" else 2
            styled(doc.add_heading(level=level), body, 15 if level == 1 else 12, _TEAL, True)
        else:
            for line in body.splitlines() or [""]:
                styled(doc.add_paragraph(), line, 10 if kind == "source" else 11)
    doc.save(file)


def _pdf_fonts():
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont, TTFError
    from reportlab.pdfbase.cidfonts import UnicodeCIDFont

    fonts = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts"
    if "PMText" in pdfmetrics.getRegisteredFontNames():
        return "PMText", "PMBold"
    for normal, bold in (
        ("msyh.ttc", "msyhbd.ttc"),
        ("Deng.ttf", "Dengb.ttf"),
        ("simsun.ttc", "simhei.ttf"),
    ):
        if (fonts / normal).is_file():
            try:
                regular = TTFont("PMText", str(fonts / normal))
                heavy = TTFont("PMBold", str(fonts / (bold if (fonts / bold).is_file() else normal)))
                pdfmetrics.registerFont(regular)
                pdfmetrics.registerFont(heavy)
                return "PMText", "PMBold"
            except (OSError, TTFError):
                continue
    pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
    return "STSong-Light", "STSong-Light"


def _pdf(file, title, stamp, messages, docs):
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.platypus import SimpleDocTemplate, Paragraph, LongTable, TableStyle, Spacer

    font, bold = _pdf_fonts()
    ink, teal, muted, tint = [colors.HexColor("#" + c) for c in (_INK, _TEAL, _MUTED, _TINT)]
    width, height = A4
    doc = SimpleDocTemplate(
        file,
        pagesize=A4,
        leftMargin=45,
        rightMargin=45,
        topMargin=63,
        bottomMargin=52,
        title=title,
        author="PatentMind",
        allowSplitting=True,
        pageCompression=1,
    )

    def decorate(canvas, _):
        canvas.setStrokeColor(tint)
        canvas.setLineWidth(1)
        canvas.line(50, height - 52, width - 50, height - 52)
        canvas.setFillColor(teal)
        canvas.setFont(bold, 10)
        canvas.drawString(50, height - 41, "PatentMind     /     专利智研")
        canvas.setFillColor(muted)
        canvas.setFont(font, 8.5)
        canvas.drawRightString(width - 50, height - 41, stamp)
        canvas.drawString(50, 29, "专利资料   ·   仅供内部复核")
        canvas.drawRightString(width - 50, 29, f"{canvas.getPageNumber():02d}")

    def para(text, size=10, shade=ink, weight=False, gap=7):
        style = ParagraphStyle(
            "pm",
            fontName=bold if weight else font,
            fontSize=size,
            leading=size * 1.6,
            textColor=shade,
            spaceAfter=gap,
            wordWrap="CJK",
        )
        return Paragraph("<br/>".join(escape(_clean(text)).splitlines()), style)

    story = [para(title, 20, ink, True), para(_NOTE, 9, muted, gap=12)]
    for kind, body in _print_blocks(messages, docs):
        if kind == "table":
            cells = [
                [para(v, 8.4, colors.white if not i else ink, not i, 0) for v in row]
                for i, row in enumerate(body)
            ]
            table = LongTable(
                cells,
                colWidths=[v * (doc.width - 12) for v in _widths(body)],
                repeatRows=1,
                splitInRow=1,
            )
            table.setStyle(
                TableStyle(
                    [
                        ("BACKGROUND", (0, 0), (-1, 0), ink),
                        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [tint, colors.whitesmoke]),
                        ("VALIGN", (0, 0), (-1, -1), "TOP"),
                        ("TOPPADDING", (0, 0), (-1, -1), 6),
                        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
                        ("GRID", (0, 0), (-1, -1), 0.5, colors.white),
                    ]
                )
            )
            story.extend([table, Spacer(1, 10)])
        elif kind in ("section", "sub"):
            p = para(body, 14 if kind == "section" else 11, teal, True)
            p.keepWithNext = int(len(body) < 100)
            story.extend([Spacer(1, 5), p])
        else:
            # Bound paragraph size for large patent claims with no natural breaks.
            for line in body.splitlines():
                for i in range(0, len(line), 1800):
                    story.append(
                        para(
                            line[i : i + 1800],
                            9.5 if kind == "source" else 10,
                            gap=0 if i + 1800 < len(line) else 7,
                        )
                    )
    doc.build(story, onFirstPage=decorate, onLaterPages=decorate)


def _excel(file, title, stamp, messages, docs):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    from openpyxl.utils import get_column_letter

    book = Workbook()
    book.remove(book.active)
    book.properties.title = _clean(title)
    book.properties.creator = "PatentMind"

    def sheet(name, headers, rows, widths):
        ws = book.create_sheet(name)
        ws.freeze_panes = "B2"
        ws.sheet_view.showGridLines = False
        ws.sheet_properties.pageSetUpPr.fitToPage = True
        ws.page_setup.orientation = "landscape"
        ws.page_setup.fitToWidth, ws.page_setup.fitToHeight = 1, 0
        ws.print_title_rows = "1:1"
        ws.sheet_properties.tabColor = _TEAL
        for col, size in enumerate(widths, 1):
            ws.column_dimensions[get_column_letter(col)].width = size

        def put(values, heading=False):
            row = ws.max_row + 1 if not heading else 1
            height = 26
            for col, value in enumerate(values, 1):
                cell = ws.cell(row=row, column=col, value=_clean(value))
                # Preserve literal text, including untrusted formula-like content.
                cell.data_type = "s"
                cell.font = Font(
                    name="微软雅黑", size=10, bold=heading, color="FFFFFF" if heading else _INK
                )
                shade = _INK if heading else (_TINT if row % 2 == 0 else "F8FAFB")
                cell.fill = PatternFill("solid", fgColor=shade)
                cell.alignment = Alignment(wrap_text=True, vertical="center" if heading else "top")
                lines = sum(1 + (len(s) * 2) // widths[col - 1] for s in _clean(value).splitlines())
                height = max(height, min(394, lines * 16 + 10))
            ws.row_dimensions[row].height = height

        put(headers, True)
        for values in rows:
            values = [_clean(v) for v in values]
            # Split rather than truncate at Excel's cell and row height limits.
            pieces = []
            for value, width in zip(values, widths):
                count = max(32, (width - 2) * 8)
                pieces.append(re.findall(r"(?:[^\n]{1," + str(count) + r"}\n?|\n)", value) or [""])
            for index in range(max(map(len, pieces))):
                put([p[index] if index < len(p) else "" for p in pieces])
        ws.auto_filter.ref = ws.dimensions

    sheet(
        "概览",
        ["专利智研", "内容"],
        [
            ("标题", title),
            ("导出时间", stamp),
            ("专利数量", len(docs)),
            ("消息数量", len(messages)),
            ("说明", _NOTE),
            ("长文本", "超长字段按原顺序分行保存。"),
        ],
        [20, 96],
    )
    if docs:
        sheet(
            "专利清单",
            [v for _, v in _META],
            [[d.get(k) for k, _ in _META] for d in docs],
            [24, 44, 32, 24, 17, 17, 22, 10, 36, 72, 48, 40],
        )
        sheet(
            "权利要求",
            ["公开号", "专利名称", "核验提示", "权利要求文本"],
            [
                (
                    d.get("number"),
                    d.get("title"),
                    "OCR 待核验" if d.get("ocr") else "请核对原件",
                    d.get("claims"),
                )
                for d in docs
            ],
            [24, 36, 20, 96],
        )
    if messages:
        sheet(
            "对话记录", ["来源", "正文"], [(_author(m), m.get("content")) for m in messages], [34, 104]
        )
        n = 0
        for msg in messages:
            for kind, body in _parsed(_text(msg.get("content"))):
                if kind == "table":
                    n += 1
                    widths = [min(68, max(15, int(168 * w))) for w in _widths(body)]
                    sheet(f"对照表 {n}", body[0], body[1:], widths)
    book.save(file)


def export(folder: Path, fmt: str, title: str, messages: list[dict], docs: list[dict]) -> Path:
    fmt = fmt.lower()
    if fmt not in {"md", "json", "pdf", "docx", "xlsx"}:
        raise ValueError("不支持的导出格式")
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    now = datetime.now()
    stamp = now.strftime("%Y-%m-%d %H:%M:%S")
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", title).strip(" .")[:56] or "报告"
    base = f"PatentMind_{now:%Y%m%d_%H%M%S}_{name}"
    n = 0
    while True:
        path = folder / (base + (f"_{n}" if n else "") + "." + fmt)
        try:
            file = path.open("xb")
            break
        except FileExistsError:
            n += 1
    try:
        with file:
            if fmt == "json":
                value = {"title": title, "exported": stamp, "messages": messages, "docs": docs}
                file.write(json.dumps(value, ensure_ascii=False, indent=2).encode("utf-8"))
            elif fmt == "md":
                file.write(_markdown(title, stamp, messages, docs).encode("utf-8"))
            elif fmt == "pdf":
                with _FONT_LOCK:
                    _pdf(file, title, stamp, messages, docs)
            elif fmt == "docx":
                _word(file, title, stamp, messages, docs)
            else:
                _excel(file, title, stamp, messages, docs)
    except Exception:
        path.unlink(missing_ok=True)
        raise
    return path
