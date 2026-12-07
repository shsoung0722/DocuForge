"""
Large source-data (① / ④) handling:
  - Korean-aware token estimation & model-family context budgets
  - Page-boundary chunking with head/tail table-context overlap
  - Parallel 2-pass Map-Reduce fact extraction (TPM-friendly, retry, MAX_TOKENS auto-split, fail-fast)
  - Audit-source persistence (audit_sources.json) shared by generation & Quick Refine

The actual LLM call is injected (`call_fn`) so this module has no import cycle with orchestrator.py
and can be unit-tested with simple async mocks.
"""
from __future__ import annotations

import asyncio
import json
import random
import re
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

from app.config import (
    MAP_CHUNK_CHAR_LIMIT,
    MAP_MAX_CHUNKS,
    MAP_MAX_CONCURRENCY,
    MAP_RETRY_DELAYS,
    MAP_STAGGER_SECONDS,
    resolve_unified_api_config,
)

AUDIT_SOURCES_FILENAME = "audit_sources.json"
MAP_SOURCE_SLOTS = ("source_data", "reference")

# (raw_text, finish_reason, exec_meta)
CallFn = Callable[..., Awaitable[Tuple[str, str, Dict[str, str]]]]


class JobCancelled(Exception):
    """Raised when the user started a new session / shut down while a job is running."""


class MapStageError(RuntimeError):
    """Raised when a map chunk could not be extracted completely (no silent data loss)."""


# ============================================================================ token budget
def estimate_tokens(text: str) -> int:
    """Rough Korean-aware estimate: ASCII ≈ 0.28 tok/char, non-ASCII(Hangul etc.) ≈ 1.15 tok/char."""
    if not text:
        return 0
    ascii_cnt = sum(1 for ch in text if ord(ch) < 128)
    other = len(text) - ascii_cnt
    return int(ascii_cnt * 0.28 + other * 1.15) + 1


def resolve_token_budget(settings: Dict[str, Any], provider: str, model: str) -> Dict[str, Any]:
    """
    Context budget by model family. `provider="api"` is resolved through the unified API key config,
    and the model id string (incl. OpenRouter prefixes like `google/gemini-...`) takes precedence.
    """
    prov = (provider or "api").strip().lower()
    if prov in ("", "api"):
        try:
            prov = str(resolve_unified_api_config(settings or {}).get("provider") or "").lower()
        except Exception:
            prov = ""
    m = (model or "").strip().lower()
    tail = m.split("/")[-1]

    if "gemini" in m or (not m and prov == "gemini"):
        return {"family": "gemini_1m", "single_pass": 220_000, "reduce_max": 320_000}
    if "claude" in m or (not m and prov == "claude"):
        return {"family": "claude_200k", "single_pass": 115_000, "reduce_max": 150_000}
    if tail.startswith(("gpt-4.1", "gpt-5", "o1", "o3", "o4")):
        return {"family": "openai_large", "single_pass": 115_000, "reduce_max": 150_000}
    if tail.startswith(("gpt-4o", "gpt-4-turbo", "chatgpt-4o")):
        return {"family": "openai_128k", "single_pass": 75_000, "reduce_max": 95_000}
    if prov == "gemini":
        return {"family": "gemini_1m", "single_pass": 220_000, "reduce_max": 320_000}
    if prov == "claude":
        return {"family": "claude_200k", "single_pass": 115_000, "reduce_max": 150_000}
    return {"family": "conservative", "single_pass": 60_000, "reduce_max": 85_000}


# ============================================================================ chunking
_UNIT_SPLIT_RE = re.compile(r"(?m)^(?=--- \[(?:Page|Sheet|Slide)\b[^\]]*\] ---)")
_PAGE_NUM_RE = re.compile(r"--- \[Page (\d+)\s*/\s*\d+\] ---")
_SHEET_RE = re.compile(r"--- \[Sheet: ([^\]]+)\] ---")
_SLIDE_RE = re.compile(r"--- \[Slide (\d+)\] ---")


def _split_units(text: str) -> List[str]:
    units = [u for u in _UNIT_SPLIT_RE.split(text or "") if u.strip()]
    return units or ([text] if text else [])


