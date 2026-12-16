# -*- coding: utf-8 -*-
"""把 MES对接需求文档.md 转成同目录下的 .docx（与 docs 内其他文档样式一致）。"""
import os
import re

from docx import Document
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Pt, RGBColor

SRC = "/home/jyzn/Test_management_sw/docs/MES对接需求文档.md"
DST = "/home/jyzn/Test_management_sw/docs/MES对接需求文档.docx"
BLUE = RGBColor(0x1F, 0x5A, 0xA0)


def sf(run, size=10.5, bold=False, mono=False):
    name = "Consolas" if mono else "Microsoft YaHei"
    run.font.name = name
    run._element.rPr.rFonts.set(qn("w:eastAsia"), "Microsoft YaHei")
    run.font.size = Pt(size)
    run.font.bold = bold


def shade(cell, fill):
    tp = cell._tc.get_or_add_tcPr()
    sh = OxmlElement("w:shd")
    sh.set(qn("w:val"), "clear")
    sh.set(qn("w:color"), "auto")
    sh.set(qn("w:fill"), fill)
    tp.append(sh)


def add_table(doc, headers, rows):
    t = doc.add_table(rows=1 + len(rows), cols=len(headers))
    t.alignment = WD_TABLE_ALIGNMENT.CENTER
    t.style = "Table Grid"
    t.autofit = True
    for i, h in enumerate(headers):
        c = t.rows[0].cells[i]
        c.text = ""
        p = c.paragraphs[0]
        p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        r = p.add_run(h)
        sf(r, 9, True)
        r.font.color.rgb = RGBColor(0xFF, 0xFF, 0xFF)
        shade(c, "1F5AA0")
    for ri, row in enumerate(rows):
        for ci, val in enumerate(row):
            if ci >= len(t.rows[ri + 1].cells):
                continue
            c = t.rows[ri + 1].cells[ci]
            c.text = ""
            p = c.paragraphs[0]
            p.paragraph_format.space_after = Pt(0)
            r = p.add_run(val)
            sf(r, 9)
            if ri % 2 == 1:
                shade(c, "F0F4FA")
    return t


def add_code(doc, lines):
    for ln in lines:
        p = doc.add_paragraph()
        pf = p.paragraph_format
        pf.left_indent = Cm(0.5)
        pf.space_before = Pt(0)
        pf.space_after = Pt(0)
        pf.line_spacing = 1.0
        r = p.add_run(ln if ln else " ")
        sf(r, 8.5, mono=True)
        r.font.color.rgb = RGBColor(0x22, 0x22, 0x22)


def split_row(line):
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|"):
        s = s[:-1]
    cells = []
    cur, in_code = "", False
    for ch in s:
        if ch == "`":
            in_code = not in_code
            cur += ch
        elif ch == "|" and not in_code:
            cells.append(cur.strip())
            cur = ""
        else:
            cur += ch
    cells.append(cur.strip())
    return cells


def clean(text):
    text = text.replace("**", "").replace("<br>", " ")
    text = re.sub(r"`([^`]*)`", r"\1", text)
    return text.strip()


def main():
    with open(SRC, encoding="utf-8") as f:
        lines = f.read().split("\n")

    doc = Document()
    st = doc.styles["Normal"]
    st.font.name = "Microsoft YaHei"
    st.font.size = Pt(10.5)
    st.element.rPr.rFonts.set(qn("w:eastAsia"), "Microsoft YaHei")

    # 封面
    for _ in range(6):
        doc.add_paragraph()
    p = doc.add_paragraph()
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    r = p.add_run("产线测试软件（EOL）")
    r.font.size = Pt(26)
    r.font.bold = True
    r.font.color.rgb = BLUE
    sf(r, 26, True)

    p = doc.add_paragraph()
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    r = p.add_run("与 MES 生产系统对接需求文档")
    sf(r, 30, True)
    r.font.color.rgb = BLUE

    p = doc.add_paragraph()
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    r = p.add_run("\n\n版本：V1.1\n日期：2026-12-07\n编制依据：~/Test_management_sw 现有实现")
    sf(r, 12)
    doc.add_page_break()

    i = 0
    total = len(lines)
    while i < total:
        line = lines[i]
        s = line.strip()

        # 代码块
        if s.startswith("```"):
            i += 1
            buf = []
            while i < total and not lines[i].strip().startswith("```"):
                buf.append(lines[i])
                i += 1
            add_code(doc, buf)
            doc.add_paragraph()
            i += 1
            continue

        # 表格
        if s.startswith("|") and i + 1 < total and re.match(r"^\|[\s\-:|]+\|?$", lines[i + 1].strip()):
            headers = [clean(c) for c in split_row(line)]
            i += 2
            rows = []
            while i < total and lines[i].strip().startswith("|"):
                rows.append([clean(c) for c in split_row(lines[i])])
                i += 1
            add_table(doc, headers, rows)
            doc.add_paragraph()
            continue

        if s == "---":
            i += 1
            continue

        m = re.match(r"^(#{1,4})\s+(.*)$", s)
        if m:
            lvl = len(m.group(1))
            text = clean(m.group(2))
            if lvl == 1:
                doc.add_page_break()
                h = doc.add_heading("", level=1)
            else:
                h = doc.add_heading("", level=min(lvl - 1, 4))
            r = h.add_run(text)
            sf(r, {1: 18, 2: 15, 3: 13, 4: 11.5}.get(lvl, 11), True)
            r.font.color.rgb = BLUE
            i += 1
            continue

        if not s:
            i += 1
            continue

        # 列表
        m = re.match(r"^(\s*)([-*]|\d+[.)])\s+(.*)$", line)
        if m:
            indent = len(m.group(1)) // 2
            bullet = m.group(2)
            text = clean(m.group(3))
            p = doc.add_paragraph()
            pf = p.paragraph_format
            pf.left_indent = Cm(0.6 + 0.6 * indent)
            pf.space_after = Pt(2)
            mark = "· " if bullet in ("-", "*") else bullet + " "
            r = p.add_run(mark + text)
            sf(r, 10.5)
            i += 1
            continue

        # 引用
        if s.startswith(">"):
            p = doc.add_paragraph()
            p.paragraph_format.left_indent = Cm(0.6)
            r = p.add_run(clean(s.lstrip("> ").strip()))
            sf(r, 10)
            r.font.italic = True
            r.font.color.rgb = RGBColor(0x44, 0x44, 0x44)
            i += 1
            continue

        p = doc.add_paragraph()
        p.paragraph_format.space_after = Pt(4)
        p.paragraph_format.first_line_indent = Cm(0)
        r = p.add_run(clean(s))
        sf(r, 10.5)
        i += 1

    doc.save(DST)
    print("saved:", DST, os.path.getsize(DST), "bytes")


if __name__ == "__main__":
    main()
