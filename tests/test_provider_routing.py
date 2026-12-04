from __future__ import annotations

import enum
import json
import shutil
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException

from app import config as app_config
from app import main as app_main
from app import orchestrator
from app import parser as app_parser
from app.docx_engine import build_docx_from_spec


VALID_SPEC = {
    "document_title": "테스트 검증 보고서",
    "output_filename": "테스트_검증_보고서",
    "include_toc": False,
    "blocks": [
        {"type": "heading", "level": 1, "text": "목적"},
        {"type": "paragraph", "indent_level": 1, "text": "본 문서는 단위 테스트용입니다."},
    ],
    "footnotes": [],
    "revision_history": None,
}

BASE_ROUTING = {
    "mode_code": "new_from_source",
    "mode_title": "신규 문서 제정",
    "mode_description": "원천 데이터 기반 신규 문서 작성",
    "revision_info": {"is_revision": False, "target_rev": "01"},
    "style_source": {"tier": 3, "type": "builtin", "path": ""},
}


class _FakeFinishReason(enum.Enum):
    STOP = 1
    MAX_TOKENS = 2
    SAFETY = 3


class TestPromptAssemblyAndDetailLevels(unittest.TestCase):
    def test_assemble_prompt_includes_slot_headers_and_page_count(self) -> None:
        entries = [
            {
                "slot": "source_data",
                "slot_label": "① 원천 데이터 (Source Data)",
                "filename": "report.pdf",
                "page_count": 13,
                "text": "Source body text",
            },
            {
                "slot": "exemplar",
                "slot_label": "② 모범 선례 문서 (Exemplar)",
                "filename": "sample.docx",
                "page_count": None,
                "text": "Exemplar body text",
            },
        ]
        prompt = orchestrator._assemble_prompt_from_components("HEADER", entries, "TAIL")
        self.assertIn("==================== ① 원천 데이터 (Source Data) ====================", prompt)
        self.assertIn("==================== ② 모범 선례 문서 (Exemplar) ====================", prompt)
        self.assertIn("### 파일명: report.pdf (정확한 총 페이지 수: 13p)", prompt)
        self.assertIn("### 파일명: sample.docx (페이지 수 정보 없음)", prompt)
        self.assertNotIn("()", prompt)

    def test_finish_reason_and_reasoning_model_helpers(self) -> None:
        self.assertEqual(orchestrator._normalize_finish_reason(_FakeFinishReason.MAX_TOKENS), "MAX_TOKENS")
        self.assertEqual(orchestrator._normalize_finish_reason("FinishReason.MAX_TOKENS"), "MAX_TOKENS")
        self.assertTrue(orchestrator._is_truncated_finish_reason("MAX_TOKENS"))
        self.assertTrue(orchestrator._is_truncated_finish_reason("LENGTH"))
        self.assertFalse(orchestrator._is_truncated_finish_reason("STOP"))
        self.assertTrue(orchestrator._is_blocked_finish_reason("SAFETY"))
        self.assertTrue(orchestrator._is_reasoning_model("o3-mini"))
        self.assertTrue(orchestrator._is_reasoning_model("openai/o3-mini"))
        self.assertFalse(orchestrator._is_reasoning_model("gpt-4o"))

    def test_detail_level_prompt_anchor_priority_and_tail_guard(self) -> None:
        doc_stub = [{"filename": "doc.docx", "page_count": 5, "full_text": "본문"}]

        # 1. Both exemplar + target_draft -> ② priority + ③ preservation + tail check
        h_both, _, t_both = orchestrator.build_prompt_components(
            routing=BASE_ROUTING,
            parsed_slots={"source_data": doc_stub, "exemplar": doc_stub, "target_draft": doc_stub, "reference": []},
            preset=app_config.DEFAULT_DOC_PROFILE,
            instructions="",
            prev_eff_date_override="",
            author_override="테스터",
            output_format="docx",
            detail_level="balanced",
        )
        self.assertIn("② 모범 선례 문서", h_both)
        self.assertIn("③ 개정 대상 원본", h_both)
        self.assertIn("보존", h_both)
        self.assertIn("작성 상세도 최종 점검 — 균형", t_both)

        # 2. Target draft only -> ③ anchor, concise mode
        h_tgt, _, t_tgt = orchestrator.build_prompt_components(
            routing=BASE_ROUTING,
            parsed_slots={"source_data": doc_stub, "exemplar": [], "target_draft": doc_stub, "reference": []},
            preset=app_config.DEFAULT_DOC_PROFILE,
            instructions="",
            prev_eff_date_override="",
            author_override="테스터",
            output_format="pptx",
            detail_level="concise",
        )
        self.assertIn("개정 대상 원본(③)", h_tgt)
        self.assertIn("간결하게 모드", h_tgt)
        self.assertIn("[PPTX 밀도]", h_tgt)
        self.assertIn("작성 상세도 최종 점검 — 간결하게", t_tgt)

        # 3. No exemplar/target -> standard baseline, detailed mode, xlsx hint
        h_none, _, t_none = orchestrator.build_prompt_components(
            routing=BASE_ROUTING,
            parsed_slots={"source_data": doc_stub, "exemplar": [], "target_draft": [], "reference": []},
            preset=app_config.DEFAULT_DOC_PROFILE,
            instructions="",
            prev_eff_date_override="",
            author_override="테스터",
            output_format="xlsx",
            detail_level="detailed",
        )
        self.assertIn("참고 문서 미첨부", h_none)
        self.assertIn("자세하게 모드", h_none)
        self.assertIn("[XLSX 밀도]", h_none)
        self.assertIn("작성 상세도 최종 점검 — 자세하게", t_none)


