"""
PDF Figure Catalog & Precision Hybrid Extractor for DocuForge Universal.

Implements a fast two-stage pipeline:
1. Full-document scan (< 4s on 300+ page technical manuals) using PyMuPDF
   (`get_image_info(hashes=True)`), MD5-digest repetition noise filtering,
   raster grouping (overlapping popups & side-by-side pairs), vector-only
   figure fallback (`cluster_drawings`), caption matching, and nearby
   heading/callout text association.
2. Lazy precision extraction ONLY for selected figure IDs:
   - Pure unannotated rasters (e.g., HMI screenshots) -> lossless embedded extraction.
   - Composite diagrams (3D CAD + vector callout arrows + text labels) and
     pure vector diagrams -> fence-bounded 200 DPI raster crop with optional
     `pymupdf4llm` layout assistance on selected pages, smart white-margin
     trimming, width capping, and size-bounded compression.
"""
from __future__ import annotations

import io
import re
import time
from collections import Counter
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

import pymupdf
from PIL import Image, ImageChops

# ---------------------------------------------------------------------------
# Regex Patterns & Noise Thresholds
# ---------------------------------------------------------------------------

CAPTION_RE = re.compile(
    r"^(?:Figure|Fig\.?|Illustration|Diagram|Picture|그림)\s*"
    r"(\d+(?:[.\-]\d+)?)(?:\s*[:.\-\s]\s*(.+))?$",
    re.IGNORECASE,
)

TOC_LEADER_RE = re.compile(
    r"(?:\.{4,}\s*\d*\s*$|Error!\s*Bookmark\s+not\s+defined)",
    re.IGNORECASE,
)

CAPTION_FRAGMENT_END_RE = re.compile(
    r"^(?:Figure|Fig\.?|Illustration|Diagram|Picture|그림)\s*\d+(?:[.\-]\d+)?\s*\)\.?\s*$",
    re.IGNORECASE,
)

SECTION_HEADING_RE = re.compile(
    r"^(?:\d{1,2}\.\d{1,2}(?:\.\d{1,2}){0,3}\s+[A-Za-z가-힣\[(\"].*|\d{1,2}\.\s+[A-Z가-힣]\S*|Open\s+screen\s+\d+\b.*)",
    re.IGNORECASE,
)

_MULTI_DECIMAL_HEADING_RE = re.compile(r"^\d{1,2}\.\d{1,2}(?:\.\d{1,2}){0,3}\s+[A-Za-z가-힣\[(\"]")
_SINGLE_NUM_HEADING_RE = re.compile(r"^\d{1,2}\.\s+[A-Z가-힣]")
_OPEN_SCREEN_RE = re.compile(r"^Open\s+screen\s+\d+\b", re.IGNORECASE)
_SCREEN_TITLE_RE = re.compile(r"-\s*Screen\s+\d{4,6}\s*$", re.IGNORECASE)
_BELOW_LEGEND_ITEM_RE = re.compile(r"^(?:\d{1,2}|[A-Z])\s+[A-Za-z가-힣(\[]")
ADMONITION_RE = re.compile(r"^(?:DANGER|WARNING|CAUTION|NOTICE|NOTE|위험|경고|주의)\s*!?$", re.IGNORECASE)

MEASUREMENT_PREFIX_RE = re.compile(
    r"^\d+(?:[.,]\d+)?\s*(?:m[²³23]?/h|mm|cm|m\b|Pa|hPa|kPa|bar|mbar|kg|g\b|mg|ml|mL|L\b|%|°C|sec|min|hr|Hz|kW|V\b|ppm)\b",
    re.IGNORECASE,
)

LEGEND_TABLE_HEADER_RE = re.compile(
    r"^(?:Pos\.?(?:\s+Designation)?|Function\s*key(?:\s+Function)?|Item\s+Description|"
    r"Control\s+field\s+Function|Signal\s+Operating\s+state|"
    r"Operator\s+switching\s+functions|번호\s+명칭|항목\s+설명)\b",
    re.IGNORECASE,
)

HEADER_BAND_RATIO = 0.095
FOOTER_BAND_RATIO = 0.92
MIN_PT_WIDTH = 70.0
MIN_PT_HEIGHT = 55.0
MIN_PX_MAX_DIM = 150
MIN_PX_MIN_DIM = 80
MAX_ASPECT_RATIO = 6.5
MIN_ASPECT_RATIO = 0.14


# ---------------------------------------------------------------------------
# Internal Geometry & Text Helpers
# ---------------------------------------------------------------------------

def _clean_text(s: str) -> str:
    return " ".join((s or "").split()).strip()


def _block_text(block: Dict[str, Any]) -> str:
    lines = block.get("lines") or []
    parts: List[str] = []
    for ln in lines:
        sp_txt = "".join(str(sp.get("text") or "") for sp in (ln.get("spans") or []))
        sp_txt = _clean_text(sp_txt)
        if sp_txt:
            parts.append(sp_txt)
    return " ".join(parts).strip()


def _is_valid_caption_line(text: str) -> bool:
    t = _clean_text(text)
    if not t or TOC_LEADER_RE.search(t):
        return False
    if CAPTION_FRAGMENT_END_RE.search(t):
        return False
    m = CAPTION_RE.match(t)
    if not m:
        return False
    title_part = (m.group(2) or "").strip()
    if len(t) < 10 and not title_part:
        return False
    return True


def _is_legend_header(text: str) -> bool:
    return bool(LEGEND_TABLE_HEADER_RE.match(_clean_text(text)))


def _is_admonition_label(text: str) -> bool:
    return bool(ADMONITION_RE.match(_clean_text(text)))


def _is_prose_sentence(text: str) -> bool:
    t = _clean_text(text)
    if not t:
        return False
    if len(t) > 48:
        return True
    if t.startswith(("▪", "•", "●", "■")):
        return True
    if len(t.split()) >= 3 and t.endswith((".", ":")):
        return True
    return False


def _is_section_heading(
    text: str,
    *,
    is_bold: bool = False,
    max_size: float = 0.0,
    x0: float = 0.0,
    has_left_badge: bool = False,
) -> bool:
    t = _clean_text(text)
    if not t or len(t) > 110:
        return False
    if MEASUREMENT_PREFIX_RE.match(t) or _is_valid_caption_line(t) or _is_legend_header(t) or _is_admonition_label(t):
        return False
    if _MULTI_DECIMAL_HEADING_RE.match(t):
        return not (len(t) > 65 and t.endswith("."))
    if _OPEN_SCREEN_RE.match(t):
        return True
    if _SINGLE_NUM_HEADING_RE.match(t):
        if t.endswith((".", ",", ";", ":")):
            return False
        return bool(is_bold or max_size >= 11.5 or len(t.split()) <= 7)
    if has_left_badge:
        return len(t) <= 100 and not t.endswith(".")
    if _SCREEN_TITLE_RE.search(t) and len(t) <= 100:
        return True
    if is_bold and max_size >= 11.5 and x0 <= 145.0 and 3 <= len(t) <= 95 and not t.endswith("."):
        return True
    return False


