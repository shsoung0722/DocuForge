import re
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional
import xml.etree.ElementTree as ET

from app.config import EMAIL_EXTS, HTML_EXTS, LOW_TEXT_PAGE_CHARS, PLAIN_TEXT_EXTS

W_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def _format_page_ranges(pages: List[int]) -> str:
    """[3,4,5,9] -> 'p.3~5, p.9'"""
    if not pages:
        return ""
    pages = sorted(set(pages))
    ranges: List[str] = []
    start = prev = pages[0]
    for p in pages[1:]:
        if p == prev + 1:
            prev = p
            continue
        ranges.append(f"p.{start}" if start == prev else f"p.{start}~{prev}")
        start = prev = p
    ranges.append(f"p.{start}" if start == prev else f"p.{start}~{prev}")
    return ", ".join(ranges)


def _quick_pdf_scan_warning(doc: Any) -> Optional[str]:
    """
    Step-1 fast check: sample up to 12 evenly spread pages and warn when the PDF looks
    (partially) scanned, i.e. pages with almost no extractable text.
    """
    n = len(doc)
    if n <= 0:
        return None
    k = min(12, n)
    if k == 1:
        idxs = [0]
    else:
        idxs = sorted({round(i * (n - 1) / (k - 1)) for i in range(k)})
    low_flags: List[bool] = []
    for i in idxs:
        try:
            txt = (doc[i].get_text("text") or "").strip()
        except Exception:
            txt = ""
        low_flags.append(len(txt) < LOW_TEXT_PAGE_CHARS)
    low_cnt = sum(low_flags)
    if low_cnt == 0:
        return None
    ratio = low_cnt / len(idxs)
    max_run = run = 0
    for flag in low_flags:
        run = run + 1 if flag else 0
        max_run = max(max_run, run)
    if (ratio >= 0.3 and (low_cnt >= 2 or ratio >= 0.99)) or max_run >= 3:
        return (
            f"텍스트가 거의 없는 페이지가 감지되었습니다(확인한 {len(idxs)}p 중 {low_cnt}p). "
            "스캔 이미지 PDF라면 해당 페이지 내용은 분석에서 누락될 수 있습니다."
        )
    return None


def inspect_file_quick(file_path: Path) -> Dict[str, Any]:
    """Fast metadata + revision inspection when files are dropped into slots."""
    ext = file_path.suffix.lower()
    info: Dict[str, Any] = {
        "filename": file_path.name,
        "path": str(file_path),
        "ext": ext,
        "size_bytes": file_path.stat().st_size if file_path.exists() else 0,
        "page_count": None,
        "revision_meta": None,
    }
    try:
        if ext == ".pdf":
            import pymupdf as fitz  # PyMuPDF

            with fitz.open(file_path) as doc:
                info["page_count"] = len(doc)
                warn = _quick_pdf_scan_warning(doc)
                if warn:
                    info["scan_warning"] = warn
        elif ext == ".docx":
            rev_meta = extract_docx_revision_meta(file_path)
            info["revision_meta"] = rev_meta
            info["page_count"] = rev_meta.get("estimated_pages")
        elif ext in (".xlsx", ".xlsm"):
            import openpyxl

            wb = openpyxl.load_workbook(file_path, read_only=True, data_only=True)
            info["sheet_names"] = wb.sheetnames
            info["page_count"] = len(wb.sheetnames)
            wb.close()
        elif ext == ".pptx":
            from pptx import Presentation

            prs = Presentation(str(file_path))
            info["page_count"] = len(prs.slides)
        elif ext in EMAIL_EXTS:
            from app.source_formats import read_email_raw

            raw = read_email_raw(file_path)
            atts = list(raw.get("attachments") or [])
            info["source_kind"] = "email"
            info["email_subject"] = raw.get("subject") or ""
            info["email_date"] = raw.get("date") or ""
            info["email_from"] = raw.get("from") or ""
            info["email_attachment_count"] = len(atts)
            info["email_attachments"] = atts[:20]
        elif ext in HTML_EXTS:
            info["source_kind"] = "html"
    except Exception as e:
        info["inspect_error"] = str(e)
    return info


