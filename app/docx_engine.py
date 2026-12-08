from __future__ import annotations

import re
import shutil
import tempfile
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Set, Tuple

from app.config import PRESETS_DIR, list_preset_files
from app.ooxml_validator import _CT_SETTINGS_ORDER, _RPR_IDX, _SECTPR_IDX, validate_docx_ooxml
from app.style_builder import (
    DesignTokens,
    build_canonical_numbering_xml,
    build_canonical_styles_xml,
    extract_design_tokens,
    strip_leading_heading_number,
)

if TYPE_CHECKING:
    from lxml import etree

W_URI = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
R_URI = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
REL_URI = "http://schemas.openxmlformats.org/package/2006/relationships"
CT_URI = "http://schemas.openxmlformats.org/package/2006/content-types"
XML_URI = "http://www.w3.org/XML/1998/namespace"
WP_URI = "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"
A_URI = "http://schemas.openxmlformats.org/drawingml/2006/main"
PIC_URI = "http://schemas.openxmlformats.org/drawingml/2006/picture"
W = f"{{{W_URI}}}"

_FN_RELS_TYPE = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/footnotes"
_FN_CONTENT_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.footnotes+xml"
_NUM_RELS_TYPE = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/numbering"
_NUM_CONTENT_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.numbering+xml"
_STYLES_RELS_TYPE = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles"
_STYLES_CONTENT_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"
_IMG_RELS_TYPE = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/image"


def _w_el(tag: str, **attrs: str) -> etree._Element:
    from lxml import etree

    el = etree.Element(f"{W}{tag}")
    for k, v in attrs.items():
        el.set(f"{W}{k}", str(v))
    return el


def normalize_scientific_tokens(text: str) -> str:
    """
    Protect scientific notation & units from losing superscripts,
    and normalize [확인 필요...] into {{CHECK:...}} highlight tokens.
    """
    if not text:
        return ""
    s = str(text)
    s = re.sub(r"(10)\^(-?\d+)", r"\1{{SUP:\2}}", s)
    s = re.sub(r"\b(cm|mm|m|km)\^([23])\b", r"\1{{SUP:\2}}", s)

    sup_map = {
        "⁰": "0", "¹": "1", "²": "2", "³": "3", "⁴": "4",
        "⁵": "5", "⁶": "6", "⁷": "7", "⁸": "8", "⁹": "9", "⁻": "-",
    }

    def repl_unicode_sup(m: re.Match) -> str:
        base = m.group(1)
        sup_chars = "".join(sup_map.get(ch, ch) for ch in m.group(2))
        return f"{base}{{{{SUP:{sup_chars}}}}}"

    s = re.sub(r"(10|cm|mm|m)([⁰¹²³⁴⁵⁶⁷⁸⁹⁻]+)", repl_unicode_sup, s)

    def wrap_check(m: re.Match) -> str:
        return f"{{{{CHECK:{m.group(0)}}}}}"

    parts = re.split(r"(\{\{CHECK:.*?\}\})", s)
    out_parts = []
    for p in parts:
        if p.startswith("{{CHECK:"):
            out_parts.append(p)
        else:
            p = re.sub(r"\[확인\s*필요[^\]]*\]", wrap_check, p)
            out_parts.append(p)
    return "".join(out_parts)


@dataclass
class BuildContext:
    """Thread-safe per-build state with lazy sequential footnote, bookmark, & image allocation."""
    tokens: DesignTokens
    fn_enabled: bool = False
    fn_text_map: Dict[str, str] = field(default_factory=dict)  # logical_id -> text
    fn_id_map: Dict[str, str] = field(default_factory=dict)  # logical_id -> physical_id ("1", "2", ...)
    fn_used: Dict[str, Dict[str, str]] = field(default_factory=dict)  # physical_id -> {"bookmark", "display", "text"}
    fn_next_phys: int = 1
    bm_counter: int = 100
    drawing_id_counter: int = 1000
    image_rels_map: Dict[str, Tuple[str, str]] = field(default_factory=dict)  # resolved src path -> (rId, media_name)
    image_seq: int = 0
    allow_highlight: bool = True

    def next_bookmark_id(self) -> int:
        self.bm_counter += 1
        return self.bm_counter

    def next_drawing_id(self) -> int:
        self.drawing_id_counter += 1
        return self.drawing_id_counter

    def alloc_footnote(self, logical_id: str) -> Optional[Tuple[str, bool, str, str]]:
        """Lazily assign sequential physical ID 1..N on first reference. Returns (phys_id, is_first, bm_name, display)."""
        if logical_id not in self.fn_text_map:
            return None
        if logical_id not in self.fn_id_map:
            phys_id = str(self.fn_next_phys)
            self.fn_next_phys += 1
            self.fn_id_map[logical_id] = phys_id
            bm_name = f"_RefFN{phys_id}"
            self.fn_used[phys_id] = {
                "bookmark": bm_name,
                "display": phys_id,
                "text": self.fn_text_map[logical_id],
            }
            return phys_id, True, bm_name, phys_id
        phys_id = self.fn_id_map[logical_id]
        info = self.fn_used[phys_id]
        return phys_id, False, info["bookmark"], info["display"]


def _ensure_part_registered(
    tmp_dir: Path,
    rels_type: str,
    rel_target: str,
    ct_part_name: str,
    ct_content_type: str,
) -> None:
    from lxml import etree

    rels_path = tmp_dir / "word" / "_rels" / "document.xml.rels"
    if rels_path.exists():
        r_tree = etree.parse(str(rels_path))
        r_root = r_tree.getroot()
    else:
        rels_path.parent.mkdir(parents=True, exist_ok=True)
        r_root = etree.Element(f"{{{REL_URI}}}Relationships")
        r_tree = etree.ElementTree(r_root)

    if not any(el.get("Type") == rels_type for el in r_root):
        max_rid = 0
        for el in r_root:
            m = re.match(r"^rId(\d+)$", el.get("Id") or "")
            if m:
                max_rid = max(max_rid, int(m.group(1)))
        rel_el = etree.Element(f"{{{REL_URI}}}Relationship")
        rel_el.set("Id", f"rId{max_rid + 1}")
        rel_el.set("Type", rels_type)
        rel_el.set("Target", rel_target)
        r_root.append(rel_el)
        r_tree.write(str(rels_path), encoding="utf-8", xml_declaration=True)

    ct_path = tmp_dir / "[Content_Types].xml"
    if ct_path.exists():
        ct_tree = etree.parse(str(ct_path))
        ct_root = ct_tree.getroot()
        if not any(el.get("PartName") == ct_part_name for el in ct_root.findall(f"{{{CT_URI}}}Override")):
            ov = etree.Element(f"{{{CT_URI}}}Override")
            ov.set("PartName", ct_part_name)
            ov.set("ContentType", ct_content_type)
            ct_root.append(ov)
            ct_tree.write(str(ct_path), encoding="utf-8", xml_declaration=True)


def _remove_part_registration(tmp_dir: Path, target_suffixes: Tuple[str, ...]) -> None:
    from lxml import etree

    rels_path = tmp_dir / "word" / "_rels" / "document.xml.rels"
    if rels_path.exists():
        r_tree = etree.parse(str(rels_path))
        r_root = r_tree.getroot()
        changed = False
        for el in list(r_root):
            tgt = (el.get("Target") or "").lstrip("/").lower()
            if any(tgt == s or tgt.endswith("/" + s) for s in target_suffixes):
                r_root.remove(el)
                changed = True
        if changed:
            r_tree.write(str(rels_path), encoding="utf-8", xml_declaration=True)

    ct_path = tmp_dir / "[Content_Types].xml"
    if ct_path.exists():
        ct_tree = etree.parse(str(ct_path))
        ct_root = ct_tree.getroot()
        changed = False
        for ov in list(ct_root.findall(f"{{{CT_URI}}}Override")):
            pn = (ov.get("PartName") or "").lstrip("/").lower()
            if any(pn == f"word/{s}" or pn == s for s in target_suffixes):
                ct_root.remove(ov)
                changed = True
        if changed:
            ct_tree.write(str(ct_path), encoding="utf-8", xml_declaration=True)


def _prune_legacy_parts(tmp_dir: Path) -> None:
    """Remove stale comments, endnotes, people, and stylesWithEffects parts from template."""
    from lxml import etree

    removed_names: List[str] = []
    for pat in ("comments*.xml", "endnotes.xml", "people.xml", "stylesWithEffects.xml"):
        for f in (tmp_dir / "word").glob(pat):
            if f.is_file():
                removed_names.append(f.name.lower())
                f.unlink()

    if removed_names:
        _remove_part_registration(tmp_dir, tuple(removed_names))

    settings_path = tmp_dir / "word" / "settings.xml"
    if settings_path.exists():
        s_tree = etree.parse(str(settings_path))
        s_root = s_tree.getroot()
        changed = False
        for ep in list(s_root.findall(f"{W}endnotePr")):
            s_root.remove(ep)
            changed = True
        if changed:
            s_tree.write(str(settings_path), encoding="utf-8", xml_declaration=True)