def _is_callout_candidate_text(
    text: str,
    *,
    is_bold: bool = False,
    max_size: float = 0.0,
    x0: float = 0.0,
    has_left_badge: bool = False,
) -> bool:
    t = _clean_text(text)
    if not t or len(t) > 45:
        return False
    if _is_admonition_label(t) or _is_prose_sentence(t):
        return False
    if _is_valid_caption_line(t) or _is_legend_header(t):
        return False
    if _is_section_heading(t, is_bold=is_bold, max_size=max_size, x0=x0, has_left_badge=has_left_badge):
        return False
    return True


def _is_below_legend_item(text: str, br: pymupdf.Rect, base_rect: pymupdf.Rect) -> bool:
    """Detect numbered/lettered callout legend lines below a diagram (e.g. '1 Touch screen', '1 Status bar (header)')."""
    t = _clean_text(text)
    if len(t) < 4:
        return False
    if br.y0 < base_rect.y1 - 2.0:
        return False
    if br.x0 > base_rect.x0 + 36.0:
        return False
    return bool(_BELOW_LEGEND_ITEM_RE.match(t))


def _extract_page_text_blocks(
    page: pymupdf.Page,
    header_cut: float,
    footer_cut: float,
    raw_image_infos: Iterable[Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], List[Tuple[pymupdf.Rect, str]], List[pymupdf.Rect]]:
    """
    Parse page text blocks with tight non-whitespace span bboxes, bold/font-size metadata,
    and detection of small left-margin bitmap section-number badges (e.g. Optima's '5.2.15' images).
    """
    left_num_badges: List[pymupdf.Rect] = []
    for inf in raw_image_infos or []:
        r = pymupdf.Rect(inf["bbox"])
        if (
            r.y1 > header_cut
            and r.y0 < footer_cut
            and r.x0 < 120.0
            and r.x1 <= 130.0
            and r.width < MIN_PT_WIDTH
            and r.height <= 26.0
        ):
            left_num_badges.append(r)

    tdict = page.get_text("dict")
    rich_blocks: List[Dict[str, Any]] = []
    caption_lines: List[Tuple[pymupdf.Rect, str]] = []

    for blk in tdict.get("blocks") or []:
        if blk.get("type") != 0:
            continue
        lines_txt: List[str] = []
        non_ws_rects: List[pymupdf.Rect] = []
        all_bold = True
        saw_span = False
        max_size = 0.0

        for ln in blk.get("lines") or []:
            spans = ln.get("spans") or []
            lt = _clean_text("".join(str(sp.get("text") or "") for sp in spans))
            line_non_ws_rects: List[pymupdf.Rect] = []
            for sp in spans:
                st = str(sp.get("text") or "").strip()
                if not st:
                    continue
                saw_span = True
                sp_r = pymupdf.Rect(sp["bbox"])
                non_ws_rects.append(sp_r)
                line_non_ws_rects.append(sp_r)
                sz = float(sp.get("size") or 0.0)
                if sz > max_size:
                    max_size = sz
                font_low = str(sp.get("font") or "").lower()
                flags = int(sp.get("flags") or 0)
                if "bold" not in font_low and (flags & 16) == 0:
                    all_bold = False
            if lt:
                lines_txt.append(lt)
                if _is_valid_caption_line(lt):
                    lr = _union_rects(line_non_ws_rects) if line_non_ws_rects else pymupdf.Rect(ln["bbox"])
                    if lr.y1 > header_cut and lr.y0 < footer_cut:
                        caption_lines.append((lr, lt))

        full_blk_txt = " ".join(lines_txt).strip()
        if not full_blk_txt:
            continue

        tight_br = _union_rects(non_ws_rects) if non_ws_rects else pymupdf.Rect(blk["bbox"])
        if tight_br.y1 <= header_cut or tight_br.y0 >= footer_cut:
            continue

        is_bold = bool(saw_span and all_bold)
        has_left_badge = any(
            b_rect.x1 <= tight_br.x0 + 4.0
            and (tight_br.x0 - b_rect.x1) <= 60.0
            and (
                abs(b_rect.y0 - tight_br.y0) <= 6.0
                or (min(b_rect.y1, tight_br.y1) - max(b_rect.y0, tight_br.y0)) >= 4.0
            )
            for b_rect in left_num_badges
        )

        rich_blocks.append({
            "rect": tight_br,
            "text": full_blk_txt,
            "lines": lines_txt,
            "is_bold": is_bold,
            "max_size": max_size,
            "has_left_badge": has_left_badge,
        })

    return rich_blocks, caption_lines, left_num_badges


def _rect_tuple(r: pymupdf.Rect) -> List[float]:
    return [round(float(r.x0), 2), round(float(r.y0), 2), round(float(r.x1), 2), round(float(r.y1), 2)]


def _union_rects(rects: Iterable[pymupdf.Rect]) -> pymupdf.Rect:
    it = iter(rects)
    res = pymupdf.Rect(next(it))
    for r in it:
        res |= r
    return res


def _is_watermark_or_table_primitive(dr: Dict[str, Any], d_rect: pymupdf.Rect) -> bool:
    """
    Detect non-diagram decorative/table primitives common in Word/FrameMaker manuals:
    - Tiny corner cap rectangles (<= 2.5pt)
    - Stroke-free light-gray background watermark paths (e.g., diagonal 'Draft' text)
    - Filled table border hairlines (type=='f', <= 1.2pt thick, no stroke)
    - Light pastel table-cell header background fills
    """
    w = float(d_rect.width)
    h = float(d_rect.height)
    if max(w, h) <= 2.5:
        return True
    dtype = dr.get("type")
    color = dr.get("color")
    fill = dr.get("fill")
    if dtype == "f" and color is None:
        if w <= 1.3 or h <= 1.3:
            return True
        if fill and len(fill) >= 3:
            r, g, b = float(fill[0]), float(fill[1]), float(fill[2])
            # Light neutral gray background watermark ("Draft")
            if min(r, g, b) >= 0.65 and max(r, g, b) - min(r, g, b) <= 0.08 and w >= 35.0 and h >= 35.0:
                return True
            # Light pastel blue/gray table cell fill banner (not dark orange/yellow callouts)
            if min(r, g, b) >= 0.78 and w >= 70.0 and 10.0 <= h <= 45.0:
                return True
    return False


def _is_frame_or_rule_drawing(
    d_rect: pymupdf.Rect,
    page_w: float,
    page_h: float,
    group_rect: Optional[pymupdf.Rect] = None,
    dr: Optional[Dict[str, Any]] = None,
) -> bool:
    """Filter out page-wide rules, page frames, watermarks, table hairlines, and ±4pt image borders."""
    if dr is not None and _is_watermark_or_table_primitive(dr, d_rect):
        return True
    if d_rect.width > page_w * 0.85 and d_rect.height < 6.0:
        return True
    if d_rect.height > page_h * 0.80 or d_rect.width > page_w * 0.85:
        return True
    if group_rect is not None:
        if (
            abs(d_rect.x0 - group_rect.x0) <= 4.5
            and abs(d_rect.y0 - group_rect.y0) <= 4.5
            and abs(d_rect.x1 - group_rect.x1) <= 4.5
            and abs(d_rect.y1 - group_rect.y1) <= 4.5
        ):
            return True
    return False


