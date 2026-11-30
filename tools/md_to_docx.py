# -*- coding: utf-8 -*-
"""md_to_docx.py —— 把 docs/分享测试须知.md 转成可直接发给同事的 Word 文档。

用途：同事不一定装 Markdown 阅读器，微信/邮件里发 .docx 更稳。本文档只做格式搬运，
      内容以 md 为准（md 改了重跑一次即可）。

用法：
    <python> tools/md_to_docx.py                       # 默认 md -> docs/启程-分享测试须知.docx
    <python> tools/md_to_docx.py --src docs/分享测试须知.md --dst docs/启程-分享测试须知.docx

约定：
    - 依赖 python-docx（DSH 运行环境自带；项目运行时不引入第三方依赖）。
    - 支持：# / ## / ### 标题、普通段落、无序列表（- ）、有序列表（1. ）、引用块（> ）、
      代码块（```）、表格（| a | b |）、行内 `code` 与 **粗体**。
    - 本脚本只做「写」，不读口令；文档里出现「口令」二字只可能是「单独发送」这类说明。
"""
import argparse
import os
import re
import sys

sys.stdout.reconfigure(encoding="utf-8")

try:
    from docx import Document
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.oxml.ns import qn
    from docx.shared import Pt, RGBColor
except ImportError:  # pragma: no cover - 运行时兜底
    print("缺少 python-docx，无法生成 docx。", file=sys.stderr)
    raise SystemExit(2)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_SRC = os.path.join(ROOT, "docs", "分享测试须知.md")
DEFAULT_DST = os.path.join(ROOT, "docs", "启程-分享测试须知.docx")

INLINE = re.compile(r"(\*\*[^*]+\*\*|`[^`]+`)")
BULLET = re.compile(r"^\s*[-*]\s+(.*)$")
ORDERED = re.compile(r"^\s*(\d+)\.\s+(.*)$")
TABLE_SEP = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$")


def _set_east_asian(doc):
    """中文字体：正文用宋体，标题用黑体，避免 Word 默认西文字体渲染中文发虚。"""
    style = doc.styles["Normal"]
    style.font.name = "宋体"
    style.font.size = Pt(10.5)
    style.element.rPr.rFonts.set(qn("w:eastAsia"), "宋体")
    for name in ("Title", "Heading 1", "Heading 2", "Heading 3"):
        st = doc.styles[name]
        st.font.name = "黑体"
        st.element.rPr.rFonts.set(qn("w:eastAsia"), "黑体")


def _add_inline(par, text):
    """行内 **粗体** 与 `代码`：粗体用加粗，代码用等宽字体 + 浅灰。"""
    for piece in INLINE.split(text):
        if not piece:
            continue
        if piece.startswith("**") and piece.endswith("**") and len(piece) > 4:
            run = par.add_run(piece[2:-2])
            run.bold = True
        elif piece.startswith("`") and piece.endswith("`") and len(piece) > 2:
            run = par.add_run(piece[1:-1])
            run.font.name = "Consolas"
            run.font.size = Pt(9.5)
            run.font.color.rgb = RGBColor(0x33, 0x33, 0x33)
        else:
            par.add_run(piece)


def _split_row(line):
    cells = line.strip()
    if cells.startswith("|"):
        cells = cells[1:]
    if cells.endswith("|"):
        cells = cells[:-1]
    return [c.strip() for c in cells.split("|")]


def convert(src, dst):
    with open(src, encoding="utf-8") as fp:
        lines = fp.read().splitlines()

    doc = Document()
    _set_east_asian(doc)
    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        stripped = line.strip()

        # 代码块
        if stripped.startswith("```"):
            i += 1
            buf = []
            while i < n and not lines[i].strip().startswith("```"):
                buf.append(lines[i])
                i += 1
            i += 1
            par = doc.add_paragraph()
            par.paragraph_format.left_indent = Pt(12)
            par.paragraph_format.space_before = Pt(6)
            par.paragraph_format.space_after = Pt(6)
            run = par.add_run("\n".join(buf))
            run.font.name = "Consolas"
            run.font.size = Pt(10)
            continue

        # 表格
        if stripped.startswith("|") and i + 1 < n and TABLE_SEP.match(lines[i + 1]):
            header = _split_row(line)
            i += 2
            rows = []
            while i < n and lines[i].strip().startswith("|"):
                rows.append(_split_row(lines[i]))
                i += 1
            table = doc.add_table(rows=1, cols=len(header))
            table.style = "Table Grid"
            for c, text in enumerate(header):
                cell = table.rows[0].cells[c]
                cell.text = ""
                run = cell.paragraphs[0].add_run(text)
                run.bold = True
            for row in rows:
                cells = table.add_row().cells
                for c in range(len(header)):
                    text = row[c] if c < len(row) else ""
                    cells[c].text = ""
                    _add_inline(cells[c].paragraphs[0], text)
            doc.add_paragraph()
            continue

        # 标题
        m = re.match(r"^(#{1,4})\s+(.*)$", stripped)
        if m:
            level = len(m.group(1))
            heading = doc.add_heading(level=min(level, 3) if level > 1 else 0)
            _add_inline(heading, m.group(2))
            i += 1
            continue

        # 引用块
        if stripped.startswith(">"):
            buf = []
            while i < n and lines[i].strip().startswith(">"):
                buf.append(lines[i].strip()[1:].strip())
                i += 1
            par = doc.add_paragraph()
            par.paragraph_format.left_indent = Pt(14)
            run = par.add_run("｜ ".join(x for x in buf if x))
            run.italic = True
            run.font.color.rgb = RGBColor(0x55, 0x55, 0x55)
            continue

        # 无序列表
        m = BULLET.match(line)
        if m:
            par = doc.add_paragraph(style="List Bullet")
            _add_inline(par, m.group(1))
            i += 1
            continue

        # 有序列表
        m = ORDERED.match(line)
        if m:
            par = doc.add_paragraph(style="List Number")
            _add_inline(par, m.group(2))
            i += 1
            continue

        # 空行 / 分隔线
        if not stripped or re.match(r"^-{3,}$", stripped):
            i += 1
            continue

        # 普通段落
        par = doc.add_paragraph()
        _add_inline(par, stripped)
        i += 1

    # 页脚：来源与不含口令声明
    footer = doc.sections[0].footer.paragraphs[0]
    footer.text = "本文由 docs/分享测试须知.md 生成；口令单独发送，本文不含口令明文。"
    footer.alignment = WD_ALIGN_PARAGRAPH.CENTER
    for run in footer.runs:
        run.font.size = Pt(8)
        run.font.color.rgb = RGBColor(0x88, 0x88, 0x88)

    os.makedirs(os.path.dirname(os.path.abspath(dst)), exist_ok=True)
    doc.save(dst)
    return dst


def main(argv=None):
    ap = argparse.ArgumentParser(description="把分享测试须知 md 转成 docx")
    ap.add_argument("--src", default=DEFAULT_SRC, help="源 Markdown（默认 docs/分享测试须知.md）")
    ap.add_argument("--dst", default=DEFAULT_DST, help="目标 docx（默认 docs/启程-分享测试须知.docx）")
    args = ap.parse_args(argv)
    if not os.path.isfile(args.src):
        print("源文件不存在：%s" % args.src, file=sys.stderr)
        return 1
    out = convert(args.src, args.dst)
    print("已生成：%s（%d 字节）" % (out, os.path.getsize(out)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())