def _normalize_headers_footers(tmp_dir: Path, valid_style_ids: Dict[str, str]) -> None:
    """
    Preserve exemplar headers/footers (logos, header tables) while remapping dangling
    style references (missing tblStyle -> TableNormal, pStyle -> Header/Footer, drop missing rStyle),
    stripping dangling numPr, and removing comment markers.
    """
    from lxml import etree

    for hf_path in list((tmp_dir / "word").glob("header*.xml")) + list((tmp_dir / "word").glob("footer*.xml")):
        is_header = hf_path.name.startswith("header")
        default_pstyle = "Header" if is_header else "Footer"
        tree = etree.parse(str(hf_path))
        root = tree.getroot()

        for ps in list(root.findall(f".//{W}pStyle")):
            val = ps.get(f"{W}val")
            if val not in valid_style_ids or valid_style_ids[val] != "paragraph":
                ps.set(f"{W}val", default_pstyle)

        for ts in list(root.findall(f".//{W}tblStyle")):
            val = ts.get(f"{W}val")
            if val not in valid_style_ids or valid_style_ids[val] != "table":
                ts.set(f"{W}val", "TableNormal")

        for rs in list(root.findall(f".//{W}rStyle")):
            val = rs.get(f"{W}val")
            if val not in valid_style_ids or valid_style_ids[val] != "character":
                parent = rs.getparent()
                if parent is not None:
                    parent.remove(rs)

        for np_el in list(root.findall(f".//{W}numPr")):
            parent = np_el.getparent()
            if parent is not None:
                parent.remove(np_el)

        for ctag in ("commentRangeStart", "commentRangeEnd", "commentReference"):
            for cel in list(root.findall(f".//{W}{ctag}")):
                parent = cel.getparent()
                if parent is not None:
                    parent.remove(cel)

        tree.write(str(hf_path), encoding="utf-8", xml_declaration=True)


def _insert_ordered_w_child(parent: etree._Element, el: etree._Element, order_map: Dict[str, int]) -> None:
    """Insert a `w:*` child into `parent` respecting ECMA-376 complex-type order."""
    local = el.tag[len(W):] if el.tag.startswith(W) else el.tag
    target_idx = order_map.get(local, len(order_map))
    insert_pos = len(parent)
    for idx, ch in enumerate(parent):
        if not isinstance(ch.tag, str) or not ch.tag.startswith(W):
            continue
        ch_local = ch.tag[len(W):]
        ch_idx = order_map.get(ch_local)
        if ch_idx is not None and ch_idx > target_idx:
            insert_pos = idx
            break
    parent.insert(insert_pos, el)


def _replace_header_paragraph_text(
    ctx: BuildContext,
    p_el: etree._Element,
    new_text: str,
    default_bold: bool = False,
) -> None:
    """
    Replace text in a header paragraph while preserving its original `<w:pPr>` and first run's `<w:rPr>`
    (e.g. template-specific 9pt font sizing). Never overwrites paragraphs containing Word fields (PAGE/NUMPAGES).
    """
    from copy import deepcopy

    if p_el.find(f".//{W}fldChar") is not None or p_el.find(f".//{W}fldSimple") is not None:
        return

    first_rpr = None
    for r_el in p_el.findall(f"./{W}r"):
        rpr = r_el.find(f"./{W}rPr")
        if rpr is not None:
            first_rpr = deepcopy(rpr)
            break

    for ch in list(p_el):
        if ch.tag != f"{W}pPr":
            p_el.remove(ch)

    norm_txt = normalize_scientific_tokens(new_text)
    if first_rpr is not None and "{{" not in norm_txt:
        if default_bold:
            if first_rpr.find(f"./{W}b") is None:
                _insert_ordered_w_child(first_rpr, _w_el("b"), _RPR_IDX)
            if first_rpr.find(f"./{W}bCs") is None:
                _insert_ordered_w_child(first_rpr, _w_el("bCs"), _RPR_IDX)
        r = _w_el("r")
        r.append(first_rpr)
        t = _w_el("t")
        t.set(f"{{{XML_URI}}}space", "preserve")
        t.text = norm_txt
        r.append(t)
        p_el.append(r)
        return

    _add_rich_runs(ctx, p_el, new_text, default_bold=default_bold)


def _resolve_template_sect_pr(
    doc_root: etree._Element,
    tmp_dir: Path,
    tokens: DesignTokens,
) -> etree._Element:
    """
    Resolve a single clean trailing `<w:sectPr>` from a (potentially multi-section) template:
    - Preserves Word 'Link to Previous' inheritance by walking all `<w:sectPr>` in document order
      so `<w:headerReference>` / `<w:footerReference>` declared in Section 1 are never dropped
      when the final `<w:body>/<w:sectPr>` relies on inheritance.
    - Falls back to `word/_rels/document.xml.rels` if header/footer parts exist without explicit sectPr refs.
    - Keeps portrait page geometry if the last section happened to be landscape while Section 1 was portrait.
    """
    from copy import deepcopy
    from lxml import etree

    body = doc_root.find(f"./{W}body")
    all_sect_prs = doc_root.findall(f".//{W}sectPr")
    last_body_sect = body.find(f"./{W}sectPr") if body is not None else None
    sect_pr = deepcopy(last_body_sect) if last_body_sect is not None else _w_el("sectPr")

    # If the last section was landscape (e.g. wide appendix table) while the first section was portrait,
    # restore portrait pgSz/pgMar from Section 1 so the rebuilt document stays portrait.
    if all_sect_prs:
        first_sp = all_sect_prs[0]
        cur_pg_sz = sect_pr.find(f"./{W}pgSz")
        first_pg_sz = first_sp.find(f"./{W}pgSz")
        if (
            cur_pg_sz is not None
            and first_pg_sz is not None
            and cur_pg_sz.get(f"{W}orient") == "landscape"
            and first_pg_sz.get(f"{W}orient") != "landscape"
        ):
            sect_pr.remove(cur_pg_sz)
            _insert_ordered_w_child(sect_pr, deepcopy(first_pg_sz), _SECTPR_IDX)
            first_pg_mar = first_sp.find(f"./{W}pgMar")
            if first_pg_mar is not None:
                cur_pg_mar = sect_pr.find(f"./{W}pgMar")
                if cur_pg_mar is not None:
                    sect_pr.remove(cur_pg_mar)
                _insert_ordered_w_child(sect_pr, deepcopy(first_pg_mar), _SECTPR_IDX)
                try:
                    w_val = int(first_pg_sz.get(f"{W}w") or 11906)
                    l_val = int(first_pg_mar.get(f"{W}left") or 1276)
                    r_val = int(first_pg_mar.get(f"{W}right") or 1275)
                    cw = w_val - l_val - r_val
                    if 5000 <= cw <= 15000:
                        tokens.content_width_dxa = cw
                except (TypeError, ValueError):
                    pass

    effective_headers: Dict[str, etree._Element] = {}
    effective_footers: Dict[str, etree._Element] = {}
    has_title_pg = False

    for sp in all_sect_prs:
        for href in sp.findall(f"./{W}headerReference"):
            htype = href.get(f"{W}type") or "default"
            effective_headers[htype] = deepcopy(href)
        for fref in sp.findall(f"./{W}footerReference"):
            ftype = fref.get(f"{W}type") or "default"
            effective_footers[ftype] = deepcopy(fref)
        if sp.find(f"./{W}titlePg") is not None:
            has_title_pg = True

    # Fallback: recover header/footer rels if XML parts exist in package but no sectPr referenced them
    rels_path = tmp_dir / "word" / "_rels" / "document.xml.rels"
    if (not effective_headers or not effective_footers) and rels_path.exists():
        try:
            r_root = etree.parse(str(rels_path)).getroot()
            for rel in r_root:
                rid = rel.get("Id") or ""
                rtype = rel.get("Type") or ""
                tgt = (rel.get("Target") or "").lstrip("/")
                if not rid or not tgt:
                    continue
                target_file = tmp_dir / tgt if tgt.startswith("word/") else tmp_dir / "word" / tgt
                if not target_file.is_file():
                    continue
                if not effective_headers and rtype.endswith("/header"):
                    href = _w_el("headerReference", type="default")
                    href.set(f"{{{R_URI}}}id", rid)
                    effective_headers["default"] = href
                elif not effective_footers and rtype.endswith("/footer"):
                    fref = _w_el("footerReference", type="default")
                    fref.set(f"{{{R_URI}}}id", rid)
                    effective_footers["default"] = fref
        except Exception:
            pass

    for old_ref in list(sect_pr.findall(f"./{W}headerReference")) + list(sect_pr.findall(f"./{W}footerReference")):
        sect_pr.remove(old_ref)

    ordered_refs = list(effective_headers.values()) + list(effective_footers.values())
    for idx, ref_el in enumerate(ordered_refs):
        sect_pr.insert(idx, ref_el)

    if ("first" in effective_headers or "first" in effective_footers) and has_title_pg:
        if sect_pr.find(f"./{W}titlePg") is None:
            _insert_ordered_w_child(sect_pr, _w_el("titlePg"), _SECTPR_IDX)

    return sect_pr


def _insert_setting_element(s_root: etree._Element, el: etree._Element) -> None:
    """Insert a `w:*` child into word/settings.xml respecting ECMA-376 CT_Settings order."""
    local = el.tag[len(W):] if el.tag.startswith(W) else el.tag
    order_map = {name: i for i, name in enumerate(_CT_SETTINGS_ORDER)}
    target_idx = order_map.get(local, len(_CT_SETTINGS_ORDER))

    insert_pos = len(s_root)
    for idx, ch in enumerate(s_root):
        if not isinstance(ch.tag, str):
            continue
        if not ch.tag.startswith(W):
            # Must come BEFORE m:mathPr / w14:docId / w15:docId extensions
            insert_pos = min(insert_pos, idx)
            break
        ch_local = ch.tag[len(W):]
        ch_idx = order_map.get(ch_local)
        if ch_idx is not None and ch_idx > target_idx:
            insert_pos = idx
            break
    s_root.insert(insert_pos, el)


