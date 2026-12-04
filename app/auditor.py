import re
from typing import Any, Dict, List, Set, Tuple


def _is_reference_section(sec_name: str) -> bool:
    up = (sec_name or "").upper()
    return any(k in up for k in ("관련 문서", "INTERNAL REFERENCES", "참고 문헌", "REFERENCES"))


def _is_standard_ref_token(tok: str) -> bool:
    up = tok.upper()
    if up.startswith(("GC-SOP-", "FDA-", "PI ", "ASTM", "USP", "TR-")):
        return True
    if tok in ("21", "211.65", "007", "2003", "0145"):
        return True
    return False


def run_deterministic_audit(
    spec: Dict[str, Any],
    parsed_inputs: Dict[str, List[Dict[str, Any]]],
    instructions: str = "",
) -> Dict[str, Any]:
    """
    1. Collect all [확인 필요...] yellow-highlighted placeholders with exact section context.
    2. Deterministically verify every multi-digit/decimal number & lot/report ID in the output
       against PRIMARY inputs (source_data, instructions, target_draft, reference),
       separating EXEMPLAR-only matches to detect GMP cross-contamination!
    """
    needs_check_items: List[Dict[str, str]] = []
    extracted_snippets: List[Tuple[str, str, str, str]] = []

    current_l1_sec = "도입부"
    current_sec = "도입부"

    def scan_text(txt: str, location_type: str) -> None:
        if not txt:
            return
        for m in re.finditer(r"\[확인\s*필요[^\]]*\]", txt):
            needs_check_items.append({
                "section": current_sec,
                "location": location_type,
                "placeholder": m.group(0),
            })
        extracted_snippets.append((current_l1_sec, current_sec, location_type, txt))

    for blk in spec.get("blocks") or []:
        btype = blk.get("type", "paragraph")
        if btype == "attachment_heading":
            txt_clean = re.sub(r"\{\{.*?\}\}", "", blk.get("text", "")).strip() or current_sec
            current_l1_sec = txt_clean
            current_sec = txt_clean
            scan_text(blk.get("text", ""), "부록 제목")
        elif btype == "heading":
            lvl = int(blk.get("level", 1) or 1)
            if lvl == 1:
                txt_clean = re.sub(r"\{\{.*?\}\}", "", blk.get("text", "")).strip() or current_sec
                current_l1_sec = txt_clean
                current_sec = txt_clean
                scan_text(blk.get("text", ""), "제목")
            elif lvl == 2:
                current_sec = re.sub(r"\{\{.*?\}\}", "", blk.get("text", "")).strip() or current_sec
                scan_text(blk.get("text", ""), "제목")
            else:
                scan_text(blk.get("text", ""), "세부 조항")
        elif btype in ("paragraph", "caption"):
            scan_text(blk.get("text", ""), "본문 문단" if btype == "paragraph" else "표 제목")
        elif btype == "bullets":
            for it in blk.get("items") or []:
                scan_text(str(it), "목록 항목")
        elif btype == "table":
            for r_i, row in enumerate(blk.get("rows") or []):
                for cell in row:
                    raw = cell.get("text", "") if isinstance(cell, dict) else str(cell)
                    if isinstance(raw, list):
                        raw = " ".join(str(x) for x in raw)
                    scan_text(raw, f"표 {r_i+1}행")

    rev_hist = spec.get("revision_history") or {}
    if rev_hist.get("doc_number"):
        scan_text(str(rev_hist["doc_number"]), "문서 변경 이력 (문서번호)")
    for ent in rev_hist.get("entries") or []:
        for k in ("eff_date", "change_no", "summary", "reason"):
            scan_text(str(ent.get(k, "")), f"개정이력 {ent.get('rev', '')}")

    # Separate primary fact sources from exemplar benchmark sources
    primary_sources: List[Dict[str, Any]] = []
    exemplar_sources: List[Dict[str, Any]] = []

    for slot_name in ("source_data", "target_draft", "reference", "exemplar"):
        docs = parsed_inputs.get(slot_name) or []
        target_list = exemplar_sources if slot_name == "exemplar" else primary_sources
        for d in docs:
            fname = d.get("filename", slot_name)
            pages = d.get("pages") or []
            if pages:
                for pg in pages:
                    raw_p = pg.get("text", "")
                    target_list.append({
                        "source": f"{fname} (p.{pg['page']})",
                        "slot": slot_name,
                        "raw": raw_p,
                        "norm": raw_p.replace(",", ""),
                    })
            else:
                raw_f = d.get("full_text", "")
                target_list.append({
                    "source": fname,
                    "slot": slot_name,
                    "raw": raw_f,
                    "norm": raw_f.replace(",", ""),
                })

    if instructions:
        primary_sources.insert(0, {
            "source": "사용자 작성 지시사항",
            "slot": "instructions",
            "raw": instructions,
            "norm": instructions.replace(",", ""),
        })

    verified_traces: List[Dict[str, str]] = []
    exemplar_leakage_warnings: List[Dict[str, str]] = []
    unverified_warnings: List[Dict[str, str]] = []
    seen_tokens: Set[str] = set()
    seen_leak_tokens: Set[str] = set()

    # 1. Explicit check for exemplar-unique identifiers (doc_number, header code, change_no)
    primary_blob = "\n".join(cs["raw"] for cs in primary_sources)
    exemplar_id_candidates: List[Tuple[str, str]] = []
    for ex_doc in (parsed_inputs.get("exemplar") or []):
        rm = ex_doc.get("revision_meta") or {}
        if rm.get("doc_number"):
            exemplar_id_candidates.append((str(rm["doc_number"]).strip(), "모범 선례 문서번호"))
        if rm.get("change_no"):
            exemplar_id_candidates.append((str(rm["change_no"]).strip(), "모범 선례 변경번호"))
        ht = str(rm.get("header_title") or ex_doc.get("filename") or "")
        m_code = re.search(r"\([^)]*,(\d{4}),\d+\)", ht)
        if m_code:
            exemplar_id_candidates.append((m_code.group(1), "모범 선례 관리번호"))

    for cand_id, cand_label in exemplar_id_candidates:
        if not cand_id or cand_id in primary_blob:
            continue
        for _l1, sec, loc, txt in extracted_snippets:
            if cand_id in txt and cand_id not in seen_leak_tokens:
                seen_leak_tokens.add(cand_id)
                exemplar_leakage_warnings.append({
                    "token": cand_id,
                    "section": sec,
                    "location": loc,
                    "note": f"⚠ {cand_label}({cand_id})가 원천·지시사항 없이 본문에 잔존함 (교차오염 의심)",
                })
                break

    benign_numbers = {
        "01", "02", "03", "04", "05", "06", "10", "11", "12", "100", "2025", "2026", "1995", "2004", "2011"
    }
    token_pattern = re.compile(
        r"\b(?:R-\d{2}-\d{7}-[A-Z0-9-]+|GC-[A-Z]+-\d+|CHANGE-[A-Z]+-\d{2}-\d+|\d+\.\d+|\d{1,3}(?:,\d{3})+|\d{2,})\b"
    )

    for l1_sec, sec, loc, txt in extracted_snippets:
        clean_txt = re.sub(r"\{\{(?:B|SUP|SUB|CHECK):(.*?)\}\}", r"\1", txt)
        clean_txt = re.sub(r"\{\{FN:\d+\}\}", "", clean_txt)
        for m in token_pattern.finditer(clean_txt):
            tok = m.group(0)
            norm_tok = tok.replace(",", "")
            if norm_tok in seen_tokens or norm_tok in benign_numbers:
                continue
            seen_tokens.add(norm_tok)

            matched_primary = None
            for cs in primary_sources:
                if tok in cs["raw"] or norm_tok in cs["norm"]:
                    matched_primary = cs["source"]
                    break

            if not matched_primary and norm_tok.isdigit():
                val_int = int(norm_tok)
                for s_name in ("source_data", "target_draft", "reference"):
                    for d in (parsed_inputs.get(s_name) or []):
                        if d.get("page_count") == val_int:
                            matched_primary = f"{d['filename']} (자동 카운트 총 {val_int}p)"
                            break
                    if matched_primary:
                        break

            if matched_primary:
                verified_traces.append({
                    "token": tok,
                    "section": sec,
                    "location": loc,
                    "matched_source": matched_primary,
                })
                continue

            matched_exemplar = None
            for cs in exemplar_sources:
                if tok in cs["raw"] or norm_tok in cs["norm"]:
                    matched_exemplar = cs["source"]
                    break

            if matched_exemplar:
                is_std_sop_or_def = (
                    tok.startswith("GC-SOP-")
                    or (_is_reference_section(sec) and _is_standard_ref_token(tok))
                    or ("용어정의" in l1_sec.upper() or "DEFINITIONS" in l1_sec.upper())
                )
                if is_std_sop_or_def:
                    verified_traces.append({
                        "token": tok,
                        "section": sec,
                        "location": loc,
                        "matched_source": f"{matched_exemplar} (선례 공통 SOP/용어 참조)",
                    })
                elif norm_tok not in seen_leak_tokens:
                    seen_leak_tokens.add(norm_tok)
                    exemplar_leakage_warnings.append({
                        "token": tok,
                        "section": sec,
                        "location": loc,
                        "note": f"⚠ 원천 자료에는 없고 모범 선례({matched_exemplar})에만 존재하는 값 (타 제품 수치/코드 혼입 여부 확인)",
                    })
                continue

            unverified_warnings.append({
                "token": tok,
                "section": sec,
                "location": loc,
                "note": "원천 텍스트 내 직접 일치 없음 (단위 환산·1/2 계산값 여부 확인 권장)",
            })

    return {
        "needs_check_count": len(needs_check_items),
        "needs_check_items": needs_check_items,
        "verified_count": len(verified_traces),
        "verified_traces": verified_traces[:80],
        "exemplar_leakage_count": len(exemplar_leakage_warnings),
        "exemplar_leakage_warnings": exemplar_leakage_warnings[:30],
        "warning_count": len(unverified_warnings),
        "unverified_warnings": unverified_warnings[:30],
    }
