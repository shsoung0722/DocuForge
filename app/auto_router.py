import re
from pathlib import Path
from typing import Any, Dict, List


from app.config import resolve_preset_path


def analyze_workspace_routing(
    source_files: List[Dict[str, Any]],
    exemplar_files: List[Dict[str, Any]],
    target_draft_files: List[Dict[str, Any]],
    reference_files: List[Dict[str, Any]],
    instructions: str = "",
    preset_enabled: bool = False,
    preset_filename: str = "",
) -> Dict[str, Any]:
    """
    Zero-Tab Smart Router:
    Automatically determines authoring mode, revision status (01 vs 02+),
    3-tier style inheritance source, and recommended output format.
    """
    has_source = len(source_files) > 0
    has_exemplar = len(exemplar_files) > 0
    has_target = len(target_draft_files) > 0

    # 1. Determine Revision Mode from Slot ③ (Target Draft)
    revision_info: Dict[str, Any] = {
        "is_revision": False,
        "current_rev": None,
        "target_rev": "01",
        "doc_number": "",
        "header_title": "",
        "change_no": "",
        "author": "",
        "prev_eff_date": "",
        "needs_prev_date_input": False,
        "status_badge": "신규 제정 (개정번호 01)",
    }

    if has_target:
        t_file = target_draft_files[0]
        rm = t_file.get("revision_meta") or {}
        cur_rev = rm.get("latest_rev") or "01"
        nxt_rev = rm.get("next_rev") or "02"
        prev_date = rm.get("latest_eff_date") or ""
        needs_date = bool(rm.get("needs_prev_date_input", False))
        revision_info.update({
            "is_revision": True,
            "current_rev": cur_rev,
            "target_rev": nxt_rev,
            "doc_number": rm.get("doc_number", ""),
            "header_title": rm.get("header_title", ""),
            "change_no": rm.get("change_no", ""),
            "author": rm.get("author", ""),
            "prev_eff_date": "" if needs_date else prev_date,
            "needs_prev_date_input": needs_date,
            "status_badge": f"자동 개정 감지 ({cur_rev} → {nxt_rev} 개정)",
        })

    # 2. Determine Authoring Mode from Slot combination
    if not has_source and not has_exemplar and not has_target:
        mode_code = "idle"
        mode_title = "파일 대기 중"
        mode_desc = "원천 데이터(①) 또는 모범 선례·개정 원본(②·③) 카드에서 파일을 선택하면 작성 모드가 자동으로 결정됩니다."
    elif has_source and has_exemplar and has_target:
        mode_code = "exemplar_revision"
        mode_title = f"선례 기반 문서 개정 ({revision_info['current_rev']} → {revision_info['target_rev']})"
        mode_desc = "개정 대상 원본(③)의 기존 내용과 서식을 승계하면서, 모범 선례(②)의 구성 기준에 맞춰 원천 데이터(①)의 신규 결과를 반영합니다."
    elif has_source and has_exemplar and not has_target:
        mode_code = "exemplar_new"
        mode_title = "선례 기반 신규 제정 (개정번호 01)"
        mode_desc = "모범 선례 문서(②)의 목차·표 구성·문체를 기준으로 삼아, 원천 데이터(①)의 수치와 근거로 신규 문서(01)를 작성합니다."
    elif has_source and not has_exemplar and has_target:
        mode_code = "data_revision"
        mode_title = f"데이터 추가 문서 개정 ({revision_info['current_rev']} → {revision_info['target_rev']})"
        mode_desc = "개정 대상 원본(③)에 원천 데이터(①)의 추가 결과를 반영하여 다음 개정본으로 작성합니다."
    elif has_source and not has_exemplar and not has_target:
        mode_code = "standard_scratch"
        mode_title = "기본 양식 기반 신규 작성 (개정번호 01)"
        mode_desc = "기본 표준 보고서 양식을 바탕으로 원천 데이터(①)를 분석해 신규 초안(01)을 작성합니다."
    else:
        # No source data, only exemplar and/or target draft
        mode_code = "document_adaptation"
        mode_title = "기존 문서 기반 파생 작성"
        mode_desc = "기존 유사 문서(②·③)와 작성 지시사항(⑤)을 바탕으로 신규 계획서, SOP 개정안 또는 보고서 초안을 작성합니다."

    # 3. Style Inheritance Cascade for Word (.docx)
    target_docx = next((f for f in target_draft_files if f.get("ext") == ".docx"), None)
    exemplar_docx = next((f for f in exemplar_files if f.get("ext") == ".docx"), None)
    user_preset_path = resolve_preset_path(preset_filename) if preset_enabled else None

    if preset_enabled and user_preset_path:
        style_source = {
            "tier": 3,
            "type": "user_preset",
            "filename": user_preset_path.name,
            "path": str(user_preset_path),
            "description": f"사용자 프리셋(.docx) 적용 — '{user_preset_path.name}' 서식 사용",
        }
    elif target_docx:
        style_source = {
            "tier": 1,
            "type": "target_draft",
            "filename": target_docx["filename"],
            "path": target_docx["path"],
            "description": f"개정 원본(.docx) 서식 승계 — '{target_docx['filename']}'의 머리글·로고·스타일 유지",
        }
    elif exemplar_docx:
        style_source = {
            "tier": 2,
            "type": "exemplar_docx",
            "filename": exemplar_docx["filename"],
            "path": exemplar_docx["path"],
            "description": f"모범 선례(.docx) 서식 활용 — '{exemplar_docx['filename']}'의 머리글·스타일 적용",
        }
    else:
        style_source = {
            "tier": 0,
            "type": "preset_missing",
            "filename": "",
            "path": None,
            "description": "프리셋 미설정 (프리셋을 켜고 presets 폴더의 .docx를 선택하거나 선례·원본을 첨부하세요)",
        }

    # 4. Smart Output Format Recommendation
    inst_lower = (instructions or "").lower()
    all_exts = [f.get("ext", "") for f in (exemplar_files + target_draft_files)]
    src_exts = [f.get("ext", "") for f in source_files]

    if any(k in inst_lower for k in ["ppt", "파워포인트", "발표", "장표", "슬라이드"]) or ".pptx" in all_exts:
        rec_fmt = "pptx"
        rec_reason = "지시사항 또는 선례 문서에 발표/슬라이드 장표 성격이 감지되어 PowerPoint(.pptx)를 추천합니다."
    elif (
        any(k in inst_lower for k in ["엑셀", "excel", "집계표", "시트", "스프레드시트"])
        or ".xlsx" in all_exts
        or (len(src_exts) >= 3 and all(e in (".xlsx", ".csv") for e in src_exts))
    ):
        rec_fmt = "xlsx"
        rec_reason = "다중 데이터 집계·표 비교 성격이 강하여 Excel(.xlsx) 출력을 추천합니다."
    else:
        rec_fmt = "docx"
        rec_reason = "보고서·계획서·기술검토 문서 작성에 가장 적합한 Word(.docx) 출력을 추천합니다."

    # 5. Compute smart default output filename (without extension)
    # In exemplar_new mode, leave suggested_filename empty so AI's output_filename applies cleanly
    # instead of hard-locking the exemplar's legacy document ID.
    suggested_raw = ""
    if revision_info.get("header_title"):
        suggested_raw = str(revision_info["header_title"]).strip()
    elif has_target:
        suggested_raw = Path(str(target_draft_files[0].get("filename") or "")).stem
    elif has_exemplar:
        suggested_raw = ""
    elif has_source:
        suggested_raw = Path(str(source_files[0].get("filename") or "")).stem + "_보고서"
    else:
        suggested_raw = "DocuForge_문서"
    suggested_filename = (re.sub(r'[\\/:*?"<>|]+', "_", suggested_raw).strip() if suggested_raw else "")

    return {
        "mode_code": mode_code,
        "mode_title": mode_title,
        "mode_description": mode_desc,
        "revision_info": revision_info,
        "style_source": style_source,
        "suggested_filename": suggested_filename,
        "format_recommendation": {
            "recommended": rec_fmt,
            "reason": rec_reason,
            "mvp_note": "Word(.docx)는 머리글·표 병합·목차까지 결재 수준 서식으로 생성되며, Excel 및 PowerPoint 출력도 지원합니다.",
        },
    }