def _split_oversized_unit(unit: str, limit: int) -> List[str]:
    """Split one page/sheet bigger than `limit` by lines, then hard-slice any single giant line."""
    pieces: List[str] = []
    buf: List[str] = []
    size = 0
    for line in unit.splitlines():
        while len(line) > limit:
            if buf:
                pieces.append("\n".join(buf))
                buf, size = [], 0
            pieces.append(line[:limit])
            line = line[limit:]
        if size + len(line) + 1 > limit and buf:
            pieces.append("\n".join(buf))
            buf, size = [], 0
        buf.append(line)
        size += len(line) + 1
    if buf:
        pieces.append("\n".join(buf))
    # Re-attach the unit marker to continuation pieces so the source location is never lost
    marker_m = re.match(r"(--- \[[^\]]+\] ---)", unit.strip())
    if marker_m and len(pieces) > 1:
        marker = marker_m.group(1)
        pieces = [pieces[0]] + [f"{marker} (계속)\n{p}" for p in pieces[1:]]
    return [p for p in pieces if p.strip()]


def _unit_label(units: List[str], fallback: str) -> str:
    joined = "\n".join(units)
    pages = [int(x) for x in _PAGE_NUM_RE.findall(joined)]
    if pages:
        lo, hi = min(pages), max(pages)
        return f"p.{lo}" if lo == hi else f"p.{lo}~p.{hi}"
    sheets = _SHEET_RE.findall(joined)
    if sheets:
        return "시트: " + ", ".join(dict.fromkeys(s.strip() for s in sheets))
    slides = [int(x) for x in _SLIDE_RE.findall(joined)]
    if slides:
        return f"슬라이드 {min(slides)}~{max(slides)}"
    return fallback


def _overlap_snippet(prev_unit: str) -> str:
    """Head(700)+tail(500) of the previous page so a table header spanning pages is not lost."""
    txt = (prev_unit or "").strip()
    if len(txt) <= 1200:
        return txt
    return f"{txt[:700]}\n...(중략)...\n{txt[-500:]}"


def chunk_doc_text(text: str, limit: int = MAP_CHUNK_CHAR_LIMIT) -> List[Dict[str, str]]:
    """
    Split a long document on page/sheet/slide boundaries (never mid-page unless one page alone
    exceeds `limit`). Each chunk carries a location label and a head/tail overlap of the
    previous page for cross-page tables.
    """
    units: List[str] = []
    for u in _split_units(text):
        units.extend(_split_oversized_unit(u, limit) if len(u) > limit else [u])

    groups: List[List[str]] = []
    cur: List[str] = []
    size = 0
    for u in units:
        if cur and size + len(u) > limit:
            groups.append(cur)
            cur, size = [], 0
        cur.append(u)
        size += len(u)
    if cur:
        groups.append(cur)

    chunks: List[Dict[str, str]] = []
    for gi, grp in enumerate(groups):
        overlap = _overlap_snippet(groups[gi - 1][-1]) if gi > 0 else ""
        chunks.append({
            "text": "\n\n".join(grp),
            "label": _unit_label(grp, f"구간 {gi + 1}"),
            "overlap": overlap,
        })
    return chunks


def _halve_chunk(chunk: Dict[str, str]) -> List[Dict[str, str]]:
    text = chunk["text"]
    units = _split_units(text)
    if len(units) >= 2:
        mid = len(units) // 2
        parts = ["\n\n".join(units[:mid]), "\n\n".join(units[mid:])]
    else:
        lines = text.splitlines()
        if len(lines) >= 2:
            mid = len(lines) // 2
            parts = ["\n".join(lines[:mid]), "\n".join(lines[mid:])]
        else:
            mid = len(text) // 2
            parts = [text[:mid], text[mid:]]
    out: List[Dict[str, str]] = []
    for i, p in enumerate(parts):
        out.append({
            "text": p,
            "label": _unit_label(_split_units(p), f"{chunk['label']}-{i + 1}"),
            "overlap": chunk.get("overlap", "") if i == 0 else _overlap_snippet(_split_units(parts[0])[-1]),
        })
    return out


# ============================================================================ map prompt
MAP_SYSTEM_PROMPT = (
    "당신은 기술·품질(GMP) 문서용 무손실 사실 추출 엔지니어입니다. 요약해서 정보를 버리지 말고, "
    "원문에 있는 사실·수치를 원문 표기 그대로 구조화된 마크다운 팩트 카드로만 출력하세요. "
    "JSON이나 부연 설명은 출력하지 마세요."
)


