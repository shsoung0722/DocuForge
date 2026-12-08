from __future__ import annotations

import posixpath
import zipfile
from pathlib import Path
from typing import Dict, List, Set, Tuple

from lxml import etree

W_URI = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
R_URI = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
A_URI = "http://schemas.openxmlformats.org/drawingml/2006/main"
WP_URI = "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"
W = f"{{{W_URI}}}"

# ECMA-376 canonical element orderings for common WordprocessingML complex types.
# Only elements inside W_URI are checked for relative order; extension tags (w14/w15/w16/mc) are skipped.
_CT_PPR_ORDER: Tuple[str, ...] = (
    "pStyle",
    "keepNext",
    "keepLines",
    "pageBreakBefore",
    "framePr",
    "widowControl",
    "numPr",
    "suppressLineNumbers",
    "pBdr",
    "shd",
    "tabs",
    "suppressAutoHyphens",
    "kinsoku",
    "wordWrap",
    "overflowPunct",
    "topLinePunct",
    "autoSpaceDE",
    "autoSpaceDN",
    "bidi",
    "adjustRightInd",
    "snapToGrid",
    "spacing",
    "ind",
    "contextualSpacing",
    "mirrorIndents",
    "suppressOverlap",
    "jc",
    "textDirection",
    "textAlignment",
    "textboxTightWrap",
    "outlineLvl",
    "divId",
    "cnfStyle",
    "rPr",
    "sectPr",
    "pPrChange",
)

_CT_RPR_ORDER: Tuple[str, ...] = (
    "rStyle",
    "rFonts",
    "b",
    "bCs",
    "i",
    "iCs",
    "caps",
    "smallCaps",
    "strike",
    "dstrike",
    "outline",
    "shadow",
    "emboss",
    "imprint",
    "noProof",
    "snapToGrid",
    "vanish",
    "webHidden",
    "color",
    "spacing",
    "w",
    "kern",
    "position",
    "sz",
    "szCs",
    "highlight",
    "u",
    "effect",
    "bdr",
    "shd",
    "fitText",
    "vertAlign",
    "rtl",
    "cs",
    "em",
    "lang",
    "eastAsianLayout",
    "specVanish",
    "oMath",
    "rPrChange",
)

_CT_SETTINGS_ORDER: Tuple[str, ...] = (
    "writeProtection",
    "view",
    "zoom",
    "removePersonalInformation",
    "removeDateAndTime",
    "doNotDisplayPageBoundaries",
    "displayBackgroundShape",
    "printPostScriptOverText",
    "printFractionalCharacterWidth",
    "printFormsData",
    "embedTrueTypeFonts",
    "embedSystemFonts",
    "saveSubsetFonts",
    "saveFormsData",
    "mirrorMargins",
    "alignBordersAndEdges",
    "bordersDoNotSurroundHeader",
    "bordersDoNotSurroundFooter",
    "gutterAtTop",
    "hideSpellingErrors",
    "hideGrammaticalErrors",
    "activeWritingStyle",
    "proofState",
    "formsDesign",
    "attachedTemplate",
    "linkStyles",
    "stylePaneFormatFilter",
    "stylePaneSortMethod",
    "documentType",
    "mailMerge",
    "revisionView",
    "trackRevisions",
    "doNotTrackMoves",
    "doNotTrackFormatting",
    "documentProtection",
    "autoFormatOverride",
    "styleLockTheme",
    "styleLockQFSet",
    "defaultTabStop",
    "autoHyphenation",
    "consecutiveHyphenLimit",
    "hyphenationZone",
    "doNotHyphenateCaps",
    "showEnvelope",
    "summaryLength",
    "clickAndTypeStyle",
    "defaultTableStyle",
    "evenAndOddHeaders",
    "bookFoldRevPrinting",
    "bookFoldPrinting",
    "bookFoldPrintingSheets",
    "drawingGridHorizontalSpacing",
    "drawingGridVerticalSpacing",
    "displayHorizontalDrawingGridEvery",
    "displayVerticalDrawingGridEvery",
    "doNotUseMarginsForDrawingGridOrigin",
    "drawingGridHorizontalOrigin",
    "drawingGridVerticalOrigin",
    "doNotShadeFormData",
    "punctuationKerning",
    "characterSpacingControl",
    "printTwoOnOne",
    "strictFirstAndLastChars",
    "noLineBreaksAfter",
    "noLineBreaksBefore",
    "savePreviewPicture",
    "doNotValidateAgainstSchema",
    "saveInvalidXml",
    "ignoreMixedContent",
    "alwaysShowPlaceholderText",
    "doNotDemarcateInvalidXml",
    "saveXmlDataOnly",
    "useXSLTWhenSaving",
    "saveThroughXslt",
    "showXMLTags",
    "alwaysMergeEmptyNamespace",
    "updateFields",
    "hdrShapeDefaults",
    "footnotePr",
    "endnotePr",
    "compat",
    "docVars",
    "rsids",
    "uiCompat97To2003",
    "attachedSchema",
    "themeFontLang",
    "clrSchemeMapping",
    "doNotIncludeSubdocsInStats",
    "doNotAutoCompressPictures",
    "compatSetting",
    "rsidRoot",
    "shapeDefaults",
    "decimalSymbol",
    "listSeparator",
)

