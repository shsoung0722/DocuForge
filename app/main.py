import asyncio
import concurrent.futures
import gc
import hashlib
import json
import os
import re
import shutil
import subprocess
import threading
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from app.auto_router import analyze_workspace_routing
from app.config import (
    DEFAULT_OUTPUTS_DIR,
    OPENAI_COMPAT_PROVIDERS,
    STATIC_DIR,
    TEMP_WORKSPACES_DIR,
    VALID_DETAIL_LEVELS,
    VALID_PROVIDERS,
    WORKSPACES_DIR,
    detect_api_provider,
    list_preset_files,
    load_settings,
    resolve_unified_api_config,
    save_settings,
)

app = FastAPI(
    title="DocuForge",
    version="1.0.0",
    openapi_url=None,
    docs_url=None,
    redoc_url=None,
)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR), check_dir=False), name="static")

VALID_SLOTS = ("source_data", "exemplar", "target_draft", "reference")

# In-memory active session registry backed by isolated temp workspaces
SESSIONS: Dict[str, Dict[str, Any]] = {}
_MODEL_CACHE: Dict[str, Dict[str, Any]] = {}
_UVICORN_SERVER: Any = None
_SHUTDOWN_TASK: Optional[asyncio.Task[None]] = None
_FILE_DIALOG_LOCK = threading.Lock()
_TK_EXECUTOR = concurrent.futures.ThreadPoolExecutor(
    max_workers=1,
    thread_name_prefix="docuforge-tk",
)
_LAST_PICK_DIR: str = ""


def _cleanup_temp_workspaces(keep_job_id: Optional[str] = None) -> None:
    """
    Delete temporary session folders inside `workspaces/_tmp/` so no run artifacts remain.
    Any still-running job in a folder being deleted is flagged `cancelled` first so its
    background Map-Reduce stops calling the API and never writes into a deleted folder.
    """
    if TEMP_WORKSPACES_DIR.exists():
        for d in list(TEMP_WORKSPACES_DIR.glob("job_*")):
            if keep_job_id and d.name == keep_job_id:
                continue
            sess = SESSIONS.get(d.name)
            if sess is not None:
                sess["cancelled"] = True
            try:
                shutil.rmtree(d, ignore_errors=True)
                SESSIONS.pop(d.name, None)
            except Exception:
                pass
        if keep_job_id is None:
            try:
                if not any(TEMP_WORKSPACES_DIR.iterdir()):
                    TEMP_WORKSPACES_DIR.rmdir()
            except Exception:
                pass


def _safe_dest_name(name: str, max_len: int = 100) -> str:
    """
    Shorten very long file names (e.g. Outlook .msg named after a long subject) so that
    `workspaces/_tmp/job_.../uploads/<slot>/<name>` stays under the Windows MAX_PATH limit.
    The extension is always preserved.
    """
    if len(name) <= max_len:
        return name
    p = Path(name)
    digest = hashlib.sha1(name.encode("utf-8", errors="ignore")).hexdigest()[:8]
    stem = p.stem[:65].rstrip(" .") or "file"
    return f"{stem}_{digest}{p.suffix[:12]}"


def set_uvicorn_server(server: Any) -> None:
    global _UVICORN_SERVER
    _UVICORN_SERVER = server


def _cancel_pending_shutdown() -> None:
    global _SHUTDOWN_TASK
    if _SHUTDOWN_TASK is not None and not _SHUTDOWN_TASK.done():
        _SHUTDOWN_TASK.cancel()
    _SHUTDOWN_TASK = None


def _get_job_dir(job_id: str) -> Path:
    safe_id = re.sub(r"[^a-zA-Z0-9_-]", "", job_id)
    if not safe_id:
        raise HTTPException(status_code=400, detail="Invalid session ID")
    tmp_dir = TEMP_WORKSPACES_DIR / safe_id
    if tmp_dir.exists():
        return tmp_dir
    legacy_dir = WORKSPACES_DIR / safe_id
    if legacy_dir.exists():
        return legacy_dir
    return tmp_dir


def _save_session_meta(job_id: str) -> None:
    sess = SESSIONS.get(job_id)
    if not sess:
        return
    jdir = _get_job_dir(job_id)
    jdir.mkdir(parents=True, exist_ok=True)
    (jdir / "session.json").write_text(json.dumps(sess, ensure_ascii=False, indent=2), encoding="utf-8")


def _load_or_get_session(job_id: str) -> Dict[str, Any]:
    if job_id in SESSIONS:
        return SESSIONS[job_id]
    jdir = _get_job_dir(job_id)
    sfile = jdir / "session.json"
    if sfile.exists():
        sess = json.loads(sfile.read_text(encoding="utf-8"))
        SESSIONS[job_id] = sess
        return sess
    raise HTTPException(status_code=404, detail="작업 세션을 찾을 수 없습니다.")


def _recompute_routing(sess: Dict[str, Any]) -> Dict[str, Any]:
    slots = sess["slots"]
    routing = analyze_workspace_routing(
        source_files=slots["source_data"],
        exemplar_files=slots["exemplar"],
        target_draft_files=slots["target_draft"],
        reference_files=slots["reference"],
        instructions=sess.get("instructions", ""),
        preset_enabled=bool(sess.get("preset_enabled", False)),
        preset_filename=str(sess.get("preset_filename", "")),
    )
    sess["routing"] = routing
    return routing


class AnalyzeRequest(BaseModel):
    instructions: str = ""
    preset_enabled: Optional[bool] = None
    preset_filename: Optional[str] = None