def build_map_prompt(
    filename: str,
    slot_label: str,
    chunk: Dict[str, str],
    idx: int,
    total: int,
    instructions: str = "",
    detail_level: str = "balanced",
    second_pass: bool = False,
    source_kind: str = "",
) -> str:
    parts: List[str] = []
    if second_pass:
        parts.append(
            "[2차 압축 작업] 아래는 이미 1차 추출된 팩트 카드입니다. 중복 항목만 병합하고, "
            "수치·단위·식별번호·판정·출처 [Page N]·[도해 자산: IMG-xxx] 표기는 하나도 삭제하거나 바꾸지 마세요."
        )
    parts.append(f"[원천 파일] {filename} — {slot_label}")
    parts.append(f"[추출 구간] {chunk.get('label', '')} (분할 {idx}/{total})")
    if source_kind == "email":
        parts.append("[자료 성격] 메일 협의 이력 — 날짜·발신자·합의/예외/결정 사항을 시간순으로 보존하세요.")
    if instructions.strip():
        parts.append(f"[사용자 작성 지시사항 — 관련 정보는 반드시 보존]\n{instructions.strip()[:1500]}")
    parts.append(f"[최종 문서 작성 상세도] {detail_level} (단, 이 단계에서는 상세도와 무관하게 사실을 빠짐없이 추출)")
    parts.append(
        "[추출 규칙]\n"
        "1. 이 구간에 등장하는 핵심 사실, 시험/검토 항목, 조건, 수치·단위, 로트·문서·장비 식별번호, 날짜·일정, "
        "판정 결과, 허용기준, 규정·조항, 예외·이탈·협의 사항, 각주를 빠짐없이 추출하세요.\n"
        "2. 수치·단위·식별번호는 원문 표기 그대로(verbatim) 옮기세요. 단위 환산·반올림·의역 금지.\n"
        "3. 각 항목 끝에 출처를 `[Page N]`(시트/슬라이드면 해당 위치) 형식으로 표기하세요.\n"
        "4. 표는 마크다운 표로 보존하고, 반복되는 머리글·꼬리말·서명 로그 같은 의미 없는 반복만 생략하세요.\n"
        "5. 원문에 없는 내용은 절대 추가하지 마세요. 이 구간에 추출할 내용이 없으면 `[추출 항목 없음]`만 출력하세요.\n"
        "6. 원문에 `[도해 자산: ID | ...]` 표기가 있으면 설비 구조·단면도·P&ID·주요 HMI 화면 등 본문 설명에 유용한 핵심 도해의 `[도해 자산: ID | 출처 | 제목]` 표기를 ID 원형 그대로 보존하세요."
    )
    if chunk.get("overlap"):
        parts.append(
            "[직전 페이지 문맥 참조 — 표 제목·열 머리글 확인용이며 이 부분 자체는 중복 추출하지 마세요]\n"
            f"{chunk['overlap']}"
        )
    parts.append(f"[추출 대상 원문]\n{chunk['text']}")
    return "\n\n".join(parts)


# ============================================================================ retry helpers
async def _map_sleep(seconds: float) -> None:
    await asyncio.sleep(seconds)


def _retry_after_seconds(exc: BaseException) -> Optional[float]:
    for holder in (exc, getattr(exc, "response", None)):
        if holder is None:
            continue
        val = getattr(holder, "retry_after", None)
        if val:
            try:
                return float(val)
            except (TypeError, ValueError):
                pass
        headers = getattr(holder, "headers", None)
        if headers:
            try:
                ra = headers.get("retry-after") or headers.get("Retry-After")
                if ra:
                    return float(ra)
            except (TypeError, ValueError, AttributeError):
                pass
    return None


def _is_transient_error(exc: BaseException) -> bool:
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError, ConnectionError)):
        return True
    status = getattr(exc, "status_code", None) or getattr(getattr(exc, "response", None), "status_code", None)
    if isinstance(status, int) and (status == 429 or status >= 500):
        return True
    low = str(exc).lower()
    return any(
        k in low
        for k in ("429", "rate limit", "rate_limit", "resource_exhausted", "overloaded", "503", "502",
                  "500 internal", "timed out", "timeout", "temporarily", "unavailable")
    )


async def _call_with_retry(call_fn: CallFn, prompt: str, call_kwargs: Dict[str, Any], log_cb: Callable[[str], None], label: str):
    last_exc: Optional[BaseException] = None
    for attempt in range(len(MAP_RETRY_DELAYS) + 1):
        try:
            return await call_fn(prompt, **call_kwargs)
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            if attempt >= len(MAP_RETRY_DELAYS) or not _is_transient_error(exc):
                raise
            wait = _retry_after_seconds(exc)
            if wait is None:
                wait = MAP_RETRY_DELAYS[attempt] + random.uniform(0, 1.0)
            wait = min(max(wait, 1.0), 90.0)
            log_cb(f"⚠ 1단계 팩트 추출 일시 오류({label}) — {wait:.0f}초 후 재시도 ({attempt + 1}/{len(MAP_RETRY_DELAYS)}): {str(exc)[:120]}")
            await _map_sleep(wait)
    raise last_exc  # pragma: no cover


