"""
Lightweight parsers for extra source-data (① / ④) formats:
  - Outlook mail: .msg (extract-msg) / .eml (stdlib email)
  - Web pages:    .html / .htm (beautifulsoup4 + markdownify, stdlib fallback)
  - Plain text:   .txt / .csv / .md / .json / .xml (UTF-8 / CP949 auto-detect)

All optional third-party imports are lazy so the app still boots when a package is missing.
"""
from __future__ import annotations

import email
import hashlib
import re
from email import policy
from email.header import decode_header, make_header
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

_KO_CHARSET_ALIASES = {
    "ks_c_5601-1987": "cp949",
    "ks_c_5601-1989": "cp949",
    "ks_c_5601": "cp949",
    "ksc5601": "cp949",
    "euc-kr": "cp949",
    "euc_kr": "cp949",
    "x-windows-949": "cp949",
    "windows-949": "cp949",
}


# ----------------------------------------------------------------------------- text helpers
def _norm_charset(charset: Optional[str]) -> str:
    cs = (charset or "utf-8").strip().strip('"').lower()
    return _KO_CHARSET_ALIASES.get(cs, cs)


def decode_bytes(raw: bytes, charset: Optional[str] = None) -> str:
    """Decode bytes trying declared charset -> UTF-8 -> CP949 -> UTF-8(replace)."""
    if raw is None:
        return ""
    tried: List[str] = []
    for enc in (_norm_charset(charset) if charset else None, "utf-8-sig", "cp949"):
        if not enc or enc in tried:
            continue
        tried.append(enc)
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", errors="replace")


def read_text_auto(path: Path) -> str:
    return decode_bytes(path.read_bytes())


def looks_binary(path: Path, sample_size: int = 4096) -> bool:
    try:
        with open(path, "rb") as fh:
            sample = fh.read(sample_size)
    except OSError:
        return True
    return b"\x00" in sample


def _collapse_blank_lines(text: str) -> str:
    lines = [ln.rstrip() for ln in (text or "").splitlines()]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