class GenerateRequest(BaseModel):
    instructions: str = ""
    output_format: str = "docx"
    detail_level: str = "balanced"
    prev_eff_date: str = ""
    author: str = ""
    provider: str = "api"  # "api" | "gemini" | "claude" | "openai" | ...
    model: str = ""
    output_dir: str = ""
    output_filename: str = ""
    preset_enabled: Optional[bool] = None
    preset_filename: Optional[str] = None
    include_figures: bool = True


class RefineRequest(BaseModel):
    refine_instruction: str = ""


class SettingsUpdateRequest(BaseModel):
    api_key: Optional[str] = None
    custom_server_enabled: Optional[bool] = None
    custom_base_url: Optional[str] = None
    gemini_api_key: Optional[str] = None
    gemini_model: Optional[str] = None
    anthropic_api_key: Optional[str] = None
    openai_api_key: Optional[str] = None
    openai_base_url: Optional[str] = None
    openai_model: Optional[str] = None
    default_author: Optional[str] = None
    default_output_dir: Optional[str] = None
    last_provider: Optional[str] = None
    last_models: Optional[Dict[str, str]] = None


class AttachPathsRequest(BaseModel):
    paths: List[str] = []


def _resolve_initial_dir(initial_dir: str = "") -> str:
    if initial_dir:
        cleaned = initial_dir.strip().strip('"').strip("'")
        if cleaned:
            p = Path(cleaned)
            if p.exists():
                return str((p if p.is_dir() else p.parent).resolve())
    if _LAST_PICK_DIR and Path(_LAST_PICK_DIR).is_dir():
        return _LAST_PICK_DIR
    desktop = Path.home() / "Desktop"
    if desktop.is_dir():
        return str(desktop)
    return str(Path.home())


async def _extract_optional_initial_dir(request: Request) -> str:
    try:
        raw = await request.body()
        if not raw or not raw.strip():
            return ""
        data = json.loads(raw)
        if isinstance(data, dict):
            return str(data.get("initial_dir") or "").strip()
    except Exception:
        pass
    return ""


async def _run_on_tk_thread(fn: Any, *args: Any) -> Any:
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(_TK_EXECUTOR, fn, *args)


def _exec_tk_dialog(is_template: bool, slot: str, initial_dir: str) -> List[str]:
    global _LAST_PICK_DIR
    import tkinter as tk
    from tkinter import filedialog

    slot_titles = {
        "source_data": "DocuForge — ① 원천 데이터 파일 선택",
        "exemplar": "DocuForge — ② 모범 선례 문서 선택",
        "target_draft": "DocuForge — ③ 개정 대상 원본 파일 선택 (단일 파일)",
        "reference": "DocuForge — ④ 보조 참조 문서 선택",
    }
    start_dir = _resolve_initial_dir(initial_dir)
    selected: List[str] = []

    with _FILE_DIALOG_LOCK:
        try:
            import ctypes

            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass

        tk._support_default_root = False
        tk._default_root = None

        root: Optional[Any] = None
        try:
            root = tk.Tk()
            root.withdraw()
            root.attributes("-topmost", True)
            root.lift()
            root.focus_force()

            if is_template:
                chosen = filedialog.askopenfilename(
                    parent=root,
                    title="DocuForge — 프리셋 Word 양식(.docx) 선택",
                    initialdir=start_dir,
                    filetypes=[("Word 문서 (*.docx)", "*.docx")],
                )
                selected = [str(chosen)] if chosen else []
            elif slot == "target_draft":
                filetypes = [
                    ("Office 문서 (*.docx *.xlsx *.pptx *.xlsm)", "*.docx *.xlsx *.pptx *.xlsm"),
                    ("Word 문서 (*.docx)", "*.docx"),
                    ("모든 파일 (*.*)", "*.*"),
                ]
                chosen = filedialog.askopenfilename(
                    parent=root,
                    title=slot_titles.get(slot, "파일 선택"),
                    initialdir=start_dir,
                    filetypes=filetypes,
                )
                selected = [str(chosen)] if chosen else []
            else:
                if slot in ("source_data", "reference"):
                    filetypes = [
                        (
                            "지원 문서 (*.pdf *.docx *.xlsx *.xlsm *.pptx *.msg *.eml *.html *.htm *.txt *.csv *.md)",
                            "*.pdf *.docx *.xlsx *.xlsm *.pptx *.msg *.eml *.html *.htm *.txt *.csv *.md",
                        ),
                        ("PDF 문서 (*.pdf)", "*.pdf"),
                        ("Office 문서 (*.docx *.xlsx *.pptx *.xlsm)", "*.docx *.xlsx *.pptx *.xlsm"),
                        ("이메일 (*.msg *.eml)", "*.msg *.eml"),
                        ("웹 문서 (*.html *.htm)", "*.html *.htm"),
                        ("모든 파일 (*.*)", "*.*"),
                    ]
                else:
                    filetypes = [
                        (
                            "지원 문서 (*.pdf *.docx *.xlsx *.xlsm *.pptx *.txt *.csv *.md)",
                            "*.pdf *.docx *.xlsx *.xlsm *.pptx *.txt *.csv *.md",
                        ),
                        ("PDF 문서 (*.pdf)", "*.pdf"),
                        ("Office 문서 (*.docx *.xlsx *.pptx *.xlsm)", "*.docx *.xlsx *.pptx *.xlsm"),
                        ("모든 파일 (*.*)", "*.*"),
                    ]
                chosen_multi = filedialog.askopenfilenames(
                    parent=root,
                    title=slot_titles.get(slot, "파일 선택"),
                    initialdir=start_dir,
                    filetypes=filetypes,
                )
                selected = [str(p) for p in chosen_multi if p] if chosen_multi else []
        finally:
            if root is not None:
                try:
                    root.update_idletasks()
                except Exception:
                    pass
                try:
                    root.destroy()
                except Exception:
                    pass
            root = None
            tk._default_root = None
            gc.collect()

    if selected:
        try:
            _LAST_PICK_DIR = str(Path(selected[0]).resolve().parent)
        except Exception:
            pass
    return selected