def _bootstrap_footnotes_part(tmp_dir: Path, settings_path: Path) -> Path:
    """Create a valid minimal word/footnotes.xml + rels + Content_Types + settings footnotePr."""
    from lxml import etree

    fn_path = tmp_dir / "word" / "footnotes.xml"
    fn_root = etree.Element(f"{W}footnotes", nsmap={"w": W_URI, "r": R_URI})

    sep = _w_el("footnote", type="separator", id="-1")
    p_sep = _w_el("p")
    r_sep = _w_el("r")
    r_sep.append(_w_el("separator"))
    p_sep.append(r_sep)
    sep.append(p_sep)
    fn_root.append(sep)

    cont = _w_el("footnote", type="continuationSeparator", id="0")
    p_cont = _w_el("p")
    r_cont = _w_el("r")
    r_cont.append(_w_el("continuationSeparator"))
    p_cont.append(r_cont)
    cont.append(p_cont)
    fn_root.append(cont)

    etree.ElementTree(fn_root).write(str(fn_path), encoding="utf-8", xml_declaration=True)

    # Register in word/_rels/document.xml.rels
    rels_path = tmp_dir / "word" / "_rels" / "document.xml.rels"
    if rels_path.exists():
        r_tree = etree.parse(str(rels_path))
        r_root = r_tree.getroot()
    else:
        rels_path.parent.mkdir(parents=True, exist_ok=True)
        r_root = etree.Element(f"{{{REL_URI}}}Relationships")
        r_tree = etree.ElementTree(r_root)

    already_rel = any(el.get("Type") == _FN_RELS_TYPE for el in r_root)
    if not already_rel:
        max_rid = 0
        for el in r_root:
            rid = el.get("Id") or ""
            m = re.match(r"^rId(\d+)$", rid)
            if m:
                max_rid = max(max_rid, int(m.group(1)))
        rel_el = etree.Element(f"{{{REL_URI}}}Relationship")
        rel_el.set("Id", f"rId{max_rid + 1}")
        rel_el.set("Type", _FN_RELS_TYPE)
        rel_el.set("Target", "footnotes.xml")
        r_root.append(rel_el)
        r_tree.write(str(rels_path), encoding="utf-8", xml_declaration=True)

    # Register Override in [Content_Types].xml
    ct_path = tmp_dir / "[Content_Types].xml"
    if ct_path.exists():
        ct_tree = etree.parse(str(ct_path))
        ct_root = ct_tree.getroot()
        has_ov = any(el.get("PartName") == "/word/footnotes.xml" for el in ct_root.findall(f"{{{CT_URI}}}Override"))
        if not has_ov:
            ov = etree.Element(f"{{{CT_URI}}}Override")
            ov.set("PartName", "/word/footnotes.xml")
            ov.set("ContentType", _FN_CONTENT_TYPE)
            ct_root.append(ov)
            ct_tree.write(str(ct_path), encoding="utf-8", xml_declaration=True)

    # Ensure <w:footnotePr> in word/settings.xml
    if settings_path.exists():
        s_tree = etree.parse(str(settings_path))
        s_root = s_tree.getroot()
        if s_root.find(f"{W}footnotePr") is None:
            fn_pr = _w_el("footnotePr")
            fn_pr.append(_w_el("footnote", id="-1"))
            fn_pr.append(_w_el("footnote", id="0"))
            _insert_setting_element(s_root, fn_pr)
            s_tree.write(str(settings_path), encoding="utf-8", xml_declaration=True)

    return fn_path


def _fn_ref_rpr() -> etree._Element:
    rPr = _w_el("rPr")
    rPr.append(_w_el("rStyle", val="FootnoteReference"))
    return rPr


def _append_footnote_token(
    ctx: BuildContext,
    p_el: etree._Element,
    logical_id: str,
) -> None:
    if not ctx.fn_enabled:
        return

    alloc = ctx.alloc_footnote(logical_id)
    if not alloc:
        r = _w_el("r")
        r.append(_fn_ref_rpr())
        t = _w_el("t")
        t.text = logical_id
        r.append(t)
        p_el.append(r)
        return

    phys_id, is_first, bm_name, display = alloc
    if is_first:
        bm_id = str(ctx.next_bookmark_id())
        p_el.append(_w_el("bookmarkStart", id=bm_id, name=bm_name))
        r = _w_el("r")
        r.append(_fn_ref_rpr())
        r.append(_w_el("footnoteReference", id=phys_id))
        p_el.append(r)
        p_el.append(_w_el("bookmarkEnd", id=bm_id))
        return

    fld = _w_el("fldSimple", instr=f" NOTEREF {bm_name} \\f \\h ")
    r = _w_el("r")
    r.append(_fn_ref_rpr())
    t = _w_el("t")
    t.text = display
    r.append(t)
    fld.append(r)
    p_el.append(fld)


def _split_top_level_tokens(text: str) -> List[str]:
    """Split `text` into plain segments and balanced `{{TAG:...}}` tokens (supporting nested `{{...}}`)."""
    out: List[str] = []
    i = 0
    n = len(text)
    buf: List[str] = []
    while i < n:
        if text[i : i + 2] == "{{" and any(
            text.startswith(f"{{{{{tag}:", i) for tag in ("B", "SUP", "SUB", "FN", "CHECK")
        ):
            depth = 1
            j = i + 2
            while j < n - 1 and depth > 0:
                if text[j : j + 2] == "{{":
                    depth += 1
                    j += 2
                elif text[j : j + 2] == "}}":
                    depth -= 1
                    j += 2
                else:
                    j += 1
            if depth == 0:
                if buf:
                    out.append("".join(buf))
                    buf.clear()
                out.append(text[i:j])
                i = j
                continue
        buf.append(text[i])
        i += 1
    if buf:
        out.append("".join(buf))
    return out


def _emit_rich_segments(
    ctx: BuildContext,
    p_el: etree._Element,
    text: str,
    *,
    bold: bool = False,
    highlight: bool = False,
    vert_align: Optional[str] = None,
    explicit_unbold: bool = False,
) -> None:
    for tok in _split_top_level_tokens(text):
        if not tok:
            continue

        m_fn = re.match(r"^\{\{FN:(\d+)\}\}$", tok)
        if m_fn:
            _append_footnote_token(ctx, p_el, m_fn.group(1))
            continue

        if tok.startswith("{{B:") and tok.endswith("}}"):
            _emit_rich_segments(ctx, p_el, tok[4:-2], bold=True, highlight=highlight, vert_align=vert_align)
            continue
        if tok.startswith("{{SUP:") and tok.endswith("}}"):
            _emit_rich_segments(
                ctx,
                p_el,
                tok[6:-2],
                bold=bold,
                highlight=highlight,
                vert_align="superscript",
                explicit_unbold=explicit_unbold,
            )
            continue
        if tok.startswith("{{SUB:") and tok.endswith("}}"):
            _emit_rich_segments(
                ctx,
                p_el,
                tok[6:-2],
                bold=bold,
                highlight=highlight,
                vert_align="subscript",
                explicit_unbold=explicit_unbold,
            )
            continue
        if tok.startswith("{{CHECK:") and tok.endswith("}}"):
            hl = bool(ctx.allow_highlight)
            _emit_rich_segments(
                ctx,
                p_el,
                tok[8:-2],
                bold=bold or hl,
                highlight=highlight or hl,
                vert_align=vert_align,
            )
            continue

        r = _w_el("r")
        need_unbold = explicit_unbold and not bold
        if bold or need_unbold or highlight or vert_align:
            rPr = _w_el("rPr")
            if bold:
                rPr.append(_w_el("b"))
                rPr.append(_w_el("bCs"))
            elif need_unbold:
                rPr.append(_w_el("b", val="0"))
                rPr.append(_w_el("bCs", val="0"))
            if highlight:
                rPr.append(_w_el("highlight", val="yellow"))
            if vert_align:
                rPr.append(_w_el("vertAlign", val=vert_align))
            r.append(rPr)

        t = _w_el("t")
        t.set(f"{{{XML_URI}}}space", "preserve")
        t.text = tok
        r.append(t)
        p_el.append(r)


def _add_rich_runs(
    ctx: BuildContext,
    p_el: etree._Element,
    raw_text: str,
    default_bold: bool = False,
    explicit_unbold: bool = False,
) -> None:
    """
    Emit Style-First `<w:r>` runs with NO direct `rFonts`/`sz` overrides.
    Plain text runs have zero `<w:rPr>` and inherit 100% from the paragraph style
    (unless `explicit_unbold=True`, which overrides a bold paragraph style like Heading2).
    Supports nested inline markup (e.g. `{{B:10{{SUP:7}}}}`).
    """
    text = normalize_scientific_tokens(raw_text)
    _emit_rich_segments(ctx, p_el, text, bold=default_bold, explicit_unbold=explicit_unbold)


_PROSE_KO_END_RE = re.compile(
    r"(?:다|요|함|음)\.$|"
    r"(?:한다|된다|따른다|있다|없다|않는다|이다|습니다|봅니다|집니다|바랍니다|하여야\s*함|할\s*것)$"
)
_PROSE_ABBREV_END_RE = re.compile(r"\b(?:e\.g|i\.e|etc|vs|Inc|Ltd|Corp|No|Fig|Eq|Dr|Mr|Ms)\.$", re.IGNORECASE)


def _is_prose_heading2(raw_text: str) -> bool:
    """
    Detect whether a Heading2 text is a full prose clause (e.g. '13.1. ~보고한다.')
    rather than a short subheading ('5.1. 설비 사용자', 'RALUT (...)').
    """
    s = (raw_text or "").strip()
    if not s:
        return False
    s = re.sub(r"\{\{(?:B|SUP|SUB|CHECK):(.*?)\}\}", r"\1", s)
    s = re.sub(r"\{\{FN:\d+\}\}|\[\^\d+\]|\*\*", "", s).strip()
    if not s:
        return False
    if _PROSE_KO_END_RE.search(s):
        return True
    if len(s) >= 40 and ". " in s[:-1]:
        return True
    if len(s) >= 45 and s.endswith(".") and not _PROSE_ABBREV_END_RE.search(s) and len(s.split()) >= 6:
        return True
    return False