def extract_docx_revision_meta(docx_path: Path) -> Dict[str, Any]:
    """Parse DOCX header label/title, document number, and revision history table."""
    meta: Dict[str, Any] = {
        "header_label": "",
        "header_title": "",
        "doc_number": "",
        "latest_rev": None,
        "next_rev": "02",
        "latest_eff_date": "",
        "needs_prev_date_input": False,
        "change_no": "",
        "author": "",
        "estimated_pages": None,
    }
    try:
        with zipfile.ZipFile(docx_path, "r") as zf:
            # 1. Check docProps/app.xml for Pages count if available
            if "docProps/app.xml" in zf.namelist():
                app_xml = ET.fromstring(zf.read("docProps/app.xml"))
                for elem in app_xml.iter():
                    if elem.tag.endswith("Pages") and elem.text and elem.text.isdigit():
                        meta["estimated_pages"] = int(elem.text)

            # 2. Check word/header1.xml for report/protocol label & title
            for hname in sorted(n for n in zf.namelist() if re.match(r"^word/header\d+\.xml$", n)):
                h_xml = ET.fromstring(zf.read(hname))
                tbl = h_xml.find(f".//{W_NS}tbl")
                if tbl is not None:
                    tcs = tbl.findall(f"./{W_NS}tr/{W_NS}tc")
                    if len(tcs) >= 2:
                        ps = tcs[1].findall(f"./{W_NS}p")
                        if len(ps) >= 1 and not meta["header_label"]:
                            lbl_str = "".join(t.text or "" for t in ps[0].findall(f".//{W_NS}t")).strip()
                            if lbl_str:
                                meta["header_label"] = lbl_str
                        if len(ps) >= 2:
                            t_str = "".join(t.text or "" for t in ps[1].findall(f".//{W_NS}t")).strip()
                            if t_str and t_str != "{{DOC_TITLE}}":
                                meta["header_title"] = t_str
                                break

            # 3. Check word/document.xml tables from the end for 문서번호 & 개정번호
            if "word/document.xml" in zf.namelist():
                doc_xml = ET.fromstring(zf.read("word/document.xml"))
                tables = doc_xml.findall(f".//{W_NS}body/{W_NS}tbl")
                revs_found: List[Dict[str, str]] = []
                for tbl in tables[-6:]:
                    rows = []
                    for tr in tbl.findall(f"./{W_NS}tr"):
                        cells = []
                        for tc in tr.findall(f"./{W_NS}tc"):
                            c_txt = " ".join(
                                "".join(t.text or "" for t in p.findall(f".//{W_NS}t")).strip()
                                for p in tc.findall(f"./{W_NS}p")
                            ).strip()
                            cells.append(c_txt)
                        rows.append(cells)

                    for r in rows:
                        joined = " | ".join(r)
                        if "문서번호" in joined and len(r) >= 2:
                            cand = r[1].strip()
                            if cand:
                                meta["doc_number"] = cand
                        if "문서 명" in joined and len(r) >= 2 and not meta["header_title"]:
                            meta["header_title"] = r[1].strip()

                    # Revision block pattern: R0 = [개정번호, 시행일자, 변경번호, 작성자], R1 = [01, ...]
                    if len(rows) >= 2 and len(rows[0]) >= 4 and "개정번호" in rows[0][0]:
                        rev_str = rows[1][0].strip()
                        eff_date = rows[1][1].strip()
                        chg_no = rows[1][2].strip()
                        author = rows[1][3].strip()
                        revs_found.append({
                            "rev": rev_str,
                            "eff_date": eff_date,
                            "change_no": chg_no,
                            "author": author,
                        })

                if revs_found:
                    # Pick highest numeric revision
                    def rev_num(item: Dict[str, str]) -> int:
                        m = re.search(r"\d+", item["rev"])
                        return int(m.group(0)) if m else 0

                    top = max(revs_found, key=rev_num)
                    cur_n = rev_num(top)
                    meta["latest_rev"] = top["rev"]
                    meta["next_rev"] = f"{cur_n + 1:02d}"
                    meta["latest_eff_date"] = top["eff_date"]
                    meta["change_no"] = re.sub(r"\s+", "", top["change_no"])
                    meta["author"] = top["author"]
                    if "서명" in top["eff_date"] or "확인" in top["eff_date"] or not top["eff_date"]:
                        meta["needs_prev_date_input"] = True
    except Exception as e:
        meta["error"] = str(e)
    return meta