def _open_slot_file_dialog(slot: str, initial_dir: str = "") -> List[str]:
    return _exec_tk_dialog(False, slot, initial_dir)


def _open_template_file_dialog(initial_dir: str = "") -> str:
    res = _exec_tk_dialog(True, "", initial_dir)
    return res[0] if res else ""


def _exec_tk_folder_dialog(initial_dir: str) -> str:
    import tkinter as tk
    from tkinter import filedialog

    start_dir = _resolve_initial_dir(initial_dir)
    chosen = ""
    with _FILE_DIALOG_LOCK:
        try:
            import ctypes

            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass

        tk._support_default_root = False
        tk._default_root = None
        root: Optional[Any] = None
        try:
            root = tk.Tk()
            root.withdraw()
            root.attributes("-topmost", True)
            root.lift()
            root.focus_force()
            chosen = str(
                filedialog.askdirectory(
                    parent=root,
                    title="DocuForge — 결과물 저장 폴더 선택",
                    initialdir=start_dir,
                    mustexist=False,
                )
                or ""
            )
        finally:
            if root is not None:
                try:
                    root.update_idletasks()
                except Exception:
                    pass
                try:
                    root.destroy()
                except Exception:
                    pass
            root = None
            tk._default_root = None
            gc.collect()
    return chosen


def _open_output_folder_dialog(initial_dir: str = "") -> str:
    return _exec_tk_folder_dialog(initial_dir)