def _make_paragraph(
    ctx: BuildContext,
    style_id: Optional[str],
    text: str,
    page_break_before: bool = False,
    jc_val: Optional[str] = None,
    default_bold: bool = False,
    num_pr: Optional[Tuple[int, str]] = None,
    keep_next_off: bool = False,
    spacing_override: Optional[Tuple[str, str]] = None,
    explicit_unbold: bool = False,
) -> etree._Element:
    """
    Build a Style-First `<w:p>` respecting ECMA-376 CT_PPr ordering:
    pStyle -> keepNext -> pageBreakBefore -> numPr -> spacing -> jc -> rPr
    """
    p = _w_el("p")
    pPr = _w_el("pPr")
    if style_id:
        pPr.append(_w_el("pStyle", val=style_id))
    if keep_next_off:
        pPr.append(_w_el("keepNext", val="0"))
    if page_break_before:
        pPr.append(_w_el("pageBreakBefore"))
    if num_pr is not None:
        ilvl_val, num_id_val = num_pr
        np_el = _w_el("numPr")
        np_el.append(_w_el("ilvl", val=str(ilvl_val)))
        np_el.append(_w_el("numId", val=str(num_id_val)))
        pPr.append(np_el)
    if spacing_override is not None:
        sp_before, sp_after = spacing_override
        pPr.append(_w_el("spacing", before=sp_before, after=sp_after))
    if jc_val:
        pPr.append(_w_el("jc", val=jc_val))
    if explicit_unbold:
        p_rPr = _w_el("rPr")
        p_rPr.append(_w_el("b", val="0"))
        p_rPr.append(_w_el("bCs", val="0"))
        pPr.append(p_rPr)
    if len(pPr) > 0:
        p.append(pPr)

    if text:
        _add_rich_runs(ctx, p, text, default_bold=default_bold, explicit_unbold=explicit_unbold)
    return p