_CT_TBLPR_ORDER: Tuple[str, ...] = (
    "tblStyle",
    "tblpPr",
    "tblOverlap",
    "bidiVisual",
    "tblStyleRowBandSize",
    "tblStyleColBandSize",
    "tblW",
    "jc",
    "tblCellSpacing",
    "tblInd",
    "tblBorders",
    "shd",
    "tblLayout",
    "tblCellMar",
    "tblLook",
    "tblCaption",
    "tblDescription",
    "tblPrChange",
)

_CT_TCPR_ORDER: Tuple[str, ...] = (
    "cnfStyle",
    "tcW",
    "gridSpan",
    "hMerge",
    "vMerge",
    "tcBorders",
    "shd",
    "noWrap",
    "tcMar",
    "textDirection",
    "tcFitText",
    "vAlign",
    "hideMark",
    "headers",
    "cellIns",
    "cellDel",
    "cellMerge",
    "tcPrChange",
)

_PPR_IDX = {name: i for i, name in enumerate(_CT_PPR_ORDER)}
_RPR_IDX = {name: i for i, name in enumerate(_CT_RPR_ORDER)}
_SETTINGS_IDX = {name: i for i, name in enumerate(_CT_SETTINGS_ORDER)}
_TBLPR_IDX = {name: i for i, name in enumerate(_CT_TBLPR_ORDER)}
_TCPR_IDX = {name: i for i, name in enumerate(_CT_TCPR_ORDER)}
_CT_STYLE_ORDER: Tuple[str, ...] = (
    "name",
    "aliases",
    "basedOn",
    "next",
    "link",
    "autoRedefine",
    "hidden",
    "uiPriority",
    "semiHidden",
    "unhideWhenUsed",
    "qFormat",
    "locked",
    "personal",
    "personalCompose",
    "personalReply",
    "rsid",
    "pPr",
    "rPr",
    "tblPr",
    "trPr",
    "tcPr",
    "tblStylePr",
)
_CT_SECTPR_ORDER: Tuple[str, ...] = (
    "footnotePr",
    "endnotePr",
    "type",
    "pgSz",
    "pgMar",
    "paperSrc",
    "pgBorders",
    "lnNumType",
    "pgNumType",
    "cols",
    "formProt",
    "vAlign",
    "noEndnote",
    "titlePg",
    "textDirection",
    "bidi",
    "rtlGutter",
    "docGrid",
    "printerSettings",
    "sectPrChange",
)
_SECTPR_IDX: Dict[str, int] = {
    "headerReference": 0,
    "footerReference": 0,
    **{name: i + 1 for i, name in enumerate(_CT_SECTPR_ORDER)},
}
_STYLE_IDX = {name: i for i, name in enumerate(_CT_STYLE_ORDER)}