def _query_provider_models_sync(provider: str, settings: Dict[str, Any]) -> Dict[str, Any]:
    """Fetch available models for an API provider with safe fallbacks."""
    prov = (provider or "api").strip().lower()
    api_cfg = resolve_unified_api_config(settings)
    requested_prov = prov
    if prov == "api":
        if not api_cfg["ready"]:
            return {
                "provider": "api",
                "detected_provider": "",
                "provider_label": "API 키",
                "ready": False,
                "models": [],
                "message": "등록된 API 키가 없습니다. 설정에서 API 키를 입력해 주세요.",
                "error": "API 키 미등록",
            }
        prov = api_cfg["provider"]

    if prov == "gemini":
        key = api_cfg["api_key"] if api_cfg["provider"] == "gemini" else str(settings.get("gemini_api_key") or api_cfg["api_key"] or "").strip()
        if not key:
            return {
                "provider": requested_prov,
                "detected_provider": "gemini",
                "provider_label": "Google Gemini API",
                "ready": False,
                "models": [],
                "message": "Gemini API 키가 등록되지 않았습니다.",
                "error": "API 키 미등록",
            }
        fallback = [
            {"id": "gemini-2.5-pro", "name": "Gemini 2.5 Pro"},
            {"id": "gemini-2.5-flash", "name": "Gemini 2.5 Flash"},
            {"id": "gemini-2.0-flash", "name": "Gemini 2.0 Flash"},
        ]
        try:
            from google import genai

            client = genai.Client(api_key=key)
            found: List[Dict[str, str]] = []
            seen = set()
            for m in client.models.list():
                name = str(getattr(m, "name", "") or "")
                mid = name.replace("models/", "").strip()
                if not mid or not mid.startswith("gemini-") or mid in seen:
                    continue
                low = mid.lower()
                if any(bad in low for bad in ("embedding", "imagen", "veo", "tts", "aqa", "bison", "gecko")):
                    continue
                methods = getattr(m, "supported_actions", None) or getattr(m, "supported_generation_methods", None) or []
                if methods and not any("generateContent" in str(a) for a in methods):
                    continue
                disp = str(getattr(m, "display_name", "") or mid).strip()
                seen.add(mid)
                found.append({"id": mid, "name": disp})
            found.sort(key=lambda x: x["id"], reverse=True)
            return {
                "provider": requested_prov,
                "detected_provider": "gemini",
                "provider_label": "Google Gemini API",
                "ready": True,
                "models": found[:50] or fallback,
                "message": f"Google Gemini API 연결됨 ({len(found)}개 모델)",
                "error": "",
            }
        except Exception as exc:
            return {
                "provider": requested_prov,
                "detected_provider": "gemini",
                "provider_label": "Google Gemini API",
                "ready": True,
                "models": fallback,
                "message": "Google Gemini API 키 등록됨 (기본 모델 목록 표시)",
                "error": f"모델 목록 조회 실패(기본 목록 사용): {exc}",
            }

    if prov == "claude":
        key = api_cfg["api_key"] if api_cfg["provider"] == "claude" else str(settings.get("anthropic_api_key") or api_cfg["api_key"] or "").strip()
        if not key:
            return {
                "provider": requested_prov,
                "detected_provider": "claude",
                "provider_label": "Anthropic Claude API",
                "ready": False,
                "models": [],
                "message": "Claude (Anthropic) API 키가 등록되지 않았습니다.",
                "error": "API 키 미등록",
            }
        fallback = [
            {"id": "claude-sonnet-4-5-20250929", "name": "Claude Sonnet 4.5"},
            {"id": "claude-opus-4-1-20250805", "name": "Claude Opus 4.1"},
            {"id": "claude-3-7-sonnet-latest", "name": "Claude 3.7 Sonnet"},
        ]
        try:
            import httpx

            resp = httpx.get(
                "https://api.anthropic.com/v1/models",
                headers={
                    "x-api-key": key,
                    "anthropic-version": "2023-06-01",
                },
                timeout=8.0,
            )
            resp.raise_for_status()
            payload = resp.json()
            found: List[Dict[str, str]] = []
            seen = set()
            for item in payload.get("data") or []:
                mid = str(item.get("id") or "").strip()
                if not mid or mid in seen:
                    continue
                disp = str(item.get("display_name") or mid).strip()
                seen.add(mid)
                found.append({"id": mid, "name": disp})
            return {
                "provider": requested_prov,
                "detected_provider": "claude",
                "provider_label": "Anthropic Claude API",
                "ready": True,
                "models": found[:50] or fallback,
                "message": f"Anthropic Claude API 연결됨 ({len(found)}개 모델)",
                "error": "",
            }
        except Exception as exc:
            return {
                "provider": requested_prov,
                "detected_provider": "claude",
                "provider_label": "Anthropic Claude API",
                "ready": True,
                "models": fallback,
                "message": "Anthropic Claude API 키 등록됨 (기본 모델 목록 표시)",
                "error": f"모델 목록 조회 실패(기본 목록 사용): {exc}",
            }

    if prov in OPENAI_COMPAT_PROVIDERS:
        if api_cfg["provider"] == prov:
            key = api_cfg["api_key"]
            base_url = api_cfg["base_url"] or None
            label = api_cfg["label"] or "OpenAI 호환 API"
        elif prov == "openai":
            key = str(settings.get("openai_api_key") or "").strip()
            base_url = str(settings.get("openai_base_url") or "").strip() or None
            label = "OpenAI API"
        else:
            key = ""
            base_url = None
            label = prov
        if not key and not base_url:
            return {
                "provider": requested_prov,
                "detected_provider": prov,
                "provider_label": label,
                "ready": False,
                "models": [],
                "message": "API 키가 등록되지 않았습니다.",
                "error": "API 키 미등록",
            }
        fallback = [
            {"id": "gpt-4o", "name": "GPT-4o"},
            {"id": "gpt-4.1", "name": "GPT-4.1"},
            {"id": "o3-mini", "name": "o3-mini"},
        ] if not base_url else []
        try:
            from openai import OpenAI

            client = OpenAI(api_key=key or "local-key", base_url=base_url, timeout=8.0)
            found: List[Dict[str, str]] = []
            seen = set()
            for m in client.models.list():
                mid = str(getattr(m, "id", "") or "").strip()
                if not mid or mid in seen:
                    continue
                low = mid.lower()
                if any(bad in low for bad in ("embedding", "whisper", "tts", "dall-e", "moderation", "audio", "realtime")):
                    continue
                if not base_url and not any(low.startswith(p) for p in ("gpt-", "o1", "o3", "o4", "chatgpt-")):
                    continue
                seen.add(mid)
                found.append({"id": mid, "name": mid})
            found.sort(key=lambda x: x["id"], reverse=True)
            return {
                "provider": requested_prov,
                "detected_provider": prov,
                "provider_label": label,
                "ready": True,
                "models": found[:80] or fallback,
                "message": f"{label} 연결됨 ({len(found)}개 모델)",
                "error": "",
            }
        except Exception as exc:
            return {
                "provider": requested_prov,
                "detected_provider": prov,
                "provider_label": label,
                "ready": bool(fallback),
                "models": fallback,
                "message": f"{label} 모델 목록 조회 실패: {exc}",
                "error": str(exc),
            }

    raise HTTPException(status_code=400, detail=f"지원하지 않는 제공사입니다: {provider}")


def _ingest_local_paths_sync(
    job_id: str,
    sess: Dict[str, Any],
    slot: str,
    src_paths: List[Path],
) -> List[str]:
    """Copy picked files into the session upload folder and return the stored file names."""
    from app.parser import inspect_file_quick

    jdir = _get_job_dir(job_id)
    slot_dir = jdir / "uploads" / slot
    slot_dir.mkdir(parents=True, exist_ok=True)

    # Target draft slot holds at most 1 file (latest replaces previous)
    if slot == "target_draft":
        for old_f in slot_dir.glob("*"):
            old_f.unlink(missing_ok=True)
        sess["slots"]["target_draft"] = []
        src_paths = src_paths[-1:]

    added_names: List[str] = []
    for src_path in src_paths:
        resolved_src = src_path.resolve()
        safe_name = _safe_dest_name(resolved_src.name)
        dest = slot_dir / safe_name
        if not dest.exists() or resolved_src != dest.resolve():
            shutil.copy2(resolved_src, dest)
        meta = inspect_file_quick(dest)
        meta["original_path"] = str(resolved_src)
        if safe_name != resolved_src.name:
            meta["display_name"] = resolved_src.name
        sess["slots"][slot] = [x for x in sess["slots"][slot] if x["filename"] != safe_name]
        sess["slots"][slot].append(meta)
        added_names.append(safe_name)

    _recompute_routing(sess)
    _save_session_meta(job_id)
    return added_names


