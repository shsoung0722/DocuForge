from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Tuple

from lxml import etree

W_URI = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
A_URI = "http://schemas.openxmlformats.org/drawingml/2006/main"
W = f"{{{W_URI}}}"
A = f"{{{A_URI}}}"

# Scientific/pharma units that must NOT be stripped as heading numbers when following a decimal (e.g., "1.5 L 배치")
_UNIT_GUARD_RE = re.compile(
    r"^(?:µm|um|mm|cm|m|mg|g|kg|mL|L|bar|psi|kPa|%|°C|℃|min|hr|h|rpm|IU|EU|CFU|pH|x|×|배|차|년|월|일)(?:[/\s,.)\]]|$)"
)
_NUM_WITH_PUNCT_RE = re.compile(r"^\s*([1-9]\d*(?:\.\d+){0,3})[.)]\s+(.+)$")
_NUM_DOTTED_RE = re.compile(r"^\s*([1-9]\d*(?:\.\d+){1,3})\s+(.+)$")


def _w_el(tag: str, **attrs: str) -> etree._Element:
    el = etree.Element(f"{W}{tag}")
    for k, v in attrs.items():
        el.set(f"{W}{k}", str(v))
    return el


def strip_leading_heading_number(text: str, level: int = 1) -> str:
    """
    Strip manual leading numbers (e.g. '1. ', '1.2 ', '1.2.3.4. ') from headings
    because Heading1~4 styles use Word automatic multi-level numbering.
    Protects scientific/pharma measurements like '0.22 µm 필터' or '1.5 L 배치'.
    """
    if not text:
        return ""
    s = str(text).strip()
    m = _NUM_WITH_PUNCT_RE.match(s)
    if m:
        rest = m.group(2).strip()
        if not _UNIT_GUARD_RE.match(rest):
            return rest
    m2 = _NUM_DOTTED_RE.match(s)
    if m2:
        rest = m2.group(2).strip()
        if not _UNIT_GUARD_RE.match(rest):
            return rest
    return s


@dataclass
class DesignTokens:
    font_east_asia: str = "맑은 고딕"
    font_ascii: str = "Arial"
    accent_color: str = "000000"
    table_header_fill: str = "D9D9D9"
    body_sz_half_pt: int = 20
    content_width_dxa: int = 9355