def _merge_image_groups(
    candidates: List[Dict[str, Any]],
    caption_lines: List[Tuple[pymupdf.Rect, str]],
) -> List[Dict[str, Any]]:
    """
    Merge overlapping/contained images (Step A), then merge side-by-side row pairs (Step B)
    unless separated vertically by a caption line.
    """
    if not candidates:
        return []

    # Step A: union-find for intersecting boxes
    groups: List[Dict[str, Any]] = [
        {"rect": pymupdf.Rect(c["bbox"]), "members": [c]} for c in candidates
    ]

    merged = True
    while merged:
        merged = False
        new_groups: List[Dict[str, Any]] = []
        used = [False] * len(groups)
        for i in range(len(groups)):
            if used[i]:
                continue
            cur_rect = pymupdf.Rect(groups[i]["rect"])
            cur_members = list(groups[i]["members"])
            used[i] = True
            for j in range(i + 1, len(groups)):
                if used[j]:
                    continue
                if cur_rect.intersects(groups[j]["rect"]):
                    cur_rect |= groups[j]["rect"]
                    cur_members.extend(groups[j]["members"])
                    used[j] = True
                    merged = True
            new_groups.append({"rect": cur_rect, "members": cur_members})
        groups = new_groups

    # Step B: side-by-side row pairs
    # Sort top-to-bottom, left-to-right
    groups.sort(key=lambda g: (round(g["rect"].y0, 1), round(g["rect"].x0, 1)))
    row_merged = True
    while row_merged:
        row_merged = False
        new_groups = []
        used = [False] * len(groups)
        for i in range(len(groups)):
            if used[i]:
                continue
            ga = groups[i]
            ra = pymupdf.Rect(ga["rect"])
            cur_members = list(ga["members"])
            used[i] = True
            for j in range(i + 1, len(groups)):
                if used[j]:
                    continue
                rb = groups[j]["rect"]
                v_overlap = min(ra.y1, rb.y1) - max(ra.y0, rb.y0)
                min_h = min(ra.height, rb.height)
                if min_h <= 0 or (v_overlap / min_h) < 0.55:
                    continue
                h_gap = max(0.0, max(ra.x0, rb.x0) - min(ra.x1, rb.x1))
                if h_gap > 130.0:
                    continue
                # Ensure no caption line sits vertically between their centers / span
                span_y0 = min(ra.y0, rb.y0)
                span_y1 = max(ra.y1, rb.y1)
                mid_y = (ra.y0 + ra.y1) * 0.5
                sep_caption = False
                for cap_r, _ in caption_lines:
                    # Caption sits vertically between two stacked sub-rows (unlikely with v_overlap>=0.55)
                    # OR horizontally between them? Wait: if cap sits vertically between bottom of one and top of other
                    if (ra.y1 <= cap_r.y0 <= rb.y0) or (rb.y1 <= cap_r.y0 <= ra.y0):
                        sep_caption = True
                        break
                    # Or caption sits right underneath the left image only (width narrower and x doesn't span)
                    if ra.y1 - 2 <= cap_r.y0 <= ra.y1 + 25 and cap_r.y0 < span_y1 - 10:
                        sep_caption = True
                        break
                    _ = mid_y
                    _ = span_y0
                if sep_caption:
                    continue
                ra |= rb
                cur_members.extend(groups[j]["members"])
                used[j] = True
                row_merged = True
            new_groups.append({"rect": ra, "members": cur_members})
        groups = new_groups

    groups.sort(key=lambda g: (round(g["rect"].y0, 1), round(g["rect"].x0, 1)))
    return groups


# ---------------------------------------------------------------------------
# Public API 1: Fast Full-Document Figure Scan
# ---------------------------------------------------------------------------