class TestSettingsSanitizationAndBlueprintParser(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="df_cfg_parse_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_load_and_save_settings_strip_legacy_agy_keys(self) -> None:
        fake_settings_file = self.tmp_dir / "_settings.json"
        fake_settings_file.write_text(
            json.dumps(
                {
                    "preferred_engine": "antigravity_auto",
                    "agy_cli_path": "C:/agy.exe",
                    "agy_model": "gemini-4-neon-high",
                    "cached_agy_models": [{"id": "gemini-4-neon-high", "name": "Neon"}],
                    "cached_agy_authenticated": True,
                    "api_key": "AIzaTestKey123",
                    "last_provider": "agy",
                    "last_models": {"agy": "gemini-4-neon-high", "api": "gemini-2.5-pro"},
                    "default_author": "홍길동",
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        with patch.object(app_config, "SETTINGS_FILE", fake_settings_file):
            loaded = app_config.load_settings()
            self.assertNotIn("preferred_engine", loaded)
            self.assertNotIn("agy_model", loaded)
            self.assertNotIn("cached_agy_models", loaded)
            self.assertEqual(loaded["last_provider"], "api")
            self.assertNotIn("agy", loaded["last_models"])
            self.assertEqual(loaded["last_models"]["api"], "gemini-2.5-pro")
            self.assertEqual(loaded["default_author"], "홍길동")

            app_config.save_settings({"default_author": "김철수"})
            saved_raw = json.loads(fake_settings_file.read_text(encoding="utf-8"))
            self.assertNotIn("preferred_engine", saved_raw)
            self.assertNotIn("cached_agy_models", saved_raw)
            self.assertNotIn("agy", saved_raw["last_models"])
            self.assertEqual(saved_raw["last_provider"], "api")

    def test_parser_blueprint_supports_heading1_dfattachment_and_isolates_source_slot(self) -> None:
        gen_docx = self.tmp_dir / "generated_exemplar.docx"
        sample_spec = {
            "document_title": "샘플 밸리데이션 보고서",
            "output_filename": "샘플_보고서",
            "include_toc": False,
            "blocks": [
                {"type": "heading", "level": 1, "text": "목적 (PURPOSE)"},
                {"type": "paragraph", "indent_level": 1, "text": "본 보고서는 필터 밸리데이션 결과를 확인하기 위함이다."},
                {"type": "heading", "level": 1, "text": "시험 결과 (RESULTS)"},
                {"type": "paragraph", "indent_level": 1, "text": "모든 시험 항목이 허용기준에 적합하였다."},
                {
                    "type": "table",
                    "rows": [
                        [{"text": "항목", "shaded": True, "bold": True}, {"text": "결과", "shaded": True, "bold": True}],
                        ["완전성 시험", "적합"],
                        ["미생물 시험", "적합"],
                    ],
                },
                {"type": "heading", "level": 1, "text": "관련 문서 (REFERENCES)"},
                {
                    "type": "table",
                    "rows": [
                        [{"text": "문서번호", "shaded": True}, {"text": "문서명", "shaded": True}],
                        ["GC-SOP-001", "밸리데이션 규정"],
                    ],
                },
                {"type": "attachment_heading", "text": "APPENDIX 1. 시험 항목"},
                {"type": "paragraph", "indent_level": 1, "text": "세부 시험 항목 요약."},
            ],
            "footnotes": [],
            "revision_history": {
                "doc_number": "DOC-001",
                "doc_title": "샘플 보고서",
                "entries": [
                    {
                        "rev": "01",
                        "eff_date": "2026.01.01.",
                        "change_no": "CC-001",
                        "author": "테스터",
                        "items": "All",
                        "summary": "최초 제정",
                        "reason": "신규 작성",
                    }
                ],
            },
        }
        build_docx_from_spec(
            spec=sample_spec,
            output_path=gen_docx,
            base_template_path=None,
            run_word_com=False,
        )

        # Exemplar/target mode: blueprint included, Heading1 vs DFAttachment cleanly separated
        parsed_ex = app_parser.parse_document_full(gen_docx, include_blueprint=True)
        txt_ex = parsed_ex["full_text"]
        self.assertIn("[Structural Blueprint]", txt_ex)
        self.assertIn("L1 Headings: 목적 (PURPOSE) -> 시험 결과 (RESULTS) -> 관련 문서 (REFERENCES)", txt_ex)
        self.assertIn("Attachment Headings (번호 없음): APPENDIX 1. 시험 항목", txt_ex)
        self.assertIn("Section Density:", txt_ex)
        # Reference table with '문서번호' must still be counted (not mistakenly excluded as revision table)
        self.assertIn("관련 문서 (REFERENCES) (1표·2행)", txt_ex)
        # Revision history table at end must NOT be added to APPENDIX 1 table count
        self.assertNotIn("APPENDIX 1. 시험 항목 (1문단, 1표", txt_ex)

        # Source/reference mode: blueprint MUST NOT be attached
        parsed_src = app_parser.parse_document_full(gen_docx, include_blueprint=False)
        self.assertNotIn("[Structural Blueprint]", parsed_src["full_text"])

    def test_parser_blueprint_on_builtin_preset_template(self) -> None:
        preset_path = app_config.PRESETS_DIR / "gc_standard_report.docx"
        if preset_path.exists():
            parsed = app_parser.parse_document_full(preset_path, include_blueprint=True)
            self.assertIn("[Structural Blueprint]", parsed["full_text"])


class TestProviderRoutingAndResilience(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="df_route_test_"))
        self.out_dir = self.tmp_dir / "outputs"
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self.sample_txt = self.tmp_dir / "source.txt"
        self.sample_txt.write_text("Test parameter: 500 IU/mL", encoding="utf-8")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    async def test_run_generation_job_routes_all_api_providers_to_direct_api(self) -> None:
        direct_providers = ("api", "gemini", "claude", "openai", "openrouter", "custom")
        for prov in direct_providers:
            with self.subTest(provider=prov):
                job_dir = self.tmp_dir / f"job_{prov}"
                job_dir.mkdir(parents=True, exist_ok=True)
                job_state: dict = {"status": "draft", "logs": []}
                slot_files = {
                    "source_data": [{"filename": "source.txt", "path": str(self.sample_txt)}],
                    "exemplar": [],
                    "target_draft": [],
                    "reference": [],
                }
                fake_meta = {
                    "executed_provider": "gemini" if prov == "api" else prov,
                    "executed_provider_label": "Google Gemini API" if prov == "api" else f"{prov} API",
                    "executed_model": "gemini-2.5-pro" if prov == "api" else "test-model",
                }
                raw_mock = AsyncMock(return_value=(json.dumps(VALID_SPEC, ensure_ascii=False), "STOP", fake_meta))
                fake_settings = {
                    "api_key": "AQ.fake_gemini_key",
                    "custom_server_enabled": False,
                    "custom_base_url": "",
                }

                with (
                    patch.object(orchestrator, "load_settings", return_value=fake_settings),
                    patch.object(orchestrator, "_call_direct_api_raw", raw_mock),
                    patch("app.docx_engine.build_docx_from_spec", return_value={"word_com_updated": False}),
                ):
                    await orchestrator.run_generation_job(
                        job_dir=job_dir,
                        job_state=job_state,
                        slot_files_meta=slot_files,
                        routing=BASE_ROUTING,
                        instructions="테스트",
                        prev_eff_date="",
                        author="테스터",
                        output_format="docx",
                        provider=prov,
                        model="gemini-2.5-pro" if prov == "api" else "test-model",
                        output_dir=str(self.out_dir),
                        output_filename=f"out_{prov}",
                        detail_level="concise",
                    )

                self.assertEqual(job_state["status"], "completed", msg=job_state.get("error"))
                raw_mock.assert_awaited_once()

                result_data = json.loads((job_dir / "result.json").read_text(encoding="utf-8"))
                self.assertEqual(result_data["executed_provider"], fake_meta["executed_provider"])
                self.assertEqual(result_data["executed_provider_label"], fake_meta["executed_provider_label"])
                self.assertEqual(result_data["executed_model"], fake_meta["executed_model"])
                self.assertEqual(result_data["detail_level"], "concise")
                self.assertEqual(result_data["detail_level_label"], "간결하게")
                ctx_data = json.loads((job_dir / "bridge_context.json").read_text(encoding="utf-8"))
                self.assertEqual(ctx_data["detail_level"], "concise")

    async def test_agy_and_unknown_providers_and_invalid_detail_level_rejected(self) -> None:
        job_dir = self.tmp_dir / "job_agy_rejected"
        job_dir.mkdir(parents=True, exist_ok=True)
        slot_files = {
            "source_data": [{"filename": "source.txt", "path": str(self.sample_txt)}],
            "exemplar": [],
            "target_draft": [],
            "reference": [],
        }

        for bad_prov in ("agy", "mystery_vendor"):
            job_state: dict = {"status": "draft", "logs": []}
            with patch.object(orchestrator, "load_settings", return_value={}):
                await orchestrator.run_generation_job(
                    job_dir=job_dir,
                    job_state=job_state,
                    slot_files_meta=slot_files,
                    routing=BASE_ROUTING,
                    instructions="",
                    prev_eff_date="",
                    author="테스터",
                    output_format="docx",
                    provider=bad_prov,
                    model="foo",
                    output_dir=str(self.out_dir),
                )
            self.assertEqual(job_state["status"], "failed")
            self.assertIn("지원하지 않는 AI 제공사", job_state["error"])

        # FastAPI endpoint checks
        fake_sess = {
            "job_id": "job_ep_1",
            "slots": slot_files,
            "instructions": "",
            "author": "테스터",
        }
        with (
            patch.object(app_main, "_load_or_get_session", return_value=fake_sess),
            patch.object(app_main, "_recompute_routing", return_value=BASE_ROUTING),
            patch.object(app_main, "load_settings", return_value={"api_key": "AIzaFakeGeminiKey"}),
        ):
            for bad_prov in ("agy", "mystery_vendor"):
                with self.assertRaises(HTTPException) as ctx:
                    await app_main.trigger_generation(
                        "job_ep_1",
                        app_main.GenerateRequest(provider=bad_prov, model="foo"),
                    )
                self.assertEqual(ctx.exception.status_code, 400)

            # Invalid detail_level rejected with HTTP 400
            with self.assertRaises(HTTPException) as ctx_dl:
                await app_main.trigger_generation(
                    "job_ep_1",
                    app_main.GenerateRequest(provider="api", model="gemini-2.5-pro", detail_level="ultra"),
                )
            self.assertEqual(ctx_dl.exception.status_code, 400)

            # /api/models?provider=agy rejected with HTTP 400
            with self.assertRaises(HTTPException) as ctx_mod:
                await app_main.get_provider_models(provider="agy")
            self.assertEqual(ctx_mod.exception.status_code, 400)

            # Cross-leak check at endpoint: unified Gemini key must NOT satisfy explicit provider="openai"
            with self.assertRaises(HTTPException) as ctx2:
                await app_main.trigger_generation(
                    "job_ep_1",
                    app_main.GenerateRequest(provider="openai", model="gpt-4o"),
                )
            self.assertEqual(ctx2.exception.status_code, 400)

    async def test_api_key_cross_leak_blocked_in_call_direct_api_raw(self) -> None:
        settings_with_gemini = {
            "api_key": "AIzaFakeGeminiKey123456",
            "custom_server_enabled": False,
            "custom_base_url": "",
            "gemini_api_key": "",
            "anthropic_api_key": "",
            "openai_api_key": "",
        }
        for wrong_prov in ("openai", "claude", "openrouter"):
            with self.subTest(wrong_provider=wrong_prov):
                with self.assertRaises(RuntimeError):
                    await orchestrator._call_direct_api_raw(
                        "prompt",
                        settings_with_gemini,
                        lambda _: None,
                        provider=wrong_prov,
                        model="some-model",
                    )

        settings_with_or = {
            "api_key": "sk-or-v1-fakekey",
            "custom_server_enabled": False,
            "custom_base_url": "",
        }
        with self.assertRaises(RuntimeError) as ctx:
            await orchestrator._call_direct_api_raw(
                "prompt",
                settings_with_or,
                lambda _: None,
                provider="openrouter",
                model="",
            )
        self.assertIn("모델을 선택해 주세요", str(ctx.exception))

    async def test_reasoning_model_omits_temperature(self) -> None:
        captured_kwargs: list[dict] = []

        class _FakeCompletions:
            async def create(self, **kwargs):
                captured_kwargs.append(kwargs)
                choice = types.SimpleNamespace(
                    finish_reason="stop",
                    message=types.SimpleNamespace(content=json.dumps(VALID_SPEC, ensure_ascii=False)),
                )
                return types.SimpleNamespace(choices=[choice])

        class _FakeAsyncOpenAI:
            def __init__(self, api_key=None, base_url=None):
                self.chat = types.SimpleNamespace(completions=_FakeCompletions())

        fake_openai_mod = types.ModuleType("openai")
        fake_openai_mod.AsyncOpenAI = _FakeAsyncOpenAI  # type: ignore[attr-defined]
        settings = {"api_key": "sk-test-openai-key", "custom_server_enabled": False, "custom_base_url": ""}

        with patch.dict(sys.modules, {"openai": fake_openai_mod}):
            raw_text, fr, meta = await orchestrator._call_direct_api_raw(
                "prompt",
                settings,
                lambda _: None,
                provider="openai",
                model="o3-mini",
            )

        self.assertEqual(fr, "STOP")
        self.assertEqual(meta["executed_model"], "o3-mini")
        self.assertTrue(raw_text)
        self.assertNotIn("temperature", captured_kwargs[0])

    async def test_direct_api_retry_and_fail_fast_policies(self) -> None:
        meta = {
            "executed_provider": "gemini",
            "executed_provider_label": "Google Gemini API",
            "executed_model": "gemini-2.5-pro",
        }
        logs: list[str] = []

        # 1. JSONDecodeError -> 1-time syntax repair succeeds (sending only broken text)
        broken_json = '{"document_title": "깨진 JSON", "blocks": ['
        mock_raw = AsyncMock(
            side_effect=[
                (broken_json, "STOP", meta),
                (json.dumps(VALID_SPEC, ensure_ascii=False), "STOP", meta),
            ]
        )
        with patch.object(orchestrator, "_call_direct_api_raw", mock_raw):
            spec, exec_meta = await orchestrator._generate_spec_via_direct_api(
                "ORIGINAL_HUGE_PROMPT", {}, logs.append, provider="api", model="gemini-2.5-pro", routing=BASE_ROUTING
            )
        self.assertEqual(mock_raw.await_count, 2)
        self.assertEqual(spec["document_title"], VALID_SPEC["document_title"])
        self.assertEqual(exec_meta["executed_provider"], "gemini")
        second_prompt = mock_raw.await_args_list[1].args[0]
        self.assertIn(broken_json, second_prompt)
        self.assertNotIn("ORIGINAL_HUGE_PROMPT", second_prompt)

        # 2. ValueError (empty blocks) -> 1-time schema retry with original prompt succeeds
        empty_blocks = json.dumps({"document_title": "제목", "blocks": []})
        mock_raw_val = AsyncMock(
            side_effect=[
                (empty_blocks, "STOP", meta),
                (json.dumps(VALID_SPEC, ensure_ascii=False), "STOP", meta),
            ]
        )
        with patch.object(orchestrator, "_call_direct_api_raw", mock_raw_val):
            spec2, _ = await orchestrator._generate_spec_via_direct_api(
                "ORIGINAL_PROMPT_XYZ", {}, logs.append, provider="api", model="gemini-2.5-pro", routing=BASE_ROUTING
            )
        self.assertEqual(mock_raw_val.await_count, 2)
        self.assertIn("ORIGINAL_PROMPT_XYZ", mock_raw_val.await_args_list[1].args[0])
        self.assertEqual(spec2["document_title"], VALID_SPEC["document_title"])

        # 3. RuntimeError (explicit refusal/error JSON) -> fail fast (no retry)
        refusal = json.dumps({"status": "error", "message": "cannot generate"})
        mock_raw_ref = AsyncMock(return_value=(refusal, "STOP", meta))
        with patch.object(orchestrator, "_call_direct_api_raw", mock_raw_ref):
            with self.assertRaises(RuntimeError):
                await orchestrator._generate_spec_via_direct_api(
                    "PROMPT", {}, logs.append, provider="api", model="gemini-2.5-pro", routing=BASE_ROUTING
                )
        self.assertEqual(mock_raw_ref.await_count, 1)

        # 4. Truncation (MAX_TOKENS / LENGTH) -> fail fast (no retry)
        mock_raw_trunc = AsyncMock(return_value=(broken_json, "MAX_TOKENS", meta))
        with patch.object(orchestrator, "_call_direct_api_raw", mock_raw_trunc):
            with self.assertRaises(RuntimeError) as tctx:
                await orchestrator._generate_spec_via_direct_api(
                    "PROMPT", {}, logs.append, provider="api", model="gemini-2.5-pro", routing=BASE_ROUTING
                )
        self.assertEqual(mock_raw_trunc.await_count, 1)
        self.assertIn("잘렸습니다", str(tctx.exception))

        # 5. Empty response + SAFETY -> fail fast (no retry)
        mock_raw_safety = AsyncMock(return_value=("", "SAFETY", meta))
        with patch.object(orchestrator, "_call_direct_api_raw", mock_raw_safety):
            with self.assertRaises(RuntimeError) as sctx:
                await orchestrator._generate_spec_via_direct_api(
                    "PROMPT", {}, logs.append, provider="api", model="gemini-2.5-pro", routing=BASE_ROUTING
                )
        self.assertEqual(mock_raw_safety.await_count, 1)
        self.assertIn("차단", str(sctx.exception))

        # 6. Empty response + STOP -> ValueError retry with original prompt
        mock_raw_empty = AsyncMock(
            side_effect=[
                ("", "STOP", meta),
                (json.dumps(VALID_SPEC, ensure_ascii=False), "STOP", meta),
            ]
        )
        with patch.object(orchestrator, "_call_direct_api_raw", mock_raw_empty):
            spec_e, _ = await orchestrator._generate_spec_via_direct_api(
                "ORIG_FOR_EMPTY", {}, logs.append, provider="api", model="gemini-2.5-pro", routing=BASE_ROUTING
            )
        self.assertEqual(mock_raw_empty.await_count, 2)
        self.assertIn("ORIG_FOR_EMPTY", mock_raw_empty.await_args_list[1].args[0])
        self.assertEqual(spec_e["document_title"], VALID_SPEC["document_title"])

    async def test_quick_refine_migrates_legacy_agy_session_and_preserves_detail_level(self) -> None:
        meta = {
            "executed_provider": "gemini",
            "executed_provider_label": "Google Gemini API",
            "executed_model": "gemini-2.5-pro",
        }
        # Legacy session created when provider="agy" with CLI-only model ID
        job_legacy = self.tmp_dir / "refine_legacy_agy"
        job_legacy.mkdir(parents=True, exist_ok=True)
        (job_legacy / "spec.json").write_text(json.dumps(VALID_SPEC, ensure_ascii=False), encoding="utf-8")
        (job_legacy / "bridge_context.json").write_text(
            json.dumps(
                {
                    "routing": BASE_ROUTING,
                    "parsed_slots": {},
                    "preset": orchestrator.DEFAULT_DOC_PROFILE,
                    "instructions": "",
                    "output_format": "docx",
                    "output_dir": str(self.out_dir),
                    "output_filename": "refine_legacy_out",
                    "provider": "agy",
                    "model": "gemini-4-neon-high",
                    "detail_level": "concise",
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        state_leg: dict = {"status": "completed", "logs": []}
        raw_mock = AsyncMock(return_value=(json.dumps(VALID_SPEC, ensure_ascii=False), "STOP", meta))
        fake_settings = {
            "api_key": "AQ.fake_gemini_key",
            "last_provider": "api",
            "last_models": {"api": "gemini-2.5-pro"},
        }

        with (
            patch.object(orchestrator, "load_settings", return_value=fake_settings),
            patch.object(orchestrator, "_call_direct_api_raw", raw_mock),
            patch("app.docx_engine.build_docx_from_spec", return_value={"word_com_updated": False}),
        ):
            await orchestrator.run_quick_refine_job(job_legacy, state_leg, "결론 문구를 다듬어 줘")

        self.assertEqual(state_leg["status"], "completed", msg=state_leg.get("error"))
        raw_mock.assert_awaited_once()
        # Ensure CLI-only model ID was discarded and replaced with API model
        call_kwargs = raw_mock.await_args.kwargs
        self.assertEqual(call_kwargs["provider"], "api")
        self.assertEqual(call_kwargs["model"], "gemini-2.5-pro")
        # Ensure refine prompt preserves detail level & hallucination guard
        refine_prompt_sent = raw_mock.await_args.args[0]
        self.assertIn("간결하게 (concise)", refine_prompt_sent)
        self.assertIn("할루시네이션 절대 금지", refine_prompt_sent)
        # Ensure rewritten bridge_context.json no longer contains "agy" or CLI model ID
        ctx_after = json.loads((job_legacy / "bridge_context.json").read_text(encoding="utf-8"))
        self.assertEqual(ctx_after["provider"], "api")
        self.assertEqual(ctx_after["model"], "gemini-2.5-pro")
        self.assertEqual(ctx_after["detail_level"], "concise")

        # Empty refine_instruction -> recompiles without AI call
        state_c: dict = {"status": "completed", "logs": []}
        raw_mock_c = AsyncMock(side_effect=AssertionError("AI must NOT be called for empty refine instruction"))
        with (
            patch.object(orchestrator, "load_settings", return_value=fake_settings),
            patch.object(orchestrator, "_call_direct_api_raw", raw_mock_c),
            patch("app.docx_engine.build_docx_from_spec", return_value={"word_com_updated": False}),
        ):
            await orchestrator.run_quick_refine_job(job_legacy, state_c, "")
        self.assertEqual(state_c["status"], "completed", msg=state_c.get("error"))
        raw_mock_c.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