# ----------------------------------------------------------------------------- HTML -> Markdown
class _StdlibHtmlText(HTMLParser):
    """Minimal stdlib fallback: keeps table rows as `a | b | c` lines."""

    _BLOCK_TAGS = {"p", "div", "br", "li", "h1", "h2", "h3", "h4", "h5", "h6", "tr", "table", "section"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: List[str] = []
        self._skip = 0

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        if tag in ("script", "style", "head", "noscript"):
            self._skip += 1
        elif tag in ("td", "th"):
            self.parts.append(" | ")
        elif tag in self._BLOCK_TAGS:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style", "head", "noscript"):
            self._skip = max(0, self._skip - 1)
        elif tag in self._BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self.parts.append(data)


def _html_to_text_stdlib(html_text: str) -> str:
    parser = _StdlibHtmlText()
    try:
        parser.feed(html_text or "")
        parser.close()
    except Exception:
        return re.sub(r"<[^>]+>", " ", html_text or "")
    text = "".join(parser.parts)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\|\s*", "\n| ", text)
    return text


def count_cid_images(html_text: str) -> int:
    return len(re.findall(r"""src\s*=\s*["']?\s*cid:""", html_text or "", flags=re.IGNORECASE))


def html_to_markdown(html_text: str) -> str:
    """HTML -> Markdown (tables preserved). bs4/markdownify optional with stdlib fallback."""
    if not (html_text or "").strip():
        return ""
    try:
        from bs4 import BeautifulSoup  # type: ignore

        soup = BeautifulSoup(html_text, "html.parser")
        for tag in soup(["script", "style", "head", "noscript", "meta", "link"]):
            tag.decompose()
        for img in soup.find_all("img"):
            img.decompose()
        try:
            from markdownify import markdownify as _md  # type: ignore

            out = _md(str(soup), heading_style="ATX", bullets="-")
        except Exception:
            out = soup.get_text("\n")
    except Exception:
        out = _html_to_text_stdlib(html_text)
    # Drop excessive whitespace-only table padding and blank lines
    out = re.sub(r"[ \t]{3,}", "  ", out or "")
    return _collapse_blank_lines(out)


def parse_html_file(path: Path) -> str:
    return html_to_markdown(read_text_auto(path))


# ----------------------------------------------------------------------------- Email thread cleanup
_THREAD_MARKER_RE = re.compile(
    r"^\s*>*\s*(?:"
    r"-{2,}\s*(?:Original Message|Forwarded message|원본 메시지|전달된 메시지)\s*-{2,}"
    r"|On\s.{4,200}\swrote:"
    r")\s*$",
    re.IGNORECASE,
)
_FROM_LINE_RE = re.compile(r"^\s*>*\s*(?:From|보낸\s*사람)\s*:\s*\S", re.IGNORECASE)
_DATE_LINE_RE = re.compile(r"^\s*>*\s*(?:Sent|Date|보낸\s*날짜|날짜)\s*:\s*\S", re.IGNORECASE)

_DISCLAIMER_MARKERS = (
    "confidential", "intended", "recipient", "privileged", "disclos", "received this",
    "본 메일", "이 메일", "본 전자우편", "수신인", "수신자", "무단", "법적", "기밀", "비밀정보",
    "잘못 전송", "삭제하여", "삭제해", "배포", "복사",
)


def _split_thread_blocks(body: str) -> List[str]:
    """Split an email body into [latest message, quoted message 1, quoted message 2, ...]."""
    lines = (body or "").splitlines()
    cut_points: List[int] = []
    for i, ln in enumerate(lines):
        if _THREAD_MARKER_RE.match(ln):
            cut_points.append(i)
            continue
        if _FROM_LINE_RE.match(ln):
            window = lines[i + 1 : i + 4]
            if any(_DATE_LINE_RE.match(w) for w in window):
                cut_points.append(i)
    if not cut_points:
        return [body or ""]
    bounds = [0] + [c for c in sorted(set(cut_points)) if c > 0] + [len(lines)]
    return ["\n".join(lines[a:b]) for a, b in zip(bounds, bounds[1:])]


def _strip_quote_prefix(block: str) -> str:
    return "\n".join(re.sub(r"^\s*(?:>\s?)+", "", ln) for ln in (block or "").splitlines())


def _is_disclaimer_paragraph(par: str) -> bool:
    txt = (par or "").strip()
    if len(txt) < 60 or "|" in txt:
        return False
    low = txt.lower()
    hits = sum(1 for m in _DISCLAIMER_MARKERS if m in low)
    return hits >= 2


def _remove_disclaimers(block: str) -> str:
    paragraphs = re.split(r"\n\s*\n", block or "")
    kept = [p for p in paragraphs if not _is_disclaimer_paragraph(p)]
    return "\n\n".join(kept)


def _block_signature(block: str) -> str:
    norm = re.sub(r"\s+", " ", block or "").strip().lower()
    return hashlib.sha1(norm.encode("utf-8", errors="ignore")).hexdigest() if norm else ""


def clean_email_thread(body: str) -> Tuple[List[str], int]:
    """
    Return (cleaned_blocks, removed_duplicate_count).
    - Splits Outlook/Gmail reply chains by quote markers (not by arbitrary paragraphs).
    - Drops exact-duplicate quoted messages and repeated legal disclaimers.
    """
    blocks = _split_thread_blocks(body)
    seen: set[str] = set()
    cleaned: List[str] = []
    removed = 0
    for blk in blocks:
        txt = _collapse_blank_lines(_remove_disclaimers(_strip_quote_prefix(blk)))
        if not txt:
            continue
        sig = _block_signature(txt)
        if sig and sig in seen:
            removed += 1
            continue
        if sig:
            seen.add(sig)
        cleaned.append(txt)
    return cleaned, removed


# ----------------------------------------------------------------------------- Email readers
def _safe_header(value: Any) -> str:
    if value is None:
        return ""
    try:
        return str(value).strip()
    except Exception:
        try:
            return str(make_header(decode_header(str(value)))).strip()
        except Exception:
            return ""


def _read_eml(path: Path) -> Dict[str, Any]:
    msg = email.message_from_bytes(path.read_bytes(), policy=policy.default)
    plain_parts: List[str] = []
    html_parts: List[str] = []
    attachments: List[str] = []
    inline_images = 0

    for part in msg.walk():
        if part.is_multipart():
            continue
        ctype = (part.get_content_type() or "").lower()
        disp = part.get_content_disposition()
        try:
            fname = part.get_filename()
        except Exception:
            fname = None
        is_text_body = ctype in ("text/plain", "text/html") and disp != "attachment" and not fname

        if is_text_body:
            payload = part.get_payload(decode=True) or b""
            text = decode_bytes(payload, part.get_content_charset())
            (plain_parts if ctype == "text/plain" else html_parts).append(text)
            continue
        if ctype.startswith("image/") and disp != "attachment" and (part.get("Content-ID") or disp == "inline"):
            inline_images += 1
            continue
        attachments.append(_safe_header(fname) or f"첨부({ctype or 'unknown'})")

    return {
        "subject": _safe_header(msg.get("Subject")),
        "from": _safe_header(msg.get("From")),
        "to": _safe_header(msg.get("To")),
        "cc": _safe_header(msg.get("Cc")),
        "date": _safe_header(msg.get("Date")),
        "plain": "\n\n".join(p for p in plain_parts if p.strip()),
        "html": "\n".join(h for h in html_parts if h.strip()),
        "attachments": attachments,
        "inline_images": inline_images,
    }


def _read_msg(path: Path) -> Dict[str, Any]:
    try:
        import extract_msg  # type: ignore
    except ImportError as exc:
        raise RuntimeError(
            "Outlook .msg 파일을 읽으려면 'extract-msg' 패키지가 필요합니다. "
            "(.venv에서 `pip install extract-msg` 실행 후 다시 시도해 주세요)"
        ) from exc

    msg = extract_msg.openMsg(str(path))
    try:
        html_raw = getattr(msg, "htmlBody", None)
        if isinstance(html_raw, bytes):
            html_text = decode_bytes(html_raw)
        else:
            html_text = str(html_raw or "")
        referenced_cids = {
            c.lower() for c in re.findall(r"""cid:([^"'\s>]+)""", html_text, flags=re.IGNORECASE)
        }

        attachments: List[str] = []
        inline_images = 0
        for att in list(getattr(msg, "attachments", None) or []):
            name = ""
            for attr in ("longFilename", "shortFilename", "name"):
                try:
                    val = getattr(att, attr, None)
                except Exception:
                    val = None
                if val:
                    name = str(val).strip()
                    break
            try:
                cid = str(getattr(att, "cid", None) or getattr(att, "contentId", None) or "").strip().lower()
            except Exception:
                cid = ""
            try:
                hidden = bool(getattr(att, "hidden", False))
            except Exception:
                hidden = False
            is_image = bool(re.search(r"\.(png|jpe?g|gif|bmp|tiff?)$", name, flags=re.IGNORECASE))
            if (cid and cid in referenced_cids) or (hidden and is_image):
                inline_images += 1
                continue
            attachments.append(name or "첨부(이름 없음)")

        date_val = getattr(msg, "date", None)
        return {
            "subject": _safe_header(getattr(msg, "subject", "")),
            "from": _safe_header(getattr(msg, "sender", "")),
            "to": _safe_header(getattr(msg, "to", "")),
            "cc": _safe_header(getattr(msg, "cc", "")),
            "date": _safe_header(date_val) if date_val else "",
            "plain": str(getattr(msg, "body", "") or ""),
            "html": html_text,
            "attachments": attachments,
            "inline_images": inline_images,
        }
    finally:
        # Always release the OLE file handle (prevents Windows WinError 32 on temp cleanup)
        try:
            msg.close()
        except Exception:
            pass


def read_email_raw(path: Path) -> Dict[str, Any]:
    ext = path.suffix.lower()
    if ext == ".eml":
        return _read_eml(path)
    if ext == ".msg":
        return _read_msg(path)
    raise ValueError(f"지원하지 않는 메일 형식입니다: {ext}")


def parse_email_file(path: Path) -> Dict[str, Any]:
    """
    Parse .msg/.eml into a clean, LLM-friendly text block.
    Returns dict: full_text, subject, date, from, attachments, inline_images, removed_duplicates.
    """
    raw = read_email_raw(path)
    html_text = raw.get("html") or ""
    plain_text = raw.get("plain") or ""
    inline_images = int(raw.get("inline_images") or 0) or count_cid_images(html_text)

    # Prefer HTML when it carries tables (plain-text alternative collapses Excel-pasted tables)
    use_html = bool(html_text.strip()) and ("<table" in html_text.lower() or not plain_text.strip())
    body = html_to_markdown(html_text) if use_html else plain_text
    blocks, removed = clean_email_thread(body)

    attachments: List[str] = list(raw.get("attachments") or [])
    meta_lines = [
        "[Email Metadata]",
        f"- Date: {raw.get('date') or '-'}",
        f"- From: {raw.get('from') or '-'}",
        f"- To: {raw.get('to') or '-'}",
    ]
    if raw.get("cc"):
        meta_lines.append(f"- Cc: {raw.get('cc')}")
    meta_lines.append(f"- Subject: {raw.get('subject') or '-'}")
    if attachments:
        meta_lines.append(
            f"- Attachments ({len(attachments)}건 — 본문 내용은 자동 분석되지 않음): " + ", ".join(attachments[:30])
        )
    if inline_images:
        meta_lines.append(f"- Inline Images: {inline_images}개 (본문 캡처 이미지는 분석되지 않음 — 원본 메일 확인 필요)")
    if removed:
        meta_lines.append(f"- 정리 내역: 중복 인용 메시지 {removed}건 제거")

    body_parts: List[str] = []
    for idx, blk in enumerate(blocks):
        title = "[최신 메시지]" if idx == 0 else f"[이전 메시지 {idx} (인용)]"
        body_parts.append(f"{title}\n{blk}")

    full_text = "\n".join(meta_lines) + "\n\n" + ("\n\n".join(body_parts) if body_parts else "[본문 없음]")
    return {
        "full_text": full_text,
        "subject": raw.get("subject") or "",
        "date": raw.get("date") or "",
        "from": raw.get("from") or "",
        "attachments": attachments,
        "inline_images": inline_images,
        "removed_duplicates": removed,
    }