def extract_design_tokens(tmp_dir: Path) -> DesignTokens:
    """
    Extract high-level design tokens (fonts and last body sectPr content width)
    from the unpacked template, resolving theme1.xml fallbacks.
    Text color and body font size remain uniformly black and 10pt (20 half-pt).
    """
    tokens = DesignTokens()

    # 1. Theme fallbacks
    theme_ea: Optional[str] = None
    theme_ascii: Optional[str] = None
    theme_path = tmp_dir / "word" / "theme" / "theme1.xml"
    if theme_path.exists():
        try:
            t_root = etree.parse(str(theme_path)).getroot()
            minor = t_root.find(f".//{A}fontScheme/{A}minorFont")
            if minor is not None:
                latin = minor.find(f"{A}latin")
                if latin is not None and latin.get("typeface"):
                    theme_ascii = latin.get("typeface")
                ea = minor.find(f"{A}ea")
                if ea is not None and ea.get("typeface"):
                    theme_ea = ea.get("typeface")
                else:
                    for f_el in minor.findall(f"{A}font"):
                        if f_el.get("script") in ("Hang", "Kore") and f_el.get("typeface"):
                            theme_ea = f_el.get("typeface")
                            break
        except Exception:
            pass

    # 2. styles.xml font inspection
    styles_path = tmp_dir / "word" / "styles.xml"
    if styles_path.exists():
        try:
            st_root = etree.parse(str(styles_path)).getroot()
            ea_counts: Counter[str] = Counter()
            ascii_counts: Counter[str] = Counter()

            for rf in st_root.findall(f".//{W}rFonts"):
                ea = rf.get(f"{W}eastAsia")
                asc = rf.get(f"{W}ascii") or rf.get(f"{W}hAnsi")
                if ea and not ea.startswith("theme"):
                    ea_counts[ea] += 1
                if asc and not asc.startswith("theme"):
                    ascii_counts[asc] += 1

            # Prefer Normal style font if explicitly set
            normal_rf = None
            for s in st_root.findall(f"{W}style"):
                nm = s.find(f"{W}name")
                if nm is not None and (nm.get(f"{W}val") or "").strip().lower() == "normal":
                    normal_rf = s.find(f"{W}rPr/{W}rFonts")
                    break

            if normal_rf is not None and normal_rf.get(f"{W}eastAsia"):
                tokens.font_east_asia = normal_rf.get(f"{W}eastAsia") or tokens.font_east_asia
            elif ea_counts:
                tokens.font_east_asia = ea_counts.most_common(1)[0][0]
            elif theme_ea:
                tokens.font_east_asia = theme_ea

            if normal_rf is not None and (normal_rf.get(f"{W}ascii") or normal_rf.get(f"{W}hAnsi")):
                tokens.font_ascii = (
                    normal_rf.get(f"{W}ascii") or normal_rf.get(f"{W}hAnsi") or tokens.font_ascii
                )
            elif ascii_counts:
                tokens.font_ascii = ascii_counts.most_common(1)[0][0]
            elif theme_ascii:
                tokens.font_ascii = theme_ascii
        except Exception:
            pass

    # 3. Last body sectPr content width
    doc_path = tmp_dir / "word" / "document.xml"
    if doc_path.exists():
        try:
            d_root = etree.parse(str(doc_path)).getroot()
            body = d_root.find(f"./{W}body")
            if body is not None:
                sect_pr = body.find(f"./{W}sectPr")
                if sect_pr is not None:
                    pg_sz = sect_pr.find(f"{W}pgSz")
                    pg_mar = sect_pr.find(f"{W}pgMar")
                    if pg_sz is not None and pg_mar is not None:
                        w_val = int(pg_sz.get(f"{W}w") or 11906)
                        l_val = int(pg_mar.get(f"{W}left") or 1276)
                        r_val = int(pg_mar.get(f"{W}right") or 1275)
                        cw = w_val - l_val - r_val
                        if 5000 <= cw <= 15000:
                            tokens.content_width_dxa = cw
        except Exception:
            pass

    return tokens


def _make_rfonts(tokens: DesignTokens) -> etree._Element:
    return _w_el(
        "rFonts",
        ascii=tokens.font_ascii,
        eastAsia=tokens.font_east_asia,
        hAnsi=tokens.font_ascii,
        cs=tokens.font_ascii,
    )


def _make_style(
    style_id: str,
    stype: str,
    name: str,
    *,
    is_default: bool = False,
    based_on: Optional[str] = None,
    next_style: Optional[str] = None,
    ui_priority: Optional[int] = None,
    q_format: bool = False,
    p_pr: Optional[etree._Element] = None,
    r_pr: Optional[etree._Element] = None,
    tbl_pr: Optional[etree._Element] = None,
) -> etree._Element:
    s = _w_el("style", type=stype, styleId=style_id)
    if is_default:
        s.set(f"{W}default", "1")
    s.append(_w_el("name", val=name))
    if based_on:
        s.append(_w_el("basedOn", val=based_on))
    if next_style:
        s.append(_w_el("next", val=next_style))
    if ui_priority is not None:
        s.append(_w_el("uiPriority", val=str(ui_priority)))
    if q_format:
        s.append(_w_el("qFormat"))
    if p_pr is not None:
        s.append(p_pr)
    if r_pr is not None:
        s.append(r_pr)
    if tbl_pr is not None:
        s.append(tbl_pr)
    return s