def scan_pdf_figures(
    pdf_path: Path,
    *,
    id_prefix: str = "IMG",
    start_index: int = 1,
    max_figures: int = 400,
) -> Dict[str, Any]:
    """
    Scan a PDF quickly (< 4s for 300+ pages) and return a catalog of candidate figures
    with metadata, captions/headings, nearby callout labels, and extraction mode.
    """
    t0 = time.perf_counter()
    path = Path(pdf_path)
    if not path.is_file():
        raise FileNotFoundError(f"PDF 파일을 찾을 수 없습니다: {path}")

    doc = pymupdf.open(path)
    try:
        n_pages = len(doc)
        digest_counts: Counter[bytes] = Counter()
        toc_pages: set[int] = set()
        page_infos_cache: List[List[Dict[str, Any]]] = []

        # Pass 1: digest counts + TOC / List-of-Figures detection
        for p_idx in range(n_pages):
            page = doc[p_idx]
            infos = page.get_image_info(hashes=True, xrefs=False)
            page_infos_cache.append(infos)
            for inf in infos:
                dg = inf.get("digest")
                if dg:
                    digest_counts[dg] += 1

            # Check TOC leader lines quickly
            txt = page.get_text("text") or ""
            leader_hits = sum(1 for ln in txt.splitlines() if TOC_LEADER_RE.search(ln))
            if leader_hits >= 4:
                toc_pages.add(p_idx)

        rep_thresh = max(4, int(n_pages * 0.04))
        repeated_digests = {dg for dg, cnt in digest_counts.items() if cnt >= rep_thresh}

        figures: List[Dict[str, Any]] = []
        by_page: Dict[int, List[Dict[str, Any]]] = {}
        last_section_heading = ""
        seq = start_index

        # Pass 2: group images, match captions/headings, collect callouts & classify mode
        for p_idx in range(n_pages):
            if len(figures) >= max_figures:
                break
            pno = p_idx + 1
            page = doc[p_idx]
            page_rect = page.rect
            page_w = float(page_rect.width)
            page_h = float(page_rect.height)
            header_cut = page_h * HEADER_BAND_RATIO
            footer_cut = page_h * FOOTER_BAND_RATIO

            # Always keep track of headings even on pages without images, except TOC pages
            if p_idx in toc_pages:
                continue

            # Gather image info with xrefs when needed
            raw_infos_no_xref = page_infos_cache[p_idx]

            # Parse rich text blocks once per page (with bold/size/left-badge heading detection)
            text_blocks, caption_lines, _ = _extract_page_text_blocks(
                page, header_cut, footer_cut, raw_infos_no_xref
            )
            for tb in text_blocks:
                blk_txt = tb["text"]
                br = tb["rect"]
                if _is_section_heading(
                    blk_txt,
                    is_bold=tb["is_bold"],
                    max_size=tb["max_size"],
                    x0=float(br.x0),
                    has_left_badge=tb["has_left_badge"],
                ) and len(blk_txt) <= 100:
                    last_section_heading = blk_txt
                else:
                    for lt in tb["lines"]:
                        if _is_section_heading(
                            lt,
                            is_bold=tb["is_bold"],
                            max_size=tb["max_size"],
                            x0=float(br.x0),
                            has_left_badge=tb["has_left_badge"],
                        ) and len(lt) <= 100:
                            last_section_heading = lt

            non_rep_raw = [
                inf for inf in raw_infos_no_xref
                if inf.get("digest") not in repeated_digests
                and pymupdf.Rect(inf["bbox"]).y1 > header_cut
                and pymupdf.Rect(inf["bbox"]).y0 < footer_cut
            ]

            # If there are any non-repeated images on this page, fetch xrefs once
            if non_rep_raw:
                infos_with_xref = page.get_image_info(hashes=True, xrefs=True)
            else:
                infos_with_xref = []

            all_non_repeated: List[Dict[str, Any]] = []
            body_candidates: List[Dict[str, Any]] = []
            for inf in infos_with_xref:
                if inf.get("digest") in repeated_digests:
                    continue
                r = pymupdf.Rect(inf["bbox"])
                if r.y1 <= header_cut or r.y0 >= footer_cut:
                    continue
                all_non_repeated.append(inf)

                w_pt = float(r.width)
                h_pt = float(r.height)
                w_px = int(inf.get("width") or 0)
                h_px = int(inf.get("height") or 0)
                if w_pt < MIN_PT_WIDTH or h_pt < MIN_PT_HEIGHT:
                    continue
                if max(w_px, h_px) < MIN_PX_MAX_DIM or min(w_px, h_px) < MIN_PX_MIN_DIM:
                    continue
                aspect = w_pt / max(h_pt, 1e-3)
                if aspect > MAX_ASPECT_RATIO or aspect < MIN_ASPECT_RATIO:
                    continue
                body_candidates.append(inf)

            groups = _merge_image_groups(body_candidates, caption_lines)

            # Match captions -> groups (prefer image directly ABOVE caption within 90pt)
            matched_caption_idxs: set[int] = set()
            group_captions: List[Optional[str]] = [None] * len(groups)
            group_caption_rects: List[Optional[pymupdf.Rect]] = [None] * len(groups)

            for c_idx, (cap_r, cap_txt) in enumerate(caption_lines):
                best_g: Optional[int] = None
                best_dist = 1e9
                for g_idx, grp in enumerate(groups):
                    if group_captions[g_idx] is not None:
                        continue
                    gr = grp["rect"]
                    # Check horizontal compatibility (some overlap or centered near)
                    h_ov = min(gr.x1, cap_r.x1) - max(gr.x0, cap_r.x0)
                    same_col = h_ov > -60.0
                    if not same_col:
                        continue
                    # Normally caption sits below the figure
                    if gr.y1 - 8.0 <= cap_r.y0 <= gr.y1 + 95.0:
                        dist = abs(cap_r.y0 - gr.y1)
                        if dist < best_dist:
                            best_dist = dist
                            best_g = g_idx
                # Fallback: caption sits directly above figure within 35pt
                if best_g is None:
                    for g_idx, grp in enumerate(groups):
                        if group_captions[g_idx] is not None:
                            continue
                        gr = grp["rect"]
                        if cap_r.y1 - 8.0 <= gr.y0 <= cap_r.y1 + 35.0:
                            dist = abs(gr.y0 - cap_r.y1)
                            if dist < best_dist:
                                best_dist = dist
                                best_g = g_idx
                if best_g is not None:
                    group_captions[best_g] = cap_txt
                    group_caption_rects[best_g] = cap_r
                    matched_caption_idxs.add(c_idx)

            # Pure vector fallback for unmatched valid Figure N captions
            unmatched_caps = [
                (c_idx, caption_lines[c_idx])
                for c_idx in range(len(caption_lines))
                if c_idx not in matched_caption_idxs
            ]
            if unmatched_caps:
                try:
                    vec_clusters = page.cluster_drawings(x_tolerance=6, y_tolerance=6, final_filter=True)
                except Exception:
                    vec_clusters = []
                # Filter out giant page frames & thin horizontal lines
                valid_vec = [
                    pymupdf.Rect(vr)
                    for vr in vec_clusters
                    if vr.width >= 90.0
                    and vr.height >= 60.0
                    and not _is_frame_or_rule_drawing(pymupdf.Rect(vr), page_w, page_h)
                    and vr.y1 > header_cut
                    and vr.y0 < footer_cut
                ]
                for c_idx, (cap_r, cap_txt) in unmatched_caps:
                    best_vr: Optional[pymupdf.Rect] = None
                    best_dist = 1e9
                    for vr in valid_vec:
                        # Avoid duplicating existing raster groups
                        if any(vr.intersects(g["rect"]) for g in groups):
                            continue
                        if vr.y1 - 8.0 <= cap_r.y0 <= vr.y1 + 110.0 and (vr.y0 >= cap_r.y0 - 440.0):
                            d = abs(cap_r.y0 - vr.y1)
                            if d < best_dist:
                                best_dist = d
                                best_vr = vr
                    if best_vr is not None:
                        groups.append({
                            "rect": best_vr,
                            "members": [],
                            "is_vector_only": True,
                        })
                        group_captions.append(cap_txt)
                        group_caption_rects.append(cap_r)

            if not groups:
                continue

            # Re-sort groups along with captions
            order = sorted(range(len(groups)), key=lambda idx: (round(groups[idx]["rect"].y0, 1), round(groups[idx]["rect"].x0, 1)))
            groups = [groups[i] for i in order]
            group_captions = [group_captions[i] for i in order]
            group_caption_rects = [group_caption_rects[i] for i in order]

            # Drawings on this page (only fetched if groups exist!)
            raw_drawings = page.get_drawings()

            for g_idx, grp in enumerate(groups):
                if len(figures) >= max_figures:
                    break
                gr = pymupdf.Rect(grp["rect"])
                cap_txt = group_captions[g_idx]
                cap_r = group_caption_rects[g_idx]
                is_vec_only = bool(grp.get("is_vector_only"))

                # Page 1 cover-page logo/decoration filter
                if pno == 1 and not cap_txt:
                    if gr.width < 220.0 or gr.height < 160.0:
                        continue

                # Heading & context text above this figure on this page
                above_headings: List[str] = []
                above_lines_for_title: List[str] = []
                context_parts: List[str] = []
                for tb in text_blocks:
                    br = tb["rect"]
                    blk_txt = tb["text"]
                    lines_txt = tb["lines"]
                    if br.y1 <= gr.y0 + 6.0:
                        if _is_section_heading(
                            blk_txt,
                            is_bold=tb["is_bold"],
                            max_size=tb["max_size"],
                            x0=float(br.x0),
                            has_left_badge=tb["has_left_badge"],
                        ):
                            above_headings.append(blk_txt)
                        else:
                            for lt in lines_txt:
                                if _is_section_heading(
                                    lt,
                                    is_bold=tb["is_bold"],
                                    max_size=tb["max_size"],
                                    x0=float(br.x0),
                                    has_left_badge=tb["has_left_badge"],
                                ):
                                    above_headings.append(lt)
                                elif not _is_valid_caption_line(lt) and not _is_legend_header(lt) and len(lt) >= 4:
                                    above_lines_for_title.append(lt)
                    # Surrounding text (within 220pt vertically, excluding callouts)
                    if (gr.y0 - 180.0 <= br.y1 and br.y0 <= gr.y1 + 120.0) and not br.intersects(gr):
                        if not _is_valid_caption_line(blk_txt) and len(blk_txt) > 15:
                            context_parts.append(blk_txt)

                section_heading = above_headings[-1] if above_headings else last_section_heading
                # Clean title candidate for uncaptioned HMI/screens:
                # look for "Open screen ..." or short action title right above image
                near_title = ""
                for cand_ln in reversed(above_lines_for_title[-4:]):
                    if re.match(r"^Open\s+screen\b", cand_ln, re.I) or (
                        4 <= len(cand_ln) <= 75 and not cand_ln.endswith(".")
                    ):
                        near_title = cand_ln
                        break

                # Check non-frame vector drawings intersecting gr (also track expanded callout zone)
                non_frame_drws = 0
                extending_drws = 0
                drawing_zone = pymupdf.Rect(gr)
                if not is_vec_only:
                    for dr in raw_drawings:
                        raw_dr = pymupdf.Rect(dr["rect"])
                        if raw_dr.y1 <= header_cut or raw_dr.y0 >= footer_cut:
                            continue
                        if _is_frame_or_rule_drawing(raw_dr, page_w, page_h, gr, dr=dr):
                            continue
                        d_rect = raw_dr + (-1.0, -1.0, 1.0, 1.0)
                        if d_rect.intersects(gr + (-10.0, -10.0, 10.0, 10.0)):
                            non_frame_drws += 1
                            if d_rect.height <= gr.height + 80.0:
                                drawing_zone |= d_rect
                            if (
                                d_rect.x0 < gr.x0 - 8.0
                                or d_rect.y0 < gr.y0 - 8.0
                                or d_rect.x1 > gr.x1 + 8.0
                                or d_rect.y1 > gr.y1 + 8.0
                            ):
                                extending_drws += 1

                # Collect callout labels inside or within 24pt of drawing_zone
                # For unannotated single rasters (no extending drawings), only interior overlay text counts
                # toward tight_callout_count so adjacent headings/prose never downgrade pure screenshots.
                tight_rect = (
                    gr + (-1.0, -1.0, 1.0, 1.0)
                    if (extending_drws == 0 and non_frame_drws <= 3)
                    else gr + (-10.0, -10.0, 10.0, 10.0)
                )
                callout_rect = drawing_zone + (-24.0, -20.0, 24.0, 20.0)
                callout_labels: List[str] = []
                tight_callout_count = 0
                for tb in text_blocks:
                    br = tb["rect"]
                    blk_txt = tb["text"]
                    if cap_r is not None and (br.intersects(cap_r) or br.y0 >= cap_r.y0 - 2.0):
                        continue
                    if _is_below_legend_item(blk_txt, br, gr):
                        continue
                    if not _is_callout_candidate_text(
                        blk_txt,
                        is_bold=tb["is_bold"],
                        max_size=tb["max_size"],
                        x0=float(br.x0),
                        has_left_badge=tb["has_left_badge"],
                    ):
                        continue
                    if br.intersects(callout_rect):
                        if blk_txt not in callout_labels:
                            callout_labels.append(blk_txt)
                        if br.intersects(tight_rect):
                            tight_callout_count += 1

                # Classify extraction_mode
                members = grp["members"]
                if is_vec_only:
                    extraction_mode = "vector_crop"
                    other_img_ov = 0
                else:
                    # Check overlapping small/other non-repeated images not in members
                    member_ids = {id(m) for m in members}
                    other_img_ov = sum(
                        1
                        for inf in all_non_repeated
                        if id(inf) not in member_ids and pymupdf.Rect(inf["bbox"]).intersects(gr)
                    )

                    m0 = members[0] if members else {}
                    can_embedded = (
                        len(members) == 1
                        and other_img_ov == 0
                        and not bool(m0.get("has-mask"))
                        and int(m0.get("xref") or 0) > 0
                        and tight_callout_count == 0
                        and extending_drws == 0
                        and non_frame_drws <= 3
                        and int(m0.get("width") or 0) >= 300
                        and int(m0.get("height") or 0) >= 150
                    )
                    extraction_mode = "embedded" if can_embedded else "rendered_crop"

                fig_id = f"{id_prefix}-{seq:03d}"
                seq += 1

                best_title = cap_txt or (
                    f"{section_heading} — {near_title}"
                    if (section_heading and near_title and near_title not in section_heading)
                    else (section_heading or near_title or f"Figure on p.{pno}")
                )

                fig_entry: Dict[str, Any] = {
                    "figure_id": fig_id,
                    "source_filename": path.name,
                    "source_path": str(path),
                    "page": pno,
                    "bbox": _rect_tuple(gr),
                    "caption": cap_txt or "",
                    "section_heading": section_heading,
                    "near_title": near_title,
                    "display_title": best_title,
                    "callout_labels": callout_labels[:25],
                    "context_snippet": _clean_text(" ".join(context_parts))[:200],
                    "extraction_mode": extraction_mode,
                    "xref": int(members[0].get("xref") or 0) if len(members) == 1 else 0,
                    "member_count": len(members),
                    "non_frame_drawings": non_frame_drws,
                    "other_img_overlap": other_img_ov,
                    "native_size": (
                        [int(members[0].get("width") or 0), int(members[0].get("height") or 0)]
                        if len(members) == 1
                        else [round(gr.width), round(gr.height)]
                    ),
                }
                figures.append(fig_entry)
                by_page.setdefault(pno, []).append(fig_entry)

        dt = time.perf_counter() - t0
        return {
            "source_filename": path.name,
            "source_path": str(path),
            "page_count": n_pages,
            "figure_count": len(figures),
            "figures": figures,
            "by_page": by_page,
            "filtered_repeated_digests": len(repeated_digests),
            "toc_pages_skipped": sorted(p + 1 for p in toc_pages),
            "scan_seconds": round(dt, 3),
        }
    finally:
        doc.close()


