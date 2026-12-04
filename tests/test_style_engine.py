from __future__ import annotations

import shutil
import tempfile
import unittest
import zipfile
from pathlib import Path

from unittest.mock import patch

from lxml import etree

from app.auto_router import analyze_workspace_routing
from app.config import PRESETS_DIR
from app.docx_engine import W, _create_blank_a4_template, build_docx_from_spec
from app.ooxml_validator import audit_body_direct_formatting, validate_docx_ooxml
from app.style_builder import strip_leading_heading_number

REL_URI = "http://schemas.openxmlformats.org/package/2006/relationships"
CT_URI = "http://schemas.openxmlformats.org/package/2006/content-types"


def _make_messy_exemplar(dst_path: Path) -> None:
    """Create a synthetic messy exemplar with 50 unused styles, comments.xml, stylesWithEffects.xml, and header numPr."""
    base = PRESETS_DIR / "gc_standard_report.docx"
    tmp = Path(tempfile.mkdtemp(prefix="df_messy_"))
    try:
        if not base.exists():
            base = _create_blank_a4_template(tmp / "_synthetic_base.docx")
        with zipfile.ZipFile(base, "r") as zf:
            zf.extractall(tmp)
        (tmp / "_synthetic_base.docx").unlink(missing_ok=True)

        st_path = tmp / "word" / "styles.xml"
        st_root = etree.parse(str(st_path)).getroot()
        for i in range(50):
            s = etree.Element(f"{W}style", {f"{W}type": "paragraph", f"{W}styleId": f"JunkStyle{i}"})
            nm = etree.Element(f"{W}name", {f"{W}val": f"Junk Style {i}"})
            s.append(nm)
            s.append(etree.Element(f"{W}qFormat"))
            st_root.append(s)
        etree.ElementTree(st_root).write(str(st_path), encoding="utf-8", xml_declaration=True)

        # Add junk xml parts
        (tmp / "word" / "comments.xml").write_text(
            '<w:comments xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"/>',
            encoding="utf-8",
        )
        (tmp / "word" / "stylesWithEffects.xml").write_text(
            '<w:styles xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"/>',
            encoding="utf-8",
        )

        # Register them in rels and Content_Types
        rels_path = tmp / "word" / "_rels" / "document.xml.rels"
        r_tree = etree.parse(str(rels_path))
        r_root = r_tree.getroot()
        for idx, (rtype, tgt) in enumerate(
            (
                ("http://schemas.openxmlformats.org/officeDocument/2006/relationships/comments", "comments.xml"),
                ("http://schemas.microsoft.com/office/2007/relationships/stylesWithEffects", "stylesWithEffects.xml"),
            ),
            start=900,
        ):
            el = etree.Element(f"{{{REL_URI}}}Relationship", Id=f"rId{idx}", Type=rtype, Target=tgt)
            r_root.append(el)
        r_tree.write(str(rels_path), encoding="utf-8", xml_declaration=True)

        ct_path = tmp / "[Content_Types].xml"
        ct_tree = etree.parse(str(ct_path))
        ct_root = ct_tree.getroot()
        for pn, ct in (
            ("/word/comments.xml", "application/vnd.openxmlformats-officedocument.wordprocessingml.comments+xml"),
            ("/word/stylesWithEffects.xml", "application/vnd.ms-word.stylesWithEffects+xml"),
        ):
            ov = etree.Element(f"{{{CT_URI}}}Override", PartName=pn, ContentType=ct)
            ct_root.append(ov)
        ct_tree.write(str(ct_path), encoding="utf-8", xml_declaration=True)

        # Inject a dangling style & numPr into header1.xml if present
        for hp in (tmp / "word").glob("header*.xml"):
            ht = etree.parse(str(hp))
            hr = ht.getroot()
            for tbl in hr.findall(f".//{W}tbl"):
                tPr = tbl.find(f"{W}tblPr")
                if tPr is not None:
                    ts = tPr.find(f"{W}tblStyle")
                    if ts is None:
                        ts = etree.Element(f"{W}tblStyle")
                        tPr.insert(0, ts)
                    ts.set(f"{W}val", "NonExistentHeaderTblStyle")
            ht.write(str(hp), encoding="utf-8", xml_declaration=True)

        with zipfile.ZipFile(dst_path, "w", zipfile.ZIP_DEFLATED) as zout:
            for f in tmp.rglob("*"):
                if f.is_file():
                    zout.write(f, f.relative_to(tmp).as_posix())
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


