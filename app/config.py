import json
import os
from pathlib import Path
from typing import Any, Dict, List, Optional

PROJECT_ROOT = Path(__file__).resolve().parent.parent
APP_DIR = PROJECT_ROOT / "app"
STATIC_DIR = APP_DIR / "static"
PRESETS_DIR = PROJECT_ROOT / "presets"
WORKSPACES_DIR = PROJECT_ROOT / "workspaces"
TEMP_WORKSPACES_DIR = WORKSPACES_DIR / "_tmp"
DEFAULT_OUTPUTS_DIR = PROJECT_ROOT / "outputs"
SETTINGS_FILE = WORKSPACES_DIR / "_settings.json"

DEFAULT_DOC_PROFILE: Dict[str, Any] = {
    "id": "default_standard",
    "name": "기본 표준 기술 보고서 (선례 미첨부 시 적용)",
    "template_file": "gc_standard_report.docx",
    "header_label": "보고서 (REPORT)",
    "tone_rules": (
        "명확하고 객관적인 기술·품질 문서 문체('~실시하였다', '~확인하였다')를 사용하며, "
        "모든 조건·수치·판정 결과는 원천 데이터에 엄격히 근거하여 작성한다. "
        "원천 데이터에서 확인되지 않는 항목은 절대 추측하지 않고 [확인 필요: 사유] 형식으로 표기한다."
    ),
    "default_sections": [
        "1. 목적 (PURPOSE)",
        "2. 적용범위 (SCOPE)",
        "3. 실시요약 (EXECUTION SUMMARY)",
        "4. 결과 (RESULTS)",
        "5. 결과 요약 (SUMMARY)",
        "6. 결론 (CONCLUSION)",
        "7. 관련 문서 및 첨부 (REFERENCES & ATTACHMENTS)",
    ],
    "include_revision_history": True,
}

WORKSPACES_DIR.mkdir(parents=True, exist_ok=True)
TEMP_WORKSPACES_DIR.mkdir(parents=True, exist_ok=True)
DEFAULT_OUTPUTS_DIR.mkdir(parents=True, exist_ok=True)
PRESETS_DIR.mkdir(parents=True, exist_ok=True)

DEFAULT_SETTINGS: Dict[str, Any] = {
    "api_key": "",
    "api_provider": "",
    "api_provider_label": "",
    "custom_server_enabled": False,
    "custom_base_url": "",
    "gemini_api_key": os.environ.get("GEMINI_API_KEY", ""),
    "gemini_model": "gemini-2.5-pro",
    "anthropic_api_key": os.environ.get("ANTHROPIC_API_KEY", ""),
    "openai_api_key": os.environ.get("OPENAI_API_KEY", ""),
    "openai_base_url": "",
    "openai_model": "gpt-4o",
    "default_author": "",
    "default_output_dir": str(DEFAULT_OUTPUTS_DIR),
    "last_provider": "api",
    "last_models": {
        "api": "",
        "gemini": "",
        "claude": "",
        "openai": "",
    },
}

OPENAI_COMPAT_PROVIDERS = ("openai", "openrouter", "groq", "xai", "perplexity", "custom")
DIRECT_API_PROVIDERS = ("api", "gemini", "claude", *OPENAI_COMPAT_PROVIDERS)
VALID_PROVIDERS = DIRECT_API_PROVIDERS

# ---------------- Large source (①/④) parsing & Map-Reduce safety limits ----------------
SOURCE_MAX_CHARS = 1_200_000      # per-file hard cap for source_data / reference prompt text
EXEMPLAR_MAX_CHARS = 180_000      # per-file cap for exemplar / target_draft (kept verbatim, never map-reduced)
MAP_CHUNK_CHAR_LIMIT = 36_000     # target chunk size for map stage
MAP_MAX_CHUNKS = 30               # hard ceiling of map chunks per job (cost/time guard)
MAP_MAX_CONCURRENCY = 2           # TPM-friendly parallelism
MAP_STAGGER_SECONDS = 0.5         # stagger between chunk starts
MAP_RETRY_DELAYS = (4.0, 12.0, 30.0)
LOW_TEXT_PAGE_CHARS = 30          # page with fewer chars is treated as scanned / image-only

# Source-slot file extensions (① / ④)
EMAIL_EXTS = (".msg", ".eml")
HTML_EXTS = (".html", ".htm")
PLAIN_TEXT_EXTS = (".txt", ".csv", ".md", ".json", ".xml")

VALID_DETAIL_LEVELS = ("concise", "balanced", "detailed")
DETAIL_LEVEL_LABELS: Dict[str, str] = {
    "concise": "간결하게",
    "balanced": "균형",
    "detailed": "자세하게",
}