def _check_w_order(el: etree._Element, order_map: Dict[str, int], ctx_label: str, errors: List[str], limit: int = 3) -> None:
    last_idx = -1
    last_tag = ""
    found = 0
    for ch in el:
        if not isinstance(ch.tag, str) or not ch.tag.startswith(W):
            continue
        local = ch.tag[len(W):]
        idx = order_map.get(local)
        if idx is None:
            continue
        if idx < last_idx:
            errors.append(f"{ctx_label} 자식 요소 순서 위반: <w:{local}>가 <w:{last_tag}> 뒤에 위치함")
            found += 1
            if found >= limit:
                return
        else:
            last_idx = idx
            last_tag = local


def validate_docx_ooxml(docx_path: Path) -> List[str]:
    """
    Pure-Python preflight OOXML validator (<50ms).
    Returns a list of human-readable error strings (empty list == valid).
    """
    errors: List[str] = []
    if not docx_path.exists():
        return [f"파일이 존재하지 않습니다: {docx_path}"]

    try:
        zf = zipfile.ZipFile(docx_path, "r")
    except Exception as exc:
        return [f"ZIP 아카이브 손상: {exc}"]

    with zf:
        names = set(zf.namelist())
        for req in ("word/document.xml", "word/styles.xml", "[Content_Types].xml", "word/_rels/document.xml.rels"):
            if req not in names:
                errors.append(f"필수 OOXML 파트 누락: {req}")
        if errors:
            return errors

        # 1. XML well-formedness across all XML / rels parts
        parsed: Dict[str, etree._Element] = {}
        for nm in sorted(names):
            if nm.endswith(".xml") or nm.endswith(".rels"):
                try:
                    parsed[nm] = etree.fromstring(zf.read(nm))
                except Exception as exc:
                    errors.append(f"XML 파싱 오류 ({nm}): {exc}")
        if errors:
            return errors

        doc_root = parsed["word/document.xml"]
        styles_root = parsed["word/styles.xml"]

        # 2. Check settings.xml CT_Settings order + w14/w15 trailing placement
        settings_root = parsed.get("word/settings.xml")
        if settings_root is not None:
            _check_w_order(settings_root, _SETTINGS_IDX, "word/settings.xml", errors)
            saw_doc_id = False
            for ch in settings_root:
                if not isinstance(ch.tag, str):
                    continue
                if ch.tag.endswith("}docId"):
                    saw_doc_id = True
                elif saw_doc_id and ch.tag.startswith(W):
                    local = ch.tag[len(W):]
                    errors.append(f"word/settings.xml 순서 위반: <w:{local}>가 w14/w15:docId 뒤에 위치함")

        # 3. Check element ordering in document.xml (pPr, rPr, tblPr, tcPr)
        for pPr in doc_root.findall(f".//{W}pPr"):
            _check_w_order(pPr, _PPR_IDX, "document.xml <w:pPr>", errors, limit=1)
            if len(errors) > 15:
                break
        for rPr in doc_root.findall(f".//{W}rPr"):
            _check_w_order(rPr, _RPR_IDX, "document.xml <w:rPr>", errors, limit=1)
            if len(errors) > 20:
                break
        for sectPr in doc_root.findall(f".//{W}sectPr"):
            _check_w_order(sectPr, _SECTPR_IDX, "document.xml <w:sectPr>", errors, limit=2)
        body = doc_root.find(f"{W}body")
        if body is not None:
            for tbl in body.findall(f"./{W}tbl"):
                tblPr = tbl.find(f"./{W}tblPr")
                if tblPr is not None:
                    _check_w_order(tblPr, _TBLPR_IDX, "document.xml <w:tblPr>", errors, limit=1)
                for tcPr in tbl.findall(f"./{W}tr/{W}tc/{W}tcPr"):
                    _check_w_order(tcPr, _TCPR_IDX, "document.xml <w:tcPr>", errors, limit=1)
                    if len(errors) > 25:
                        break

        # 4. Footnote integrity
        reserved_fn_ids: Set[str] = {"-1", "0"}
        if settings_root is not None:
            fn_pr = settings_root.find(f"{W}footnotePr")
            if fn_pr is not None:
                for fn in fn_pr.findall(f"{W}footnote"):
                    fid = fn.get(f"{W}id")
                    if fid is not None:
                        reserved_fn_ids.add(fid)

        fn_root = parsed.get("word/footnotes.xml")
        defined_fn_ids: Set[str] = set()
        if fn_root is not None:
            for fn in fn_root.findall(f"{W}footnote"):
                fid = fn.get(f"{W}id")
                if fid is None:
                    continue
                defined_fn_ids.add(fid)
                if fn.get(f"{W}type") is not None:
                    reserved_fn_ids.add(fid)
                else:
                    try:
                        if int(fid) <= 0:
                            reserved_fn_ids.add(fid)
                    except ValueError:
                        pass

        seen_fn_refs: Set[str] = set()
        for fnr in doc_root.findall(f".//{W}footnoteReference"):
            fid = fnr.get(f"{W}id")
            if not fid:
                errors.append("document.xml에 id 없는 <w:footnoteReference> 존재")
                continue
            if fn_root is None:
                errors.append(f"document.xml이 각주 id={fid!r}를 참조하지만 word/footnotes.xml이 없음")
                continue
            if fid not in defined_fn_ids:
                errors.append(f"document.xml이 존재하지 않는 각주 id={fid!r}를 참조함")
            if fid in reserved_fn_ids:
                errors.append(f"각주 id={fid!r} 충돌: settings/footnotes의 시스템 예약 ID를 본문 footnoteReference가 사용함")
            if fid in seen_fn_refs:
                errors.append(f"각주 id={fid!r}가 본문에서 2회 이상 footnoteReference로 중복 참조됨")
            seen_fn_refs.add(fid)

        # 5. Style existence, internal consistency & w:type match across document, footnotes, headers, footers
        style_types: Dict[str, str] = {}
        based_on_map: Dict[str, str] = {}
        for s in styles_root.findall(f"{W}style"):
            sid = s.get(f"{W}styleId")
            stype = s.get(f"{W}type")
            if sid and stype:
                style_types[sid] = stype
            _check_w_order(s, _STYLE_IDX, f"styles.xml <w:style id={sid!r}>", errors, limit=1)
            sp_pr = s.find(f"{W}pPr")
            if sp_pr is not None:
                _check_w_order(sp_pr, _PPR_IDX, f"styles.xml {sid} <w:pPr>", errors, limit=1)
            sr_pr = s.find(f"{W}rPr")
            if sr_pr is not None:
                _check_w_order(sr_pr, _RPR_IDX, f"styles.xml {sid} <w:rPr>", errors, limit=1)
            st_pr = s.find(f"{W}tblPr")
            if st_pr is not None:
                _check_w_order(st_pr, _TBLPR_IDX, f"styles.xml {sid} <w:tblPr>", errors, limit=1)

        for s in styles_root.findall(f"{W}style"):
            sid = s.get(f"{W}styleId") or ""
            for ref_tag in ("basedOn", "next", "link"):
                ref_el = s.find(f"{W}{ref_tag}")
                if ref_el is not None:
                    rval = ref_el.get(f"{W}val")
                    if rval and rval not in style_types:
                        errors.append(f"styles.xml {sid}: 존재하지 않는 <w:{ref_tag} w:val={rval!r}/>")
                    if ref_tag == "basedOn" and rval:
                        based_on_map[sid] = rval

        for sid in based_on_map:
            seen_chain: Set[str] = set()
            cur: str | None = sid
            while cur and cur in based_on_map:
                if cur in seen_chain:
                    errors.append(f"styles.xml: basedOn 순환 참조 감지 ({sid})")
                    break
                seen_chain.add(cur)
                cur = based_on_map.get(cur)

        xml_targets: List[Tuple[str, etree._Element]] = [("word/document.xml", doc_root)]
        if fn_root is not None:
            xml_targets.append(("word/footnotes.xml", fn_root))
        for nm, rt in parsed.items():
            if (nm.startswith("word/header") or nm.startswith("word/footer")) and nm.endswith(".xml"):
                xml_targets.append((nm, rt))

        reported_style_errs: Set[Tuple[str, str, str]] = set()
        for part_name, root_el in xml_targets:
            for tag_local, expected_type in (("pStyle", "paragraph"), ("rStyle", "character"), ("tblStyle", "table")):
                for el in root_el.findall(f".//{W}{tag_local}"):
                    val = el.get(f"{W}val")
                    if not val:
                        continue
                    actual = style_types.get(val)
                    if actual is None:
                        key = (part_name, tag_local, val)
                        if key not in reported_style_errs:
                            reported_style_errs.add(key)
                            errors.append(f"{part_name}: 존재하지 않는 스타일 참조 <w:{tag_local} w:val={val!r}/>")
                    elif actual != expected_type:
                        key = (part_name, tag_local, val)
                        if key not in reported_style_errs:
                            reported_style_errs.add(key)
                            errors.append(
                                f"{part_name}: 스타일 타입 불일치 <w:{tag_local} w:val={val!r}/> "
                                f"(기대: {expected_type}, 실제: {actual})"
                            )

        # 6. numbering.xml numId check across document, styles, headers, footers
        num_root = parsed.get("word/numbering.xml")
        if num_root is not None:
            valid_num_ids = {n.get(f"{W}numId") for n in num_root.findall(f"{W}num") if n.get(f"{W}numId")}
            num_targets: List[Tuple[str, etree._Element]] = [
                ("word/document.xml", doc_root),
                ("word/styles.xml", styles_root),
            ]
            for nm, rt in parsed.items():
                if (nm.startswith("word/header") or nm.startswith("word/footer")) and nm.endswith(".xml"):
                    num_targets.append((nm, rt))
            for part_nm, root_el in num_targets:
                for np_el in root_el.findall(f".//{W}numPr/{W}numId"):
                    nid = np_el.get(f"{W}val")
                    if nid and nid != "0" and nid not in valid_num_ids:
                        errors.append(f"{part_nm}: numbering.xml에 없는 numId={nid!r} 참조")

        # 6b. Package cross-check: document.xml.rels & [Content_Types].xml <-> ZIP entries
        rels_root = parsed.get("word/_rels/document.xml.rels")
        if rels_root is not None:
            for rel in rels_root:
                if rel.get("TargetMode") == "External":
                    continue
                tgt = rel.get("Target") or ""
                if not tgt:
                    continue
                norm_tgt = tgt.lstrip("/") if tgt.startswith("/") else posixpath.normpath(posixpath.join("word", tgt))
                if norm_tgt not in names:
                    errors.append(f"document.xml.rels: 누락된 대상 파트 참조 Target={tgt!r} ({norm_tgt})")

        ct_root = parsed.get("[Content_Types].xml")
        if ct_root is not None:
            for ov in ct_root:
                if isinstance(ov.tag, str) and ov.tag.endswith("}Override"):
                    pn = (ov.get("PartName") or "").lstrip("/")
                    if pn and pn not in names:
                        errors.append(f"[Content_Types].xml: 존재하지 않는 Override PartName={pn!r}")

        # 6c. Drawing / Image relationship, media size, Content_Types extension, & unique docPr/@id
        rels_map: Dict[str, Tuple[str, str]] = {}
        if rels_root is not None:
            for rel in rels_root:
                rid = rel.get("Id")
                if rid:
                    rels_map[rid] = (rel.get("Type") or "", rel.get("Target") or "")

        default_exts: Set[str] = set()
        override_parts: Set[str] = set()
        if ct_root is not None:
            for el in ct_root:
                if not isinstance(el.tag, str):
                    continue
                if el.tag.endswith("}Default"):
                    ext_val = (el.get("Extension") or "").strip().lower()
                    if ext_val:
                        default_exts.add(ext_val)
                elif el.tag.endswith("}Override"):
                    pn_val = (el.get("PartName") or "").lstrip("/").lower()
                    if pn_val:
                        override_parts.add(pn_val)

        for ref_local, expected_rel_suffix in (("headerReference", "/header"), ("footerReference", "/footer")):
            for href in doc_root.findall(f".//{W}{ref_local}"):
                ref_rid = href.get(f"{{{R_URI}}}id")
                if not ref_rid:
                    errors.append(f"document.xml: r:id 없는 <w:{ref_local}> 존재")
                    continue
                if ref_rid not in rels_map:
                    errors.append(f"document.xml: <w:{ref_local} r:id={ref_rid!r}> 관계 ID가 document.xml.rels에 없음")
                    continue
                rel_type, rel_tgt = rels_map[ref_rid]
                if not rel_type.endswith(expected_rel_suffix):
                    errors.append(f"document.xml.rels {ref_rid}: <w:{ref_local}> 관계 타입 불일치 ({rel_type!r})")
                norm_tgt = rel_tgt.lstrip("/") if rel_tgt.startswith("/") else posixpath.normpath(posixpath.join("word", rel_tgt))
                if norm_tgt not in names:
                    errors.append(f"document.xml: <w:{ref_local}> 대상 파트 누락 {norm_tgt!r} (rId={ref_rid!r})")

        for blip in doc_root.findall(f".//{{{A_URI}}}blip"):
            embed_rid = blip.get(f"{{{R_URI}}}embed")
            if not embed_rid:
                continue
            if embed_rid not in rels_map:
                errors.append(f"document.xml: <a:blip r:embed={embed_rid!r}> 관계 ID가 document.xml.rels에 없음")
                continue
            rel_type, rel_tgt = rels_map[embed_rid]
            if not rel_type.endswith("/image"):
                errors.append(f"document.xml.rels {embed_rid}: 이미지 관계 타입 아님 ({rel_type!r})")
            norm_tgt = rel_tgt.lstrip("/") if rel_tgt.startswith("/") else posixpath.normpath(posixpath.join("word", rel_tgt))
            if norm_tgt not in names:
                errors.append(f"document.xml: 이미지 파일 누락 {norm_tgt!r} (rId={embed_rid!r})")
                continue
            if zf.getinfo(norm_tgt).file_size <= 0:
                errors.append(f"document.xml: 0바이트 손상 이미지 파일 {norm_tgt!r}")
            ext_lower = posixpath.splitext(norm_tgt)[1].lstrip(".").lower()
            if ext_lower and ext_lower not in default_exts and norm_tgt.lower() not in override_parts:
                errors.append(f"[Content_Types].xml: 이미지 확장자 .{ext_lower} Default/Override 미등록 ({norm_tgt})")

        seen_doc_pr_ids: Set[str] = set()
        for doc_pr in doc_root.findall(f".//{{{WP_URI}}}docPr"):
            dp_id = (doc_pr.get("id") or "").strip()
            if not dp_id or not dp_id.isdigit():
                errors.append(f"document.xml: 유효하지 않은 <wp:docPr id={dp_id!r}>")
                continue
            if dp_id in seen_doc_pr_ids:
                errors.append(f"document.xml: 중복 <wp:docPr id={dp_id!r}>")
                break
            seen_doc_pr_ids.add(dp_id)

        # 7. Bookmark pairing & uniqueness
        bm_starts: List[str] = []
        bm_ends: Set[str] = set()
        for bs in doc_root.findall(f".//{W}bookmarkStart"):
            bid = bs.get(f"{W}id")
            if bid is not None:
                bm_starts.append(bid)
        for be in doc_root.findall(f".//{W}bookmarkEnd"):
            bid = be.get(f"{W}id")
            if bid is not None:
                bm_ends.add(bid)

        seen_bm: Set[str] = set()
        for bid in bm_starts:
            if bid in seen_bm:
                errors.append(f"중복 bookmarkStart id={bid!r}")
                break
            seen_bm.add(bid)
        if set(bm_starts) != bm_ends:
            errors.append(
                f"bookmarkStart/bookmarkEnd 짝 불일치 (미닫힘={sorted(set(bm_starts) - bm_ends)[:5]}, "
                f"고아끝={sorted(bm_ends - set(bm_starts))[:5]})"
            )

        # 8. fldChar stack balance
        depth = 0
        for fc in doc_root.findall(f".//{W}fldChar"):
            ftype = fc.get(f"{W}fldCharType")
            if ftype == "begin":
                depth += 1
            elif ftype == "end":
                depth -= 1
                if depth < 0:
                    errors.append("fldChar 스택 언더플로우: 대응하는 begin 없이 end 등장")
                    break
        if depth > 0:
            errors.append(f"fldChar 닫히지 않은 begin 존재 (잔여 깊이={depth})")

        # 9. Body table gridCol / gridSpan consistency & <w:tc> has <w:p>
        if body is not None:
            for ti, tbl in enumerate(body.findall(f"./{W}tbl")):
                grid_cols = len(tbl.findall(f"./{W}tblGrid/{W}gridCol"))
                if grid_cols <= 0:
                    errors.append(f"본문 표 #{ti+1}: tblGrid/gridCol이 비어 있음")
                    continue
                for ri, tr in enumerate(tbl.findall(f"./{W}tr")):
                    tr_pr = tr.find(f"./{W}trPr")
                    row_span_sum = 0
                    if tr_pr is not None:
                        gb = tr_pr.find(f"./{W}gridBefore")
                        ga = tr_pr.find(f"./{W}gridAfter")
                        if gb is not None and gb.get(f"{W}val"):
                            row_span_sum += int(gb.get(f"{W}val"))
                        if ga is not None and ga.get(f"{W}val"):
                            row_span_sum += int(ga.get(f"{W}val"))
                    for tc in tr.findall(f"./{W}tc"):
                        if tc.find(f"./{W}p") is None and tc.find(f"./{W}tbl") is None:
                            errors.append(f"본문 표 #{ti+1} {ri+1}행: <w:p> 없는 빈 <w:tc> 존재")
                        gs = tc.find(f"./{W}tcPr/{W}gridSpan")
                        row_span_sum += int(gs.get(f"{W}val")) if (gs is not None and gs.get(f"{W}val")) else 1
                    if row_span_sum != grid_cols:
                        errors.append(
                            f"본문 표 #{ti+1} {ri+1}행 열 수 불일치: gridCol={grid_cols}, 행 gridSpan 합={row_span_sum}"
                        )
                        break

    return errors


def audit_body_direct_formatting(docx_path: Path) -> List[str]:
    """
    Audit word/document.xml & word/footnotes.xml runs for unexpected direct formatting
    (`w:rFonts` or `w:sz`/`w:szCs` overrides) that would break Word style inheritance.
    """
    issues: List[str] = []
    if not docx_path.exists():
        return [f"파일이 존재하지 않습니다: {docx_path}"]
    with zipfile.ZipFile(docx_path, "r") as zf:
        for part in ("word/document.xml", "word/footnotes.xml"):
            if part not in zf.namelist():
                continue
            root = etree.fromstring(zf.read(part))
            for idx, rPr in enumerate(root.findall(f".//{W}r/{W}rPr")):
                if rPr.find(f"{W}rFonts") is not None:
                    issues.append(f"{part} run #{idx+1}: 직접 서식 <w:rFonts> 포함")
                    break
                if rPr.find(f"{W}sz") is not None or rPr.find(f"{W}szCs") is not None:
                    issues.append(f"{part} run #{idx+1}: 직접 서식 <w:sz> 포함")
                    break
    return issues