def _is_truncated(finish_reason: str) -> bool:
    fr = (finish_reason or "").upper()
    return fr in ("MAX_TOKENS", "LENGTH") or "MAX_TOKENS" in fr


# ============================================================================ map-reduce core
async def _extract_chunk(
    call_fn: CallFn,
    call_kwargs: Dict[str, Any],
    entry: Dict[str, Any],
    chunk: Dict[str, str],
    idx: int,
    total: int,
    instructions: str,
    detail_level: str,
    log_cb: Callable[[str], None],
    is_cancelled: Callable[[], bool],
    second_pass: bool = False,
    allow_split: bool = True,
) -> str:
    if is_cancelled():
        raise JobCancelled()
    prompt = build_map_prompt(
        filename=entry.get("filename", "문서"),
        slot_label=entry.get("slot_label", ""),
        chunk=chunk,
        idx=idx,
        total=total,
        instructions=instructions,
        detail_level=detail_level,
        second_pass=second_pass,
        source_kind=str(entry.get("source_kind") or ""),
    )
    label = f"{entry.get('filename', '문서')} {chunk.get('label', '')}"
    raw_text, finish_reason, _meta = await _call_with_retry(call_fn, prompt, call_kwargs, log_cb, label)

    if _is_truncated(finish_reason):
        if not allow_split:
            raise MapStageError(f"1단계 팩트 추출 응답이 출력 한도로 잘렸습니다({label}). 무음 누락 방지를 위해 작업을 중단합니다.")
        log_cb(f"⚠ {label}: 출력 한도 도달 — 구간을 절반으로 나눠 다시 추출합니다.")
        halves = _halve_chunk(chunk)
        outs: List[str] = []
        for h in halves:
            outs.append(
                await _extract_chunk(
                    call_fn, call_kwargs, entry, h, idx, total, instructions, detail_level,
                    log_cb, is_cancelled, second_pass=second_pass, allow_split=False,
                )
            )
        return "\n\n".join(outs)

    if not (raw_text or "").strip():
        raise MapStageError(f"1단계 팩트 추출 결과가 비어 있습니다({label}). 무음 누락 방지를 위해 작업을 중단합니다.")
    return raw_text.strip()


