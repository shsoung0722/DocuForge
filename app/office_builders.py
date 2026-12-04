import re
from pathlib import Path
from typing import Any, Dict, List


def _strip_tokens(text: str) -> str:
    if not text:
        return ""
    s = str(text)
    s = re.sub(r"\{\{(?:B|SUP|SUB|CHECK):(.*?)\}\}", r"\1", s)
    s = re.sub(r"\{\{FN:\d+\}\}", "", s)
    return s


def _has_check_token(text: str) -> bool:
    return bool(text and ("확인 필요" in str(text) or "{{CHECK:" in str(text)))


def build_xlsx_from_spec(spec: Dict[str, Any], output_path: Path) -> None:
    import openpyxl
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    wb = openpyxl.Workbook()
    ws_summary = wb.active
    ws_summary.title = "문서 요약 및 본문"

    header_fill = PatternFill("solid", fgColor="D9D9D9")
    title_fill = PatternFill("solid", fgColor="1E3A5F")
    yellow_fill = PatternFill("solid", fgColor="FFF2CC")
    thin_side = Side(border_style="thin", color="BFBFBF")
    border_all = Border(left=thin_side, right=thin_side, top=thin_side, bottom=thin_side)

    doc_title = _strip_tokens(spec.get("document_title") or "문서 출력")
    ws_summary.merge_cells("A1:F1")
    ws_summary["A1"] = doc_title
    ws_summary["A1"].font = Font(name="맑은 고딕", size=14, bold=True, color="FFFFFF")
    ws_summary["A1"].fill = title_fill
    ws_summary["A1"].alignment = Alignment(horizontal="center", vertical="center")
    ws_summary.row_dimensions[1].height = 30

    row_cursor = 3
    table_idx = 0

    for blk in spec.get("blocks") or []:
        btype = blk.get("type", "paragraph")
        if btype == "heading":
            lvl = int(blk.get("level", 1) or 1)
            txt = _strip_tokens(blk.get("text", ""))
            ws_summary.cell(row=row_cursor, column=1, value=txt).font = Font(
                name="맑은 고딕", size=12 if lvl == 1 else 11, bold=True
            )
            row_cursor += 1
        elif btype == "paragraph":
            txt = _strip_tokens(blk.get("text", ""))
            c = ws_summary.cell(row=row_cursor, column=1, value=txt)
            c.font = Font(name="맑은 고딕", size=10)
            c.alignment = Alignment(wrap_text=True)
            if _has_check_token(blk.get("text", "")):
                c.fill = yellow_fill
            row_cursor += 1
        elif btype == "bullets":
            for it in blk.get("items") or []:
                txt = "• " + _strip_tokens(str(it))
                c = ws_summary.cell(row=row_cursor, column=1, value=txt)
                c.font = Font(name="맑은 고딕", size=10)
                if _has_check_token(str(it)):
                    c.fill = yellow_fill
                row_cursor += 1
        elif btype == "table":
            table_idx += 1
            rows = blk.get("rows") or []
            # Write inline on summary sheet AND create dedicated sheet if large
            for r_i, r in enumerate(rows):
                col_c = 1
                for cell in r:
                    raw = cell.get("text", "") if isinstance(cell, dict) else str(cell)
                    if isinstance(raw, list):
                        raw = "\n".join(str(x) for x in raw)
                    clean = _strip_tokens(raw)
                    xl_c = ws_summary.cell(row=row_cursor, column=col_c, value=clean)
                    xl_c.font = Font(name="맑은 고딕", size=10, bold=(r_i == 0))
                    xl_c.border = border_all
                    xl_c.alignment = Alignment(
                        horizontal="center" if r_i == 0 else "left", vertical="center", wrap_text=True
                    )
                    if _has_check_token(raw):
                        xl_c.fill = yellow_fill
                    elif r_i == 0 or (isinstance(cell, dict) and cell.get("shaded")):
                        xl_c.fill = header_fill
                    col_c += max(1, int(cell.get("col_span", 1) or 1)) if isinstance(cell, dict) else 1
                row_cursor += 1
            row_cursor += 1

    # Auto-adjust column widths
    for col in ws_summary.columns:
        col_letter = get_column_letter(col[0].column)
        max_len = max((len(str(c.value or "").split("\n")[0]) for c in col[1:]), default=12)
        ws_summary.column_dimensions[col_letter].width = min(55, max(14, max_len + 6))

    output_path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(str(output_path))


