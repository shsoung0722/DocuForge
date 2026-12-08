from __future__ import annotations

import io
import json
import shutil
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pymupdf
from lxml import etree
from PIL import Image, ImageDraw

from app import large_source, orchestrator
from app.docx_engine import A_URI, R_URI, W_URI, WP_URI, build_docx_from_spec
from app.main import GenerateRequest
from app.ooxml_validator import audit_body_direct_formatting, validate_docx_ooxml
from app.parser import parse_document_full


def _make_image_file(path: Path, width: int, height: int, fmt: str = "PNG", color: tuple[int, int, int] = (210, 230, 250)) -> Path:
    img = Image.new("RGB", (width, height), color)
    draw = ImageDraw.Draw(img)
    draw.rectangle([10, 10, width - 10, height - 10], outline=(10, 60, 150), width=4)
    img.save(path, format=fmt)
    return path


def _make_sample_pdf_with_figures(pdf_path: Path) -> None:
    buf1 = io.BytesIO()
    img1 = Image.new("RGB", (600, 360), (220, 235, 250))
    ImageDraw.Draw(img1).rectangle([20, 20, 580, 340], outline=(0, 80, 160), width=5)
    img1.save(buf1, format="PNG")

    buf2 = io.BytesIO()
    img2 = Image.new("RGB", (500, 400), (245, 235, 220))
    ImageDraw.Draw(img2).rectangle([20, 20, 480, 380], outline=(160, 60, 0), width=5)
    img2.save(buf2, format="PNG")

    doc = pymupdf.open()
    p1 = doc.new_page(width=595, height=842)
    p1.insert_text((70, 110), "1. Equipment Overview", fontsize=13)
    p1.insert_image(pymupdf.Rect(100, 150, 490, 380), stream=buf1.getvalue())
    p1.insert_text((100, 405), "Figure 1: Isolator Main Layout", fontsize=10)
    p1.insert_text((70, 450), "Nominal airflow velocity 0.45 m/s and pressure 58 Pa.", fontsize=10)

    p2 = doc.new_page(width=595, height=842)
    p2.insert_text((70, 110), "2. HMI Screen Operation", fontsize=13)
    p2.insert_image(pymupdf.Rect(110, 150, 470, 430), stream=buf2.getvalue())
    p2.insert_text((110, 455), "Figure 2: Mode Selection Screen", fontsize=10)
    doc.save(pdf_path)
    doc.close()


class FigureDocxPipelineTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="df_figpipe_"))
        self.out_dir = self.tmp / "out"
        self.out_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_docx_native_figure_embedding_passes_ooxml_validator_and_direct_fmt_audit(self) -> None:
        img1 = _make_image_file(self.tmp / "fig1.png", 900, 500, fmt="PNG")
        img2 = _make_image_file(self.tmp / "fig2.jpg", 800, 600, fmt="JPEG", color=(240, 230, 210))
        img3 = _make_image_file(self.tmp / "fig3.png", 700, 900, fmt="PNG", color=(220, 245, 225))

        figure_assets = {
            "IMG-001": {"output_path": str(img1), "width_px": 900, "height_px": 500},
            "IMG-002": {"output_path": str(img2), "width_px": 800, "height_px": 600},
            "IMG-003": {"output_path": str(img3), "width_px": 700, "height_px": 900},
        }
        spec = {
            "document_title": "도해 삽입 검증 보고서",
            "output_filename": "fig_verify",
            "include_toc": True,
            "blocks": [
                {"type": "heading", "level": 1, "text": "목적"},
                {"type": "paragraph", "indent_level": 1, "text": "설비 전체 구성은 [그림 9]와 같으며 상세 운전은 [그림 2]를 따른다."},
                {"type": "figure", "image_id": "IMG-001", "caption": "[그림 9. 설비 전체 개요]"},
                {"type": "figure", "image_id": "IMG-002", "caption": "운전 모드 HMI 화면"},
                {"type": "figure", "image_id": "IMG-003"},
                {"type": "heading", "level": 1, "text": "첨부 문서"},
                {"type": "paragraph", "indent_level": 1, "text": "첨부 없음"},
            ],
        }

        out_docx = self.out_dir / "fig_verify.docx"
        build_docx_from_spec(
            spec=spec,
            output_path=out_docx,
            run_word_com=False,
            figure_assets=figure_assets,
        )
        self.assertTrue(out_docx.is_file())
        self.assertEqual(validate_docx_ooxml(out_docx), [])
        self.assertEqual(audit_body_direct_formatting(out_docx), [])

        with zipfile.ZipFile(out_docx, "r") as zf:
            names = set(zf.namelist())
            fig_media = sorted(n for n in names if n.startswith("word/media/df_fig_"))
            self.assertEqual(len(fig_media), 3)
            # Header/template media (if any) must remain untouched
            doc_xml = etree.fromstring(zf.read("word/document.xml"))
            rels_xml = etree.fromstring(zf.read("word/_rels/document.xml.rels"))

        blips = doc_xml.findall(f".//{{{A_URI}}}blip")
        self.assertEqual(len(blips), 3)
        doc_prs = doc_xml.findall(f".//{{{WP_URI}}}docPr")
        dp_ids = [el.get("id") for el in doc_prs]
        self.assertEqual(len(dp_ids), 3)
        self.assertEqual(len(set(dp_ids)), 3)

        # Verify keepNext on image paragraphs and normalized figure captions
        W = f"{{{W_URI}}}"
        paras = doc_xml.findall(f".//{W}body/{W}p")
        all_texts = ["".join(p.itertext()).strip() for p in paras]
        self.assertIn("[그림 1. 설비 전체 개요]", all_texts)
        self.assertIn("[그림 2. 운전 모드 HMI 화면]", all_texts)
        self.assertIn("[그림 3. 목적]", all_texts)
        self.assertTrue(any("[그림 1]" in t for t in all_texts))

        for p in paras:
            if p.find(f".//{{{A_URI}}}blip") is not None:
                self.assertIsNotNone(p.find(f"./{W}pPr/{W}keepNext"))
            txt = "".join(p.itertext()).strip()
            if txt.startswith("[그림 1. "):
                kn = p.find(f"./{W}pPr/{W}keepNext")
                self.assertIsNotNone(kn)
                self.assertEqual(kn.get(f"{W}val"), "0")

        img_rels = [el for el in rels_xml if (el.get("Type") or "").endswith("/image")]
        self.assertGreaterEqual(len(img_rels), 3)

    def test_ooxml_validator_catches_broken_blip_and_duplicate_docpr(self) -> None:
        img1 = _make_image_file(self.tmp / "v1.png", 640, 400)
        out_docx = self.out_dir / "valid.docx"
        build_docx_from_spec(
            spec={
                "document_title": "검증",
                "output_filename": "valid",
                "include_toc": False,
                "blocks": [
                    {"type": "heading", "level": 1, "text": "개요"},
                    {"type": "figure", "image_id": "IMG-1", "caption": "테스트"},
                ],
            },
            output_path=out_docx,
            run_word_com=False,
            figure_assets={"IMG-1": {"output_path": str(img1), "width_px": 640, "height_px": 400}},
        )
        self.assertEqual(validate_docx_ooxml(out_docx), [])

        # Mutate copy: duplicate docPr/@id and point blip r:embed to missing rId999
        broken_docx = self.out_dir / "broken.docx"
        tmp_unp = self.tmp / "unp"
        with zipfile.ZipFile(out_docx, "r") as zf:
            zf.extractall(tmp_unp)
        doc_path = tmp_unp / "word" / "document.xml"
        doc_tree = etree.parse(str(doc_path))
        doc_root = doc_tree.getroot()
        blip = doc_root.find(f".//{{{A_URI}}}blip")
        blip.set(f"{{{R_URI}}}embed", "rId999")
        doc_pr = doc_root.find(f".//{{{WP_URI}}}docPr")
        dup_pr = etree.Element(f"{{{WP_URI}}}docPr", id=doc_pr.get("id"), name="Dup")
        doc_pr.getparent().append(dup_pr)
        doc_tree.write(str(doc_path), encoding="utf-8", xml_declaration=True)

        with zipfile.ZipFile(broken_docx, "w", zipfile.ZIP_DEFLATED) as zout:
            for f in tmp_unp.rglob("*"):
                if f.is_file():
                    zout.write(f, f.relative_to(tmp_unp).as_posix())

        errs = validate_docx_ooxml(broken_docx)
        joined = "\n".join(errs)
        self.assertIn("rId999", joined)
        self.assertIn("중복 <wp:docPr", joined)

    def test_parser_injects_figure_anchors_in_full_text_only_not_pages(self) -> None:
        pdf_path = self.tmp / "src.pdf"
        _make_sample_pdf_with_figures(pdf_path)

        parsed = parse_document_full(
            pdf_path,
            max_chars=200_000,
            include_blueprint=False,
            extract_figures=True,
            figure_id_prefix="IMG",
            figure_start_index=1,
        )
        self.assertEqual(len(parsed.get("figure_catalog") or []), 2)
        self.assertIn("[도해 자산: IMG-001", parsed["full_text"])
        self.assertIn("[도해 자산: IMG-002", parsed["full_text"])
        # Raw pages MUST remain untouched for auditor.py
        for pg in parsed["pages"]:
            self.assertNotIn("[도해 자산:", pg["text"])

    async def test_orchestrator_end_to_end_figure_pipeline_and_quick_refine(self) -> None:
        pdf_path = self.tmp / "optima_src.pdf"
        _make_sample_pdf_with_figures(pdf_path)
        job_dir = self.tmp / "job_fig"
        job_dir.mkdir(parents=True, exist_ok=True)
        job_state: dict = {"status": "draft", "logs": []}
        slot_files = {
            "source_data": [{"filename": pdf_path.name, "path": str(pdf_path)}],
            "exemplar": [],
            "target_draft": [],
            "reference": [],
        }
        routing = {
            "mode_code": "source_to_new",
            "mode_title": "원천 데이터 기반 신규 문서 작성",
            "mode_description": "test",
            "revision_info": {"is_revision": False},
        }
        fake_spec = {
            "document_title": "ISO1 Test SOP",
            "output_filename": "iso1_test_sop",
            "include_toc": True,
            "blocks": [
                {"type": "heading", "level": 1, "text": "설비 개요"},
                {"type": "paragraph", "indent_level": 1, "text": "유속 0.45 m/s 및 차압 58 Pa 조건으로 운전한다([그림 1])."},
                {"type": "figure", "image_id": "IMG-001", "caption": "Isolator 전체 레이아웃"},
                {"type": "figure", "image_id": "IMG-999_FAKE", "caption": "존재하지 않는 그림"},
                {"type": "figure", "image_id": "IMG-002", "caption": "Mode 선택 화면"},
            ],
        }
        seen_prompts: list[str] = []

        async def fake_raw(prompt: str, settings, log_cb, **kw):
            seen_prompts.append(prompt)
            return (json.dumps(fake_spec, ensure_ascii=False), "STOP", {"executed_provider": "gemini", "executed_provider_label": "Gemini", "executed_model": "gemini-2.5-pro"})

        with (
            patch.object(orchestrator, "load_settings", return_value={"api_key": "AIzaFakeKey123"}),
            patch.object(orchestrator, "_call_direct_api_raw", side_effect=fake_raw),
            patch("app.docx_engine.update_docx_via_word_com", return_value={"word_com_updated": False}),
        ):
            await orchestrator.run_generation_job(
                job_dir=job_dir,
                job_state=job_state,
                slot_files_meta=slot_files,
                routing=routing,
                instructions="",
                prev_eff_date="",
                author="테스터",
                output_format="docx",
                provider="api",
                model="gemini-2.5-pro",
                output_dir=str(self.out_dir),
                output_filename="iso1_test_sop",
                detail_level="balanced",
                include_figures=True,
            )

        self.assertEqual(job_state["status"], "completed", msg=job_state.get("error"))
        self.assertEqual(len(seen_prompts), 1)
        self.assertIn("[사용 가능한 원천 도해 카탈로그]:", seen_prompts[0])
        self.assertIn("IMG-001", seen_prompts[0])

        res = job_state["result"]
        fig_sum = res["figures_summary"]
        self.assertTrue(fig_sum["enabled"])
        self.assertEqual(fig_sum["catalog_count"], 2)
        self.assertEqual(fig_sum["inserted_count"], 2)
        self.assertEqual([x["figure_id"] for x in fig_sum["items"]], ["IMG-001", "IMG-002"])

        out_docx = Path(res["output_path"])
        self.assertTrue(out_docx.is_file())
        self.assertEqual(validate_docx_ooxml(out_docx), [])
        with zipfile.ZipFile(out_docx, "r") as zf:
            media = [n for n in zf.namelist() if n.startswith("word/media/df_fig_")]
            self.assertEqual(len(media), 2)
            doc_text = "".join(etree.fromstring(zf.read("word/document.xml")).itertext())
            self.assertNotIn("존재하지 않는 그림", doc_text)
            self.assertIn("[그림 1. Isolator 전체 레이아웃]", doc_text)
            self.assertIn("[그림 2. Mode 선택 화면]", doc_text)

        # Numeric audit traces still match 0.45 and 58 cleanly
        verified_tokens = {t["token"] for t in res["audit"]["verified_traces"]}
        self.assertIn("0.45", verified_tokens)

        # Quick Refine (no AI edit) retains figure embedding & figures_summary
        refine_state: dict = {"status": "completed", "logs": []}
        never = AsyncMock(side_effect=AssertionError("no AI call"))
        with (
            patch.object(orchestrator, "load_settings", return_value={"api_key": "AIzaFakeKey123"}),
            patch.object(orchestrator, "_call_direct_api_raw", never),
            patch("app.docx_engine.update_docx_via_word_com", return_value={"word_com_updated": False}),
        ):
            await orchestrator.run_quick_refine_job(job_dir, refine_state, "")
        self.assertEqual(refine_state["status"], "completed", msg=refine_state.get("error"))
        self.assertEqual(refine_state["result"]["figures_summary"]["inserted_count"], 2)

    def test_main_generate_request_accepts_include_figures(self) -> None:
        req_default = GenerateRequest()
        self.assertTrue(req_default.include_figures)
        req_off = GenerateRequest(include_figures=False)
        self.assertFalse(req_off.include_figures)

    def test_figure_followed_by_table_captions_never_collide(self) -> None:
        img1 = _make_image_file(self.tmp / "s3.png", 800, 480)
        img2 = _make_image_file(self.tmp / "s4.png", 800, 480, color=(235, 245, 220))
        out_docx = self.out_dir / "fig_table_caps.docx"
        spec = {
            "document_title": "캡션 충돌 방지 검증",
            "output_filename": "fig_table_caps",
            "include_toc": False,
            "blocks": [
                {"type": "heading", "level": 1, "text": "설비 구성"},
                {"type": "heading", "level": 2, "text": "스테이션별 구성"},
                {
                    "type": "heading",
                    "level": 3,
                    "text": "배출부 구성은 [그림 19] 및 [표 8]을 따르고, 연동부는 [그림 20] 및 [표 9]를 따른다.",
                },
                {
                    "type": "bullets",
                    "style": "dash",
                    "items": ["상세 구성: [그림 19], [표 8] 참조"],
                },
                # Pattern 1: figure immediately followed by explicit table caption + table
                {"type": "figure", "image_id": "IMG-A", "caption": "[그림 19. Station 3: DS 1 turn table 1 (A)]"},
                {"type": "caption", "text": "[표 8. Station 3 구동부 및 배출 감시 센서]"},
                {"type": "table", "has_header_row": True, "rows": [["태그", "기능"], ["NC N210131", "구동"]]},
                # Pattern 2: figure immediately followed by table WITHOUT explicit table caption
                {"type": "figure", "image_id": "IMG-B", "caption": "[그림 20. 아이솔레이터 연동 구성]"},
                {
                    "type": "table",
                    "title": "[표 9. EMS 주요 태그 목록]",
                    "has_header_row": True,
                    "rows": [["태그", "기능"], ["V-90053", "진공펌프"]],
                },
            ],
        }
        build_docx_from_spec(
            spec=spec,
            output_path=out_docx,
            run_word_com=False,
            figure_assets={
                "IMG-A": {"output_path": str(img1), "width_px": 800, "height_px": 480},
                "IMG-B": {"output_path": str(img2), "width_px": 800, "height_px": 480},
            },
        )
        self.assertEqual(validate_docx_ooxml(out_docx), [])
        self.assertEqual(audit_body_direct_formatting(out_docx), [])

        W = f"{{{W_URI}}}"
        with zipfile.ZipFile(out_docx, "r") as zf:
            doc_xml = etree.fromstring(zf.read("word/document.xml"))
        paras = doc_xml.findall(f"./{W}body/{W}p")
        cap_paras = [
            (
                "".join(p.itertext()).strip(),
                p.find(f"./{W}pPr/{W}jc").get(f"{W}val") if p.find(f"./{W}pPr/{W}jc") is not None else "left",
                p.find(f"./{W}pPr/{W}keepNext").get(f"{W}val") if p.find(f"./{W}pPr/{W}keepNext") is not None else "inherited",
            )
            for p in paras
            if p.find(f"./{W}pPr/{W}pStyle") is not None
            and p.find(f"./{W}pPr/{W}pStyle").get(f"{W}val") == "DFCaption"
        ]
        self.assertEqual(
            cap_paras,
            [
                ("[그림 1. Station 3: DS 1 turn table 1 (A)]", "center", "0"),
                ("[표 1. Station 3 구동부 및 배출 감시 센서]", "left", "inherited"),
                ("[그림 2. 아이솔레이터 연동 구성]", "center", "0"),
                ("[표 2. EMS 주요 태그 목록]", "left", "inherited"),
            ],
        )

        # Verify Heading3 & bullets references were remapped from [그림 19]/[표 8] -> [그림 1]/[표 1]
        all_texts = ["".join(p.itertext()).strip() for p in paras]
        self.assertTrue(any("[그림 1] 및 [표 1]" in t and "[그림 2] 및 [표 2]" in t for t in all_texts))
        self.assertTrue(any("상세 구성: [그림 1], [표 1] 참조" in t for t in all_texts))

    def test_optional_figure_guidance_and_exemplar_body_figure_count(self) -> None:
        # 1) Text-only exemplar docx -> body_figure_count == 0
        text_only_docx = self.tmp / "text_only_exemplar.docx"
        build_docx_from_spec(
            {
                "document_title": "행정 SOP 선례",
                "output_filename": "text_only_exemplar",
                "include_toc": False,
                "blocks": [
                    {"type": "heading", "level": 1, "text": "목적"},
                    {"type": "paragraph", "indent_level": 1, "text": "본 문서는 텍스트와 표만으로 구성된다."},
                ],
            },
            text_only_docx,
            run_word_com=False,
        )
        parsed_zero = parse_document_full(text_only_docx)
        self.assertEqual(parsed_zero.get("body_figure_count"), 0)

        # 2) Exemplar docx with 1 embedded figure -> body_figure_count == 1
        img1 = _make_image_file(self.tmp / "ex_fig.png", 640, 400)
        fig_docx = self.tmp / "with_fig_exemplar.docx"
        build_docx_from_spec(
            {
                "document_title": "도해 포함 선례",
                "output_filename": "with_fig_exemplar",
                "include_toc": False,
                "blocks": [
                    {"type": "heading", "level": 1, "text": "설비 개요"},
                    {"type": "figure", "image_id": "IMG-1", "caption": "외관"},
                ],
            },
            fig_docx,
            run_word_com=False,
            figure_assets={"IMG-1": {"output_path": str(img1), "width_px": 640, "height_px": 400}},
        )
        parsed_one = parse_document_full(fig_docx)
        self.assertEqual(parsed_one.get("body_figure_count"), 1)

        # 3) _build_figure_prompt_guidance allows 0 figures and reflects exemplar figure profile
        sample_catalog = [
            {
                "figure_id": "IMG-001",
                "source_filename": "vendor.pdf",
                "page": 3,
                "title": "System Overview",
                "labels": ["A", "B"],
            }
        ]
        guide_zero = orchestrator._build_figure_prompt_guidance(
            sample_catalog,
            "balanced",
            parsed_slots={"exemplar": [parsed_zero]},
        )
        self.assertIn("0개 허용", guide_zero)
        self.assertIn("상한 최대 25개", guide_zero)
        self.assertIn("본문 그림이 **0개**입니다", guide_zero)

        guide_few = orchestrator._build_figure_prompt_guidance(
            sample_catalog,
            "detailed",
            parsed_slots={"exemplar": [parsed_one]},
        )
        self.assertIn("상한 최대 35개", guide_few)
        self.assertIn("본문 그림이 소수(1개)만 포함되어 있습니다", guide_few)

        guide_many = orchestrator._build_figure_prompt_guidance(
            sample_catalog,
            "concise",
            parsed_slots={"exemplar": [{"body_figure_count": 18}]},
        )
        self.assertIn("상한 최대 12개", guide_many)
        self.assertIn("본문 그림이 18개 포함되어 있습니다", guide_many)


if __name__ == "__main__":
    unittest.main()