async def _run_map_over_entries(
    entries_to_map: List[Dict[str, Any]],
    call_fn: CallFn,
    call_kwargs: Dict[str, Any],
    instructions: str,
    detail_level: str,
    log_cb: Callable[[str], None],
    is_cancelled: Callable[[], bool],
    second_pass: bool = False,
) -> Dict[int, str]:
    """Run map extraction for the given entries (keyed by id(entry)) and return {id: condensed_text}."""
    jobs: List[Tuple[Dict[str, Any], int, int, Dict[str, str]]] = []
    for entry in entries_to_map:
        chunks = chunk_doc_text(entry.get("text") or "")
        for ci, ch in enumerate(chunks, start=1):
            jobs.append((entry, ci, len(chunks), ch))

    if len(jobs) > MAP_MAX_CHUNKS:
        raise MapStageError(
            f"원천 자료가 너무 방대합니다(분할 {len(jobs)}개 > 상한 {MAP_MAX_CHUNKS}개). "
            "핵심 문서만 선별해 첨부하거나 대형 컨텍스트 모델(Gemini 등)을 선택해 주세요."
        )

    total_jobs = len(jobs)
    if total_jobs == 0:
        return {}
    stage = "2차 압축" if second_pass else "1단계 팩트 추출"
    log_cb(f"{stage} 시작: {len(entries_to_map)}개 문서 → {total_jobs}개 구간 병렬 처리 (동시 {MAP_MAX_CONCURRENCY}개)")

    sem = asyncio.Semaphore(MAP_MAX_CONCURRENCY)
    results: Dict[int, str] = {}
    done_count = 0
    lock = asyncio.Lock()

    async def _worker(job_idx: int, entry: Dict[str, Any], ci: int, ctot: int, ch: Dict[str, str]) -> None:
        nonlocal done_count
        if job_idx and MAP_STAGGER_SECONDS:
            await _map_sleep(min(job_idx, MAP_MAX_CONCURRENCY) * MAP_STAGGER_SECONDS)
        async with sem:
            text = await _extract_chunk(
                call_fn, call_kwargs, entry, ch, ci, ctot, instructions, detail_level,
                log_cb, is_cancelled, second_pass=second_pass,
            )
        async with lock:
            results[job_idx] = text
            done_count += 1
            log_cb(f"{stage} 진행 중 ({done_count}/{total_jobs} 완료 — {entry.get('filename', '문서')} {ch.get('label', '')})")

    tasks = [
        asyncio.create_task(_worker(i, e, ci, ctot, ch))
        for i, (e, ci, ctot, ch) in enumerate(jobs)
    ]
    try:
        done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_EXCEPTION)
        for t in done:
            exc = t.exception()
            if exc is not None:
                for p in pending:
                    p.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
                raise exc
    except asyncio.CancelledError:
        for t in tasks:
            t.cancel()
        raise

    condensed: Dict[int, str] = {}
    cursor = 0
    for entry in entries_to_map:
        chunks_n = sum(1 for (e, _ci, _ct, _ch) in jobs if e is entry)
        parts: List[str] = []
        for k in range(chunks_n):
            e, ci, ctot, ch = jobs[cursor + k]
            parts.append(f"[팩트 카드 {ci}/{ctot} — {ch.get('label', '')}]\n{results[cursor + k]}")
        cursor += chunks_n
        orig_len = len(entry.get("text") or "")
        body = "\n\n".join(parts)
        condensed[id(entry)] = (
            f"[{'2차 압축' if second_pass else '1단계 무손실 팩트 추출본'} — 원문 {orig_len:,}자 → {len(body):,}자, "
            f"출처 [Page N] 표기 유지]\n{body}"
        )
    return condensed


def _assemble_len_tokens(header: str, entries: List[Dict[str, Any]], tail: str) -> int:
    return estimate_tokens(header) + estimate_tokens(tail) + sum(estimate_tokens(e.get("text") or "") + 30 for e in entries)