def detect_api_provider(
    api_key: str,
    custom_server_enabled: bool = False,
    custom_base_url: str = "",
) -> tuple[str, str, str]:
    """
    Auto-detect provider from ANY API key prefix (or custom server toggle).
    Returns: `(provider_id, display_label, base_url)`
    """
    url = str(custom_base_url or "").strip()
    if custom_server_enabled and url:
        return ("custom", "사내 / 커스텀 API", url)

    k = str(api_key or "").strip()
    if not k:
        return ("", "", "")
    if k.startswith("AIza") or k.startswith("AQ."):
        return ("gemini", "Google Gemini API", "")
    if k.startswith("sk-ant-"):
        return ("claude", "Anthropic Claude API", "")
    if k.startswith("sk-or-"):
        return ("openrouter", "OpenRouter API", "https://openrouter.ai/api/v1")
    if k.startswith("gsk_"):
        return ("groq", "Groq API", "https://api.groq.com/openai/v1")
    if k.startswith("xai-"):
        return ("xai", "xAI (Grok) API", "https://api.x.ai/v1")
    if k.startswith("pplx-"):
        return ("perplexity", "Perplexity API", "https://api.perplexity.ai")
    if k.startswith("sk-"):
        return ("openai", "OpenAI API", "")
    return ("openai", "OpenAI 호환 API", "")


def resolve_unified_api_config(settings: Dict[str, Any]) -> Dict[str, Any]:
    """Return normalized `{api_key, provider, label, base_url, custom_server_enabled, custom_base_url, ready}`."""
    custom_on = bool(settings.get("custom_server_enabled", False))
    custom_url = str(settings.get("custom_base_url") or settings.get("openai_base_url") or "").strip()
    key = str(settings.get("api_key") or "").strip()
    if not key:
        # Legacy migration fallback
        for legacy_k in ("gemini_api_key", "anthropic_api_key", "openai_api_key"):
            cand = str(settings.get(legacy_k) or "").strip()
            if cand:
                key = cand
                break
    prov, label, base_url = detect_api_provider(key, custom_on, custom_url)
    ready = bool(key) or (custom_on and bool(custom_url))
    return {
        "api_key": key,
        "provider": prov,
        "label": label or ("사내 / 커스텀 API" if custom_on and custom_url else "API 키"),
        "base_url": base_url,
        "custom_server_enabled": custom_on,
        "custom_base_url": custom_url,
        "ready": ready,
    }


def load_settings() -> Dict[str, Any]:
    data = dict(DEFAULT_SETTINGS)
    data["last_models"] = dict(DEFAULT_SETTINGS["last_models"])
    if SETTINGS_FILE.exists():
        try:
            saved = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
            if isinstance(saved, dict):
                for k in DEFAULT_SETTINGS:
                    if k == "last_models":
                        continue
                    if k in saved and saved[k] is not None:
                        data[k] = saved[k]
                lm = saved.get("last_models")
                if isinstance(lm, dict):
                    merged_lm = dict(DEFAULT_SETTINGS["last_models"])
                    for pk, pv in lm.items():
                        pk_str = str(pk).strip().lower()
                        if pk_str in VALID_PROVIDERS:
                            merged_lm[pk_str] = str(pv or "").strip()
                    data["last_models"] = merged_lm
        except Exception:
            pass

    last_prov = str(data.get("last_provider") or "").strip().lower()
    data["last_provider"] = last_prov if last_prov in VALID_PROVIDERS else "api"

    if not str(data.get("default_output_dir") or "").strip():
        data["default_output_dir"] = str(DEFAULT_OUTPUTS_DIR)
    # Fallback to env vars if empty
    if not data.get("gemini_api_key") and os.environ.get("GEMINI_API_KEY"):
        data["gemini_api_key"] = os.environ["GEMINI_API_KEY"]
    if not data.get("anthropic_api_key") and os.environ.get("ANTHROPIC_API_KEY"):
        data["anthropic_api_key"] = os.environ["ANTHROPIC_API_KEY"]
    if not data.get("openai_api_key") and os.environ.get("OPENAI_API_KEY"):
        data["openai_api_key"] = os.environ["OPENAI_API_KEY"]
    return data


def save_settings(updates: Dict[str, Any]) -> Dict[str, Any]:
    current = load_settings()
    for k, v in updates.items():
        if k == "last_models" and isinstance(v, dict):
            merged = dict(current.get("last_models") or DEFAULT_SETTINGS["last_models"])
            for pk, pv in v.items():
                pk_str = str(pk).strip().lower()
                if pk_str in VALID_PROVIDERS and pv is not None:
                    merged[pk_str] = str(pv).strip()
            current["last_models"] = merged
        elif k in DEFAULT_SETTINGS and v is not None:
            current[k] = v

    last_prov = str(current.get("last_provider") or "").strip().lower()
    current["last_provider"] = last_prov if last_prov in VALID_PROVIDERS else "api"

    SETTINGS_FILE.write_text(json.dumps(current, ensure_ascii=False, indent=2), encoding="utf-8")
    return current


def list_preset_files() -> List[str]:
    """Return sorted .docx filenames inside PRESETS_DIR (excluding MS Word temp lock files)."""
    PRESETS_DIR.mkdir(parents=True, exist_ok=True)
    files = [
        p.name
        for p in PRESETS_DIR.iterdir()
        if p.is_file() and p.suffix.lower() == ".docx" and not p.name.startswith("~$")
    ]
    return sorted(files, key=lambda n: n.lower())


def resolve_preset_path(filename: str) -> Optional[Path]:
    """Safely resolve a preset .docx filename within PRESETS_DIR (blocks path traversal)."""
    clean = str(filename or "").strip()
    if not clean or Path(clean).name != clean or not clean.lower().endswith(".docx") or clean.startswith("~$"):
        return None
    candidate = PRESETS_DIR / clean
    return candidate if candidate.is_file() else None