def build_canonical_styles_xml(tokens: DesignTokens) -> etree._Element:
    """
    Build a clean-slate canonical word/styles.xml with:
    - 4 required w:default="1" system styles (Normal, DefaultParagraphFont, TableNormal, NoList)
    - 12 qFormat gallery styles for clean Word editing
    - Essential auxiliary styles (TableGrid, TOC1, TOCHeading, Hyperlink, Header, Footer, FootnoteText, FootnoteReference)
    """
    root = etree.Element(f"{W}styles", nsmap={"w": W_URI})

    bsz = tokens.body_sz_half_pt

    # docDefaults
    doc_def = _w_el("docDefaults")
    r_def = _w_el("rPrDefault")
    r_def_rpr = _w_el("rPr")
    r_def_rpr.append(_make_rfonts(tokens))
    r_def_rpr.append(_w_el("sz", val=str(bsz)))
    r_def_rpr.append(_w_el("szCs", val=str(bsz)))
    r_def_rpr.append(_w_el("lang", val="en-US", eastAsia="ko-KR"))
    r_def.append(r_def_rpr)
    doc_def.append(r_def)

    p_def = _w_el("pPrDefault")
    p_def_ppr = _w_el("pPr")
    p_def_ppr.append(_w_el("spacing", after="80", line="276", lineRule="auto"))
    p_def.append(p_def_ppr)
    doc_def.append(p_def)
    root.append(doc_def)

    # 1. Normal (default paragraph) [Gallery #1] - uniform 10pt black
    normal_ppr = _w_el("pPr")
    normal_ppr.append(_w_el("widowControl"))
    normal_rpr = _w_el("rPr")
    normal_rpr.append(_make_rfonts(tokens))
    normal_rpr.append(_w_el("color", val="000000"))
    normal_rpr.append(_w_el("sz", val=str(bsz)))
    normal_rpr.append(_w_el("szCs", val=str(bsz)))
    root.append(
        _make_style(
            "Normal",
            "paragraph",
            "Normal",
            is_default=True,
            ui_priority=0,
            q_format=True,
            p_pr=normal_ppr,
            r_pr=normal_rpr,
        )
    )

    # 2. DefaultParagraphFont (default character)
    root.append(
        _make_style(
            "DefaultParagraphFont",
            "character",
            "Default Paragraph Font",
            is_default=True,
            ui_priority=1,
        )
    )

    # 3. TableNormal (default table - borderless)
    tn_tblpr = _w_el("tblPr")
    tn_tblpr.append(_w_el("tblInd", w="0", type="dxa"))
    tn_mar = _w_el("tblCellMar")
    tn_mar.append(_w_el("top", w="40", type="dxa"))
    tn_mar.append(_w_el("left", w="80", type="dxa"))
    tn_mar.append(_w_el("bottom", w="40", type="dxa"))
    tn_mar.append(_w_el("right", w="80", type="dxa"))
    tn_tblpr.append(tn_mar)
    root.append(
        _make_style(
            "TableNormal",
            "table",
            "Normal Table",
            is_default=True,
            ui_priority=99,
            tbl_pr=tn_tblpr,
        )
    )

    # 4. NoList (default numbering)
    root.append(
        _make_style(
            "NoList",
            "numbering",
            "No List",
            is_default=True,
            ui_priority=99,
        )
    )

    # 5. TableGrid (bordered data tables - crisp black borders)
    tg_tblpr = _w_el("tblPr")
    tg_bdr = _w_el("tblBorders")
    for bside in ("top", "left", "bottom", "right", "insideH", "insideV"):
        tg_bdr.append(_w_el(bside, val="single", sz="4", space="0", color="000000"))
    tg_tblpr.append(tg_bdr)
    tg_mar = _w_el("tblCellMar")
    tg_mar.append(_w_el("top", w="60", type="dxa"))
    tg_mar.append(_w_el("left", w="100", type="dxa"))
    tg_mar.append(_w_el("bottom", w="60", type="dxa"))
    tg_mar.append(_w_el("right", w="100", type="dxa"))
    tg_tblpr.append(tg_mar)
    root.append(
        _make_style(
            "TableGrid",
            "table",
            "Table Grid",
            based_on="TableNormal",
            ui_priority=59,
            tbl_pr=tg_tblpr,
        )
    )

    # 6. Heading1 [Gallery #2] - 10pt Bold Black
    h1_ppr = _w_el("pPr")
    h1_ppr.append(_w_el("keepNext"))
    h1_ppr.append(_w_el("keepLines"))
    h1_num = _w_el("numPr")
    h1_num.append(_w_el("ilvl", val="0"))
    h1_num.append(_w_el("numId", val="1"))
    h1_ppr.append(h1_num)
    h1_ppr.append(_w_el("spacing", before="200", after="100"))
    h1_ppr.append(_w_el("outlineLvl", val="0"))
    h1_rpr = _w_el("rPr")
    h1_rpr.append(_w_el("b"))
    h1_rpr.append(_w_el("bCs"))
    h1_rpr.append(_w_el("color", val="000000"))
    h1_rpr.append(_w_el("sz", val=str(bsz)))
    h1_rpr.append(_w_el("szCs", val=str(bsz)))
    root.append(
        _make_style(
            "Heading1",
            "paragraph",
            "heading 1",
            based_on="Normal",
            next_style="DFBody1",
            ui_priority=9,
            q_format=True,
            p_pr=h1_ppr,
            r_pr=h1_rpr,
        )
    )

    # 7. Heading2 [Gallery #3] - 10pt Bold Black
    h2_ppr = _w_el("pPr")
    h2_ppr.append(_w_el("keepNext"))
    h2_ppr.append(_w_el("keepLines"))
    h2_num = _w_el("numPr")
    h2_num.append(_w_el("ilvl", val="1"))
    h2_num.append(_w_el("numId", val="1"))
    h2_ppr.append(h2_num)
    h2_ppr.append(_w_el("spacing", before="160", after="80"))
    h2_ppr.append(_w_el("outlineLvl", val="1"))
    h2_rpr = _w_el("rPr")
    h2_rpr.append(_w_el("b"))
    h2_rpr.append(_w_el("bCs"))
    h2_rpr.append(_w_el("sz", val=str(bsz)))
    h2_rpr.append(_w_el("szCs", val=str(bsz)))
    root.append(
        _make_style(
            "Heading2",
            "paragraph",
            "heading 2",
            based_on="Normal",
            next_style="DFBody2",
            ui_priority=9,
            q_format=True,
            p_pr=h2_ppr,
            r_pr=h2_rpr,
        )
    )

    # 8. Heading3 [Gallery #4] - 10pt Regular Black, justified (clause/body style)
    h3_ppr = _w_el("pPr")
    h3_num = _w_el("numPr")
    h3_num.append(_w_el("ilvl", val="2"))
    h3_num.append(_w_el("numId", val="1"))
    h3_ppr.append(h3_num)
    h3_ppr.append(_w_el("spacing", before="80", after="60"))
    h3_ppr.append(_w_el("jc", val="both"))
    h3_ppr.append(_w_el("outlineLvl", val="2"))
    h3_rpr = _w_el("rPr")
    h3_rpr.append(_w_el("sz", val=str(bsz)))
    h3_rpr.append(_w_el("szCs", val=str(bsz)))
    root.append(
        _make_style(
            "Heading3",
            "paragraph",
            "heading 3",
            based_on="Normal",
            next_style="DFBody3",
            ui_priority=9,
            q_format=True,
            p_pr=h3_ppr,
            r_pr=h3_rpr,
        )
    )

    # 8b. Heading4 [Gallery #4b] - 10pt Regular Black, justified (1.1.1.1. clause/body style)
    h4_ppr = _w_el("pPr")
    h4_num = _w_el("numPr")
    h4_num.append(_w_el("ilvl", val="3"))
    h4_num.append(_w_el("numId", val="1"))
    h4_ppr.append(h4_num)
    h4_ppr.append(_w_el("spacing", before="60", after="40"))
    h4_ppr.append(_w_el("jc", val="both"))
    h4_ppr.append(_w_el("outlineLvl", val="3"))
    h4_rpr = _w_el("rPr")
    h4_rpr.append(_w_el("sz", val=str(bsz)))
    h4_rpr.append(_w_el("szCs", val=str(bsz)))
    root.append(
        _make_style(
            "Heading4",
            "paragraph",
            "heading 4",
            based_on="Normal",
            next_style="DFBody4",
            ui_priority=9,
            q_format=True,
            p_pr=h4_ppr,
            r_pr=h4_rpr,
        )
    )

    # 9-12. DFBody1 / DFBody2 / DFBody3 / DFBody4 [Gallery]
    # Aligned exactly with the text start after parent heading number (360 / 840 / 1500 / 2340 dxa)
    for idx, (sid, sname, ind_l, after_sp) in enumerate(
        (
            ("DFBody1", "본문 1", "360", "100"),
            ("DFBody2", "본문 2", "840", "80"),
            ("DFBody3", "본문 3", "1500", "60"),
            ("DFBody4", "본문 4", "2340", "60"),
        ),
        start=10,
    ):
        bp = _w_el("pPr")
        bp.append(_w_el("spacing", after=after_sp))
        bp.append(_w_el("ind", left=ind_l))
        bp.append(_w_el("jc", val="both"))
        root.append(
            _make_style(
                sid,
                "paragraph",
                sname,
                based_on="Normal",
                next_style=sid,
                ui_priority=idx,
                q_format=True,
                p_pr=bp,
            )
        )

    # 12-13. DFBulletDot / DFBulletDash [Gallery #8, #9]
    for idx, (sid, sname, nid) in enumerate(
        (("DFBulletDot", "목록 (점)", "2"), ("DFBulletDash", "목록 (대시)", "3")),
        start=15,
    ):
        lp = _w_el("pPr")
        lnp = _w_el("numPr")
        lnp.append(_w_el("ilvl", val="0"))
        lnp.append(_w_el("numId", val=nid))
        lp.append(lnp)
        lp.append(_w_el("spacing", after="60"))
        root.append(
            _make_style(
                sid,
                "paragraph",
                sname,
                based_on="Normal",
                next_style=sid,
                ui_priority=idx,
                q_format=True,
                p_pr=lp,
            )
        )

    # 14. DFCaption [Gallery] - 10pt Bold, flush left (ind=0) to match full-width tables
    cap_ppr = _w_el("pPr")
    cap_ppr.append(_w_el("keepNext"))
    cap_ppr.append(_w_el("spacing", before="120", after="60"))
    cap_ppr.append(_w_el("ind", left="0"))
    cap_rpr = _w_el("rPr")
    cap_rpr.append(_w_el("b"))
    cap_rpr.append(_w_el("bCs"))
    cap_rpr.append(_w_el("sz", val=str(bsz)))
    cap_rpr.append(_w_el("szCs", val=str(bsz)))
    root.append(
        _make_style(
            "DFCaption",
            "paragraph",
            "캡션",
            based_on="Normal",
            next_style="DFBody2",
            ui_priority=20,
            q_format=True,
            p_pr=cap_ppr,
            r_pr=cap_rpr,
        )
    )

    # 15. DFTableHeader [Gallery #11] - 10pt Bold
    th_ppr = _w_el("pPr")
    th_ppr.append(_w_el("spacing", before="40", after="40", line="240", lineRule="auto"))
    th_ppr.append(_w_el("jc", val="center"))
    th_rpr = _w_el("rPr")
    th_rpr.append(_w_el("b"))
    th_rpr.append(_w_el("bCs"))
    th_rpr.append(_w_el("sz", val=str(bsz)))
    th_rpr.append(_w_el("szCs", val=str(bsz)))
    root.append(
        _make_style(
            "DFTableHeader",
            "paragraph",
            "표 머리글",
            based_on="Normal",
            ui_priority=21,
            q_format=True,
            p_pr=th_ppr,
            r_pr=th_rpr,
        )
    )

    # 16. DFTableCell [Gallery #12] - 10pt, default center
    tc_ppr = _w_el("pPr")
    tc_ppr.append(_w_el("spacing", before="40", after="40", line="240", lineRule="auto"))
    tc_ppr.append(_w_el("jc", val="center"))
    tc_rpr = _w_el("rPr")
    tc_rpr.append(_w_el("sz", val=str(bsz)))
    tc_rpr.append(_w_el("szCs", val=str(bsz)))
    root.append(
        _make_style(
            "DFTableCell",
            "paragraph",
            "표 본문",
            based_on="Normal",
            ui_priority=22,
            q_format=True,
            p_pr=tc_ppr,
            r_pr=tc_rpr,
        )
    )

    # 17. DFAttachment (centered 10pt Bold black, new page, level-1 TOC entry)
    att_ppr = _w_el("pPr")
    att_ppr.append(_w_el("keepNext"))
    att_ppr.append(_w_el("pageBreakBefore"))
    att_ppr.append(_w_el("spacing", before="0", after="160"))
    att_ppr.append(_w_el("jc", val="center"))
    att_ppr.append(_w_el("outlineLvl", val="0"))
    att_rpr = _w_el("rPr")
    att_rpr.append(_w_el("b"))
    att_rpr.append(_w_el("bCs"))
    att_rpr.append(_w_el("color", val="000000"))
    att_rpr.append(_w_el("sz", val=str(bsz)))
    att_rpr.append(_w_el("szCs", val=str(bsz)))
    root.append(
        _make_style(
            "DFAttachment",
            "paragraph",
            "첨부 제목",
            based_on="Normal",
            next_style="DFBody1",
            ui_priority=23,
            p_pr=att_ppr,
            r_pr=att_rpr,
        )
    )

    # 18. TOC1 (auxiliary) - 10pt
    toc1_ppr = _w_el("pPr")
    tabs = _w_el("tabs")
    tabs.append(_w_el("tab", val="right", leader="dot", pos=str(tokens.content_width_dxa)))
    toc1_ppr.append(tabs)
    toc1_ppr.append(_w_el("spacing", before="40", after="60"))
    root.append(
        _make_style(
            "TOC1",
            "paragraph",
            "toc 1",
            based_on="Normal",
            next_style="Normal",
            ui_priority=39,
            p_pr=toc1_ppr,
        )
    )

    # 19. TOCHeading (auxiliary) - 10pt Bold
    thdr_ppr = _w_el("pPr")
    thdr_ppr.append(_w_el("keepNext"))
    thdr_ppr.append(_w_el("spacing", before="0", after="200"))
    thdr_ppr.append(_w_el("jc", val="center"))
    thdr_rpr = _w_el("rPr")
    thdr_rpr.append(_w_el("b"))
    thdr_rpr.append(_w_el("bCs"))
    thdr_rpr.append(_w_el("sz", val=str(bsz)))
    thdr_rpr.append(_w_el("szCs", val=str(bsz)))
    root.append(
        _make_style(
            "TOCHeading",
            "paragraph",
            "TOC Heading",
            based_on="Normal",
            next_style="Normal",
            ui_priority=39,
            p_pr=thdr_ppr,
            r_pr=thdr_rpr,
        )
    )

    # 20. Hyperlink (for TOC \h entries: clean black, no underline)
    hl_rpr = _w_el("rPr")
    hl_rpr.append(_w_el("color", val="auto"))
    hl_rpr.append(_w_el("u", val="none"))
    root.append(
        _make_style(
            "Hyperlink",
            "character",
            "Hyperlink",
            based_on="DefaultParagraphFont",
            ui_priority=99,
            r_pr=hl_rpr,
        )
    )

    # 21-22. Header / Footer
    for sid, sname in (("Header", "header"), ("Footer", "footer")):
        hf_ppr = _w_el("pPr")
        hf_ppr.append(_w_el("spacing", after="0", line="240", lineRule="auto"))
        hf_rpr = _w_el("rPr")
        hf_rpr.append(_w_el("sz", val=str(max(14, bsz - 2))))
        hf_rpr.append(_w_el("szCs", val=str(max(14, bsz - 2))))
        root.append(
            _make_style(
                sid,
                "paragraph",
                sname,
                based_on="Normal",
                ui_priority=99,
                p_pr=hf_ppr,
                r_pr=hf_rpr,
            )
        )

    # 23-24. FootnoteText (8pt = 16 half-pt) / FootnoteReference
    ft_ppr = _w_el("pPr")
    ft_ppr.append(_w_el("spacing", before="0", after="40", line="240", lineRule="auto"))
    ft_rpr = _w_el("rPr")
    ft_rpr.append(_w_el("sz", val="16"))
    ft_rpr.append(_w_el("szCs", val="16"))
    root.append(
        _make_style(
            "FootnoteText",
            "paragraph",
            "footnote text",
            based_on="Normal",
            ui_priority=99,
            p_pr=ft_ppr,
            r_pr=ft_rpr,
        )
    )

    fr_rpr = _w_el("rPr")
    fr_rpr.append(_w_el("vertAlign", val="superscript"))
    root.append(
        _make_style(
            "FootnoteReference",
            "character",
            "footnote reference",
            based_on="DefaultParagraphFont",
            ui_priority=99,
            r_pr=fr_rpr,
        )
    )

    return root


