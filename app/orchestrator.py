import asyncio
import json
import re
import traceback
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from app.config import (
    DEFAULT_DOC_PROFILE,
    DEFAULT_OUTPUTS_DIR,
    DETAIL_LEVEL_LABELS,
    DIRECT_API_PROVIDERS,
    EXEMPLAR_MAX_CHARS,
    OPENAI_COMPAT_PROVIDERS,
    SOURCE_MAX_CHARS,
    VALID_DETAIL_LEVELS,
    VALID_PROVIDERS,
    load_settings,
    resolve_unified_api_config,
)
from app.large_source import (
    MAP_SYSTEM_PROMPT,
    JobCancelled,
    collect_parse_warnings,
    condense_entries_if_needed,
    load_audit_sources,
    resolve_token_budget,
    save_audit_sources,
)

DEFAULT_JSON_TIMEOUT_SEC = 600.0
MAP_CALL_TIMEOUT_SEC = 240.0


class ApiHttpError(RuntimeError):
    """HTTP error from a direct API call carrying status code / Retry-After for map-stage retries."""

    def __init__(self, message: str, status_code: Optional[int] = None, retry_after: Optional[float] = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retry_after = retry_after


def _extract_json_object(raw_text: str) -> Dict[str, Any]:
    cleaned = (raw_text or "").strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
    cleaned = re.sub(r"\s*```$", "", cleaned)

    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass

    first_brace = cleaned.find("{")
    if first_brace != -1:
        decoder = json.JSONDecoder()
        try:
            parsed, _ = decoder.raw_decode(cleaned[first_brace:])
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass

        m = re.search(r"\{[\s\S]*\}", cleaned)
        if m:
            parsed = json.loads(m.group(0))
            if isinstance(parsed, dict):
                return parsed

    # Trigger JSONDecodeError for caller's self-healing retry handler
    json.loads(cleaned if cleaned else "")
    raise json.JSONDecodeError("유효한 JSON 객체({ ... })를 찾을 수 없습니다.", cleaned, 0)


def normalize_detail_level(level: Any) -> str:
    val = str(level or "balanced").strip().lower()
    return val if val in VALID_DETAIL_LEVELS else "balanced"

SPEC_SCHEMA_GUIDE = """
반드시 아래 JSON 구조(DocumentSpec)만 유효한 JSON으로 출력하세요 (마크다운 코드펜스 없이 순수 JSON 객체만 출력):
{
  "document_title": "문서 머리글 및 표지에 들어갈 정식 제목 (예: 제균여과필터밸리데이션 보고서 (오창,26,3232,01))",
  "output_filename": "저장할 파일명(확장자 제외, 예: Greeneight_Injection_500IU_제균여과필터밸리데이션계획서_01)",
  "include_toc": true,
  "blocks": [
    {"type": "heading", "level": 1, "text": "목적 [PURPOSE]"},
    {"type": "heading", "level": 2, "text": "2단계 소제목"},
    {"type": "heading", "level": 3, "text": "3단계 번호가 자동 부여되는 조항 (예: 7.4.1, 8.4.1)"},
    {"type": "heading", "level": 4, "text": "4단계 번호가 자동 부여되는 세부 조항 (예: 7.4.1.1)"},
    {"type": "paragraph", "indent_level": 1, "text": "1단계 제목 바로 아래 번호 없는 일반 문단 (예: 목적 본문, 해당 사항 없음)"},
    {"type": "paragraph", "indent_level": 2, "text": "2단계 소제목 아래 번호 없는 들여쓰기 문단 (예: 용어정의 설명문)"},
    {"type": "paragraph", "indent_level": 3, "text": "번호 없이 3단계 아래 들여쓰기되는 일반 본문 문단 (위첨자는 10^7, cm^2 또는 {{SUP:2}}, 굵게는 {{B:텍스트}}, 각주 참조는 {{FN:1}}, 미확인 항목은 [확인 필요: 구체적 사유] 형식 사용)"},
    {"type": "paragraph", "indent_level": 4, "text": "번호 없이 4단계 아래 들여쓰기되는 일반 본문 문단"},
    {"type": "caption", "text": "[표 1. 원료 구성]"},
    {"type": "bullets", "style": "dash", "items": ["같은 위계에서 짧은 항목/단어 나열 1 (indent_level 1~4 선택 지정 가능, 생략 시 상위 제목 단계에 자동 정렬)", "항목 2"]},
    {"type": "bullets", "style": "dot", "items": ["같은 위계에서 짧은 항목/단어 나열 (•, 상위 제목 단계에 자동 정렬)"]},
    {
      "type": "table",
      "indent_level": 2,
      "col_weights": [20, 40, 40],
      "repeat_header": true,
      "has_header_row": false,
      "rows": [
        [
          {"text": "구분", "shaded": true, "bold": true},
          {"text": "조건", "shaded": true, "bold": true},
          {"text": "결과", "shaded": true, "bold": true}
        ],
        [
          {"text": "항목명", "shaded": true, "row_span": 2},
          "세부 조건 1",
          "[확인 필요: 성적서 미첨부]"
        ],
        [
          "세부 조건 2",
          "적합 (Pass)"
        ]
      ]
    },
    {"type": "attachment_heading", "text": "APPENDIX 1. 시험 항목 [TEST ITEMS]"},
    {"type": "attachment_heading", "text": "APPENDIX 2. 참여자 확인 [IDENTIFICATION OF PERSONNEL]"}
  ],
  "footnotes": [
    {"id": "1", "text": "각주 본문 설명"}
  ],
  "revision_history": {
    "doc_number": "문서번호 (원본/지시사항에 없으면 [확인 필요: 문서번호])",
    "doc_title": "문서 정식 명칭",
    "entries": [
      {
        "rev": "01",
        "eff_date": "서명 페이지\\n확인",
        "change_no": "변경번호 또는 [확인 필요: 변경번호]",
        "author": "작성자명",
        "items": "All",
        "summary": "핵심 제정/변경 사항 요약",
        "reason": "제정/개정 근거"
      }
    ]
  }
}

[절대 준수 규칙]
1. heading level 1, 2, 3, 4에는 앞에 '1.', '1.1.', '1.1.1.', '1.1.1.1.' 번호를 직접 적지 마세요! 워드 스타일이 자동으로 다단계 번호를 매깁니다. 단, APPENDIX 1 / APPENDIX 2처럼 목차에는 포함되되 번호가 붙지 않고 새 페이지에서 시작해야 하는 부록 제목은 반드시 `"type": "attachment_heading"`을 사용하세요(일반 `heading level 1` 사용 금지).
2. 본문에서는 **4단계(`heading level 1~4`)까지 다단계 번호 목록을 적용하는 것을 기본(디폴트)**으로 하세요. `bullets`(`dash`/`dot`)는 4단계 이하 하위 항목이거나 **같은 위계에서 짧은 항목/단어만 나열**할 때 사용하며, 들여쓰기는 직전 상위 제목(1~4단계)에 자동 정렬됩니다(필요 시 `"indent_level": 1~4` 명시 가능). `목적` 본문이나 `용어정의` 설명처럼 번호 없는 설명 문단은 `"type": "paragraph"`(`indent_level`: 1~4)를 사용하세요.
3. 표 스타일 규칙: `has_header_row` 기본값은 `false`입니다. 회색 음영(`"shaded": true`)과 굵게(`"bold": true`)는 실제 머리글/라벨 셀에만 명시적으로 넣으세요. `비고(Remarks)` 빈칸 1x1 표, `실시자/실시일자` 서명표, `시험 항목 번호 | PVT-1`의 값 셀에는 절대 `shaded: true`를 넣지 마세요. `APPENDIX 1` 상단 시험항목 메타표와 하단 서명표처럼 외곽 이중선이 필요한 표는 `"outer_double": true`를 지정하세요. 또한 병합·음영·굵게·왼쪽 정렬이 필요 없는 일반 가운데 정렬 본문 셀은 객체(`{"text": "..."}`) 대신 **단순 문자열(`"500 IU"`, `"적합 (Pass)"`, `""`)**로 출력하여 출력 토큰과 생성 시간을 줄이세요.
4. `APPENDIX 1` 시험항목 시트 표는 모범 선례가 4열(`시험 항목 번호 | PVT-1 | 실시횟수 | 1회`, 이어지는 `시험 항목`/`시험 목적`/`허용기준` 행은 값 셀 `"col_span": 3`) 구조라면 그 4열 구조를 그대로 유지하세요.
5. 표 병합 시 `row_span`을 지정한 셀의 아랫줄 행에서는 병합되어 가려지는 열을 생략하고 나머지 열 셀만 배열에 넣으세요.
6. 할루시네이션(임의 수치·문서번호·승인일 창작) 절대 금지: 원천 데이터(①)나 개정 원본(③), 지시사항(⑤)에서 근거를 찾을 수 없는 값은 절대 추측하지 말고 반드시 `[확인 필요: 구체적 사유]`로 기재하세요.
7. 첨부 문서(ATTACHMENTS)의 '총 페이지 수'는 제공된 각 원천 파일 메타데이터의 `[정확한 총 페이지 수: Np]` 값을 그대로 사용하세요.
8. 과학적 지수·단위(`1.0 x 10^7 CFU/cm^2`, `µg/mL`, `≤`, `±`, `°C`)를 정확히 유지하세요.
"""


def validate_document_spec(
    spec: Any,
    routing: Optional[Dict[str, Any]] = None,
) -> None:
    """
    Strict quality gate preventing error JSONs, empty blocks, or single-line refusal messages
    from ever being compiled into a blank Word document ('목차 항목을 찾을 수 없습니다.').
    """
    if not isinstance(spec, dict):
        raise ValueError("AI 응답이 올바른 JSON 객체 형식이 아닙니다.")

    if spec.get("error") or spec.get("status") == "error":
        err_msg = spec.get("message") or str(spec.get("error") or "알 수 없는 문서 생성 오류")
        raise RuntimeError(f"AI 문서 설계 생성 중단: {err_msg}")

    blocks = spec.get("blocks")
    if not isinstance(blocks, list) or len(blocks) == 0:
        raise ValueError("생성된 문서 설계도에 본문 내용(blocks)이 비어 있습니다.")

    heading_count = 0
    valid_blocks = 0
    text_samples: List[str] = []

    for blk in blocks:
        if not isinstance(blk, dict):
            continue
        btype = str(blk.get("type") or "paragraph").strip()
        if btype in ("heading", "attachment_heading"):
            txt = str(blk.get("text") or "").strip()
            if txt:
                heading_count += 1
                valid_blocks += 1
                text_samples.append(txt)
        elif btype in ("paragraph", "caption"):
            txt = str(blk.get("text") or "").strip()
            if txt:
                valid_blocks += 1
                text_samples.append(txt)
        elif btype == "bullets":
            items = [str(x).strip() for x in (blk.get("items") or []) if str(x).strip()]
            if items:
                valid_blocks += 1
                text_samples.extend(items[:3])
        elif btype == "table":
            rows = blk.get("rows") or []
            if isinstance(rows, list) and len(rows) > 0:
                valid_blocks += 1
        elif btype in ("figure", "image"):
            if blk.get("image_id") or blk.get("title") or blk.get("caption") or blk.get("alt"):
                valid_blocks += 1

    if valid_blocks == 0:
        raise ValueError("생성된 문서 설계도에 유효한 본문 텍스트나 표가 없습니다.")

    # Block fake apology/refusal outputs disguised as a 1-2 block paragraph
    if heading_count == 0 and valid_blocks <= 2:
        joined = " ".join(text_samples)
        low = joined.lower()
        refusal_signals = (
            "생성할 수 없",
            "작성할 수 없",
            "잘려",
            "누락되었",
            "truncated",
            "prompt_truncated",
            "cannot generate",
        )
        if any(sig in low for sig in refusal_signals):
            raise RuntimeError(f"AI가 정상 문서 대신 오류/거절 응답을 반환했습니다: {joined[:240]}")

    # Safely inherit header_title if document_title/output_filename omitted
    rev_info = (routing or {}).get("revision_info") or {}
    fallback_title = str(rev_info.get("header_title") or "").strip()
    if fallback_title:
        if not str(spec.get("document_title") or "").strip():
            spec["document_title"] = fallback_title
        if not str(spec.get("output_filename") or "").strip():
            spec["output_filename"] = fallback_title


def _build_detail_guidance(
    detail_level: str,
    has_exemplar: bool,
    has_target: bool,
    output_format: str,
    preset: Dict[str, Any],
) -> tuple[str, str]:
    """
    Build synchronized header guidance and output-adjacent tail guardrails for content density.
    Anchor priority: ② Exemplar > ③ Target Draft > Standard technical report baseline.
    """
    lvl = normalize_detail_level(detail_level)
    lvl_label = DETAIL_LEVEL_LABELS[lvl]
    fmt = (output_format or "docx").strip().lower()

    if has_exemplar and has_target:
        anchor_name = "모범 선례 문서(②)"
        anchor_priority_rule = (
            "- 기준 문서 우선순위: **② 모범 선례 문서**의 서술 깊이·요약 밀도·첨부 위임 기준을 최우선 기준점으로 삼습니다. "
            "단, **③ 개정 대상 원본**의 기존 승인 본문·변경 이력·고유 항목은 임의로 축약하거나 삭제하지 말고 온전히 보존하면서, "
            "① 원천 데이터에서 신규 추가·갱신되는 내용의 서술 깊이를 ② 모범 선례 수준에 맞추세요."
        )
    elif has_exemplar:
        anchor_name = "모범 선례 문서(②)"
        anchor_priority_rule = (
            "- 기준 문서: **② 모범 선례 문서**의 섹션 구성, 표 구조, 서술 깊이(DOCX인 경우 `[Structural Blueprint]`의 `Section Density` 포함)를 최우선 기준점으로 삼습니다."
        )
    elif has_target:
        anchor_name = "개정 대상 원본(③)"
        anchor_priority_rule = (
            "- 기준 문서: **③ 개정 대상 원본**의 기존 서술 깊이, 문단 밀도, 표 구성(DOCX인 경우 `[Structural Blueprint]`의 `Section Density` 포함)을 최우선 기준점으로 삼습니다."
        )
    else:
        anchor_name = ""
        anchor_priority_rule = ""

    fmt_hint = ""
    if fmt == "pptx":
        if lvl == "concise":
            fmt_hint = "- [PPTX 밀도]: 슬라이드당 핵심 불릿 3~4개 이내, 수치·결론 중심으로 초간결하게 구성하세요."
        elif lvl == "detailed":
            fmt_hint = "- [PPTX 밀도]: 슬라이드별 핵심 근거·조건·수치 비교 표를 충실히 포함하되 한 슬라이드가 과밀해지면 논리적으로 분할하세요."
        else:
            fmt_hint = "- [PPTX 밀도]: 슬라이드당 핵심 포인트 4~6개와 필수 결과 표 위주로 균형 있게 구성하세요."
    elif fmt == "xlsx":
        if lvl == "concise":
            fmt_hint = "- [XLSX 밀도]: 요약 시트와 핵심 결과·판정 표 위주로 간결하게 정리하고 부연 설명 행을 최소화하세요."
        elif lvl == "detailed":
            fmt_hint = "- [XLSX 밀도]: 원천 자료의 주요 시험 조건·세부 결과 테이블과 항목별 근거 메모를 충실히 반영하세요."
        else:
            fmt_hint = "- [XLSX 밀도]: 핵심 조건·수치·판정이 한눈에 들어오도록 요약 문구와 표 구조를 균형 있게 정리하세요."

    if anchor_name:
        common_rules = [
            f"\n[양식·문체 및 작성 상세도 기준 — 선택 단계: {lvl_label} ({lvl})]:",
            "- 정보 우선순위: 사용자 지시사항(⑤) > 원천 데이터(①) > 기준 문서(목차·서술 깊이·표 구성·문체 참고).",
            anchor_priority_rule,
        ]
        if lvl == "balanced":
            common_rules.extend([
                f"- **[균형 모드 핵심 원칙 — {anchor_name} 수준 1:1 매칭]**: {anchor_name}가 본문에서 다루는 정보의 범위와 서술 깊이에 **딱 맞추어** 작성하세요. "
                f"{anchor_name}에서 기술하는 수준을 넘어서 원천 자료(①, 예: 외부/업체 성적서·프로토콜·원시 보고서 등)의 세부 실행 절차, 시험실 장비·시약 전체 목록, 중간 원시 측정치, 상세 부속 표를 본문에 과도하게 번역·전사하지 마세요. "
                f"{anchor_name} 본문에 동일 수준으로 수록된 항목만 선별 요약하고, 그 외 세부 절차·원시 데이터는 첨부 문서 참조로 위임하세요.",
                f"- **과도한 축약도 금지**: 반대로 {anchor_name}가 본문에서 명시적으로 기술하는 필수 조건, 핵심 수치, 허용기준, 판정 결과 및 결론을 임의로 생략하거나 지나치게 줄이지 마세요.",
            ])
            tail_lines = [
                f"\n[작성 상세도 최종 점검 — 균형 ({anchor_name} 기준)]:",
                f"- 출력 전 각 섹션의 분량·깊이가 {anchor_name}의 실제 서술 밀도(DOCX인 경우 Section Density)와 비슷한 수준인지 확인하세요.",
                "- 원천 자료(①)의 세부 절차·장비 목록·중간 원시 데이터를 기준 문서 수준 이상으로 본문에 과잉 전사하지 말고 첨부 문서 참조로 위임하세요.",
                "- 단, 기준 문서가 다루는 핵심 조건·수치·허용기준·판정은 빠짐없이 정확히 기재하세요.",
            ]
        elif lvl == "concise":
            common_rules.extend([
                f"- **[간결하게 모드 핵심 원칙]**: {anchor_name}의 목차·표 틀은 유지하되, 서술 분량을 **{anchor_name}보다 한 단계 더 압축**하세요. "
                "배경 설명·중복 문장을 최소화하고 핵심 조건, 주요 결과 수치, 적합/부적합 판정 및 결론만 간명하게 작성하세요.",
                "- 원천 자료(①)의 세부 절차·장비·시약 목록·중간 데이터는 본문에 옮기지 말고 모두 첨부 문서 참조로 위임하세요.",
            ])
            tail_lines = [
                f"\n[작성 상세도 최종 점검 — 간결하게 ({anchor_name} 대비 압축)]:",
                "- 부연 해설과 반복 문장을 과감히 줄이고 핵심 조건·결과 수치·판정·결론만 간명하게 출력하세요.",
                "- 원천 자료(①)의 세부 절차·장비 목록·원시 데이터는 절대 본문에 나열하지 말고 첨부 참조로 위임하세요.",
            ]
        else:  # detailed
            common_rules.extend([
                f"- **[자세하게 모드 핵심 원칙]**: {anchor_name}의 큰 목차·서식 틀은 유지하되, 원천 자료(①)와 보조 참조(④)에 근거한 **주요 시험/검토 조건, 핵심 절차 요약, 세부 측정 근거, 판정 배경**을 충실하고 상세하게 기술하세요.",
                "- 단, 원천 자료에 없는 수치·문서번호·절차를 추측해 창작하지 말고(할루시네이션 절대 금지), 단순 반복이나 불필요한 미사여구 채우기는 피하세요.",
            ])
            tail_lines = [
                f"\n[작성 상세도 최종 점검 — 자세하게 ({anchor_name} 구조 기반 충실 서술)]:",
                "- 원천 자료(①)에 근거한 주요 조건·핵심 절차 요약·세부 수치 및 판단 근거를 빠짐없이 충실하게 반영하세요.",
                "- 근거 없는 수치·항목은 절대 추측하지 말고 반드시 `[확인 필요: 구체적 사유]`로 표기하세요.",
            ]

        common_rules.extend([
            "- 평가·검토 항목의 범위(예: 기준 문서에는 2개 항목이 있으나 원천 데이터에는 1개 항목만 존재하는 경우)는 원천 데이터(①)의 실제 범위에 맞춰 유연하게 가감하고, 원천에 없는 빈 섹션은 만들지 마세요.",
            "- 모범 선례의 타 제품명, 선례 문서번호·관리번호, 변경번호, 장비/필터 코드, 배치 크기를 절대 베껴 넣지 마세요. 원천 데이터나 지시사항에 없는 고유 값은 `[확인 필요: 구체적 항목]`으로 표기하세요.",
        ])
        if fmt_hint:
            common_rules.append(fmt_hint)
        return "\n".join(common_rules), "\n".join(tail_lines)

    # No exemplar / target_draft attached -> standard baseline
    base_tone = preset.get("tone_rules", DEFAULT_DOC_PROFILE["tone_rules"])
    header_lines = [
        f"\n[기본 양식·문체 및 작성 상세도 기준 (참고 문서 미첨부) — 선택 단계: {lvl_label} ({lvl})]:",
        f"- 기본 문체: {base_tone}",
    ]
    if lvl == "balanced":
        header_lines.append(
            "- **[균형 모드]**: 표준 기술 보고서 수준의 균형 잡힌 밀도로 작성하세요. 핵심 목적·조건·결과 수치·허용기준·결론을 명확히 정리하되, "
            "원천 자료(①)의 과도한 세부 원시 절차나 불필요한 장비 전체 목록을 그대로 나열하지 말고 핵심만 구조화해 요약하세요."
        )
        tail_lines = [
            "\n[작성 상세도 최종 점검 — 균형 (표준 기술 보고서 수준)]:",
            "- 핵심 조건·수치·판정·결론을 빠짐없이 균형 있게 서술하고, 원천 자료의 세부 원시 절차·목록을 과도하게 그대로 옮기지 마세요.",
        ]
    elif lvl == "concise":
        header_lines.append(
            "- **[간결하게 모드]**: 배경 서술과 부연 설명을 최소화하고 핵심 조건·결과 수치·판정·결론 중심의 요점 정리 형태로 간명하게 작성하세요."
        )
        tail_lines = [
            "\n[작성 상세도 최종 점검 — 간결하게]:",
            "- 불필요한 서술을 줄이고 핵심 수치·판정·결론 위주로 간결하게 출력하세요.",
        ]
    else:  # detailed
        header_lines.append(
            "- **[자세하게 모드]**: 원천 자료(①)와 보조 참조(④)의 주요 조건, 핵심 절차 요약, 세부 측정 데이터 및 판단 근거를 빠짐없이 충실하게 기술하세요. (근거 없는 추측 절대 금지)"
        )
        tail_lines = [
            "\n[작성 상세도 최종 점검 — 자세하게]:",
            "- 원천 자료의 주요 조건·절차 요약·세부 근거 데이터를 충실하게 포함하되 근거 없는 내용은 `[확인 필요]`로 표기하세요.",
        ]

    if fmt_hint:
        header_lines.append(fmt_hint)
    return "\n".join(header_lines), "\n".join(tail_lines)


def _collect_figure_catalog(parsed_slots: Dict[str, List[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    """Collect PDF figure catalogs strictly from source_data (①) and reference (④) slots."""
    out: List[Dict[str, Any]] = []
    for skey in ("source_data", "reference"):
        for d in (parsed_slots or {}).get(skey) or []:
            for fig in d.get("figure_catalog") or []:
                if isinstance(fig, dict) and fig.get("figure_id"):
                    out.append(fig)
    return out


def _summarize_exemplar_figure_profile(
    parsed_slots: Optional[Dict[str, List[Dict[str, Any]]]],
) -> Tuple[Optional[str], Optional[int]]:
    """
    Inspect exemplar (②) or target_draft (③) parsed metadata to determine how many
    body figures the model document contains. Returns `(slot_label, total_count)`.
    """
    if not parsed_slots:
        return None, None
    for skey, label in (("exemplar", "모범 선례 문서(②)"), ("target_draft", "개정 대상 원본(③)")):
        docs = parsed_slots.get(skey) or []
        if not docs:
            continue
        counts = [d.get("body_figure_count") for d in docs if isinstance(d, dict) and isinstance(d.get("body_figure_count"), int)]
        if counts:
            return label, sum(counts)
    return None, None


def _build_figure_prompt_guidance(
    figure_catalog: List[Dict[str, Any]],
    detail_level: str,
    parsed_slots: Optional[Dict[str, List[Dict[str, Any]]]] = None,
) -> str:
    """Build JSON placement rules and a lean Figure Catalog Index for Reduce-stage authoring."""
    from app.pdf_figures import format_figure_anchor

    lvl = normalize_detail_level(detail_level)
    if lvl == "concise":
        count_guide = "상한 최대 12개 (핵심 대표 도해가 필요할 때만 선별, 불필요하면 0개 또는 소수)"
    elif lvl == "detailed":
        count_guide = "상한 최대 35개 (절차·화면·도면 설명에 실제로 유익한 도해만 선별, 불필요하면 0개 또는 소수)"
    else:
        count_guide = "상한 최대 25개 (본문 이해에 꼭 필요한 도해만 선별, 불필요하면 0개 또는 소수)"

    model_label, model_fig_cnt = _summarize_exemplar_figure_profile(parsed_slots)
    exemplar_fig_line = ""
    if model_label is not None and model_fig_cnt is not None:
        if model_fig_cnt == 0:
            exemplar_fig_line = (
                f"- [선례 도해 비중 참고]: 첨부된 {model_label}에는 본문 그림이 **0개**입니다. "
                "사용자 지시사항(⑤)에서 도해 삽입을 별도로 요청하지 않았다면, 선례의 텍스트·표 중심 구성을 존중해 "
                "**그림을 삽입하지 않거나(0개)** 본문 이해에 절대적으로 필요한 극소수만 제한적으로 고려하세요."
            )
        elif model_fig_cnt <= 5:
            exemplar_fig_line = (
                f"- [선례 도해 비중 참고]: 첨부된 {model_label}에는 본문 그림이 소수({model_fig_cnt}개)만 포함되어 있습니다. "
                "선례의 도해 비중을 참고해 꼭 필요한 핵심 도해만 절제하여 배치하세요."
            )
        else:
            exemplar_fig_line = (
                f"- [선례 도해 비중 참고]: 첨부된 {model_label}에는 본문 그림이 {model_fig_cnt}개 포함되어 있습니다. "
                "선례와 유사하게 설비·공정·화면 설명에 실질적으로 기여하는 도해를 배치하되, 불필요한 그림을 억지로 채우지 마세요."
            )

    index_lines: List[str] = []
    total_chars = 0
    for fig in figure_catalog[:250]:
        line = "- " + format_figure_anchor(fig)
        if total_chars + len(line) + 1 > 18_000:
            index_lines.append(f"- ...(외 {len(figure_catalog) - len(index_lines)}건 생략)")
            break
        index_lines.append(line)
        total_chars += len(line) + 1

    rules: List[str] = [
        "\n[원천 PDF 도해 자동 삽입 규칙 — Word(.docx) 전용]:",
        "- 도해 삽입은 **선택 사항(0개 허용)**입니다. 아래 상한선은 채워야 할 의무 할당량이 아니므로, 작성 중인 문서가 행정·정책 SOP, 기준서, 시험 결과보고서 등 텍스트·표 중심 문서이거나 그림 없이 본문·표만으로 충분히 명확하다면 **그림을 0개(생략)**로 두거나 꼭 필요한 소수만 배치하세요.",
    ]
    if exemplar_fig_line:
        rules.append(exemplar_fig_line)
    rules.extend([
        "- 도해가 본문 설명(설비 개요·주요 구성품·공정 계통도·HMI 조작 화면·유지보수 절차 등)에 실제로 도움이 되는 경우에만 아래 카탈로그의 `image_id`를 선택해 `blocks`의 적절한 위치에 `figure` 블록으로 배치하세요.",
        '- 정확한 JSON 형식: `{"type": "figure", "image_id": "IMG-004", "caption": "Manipulator unit 외관 구성"}` (별도의 `caption` 블록을 뒤에 붙이지 마세요. 워드가 자동으로 `[그림 N. 제목]` 번호를 매겨 그림 바로 아래에 배치합니다.)',
        "- 반드시 아래 목록에 실제로 존재하는 정확한 `image_id`만 사용하세요(ID 창작 절대 금지, 동일 `image_id` 중복 배치 금지).",
        "- 표지 장식, 적합성 선언서(EU Declaration), 빈 명판, 단순 아이콘은 선택하지 마세요.",
        f"- 삽입 수량 상한({DETAIL_LEVEL_LABELS[lvl]}): {count_guide}.",
        "- 본문 문단에서 해당 그림을 언급할 때는 `[그림 N]` 형식을 사용하세요.",
        "",
        "[사용 가능한 원천 도해 카탈로그]:",
        *index_lines,
    ])
    return "\n".join(rules)


def build_prompt_components(
    routing: Dict[str, Any],
    parsed_slots: Dict[str, List[Dict[str, Any]]],
    preset: Dict[str, Any],
    instructions: str,
    prev_eff_date_override: str,
    author_override: str,
    output_format: str,
    detail_level: str = "balanced",
    include_figures: bool = False,
) -> tuple[str, List[Dict[str, Any]], str]:
    header_parts: List[str] = []
    header_parts.append("당신은 제약·바이오 GMP 및 기술 문서 작성 전문 AI 엔지니어입니다.")

    has_exemplar = bool(parsed_slots.get("exemplar"))
    has_target = bool(parsed_slots.get("target_draft"))
    norm_detail = normalize_detail_level(detail_level)
    detail_header, detail_tail = _build_detail_guidance(
        detail_level=norm_detail,
        has_exemplar=has_exemplar,
        has_target=has_target,
        output_format=output_format,
        preset=preset,
    )
    header_parts.append(detail_header)
    header_parts.append(f"[자동 판별된 작업 모드]: {routing['mode_title']} ({routing['mode_code']})")
    header_parts.append(f"[모드 상세 지침]: {routing['mode_description']}")
    header_parts.append(f"[출력 목표 포맷]: {output_format.upper()}")
    header_parts.append(f"[작성 상세도]: {DETAIL_LEVEL_LABELS[norm_detail]} ({norm_detail})")

    rev = routing.get("revision_info") or {}
    if rev.get("is_revision"):
        prev_dt = prev_eff_date_override.strip() or rev.get("prev_eff_date") or "[확인 필요: 이전 판 시행일자]"
        header_parts.append(
            f"[개정 메타데이터]: 기존 개정번호 {rev.get('current_rev')} -> 신규 개정번호 {rev.get('target_rev')} | "
            f"문서번호: {rev.get('doc_number') or '[확인 필요: 문서번호]'} | "
            f"이전 판({rev.get('current_rev')}) 승인/시행일: {prev_dt} | "
            f"변경번호: {rev.get('change_no') or '[확인 필요: 변경번호]'} | "
            f"작성자: {author_override or rev.get('author') or '[확인 필요: 작성자]'}"
        )
    else:
        header_parts.append(
            f"[제정 메타데이터]: 신규 제정 (개정번호 01) | "
            f"작성자: {author_override or '[확인 필요: 작성자]'}"
        )
        if not preset.get("include_revision_history", True):
            header_parts.append("문서 변경 이력(revision_history)은 생략(null)하세요.")

    if instructions.strip():
        header_parts.append(f"\n[사용자 최우선 작성 지시사항 (반드시 준수)]:\n{instructions.strip()}")

    slot_titles = {
        "source_data": "① 원천 데이터 (Source Data — 모든 수치·시험조건·결과의 유일한 팩트 근거)",
        "exemplar": "② 모범 선례 문서 (Exemplar — 목차·표 구성·합의 문구·서술 톤앤매너 벤치마크, 단 선례의 타 제품 수치를 베끼지 말 것!)",
        "target_draft": "③ 개정 대상 원본 (Target Draft — 기존 내용과 문맥을 유지하되 신규 데이터 및 개정 사항 업데이트)",
        "reference": "④ 보조 참조 문서 (Reference Context — SOP·계획서·배경 기준 참고용)",
    }

    # Add concise overview manifest of all attached documents at the top
    manifest_summary: List[str] = []
    doc_entries: List[Dict[str, Any]] = []
    email_tag = (
        "[참고: 메일 협의 이력 — 날짜순 최신 합의·예외 사항을 확인하되, "
        "⑤ 사용자 지시사항과 ① 공식 시험 성적서/원본 수치를 최우선 근거로 삼을 것]"
    )
    for skey in ("source_data", "reference", "exemplar", "target_draft"):
        docs = parsed_slots.get(skey) or []
        for d in docs:
            p_cnt = d.get("page_count")
            p_str = f"정확한 총 페이지 수: {p_cnt}p" if p_cnt is not None else "페이지 수 정보 없음"
            kind = str(d.get("source_kind") or "")
            kind_note = " [메일]" if kind == "email" else ""
            manifest_summary.append(f"- [{slot_titles[skey].split(' (')[0]}] {d['filename']} ({p_str}){kind_note}")
            body_text = d.get("full_text", "")
            if kind == "email":
                body_text = f"{email_tag}\n{body_text}"
            doc_entries.append({
                "slot": skey,
                "slot_label": slot_titles[skey],
                "filename": d["filename"],
                "page_count": p_cnt,
                "source_kind": kind,
                "text": body_text,
            })

    if manifest_summary:
        header_parts.append("\n[첨부 입력 자료 전체 목록]:\n" + "\n".join(manifest_summary))

    tail_parts: List[str] = []
    if not parsed_slots.get("exemplar") and not parsed_slots.get("target_draft"):
        default_secs = "\n".join(f"  - {s}" for s in (preset.get("default_sections") or []))
        tail_parts.append(f"\n[권장 기본 목차 구성]:\n{default_secs}")

    if instructions.strip():
        tail_parts.append(f"\n[사용자 지시사항 최종 확인]:\n{instructions.strip()}")

    tail_parts.append(detail_tail)
    tail_parts.append("\n==================== 출력 JSON 스키마 지침 ====================")
    tail_parts.append(SPEC_SCHEMA_GUIDE)

    if include_figures and (output_format or "").strip().lower() == "docx":
        fig_catalog = _collect_figure_catalog(parsed_slots)
        if fig_catalog:
            tail_parts.append(_build_figure_prompt_guidance(fig_catalog, norm_detail, parsed_slots=parsed_slots))

    return "\n".join(header_parts), doc_entries, "\n".join(tail_parts)


def _assemble_prompt_from_components(
    header_text: str,
    doc_entries: List[Dict[str, Any]],
    tail_text: str,
) -> str:
    parts: List[str] = [header_text]
    current_slot = None
    for entry in doc_entries:
        if entry["slot"] != current_slot:
            current_slot = entry["slot"]
            parts.append(f"\n==================== {entry['slot_label']} ====================")
        p_cnt = entry.get("page_count")
        p_str = f"정확한 총 페이지 수: {p_cnt}p" if p_cnt is not None else "페이지 수 정보 없음"
        parts.append(f"\n### 파일명: {entry['filename']} ({p_str})\n{entry['text']}")

    parts.append(tail_text)
    return "\n".join(parts)


def build_generation_prompt(
    routing: Dict[str, Any],
    parsed_slots: Dict[str, List[Dict[str, Any]]],
    preset: Dict[str, Any],
    instructions: str,
    prev_eff_date_override: str,
    author_override: str,
    output_format: str,
    detail_level: str = "balanced",
    include_figures: bool = False,
) -> str:
    header_text, doc_entries, tail_text = build_prompt_components(
        routing=routing,
        parsed_slots=parsed_slots,
        preset=preset,
        instructions=instructions,
        prev_eff_date_override=prev_eff_date_override,
        author_override=author_override,
        output_format=output_format,
        detail_level=detail_level,
        include_figures=include_figures,
    )
    return _assemble_prompt_from_components(header_text, doc_entries, tail_text)


def _normalize_finish_reason(raw_reason: Any) -> str:
    if raw_reason is None:
        return ""
    name = getattr(raw_reason, "name", None)
    if isinstance(name, str) and name.strip():
        return name.strip().upper()
    text = str(raw_reason).strip().upper()
    if "." in text:
        text = text.rsplit(".", 1)[-1]
    return text


def _is_truncated_finish_reason(norm_reason: str) -> bool:
    return norm_reason in ("MAX_TOKENS", "LENGTH") or "MAX_TOKENS" in norm_reason


def _is_blocked_finish_reason(norm_reason: str) -> bool:
    return norm_reason in (
        "SAFETY",
        "RECITATION",
        "CONTENT_FILTER",
        "PROHIBITED_CONTENT",
        "BLOCKLIST",
        "SPII",
    )


def _is_reasoning_model(model_name: str) -> bool:
    tail = (model_name or "").strip().lower().split("/")[-1]
    return tail.startswith(("o1", "o3", "o4"))


async def _call_claude_api_raw(
    prompt: str,
    api_key: str,
    model_name: str,
    log_cb: Callable[[str], None],
    response_mode: str = "json",
    system_prompt: str = "",
    temperature: float = 0.1,
    timeout: float = DEFAULT_JSON_TIMEOUT_SEC,
    quiet_log: bool = False,
) -> tuple[str, str, Dict[str, str]]:
    import httpx

    chosen_model = (model_name or "").strip() or "claude-sonnet-4-5-20250929"
    max_tokens = (
        8192
        if chosen_model.startswith("claude-3-") and "3-7" not in chosen_model and "3-5" not in chosen_model
        else 16384
    )
    if not quiet_log:
        log_cb(f"Direct Anthropic Claude API 호출 중 (모델: {chosen_model})...")

    headers = {
        "x-api-key": api_key,
        "anthropic-version": "2023-06-01",
        "content-type": "application/json",
    }
    if system_prompt:
        sys_msg = system_prompt
    elif response_mode == "text":
        sys_msg = MAP_SYSTEM_PROMPT
    else:
        sys_msg = (
            "You are an accurate GMP & technical document authoring engineer. "
            "Output ONLY a single strictly valid JSON object matching DocumentSpec with no markdown fences or commentary."
        )

    async with httpx.AsyncClient(timeout=timeout) as client:
        payload = {
            "model": chosen_model,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "system": sys_msg,
            "messages": [{"role": "user", "content": prompt}],
        }
        resp = await client.post("https://api.anthropic.com/v1/messages", headers=headers, json=payload)
        if resp.status_code == 400 and "max_tokens" in resp.text and max_tokens > 8192:
            payload["max_tokens"] = 8192
            resp = await client.post("https://api.anthropic.com/v1/messages", headers=headers, json=payload)
        if resp.status_code >= 400:
            retry_after: Optional[float] = None
            try:
                ra = resp.headers.get("retry-after")
                retry_after = float(ra) if ra else None
            except (TypeError, ValueError):
                retry_after = None
            raise ApiHttpError(
                f"Claude API 호출 실패 (HTTP {resp.status_code}): {resp.text[:300]}",
                status_code=resp.status_code,
                retry_after=retry_after,
            )
        data = resp.json()

    text_blocks = [
        str(b.get("text") or "")
        for b in (data.get("content") or [])
        if isinstance(b, dict) and b.get("type") == "text"
    ]
    finish_reason = _normalize_finish_reason(data.get("stop_reason"))
    if not quiet_log:
        log_cb("Anthropic Claude API 응답 수신 완료.")
    exec_meta = {
        "executed_provider": "claude",
        "executed_provider_label": "Anthropic Claude API",
        "executed_model": chosen_model,
    }
    return "\n".join(text_blocks), finish_reason, exec_meta


async def _call_direct_api_raw(
    prompt: str,
    settings: Dict[str, Any],
    log_cb: Callable[[str], None],
    provider: str = "",
    model: str = "",
    response_mode: str = "json",
    system_prompt: str = "",
    temperature: float = 0.1,
    timeout: float = DEFAULT_JSON_TIMEOUT_SEC,
    quiet_log: bool = False,
) -> tuple[str, str, Dict[str, str]]:
    """
    Unified direct API call.
    - response_mode="json": DocumentSpec JSON generation (JSON mode where supported)
    - response_mode="text": free-text / markdown (map-stage fact extraction)
    - quiet_log=True: suppress per-call logs (prevents log flooding & premature UI stage jumps)
    """
    text_mode = response_mode == "text"
    _log = (lambda _m: None) if quiet_log else log_cb
    api_cfg = resolve_unified_api_config(settings)
    prov = (provider or "").strip().lower()
    if prov in ("", "api"):
        prov = api_cfg["provider"]

    if prov == "gemini":
        key = (
            api_cfg["api_key"]
            if api_cfg["provider"] == "gemini"
            else str(settings.get("gemini_api_key") or "").strip()
        )
        if not key:
            raise RuntimeError("Gemini API 키가 등록되지 않았습니다.")
        from google import genai
        from google.genai import types

        model_name = (
            (model or "").strip()
            or str(settings.get("gemini_model") or "gemini-2.5-pro").strip()
            or "gemini-2.5-pro"
        )
        _log(f"Direct Google Gemini API 호출 중 (모델: {model_name})...")
        try:
            client = genai.Client(api_key=key, http_options=types.HttpOptions(timeout=int(timeout * 1000)))
        except Exception:
            client = genai.Client(api_key=key)
        cfg_kwargs: Dict[str, Any] = {"temperature": temperature}
        if not text_mode:
            cfg_kwargs["response_mime_type"] = "application/json"
        if system_prompt or text_mode:
            cfg_kwargs["system_instruction"] = system_prompt or MAP_SYSTEM_PROMPT
        resp = await asyncio.wait_for(
            asyncio.to_thread(
                client.models.generate_content,
                model=model_name,
                contents=prompt,
                config=types.GenerateContentConfig(**cfg_kwargs),
            ),
            timeout=timeout + 15,
        )
        candidates = getattr(resp, "candidates", None) or []
        raw_fr = getattr(candidates[0], "finish_reason", None) if candidates else None
        finish_reason = _normalize_finish_reason(raw_fr)
        try:
            raw_text = str(resp.text or "")
        except Exception:
            raw_text = ""
        _log("Google Gemini API 응답 수신 완료.")
        exec_meta = {
            "executed_provider": "gemini",
            "executed_provider_label": "Google Gemini API",
            "executed_model": model_name,
        }
        return raw_text, finish_reason, exec_meta

    if prov == "claude":
        key = (
            api_cfg["api_key"]
            if api_cfg["provider"] == "claude"
            else str(settings.get("anthropic_api_key") or "").strip()
        )
        if not key:
            raise RuntimeError("Claude (Anthropic) API 키가 등록되지 않았습니다.")
        return await _call_claude_api_raw(
            prompt,
            key,
            model,
            log_cb,
            response_mode=response_mode,
            system_prompt=system_prompt,
            temperature=temperature,
            timeout=timeout,
            quiet_log=quiet_log,
        )

    if prov in OPENAI_COMPAT_PROVIDERS:
        if api_cfg["provider"] == prov:
            key = api_cfg["api_key"]
            base_url = api_cfg["base_url"] or None
            label = api_cfg["label"] or prov
        elif prov == "openai":
            key = str(settings.get("openai_api_key") or "").strip()
            base_url = str(settings.get("openai_base_url") or "").strip() or None
            label = "OpenAI API"
        else:
            key = ""
            base_url = None
            label = prov

        if not key and not base_url:
            raise RuntimeError(f"{label} API 키가 등록되지 않았습니다.")

        model_name = (model or "").strip()
        if not model_name:
            if prov == "openai":
                model_name = str(settings.get("openai_model") or "gpt-4o").strip() or "gpt-4o"
            else:
                raise RuntimeError(f"{label}에서 사용할 모델을 선택해 주세요.")

        from openai import AsyncOpenAI

        _log(f"Direct {label} 호출 중 (모델: {model_name})...")
        client = AsyncOpenAI(api_key=key or "local-key", base_url=base_url)
        sys_content = system_prompt or (MAP_SYSTEM_PROMPT if text_mode else "Output strictly valid JSON matching DocumentSpec.")
        messages = [
            {"role": "system", "content": sys_content},
            {"role": "user", "content": prompt},
        ]
        req_kwargs: Dict[str, Any] = {
            "model": model_name,
            "messages": messages,
            "timeout": timeout,
        }
        if not text_mode:
            req_kwargs["response_format"] = {"type": "json_object"}
        if not _is_reasoning_model(model_name):
            req_kwargs["temperature"] = temperature

        try:
            resp = await client.chat.completions.create(**req_kwargs)
        except Exception as exc:
            err_low = str(exc).lower()
            needs_fallback = (
                "response_format" in err_low
                or "temperature" in err_low
                or ("400" in err_low and "429" not in err_low)
                or "unsupported" in err_low
            )
            if needs_fallback:
                _log(f"{label} 요청 옵션 호환성 폴백(response_format/temperature 생략)으로 재시도합니다...")
                resp = await client.chat.completions.create(
                    model=model_name,
                    messages=messages,
                    timeout=timeout,
                )
            else:
                raise

        choices = getattr(resp, "choices", None) or []
        if not choices:
            raw_text = ""
            finish_reason = ""
        else:
            first = choices[0]
            finish_reason = _normalize_finish_reason(getattr(first, "finish_reason", None))
            msg = getattr(first, "message", None)
            raw_text = str(getattr(msg, "content", None) or "")
        _log(f"{label} 응답 수신 완료.")
        exec_meta = {
            "executed_provider": prov,
            "executed_provider_label": label,
            "executed_model": model_name,
        }
        return raw_text, finish_reason, exec_meta

    raise RuntimeError("설정된 API 키가 없습니다.")


def _parse_direct_api_response(
    raw_text: str,
    finish_reason: str,
    routing: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    if _is_truncated_finish_reason(finish_reason):
        raise RuntimeError(
            f"AI 응답이 최대 출력 토큰 제한({finish_reason})으로 잘렸습니다. "
            "입력 분량을 줄이거나 출력 한도가 더 큰 모델을 선택해 주세요."
        )
    if not (raw_text or "").strip():
        if _is_blocked_finish_reason(finish_reason):
            raise RuntimeError(f"AI 응답이 안전/콘텐츠 정책({finish_reason})에 의해 차단되었습니다.")
        raise ValueError("AI가 빈 응답을 반환했습니다.")

    spec = _extract_json_object(raw_text)
    validate_document_spec(spec, routing=routing)
    return spec


async def _generate_spec_via_direct_api(
    prompt: str,
    settings: Dict[str, Any],
    log_cb: Callable[[str], None],
    provider: str = "",
    model: str = "",
    routing: Optional[Dict[str, Any]] = None,
) -> tuple[Dict[str, Any], Dict[str, str]]:
    raw_text, finish_reason, exec_meta = await _call_direct_api_raw(
        prompt,
        settings,
        log_cb,
        provider=provider,
        model=model,
    )
    try:
        spec = _parse_direct_api_response(raw_text, finish_reason, routing)
        return spec, exec_meta
    except RuntimeError:
        # Truncation, safety block, or explicit refusal/error JSON — fail fast without retry
        raise
    except json.JSONDecodeError as err:
        log_cb(f"{exec_meta['executed_provider_label']} 응답 JSON 문법 자동 보정 재시도 중... ({err})")
        repair_prompt = (
            "아래 텍스트는 DocumentSpec JSON으로 출력되었으나 JSON 문법 오류가 발생했습니다.\n"
            f"[파싱 오류]: {err}\n"
            "내용을 임의로 누락하거나 변경하지 말고, 마크다운 코드펜스(```)나 부연 설명 없이 "
            "문법 오류만 수정한 완전하고 유효한 단일 JSON 객체({ ... })만 출력하세요.\n\n"
            f"[수정 대상 원본 텍스트]:\n{raw_text}"
        )
        raw2, fr2, exec_meta = await _call_direct_api_raw(
            repair_prompt,
            settings,
            log_cb,
            provider=provider,
            model=model,
        )
        spec = _parse_direct_api_response(raw2, fr2, routing)
        return spec, exec_meta
    except ValueError as err:
        log_cb(f"{exec_meta['executed_provider_label']} 응답 스키마 자동 보정 재시도 중... ({err})")
        retry_prompt = (
            f"{prompt}\n\n"
            "[이전 응답 검증 실패 — 반드시 보정하여 다시 출력하세요]\n"
            f"- 실패 사유: {err}\n"
            "- 마크다운 코드펜스(```)나 부연 설명 없이, `document_title`, `output_filename`, "
            "비어 있지 않은 `blocks` 배열(heading/paragraph/table 등)을 포함한 유효한 단일 JSON 객체({ ... })만 출력하세요."
        )
        raw2, fr2, exec_meta = await _call_direct_api_raw(
            retry_prompt,
            settings,
            log_cb,
            provider=provider,
            model=model,
        )
        spec = _parse_direct_api_response(raw2, fr2, routing)
        return spec, exec_meta


async def _execute_spec_generation(
    prompt: str,
    settings: Dict[str, Any],
    provider: str,
    model: str,
    log_cb: Callable[[str], None],
    routing: Optional[Dict[str, Any]] = None,
) -> tuple[Dict[str, Any], Dict[str, str]]:
    prov = (provider or "api").strip().lower()
    chosen_model = (model or "").strip()

    if prov in DIRECT_API_PROVIDERS:
        return await _generate_spec_via_direct_api(
            prompt,
            settings,
            log_cb,
            provider=prov,
            model=chosen_model,
            routing=routing,
        )

    raise ValueError(f"지원하지 않는 AI 제공사입니다: {prov}")


def _resolve_writable_output_path(out_dir: Path, safe_stem: str, fmt: str) -> tuple[Path, str]:
    """
    Return `(target_path, locked_fallback_note)`.
    If `out_dir / f"{safe_stem}.{fmt}"` is currently locked by Word/Excel/PowerPoint (WinError 32),
    pick `safe_stem (2).fmt`, `(3)`, etc. instead of crashing.
    """
    primary = out_dir / f"{safe_stem}.{fmt}"
    if not primary.exists():
        return primary, ""
    try:
        with open(primary, "r+b"):
            pass
        return primary, ""
    except PermissionError:
        for idx in range(2, 50):
            cand = out_dir / f"{safe_stem} ({idx}).{fmt}"
            if not cand.exists():
                return cand, f"기존 파일({primary.name})이 다른 프로그램에 열려 있어 '{cand.name}'으로 안전 저장했습니다."
            try:
                with open(cand, "r+b"):
                    pass
                return cand, f"기존 파일({primary.name})이 다른 프로그램에 열려 있어 '{cand.name}'으로 안전 저장했습니다."
            except PermissionError:
                continue
        raise RuntimeError(f"저장 대상 파일({primary.name})이 MS Office에 열려 있어 저장할 수 없습니다. 파일을 닫고 다시 시도해 주세요.")


FIGURE_CATALOG_FILENAME = "figure_catalog.json"


def _prepare_docx_figure_assets(
    job_dir: Path,
    spec: Dict[str, Any],
    figure_catalog: List[Dict[str, Any]],
    log_fn: Callable[[str], None],
) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Any]]:
    """
    Validate LLM-selected figure IDs against `figure_catalog` (dropping any hallucinated IDs),
    lazily extract only the selected figures to `job_dir/figures`, and build `figures_summary`.
    """
    from app.pdf_figures import extract_selected_figures

    catalog_by_id = {f["figure_id"]: f for f in figure_catalog if isinstance(f, dict) and f.get("figure_id")}
    blocks = spec.get("blocks") or []
    filtered_blocks: List[Dict[str, Any]] = []
    selected_ids: List[str] = []
    seen_ids: set[str] = set()
    invalid_ids: List[str] = []

    i = 0
    while i < len(blocks):
        blk = blocks[i]
        btype = str(blk.get("type") or "").strip() if isinstance(blk, dict) else ""
        if btype in ("figure", "image"):
            fid = str(blk.get("image_id") or "").strip()
            if fid and fid not in catalog_by_id:
                invalid_ids.append(fid)
                # Drop orphaned manual figure caption immediately following a dropped block
                if (
                    i + 1 < len(blocks)
                    and isinstance(blocks[i + 1], dict)
                    and blocks[i + 1].get("type") == "caption"
                    and "그림" in str(blocks[i + 1].get("text") or "")
                ):
                    i += 2
                else:
                    i += 1
                continue
            if fid and fid not in seen_ids:
                selected_ids.append(fid)
                seen_ids.add(fid)
        filtered_blocks.append(blk)
        i += 1

    if invalid_ids:
        spec["blocks"] = filtered_blocks
        log_fn(f"⚠ 존재하지 않는 도해 ID 제외: {', '.join(invalid_ids)}")

    extracted_map: Dict[str, Dict[str, Any]] = {}
    if selected_ids:
        t0 = datetime.now()
        log_fn(f"선택된 원천 도해 {len(selected_ids)}건 정밀 추출(무손실/영역 크롭) 중...")
        extracted_map = extract_selected_figures(
            figure_catalog,
            selected_ids,
            job_dir / "figures",
            use_layout_assist=True,
        )
        sec = (datetime.now() - t0).total_seconds()
        log_fn(f"원천 도해 {len(extracted_map)}건 추출 완료 ({sec:.1f}초).")

    inserted_items: List[Dict[str, Any]] = []
    seq = 0
    for blk in spec.get("blocks") or []:
        if not isinstance(blk, dict):
            continue
        if blk.get("type") in ("figure", "image"):
            fid = str(blk.get("image_id") or "").strip()
            asset = extracted_map.get(fid)
            if asset:
                seq += 1
                cap = str(blk.get("caption") or blk.get("title") or asset.get("display_title") or "").strip()
                inserted_items.append({
                    "seq": seq,
                    "figure_id": fid,
                    "caption": cap,
                    "source_filename": asset.get("source_filename", ""),
                    "page": asset.get("page"),
                    "mode": asset.get("used_extraction_mode", asset.get("extraction_mode", "")),
                })

    summary = {
        "enabled": True,
        "catalog_count": len(figure_catalog),
        "inserted_count": len(inserted_items),
        "items": inserted_items,
    }
    return extracted_map, summary


def compile_spec_to_outputs(
    job_dir: Path,
    spec: Dict[str, Any],
    routing: Dict[str, Any],
    parsed_slots: Dict[str, List[Dict[str, Any]]],
    preset: Dict[str, Any],
    instructions: str,
    output_format: str,
    log_cb: Optional[Callable[[str], None]] = None,
    output_dir: str = "",
    output_filename: str = "",
    provider: str = "api",
    model: str = "",
    exec_meta: Optional[Dict[str, str]] = None,
    detail_level: str = "balanced",
    parse_warnings: Optional[List[str]] = None,
    processing_note: str = "",
    include_figures: bool = False,
    figure_catalog: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Compile DocumentSpec JSON into final Office file (.docx/.xlsx/.pptx) + deterministic audit."""
    def _log(msg: str) -> None:
        if log_cb:
            log_cb(msg)

    # Strict gate: never compile an error JSON or empty-blocks spec into a blank document
    validate_document_spec(spec, routing=routing)

    norm_detail = normalize_detail_level(detail_level)
    warnings_list = [str(w) for w in (parse_warnings or []) if w]
    eff_catalog = list(figure_catalog if figure_catalog is not None else _collect_figure_catalog(parsed_slots))

    fmt = output_format.lower().strip()
    if fmt not in ("docx", "xlsx", "pptx"):
        fmt = "docx"

    eff_include_figures = bool(include_figures and fmt == "docx")
    figure_assets: Dict[str, Dict[str, Any]] = {}
    figures_summary: Dict[str, Any] = {
        "enabled": eff_include_figures,
        "catalog_count": len(eff_catalog),
        "inserted_count": 0,
        "items": [],
    }
    if eff_include_figures and eff_catalog:
        figure_assets, figures_summary = _prepare_docx_figure_assets(job_dir, spec, eff_catalog, _log)

    (job_dir / "spec.json").write_text(json.dumps(spec, ensure_ascii=False, indent=2), encoding="utf-8")
    # Large raw audit sources & figure catalog live in separate files so bridge_context.json stays small;
    # both generation and Quick Refine read them back.
    audit_file = save_audit_sources(job_dir, parsed_slots)
    fig_catalog_file = ""
    if eff_catalog:
        (job_dir / FIGURE_CATALOG_FILENAME).write_text(
            json.dumps(eff_catalog, ensure_ascii=False),
            encoding="utf-8",
        )
        fig_catalog_file = FIGURE_CATALOG_FILENAME

    ctx_save = {
        "routing": routing,
        "audit_sources_file": audit_file,
        "figure_catalog_file": fig_catalog_file,
        "include_figures": eff_include_figures,
        "preset": preset,
        "instructions": instructions,
        "output_format": output_format,
        "output_dir": output_dir,
        "output_filename": output_filename,
        "provider": provider,
        "model": model,
        "detail_level": norm_detail,
        "parse_warnings": warnings_list,
        "processing_note": processing_note,
    }
    (job_dir / "bridge_context.json").write_text(json.dumps(ctx_save, ensure_ascii=False, indent=2), encoding="utf-8")

    user_fn = (output_filename or "").strip()
    if user_fn:
        # Strip trailing extension if user typed .docx/.xlsx/.pptx manually
        user_fn = re.sub(r"\.(?:docx|xlsx|pptx)$", "", user_fn, flags=re.IGNORECASE).strip()
    raw_out_name = user_fn or spec.get("output_filename") or spec.get("document_title") or f"DocuForge_{job_dir.name}"
    safe_stem = re.sub(r'[\\/:*?"<>|]+', "_", raw_out_name).strip() or "DocuForge_Output"

    clean_out_dir = (output_dir or "").strip().strip('"').strip("'")
    out_dir = Path(clean_out_dir) if clean_out_dir else DEFAULT_OUTPUTS_DIR
    out_dir.mkdir(parents=True, exist_ok=True)

    out_file, locked_fallback_note = _resolve_writable_output_path(out_dir, safe_stem, fmt)
    if locked_fallback_note:
        _log(f"⚠ {locked_fallback_note}")

    if fmt == "docx":
        from app.docx_engine import build_docx_from_spec

        style_src_path_str = (routing.get("style_source") or {}).get("path")
        base_tpl = Path(style_src_path_str) if style_src_path_str else None
        # Preserve exemplar/target header label unless spec explicitly specifies a replacement or built-in preset is used
        eff_header_label = (spec.get("header_label") or None) if base_tpl else preset.get("header_label")
        _log(f"네이티브 OOXML Word(.docx) 조립 및 무결성 검증 실행 중... ({out_file.name})")
        com_info = build_docx_from_spec(
            spec=spec,
            output_path=out_file,
            base_template_path=base_tpl,
            header_label=eff_header_label,
            run_word_com=True,
            export_pdf_preview=False,
            figure_assets=figure_assets or None,
        )
        if com_info.get("word_com_error"):
            _log(f"⚠ MS Word 목차·필드 자동 갱신 실패: {com_info['word_com_error']}")
        elif com_info.get("word_com_updated"):
            _log("MS Word 백그라운드 목차·각주 참조 필드 자동 갱신 완료.")
    elif fmt == "xlsx":
        from app.office_builders import build_xlsx_from_spec

        _log(f"네이티브 Excel(.xlsx) 통합문서 생성 중... ({out_file.name})")
        build_xlsx_from_spec(spec, out_file)
        com_info = {}
    else:
        from app.office_builders import build_pptx_from_spec

        _log(f"네이티브 PowerPoint(.pptx) 슬라이드 생성 중... ({out_file.name})")
        build_pptx_from_spec(spec, out_file)
        com_info = {}

    from app.auditor import run_deterministic_audit

    _log("기계적 수치 실존 교차검증 및 [확인 필요] 항목 집계 중...")
    audit = run_deterministic_audit(spec, parsed_slots, instructions)

    meta = exec_meta or {}
    result_payload = {
        "status": "completed",
        "completed_at": datetime.now().isoformat(timespec="seconds"),
        "output_format": fmt,
        "output_filename": out_file.name,
        "output_path": str(out_file),
        "locked_fallback_note": locked_fallback_note,
        "document_title": spec.get("document_title", safe_stem),
        "executed_provider": meta.get("executed_provider") or provider,
        "executed_provider_label": meta.get("executed_provider_label") or provider,
        "executed_model": meta.get("executed_model") or model,
        "detail_level": norm_detail,
        "detail_level_label": DETAIL_LEVEL_LABELS[norm_detail],
        "parse_warnings": warnings_list,
        "processing_note": processing_note,
        "routing": routing,
        "word_com": com_info,
        "audit": audit,
        "figures_summary": figures_summary,
    }
    (job_dir / "result.json").write_text(json.dumps(result_payload, ensure_ascii=False, indent=2), encoding="utf-8")
    _log(f"초안 생성 및 검증 완료! (노란색 확인 필요: {audit['needs_check_count']}건, 원천 수치 일치 검증: {audit['verified_count']}건)")
    return result_payload


async def run_generation_job(
    job_dir: Path,
    job_state: Dict[str, Any],
    slot_files_meta: Dict[str, List[Dict[str, Any]]],
    routing: Dict[str, Any],
    instructions: str,
    prev_eff_date: str,
    author: str,
    output_format: str,
    provider: str = "api",
    model: str = "",
    output_dir: str = "",
    output_filename: str = "",
    detail_level: str = "balanced",
    include_figures: bool = True,
) -> None:
    def log_cb(msg: str) -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        job_state["logs"].append(f"[{ts}] {msg}")
        job_state["updated_at"] = datetime.now().isoformat(timespec="seconds")

    def is_cancelled() -> bool:
        return bool(job_state.get("cancelled"))

    try:
        job_state["status"] = "running"
        norm_detail = normalize_detail_level(detail_level)
        eff_include_figures = bool(include_figures and (output_format or "docx").strip().lower() == "docx")
        log_cb(f"슬롯에 선택된 모든 문서의 본문·표·페이지 정밀 추출 시작... (작성 상세도: {DETAIL_LEVEL_LABELS[norm_detail]})")

        from app.parser import parse_document_full

        preset = DEFAULT_DOC_PROFILE

        parsed_slots: Dict[str, List[Dict[str, Any]]] = {}
        next_fig_idx = 1
        for skey, flist in slot_files_meta.items():
            parsed_slots[skey] = []
            want_bp = skey in ("exemplar", "target_draft")
            want_fig_scan = eff_include_figures and skey in ("source_data", "reference")
            # ②/③ keep the verbatim cap (never map-reduced); ①/④ get a much larger safety cap
            max_chars = EXEMPLAR_MAX_CHARS if want_bp else SOURCE_MAX_CHARS
            for fmeta in flist:
                if is_cancelled():
                    raise JobCancelled()
                fpath = Path(fmeta["path"])
                log_cb(f"문서 파싱 중: {fpath.name}")
                parsed_doc = await asyncio.to_thread(
                    parse_document_full,
                    fpath,
                    max_chars,
                    want_bp,
                    extract_figures=(want_fig_scan and fpath.suffix.lower() == ".pdf"),
                    figure_id_prefix="IMG",
                    figure_start_index=next_fig_idx,
                )
                fig_cat = parsed_doc.get("figure_catalog") or []
                if fig_cat:
                    next_fig_idx += len(fig_cat)
                    scan_sec = (parsed_doc.get("figure_scan_meta") or {}).get("scan_seconds", 0.0)
                    log_cb(f"원천 도해 스캔 완료: {fpath.name} (후보 {len(fig_cat)}건, {scan_sec:.1f}초)")
                parsed_slots[skey].append(parsed_doc)

        parse_warnings = collect_parse_warnings(parsed_slots)
        for w in parse_warnings:
            log_cb(f"⚠ {w}")

        figure_catalog = _collect_figure_catalog(parsed_slots)
        header_text, doc_entries, tail_text = build_prompt_components(
            routing=routing,
            parsed_slots=parsed_slots,
            preset=preset,
            instructions=instructions,
            prev_eff_date_override=prev_eff_date,
            author_override=author,
            output_format=output_format,
            detail_level=norm_detail,
            include_figures=eff_include_figures,
        )

        settings = load_settings()
        prov = (provider or "api").strip().lower()
        chosen_model = (model or "").strip()
        if prov not in DIRECT_API_PROVIDERS:
            raise ValueError(f"지원하지 않는 AI 제공사입니다: {prov}")

        # Large source inputs: automatic 2-pass (Map fact extraction -> Reduce authoring)
        budget = resolve_token_budget(settings, prov, chosen_model)

        async def _map_call(prompt_text: str, **kw: Any):
            return await _call_direct_api_raw(prompt_text, settings, log_cb, **kw)

        reduce_entries, map_info = await condense_entries_if_needed(
            header_text,
            doc_entries,
            tail_text,
            budget=budget,
            call_fn=_map_call,
            call_kwargs={
                "provider": prov,
                "model": chosen_model,
                "response_mode": "text",
                "temperature": 0.0,
                "timeout": MAP_CALL_TIMEOUT_SEC,
                "quiet_log": True,
            },
            log_cb=log_cb,
            is_cancelled=is_cancelled,
            instructions=instructions,
            detail_level=norm_detail,
        )
        prompt = _assemble_prompt_from_components(header_text, reduce_entries, tail_text)
        processing_note = ""
        if map_info.get("applied"):
            processing_note = (
                f"대용량 원천 2단계 처리 적용 ({', '.join(str(f) for f in map_info.get('mapped_files') or [])})"
            )

        if is_cancelled():
            raise JobCancelled()
        spec, exec_meta = await _execute_spec_generation(
            prompt=prompt,
            settings=settings,
            provider=prov,
            model=chosen_model,
            log_cb=log_cb,
            routing=routing,
        )

        if is_cancelled():
            raise JobCancelled()
        res = await asyncio.to_thread(
            compile_spec_to_outputs,
            job_dir,
            spec,
            routing,
            parsed_slots,
            preset,
            instructions,
            output_format,
            log_cb,
            output_dir,
            output_filename,
            prov,
            chosen_model,
            exec_meta,
            norm_detail,
            parse_warnings,
            processing_note,
            eff_include_figures,
            figure_catalog,
        )
        job_state["status"] = "completed"
        job_state["result"] = res

    except JobCancelled:
        job_state["status"] = "cancelled"
        job_state["error"] = "사용자가 새 작업을 시작하거나 앱을 종료하여 작업이 취소되었습니다."
    except Exception as e:
        tb = traceback.format_exc()
        log_cb(f"오류 발생: {e}")
        job_state["status"] = "failed"
        job_state["error"] = str(e)
        job_state["traceback"] = tb


async def run_quick_refine_job(
    job_dir: Path,
    job_state: Dict[str, Any],
    refine_instruction: str,
) -> None:
    """
    Quick Refine:
    Applies free-text refine_instruction to existing spec.json via Direct API and recompiles outputs.
    """
    def log_cb(msg: str) -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        job_state["logs"].append(f"[{ts}] [빠른 수정] {msg}")

    try:
        job_state["status"] = "running"
        spec_path = job_dir / "spec.json"
        ctx_path = job_dir / "bridge_context.json"
        if not spec_path.exists():
            raise RuntimeError("기존 생성 설계도(spec.json)를 찾을 수 없습니다.")

        spec = json.loads(spec_path.read_text(encoding="utf-8"))

        ctx_meta = json.loads(ctx_path.read_text(encoding="utf-8")) if ctx_path.exists() else {}
        saved_routing = ctx_meta.get("routing") or (job_state.get("result") or {}).get("routing")
        settings = load_settings()

        raw_prov = str(ctx_meta.get("provider") or settings.get("last_provider") or "api").strip().lower()
        if raw_prov in VALID_PROVIDERS:
            r_prov = raw_prov
            r_model = str(ctx_meta.get("model") or (settings.get("last_models") or {}).get(r_prov) or "").strip()
        else:
            # Legacy session fallback (e.g. removed "agy" provider): discard incompatible CLI model ID
            r_prov = "api"
            r_model = str((settings.get("last_models") or {}).get("api") or "").strip()

        saved_detail_level = normalize_detail_level(
            ctx_meta.get("detail_level")
            or (job_state.get("result") or {}).get("detail_level")
            or "balanced"
        )
        detail_label = DETAIL_LEVEL_LABELS[saved_detail_level]
        saved_include_figures = bool(ctx_meta.get("include_figures", False))
        saved_figure_catalog: List[Dict[str, Any]] = []
        fig_cat_name = str(ctx_meta.get("figure_catalog_file") or "").strip()
        if fig_cat_name:
            fig_cat_path = job_dir / Path(fig_cat_name).name
            if fig_cat_path.is_file():
                try:
                    loaded_cat = json.loads(fig_cat_path.read_text(encoding="utf-8"))
                    if isinstance(loaded_cat, list):
                        saved_figure_catalog = loaded_cat
                except Exception:
                    pass
        exec_meta: Optional[Dict[str, str]] = None

        # If free-text refine_instruction is provided
        if refine_instruction and refine_instruction.strip():
            fig_preserve_note = (
                "- 기존 DocumentSpec의 `figure` 블록과 `image_id`는 사용자가 삭제·변경을 요청하지 않는 한 유지하세요.\n"
                if saved_include_figures and saved_figure_catalog
                else ""
            )
            refine_prompt = (
                "아래는 기존에 생성된 DocumentSpec JSON입니다. 사용자의 추가 수정 요청만 정확히 반영하여 "
                "수정된 전체 DocumentSpec JSON을 순수 JSON으로 출력하세요.\n"
                f"- 기본 작성 상세도 유지: `{detail_label} ({saved_detail_level})` 수준의 서술 밀도를 유지하세요"
                "(단, 사용자가 수정 요청에서 명시적으로 더 간결하게/더 자세하게 변경을 요구한 경우 사용자 요청을 우선합니다).\n"
                f"{fig_preserve_note}"
                "- 할루시네이션 절대 금지: 기존 DocumentSpec JSON에 없는 원천 수치·문서번호·세부 시험 절차를 임의로 창작하지 마세요. "
                "기존 근거 범위 내에서 문구·구성을 다듬고, 새 원천 근거가 꼭 필요한 항목은 `[확인 필요: 원천 자료 확인]`으로 표기하세요.\n\n"
                f"[사용자 수정 요청]:\n{refine_instruction.strip()}\n\n"
                f"[기존 DocumentSpec JSON]:\n{json.dumps(spec, ensure_ascii=False, separators=(',', ':'))}"
            )
            api_cfg = resolve_unified_api_config(settings)
            lbl = api_cfg["label"] if r_prov == "api" else r_prov.upper()
            log_cb(f"추가 수정 요청 사항을 {lbl} 엔진으로 반영 중...")

            spec, exec_meta = await _execute_spec_generation(
                prompt=refine_prompt,
                settings=settings,
                provider=r_prov,
                model=r_model,
                log_cb=log_cb,
                routing=saved_routing,
            )

        # Recompile outputs (always persist normalized r_prov, r_model, and saved_detail_level)
        saved_out_dir = ""
        saved_out_fn = ""
        saved_warnings: List[str] = list(ctx_meta.get("parse_warnings") or [])
        saved_note = str(ctx_meta.get("processing_note") or "")
        if ctx_meta:
            routing = ctx_meta["routing"]
            parsed_slots = load_audit_sources(job_dir, ctx_meta)
            preset = ctx_meta.get("preset") or DEFAULT_DOC_PROFILE
            instructions = (ctx_meta.get("instructions") or "") + ("\n" + refine_instruction if refine_instruction else "")
            output_format = ctx_meta.get("output_format") or "docx"
            saved_out_dir = ctx_meta.get("output_dir", "")
            saved_out_fn = ctx_meta.get("output_filename", "")
        else:
            prev_res = job_state.get("result") or {}
            routing = prev_res.get("routing") or {}
            parsed_slots = {}
            preset = DEFAULT_DOC_PROFILE
            instructions = refine_instruction or ""
            output_format = prev_res.get("output_format", "docx")
            saved_warnings = list(prev_res.get("parse_warnings") or [])

        res = await asyncio.to_thread(
            compile_spec_to_outputs,
            job_dir,
            spec,
            routing,
            parsed_slots,
            preset,
            instructions,
            output_format,
            log_cb,
            saved_out_dir,
            saved_out_fn,
            r_prov,
            r_model,
            exec_meta,
            saved_detail_level,
            saved_warnings,
            saved_note,
            saved_include_figures,
            saved_figure_catalog,
        )
        job_state["status"] = "completed"
        job_state["result"] = res

    except Exception as e:
        log_cb(f"수정 중 오류: {e}")
        job_state["status"] = "failed"
        job_state["error"] = str(e)