def compact_text_for_prompt(text: str) -> str:
    """
    Conservatively remove excessive PyMuPDF layout whitespace & TOC dot leaders
    without collapsing table column separation gaps.
    """
    if not text:
        return ""
    out_lines: List[str] = []
    for raw_line in text.splitlines():
        line = raw_line.rstrip()
        if not line.strip():
            out_lines.append("")
            continue
        # Cap excessive leading layout padding while keeping indentation signal
        line = re.sub(r"^[ \t]{8,}", "    ", line)
        # Conservatively cap internal horizontal runs to preserve empty-cell column hints
        line = re.sub(r"[ \t]{12,}", "      ", line)
        line = re.sub(r"[ \t]{7,11}", "    ", line)
        # Shorten TOC dot leaders
        line = re.sub(r"\.{6,}", " ... ", line)
        out_lines.append(line)
    compacted = "\n".join(out_lines)
    return re.sub(r"\n{3,}", "\n\n", compacted).strip()


def _compact_esign_audit_page(page_text: str) -> Optional[str]:
    """
    Detect verbose e-signature audit trail pages (Adobe Acrobat Sign / DocuSign IP/OTP logs)
    and keep only signer/date/status summary lines so they don't bloat AI prompts.
    Returns None if the page is normal content.
    """
    if not page_text:
        return None
    has_marker = any(
        m in page_text
        for m in ("Final Audit Report", "Adobe Acrobat Sign", "Certificate Of Completion", "DocuSign")
    )
    if not has_marker:
        return None
    ip_hits = len(re.findall(r"IP address:\s*\d+\.\d+\.\d+\.\d+", page_text))
    auth_hits = len(
        re.findall(
            r"(?:authenticated with|Document emailed to|Email viewed by|Challenge:|has agreed to the terms)",
            page_text,
        )
    )
    if ip_hits < 2 and auth_hits < 3:
        return None

    kept: List[str] = []
    keep_pat = re.compile(
        r"(?:Final Audit Report|Created:|Status:|Transaction ID:|Agreement completed|"
        r"Document e-signed by|Signature Date:|Signing reason:|Signer .+ entered name)",
        re.IGNORECASE,
    )
    non_empty = [ln.strip() for ln in page_text.splitlines() if ln.strip()]
    for ln in non_empty[:2]:
        kept.append(ln)
    for ln in non_empty[2:]:
        if keep_pat.search(ln):
            kept.append(ln)
    kept.append("[전자서명 접속·IP/OTP 감사 로그 상세 생략]")
    return "\n".join(kept)


def _strip_repeated_pdf_headers_footers(pages_compact: List[str]) -> List[str]:
    """
    Losslessly remove boilerplate header/footer lines that repeat verbatim (ignoring page digits)
    across >=50% of pages (min 3 pages), keeping their first occurrence intact so metadata is never lost.
    """
    n_pages = len(pages_compact)
    if n_pages < 4:
        return pages_compact

    def _norm_line(ln: str) -> str:
        s = re.sub(r"\s+", " ", ln.strip())
        return re.sub(r"\b\d+\b", "#", s)

    top_counts: Dict[str, int] = {}
    bot_counts: Dict[str, int] = {}
    split_pages: List[List[str]] = [p.splitlines() for p in pages_compact]

    for lines in split_pages:
        non_empty = [ln for ln in lines if ln.strip()]
        seen_top = set()
        for ln in non_empty[:5]:
            k = _norm_line(ln)
            if len(k) >= 4 and k not in seen_top:
                seen_top.add(k)
                top_counts[k] = top_counts.get(k, 0) + 1
        seen_bot = set()
        for ln in non_empty[-4:]:
            k = _norm_line(ln)
            if len(k) >= 4 and k not in seen_bot:
                seen_bot.add(k)
                bot_counts[k] = bot_counts.get(k, 0) + 1

    threshold = max(3, int(n_pages * 0.5))
    rep_top = {k for k, cnt in top_counts.items() if cnt >= threshold}
    rep_bot = {k for k, cnt in bot_counts.items() if cnt >= threshold}
    if not rep_top and not rep_bot:
        return pages_compact

    seen_once_top = set()
    seen_once_bot = set()
    cleaned_pages: List[str] = []

    for lines in split_pages:
        non_empty_indices = [i for i, ln in enumerate(lines) if ln.strip()]
        top_zone = set(non_empty_indices[:5])
        bot_zone = set(non_empty_indices[-4:])
        out_lines: List[str] = []
        for idx, ln in enumerate(lines):
            if not ln.strip():
                out_lines.append(ln)
                continue
            k = _norm_line(ln)
            if idx in top_zone and k in rep_top:
                if k not in seen_once_top:
                    seen_once_top.add(k)
                    out_lines.append(ln)
                continue
            if idx in bot_zone and k in rep_bot:
                if k not in seen_once_bot:
                    seen_once_bot.add(k)
                    out_lines.append(ln)
                continue
            out_lines.append(ln)
        cleaned_pages.append(re.sub(r"\n{3,}", "\n\n", "\n".join(out_lines)).strip())

    return cleaned_pages