def _register_image_media(tmp_dir: Path, img_path: Path, ctx: BuildContext) -> Tuple[str, str]:
    """
    Copy `img_path` into `word/media/df_fig_NNN.{png|jpg}`, register an image relationship
    in `word/_rels/document.xml.rels`, ensure Default extension in `[Content_Types].xml`,
    and return `(rId, media_filename)`. Reuses existing entry if same file path is added again.
    """
    from lxml import etree

    key = str(img_path.resolve())
    if key in ctx.image_rels_map:
        return ctx.image_rels_map[key]

    ext = img_path.suffix.lower()
    if ext not in (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif"):
        ext = ".png"
    ct_ext = ext.lstrip(".")
    ct_mime = {
        "png": "image/png",
        "jpg": "image/jpeg",
        "jpeg": "image/jpeg",
        "webp": "image/webp",
        "bmp": "image/bmp",
        "gif": "image/gif",
    }.get(ct_ext, "image/png")

    media_dir = tmp_dir / "word" / "media"
    media_dir.mkdir(parents=True, exist_ok=True)
    while True:
        ctx.image_seq += 1
        media_name = f"df_fig_{ctx.image_seq:03d}{ext}"
        dest = media_dir / media_name
        if not dest.exists():
            break
    shutil.copy2(img_path, dest)

    # Register in word/_rels/document.xml.rels
    rels_path = tmp_dir / "word" / "_rels" / "document.xml.rels"
    if rels_path.exists():
        r_tree = etree.parse(str(rels_path))
        r_root = r_tree.getroot()
    else:
        rels_path.parent.mkdir(parents=True, exist_ok=True)
        r_root = etree.Element(f"{{{REL_URI}}}Relationships")
        r_tree = etree.ElementTree(r_root)

    max_rid = 0
    for el in r_root:
        m = re.match(r"^rId(\d+)$", el.get("Id") or "")
        if m:
            max_rid = max(max_rid, int(m.group(1)))
    new_rid = f"rId{max_rid + 1}"
    rel_el = etree.Element(f"{{{REL_URI}}}Relationship")
    rel_el.set("Id", new_rid)
    rel_el.set("Type", _IMG_RELS_TYPE)
    rel_el.set("Target", f"media/{media_name}")
    r_root.append(rel_el)
    r_tree.write(str(rels_path), encoding="utf-8", xml_declaration=True)

    # Ensure <Default Extension="..." ContentType="..."/> in [Content_Types].xml
    ct_path = tmp_dir / "[Content_Types].xml"
    if ct_path.exists():
        ct_tree = etree.parse(str(ct_path))
        ct_root = ct_tree.getroot()
        existing_exts = {
            (el.get("Extension") or "").lower()
            for el in ct_root.findall(f"{{{CT_URI}}}Default")
        }
        if ct_ext not in existing_exts:
            d_el = etree.Element(f"{{{CT_URI}}}Default")
            d_el.set("Extension", ct_ext)
            d_el.set("ContentType", ct_mime)
            ct_root.insert(0, d_el)
            ct_tree.write(str(ct_path), encoding="utf-8", xml_declaration=True)

    ctx.image_rels_map[key] = (new_rid, media_name)
    return new_rid, media_name


def _build_ooxml_figure_paragraph(
    ctx: BuildContext,
    r_id: str,
    media_name: str,
    width_px: int,
    height_px: int,
    alt_text: str = "",
) -> etree._Element:
    """
    Build a centered OOXML DrawingML `<w:p>` containing `<w:drawing><wp:inline>...`
    with `keepNext` so the figure never splits from its `[그림 N. 제목]` caption below,
    zero direct run formatting (`<w:rPr>`), and aspect-ratio-safe EMU sizing.
    """
    from lxml import etree

    w_px = max(1, int(width_px or 1))
    h_px = max(1, int(height_px or 1))
    max_w_emu = max(1_800_000, int(ctx.tokens.content_width_dxa * 635 * 0.92))
    max_h_emu = int(14.5 * 360000)  # ~14.5 cm max height so image + caption fit cleanly on A4

    if w_px >= 600:
        cx = max_w_emu
    else:
        cx = min(max_w_emu, max(1_200_000, int(w_px * 914400 / 96)))
    cy = max(400_000, int(round(cx * (h_px / w_px))))
    if cy > max_h_emu:
        cy = max_h_emu
        cx = max(914_400, int(round(cy * (w_px / h_px))))

    doc_pr_id = ctx.next_drawing_id()
    cnv_pr_id = ctx.next_drawing_id()
    safe_alt = (alt_text or media_name)[:160]

    p = _w_el("p")
    pPr = _w_el("pPr")
    # Strict _CT_PPR_ORDER: pStyle -> keepNext -> spacing -> jc
    pPr.append(_w_el("pStyle", val="DFBody1"))
    pPr.append(_w_el("keepNext"))
    pPr.append(_w_el("spacing", before="120", after="60"))
    pPr.append(_w_el("jc", val="center"))
    p.append(pPr)

    r = _w_el("r")
    drawing = _w_el("drawing")
    inline = etree.Element(
        f"{{{WP_URI}}}inline",
        nsmap={"wp": WP_URI, "a": A_URI, "pic": PIC_URI, "r": R_URI},
    )
    inline.set("distT", "0")
    inline.set("distB", "0")
    inline.set("distL", "0")
    inline.set("distR", "0")

    extent = etree.SubElement(inline, f"{{{WP_URI}}}extent")
    extent.set("cx", str(cx))
    extent.set("cy", str(cy))

    eff = etree.SubElement(inline, f"{{{WP_URI}}}effectExtent")
    eff.set("l", "0")
    eff.set("t", "0")
    eff.set("r", "0")
    eff.set("b", "0")

    doc_pr = etree.SubElement(inline, f"{{{WP_URI}}}docPr")
    doc_pr.set("id", str(doc_pr_id))
    doc_pr.set("name", media_name)
    if safe_alt:
        doc_pr.set("descr", safe_alt)

    c_nv_gf = etree.SubElement(inline, f"{{{WP_URI}}}cNvGraphicFramePr")
    gf_locks = etree.SubElement(c_nv_gf, f"{{{A_URI}}}graphicFrameLocks")
    gf_locks.set("noChangeAspect", "1")

    graphic = etree.SubElement(inline, f"{{{A_URI}}}graphic")
    graphic_data = etree.SubElement(graphic, f"{{{A_URI}}}graphicData")
    graphic_data.set("uri", PIC_URI)

    pic = etree.SubElement(graphic_data, f"{{{PIC_URI}}}pic")
    nv_pic_pr = etree.SubElement(pic, f"{{{PIC_URI}}}nvPicPr")
    c_nv_pr = etree.SubElement(nv_pic_pr, f"{{{PIC_URI}}}cNvPr")
    c_nv_pr.set("id", str(cnv_pr_id))
    c_nv_pr.set("name", media_name)
    etree.SubElement(nv_pic_pr, f"{{{PIC_URI}}}cNvPicPr")

    blip_fill = etree.SubElement(pic, f"{{{PIC_URI}}}blipFill")
    blip = etree.SubElement(blip_fill, f"{{{A_URI}}}blip")
    blip.set(f"{{{R_URI}}}embed", r_id)
    stretch = etree.SubElement(blip_fill, f"{{{A_URI}}}stretch")
    etree.SubElement(stretch, f"{{{A_URI}}}fillRect")

    sp_pr = etree.SubElement(pic, f"{{{PIC_URI}}}spPr")
    xfrm = etree.SubElement(sp_pr, f"{{{A_URI}}}xfrm")
    off = etree.SubElement(xfrm, f"{{{A_URI}}}off")
    off.set("x", "0")
    off.set("y", "0")
    ext_el = etree.SubElement(xfrm, f"{{{A_URI}}}ext")
    ext_el.set("cx", str(cx))
    ext_el.set("cy", str(cy))
    prst_geom = etree.SubElement(sp_pr, f"{{{A_URI}}}prstGeom")
    prst_geom.set("prst", "rect")
    etree.SubElement(prst_geom, f"{{{A_URI}}}avLst")

    drawing.append(inline)
    r.append(drawing)
    p.append(r)
    return p


def _infer_table_num_cols(rows_raw: List[List[Any]]) -> int:
    """Compute true column count across ALL rows accounting for col_span and carried-over row_span."""
    num_rows = len(rows_raw)
    occupied: List[Set[int]] = [set() for _ in range(num_rows)]
    max_cols = 1

    for r_idx, row in enumerate(rows_raw):
        c_cursor = 0
        for raw_cell in row:
            while c_cursor in occupied[r_idx]:
                c_cursor += 1
            if isinstance(raw_cell, dict):
                c_span = max(1, int(raw_cell.get("col_span", 1) or 1))
                r_span = max(1, min(int(raw_cell.get("row_span", 1) or 1), num_rows - r_idx))
            else:
                c_span = 1
                r_span = 1

            for rs in range(r_span):
                for cs in range(c_span):
                    occupied[r_idx + rs].add(c_cursor + cs)
            c_cursor += c_span
            if c_cursor > max_cols:
                max_cols = c_cursor
        if occupied[r_idx]:
            max_cols = max(max_cols, max(occupied[r_idx]) + 1)

    return max(1, max_cols)


def _expand_table_matrix(
    rows_raw: List[List[Any]],
    num_cols: int,
    has_header_row: bool = False,
) -> List[List[Dict[str, Any]]]:
    """
    Convert row_span & col_span table definitions into an exact OOXML rectangular grid.
    Shading and bold default to False unless explicitly set per cell OR
    `has_header_row=True` with >=2 rows on row 0.
    """
    num_rows = len(rows_raw)
    grid: List[List[Optional[Dict[str, Any]]]] = [[None] * num_cols for _ in range(num_rows)]
    auto_hdr = bool(has_header_row and num_rows >= 2)

    for r_idx, row in enumerate(rows_raw):
        c_cursor = 0
        default_hdr_flag = (r_idx == 0 and auto_hdr)
        for raw_cell in row:
            while c_cursor < num_cols and grid[r_idx][c_cursor] is not None:
                c_cursor += 1
            if c_cursor >= num_cols:
                break

            if isinstance(raw_cell, dict):
                cell_dict = dict(raw_cell)
            else:
                cell_dict = {"text": "" if raw_cell is None else str(raw_cell)}

            col_span = max(1, min(int(cell_dict.get("col_span", 1) or 1), num_cols - c_cursor))
            row_span = max(1, min(int(cell_dict.get("row_span", 1) or 1), num_rows - r_idx))

            base_spec = {
                "text": cell_dict.get("text", ""),
                "shaded": bool(cell_dict["shaded"]) if "shaded" in cell_dict else default_hdr_flag,
                "bold": bool(cell_dict["bold"]) if "bold" in cell_dict else default_hdr_flag,
                "align": cell_dict.get("align", "center"),
                "col_span": col_span,
                "v_merge": "restart" if row_span > 1 else "none",
                "keep_next": bool(cell_dict.get("keep_next", False)),
            }
            grid[r_idx][c_cursor] = base_spec
            for cs in range(1, col_span):
                grid[r_idx][c_cursor + cs] = {"_skip": True}

            for rs in range(1, row_span):
                grid[r_idx + rs][c_cursor] = {
                    "text": "",
                    "shaded": base_spec["shaded"],
                    "bold": False,
                    "align": base_spec["align"],
                    "col_span": col_span,
                    "v_merge": "continue",
                    "keep_next": bool(cell_dict.get("keep_next", False)) and (rs < row_span - 1),
                }
                for cs in range(1, col_span):
                    grid[r_idx + rs][c_cursor + cs] = {"_skip": True}

            c_cursor += col_span

        for c_fill in range(num_cols):
            if grid[r_idx][c_fill] is None:
                grid[r_idx][c_fill] = {
                    "text": "",
                    "shaded": False,
                    "bold": False,
                    "align": "center",
                    "col_span": 1,
                    "v_merge": "none",
                    "keep_next": False,
                }

    final_rows: List[List[Dict[str, Any]]] = []
    for r_idx in range(num_rows):
        row_specs: List[Dict[str, Any]] = []
        for c_idx in range(num_cols):
            sp = grid[r_idx][c_idx]
            if sp and not sp.get("_skip"):
                sp["start_col"] = c_idx
                row_specs.append(sp)
        final_rows.append(row_specs)
    return final_rows


def _build_ooxml_table(
    ctx: BuildContext,
    rows_raw: List[List[Any]],
    col_weights: Optional[List[float]] = None,
    indent_level: int = 2,
    repeat_header: bool = True,
    has_header_row: bool = False,
    outer_double: bool = False,
    row_heights: Optional[List[Optional[int]]] = None,
) -> etree._Element:
    if not rows_raw:
        rows_raw = [[""]]

    num_cols = _infer_table_num_cols(rows_raw)
    # Match header1.xml exactly: full content width, centered, no tblInd
    total_w = ctx.tokens.content_width_dxa

    if col_weights and len(col_weights) == num_cols and sum(col_weights) > 0:
        w_sum = float(sum(col_weights))
        col_widths = [max(600, int(round(total_w * (float(w) / w_sum)))) for w in col_weights]
        col_widths[-1] += total_w - sum(col_widths)
    else:
        col_w = total_w // num_cols
        col_widths = [col_w] * num_cols
        col_widths[-1] += total_w - sum(col_widths)

    expanded_rows = _expand_table_matrix(rows_raw, num_cols, has_header_row=has_header_row)

    tbl = _w_el("tbl")
    tblPr = _w_el("tblPr")
    tblPr.append(_w_el("tblStyle", val="TableGrid"))
    tblPr.append(_w_el("tblW", w=str(total_w), type="dxa"))
    tblPr.append(_w_el("jc", val="center"))
    if outer_double:
        borders = _w_el("tblBorders")
        for bside in ("top", "left", "bottom", "right"):
            borders.append(_w_el(bside, val="double", sz="6", space="0", color="000000"))
        for bside in ("insideH", "insideV"):
            borders.append(_w_el(bside, val="single", sz="4", space="0", color="000000"))
        tblPr.append(borders)
    tblPr.append(_w_el("tblLayout", type="fixed"))
    tblPr.append(
        _w_el(
            "tblLook",
            val="04A0",
            firstRow="1" if has_header_row else "0",
            lastRow="0",
            firstColumn="0",
            lastColumn="0",
            noHBand="0",
            noVBand="1",
        )
    )
    tbl.append(tblPr)

    tblGrid = _w_el("tblGrid")
    for cw in col_widths:
        tblGrid.append(_w_el("gridCol", w=str(cw)))
    tbl.append(tblGrid)

    for r_idx, row_specs in enumerate(expanded_rows):
        tr = _w_el("tr")
        trPr = _w_el("trPr")
        trPr.append(_w_el("cantSplit"))
        if repeat_header and r_idx == 0 and len(expanded_rows) >= 2:
            trPr.append(_w_el("tblHeader"))
        rh = row_heights[r_idx] if (row_heights and r_idx < len(row_heights) and row_heights[r_idx]) else 340
        trPr.append(_w_el("trHeight", val=str(rh)))
        tr.append(trPr)

        for cs in row_specs:
            start_c = cs["start_col"]
            c_span = cs["col_span"]
            cell_w = sum(col_widths[start_c : start_c + c_span])

            tc = _w_el("tc")
            tcPr = _w_el("tcPr")
            tcPr.append(_w_el("tcW", w=str(cell_w), type="dxa"))
            if c_span > 1:
                tcPr.append(_w_el("gridSpan", val=str(c_span)))
            if cs["v_merge"] == "restart":
                tcPr.append(_w_el("vMerge", val="restart"))
            elif cs["v_merge"] == "continue":
                tcPr.append(_w_el("vMerge"))
            if cs["shaded"]:
                tcPr.append(_w_el("shd", val="clear", color="auto", fill=ctx.tokens.table_header_fill))
            tcPr.append(_w_el("vAlign", val="center"))
            tc.append(tcPr)

            raw_txt = cs["text"]
            if isinstance(raw_txt, list):
                lines = [str(x) for x in raw_txt]
            else:
                lines = str(raw_txt).split("\n") if raw_txt else [""]

            align = cs["align"] if cs["align"] in ("center", "left", "both", "right") else "center"
            is_header_cell = bool(cs["bold"] and cs["shaded"])
            cell_style = "DFTableHeader" if is_header_cell else "DFTableCell"
            extra_bold = bool(cs["bold"] and not is_header_cell)
            jc_override = align if align != "center" else None

            for ln in lines:
                p = _w_el("p")
                pPr = _w_el("pPr")
                pPr.append(_w_el("pStyle", val=cell_style))
                if cs.get("keep_next"):
                    pPr.append(_w_el("keepNext"))
                if jc_override:
                    pPr.append(_w_el("jc", val=jc_override))
                p.append(pPr)
                if ln:
                    _add_rich_runs(ctx, p, ln, default_bold=extra_bold)
                tc.append(p)

            tr.append(tc)

        tbl.append(tr)

    return tbl


def _build_attachment_heading_node(ctx: BuildContext, text: str) -> etree._Element:
    return _make_paragraph(ctx, "DFAttachment", text)


def _build_revision_history_nodes(ctx: BuildContext, rev_spec: Dict[str, Any]) -> List[etree._Element]:
    nodes: List[etree._Element] = []
    nodes.append(_build_attachment_heading_node(ctx, "문서 변경 이력"))

    doc_no = rev_spec.get("doc_number") or "[확인 필요: 문서번호]"
    doc_title = rev_spec.get("doc_title") or "[확인 필요: 문서명]"
    total_w = ctx.tokens.content_width_dxa
    col1_w = int(round(total_w * 0.25))
    col2_w = total_w - col1_w

    meta_tbl = _w_el("tbl")
    tPr = _w_el("tblPr")
    tPr.append(_w_el("tblStyle", val="TableNormal"))
    tPr.append(_w_el("tblW", w=str(total_w), type="dxa"))
    tPr.append(_w_el("jc", val="center"))
    tPr.append(_w_el("tblLayout", type="fixed"))
    meta_tbl.append(tPr)
    tGrid = _w_el("tblGrid")
    tGrid.append(_w_el("gridCol", w=str(col1_w)))
    tGrid.append(_w_el("gridCol", w=str(col2_w)))
    meta_tbl.append(tGrid)

    def _meta_border_row(is_top: bool) -> etree._Element:
        tr = _w_el("tr")
        tc = _w_el("tc")
        tcPr = _w_el("tcPr")
        tcPr.append(_w_el("tcW", w=str(total_w), type="dxa"))
        tcPr.append(_w_el("gridSpan", val="2"))
        tcB = _w_el("tcBorders")
        tcB.append(_w_el("bottom" if is_top else "top", val="single", sz="6", space="0", color="auto"))
        tcPr.append(tcB)
        tc.append(tcPr)
        tc.append(_make_paragraph(ctx, "DFBody1", ""))
        tr.append(tc)
        return tr

    def _meta_kv_row(k: str, v: str) -> etree._Element:
        tr = _w_el("tr")
        for idx, txt in enumerate((k, v)):
            tc = _w_el("tc")
            tcPr = _w_el("tcPr")
            tcPr.append(_w_el("tcW", w=str(col1_w if idx == 0 else col2_w), type="dxa"))
            tc.append(tcPr)
            tc.append(_make_paragraph(ctx, "DFBody1", txt, jc_val="left", default_bold=True))
            tr.append(tc)
        return tr

    meta_tbl.append(_meta_border_row(True))
    meta_tbl.append(_meta_kv_row("문서번호:", doc_no))
    meta_tbl.append(_meta_kv_row("문서 명:", doc_title))
    meta_tbl.append(_meta_border_row(False))
    nodes.append(meta_tbl)
    nodes.append(_make_paragraph(ctx, "DFBody1", ""))

    entries = rev_spec.get("entries") or []
    for e_idx, ent in enumerate(entries):
        rows = [
            [
                {"text": "개정번호", "shaded": True, "bold": True},
                {"text": "시행일자", "shaded": True, "bold": True},
                {"text": "변경번호", "shaded": True, "bold": True},
                {"text": "작성자", "shaded": True, "bold": True},
            ],
            [
                {"text": ent.get("rev", "01")},
                {"text": ent.get("eff_date", "서명 페이지\n확인")},
                {"text": ent.get("change_no", "N/A")},
                {"text": ent.get("author", "")},
            ],
            [
                {"text": "항목", "shaded": True, "bold": True},
                {"text": "변경 사항", "shaded": True, "bold": True, "col_span": 2},
                {"text": "근거", "shaded": True, "bold": True},
            ],
            [
                {"text": ent.get("items", "All")},
                {"text": ent.get("summary", ""), "col_span": 2},
                {"text": ent.get("reason", "최초 작성")},
            ],
            [
                {"text": "", "shaded": True, "col_span": 4},
            ],
        ]
        nodes.append(
            _build_ooxml_table(
                ctx,
                rows,
                col_weights=[988, 1417, 1573, 5373],
                indent_level=1,
                repeat_header=False,
                has_header_row=False,
            )
        )
        if e_idx < len(entries) - 1:
            nodes.append(_make_paragraph(ctx, "DFBody1", ""))

    return nodes


def _build_canonical_toc_nodes(ctx: BuildContext) -> List[etree._Element]:
    """Emit a clean, standard 1-level TOC field using TOCHeading + TOC1 styles."""
    nodes: List[etree._Element] = [_make_paragraph(ctx, "TOCHeading", "목차")]

    p = _w_el("p")
    pPr = _w_el("pPr")
    pPr.append(_w_el("pStyle", val="TOC1"))
    p.append(pPr)

    def _run_fc(ftype: str, dirty: bool = False) -> etree._Element:
        r = _w_el("r")
        fc = _w_el("fldChar", fldCharType=ftype)
        if dirty:
            fc.set(f"{W}dirty", "true")
        r.append(fc)
        return r

    p.append(_run_fc("begin", dirty=True))
    r_instr = _w_el("r")
    it = _w_el("instrText")
    it.set(f"{{{XML_URI}}}space", "preserve")
    it.text = ' TOC \\o "1-1" \\h \\z \\u '
    r_instr.append(it)
    p.append(r_instr)
    p.append(_run_fc("separate"))

    r_ph = _w_el("r")
    t = _w_el("t")
    t.text = "목차를 업데이트하세요 (Ctrl+A 후 F9)"
    r_ph.append(t)
    p.append(r_ph)
    p.append(_run_fc("end"))
    nodes.append(p)

    pb_p = _w_el("p")
    pb_r = _w_el("r")
    pb_r.append(_w_el("br", type="page"))
    pb_p.append(pb_r)
    nodes.append(pb_p)
    return nodes


def _rebuild_clean_footnotes(tmp_dir: Path, settings_path: Path, ctx: BuildContext) -> None:
    """
    Rebuild word/footnotes.xml from scratch with only system separators (-1, 0)
    and sequential 1..N footnotes actually used in the document.
    If zero footnotes were used, remove footnotes.xml and its settings/rels/Content_Types entries.
    """
    from lxml import etree

    fn_path = tmp_dir / "word" / "footnotes.xml"
    if not ctx.fn_used:
        if fn_path.exists():
            fn_path.unlink()
        _remove_part_registration(tmp_dir, ("footnotes.xml",))
        if settings_path.exists():
            s_tree = etree.parse(str(settings_path))
            s_root = s_tree.getroot()
            changed = False
            for fp in list(s_root.findall(f"{W}footnotePr")):
                s_root.remove(fp)
                changed = True
            if changed:
                s_tree.write(str(settings_path), encoding="utf-8", xml_declaration=True)
        return

    _bootstrap_footnotes_part(tmp_dir, settings_path)
    fn_tree = etree.parse(str(fn_path))
    fn_root = fn_tree.getroot()
    for ch in list(fn_root):
        if ch.get(f"{W}type") is None:
            fn_root.remove(ch)

    for pid in sorted(ctx.fn_used.keys(), key=lambda x: int(x)):
        ftxt = ctx.fn_used[pid]["text"]
        fn_el = _w_el("footnote", id=pid)
        p = _w_el("p")
        pPr = _w_el("pPr")
        pPr.append(_w_el("pStyle", val="FootnoteText"))
        p.append(pPr)

        r_ref = _w_el("r")
        r_ref.append(_fn_ref_rpr())
        r_ref.append(_w_el("footnoteRef"))
        p.append(r_ref)

        _add_rich_runs(ctx, p, " " + ftxt, default_bold=False)
        fn_el.append(p)
        fn_root.append(fn_el)

    fn_tree.write(str(fn_path), encoding="utf-8", xml_declaration=True)


_NON_NARRATIVE_SECTION_RE = re.compile(
    r"(?:시험\s*항목|허용\s*기준|판정\s*기준|관련\s*문서|참고\s*문헌|참고\s*자료|첨부\s*문서|별첨|부록|변경\s*이력|"
    r"TEST\s*ITEMS|ACCEPTANCE\s*CRITERIA|INTERNAL\s*REFERENCES|REFERENCES|ATTACHMENT|APPENDIX|REVISION\s*HISTORY)",
    re.IGNORECASE,
)


_TABLE_CAP_HINT_RE = re.compile(r"^\[?\s*(?:표|Table)\s*\d*(?:[.:]|\s|$)", re.IGNORECASE)
_FIG_CAP_HINT_RE = re.compile(r"^\[?\s*(?:그림|도해|Figure|Fig\.?)\s*\d*(?:[.:]|\s|$)", re.IGNORECASE)


def _normalize_body_captions_and_refs(blocks: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    Ensure every table in the narrative body (before appendixes or trailing
    criteria/reference/attachment sections) has a sequential `[표 N. 제목]` caption
    immediately above it, and any figure/image has `[그림 N. 제목]` below it.
    Never conflates a figure caption with a following table caption when figures
    and tables appear back-to-back, and remaps `[표 M]` / `[그림 M]` references
    across paragraphs, Heading3/4 clauses, and bullet items when numbers shift.
    """
    from copy import deepcopy

    out: List[Dict[str, Any]] = []
    in_narrative_body = True
    tbl_idx = 0
    fig_idx = 0
    last_heading = ""
    tbl_remap: Dict[str, str] = {}
    fig_remap: Dict[str, str] = {}

    def _clean_caption_title(raw: str, kind: str) -> Tuple[Optional[str], str]:
        s = raw.strip()
        if s.startswith("[") and s.endswith("]"):
            s = s[1:-1].strip()
        m = re.match(rf"^{kind}\s*(\d+)\s*[.:]?\s*(.*)$", s)
        if m:
            rest = m.group(2).strip()
            # Strip accidental duplicate prefixes like "[표 5. 표 5. 제목]"
            rest = re.sub(rf"^(?:{kind}\s*\d+\s*[.:]\s*)+", "", rest).strip()
            return m.group(1), (rest or f"{kind} {m.group(1)}")
        return None, s

    i = 0
    while i < len(blocks):
        blk = deepcopy(blocks[i])
        btype = blk.get("type", "paragraph")

        if btype == "attachment_heading":
            in_narrative_body = False
            out.append(blk)
            i += 1
            continue

        if btype == "heading":
            lvl = int(blk.get("level", 1) or 1)
            raw_h = strip_leading_heading_number(str(blk.get("text", "")), lvl)
            if lvl == 1 and _NON_NARRATIVE_SECTION_RE.search(raw_h):
                in_narrative_body = False
            # Concise fallback title without trailing [ENGLISH] bracket
            last_heading = re.sub(r"\s*\[[^\]]+\]\s*$", "", raw_h).strip() or raw_h
            out.append(blk)
            i += 1
            continue

        should_number = blk.get("numbered")
        if should_number is None:
            should_number = in_narrative_body

        if should_number and btype == "table":
            tbl_idx += 1
            # Only consume previous caption if it is NOT a figure caption
            prev_is_table_cap = (
                bool(out)
                and out[-1].get("type") == "caption"
                and not out[-1].get("is_figure_caption")
                and not _FIG_CAP_HINT_RE.match(str(out[-1].get("text") or "").strip())
            )
            if prev_is_table_cap:
                old_num, title = _clean_caption_title(str(out[-1].get("text", "")), "표")
                if old_num and old_num != str(tbl_idx):
                    tbl_remap[old_num] = str(tbl_idx)
                out[-1]["text"] = f"[표 {tbl_idx}. {title}]"
            else:
                raw_tcap = str(blk.get("title") or last_heading or f"표 {tbl_idx}").strip()
                old_num, title = _clean_caption_title(raw_tcap, "표")
                if old_num and old_num != str(tbl_idx):
                    tbl_remap[old_num] = str(tbl_idx)
                out.append({"type": "caption", "text": f"[표 {tbl_idx}. {title}]"})
            out.append(blk)
            i += 1
            continue

        if should_number and btype in ("figure", "image"):
            fig_idx += 1
            out.append(blk)
            # Only consume following caption block if it actually belongs to this figure (NOT a following table's caption)
            next_is_fig_cap = False
            if i + 1 < len(blocks) and blocks[i + 1].get("type") == "caption":
                next_cap_raw = str(blocks[i + 1].get("text") or "").strip()
                followed_by_table = (i + 2 < len(blocks) and blocks[i + 2].get("type") == "table")
                if not _TABLE_CAP_HINT_RE.match(next_cap_raw) and (
                    bool(blocks[i + 1].get("is_figure_caption"))
                    or bool(_FIG_CAP_HINT_RE.match(next_cap_raw))
                    or not followed_by_table
                ):
                    next_is_fig_cap = True

            if next_is_fig_cap:
                old_fnum, ftitle = _clean_caption_title(str(blocks[i + 1].get("text", "")), "그림")
                if old_fnum and old_fnum != str(fig_idx):
                    fig_remap[old_fnum] = str(fig_idx)
                cap_blk = deepcopy(blocks[i + 1])
                cap_blk["text"] = f"[그림 {fig_idx}. {ftitle}]"
                cap_blk["is_figure_caption"] = True
                out.append(cap_blk)
                i += 2
            else:
                raw_cap = str(blk.get("caption") or blk.get("title") or last_heading or f"그림 {fig_idx}").strip()
                old_fnum, ftitle = _clean_caption_title(raw_cap, "그림")
                if old_fnum and old_fnum != str(fig_idx):
                    fig_remap[old_fnum] = str(fig_idx)
                out.append({"type": "caption", "text": f"[그림 {fig_idx}. {ftitle}]", "is_figure_caption": True})
                i += 1
            continue

        out.append(blk)
        i += 1

    def _remap_body_refs(pattern: str, repl_fn: Any) -> None:
        for blk in out:
            btype = blk.get("type", "paragraph")
            if btype == "paragraph" and blk.get("text"):
                blk["text"] = re.sub(pattern, repl_fn, str(blk["text"]))
            elif btype == "heading" and int(blk.get("level", 1) or 1) >= 3 and blk.get("text"):
                blk["text"] = re.sub(pattern, repl_fn, str(blk["text"]))
            elif btype == "bullets" and isinstance(blk.get("items"), list):
                blk["items"] = [re.sub(pattern, repl_fn, str(it)) for it in blk["items"]]

    if tbl_remap:
        def _repl_tbl_ref(m: re.Match) -> str:
            old_n = m.group(1)
            new_n = tbl_remap.get(old_n, old_n)
            return f"[표 {new_n}]"

        _remap_body_refs(r"\[표\s*(\d+)\]", _repl_tbl_ref)

    if fig_remap:
        def _repl_fig_ref(m: re.Match) -> str:
            old_n = m.group(1)
            new_n = fig_remap.get(old_n, old_n)
            return f"[그림 {new_n}]"

        _remap_body_refs(r"\[그림\s*(\d+)\]", _repl_fig_ref)

    return out


def _create_blank_a4_template(dst_path: Path) -> Path:
    """Create a clean A4 fallback .docx template when presets/ has no .docx files."""
    from docx import Document
    from docx.shared import Mm

    doc = Document()
    for sec in doc.sections:
        sec.page_width = Mm(210)
        sec.page_height = Mm(297)
        sec.top_margin = Mm(25)
        sec.bottom_margin = Mm(25)
        sec.left_margin = Mm(22)
        sec.right_margin = Mm(22)
    doc.save(str(dst_path))
    return dst_path


def build_docx_from_spec(
    spec: Dict[str, Any],
    output_path: Path,
    base_template_path: Optional[Path] = None,
    header_label: Optional[str] = None,
    run_word_com: bool = True,
    export_pdf_preview: bool = False,
    figure_assets: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """
    Assemble a Clean-Slate Style-First OOXML .docx inheriting page layout & headers/logos
    from base_template_path (or first .docx in presets/, or a generated blank A4 template),
    rebuild canonical styles and numbering, populate blocks/footnotes/revision history,
    run OOXML validation, and optionally invoke local MS Word COM.
    """
    from lxml import etree

    tmp_dir = Path(tempfile.mkdtemp(prefix="docuforge_docx_"))
    template_docx: Optional[Path] = (
        base_template_path if (base_template_path and base_template_path.exists()) else None
    )
    if template_docx is None:
        avail_presets = list_preset_files()
        if avail_presets:
            template_docx = PRESETS_DIR / avail_presets[0]
        else:
            template_docx = _create_blank_a4_template(tmp_dir / "_blank_fallback.docx")

    try:
        with zipfile.ZipFile(template_docx, "r") as zf:
            zf.extractall(tmp_dir)
        (tmp_dir / "_blank_fallback.docx").unlink(missing_ok=True)

        # 1. Extract design tokens & prune legacy junk parts
        tokens = extract_design_tokens(tmp_dir)
        _prune_legacy_parts(tmp_dir)

        # 2. Rebuild canonical styles.xml & numbering.xml
        styles_root = build_canonical_styles_xml(tokens)
        etree.ElementTree(styles_root).write(
            str(tmp_dir / "word" / "styles.xml"), encoding="utf-8", xml_declaration=True
        )
        _ensure_part_registered(tmp_dir, _STYLES_RELS_TYPE, "styles.xml", "/word/styles.xml", _STYLES_CONTENT_TYPE)

        num_root = build_canonical_numbering_xml(tokens)
        etree.ElementTree(num_root).write(
            str(tmp_dir / "word" / "numbering.xml"), encoding="utf-8", xml_declaration=True
        )
        _ensure_part_registered(tmp_dir, _NUM_RELS_TYPE, "numbering.xml", "/word/numbering.xml", _NUM_CONTENT_TYPE)

        valid_style_ids = {
            s.get(f"{W}styleId"): s.get(f"{W}type")
            for s in styles_root.findall(f"{W}style")
            if s.get(f"{W}styleId") and s.get(f"{W}type")
        }
        _normalize_headers_footers(tmp_dir, valid_style_ids)

        raw_spec_title = str(spec.get("document_title") or "").strip()
        doc_title = raw_spec_title or "보고서"
        include_toc = bool(spec.get("include_toc", True))
        settings_path = tmp_dir / "word" / "settings.xml"

        fn_text_map: Dict[str, str] = {}
        for fn_item in spec.get("footnotes") or []:
            lid = str(fn_item.get("id", "")).strip()
            ftxt = str(fn_item.get("text", "")).strip()
            if lid and ftxt and lid not in fn_text_map:
                fn_text_map[lid] = ftxt

        ctx = BuildContext(
            tokens=tokens,
            fn_enabled=False,
            fn_text_map=fn_text_map,
            allow_highlight=False,
        )

        # 3. Preserve exemplar header*.xml / footer*.xml layout & label; update document title cell
        #    (and label cell only when header_label is explicitly overridden)
        for hdr_file in tmp_dir.glob("word/header*.xml"):
            h_tree = etree.parse(str(hdr_file))
            h_root = h_tree.getroot()
            hdr_changed = False
            tbl = h_root.find(f".//{W}tbl")
            if tbl is not None:
                tcs = tbl.findall(f"./{W}tr/{W}tc")
                if len(tcs) >= 2:
                    ps = tcs[1].findall(f"./{W}p")
                    if header_label and len(ps) >= 1:
                        _replace_header_paragraph_text(ctx, ps[0], header_label, default_bold=False)
                        hdr_changed = True
                    if len(ps) >= 2:
                        cur_p1_txt = "".join(ps[1].itertext())
                        if raw_spec_title or "{{DOC_TITLE}}" in cur_p1_txt:
                            _replace_header_paragraph_text(ctx, ps[1], doc_title, default_bold=True)
                            hdr_changed = True
            # Replace any remaining {{DOC_TITLE}} placeholders outside standard table cell
            for p_el in h_root.findall(f".//{W}p"):
                ptxt = "".join(p_el.itertext())
                if "{{DOC_TITLE}}" in ptxt:
                    _replace_header_paragraph_text(ctx, p_el, ptxt.replace("{{DOC_TITLE}}", doc_title), default_bold=True)
                    hdr_changed = True
            if hdr_changed:
                h_tree.write(str(hdr_file), encoding="utf-8", xml_declaration=True)

        # 4. Rebuild word/document.xml body (Style-First)
        doc_xml_path = tmp_dir / "word" / "document.xml"
        doc_tree = etree.parse(str(doc_xml_path))
        doc_root = doc_tree.getroot()
        body = doc_root.find(f"./{W}body")

        sect_pr = _resolve_template_sect_pr(doc_root, tmp_dir, tokens)
        toc_nodes = _build_canonical_toc_nodes(ctx) if include_toc else []

        body.clear()
        for tn in toc_nodes:
            body.append(tn)

        ctx.fn_enabled = bool(fn_text_map)
        ctx.allow_highlight = True

        normalized_blocks = _normalize_body_captions_and_refs(spec.get("blocks") or [])
        active_heading_level = 2
        for blk in normalized_blocks:
            btype = blk.get("type", "paragraph")
            if btype == "heading":
                lvl = max(1, min(4, int(blk.get("level", 1) or 1)))
                active_heading_level = lvl
                txt = strip_leading_heading_number(blk.get("text", ""), lvl)
                h_style = {1: "Heading1", 2: "Heading2", 3: "Heading3", 4: "Heading4"}[lvl]
                if lvl == 2 and _is_prose_heading2(txt):
                    body.append(
                        _make_paragraph(
                            ctx,
                            h_style,
                            txt,
                            jc_val="both",
                            keep_next_off=True,
                            spacing_override=("80", "60"),
                            explicit_unbold=True,
                        )
                    )
                else:
                    body.append(_make_paragraph(ctx, h_style, txt))

            elif btype == "attachment_heading":
                active_heading_level = 1
                body.append(_build_attachment_heading_node(ctx, blk.get("text", "")))

            elif btype == "caption":
                if blk.get("is_figure_caption"):
                    cap_p = _w_el("p")
                    cap_pPr = _w_el("pPr")
                    # Strict _CT_PPR_ORDER: pStyle -> keepNext -> spacing -> jc
                    cap_pPr.append(_w_el("pStyle", val="DFCaption"))
                    cap_pPr.append(_w_el("keepNext", val="0"))
                    cap_pPr.append(_w_el("spacing", before="40", after="140"))
                    cap_pPr.append(_w_el("jc", val="center"))
                    cap_p.append(cap_pPr)
                    cap_txt = str(blk.get("text", ""))
                    if cap_txt:
                        _add_rich_runs(ctx, cap_p, cap_txt, default_bold=bool(blk.get("bold", False)))
                    body.append(cap_p)
                else:
                    body.append(_make_paragraph(ctx, "DFCaption", blk.get("text", ""), default_bold=bool(blk.get("bold", False))))

            elif btype == "paragraph":
                raw_ilvl = blk.get("indent_level")
                ilvl = int(raw_ilvl) if raw_ilvl is not None else active_heading_level
                p_style = (
                    "DFBody1"
                    if ilvl <= 1
                    else ("DFBody2" if ilvl == 2 else ("DFBody3" if ilvl == 3 else "DFBody4"))
                )
                body.append(
                    _make_paragraph(
                        ctx,
                        p_style,
                        blk.get("text", ""),
                        jc_val=blk.get("align"),
                        default_bold=bool(blk.get("bold", False)),
                    )
                )

            elif btype == "bullets":
                b_style = blk.get("style", "dash")
                l_style = "DFBulletDot" if b_style == "dot" else "DFBulletDash"
                num_id = "2" if b_style == "dot" else "3"
                raw_blvl = blk.get("indent_level")
                b_lvl = max(1, min(4, int(raw_blvl))) if raw_blvl is not None else active_heading_level
                num_ilvl = b_lvl - 1
                for item in blk.get("items") or []:
                    body.append(_make_paragraph(ctx, l_style, str(item), jc_val="both", num_pr=(num_ilvl, num_id)))

            elif btype == "table":
                if len(body) > 0 and body[-1].tag == f"{W}tbl":
                    body.append(_make_paragraph(ctx, "DFBody1", ""))
                has_hdr = bool(blk.get("has_header_row", False))
                body.append(
                    _build_ooxml_table(
                        ctx=ctx,
                        rows_raw=blk.get("rows") or [],
                        col_weights=blk.get("col_weights"),
                        indent_level=int(blk.get("indent_level", 2) or 2),
                        repeat_header=bool(blk.get("repeat_header", True)),
                        has_header_row=has_hdr,
                        outer_double=bool(blk.get("outer_double", False)),
                        row_heights=blk.get("row_heights"),
                    )
                )

            elif btype in ("figure", "image"):
                fig_id = str(blk.get("image_id") or "").strip()
                asset = (figure_assets or {}).get(fig_id) if fig_id else None
                raw_path = (asset or {}).get("output_path") or blk.get("image_path") or ""
                img_path = Path(str(raw_path)) if raw_path else None
                if img_path is not None and img_path.is_file():
                    w_px = int((asset or {}).get("width_px") or 0)
                    h_px = int((asset or {}).get("height_px") or 0)
                    if w_px <= 0 or h_px <= 0:
                        try:
                            from PIL import Image

                            with Image.open(img_path) as im:
                                w_px, h_px = im.size
                        except Exception:
                            w_px, h_px = 800, 500
                    r_id, media_name = _register_image_media(tmp_dir, img_path, ctx)
                    alt_desc = str(blk.get("alt") or blk.get("caption") or blk.get("title") or fig_id or "").strip()
                    body.append(_build_ooxml_figure_paragraph(ctx, r_id, media_name, w_px, h_px, alt_desc))
                else:
                    fig_desc = str(blk.get("alt") or blk.get("caption") or blk.get("title") or "그림 삽입 위치").strip()
                    body.append(_make_paragraph(ctx, "DFBody1", f"[그림 영역: {fig_desc}]", jc_val="center"))

            elif btype == "page_break":
                pb_p = _w_el("p")
                pb_r = _w_el("r")
                pb_r.append(_w_el("br", type="page"))
                pb_p.append(pb_r)
                body.append(pb_p)

        rev_hist = spec.get("revision_history")
        if rev_hist and rev_hist.get("entries"):
            for rn in _build_revision_history_nodes(ctx, rev_hist):
                body.append(rn)

        ctx.fn_enabled = False
        body.append(_make_paragraph(ctx, "DFBody1", ""))
        body.append(sect_pr)
        doc_tree.write(str(doc_xml_path), encoding="utf-8", xml_declaration=True)

        # 5. Rebuild clean footnotes (or remove if none used)
        _rebuild_clean_footnotes(tmp_dir, settings_path, ctx)

        # 6. Ensure <w:updateFields w:val="true"/> in word/settings.xml
        if settings_path.exists():
            s_tree = etree.parse(str(settings_path))
            s_root = s_tree.getroot()
            if s_root.find(f"./{W}updateFields") is None:
                _insert_setting_element(s_root, _w_el("updateFields", val="true"))
            s_tree.write(str(settings_path), encoding="utf-8", xml_declaration=True)

        # 7. Zip with forward slashes
        output_path.parent.mkdir(parents=True, exist_ok=True)
        if output_path.exists():
            output_path.unlink()

        with zipfile.ZipFile(output_path, "w", zipfile.ZIP_DEFLATED) as zout:
            for f in tmp_dir.rglob("*"):
                if f.is_file():
                    arcname = f.relative_to(tmp_dir).as_posix()
                    zout.write(f, arcname)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

    # 8. Pure-Python OOXML preflight integrity gate
    ooxml_errors = validate_docx_ooxml(output_path)
    if ooxml_errors:
        raise RuntimeError("OOXML 무결성 검증 실패: " + " | ".join(ooxml_errors[:5]))

    com_info: Dict[str, Any] = {"word_com_updated": False, "word_com_corrupt": False, "pdf_preview": None}
    if run_word_com:
        com_info = update_docx_via_word_com(output_path, export_pdf=export_pdf_preview)
        if com_info.get("word_com_corrupt"):
            raise RuntimeError(f"MS Word 파일 손상 감지: {com_info.get('word_com_error')}")
    return com_info


def update_docx_via_word_com(docx_path: Path, export_pdf: bool = False) -> Dict[str, Any]:
    """Use local MS Word COM in background to verify integrity and refresh TOC & page fields (preserving styles)."""
    info: Dict[str, Any] = {"word_com_updated": False, "word_com_corrupt": False, "pdf_preview": None}
    word = None
    try:
        import pythoncom
        import win32com.client

        pythoncom.CoInitialize()
        word = win32com.client.DispatchEx("Word.Application")
        word.Visible = False
        word.DisplayAlerts = 0
        doc = word.Documents.Open(str(docx_path.resolve()), ReadOnly=False, OpenAndRepair=False)
        doc.Fields.Update()
        for toc in doc.TablesOfContents:
            toc.Update()
        if export_pdf:
            pdf_out = docx_path.with_suffix(".pdf")
            doc.ExportAsFixedFormat(str(pdf_out.resolve()), 17)
            info["pdf_preview"] = str(pdf_out)
        doc.Save()
        doc.Close(False)
        info["word_com_updated"] = True
    except Exception as e:
        err_str = str(e)
        info["word_com_error"] = err_str
        if "-2146822496" in err_str or "손상" in err_str or "corrupt" in err_str.lower():
            info["word_com_corrupt"] = True
    finally:
        if word is not None:
            try:
                word.Quit()
            except Exception:
                pass
        try:
            import pythoncom
            pythoncom.CoUninitialize()
        except Exception:
            pass
    return info