# ---------------------------------------------------------------------------
# Public API 2: Prompt Anchor Formatter
# ---------------------------------------------------------------------------

def format_figure_anchor(fig: Dict[str, Any]) -> str:
    """Format a compact single-line anchor tag for Step 3 Map-Reduce injection."""
    fid = fig["figure_id"]
    src = fig["source_filename"]
    pno = fig["page"]
    cap = (fig.get("caption") or "").strip()
    sec = (fig.get("section_heading") or "").strip()
    near = (fig.get("near_title") or "").strip()

    if cap:
        title = cap
    elif sec and near and near not in sec:
        title = f"{sec} — {near}"
    else:
        title = sec or near or f"도해 p.{pno}"

    title = title[:110]
    labels = [str(x).strip() for x in (fig.get("callout_labels") or []) if str(x).strip()]
    # Skip pure numeric callouts like "1", "2" when building compact label summary if descriptive labels exist
    desc_labels = [x for x in labels if not x.isdigit() and len(x) > 1]
    use_labels = desc_labels if desc_labels else labels
    label_str = ""
    if use_labels:
        joined = ", ".join(use_labels)
        if len(joined) > 95:
            joined = joined[:92].rstrip(", ") + "..."
        label_str = f" | 라벨: {joined}"

    return f"[도해 자산: {fid} | {src} p.{pno} | {title}{label_str}]"


# ---------------------------------------------------------------------------
# Public API 3: Precision Lazy Figure Extraction
# ---------------------------------------------------------------------------