def build_pptx_from_spec(spec: Dict[str, Any], output_path: Path) -> None:
    from pptx import Presentation
    from pptx.dml.color import RGBColor
    from pptx.util import Inches, Pt

    prs = Presentation()
    prs.slide_width = Inches(13.333)
    prs.slide_height = Inches(7.5)
    blank_layout = prs.slide_layouts[6]

    doc_title = _strip_tokens(spec.get("document_title") or "발표 요약 보고서")

    # Title Slide
    s0 = prs.slides.add_slide(blank_layout)
    tb = s0.shapes.add_textbox(Inches(1.0), Inches(2.6), Inches(11.3), Inches(2.0))
    tf = tb.text_frame
    tf.word_wrap = True
    p = tf.paragraphs[0]
    p.text = doc_title
    p.font.name = "맑은 고딕"
    p.font.size = Pt(32)
    p.font.bold = True
    p.font.color.rgb = RGBColor(0x1E, 0x3A, 0x5F)

    # Group blocks by level-1 or level-2 headings into slides
    slides_groups: List[Dict[str, Any]] = []
    cur_group: Dict[str, Any] = {"title": "개요", "items": []}
    for blk in spec.get("blocks") or []:
        btype = blk.get("type")
        if btype == "heading" and int(blk.get("level", 1) or 1) in (1, 2):
            if cur_group["items"]:
                slides_groups.append(cur_group)
            cur_group = {"title": _strip_tokens(blk.get("text", "")), "items": []}
        else:
            cur_group["items"].append(blk)
    if cur_group["items"]:
        slides_groups.append(cur_group)

    for grp in slides_groups[:25]:
        slide = prs.slides.add_slide(blank_layout)
        # Header bar
        h_box = slide.shapes.add_textbox(Inches(0.6), Inches(0.4), Inches(12.1), Inches(0.7))
        hp = h_box.text_frame.paragraphs[0]
        hp.text = grp["title"]
        hp.font.name = "맑은 고딕"
        hp.font.size = Pt(22)
        hp.font.bold = True
        hp.font.color.rgb = RGBColor(0x1E, 0x3A, 0x5F)

        y_top = 1.25
        for blk in grp["items"]:
            if y_top > 6.4:
                break
            btype = blk.get("type")
            if btype in ("heading", "paragraph", "bullets"):
                lines: List[str] = []
                if btype == "bullets":
                    lines = ["• " + _strip_tokens(str(x)) for x in (blk.get("items") or [])]
                else:
                    lines = [_strip_tokens(blk.get("text", ""))]
                joined = "\n".join(x for x in lines if x)
                if not joined:
                    continue
                box_h = min(6.8 - y_top, max(0.5, 0.38 * (len(joined) // 65 + len(lines))))
                b_shape = slide.shapes.add_textbox(Inches(0.7), Inches(y_top), Inches(11.9), Inches(box_h))
                btf = b_shape.text_frame
                btf.word_wrap = True
                bp = btf.paragraphs[0]
                bp.text = joined
                bp.font.name = "맑은 고딕"
                bp.font.size = Pt(13)
                if _has_check_token(joined):
                    bp.font.color.rgb = RGBColor(0xB4, 0x53, 0x09)
                    bp.font.bold = True
                y_top += box_h + 0.12

            elif btype == "table":
                rows = (blk.get("rows") or [])[:10]
                if not rows:
                    continue
                n_cols = max(1, len(rows[0]))
                t_h = min(6.8 - y_top, 0.36 * len(rows))
                t_shape = slide.shapes.add_table(
                    len(rows), n_cols, Inches(0.7), Inches(y_top), Inches(11.9), Inches(max(0.8, t_h))
                )
                for r_i, row in enumerate(rows):
                    for c_i in range(min(n_cols, len(row))):
                        cell = row[c_i]
                        raw = cell.get("text", "") if isinstance(cell, dict) else str(cell)
                        if isinstance(raw, list):
                            raw = " / ".join(str(x) for x in raw)
                        tc = t_shape.table.cell(r_i, c_i)
                        tc.text = _strip_tokens(raw)
                        for p_c in tc.text_frame.paragraphs:
                            p_c.font.name = "맑은 고딕"
                            p_c.font.size = Pt(10)
                            if r_i == 0:
                                p_c.font.bold = True
                y_top += max(0.9, t_h) + 0.2

    output_path.parent.mkdir(parents=True, exist_ok=True)
    prs.save(str(output_path))