@app.get("/", response_class=HTMLResponse, response_model=None)
async def root_page() -> HTMLResponse:
    _cancel_pending_shutdown()
    idx_file = STATIC_DIR / "index.html"
    return HTMLResponse(idx_file.read_text(encoding="utf-8"))


@app.get("/api/health", response_model=None)
async def health_check() -> Dict[str, str]:
    return {"status": "ok", "app": "DocuForge"}


@app.post("/api/client-closed", response_model=None)
async def client_closed() -> Dict[str, str]:
    global _SHUTDOWN_TASK
    if any(s.get("status") == "running" for s in SESSIONS.values()):
        return {"status": "kept_alive_running"}
    _cancel_pending_shutdown()

    async def _delayed_shutdown() -> None:
        try:
            await asyncio.sleep(3.5)
            if any(s.get("status") == "running" for s in SESSIONS.values()):
                return
            _cleanup_temp_workspaces()
            if _UVICORN_SERVER is not None:
                _UVICORN_SERVER.should_exit = True
            else:
                os._exit(0)
        except asyncio.CancelledError:
            return

    _SHUTDOWN_TASK = asyncio.create_task(_delayed_shutdown())
    return {"status": "scheduled"}


@app.post("/api/shutdown", response_model=None)
async def shutdown_server() -> Dict[str, str]:
    _cancel_pending_shutdown()
    _cleanup_temp_workspaces()

    async def _stop_soon() -> None:
        await asyncio.sleep(0.25)
        if _UVICORN_SERVER is not None:
            _UVICORN_SERVER.should_exit = True
        else:
            os._exit(0)

    asyncio.create_task(_stop_soon())
    return {"status": "shutting_down"}


@app.get("/api/init", response_model=None)
async def get_init_state() -> Dict[str, Any]:
    _cancel_pending_shutdown()
    settings = load_settings()

    def _mask(k: str) -> str:
        return ("••••" + k[-4:]) if len(k) >= 6 else ("••••" if k else "")

    api_cfg = resolve_unified_api_config(settings)
    gem_key = str(settings.get("gemini_api_key") or "").strip()
    ant_key = str(settings.get("anthropic_api_key") or "").strip()
    oai_key = str(settings.get("openai_api_key") or "").strip()

    return {
        "settings": {
            "has_api_key": api_cfg["ready"],
            "api_key_masked": _mask(api_cfg["api_key"]),
            "api_provider": api_cfg["provider"],
            "api_provider_label": api_cfg["label"],
            "custom_server_enabled": api_cfg["custom_server_enabled"],
            "custom_base_url": api_cfg["custom_base_url"],
            "has_gemini_key": bool(gem_key),
            "gemini_key_masked": _mask(gem_key),
            "has_anthropic_key": bool(ant_key),
            "anthropic_key_masked": _mask(ant_key),
            "has_openai_key": bool(oai_key),
            "openai_key_masked": _mask(oai_key),
            "openai_base_url": settings.get("openai_base_url", ""),
            "default_author": settings.get("default_author", ""),
            "default_output_dir": settings.get("default_output_dir", str(DEFAULT_OUTPUTS_DIR)),
            "last_provider": settings.get("last_provider", "api"),
            "last_models": settings.get("last_models") or {"api": ""},
        },
        "presets": list_preset_files(),
        "history": [],
    }


@app.get("/api/presets", response_model=None)
async def get_preset_files() -> Dict[str, Any]:
    return {"presets": list_preset_files()}


@app.post("/api/settings", response_model=None)
async def update_app_settings(req: SettingsUpdateRequest) -> Dict[str, Any]:
    payload = req.model_dump(exclude_none=True)
    current = load_settings()

    # Unified single API key handling
    if "api_key" in payload:
        raw_key = str(payload["api_key"]).strip()
        if raw_key.startswith("••••"):
            del payload["api_key"]
        elif raw_key == "":
            # User explicitly cleared the API key
            payload["api_key"] = ""
            payload["api_provider"] = ""
            payload["api_provider_label"] = ""
            payload["gemini_api_key"] = ""
            payload["anthropic_api_key"] = ""
            payload["openai_api_key"] = ""
        else:
            payload["api_key"] = raw_key
            # Clear stale legacy keys so unified key is the single source of truth
            payload["gemini_api_key"] = ""
            payload["anthropic_api_key"] = ""
            payload["openai_api_key"] = ""

    # Legacy per-provider keys (if any old caller still uses them)
    for k in ("gemini_api_key", "anthropic_api_key", "openai_api_key"):
        if k in payload and str(payload[k]).startswith("••••"):
            del payload[k]

    # Recompute detected provider/label with updated custom server toggle
    effective_key = payload["api_key"] if "api_key" in payload else resolve_unified_api_config(current)["api_key"]
    effective_custom_on = bool(
        payload["custom_server_enabled"]
        if "custom_server_enabled" in payload
        else current.get("custom_server_enabled", False)
    )
    effective_custom_url = str(
        payload["custom_base_url"]
        if "custom_base_url" in payload
        else current.get("custom_base_url", "")
    ).strip()
    if "custom_base_url" in payload:
        payload["custom_base_url"] = effective_custom_url

    prov, label, _ = detect_api_provider(effective_key, effective_custom_on, effective_custom_url)
    payload["api_provider"] = prov
    payload["api_provider_label"] = label

    save_settings(payload)
    _MODEL_CACHE.clear()
    return await get_init_state()