def _trim_white_margin(img: Image.Image, pad_px: int = 10, diff_thresh: int = 12) -> Image.Image:
    """Trim outer near-white margin while preserving tidy white padding."""
    rgb = img.convert("RGB")
    bg = Image.new("RGB", rgb.size, (255, 255, 255))
    diff = ImageChops.difference(rgb, bg).convert("L")
    # Threshold out faint near-white compression/anti-aliasing artifacts
    mask = diff.point(lambda p: 255 if p > diff_thresh else 0)
    bbox = mask.getbbox()
    if not bbox:
        return rgb
    x0 = max(0, bbox[0] - pad_px)
    y0 = max(0, bbox[1] - pad_px)
    x1 = min(rgb.width, bbox[2] + pad_px)
    y1 = min(rgb.height, bbox[3] + pad_px)
    return rgb.crop((x0, y0, x1, y1))


def _save_optimized_image(
    img: Image.Image,
    out_stem: Path,
    *,
    max_width_px: int = 1350,
    max_file_bytes: int = 450_000,
    trim_margin: bool = True,
) -> Tuple[Path, int, int, int]:
    """Resize if overly wide, trim whitespace if requested, and save PNG (or JPEG if too large)."""
    if trim_margin:
        img = _trim_white_margin(img, pad_px=10)
    else:
        img = img.convert("RGB")

    if max_width_px > 0 and img.width > max_width_px:
        new_h = max(1, round(img.height * (max_width_px / img.width)))
        img = img.resize((max_width_px, new_h), Image.Resampling.LANCZOS)

    out_stem.parent.mkdir(parents=True, exist_ok=True)
    png_path = out_stem.with_suffix(".png")
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    png_bytes = buf.getvalue()

    if len(png_bytes) <= max_file_bytes:
        png_path.write_bytes(png_bytes)
        return png_path, img.width, img.height, len(png_bytes)

    # Fallback to high-quality JPEG when PNG exceeds size budget
    jpg_buf = io.BytesIO()
    img.save(jpg_buf, format="JPEG", quality=90, optimize=True)
    jpg_bytes = jpg_buf.getvalue()
    if len(jpg_bytes) < len(png_bytes):
        jpg_path = out_stem.with_suffix(".jpg")
        jpg_path.write_bytes(jpg_bytes)
        return jpg_path, img.width, img.height, len(jpg_bytes)

    png_path.write_bytes(png_bytes)
    return png_path, img.width, img.height, len(png_bytes)


def _flatten_to_rgb(raw_img: Image.Image) -> Image.Image:
    """Safely convert CMYK/LA/RGBA/palette images onto a solid white RGB canvas."""
    if raw_img.mode in ("RGBA", "LA") or (raw_img.mode == "P" and "transparency" in raw_img.info):
        rgba = raw_img.convert("RGBA")
        bg = Image.new("RGB", rgba.size, (255, 255, 255))
        bg.paste(rgba, mask=rgba.split()[3])
        return bg
    if raw_img.mode != "RGB":
        return raw_img.convert("RGB")
    return raw_img