def _is_revision_history_table(header_rows: List[List[str]]) -> bool:
    """Detect document revision history tables without false-matching reference tables."""
    joined = " ".join(" ".join(r) for r in header_rows[:2])
    norm = re.sub(r"\s+", "", joined).lower()
    if not norm:
        return False
    if "개정번호" in norm:
        return True
    if "개정" in norm and any(k in norm for k in ("시행일", "변경번호", "개정사유", "승인일", "개정내용")):
        return True
    if "revision" in norm and any(k in norm for k in ("date", "history", "author", "change", "effective")):
        return True
    return False


def _detect_docx_heading_style_ids(zf: zipfile.ZipFile) -> tuple[set[str], set[str]]:
    """
    Detect Attachment/Appendix style IDs and Level-1 heading style IDs from word/styles.xml.
    Attachment styles are resolved first and explicitly excluded from L1 style IDs so
    DFAttachment (which also sets outlineLvl=0) is never misclassified as numbered L1.
    """
    att_ids: set[str] = {"Attachment", "DFAttachment"}
    l1_ids: set[str] = {"1", "Heading1", "heading 1"}

    if "word/styles.xml" not in zf.namelist():
        return l1_ids, att_ids

    try:
        styles_xml = ET.fromstring(zf.read("word/styles.xml"))
    except Exception:
        return l1_ids, att_ids

    # Pass 1: identify attachment/appendix styles first
    for st in styles_xml.findall(f"./{W_NS}style"):
        if st.attrib.get(f"{W_NS}type") != "paragraph":
            continue
        sid = st.attrib.get(f"{W_NS}styleId", "")
        if not sid:
            continue
        name_el = st.find(f"./{W_NS}name")
        sname = (name_el.attrib.get(f"{W_NS}val", "") if name_el is not None else "").strip().lower()
        sid_low = sid.lower()
        if "attachment" in sid_low or "attachment" in sname or "appendix" in sname or "부록" in sname:
            att_ids.add(sid)

    # Pass 2: identify L1 heading styles (excluding att_ids)
    for st in styles_xml.findall(f"./{W_NS}style"):
        if st.attrib.get(f"{W_NS}type") != "paragraph":
            continue
        sid = st.attrib.get(f"{W_NS}styleId", "")
        if not sid or sid in att_ids:
            continue
        name_el = st.find(f"./{W_NS}name")
        sname = (name_el.attrib.get(f"{W_NS}val", "") if name_el is not None else "").strip().lower()
        out_el = st.find(f"./{W_NS}pPr/{W_NS}outlineLvl")
        out_val = out_el.attrib.get(f"{W_NS}val", "") if out_el is not None else ""
        if out_val == "0" or sname in ("heading 1", "제목 1"):
            l1_ids.add(sid)

    l1_ids -= att_ids
    return l1_ids, att_ids