@app.get("/api/models", response_model=None)
async def get_provider_models(provider: str = "api", refresh: int = 0) -> Dict[str, Any]:
    prov = (provider or "api").strip().lower()
    if prov not in VALID_PROVIDERS:
        raise HTTPException(status_code=400, detail=f"지원하지 않는 제공사입니다: {provider}")
    if not refresh and prov in _MODEL_CACHE:
        return _MODEL_CACHE[prov]
    settings = load_settings()
    res = await asyncio.to_thread(_query_provider_models_sync, prov, settings)
    _MODEL_CACHE[prov] = res
    return res


@app.post("/api/pick-folder", response_model=None)
async def pick_output_folder(request: Request) -> Dict[str, Any]:
    initial_dir = await _extract_optional_initial_dir(request)
    if not initial_dir:
        initial_dir = str(load_settings().get("default_output_dir") or DEFAULT_OUTPUTS_DIR)
    chosen = await _run_on_tk_thread(_open_output_folder_dialog, initial_dir)
    if not chosen:
        return {"cancelled": True, "path": ""}
    abs_dir = str(Path(chosen).resolve())
    save_settings({"default_output_dir": abs_dir})
    return {"cancelled": False, "path": abs_dir}


@app.post("/api/pick-template", response_model=None)
async def pick_template_file(request: Request) -> Dict[str, Any]:
    initial_dir = await _extract_optional_initial_dir(request)
    chosen = await _run_on_tk_thread(_open_template_file_dialog, initial_dir)
    if not chosen:
        return {"cancelled": True, "path": "", "filename": ""}
    abs_p = Path(chosen).resolve()
    if not abs_p.is_file():
        return {"cancelled": True, "path": "", "filename": ""}
    return {
        "cancelled": False,
        "path": str(abs_p),
        "filename": abs_p.name,
    }


@app.post("/api/session/new", response_model=None)
async def create_new_session() -> Dict[str, Any]:
    _cancel_pending_shutdown()
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    job_id = f"job_{ts}_{uuid.uuid4().hex[:6]}"
    # Clean previous temporary session folders so workspaces/_tmp never accumulates
    _cleanup_temp_workspaces(keep_job_id=job_id)
    jdir = _get_job_dir(job_id)
    (jdir / "uploads").mkdir(parents=True, exist_ok=True)

    settings = load_settings()
    sess: Dict[str, Any] = {
        "job_id": job_id,
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "status": "draft",
        "instructions": "",
        "author": settings.get("default_author", ""),
        "slots": {s: [] for s in VALID_SLOTS},
        "routing": None,
        "logs": [],
        "result": None,
    }
    SESSIONS[job_id] = sess
    _recompute_routing(sess)
    _save_session_meta(job_id)
    return sess


@app.get("/api/session/{job_id}", response_model=None)
async def get_session_detail(job_id: str) -> Dict[str, Any]:
    sess = _load_or_get_session(job_id)
    jdir = _get_job_dir(job_id)
    rfile = jdir / "result.json"
    if rfile.exists():
        sess["result"] = json.loads(rfile.read_text(encoding="utf-8"))
        sess["status"] = "completed"
    return sess


@app.post("/api/session/{job_id}/pick/{slot}", response_model=None)
async def pick_slot_files(
    job_id: str,
    slot: str,
    request: Request,
) -> Dict[str, Any]:
    if slot not in VALID_SLOTS:
        raise HTTPException(status_code=400, detail=f"유효하지 않은 슬롯입니다: {slot}")

    sess = _load_or_get_session(job_id)
    initial_dir = await _extract_optional_initial_dir(request)
    selected_strs = await _run_on_tk_thread(_open_slot_file_dialog, slot, initial_dir)
    sess = _load_or_get_session(job_id)

    if not selected_strs:
        return {"cancelled": True, "added_count": 0, "session": sess}

    src_paths = [Path(p) for p in selected_strs if Path(p).is_file()]
    if not src_paths:
        return {"cancelled": True, "added_count": 0, "session": sess}

    added_names = await asyncio.to_thread(_ingest_local_paths_sync, job_id, sess, slot, src_paths)
    return {"cancelled": False, "added_count": len(added_names), "added_filenames": added_names, "session": sess}


@app.post("/api/session/{job_id}/attach-paths/{slot}", response_model=None)
async def attach_slot_paths(
    job_id: str,
    slot: str,
    req: AttachPathsRequest,
) -> Dict[str, Any]:
    global _LAST_PICK_DIR
    if slot not in VALID_SLOTS:
        raise HTTPException(status_code=400, detail=f"유효하지 않은 슬롯입니다: {slot}")

    sess = _load_or_get_session(job_id)
    cleaned_paths = [
        p.strip().strip('"').strip("'")
        for p in (req.paths or [])
        if isinstance(p, str) and p.strip().strip('"').strip("'")
    ]
    if not cleaned_paths:
        raise HTTPException(status_code=400, detail="첨부할 파일 경로를 최소 1개 이상 입력해 주세요.")

    resolved_paths: List[Path] = []
    for raw_p in cleaned_paths:
        p = Path(raw_p)
        if not p.exists():
            raise HTTPException(status_code=400, detail=f"파일이 존재하지 않습니다: {raw_p}")
        if not p.is_file():
            raise HTTPException(status_code=400, detail=f"일반 파일이 아닙니다 (폴더는 첨부할 수 없습니다): {raw_p}")
        resolved_paths.append(p.resolve())

    _LAST_PICK_DIR = str(resolved_paths[0].parent)
    added_names = await asyncio.to_thread(_ingest_local_paths_sync, job_id, sess, slot, resolved_paths)
    return {"cancelled": False, "added_count": len(added_names), "added_filenames": added_names, "session": sess}