def _compute_crop_rect(
    page: pymupdf.Page,
    fig: Dict[str, Any],
    same_page_figs: List[Dict[str, Any]],
    layout_boxes: Optional[List[Dict[str, Any]]] = None,
) -> pymupdf.Rect:
    """
    Compute fence-bounded crop rect for rendered_crop / vector_crop figures so callouts
    & vector arrows are preserved while headers, captions, prose, and legend tables are excluded.
    """
    page_rect = page.rect
    page_w = float(page_rect.width)
    page_h = float(page_rect.height)
    header_cut = page_h * HEADER_BAND_RATIO
    footer_cut = page_h * FOOTER_BAND_RATIO

    base_rect = pymupdf.Rect(fig["bbox"])

    # Detect tables on this page that do NOT enclose the figure's own raster bbox
    try:
        found_tables = page.find_tables().tables
    except Exception:
        found_tables = []
    ext_table_rects: List[pymupdf.Rect] = []
    for tbl in found_tables:
        tr = pymupdf.Rect(tbl.bbox)
        # Skip layout border table enclosing the base figure itself
        if tr.contains(base_rect) or (
            tr.intersects(base_rect)
            and (tr & base_rect).get_area() >= base_rect.get_area() * 0.75
        ):
            continue
        ext_table_rects.append(tr)

    # Parse rich text blocks & left-margin bitmap section-number badges
    page_img_infos = page.get_image_info(hashes=False, xrefs=False)
    text_blocks, _, left_num_badges = _extract_page_text_blocks(
        page, header_cut, footer_cut, page_img_infos
    )

    # Build top_fence & bottom_fence
    top_fence = header_cut + 2.0
    bottom_fence = footer_cut - 2.0

    # Left-margin bitmap section-number badges (e.g. '5.2.15') above base_rect always act as hard top fences
    for b_rect in left_num_badges:
        if b_rect.y1 <= base_rect.y0 + 4.0:
            top_fence = max(top_fence, b_rect.y1 + 2.0)

    # pymupdf4llm layout section/header/footer boxes act as hard fences
    if layout_boxes:
        for lbox in layout_boxes:
            bcls = str(lbox.get("boxclass") or "").lower()
            if bcls not in ("section-header", "page-header", "page-footer"):
                continue
            lr = pymupdf.Rect(lbox["x0"], lbox["y0"], lbox["x1"], lbox["y1"])
            if lr.intersects(base_rect):
                continue
            if bcls in ("section-header", "page-header") and lr.y1 <= base_rect.y0 + 4.0:
                top_fence = max(top_fence, lr.y1 + 2.0)
            elif bcls in ("section-header", "page-footer") and lr.y0 >= base_rect.y1 - 4.0:
                bottom_fence = min(bottom_fence, lr.y0 - 2.0)

    # Other figures on same page act as fences
    other_fig_rects: List[pymupdf.Rect] = []
    for other in same_page_figs:
        if other["figure_id"] == fig["figure_id"]:
            continue
        orr = pymupdf.Rect(other["bbox"])
        other_fig_rects.append(orr)
        # Only fence vertically when horizontally overlapping or vertically clearly distinct
        h_ov = min(orr.x1, base_rect.x1) - max(orr.x0, base_rect.x0)
        if h_ov > -30.0 or orr.y1 <= base_rect.y0 - 20.0 or orr.y0 >= base_rect.y1 + 20.0:
            if orr.y1 <= base_rect.y0 + 2.0:
                top_fence = max(top_fence, orr.y1 + 4.0)
            elif orr.y0 >= base_rect.y1 - 2.0:
                bottom_fence = min(bottom_fence, orr.y0 - 4.0)

    # External tables act as vertical fences when clearly above or below base_rect
    for tr in ext_table_rects:
        h_ov = min(tr.x1, base_rect.x1 + 40.0) - max(tr.x0, base_rect.x0 - 40.0)
        if h_ov <= 0:
            continue
        if tr.y1 <= base_rect.y0 + 4.0:
            top_fence = max(top_fence, tr.y1 + 2.0)
        elif tr.y0 >= base_rect.y1 - 4.0:
            bottom_fence = min(bottom_fence, tr.y0 - 2.0)

    raw_drawings = page.get_drawings()
    # Collect horizontal table-separator lines below base_rect & detect genuine upward leader lines
    below_h_rules_y: List[float] = []
    has_above_leader = False
    for dr in raw_drawings:
        r0 = pymupdf.Rect(dr["rect"])
        if r0.width >= 140.0 and r0.height <= 2.0 and r0.y0 >= base_rect.y1 - 2.0 and r0.y0 <= footer_cut:
            h_ov = min(r0.x1, base_rect.x1 + 60.0) - max(r0.x0, base_rect.x0 - 60.0)
            if h_ov > 40.0:
                below_h_rules_y.append(float(r0.y0))
        if (
            not _is_frame_or_rule_drawing(r0, page_w, page_h, base_rect, dr=dr)
            and r0.y1 > header_cut
            and r0.y0 < base_rect.y0 - 6.0
            and r0.intersects(base_rect + (-14.0, -14.0, 14.0, 14.0))
        ):
            has_above_leader = True

    if not has_above_leader:
        for inf in page_img_infos:
            ir = pymupdf.Rect(inf["bbox"])
            if (
                ir.y1 > header_cut
                and ir.y0 < base_rect.y0 - 6.0
                and ir.width < page_w * 0.80
                and not any(ir == b_r for b_r in left_num_badges)
                and ir.intersects(base_rect + (-6.0, -6.0, 6.0, 6.0))
            ):
                has_above_leader = True
                break

    # Text block fences (headings, prose, captions, admonitions, legend headers, below-legend items)
    is_multi_member = int(fig.get("member_count") or 1) >= 2
    for tb in text_blocks:
        br = tb["rect"]
        full_t = tb["text"]
        lines_txt = tb["lines"]
        if br.intersects(base_rect):
            continue
        is_cap = any(_is_valid_caption_line(lt) for lt in lines_txt)
        is_leg = any(_is_legend_header(lt) for lt in lines_txt)
        is_sec = _is_section_heading(
            full_t,
            is_bold=tb["is_bold"],
            max_size=tb["max_size"],
            x0=float(br.x0),
            has_left_badge=tb["has_left_badge"],
        ) or any(
            _is_section_heading(
                lt,
                is_bold=tb["is_bold"],
                max_size=tb["max_size"],
                x0=float(br.x0),
                has_left_badge=tb["has_left_badge"],
            )
            for lt in lines_txt
        )
        is_adm = _is_admonition_label(full_t)
        is_prose = _is_prose_sentence(full_t)
        is_below_rule = (
            br.y0 >= base_rect.y1 + 2.0
            and any(base_rect.y1 - 2.0 <= ry <= br.y0 + 1.0 for ry in below_h_rules_y)
        )
        is_below_leg_item = _is_below_legend_item(full_t, br, base_rect)

        if br.y1 <= base_rect.y0 + 2.0:
            # Allow short above labels ONLY for multi-member side-by-side pairs or diagrams with upward leader lines
            is_allowed_above_label = (
                len(full_t) <= 35
                and not is_cap
                and not is_leg
                and not is_sec
                and not is_prose
                and not is_adm
                and (is_multi_member or has_above_leader)
            )
            if not is_allowed_above_label:
                top_fence = max(top_fence, br.y1 + 2.0)
        elif br.y0 >= base_rect.y1 - 4.0:
            if is_cap or is_leg or is_sec or is_prose or is_below_rule or is_adm or is_below_leg_item:
                bottom_fence = min(bottom_fence, br.y0 - 2.0)

    # Guarantee valid fence ordering
    if top_fence >= base_rect.y0:
        top_fence = max(header_cut, base_rect.y0 - 4.0)
    if bottom_fence <= base_rect.y1:
        bottom_fence = min(footer_cut, base_rect.y1 + 4.0)

    clip_rect = pymupdf.Rect(base_rect)

    # Optional pymupdf4llm layout assist check (only accept clean, non-table picture boxes inside fences)
    if layout_boxes:
        for lbox in layout_boxes:
            if lbox.get("boxclass") != "picture":
                continue
            lr = pymupdf.Rect(lbox["x0"], lbox["y0"], lbox["x1"], lbox["y1"])
            if not lr.intersects(base_rect):
                continue
            # Gather text inside layout box
            box_txt_parts: List[str] = []
            for tl in lbox.get("textlines") or []:
                s = _clean_text("".join(str(sp.get("text") or "") for sp in (tl.get("spans") or [])))
                if s:
                    box_txt_parts.append(s)
            box_txt = " ".join(box_txt_parts)
            if (
                len(box_txt) > 85
                or _is_legend_header(box_txt)
                or re.search(r"\b(?:Pos\.?\s+Designation|Function\s*key|Touch\s+control\s+field|switching\s+functions)\b", box_txt, re.I)
            ):
                continue
            if lr.y0 < top_fence - 6.0 or lr.y1 > bottom_fence + 6.0:
                continue
            swallows_other = any(
                o["figure_id"] != fig["figure_id"] and lr.contains(pymupdf.Rect(o["bbox"]))
                for o in same_page_figs
            )
            if swallows_other:
                continue
            clip_rect |= lr

    # Geometry drawing & small callout-overlay image expansion (3 passes) strictly inside [top_fence, bottom_fence]
    valid_drawings: List[pymupdf.Rect] = []
    for dr in raw_drawings:
        raw_dr = pymupdf.Rect(dr["rect"])
        if raw_dr.y0 < top_fence - 1.0 or raw_dr.y1 > bottom_fence + 1.0:
            continue
        if _is_frame_or_rule_drawing(raw_dr, page_w, page_h, base_rect, dr=dr):
            continue
        d_rect = raw_dr + (-1.0, -1.0, 1.0, 1.0)
        if any(tr.contains(d_rect) for tr in ext_table_rects):
            continue
        # Guard against tall vertical page borders
        if d_rect.height > base_rect.height + 180.0:
            continue
        valid_drawings.append(d_rect)

    aux_overlay_rects: List[pymupdf.Rect] = []
    for inf in page_img_infos:
        ir = pymupdf.Rect(inf["bbox"])
        if ir.y0 < top_fence - 1.0 or ir.y1 > bottom_fence + 1.0:
            continue
        if ir.width > page_w * 0.80 or ir.height > page_h * 0.70:
            continue
        if any(ir == b_r for b_r in left_num_badges):
            continue
        if ir.contains(base_rect) or (base_rect.contains(ir) and ir.get_area() >= base_rect.get_area() * 0.90):
            continue
        if any(ir.intersects(ofr) for ofr in other_fig_rects):
            continue
        if any(tr.contains(ir) for tr in ext_table_rects):
            continue
        aux_overlay_rects.append(ir)

    geom_rects = valid_drawings + aux_overlay_rects
    attached_geom_rects: List[pymupdf.Rect] = []
    for _ in range(3):
        expanded = clip_rect + (-14.0, -14.0, 14.0, 14.0)
        changed = False
        for g_rect in geom_rects:
            if g_rect.intersects(expanded):
                cand = clip_rect | g_rect
                if cand.y0 >= top_fence - 1.0 and cand.y1 <= bottom_fence + 1.0:
                    if not any(g_rect == ag for ag in attached_geom_rects):
                        attached_geom_rects.append(g_rect)
                    if cand != clip_rect:
                        clip_rect = cand
                        changed = True
        if not changed:
            break

    # Expand ONLY to genuine callout text blocks attached to base_rect, extending leader geometry, or multi-member pairs
    for tb in text_blocks:
        br = tb["rect"]
        full_t = tb["text"]
        if br.y0 < top_fence - 1.0 or br.y1 > bottom_fence + 1.0:
            continue
        if not _is_callout_candidate_text(
            full_t,
            is_bold=tb["is_bold"],
            max_size=tb["max_size"],
            x0=float(br.x0),
            has_left_badge=tb["has_left_badge"],
        ):
            continue
        if _is_below_legend_item(full_t, br, base_rect):
            continue
        if any(tr.contains(br) for tr in ext_table_rects):
            continue
        touches_base = br.intersects(base_rect + (-2.0, -2.0, 2.0, 2.0))
        near_attached_geom = any(
            br.intersects(g_rect + (-18.0, -16.0, 18.0, 16.0))
            for g_rect in attached_geom_rects
        )
        near_multi_member = is_multi_member and br.intersects(base_rect + (-10.0, -22.0, 10.0, 6.0))
        if touches_base or near_attached_geom or near_multi_member:
            clip_rect |= br

    # Clamp with tidy 4pt padding within page & vertical fences
    final_rect = pymupdf.Rect(
        max(4.0, clip_rect.x0 - 4.0),
        max(top_fence, clip_rect.y0 - 4.0),
        min(page_w - 4.0, clip_rect.x1 + 4.0),
        min(bottom_fence, clip_rect.y1 + 4.0),
    )
    return final_rect