class TestStyleEngine(unittest.TestCase):
    def test_strip_leading_heading_number_guards(self) -> None:
        self.assertEqual(strip_leading_heading_number("1. 목적 [PURPOSE]", 1), "목적 [PURPOSE]")
        self.assertEqual(strip_leading_heading_number("1.2.3 시험 조건", 3), "시험 조건")
        self.assertEqual(strip_leading_heading_number("1.2 Method Validation", 2), "Method Validation")
        # Scientific measurements must NOT be stripped
        self.assertEqual(strip_leading_heading_number("0.22 µm 필터 무결성 시험", 2), "0.22 µm 필터 무결성 시험")
        self.assertEqual(strip_leading_heading_number("1.5 L 배치 제조", 2), "1.5 L 배치 제조")
        self.assertEqual(strip_leading_heading_number("2026년 계획", 1), "2026년 계획")

    def test_clean_slate_build_from_messy_exemplar(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="df_test_out_"))
        try:
            messy = tmp / "messy.docx"
            out = tmp / "clean_out.docx"
            _make_messy_exemplar(messy)

            spec = {
                "document_title": "테스트 밸리데이션 계획서",
                "include_toc": True,
                "footnotes": [
                    {"id": "1", "text": "첫 번째 각주"},
                    {"id": "2", "text": "미사용 각주"},
                    {"id": "3", "text": "두 번째 사용 각주"},
                ],
                "blocks": [
                    {"type": "heading", "level": 1, "text": "1. 목적"},
                    {"type": "paragraph", "indent_level": 1, "text": "본문 1단{{FN:1}} 및 재인용{{FN:1}} 그리고 {{B:굵게}} 및 {{B:10^7}}."},
                    {"type": "heading", "level": 2, "text": "1.1 세부 범위"},
                    {"type": "paragraph", "indent_level": 2, "text": "본문 2단{{FN:3}} [확인 필요: 수치]"},
                    {"type": "heading", "level": 3, "text": "1.1.1 0.22 µm 필터 조건"},
                    {"type": "bullets", "style": "dot", "items": ["항목 A", "항목 B"]},
                    {
                        "type": "table",
                        "indent_level": 2,
                        "has_header_row": True,
                        "rows": [["항목", "기준"], ["pH", "6.4 ~ 7.2"]],
                    },
                ],
            }

            build_docx_from_spec(spec, out, base_template_path=messy, run_word_com=False)

            self.assertEqual(validate_docx_ooxml(out), [])
            self.assertEqual(audit_body_direct_formatting(out), [])

            with zipfile.ZipFile(out, "r") as zf:
                names = set(zf.namelist())
                self.assertNotIn("word/comments.xml", names)
                self.assertNotIn("word/stylesWithEffects.xml", names)

                st_root = etree.fromstring(zf.read("word/styles.xml"))
                styles = st_root.findall(f"{W}style")
                qformats = [s.get(f"{W}styleId") for s in styles if s.find(f"{W}qFormat") is not None]
                self.assertEqual(len(qformats), 14)
                self.assertLessEqual(len(styles), 26)

                doc_root = etree.fromstring(zf.read("word/document.xml"))
                instrs = [el.text for el in doc_root.findall(f".//{W}instrText") if el.text]
                flds = [el.get(f"{W}instr") or "" for el in doc_root.findall(f".//{W}fldSimple")]
                self.assertTrue(any('TOC \\o "1-1" \\h \\z \\u' in t for t in instrs))
                self.assertTrue(any("NOTEREF _RefFN1" in t for t in flds))

                fn_root = etree.fromstring(zf.read("word/footnotes.xml"))
                fn_ids = [fn.get(f"{W}id") for fn in fn_root.findall(f"{W}footnote")]
                # Only system (-1, 0) + sequentially allocated (1, 2)
                self.assertEqual(fn_ids, ["-1", "0", "1", "2"])

                # Header tblStyle must be remapped to TableNormal (no borders added)
                for hp in [n for n in names if n.startswith("word/header") and n.endswith(".xml")]:
                    hr = etree.fromstring(zf.read(hp))
                    for ts in hr.findall(f".//{W}tblStyle"):
                        self.assertEqual(ts.get(f"{W}val"), "TableNormal")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_zero_footnotes_removes_part_and_settings(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="df_test_nofn_"))
        try:
            out = tmp / "nofn.docx"
            spec = {
                "document_title": "각주 없는 문서",
                "include_toc": False,
                "footnotes": [{"id": "1", "text": "본문에서 미참조"}],
                "blocks": [{"type": "heading", "level": 1, "text": "개요"}, {"type": "paragraph", "indent_level": 1, "text": "내용"}],
            }
            build_docx_from_spec(spec, out, run_word_com=False)
            self.assertEqual(validate_docx_ooxml(out), [])
            with zipfile.ZipFile(out, "r") as zf:
                self.assertNotIn("word/footnotes.xml", set(zf.namelist()))
                s_root = etree.fromstring(zf.read("word/settings.xml"))
                self.assertIsNone(s_root.find(f"{W}footnotePr"))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_blank_fallback_when_presets_dir_empty(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="df_test_nopreset_"))
        empty_presets = tmp / "empty_presets"
        empty_presets.mkdir(parents=True, exist_ok=True)
        try:
            out = tmp / "fallback.docx"
            spec = {
                "document_title": "빈 프리셋 폴백 문서",
                "include_toc": False,
                "blocks": [
                    {"type": "heading", "level": 1, "text": "개요"},
                    {"type": "paragraph", "indent_level": 1, "text": "프리셋 폴더가 비어 있어도 생성되어야 함"},
                ],
            }
            with patch("app.config.PRESETS_DIR", empty_presets), patch("app.docx_engine.PRESETS_DIR", empty_presets):
                build_docx_from_spec(spec, out, base_template_path=None, run_word_com=False)
            self.assertTrue(out.exists())
            self.assertEqual(validate_docx_ooxml(out), [])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_auto_router_user_preset_selection_and_missing(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="df_test_router_preset_"))
        try:
            custom_preset = _create_blank_a4_template(tmp / "my_custom_report.docx")
            with patch("app.config.PRESETS_DIR", tmp):
                # 1. Preset ON with valid file -> user_preset
                r_on = analyze_workspace_routing(
                    source_files=[{"filename": "raw.pdf", "ext": ".pdf"}],
                    exemplar_files=[],
                    target_draft_files=[],
                    reference_files=[],
                    preset_enabled=True,
                    preset_filename=custom_preset.name,
                )
                self.assertEqual(r_on["style_source"]["type"], "user_preset")
                self.assertEqual(r_on["style_source"]["filename"], "my_custom_report.docx")
                self.assertEqual(Path(r_on["style_source"]["path"]), custom_preset)

                # 2. Preset OFF & no exemplar/target -> preset_missing
                r_missing = analyze_workspace_routing(
                    source_files=[{"filename": "raw.pdf", "ext": ".pdf"}],
                    exemplar_files=[],
                    target_draft_files=[],
                    reference_files=[],
                    preset_enabled=False,
                    preset_filename="",
                )
                self.assertEqual(r_missing["style_source"]["type"], "preset_missing")
                self.assertIsNone(r_missing["style_source"]["path"])

                # 3. Exemplar present & Preset OFF -> exemplar_docx
                r_ex = analyze_workspace_routing(
                    source_files=[{"filename": "raw.pdf", "ext": ".pdf"}],
                    exemplar_files=[{"filename": "ex.docx", "ext": ".docx", "path": str(custom_preset)}],
                    target_draft_files=[],
                    reference_files=[],
                    preset_enabled=False,
                    preset_filename=custom_preset.name,
                )
                self.assertEqual(r_ex["style_source"]["type"], "exemplar_docx")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