@app.post("/api/session/{job_id}/upload/{slot}", response_model=None)
async def upload_slot_files(
    job_id: str,
    slot: str,
    files: List[UploadFile] = File(...),
) -> Dict[str, Any]:
    if slot not in VALID_SLOTS:
        raise HTTPException(status_code=400, detail=f"Invalid slot: {slot}")

    from app.parser import inspect_file_quick

    sess = _load_or_get_session(job_id)
    jdir = _get_job_dir(job_id)
    slot_dir = jdir / "uploads" / slot
    slot_dir.mkdir(parents=True, exist_ok=True)

    # Target draft slot holds at most 1 file (latest replaces previous)
    if slot == "target_draft":
        for old_f in slot_dir.glob("*"):
            old_f.unlink(missing_ok=True)
        sess["slots"]["target_draft"] = []

    for uf in files:
        if not uf.filename:
            continue
        safe_name = _safe_dest_name(Path(uf.filename).name)
        dest = slot_dir / safe_name
        dest.write_bytes(await uf.read())
        meta = await asyncio.to_thread(inspect_file_quick, dest)
        # Replace if same filename already uploaded in slot
        sess["slots"][slot] = [x for x in sess["slots"][slot] if x["filename"] != safe_name]
        sess["slots"][slot].append(meta)

    _recompute_routing(sess)
    _save_session_meta(job_id)
    return sess


@app.delete("/api/session/{job_id}/file/{slot}/{filename}", response_model=None)
async def remove_slot_file(job_id: str, slot: str, filename: str) -> Dict[str, Any]:
    if slot not in VALID_SLOTS:
        raise HTTPException(status_code=400, detail="Invalid slot")
    sess = _load_or_get_session(job_id)
    jdir = _get_job_dir(job_id)
    fpath = jdir / "uploads" / slot / Path(filename).name
    if fpath.exists():
        fpath.unlink(missing_ok=True)
    sess["slots"][slot] = [x for x in sess["slots"][slot] if x["filename"] != filename]
    _recompute_routing(sess)
    _save_session_meta(job_id)
    return sess


@app.post("/api/session/{job_id}/analyze", response_model=None)
async def analyze_session(job_id: str, req: AnalyzeRequest) -> Dict[str, Any]:
    sess = _load_or_get_session(job_id)
    sess["instructions"] = req.instructions
    if req.preset_enabled is not None:
        sess["preset_enabled"] = bool(req.preset_enabled)
    if req.preset_filename is not None:
        sess["preset_filename"] = str(req.preset_filename)
    _recompute_routing(sess)
    _save_session_meta(job_id)
    return {"routing": sess["routing"]}


@app.post("/api/session/{job_id}/generate", response_model=None)
async def trigger_generation(job_id: str, req: GenerateRequest) -> Dict[str, Any]:
    from app.orchestrator import run_generation_job

    _cancel_pending_shutdown()
    sess = _load_or_get_session(job_id)
    sess["instructions"] = req.instructions
    sess["author"] = req.author
    if req.preset_enabled is not None:
        sess["preset_enabled"] = bool(req.preset_enabled)
    if req.preset_filename is not None:
        sess["preset_filename"] = str(req.preset_filename)
    routing = _recompute_routing(sess)

    if routing["mode_code"] == "idle":
        raise HTTPException(status_code=400, detail="최소 1개 이상의 원천 데이터 또는 선례/개정 원본 파일을 선택해 주세요.")

    settings = load_settings()
    provider = (req.provider or "api").strip().lower()
    if provider not in VALID_PROVIDERS:
        raise HTTPException(status_code=400, detail=f"지원하지 않는 AI 제공사입니다: {req.provider}")

    detail_level = (req.detail_level or "balanced").strip().lower()
    if detail_level not in VALID_DETAIL_LEVELS:
        raise HTTPException(
            status_code=400,
            detail=f"지원하지 않는 작성 상세도입니다: {req.detail_level} (허용값: concise, balanced, detailed)",
        )

    if provider == "api":
        api_cfg = resolve_unified_api_config(settings)
        if not api_cfg["ready"]:
            raise HTTPException(
                status_code=400,
                detail="등록된 API 키가 없습니다. 우측 상단 [설정]에서 API 키를 입력해 주세요.",
            )
    elif provider == "gemini":
        api_cfg = resolve_unified_api_config(settings)
        if not (api_cfg["provider"] == "gemini" and api_cfg["api_key"]) and not str(settings.get("gemini_api_key") or "").strip():
            raise HTTPException(status_code=400, detail="Gemini API 키가 등록되지 않았습니다. 우측 상단 [설정]에서 API 키를 등록해 주세요.")
    elif provider == "claude":
        api_cfg = resolve_unified_api_config(settings)
        if not (api_cfg["provider"] == "claude" and api_cfg["api_key"]) and not str(settings.get("anthropic_api_key") or "").strip():
            raise HTTPException(status_code=400, detail="Claude (Anthropic) API 키가 등록되지 않았습니다. 우측 상단 [설정]에서 API 키를 등록해 주세요.")
    elif provider in OPENAI_COMPAT_PROVIDERS:
        api_cfg = resolve_unified_api_config(settings)
        has_matching_unified = api_cfg["provider"] == provider and api_cfg["ready"]
        has_legacy_openai = provider == "openai" and bool(str(settings.get("openai_api_key") or "").strip())
        if not has_matching_unified and not has_legacy_openai:
            raise HTTPException(status_code=400, detail=f"{provider} API 키가 등록되지 않았습니다. 우측 상단 [설정]에서 API 키를 등록해 주세요.")

    # Persist user's chosen provider, model, and output directory for convenience
    save_updates: Dict[str, Any] = {"last_provider": provider}
    if req.model and req.model.strip():
        save_updates["last_models"] = {provider: req.model.strip()}
    if req.output_dir and req.output_dir.strip():
        save_updates["default_output_dir"] = req.output_dir.strip()
    save_settings(save_updates)

    jdir = _get_job_dir(job_id)
    # Remove stale result.json if re-running
    (jdir / "result.json").unlink(missing_ok=True)
    sess["logs"] = []
    sess["result"] = None
    sess["error"] = None
    sess["status"] = "running"
    _save_session_meta(job_id)

    asyncio.create_task(
        run_generation_job(
            job_dir=jdir,
            job_state=sess,
            slot_files_meta=sess["slots"],
            routing=routing,
            instructions=req.instructions,
            prev_eff_date=req.prev_eff_date,
            author=req.author,
            output_format=req.output_format,
            provider=provider,
            model=req.model.strip(),
            output_dir=req.output_dir.strip() or str(settings.get("default_output_dir") or DEFAULT_OUTPUTS_DIR),
            output_filename=req.output_filename.strip(),
            detail_level=detail_level,
            include_figures=bool(req.include_figures),
        )
    )
    return {"status": "started", "job_id": job_id}