_FALLBACK_L1_RE = re.compile(r"^\s*([1-9]|[12]\d|30)\.\s+\S")


def parse_document_full(
    file_path: Path,
    max_chars: int = 180000,
    include_blueprint: bool = False,
    *,
    extract_figures: bool = False,
    figure_id_prefix: str = "IMG",
    figure_start_index: int = 1,
) -> Dict[str, Any]:
    """Full text, table, and footnote extraction for AI context & deterministic number auditing."""
    ext = file_path.suffix.lower()
    result: Dict[str, Any] = {
        "filename": file_path.name,
        "ext": ext,
        "page_count": None,
        "full_text": "",
        "pages": [],
        "parse_warnings": [],
    }

    if ext == ".pdf":
        import pymupdf as fitz  # PyMuPDF

        with fitz.open(file_path) as doc:
            n_pages = len(doc)
            result["page_count"] = n_pages
            compact_pages: List[str] = []
            low_text_pages: List[int] = []
            for idx, page in enumerate(doc):
                p_num = idx + 1
                raw_txt = (page.get_text("text", sort=True) or "").strip()
                # Preserve 100% raw page text for deterministic numeric auditing (auditor.py).
                # NOTE: no synthetic "--- [Page N / M] ---" header here, otherwise page numbers
                # themselves would create false-positive numeric matches in auditor.py.
                result["pages"].append({"page": p_num, "text": raw_txt})
                if len(raw_txt) < LOW_TEXT_PAGE_CHARS:
                    low_text_pages.append(p_num)

                audit_summary = _compact_esign_audit_page(raw_txt)
                if audit_summary is not None:
                    compact_page = compact_text_for_prompt(audit_summary)
                else:
                    compact_page = compact_text_for_prompt(raw_txt)
                compact_pages.append(compact_page)

            deduped_pages = _strip_repeated_pdf_headers_footers(compact_pages)
            low_set = set(low_text_pages)

            fig_by_page: Dict[int, List[Dict[str, Any]]] = {}
            anchor_formatter = None
            if extract_figures:
                try:
                    from app.pdf_figures import format_figure_anchor, scan_pdf_figures

                    scan_res = scan_pdf_figures(
                        file_path,
                        id_prefix=figure_id_prefix,
                        start_index=figure_start_index,
                    )
                    result["figure_catalog"] = scan_res.get("figures") or []
                    result["figure_scan_meta"] = {
                        k: v for k, v in scan_res.items() if k not in ("figures", "by_page")
                    }
                    fig_by_page = scan_res.get("by_page") or {}
                    anchor_formatter = format_figure_anchor
                    result["body_figure_count"] = len(result["figure_catalog"])
                except Exception as exc:
                    result["parse_warnings"].append(f"{file_path.name}: 도해 스캔 생략 ({exc})")

            if "body_figure_count" not in result:
                # Lightweight body-figure count for PDF exemplars/target drafts (excluding repeated header/footer logos)
                try:
                    xref_pages: Dict[int, set] = {}
                    for idx_p, pg in enumerate(doc):
                        for img_info in pg.get_images(full=False):
                            xr = int(img_info[0])
                            xref_pages.setdefault(xr, set()).add(idx_p)
                    rep_thresh = max(3, int(n_pages * 0.25)) if n_pages >= 4 else 999
                    result["body_figure_count"] = sum(
                        len(pgs) for pgs in xref_pages.values() if len(pgs) < rep_thresh
                    )
                except Exception:
                    result["body_figure_count"] = None

            prompt_chunks: List[str] = []
            for i, txt in enumerate(deduped_pages, start=1):
                body = txt
                if i in low_set and not body.strip():
                    body = "[이 페이지는 텍스트가 추출되지 않았습니다 — 스캔 이미지 페이지일 수 있음]"
                if fig_by_page.get(i) and anchor_formatter is not None:
                    anchors = "\n".join(anchor_formatter(fg) for fg in fig_by_page[i])
                    body = f"{body}\n{anchors}" if body.strip() else anchors
                prompt_chunks.append(f"--- [Page {i} / {n_pages}] ---\n{body}")
            full = "\n\n".join(prompt_chunks)
            result["low_text_pages"] = low_text_pages
            if low_text_pages and (len(low_text_pages) >= 2 or len(low_text_pages) == n_pages):
                result["parse_warnings"].append(
                    f"{file_path.name}: 총 {n_pages}p 중 {len(low_text_pages)}p"
                    f"({_format_page_ranges(low_text_pages)}) 텍스트 미검출 — "
                    "스캔 이미지 페이지 내용은 분석에서 누락될 수 있습니다."
                )
            if len(full) > max_chars:
                result["parse_warnings"].append(
                    f"{file_path.name}: 추출 텍스트가 안전 상한({max_chars:,}자)을 넘어 뒷부분이 생략되었습니다."
                )
            result["full_text"] = full[:max_chars]

    elif ext == ".docx":
        meta = extract_docx_revision_meta(file_path)
        result["page_count"] = meta.get("estimated_pages")
        result["revision_meta"] = meta
        header_lines: List[str] = []
        if meta.get("header_label"):
            header_lines.append(f"[Header Label] {meta['header_label']}")
        if meta.get("header_title"):
            header_lines.append(f"[Header Title] {meta['header_title']}")

        l1_sections: List[str] = []
        att_sections: List[str] = []
        table_summaries: List[str] = []
        lines_out: List[str] = []
        # Track body elements for optional section-density blueprint
        body_events: List[Dict[str, Any]] = []

        def _extract_p_text_with_fn(p_el: ET.Element) -> str:
            parts: List[str] = []
            for el in p_el.iter():
                if el.tag == f"{W_NS}t" and el.text:
                    parts.append(el.text)
                elif el.tag == f"{W_NS}footnoteReference":
                    fid_ref = el.attrib.get(f"{W_NS}id", "")
                    if fid_ref:
                        parts.append(f"[FN:{fid_ref}]")
            return "".join(parts).strip()

        with zipfile.ZipFile(file_path, "r") as zf:
            l1_style_ids, att_style_ids = _detect_docx_heading_style_ids(zf)
            fn_map: Dict[str, str] = {}
            if "word/footnotes.xml" in zf.namelist():
                fn_xml = ET.fromstring(zf.read("word/footnotes.xml"))
                for fn in fn_xml.findall(f"./{W_NS}footnote"):
                    fid = fn.attrib.get(f"{W_NS}id", "")
                    ftype = fn.attrib.get(f"{W_NS}type", "")
                    if ftype or fid in ("-1", "0"):
                        continue
                    ftxt = "".join(t.text or "" for t in fn.findall(f".//{W_NS}t")).strip()
                    if ftxt:
                        fn_map[fid] = ftxt

            doc_xml = ET.fromstring(zf.read("word/document.xml"))
            body = doc_xml.find(f"./{W_NS}body")
            # Count embedded body figures (drawings/legacy picts inside <w:body>, excluding header/footer logos)
            body_fig_count = 0
            if body is not None:
                body_fig_count = len(body.findall(f".//{W_NS}drawing")) + len(body.findall(f".//{W_NS}pict"))
            result["body_figure_count"] = body_fig_count
            style_tags = (
                "1", "2", "3", "4",
                "Heading1", "Heading2", "Heading3", "Heading4",
                "Attachment", "DFAttachment",
                "21", "INTTextIndent", "INTText", "3-",
            )
            if body is not None:
                tbl_idx = 0
                for child in body:
                    if child.tag == f"{W_NS}p":
                        p_style_el = child.find(f"./{W_NS}pPr/{W_NS}pStyle")
                        st_val = p_style_el.attrib.get(f"{W_NS}val", "") if p_style_el is not None else ""
                        direct_out_el = child.find(f"./{W_NS}pPr/{W_NS}outlineLvl")
                        direct_out = direct_out_el.attrib.get(f"{W_NS}val", "") if direct_out_el is not None else ""
                        txt = _extract_p_text_with_fn(child)
                        if txt:
                            kind = "body"
                            if st_val in att_style_ids:
                                att_sections.append(txt)
                                kind = "att"
                            elif st_val in l1_style_ids or direct_out == "0":
                                l1_sections.append(txt)
                                kind = "l1"
                            body_events.append({"kind": kind, "text": txt, "chars": len(txt)})
                            prefix = f"[Style:{st_val}] " if (st_val in style_tags or st_val in l1_style_ids or st_val in att_style_ids) else ""
                            lines_out.append(f"{prefix}{txt}")
                    elif child.tag == f"{W_NS}tbl":
                        tbl_idx += 1
                        lines_out.append("[Table]")
                        trs = child.findall(f"./{W_NS}tr")
                        all_rows: List[List[str]] = []
                        for tr in trs:
                            row_cells = []
                            for tc in tr.findall(f"./{W_NS}tc"):
                                ps = []
                                for p in tc.findall(f"./{W_NS}p"):
                                    p_txt = _extract_p_text_with_fn(p)
                                    if p_txt:
                                        ps.append(p_txt)
                                cell_str = " / ".join(ps)
                                row_cells.append(cell_str)
                            all_rows.append(row_cells)
                            lines_out.append("  " + " | ".join(row_cells))
                        if all_rows:
                            first_row_cells = all_rows[0]
                            hdr_preview = " | ".join(c[:20] for c in first_row_cells[:5] if c)
                            table_summaries.append(f"T{tbl_idx}({len(all_rows)}r x {len(first_row_cells)}c: {hdr_preview})")
                            is_rev_tbl = _is_revision_history_table(all_rows)
                            body_events.append({
                                "kind": "table",
                                "rows": len(all_rows),
                                "is_rev_history": is_rev_tbl,
                            })

            if fn_map:
                lines_out.append("[Footnotes]")
                for fid, ftxt in fn_map.items():
                    lines_out.append(f"  FN[{fid}]: {ftxt}")

        blueprint: List[str] = []
        if include_blueprint:
            # Fallback L1 detection for unstyled .docx documents
            if not l1_sections and not att_sections:
                for ev in body_events:
                    if ev["kind"] == "body":
                        t = ev["text"]
                        if len(t) <= 80 and _FALLBACK_L1_RE.match(t):
                            ev["kind"] = "l1"
                            l1_sections.append(t)

            # Aggregate per-section density (paragraphs, tables/rows, body chars)
            section_stats: List[Dict[str, Any]] = []
            cur_sec: Optional[Dict[str, Any]] = None
            for ev in body_events:
                if ev["kind"] in ("l1", "att"):
                    cur_sec = {
                        "title": ev["text"][:40],
                        "paras": 0,
                        "tables": 0,
                        "table_rows": 0,
                        "chars": 0,
                    }
                    section_stats.append(cur_sec)
                elif cur_sec is not None:
                    if ev["kind"] == "body":
                        cur_sec["paras"] += 1
                        cur_sec["chars"] += ev["chars"]
                    elif ev["kind"] == "table" and not ev.get("is_rev_history"):
                        cur_sec["tables"] += 1
                        cur_sec["table_rows"] += ev["rows"]

            density_parts: List[str] = []
            for st_item in section_stats[:18]:
                metrics: List[str] = []
                if st_item["paras"] > 0:
                    metrics.append(f"{st_item['paras']}문단")
                if st_item["tables"] > 0:
                    metrics.append(f"{st_item['tables']}표·{st_item['table_rows']}행")
                if st_item["chars"] > 0:
                    rounded = max(20, int(round(st_item["chars"] / 10.0) * 10))
                    metrics.append(f"본문~{rounded}자")
                if not metrics:
                    metrics.append("제목만")
                density_parts.append(f"{st_item['title']} ({', '.join(metrics)})")

            blueprint.append("[Structural Blueprint]")
            if l1_sections:
                blueprint.append("  L1 Headings: " + " -> ".join(l1_sections[:16]))
            if att_sections:
                blueprint.append("  Attachment Headings (번호 없음): " + " | ".join(att_sections))
            if density_parts:
                blueprint.append("  Section Density: " + " | ".join(density_parts))
            if table_summaries:
                blueprint.append("  Tables: " + "; ".join(table_summaries[:12]))
            blueprint.append(f"  Footnotes Count: {len(fn_map)}")

        combined_lines = header_lines + blueprint + lines_out
        result["full_text"] = "\n".join(combined_lines)[:max_chars]

    elif ext in (".xlsx", ".xlsm"):
        import openpyxl

        # read_only=True keeps memory flat for huge workbooks; reset_dimensions() guards against
        # broken <dimension ref="A1"/> metadata written by instruments/ERP exporters.
        wb = openpyxl.load_workbook(file_path, read_only=True, data_only=True)
        sheet_texts: List[str] = []
        truncated = False
        try:
            result["page_count"] = len(wb.sheetnames)
            total_len = 0
            for sname in wb.sheetnames:
                ws = wb[sname]
                if not hasattr(ws, "iter_rows"):
                    continue
                if hasattr(ws, "reset_dimensions"):
                    try:
                        ws.reset_dimensions()
                    except Exception:
                        pass
                rows_txt = [f"--- [Sheet: {sname}] ---"]
                for row in ws.iter_rows(values_only=True):
                    cells = ["" if c is None else str(c).strip() for c in row]
                    while cells and cells[-1] == "":
                        cells.pop()
                    if not any(cells):
                        continue
                    line = " | ".join(cells)
                    rows_txt.append(line)
                    total_len += len(line) + 1
                    if total_len > max_chars:
                        truncated = True
                        break
                sheet_texts.append("\n".join(rows_txt))
                if truncated:
                    break
        finally:
            wb.close()
        if truncated:
            result["parse_warnings"].append(
                f"{file_path.name}: 시트 데이터가 안전 상한({max_chars:,}자)을 넘어 뒷부분이 생략되었습니다."
            )
        result["full_text"] = "\n\n".join(sheet_texts)[:max_chars]

    elif ext == ".pptx":
        from pptx import Presentation

        prs = Presentation(str(file_path))
        result["page_count"] = len(prs.slides)
        slides_txt: List[str] = []
        for idx, slide in enumerate(prs.slides):
            s_lines = [f"--- [Slide {idx+1}] ---"]
            for shape in slide.shapes:
                if shape.has_text_frame:
                    t = shape.text_frame.text.strip()
                    if t:
                        s_lines.append(t)
                if shape.has_table:
                    for r in shape.table.rows:
                        s_lines.append(" | ".join(c.text.strip().replace("\n", " ") for c in r.cells))
            slides_txt.append("\n".join(s_lines))
        result["full_text"] = "\n\n".join(slides_txt)[:max_chars]

    elif ext in EMAIL_EXTS:
        from app.source_formats import parse_email_file

        parsed_mail = parse_email_file(file_path)
        result["source_kind"] = "email"
        result["email_subject"] = parsed_mail.get("subject") or ""
        result["email_date"] = parsed_mail.get("date") or ""
        atts = parsed_mail.get("attachments") or []
        result["email_attachment_count"] = len(atts)
        if atts:
            more = " 외" if len(atts) > 5 else ""
            result["parse_warnings"].append(
                f"{file_path.name}: 메일 첨부파일 {len(atts)}건({', '.join(atts[:5])}{more})은 "
                "자동 분석되지 않았습니다. 필요한 문서는 직접 첨부해 주세요."
            )
        result["full_text"] = parsed_mail["full_text"][:max_chars]

    elif ext in HTML_EXTS:
        from app.source_formats import parse_html_file

        result["source_kind"] = "html"
        result["full_text"] = parse_html_file(file_path)[:max_chars]

    elif ext in PLAIN_TEXT_EXTS:
        from app.source_formats import read_text_auto

        result["full_text"] = read_text_auto(file_path)[:max_chars]

    else:
        from app.source_formats import looks_binary, read_text_auto

        if looks_binary(file_path):
            result["full_text"] = f"[지원하지 않는 형식의 파일입니다: {file_path.name}]"
            result["parse_warnings"].append(
                f"{file_path.name}: 지원하지 않는 파일 형식({ext or '확장자 없음'})이라 내용을 읽지 못했습니다."
            )
        else:
            try:
                result["full_text"] = read_text_auto(file_path)[:max_chars]
            except Exception as e:
                result["full_text"] = f"[Binary/Unsupported text preview: {e}]"

    return result