async def condense_entries_if_needed(
    header_text: str,
    doc_entries: List[Dict[str, Any]],
    tail_text: str,
    budget: Dict[str, Any],
    call_fn: CallFn,
    call_kwargs: Dict[str, Any],
    log_cb: Callable[[str], None],
    is_cancelled: Callable[[], bool],
    instructions: str = "",
    detail_level: str = "balanced",
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """
    Return (entries_for_reduce, info). When the full prompt fits `single_pass`, entries are returned unchanged.
    Otherwise only ①/④ entries are map-extracted (②/③ stay verbatim) until the prompt fits.
    """
    total_tokens = _assemble_len_tokens(header_text, doc_entries, tail_text)
    info: Dict[str, Any] = {"applied": False, "estimated_tokens": total_tokens, "budget": budget}
    single_pass = int(budget["single_pass"])
    reduce_max = int(budget["reduce_max"])
    if total_tokens <= single_pass:
        return doc_entries, info

    fixed_entries = [e for e in doc_entries if e.get("slot") not in MAP_SOURCE_SLOTS]
    src_entries = [e for e in doc_entries if e.get("slot") in MAP_SOURCE_SLOTS]
    fixed_tokens = _assemble_len_tokens(header_text, fixed_entries, tail_text)
    if fixed_tokens >= reduce_max * 0.85:
        raise MapStageError(
            f"모범 선례·개정 원본 문서만으로 선택한 모델의 입력 한도에 근접했습니다(추정 {fixed_tokens:,} 토큰 / 한도 {reduce_max:,}). "
            "기준 문서를 줄이거나 더 큰 컨텍스트 모델(Gemini 등)을 선택해 주세요."
        )
    if not src_entries:
        if total_tokens > reduce_max:
            raise MapStageError(
                f"입력 분량(추정 {total_tokens:,} 토큰)이 모델 한도({reduce_max:,})를 초과합니다. 첨부 문서를 줄여 주세요."
            )
        return doc_entries, info

    remaining = max(int(single_pass * 0.25), single_pass - fixed_tokens)
    verbatim_tokens = sum(estimate_tokens(e.get("text") or "") for e in src_entries)
    to_map: List[Dict[str, Any]] = []
    for e in sorted(src_entries, key=lambda x: len(x.get("text") or ""), reverse=True):
        if verbatim_tokens <= remaining * 0.6:
            break
        if not (e.get("text") or "").strip():
            continue
        to_map.append(e)
        verbatim_tokens -= estimate_tokens(e.get("text") or "")

    if not to_map:
        if total_tokens > reduce_max:
            raise MapStageError(
                f"입력 분량(추정 {total_tokens:,} 토큰)이 모델 한도({reduce_max:,})를 초과합니다. 첨부 문서를 줄여 주세요."
            )
        return doc_entries, info

    log_cb(
        f"대용량 원천 감지 (추정 {total_tokens:,} 토큰 > 1회 처리 한도 {single_pass:,}) — "
        f"원천 {len(to_map)}개 문서를 2단계(팩트 추출 → 최종 작성)로 처리합니다."
    )
    condensed = await _run_map_over_entries(
        to_map, call_fn, call_kwargs, instructions, detail_level, log_cb, is_cancelled
    )
    new_entries: List[Dict[str, Any]] = []
    for e in doc_entries:
        if id(e) in condensed:
            ne = dict(e)
            ne["text"] = condensed[id(e)]
            ne["map_reduced"] = True
            new_entries.append(ne)
        else:
            new_entries.append(e)

    after_tokens = _assemble_len_tokens(header_text, new_entries, tail_text)
    rounds = 1
    if after_tokens > reduce_max:
        mapped = [e for e in new_entries if e.get("map_reduced")]
        log_cb(f"1단계 결과도 큽니다(추정 {after_tokens:,} 토큰 > {reduce_max:,}) — 팩트 카드 2차 압축을 1회 수행합니다.")
        condensed2 = await _run_map_over_entries(
            mapped, call_fn, call_kwargs, instructions, detail_level, log_cb, is_cancelled, second_pass=True
        )
        new_entries = [
            ({**e, "text": condensed2[id(e)]} if id(e) in condensed2 else e) for e in new_entries
        ]
        after_tokens = _assemble_len_tokens(header_text, new_entries, tail_text)
        rounds = 2
        if after_tokens > reduce_max:
            raise MapStageError(
                f"2차 압축 후에도 입력 분량(추정 {after_tokens:,} 토큰)이 모델 한도({reduce_max:,})를 넘습니다. "
                "원천 자료를 나누어 작성하거나 더 큰 컨텍스트 모델을 선택해 주세요."
            )

    log_cb(f"1단계 팩트 추출 완료 (추정 {total_tokens:,} → {after_tokens:,} 토큰). 2단계 최종 문서 설계 시작...")
    info.update({
        "applied": True,
        "rounds": rounds,
        "mapped_files": [e.get("filename") for e in to_map],
        "estimated_tokens_after": after_tokens,
    })
    return new_entries, info


# ============================================================================ audit sources
def _audit_view_of_doc(d: Dict[str, Any]) -> Dict[str, Any]:
    keep: Dict[str, Any] = {
        "filename": d.get("filename"),
        "page_count": d.get("page_count"),
    }
    for k in ("revision_meta", "source_kind", "ext"):
        if d.get(k) is not None:
            keep[k] = d.get(k)
    if d.get("pages"):
        keep["pages"] = d["pages"]  # auditor.py ignores full_text when pages exist
    else:
        keep["full_text"] = d.get("full_text", "")
    return keep


def save_audit_sources(job_dir: Path, parsed_slots: Dict[str, List[Dict[str, Any]]]) -> str:
    payload = {slot: [_audit_view_of_doc(d) for d in (docs or [])] for slot, docs in (parsed_slots or {}).items()}
    (job_dir / AUDIT_SOURCES_FILENAME).write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return AUDIT_SOURCES_FILENAME


def load_audit_sources(job_dir: Path, ctx_meta: Dict[str, Any]) -> Dict[str, List[Dict[str, Any]]]:
    fname = (ctx_meta or {}).get("audit_sources_file")
    if fname:
        fpath = job_dir / Path(str(fname)).name
        if fpath.exists():
            try:
                data = json.loads(fpath.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
            except Exception:
                pass
    legacy = (ctx_meta or {}).get("parsed_slots")
    return legacy if isinstance(legacy, dict) else {}


def collect_parse_warnings(parsed_slots: Dict[str, List[Dict[str, Any]]]) -> List[str]:
    out: List[str] = []
    for docs in (parsed_slots or {}).values():
        for d in docs or []:
            for w in d.get("parse_warnings") or []:
                if w and w not in out:
                    out.append(str(w))
    return out