@app.get("/api/session/{job_id}/status", response_model=None)
async def poll_job_status(job_id: str) -> Dict[str, Any]:
    sess = _load_or_get_session(job_id)
    jdir = _get_job_dir(job_id)
    rfile = jdir / "result.json"
    if rfile.exists() and sess.get("status") != "running":
        try:
            rdata = json.loads(rfile.read_text(encoding="utf-8"))
            if sess.get("status") != "completed":
                sess["status"] = "completed"
                sess["result"] = rdata
                _save_session_meta(job_id)
        except Exception:
            pass
    elif sess.get("status") in ("completed", "failed"):
        _save_session_meta(job_id)

    return {
        "job_id": job_id,
        "status": sess.get("status"),
        "logs": sess.get("logs", []),
        "result": sess.get("result"),
        "error": sess.get("error"),
    }


@app.post("/api/session/{job_id}/refine", response_model=None)
async def trigger_quick_refine(job_id: str, req: RefineRequest) -> Dict[str, Any]:
    from app.orchestrator import run_quick_refine_job

    sess = _load_or_get_session(job_id)
    jdir = _get_job_dir(job_id)
    rfile = jdir / "result.json"
    if rfile.exists() and not sess.get("result"):
        try:
            sess["result"] = json.loads(rfile.read_text(encoding="utf-8"))
        except Exception:
            pass
    rfile.unlink(missing_ok=True)
    sess["logs"] = []
    sess["status"] = "running"
    sess["error"] = None
    _save_session_meta(job_id)

    asyncio.create_task(
        run_quick_refine_job(
            job_dir=jdir,
            job_state=sess,
            refine_instruction=req.refine_instruction,
        )
    )
    return {"status": "started", "job_id": job_id}


@app.get("/api/session/{job_id}/download", response_model=None)
async def download_output_file(job_id: str) -> FileResponse:
    sess = _load_or_get_session(job_id)
    res = sess.get("result") or {}
    out_path = res.get("output_path")
    if not out_path or not Path(out_path).exists():
        jdir = _get_job_dir(job_id)
        rfile = jdir / "result.json"
        if rfile.exists():
            res = json.loads(rfile.read_text(encoding="utf-8"))
            out_path = res.get("output_path")
    if not out_path or not Path(out_path).exists():
        raise HTTPException(status_code=404, detail="생성된 결과 파일을 찾을 수 없습니다.")
    p = Path(out_path)
    return FileResponse(path=str(p), filename=p.name, media_type="application/octet-stream")


@app.post("/api/session/{job_id}/open-file", response_model=None)
async def open_output_in_office(job_id: str) -> Dict[str, str]:
    sess = _load_or_get_session(job_id)
    jdir = _get_job_dir(job_id)
    rfile = jdir / "result.json"
    res = json.loads(rfile.read_text(encoding="utf-8")) if rfile.exists() else (sess.get("result") or {})
    out_path = res.get("output_path")
    if not out_path or not Path(out_path).exists():
        raise HTTPException(status_code=404, detail="결과 파일이 존재하지 않습니다.")
    os.startfile(out_path)
    return {"opened": out_path}


@app.post("/api/session/{job_id}/open-folder", response_model=None)
async def open_output_folder(job_id: str) -> Dict[str, str]:
    sess = _load_or_get_session(job_id)
    jdir = _get_job_dir(job_id)
    rfile = jdir / "result.json"
    res = json.loads(rfile.read_text(encoding="utf-8")) if rfile.exists() else (sess.get("result") or {})
    out_path = res.get("output_path")
    if out_path and Path(out_path).exists():
        resolved = Path(out_path).resolve()
        # Pass raw cmdline string with quotes around the path ONLY; passing a list quotes
        # "/select,..." as one token, which breaks explorer.exe when paths contain spaces or commas
        # (causing Explorer to fall back to the default Documents folder).
        subprocess.Popen(f'explorer.exe /select,"{resolved}"')
        return {"opened": str(resolved)}
    target_dir = (jdir / "outputs") if (jdir / "outputs").exists() else jdir
    os.startfile(str(target_dir.resolve()))
    return {"opened": str(target_dir.resolve())}