def build_canonical_numbering_xml(tokens: DesignTokens) -> etree._Element:
    """
    Build clean word/numbering.xml:
    - numId=1: multi-level decimal headings (1. / 1.1. / 1.1.1.) linked to Heading1~3
    - numId=2: dot bullet (•)
    - numId=3: dash bullet (-)
    """
    root = etree.Element(f"{W}numbering", nsmap={"w": W_URI})

    # Abstract 1: Multi-level Headings (cascading alignment: 0->360, 360->840, 840->1500, 1500->2340)
    abs1 = _w_el("abstractNum", abstractNumId="1")
    abs1.append(_w_el("multiLevelType", val="multilevel"))
    heading_levels: Tuple[Tuple[str, str, str, str, str], ...] = (
        ("0", "%1.", "Heading1", "360", "360"),
        ("1", "%1.%2.", "Heading2", "840", "480"),
        ("2", "%1.%2.%3.", "Heading3", "1500", "660"),
        ("3", "%1.%2.%3.%4.", "Heading4", "2340", "840"),
    )
    for ilvl, lvl_txt, p_style, ind_l, hang in heading_levels:
        lvl = _w_el("lvl", ilvl=ilvl)
        lvl.append(_w_el("start", val="1"))
        lvl.append(_w_el("numFmt", val="decimal"))
        lvl.append(_w_el("pStyle", val=p_style))
        lvl.append(_w_el("suff", val="tab"))
        lvl.append(_w_el("lvlText", val=lvl_txt))
        lvl.append(_w_el("lvlJc", val="left"))
        lp = _w_el("pPr")
        lp.append(_w_el("ind", left=ind_l, hanging=hang))
        lvl.append(lp)
        abs1.append(lvl)
    root.append(abs1)

    # Abstract 2: Dot Bullet
    abs2 = _w_el("abstractNum", abstractNumId="2")
    abs2.append(_w_el("multiLevelType", val="singleLevel"))
    lvl_dot = _w_el("lvl", ilvl="0")
    lvl_dot.append(_w_el("start", val="1"))
    lvl_dot.append(_w_el("numFmt", val="bullet"))
    lvl_dot.append(_w_el("pStyle", val="DFBulletDot"))
    lvl_dot.append(_w_el("suff", val="tab"))
    lvl_dot.append(_w_el("lvlText", val="•"))
    lvl_dot.append(_w_el("lvlJc", val="left"))
    lp_dot = _w_el("pPr")
    lp_dot.append(_w_el("ind", left="1120", hanging="280"))
    lvl_dot.append(lp_dot)
    abs2.append(lvl_dot)
    root.append(abs2)

    # Abstract 3: Dash Bullet
    abs3 = _w_el("abstractNum", abstractNumId="3")
    abs3.append(_w_el("multiLevelType", val="singleLevel"))
    lvl_dash = _w_el("lvl", ilvl="0")
    lvl_dash.append(_w_el("start", val="1"))
    lvl_dash.append(_w_el("numFmt", val="bullet"))
    lvl_dash.append(_w_el("pStyle", val="DFBulletDash"))
    lvl_dash.append(_w_el("suff", val="tab"))
    lvl_dash.append(_w_el("lvlText", val="-"))
    lvl_dash.append(_w_el("lvlJc", val="left"))
    lp_dash = _w_el("pPr")
    lp_dash.append(_w_el("ind", left="1120", hanging="280"))
    lvl_dash.append(lp_dash)
    abs3.append(lvl_dash)
    root.append(abs3)

    for nid in ("1", "2", "3"):
        n_el = _w_el("num", numId=nid)
        n_el.append(_w_el("abstractNumId", val=nid))
        root.append(n_el)

    return root