def extract_figure_image(
    doc: pymupdf.Document,
    fig: Dict[str, Any],
    out_dir: Path,
    *,
    same_page_figs: Optional[List[Dict[str, Any]]] = None,
    layout_boxes: Optional[List[Dict[str, Any]]] = None,
    dpi: int = 200,
    max_width_px: int = 1350,
    max_file_bytes: int = 450_000,
) -> Dict[str, Any]:
    """Extract one figure from an open PyMuPDF document according to its extraction_mode."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    fid = fig["figure_id"]
    out_stem = out_dir / fid
    page = doc[int(fig["page"]) - 1]
    mode = fig.get("extraction_mode") or "rendered_crop"
    xref = int(fig.get("xref") or 0)
    base_rect = pymupdf.Rect(fig["bbox"])

    used_mode = mode
    clip_used: List[float] = _rect_tuple(base_rect)
    img: Optional[Image.Image] = None

    if mode == "embedded" and xref > 0:
        try:
            raw_dict = doc.extract_image(xref)
            if raw_dict and int(raw_dict.get("smask") or 0) == 0:
                raw_img = Image.open(io.BytesIO(raw_dict["image"]))
                w_px, h_px = raw_img.size
                raw_aspect = w_px / max(h_px, 1)
                box_aspect = float(base_rect.width) / max(float(base_rect.height), 1.0)
                rel_diff = abs(raw_aspect - box_aspect) / max(box_aspect, 1e-3)
                if rel_diff <= 0.20:
                    img = _flatten_to_rgb(raw_img)
        except Exception:
            img = None

    if img is None:
        if mode == "embedded":
            # Fallback when embedded image is rotated/stretched or masked
            used_mode = "rendered_crop_fallback"
            clip_rect = pymupdf.Rect(
                max(0.0, base_rect.x0 - 2.0),
                max(0.0, base_rect.y0 - 2.0),
                min(float(page.rect.width), base_rect.x1 + 2.0),
                min(float(page.rect.height), base_rect.y1 + 2.0),
            )
        else:
            clip_rect = _compute_crop_rect(
                page,
                fig,
                same_page_figs=same_page_figs or [fig],
                layout_boxes=layout_boxes,
            )
        clip_used = _rect_tuple(clip_rect)
        zoom = max(1.0, float(dpi) / 72.0)
        pix = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), clip=clip_rect, alpha=False)
        img = Image.open(io.BytesIO(pix.tobytes("png"))).convert("RGB")

    # Trim white margins conservatively; for pure embedded HMI screenshots trim lightly
    saved_path, width_px, height_px, size_bytes = _save_optimized_image(
        img,
        out_stem,
        max_width_px=max_width_px,
        max_file_bytes=max_file_bytes,
        trim_margin=True,
    )

    return {
        **fig,
        "output_path": str(saved_path),
        "output_filename": saved_path.name,
        "used_extraction_mode": used_mode,
        "clip_bbox": clip_used,
        "width_px": width_px,
        "height_px": height_px,
        "file_bytes": size_bytes,
    }


def extract_selected_figures(
    catalog_figures: List[Dict[str, Any]],
    selected_ids: Iterable[str],
    output_dir: Path,
    *,
    dpi: int = 200,
    max_width_px: int = 1350,
    max_file_bytes: int = 450_000,
    use_layout_assist: bool = True,
) -> Dict[str, Dict[str, Any]]:
    """
    Lazy batch extractor: opens each source PDF once, optionally runs pymupdf4llm
    layout analysis ONLY on pages requiring rendered_crop/vector_crop, and returns
    `{figure_id: extracted_metadata}`.
    """
    wanted_order = [str(fid).strip() for fid in selected_ids if str(fid).strip()]
    if not wanted_order:
        return {}

    by_id = {f["figure_id"]: f for f in catalog_figures}
    by_page_by_src: Dict[str, Dict[int, List[Dict[str, Any]]]] = {}
    for f in catalog_figures:
        by_page_by_src.setdefault(f["source_path"], {}).setdefault(int(f["page"]), []).append(f)

    # Group selected figures by source_path preserving document efficiency
    grouped: Dict[str, List[Dict[str, Any]]] = {}
    for fid in wanted_order:
        fig = by_id.get(fid)
        if fig is not None:
            grouped.setdefault(fig["source_path"], []).append(fig)

    out_dir = Path(output_dir)
    results: Dict[str, Dict[str, Any]] = {}

    for src_path_str, figs in grouped.items():
        src_path = Path(src_path_str)
        doc = pymupdf.open(src_path)
        try:
            # Optional layout assist ONLY for pages that actually need composite cropping
            layout_by_page: Dict[int, List[Dict[str, Any]]] = {}
            if use_layout_assist:
                composite_pages_0idx = sorted({
                    int(f["page"]) - 1
                    for f in figs
                    if f.get("extraction_mode") in ("rendered_crop", "vector_crop")
                })
                if composite_pages_0idx:
                    try:
                        import json as _json
                        import pymupdf4llm

                        js_str = pymupdf4llm.to_json(
                            doc,
                            pages=composite_pages_0idx,
                            use_ocr=False,
                            embed_images=False,
                            write_images=False,
                        )
                        parsed = _json.loads(js_str)
                        for p_obj in parsed.get("pages") or []:
                            pno = int(p_obj.get("page_number") or 0)
                            if pno > 0:
                                layout_by_page[pno] = list(p_obj.get("boxes") or [])
                    except Exception:
                        layout_by_page = {}

            for fig in figs:
                pno = int(fig["page"])
                res = extract_figure_image(
                    doc,
                    fig,
                    out_dir,
                    same_page_figs=by_page_by_src.get(src_path_str, {}).get(pno, [fig]),
                    layout_boxes=layout_by_page.get(pno),
                    dpi=dpi,
                    max_width_px=max_width_px,
                    max_file_bytes=max_file_bytes,
                )
                results[fig["figure_id"]] = res
        finally:
            doc.close()

    return results
