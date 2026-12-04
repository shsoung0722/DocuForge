from __future__ import annotations

import asyncio
import json
import re
import shutil
import sys
import tempfile
import time
import types
import unittest
import zipfile
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pymupdf

from app import large_source
from app import main as app_main
from app import orchestrator
from app import parser as app_parser
from app import source_formats
from app.auditor import run_deterministic_audit

VALID_SPEC = {
    "document_title": "대용량 원천 테스트 보고서",
    "output_filename": "대용량_원천_테스트",
    "include_toc": False,
    "blocks": [
        {"type": "heading", "level": 1, "text": "결과"},
        {"type": "paragraph", "indent_level": 1, "text": "측정값은 7319.5 CFU 이었다."},
    ],
    "footnotes": [],
    "revision_history": None,
}

BASE_ROUTING = {
    "mode_code": "standard_scratch",
    "mode_title": "기본 양식 기반 신규 작성",
    "mode_description": "원천 데이터 기반 신규 문서 작성",
    "revision_info": {"is_revision": False, "target_rev": "01"},
    "style_source": {"tier": 3, "type": "builtin", "path": ""},
}

FAKE_META = {
    "executed_provider": "gemini",
    "executed_provider_label": "Google Gemini API",
    "executed_model": "gemini-2.5-pro",
}


def _make_pdf(path: Path, n_pages: int, blank_pages: set[int] | None = None, special: dict[int, str] | None = None) -> None:
    blank_pages = blank_pages or set()
    special = special or {}
    doc = pymupdf.open()
    for i in range(1, n_pages + 1):
        page = doc.new_page()
        if i in blank_pages:
            continue
        page.insert_text((72, 72), f"Validation report section body text line for testing {chr(65 + i % 26)}")
        page.insert_text((72, 100), "Acceptance criteria: NMT 10 CFU per sample, result conforms.")
        if i in special:
            page.insert_text((72, 130), special[i])
    doc.save(str(path))
    doc.close()


class _Retry429(Exception):
    def __init__(self, retry_after: float | None = None) -> None:
        super().__init__("HTTP 429 rate limit exceeded")
        self.status_code = 429
        self.retry_after = retry_after


class TestPdfParsingAndAudit(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="df_large_pdf_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_120_page_pdf_fast_full_and_no_synthetic_page_header_false_positive(self) -> None:
        pdf = self.tmp / "vendor_report.pdf"
        _make_pdf(pdf, 120, special={118: "Total count 7319.5 CFU observed"})

        t0 = time.perf_counter()
        parsed = app_parser.parse_document_full(pdf, max_chars=1_200_000)
        elapsed = time.perf_counter() - t0

        self.assertLess(elapsed, 3.0, f"120p parse too slow: {elapsed:.2f}s")
        self.assertEqual(parsed["page_count"], 120)
        self.assertEqual(len(parsed["pages"]), 120)
        self.assertIn("--- [Page 120 / 120] ---", parsed["full_text"])  # prompt keeps page markers
        for pg in parsed["pages"]:
            self.assertNotIn("--- [Page", pg["text"])  # audit source has NO synthetic header

        spec = {
            "document_title": "t",
            "blocks": [
                {"type": "paragraph", "text": "실측값 7319.5 CFU, 임의 수치 118 및 117"},
            ],
        }
        audit = run_deterministic_audit(spec, {"source_data": [parsed]}, "")
        verified = {t["token"]: t["matched_source"] for t in audit["verified_traces"]}
        self.assertIn("7319.5", verified)
        self.assertIn("(p.118)", verified["7319.5"])
        self.assertNotIn("118", verified)  # page number alone must not be a "source match"
        self.assertNotIn("117", verified)

    def test_partial_scanned_pdf_detected_in_step1_and_step3(self) -> None:
        pdf = self.tmp / "hybrid_scan.pdf"
        _make_pdf(pdf, 60, blank_pages=set(range(41, 61)))

        quick = app_parser.inspect_file_quick(pdf)
        self.assertEqual(quick["page_count"], 60)
        self.assertIn("scan_warning", quick)

        parsed = app_parser.parse_document_full(pdf, max_chars=1_200_000)
        self.assertEqual(parsed["low_text_pages"], list(range(41, 61)))
        self.assertTrue(any("p.41~60" in w for w in parsed["parse_warnings"]))
        self.assertIn("텍스트가 추출되지 않았습니다", parsed["full_text"])

    def test_clean_digital_pdf_has_no_scan_warning(self) -> None:
        pdf = self.tmp / "clean.pdf"
        _make_pdf(pdf, 10)
        quick = app_parser.inspect_file_quick(pdf)
        self.assertNotIn("scan_warning", quick)
        parsed = app_parser.parse_document_full(pdf)
        self.assertEqual(parsed["parse_warnings"], [])


class TestXlsxEmailHtmlParsing(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="df_formats_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_xlsx_broken_dimension_reads_all_rows_in_read_only_mode(self) -> None:
        import openpyxl

        src = self.tmp / "instrument_raw.xlsx"
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "RawData"
        ws.append(["Sample", "Value", "Unit"])
        for i in range(1, 301):
            ws.append([f"S-{i:03d}", i * 1.5, "IU/mL"])
        wb.save(src)

        broken = self.tmp / "instrument_broken.xlsx"
        with zipfile.ZipFile(src) as zin, zipfile.ZipFile(broken, "w", zipfile.ZIP_DEFLATED) as zout:
            for item in zin.infolist():
                data = zin.read(item.filename)
                if item.filename.startswith("xl/worksheets/sheet"):
                    data = re.sub(rb'<dimension ref="[^"]+"\s*/>', b'<dimension ref="A1"/>', data)
                zout.writestr(item, data)

        parsed = app_parser.parse_document_full(broken, max_chars=1_200_000)
        self.assertIn("--- [Sheet: RawData] ---", parsed["full_text"])
        self.assertIn("S-300 | 450 | IU/mL", parsed["full_text"])
        self.assertEqual(parsed["parse_warnings"], [])

    def _build_thread_eml(self) -> Path:
        msg = EmailMessage()
        msg["Subject"] = "RE: 필터 밸리데이션 결과 협의"
        msg["From"] = "QA Kim <qa.kim@example.com>"
        msg["To"] = "Vendor <vendor@example.com>"
        msg["Date"] = "Mon, 01 Dec 2026 10:00:00 +0900"
        disclaimer = (
            "본 메일은 지정된 수신인만을 위한 기밀 정보를 포함하고 있으며 무단 복사 및 배포를 금합니다. "
            "잘못 전송된 경우 즉시 삭제하여 주시기 바랍니다. This message is confidential and intended only for the recipient."
        )
        plain = (
            "로트 A: 허용기준 NMT 10 CFU 적합\n로트 B: 허용기준 NMT 10 CFU 적합\n\n"
            f"{disclaimer}\n\n"
            "From: Vendor <vendor@example.com>\nSent: Friday, November 28, 2026 9:00 AM\nTo: QA Kim\nSubject: 결과 송부\n\n"
            "첨부와 같이 결과를 송부드립니다.\n\n"
            f"{disclaimer}\n\n"
            "From: Vendor <vendor@example.com>\nSent: Friday, November 28, 2026 9:00 AM\nTo: QA Kim\nSubject: 결과 송부\n\n"
            "첨부와 같이 결과를 송부드립니다.\n"
        )
        html = (
            "<html><body><p>로트별 결과입니다.</p>"
            "<table><tr><th>Lot</th><th>Result</th></tr><tr><td>A-001</td><td>7.5 CFU</td></tr></table>"
            "<img src=\"cid:img001\"></body></html>"
        )
        msg.set_content(plain)
        msg.add_alternative(html, subtype="html")
        msg.get_payload()[1].add_related(b"\x89PNG fake", maintype="image", subtype="png", cid="<img001>")
        msg.add_attachment(b"%PDF-1.4 fake", maintype="application", subtype="pdf", filename="CoA_Lot_A.pdf")
        path = self.tmp / "thread.eml"
        path.write_bytes(bytes(msg))
        return path

    def test_eml_html_table_preferred_attachments_and_inline_images(self) -> None:
        eml = self._build_thread_eml()
        quick = app_parser.inspect_file_quick(eml)
        self.assertEqual(quick.get("source_kind"), "email")
        self.assertEqual(quick.get("email_attachment_count"), 1)
        self.assertIn("CoA_Lot_A.pdf", quick.get("email_attachments"))

        parsed = app_parser.parse_document_full(eml, max_chars=1_200_000)
        txt = parsed["full_text"]
        self.assertEqual(parsed["source_kind"], "email")
        self.assertIn("[Email Metadata]", txt)
        self.assertIn("Subject: RE: 필터 밸리데이션 결과 협의", txt)
        self.assertIn("A-001", txt)
        self.assertRegex(txt, r"\|\s*A-001\s*\|\s*7\.5 CFU\s*\|")  # HTML table kept as markdown table
        self.assertIn("Inline Images: 1", txt)
        self.assertIn("CoA_Lot_A.pdf", txt)
        self.assertTrue(any("첨부파일 1건" in w for w in parsed["parse_warnings"]))

    def test_email_thread_cleanup_removes_duplicates_and_disclaimer_but_keeps_repeated_criteria(self) -> None:
        eml = self._build_thread_eml()
        raw = source_formats.read_email_raw(eml)
        blocks, removed = source_formats.clean_email_thread(raw["plain"])
        joined = "\n".join(blocks)
        self.assertEqual(removed, 1)  # identical quoted message dropped once
        self.assertNotIn("무단 복사", joined)  # legal disclaimer removed
        self.assertEqual(joined.count("허용기준 NMT 10 CFU 적합"), 2)  # multi-lot repeated criteria preserved
        self.assertEqual(joined.count("첨부와 같이 결과를 송부드립니다."), 1)

    def test_eml_korean_legacy_charset(self) -> None:
        body = "측정 결과 적합 (로트 K-77)".encode("cp949")
        raw = (
            b"Subject: test\r\nFrom: a@b.c\r\nTo: d@e.f\r\nMIME-Version: 1.0\r\n"
            b"Content-Type: text/plain; charset=\"ks_c_5601-1987\"\r\nContent-Transfer-Encoding: 8bit\r\n\r\n" + body
        )
        path = self.tmp / "korean.eml"
        path.write_bytes(raw)
        parsed = app_parser.parse_document_full(path)
        self.assertIn("측정 결과 적합 (로트 K-77)", parsed["full_text"])

    def test_msg_handle_closed_and_missing_package_blocks_binary_garbage(self) -> None:
        fake_msg = MagicMock()
        fake_msg.subject = "협의 메일"
        fake_msg.sender = "qa@example.com"
        fake_msg.to = "vendor@example.com"
        fake_msg.cc = ""
        fake_msg.date = "2026-12-01 10:00"
        fake_msg.body = "로트 A 결과 적합"
        fake_msg.htmlBody = None
        att = types.SimpleNamespace(longFilename="Raw.xlsx", shortFilename=None, name=None, cid=None, contentId=None, hidden=False)
        fake_msg.attachments = [att]
        fake_mod = types.ModuleType("extract_msg")
        fake_mod.openMsg = MagicMock(return_value=fake_msg)  # type: ignore[attr-defined]

        msg_path = self.tmp / "mail.msg"
        msg_path.write_bytes(b"\xd0\xcf\x11\xe0fake-ole")
        with patch.dict(sys.modules, {"extract_msg": fake_mod}):
            parsed = app_parser.parse_document_full(msg_path)
        fake_msg.close.assert_called_once()
        self.assertIn("로트 A 결과 적합", parsed["full_text"])
        self.assertEqual(parsed["email_attachment_count"], 1)

        with patch.dict(sys.modules, {"extract_msg": None}):
            quick = app_parser.inspect_file_quick(msg_path)
            self.assertIn("extract-msg", quick.get("inspect_error", ""))
            with self.assertRaises(RuntimeError):
                app_parser.parse_document_full(msg_path)

    def test_html_file_to_markdown(self) -> None:
        html_path = self.tmp / "page.html"
        html_path.write_text(
            "<html><head><style>.x{}</style><script>var a=1;</script></head><body>"
            "<h1>시험 결과</h1><table><tr><th>항목</th><th>결과</th></tr><tr><td>pH</td><td>7.1</td></tr></table>"
            "</body></html>",
            encoding="utf-8",
        )
        parsed = app_parser.parse_document_full(html_path)
        self.assertEqual(parsed["source_kind"], "html")
        self.assertIn("시험 결과", parsed["full_text"])
        self.assertRegex(parsed["full_text"], r"\|\s*pH\s*\|\s*7\.1\s*\|")
        self.assertNotIn("var a=1", parsed["full_text"])

        # stdlib fallback when bs4 is unavailable
        with patch.dict(sys.modules, {"bs4": None}):
            md = source_formats.html_to_markdown("<table><tr><td>pH</td><td>7.1</td></tr></table><script>x()</script>")
        self.assertIn("pH", md)
        self.assertIn("7.1", md)
        self.assertNotIn("x()", md)


class TestMaxPathSafeNames(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="df_maxpath_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    async def test_long_msg_name_is_shortened_and_removable(self) -> None:
        long_name = ("RE_RE_FW_" + "필터밸리데이션결과협의및재시험요청건" * 8)[:150] + ".msg"
        safe = app_main._safe_dest_name(long_name)
        self.assertLessEqual(len(safe), 100)
        self.assertTrue(safe.endswith(".msg"))
        self.assertEqual(app_main._safe_dest_name("short.pdf"), "short.pdf")

        src_dir = self.tmp / "src"
        src_dir.mkdir()
        src = src_dir / "x.eml"
        src.write_bytes(b"Subject: hi\r\nFrom: a@b.c\r\n\r\nbody")
        # Simulate a long original name via a long eml file name (short enough for the OS here)
        long_src = src_dir / (("가" * 110) + ".eml")
        try:
            shutil.copy2(src, long_src)
        except OSError:
            self.skipTest("File system rejected long test file name")

        tmp_ws = self.tmp / "ws"
        job_id = "job_test_maxpath"
        sess = {"job_id": job_id, "slots": {s: [] for s in app_main.VALID_SLOTS}, "instructions": ""}
        with (
            patch.object(app_main, "TEMP_WORKSPACES_DIR", tmp_ws / "_tmp"),
            patch.object(app_main, "WORKSPACES_DIR", tmp_ws),
            patch.dict(app_main.SESSIONS, {job_id: sess}, clear=False),
        ):
            added = app_main._ingest_local_paths_sync(job_id, sess, "source_data", [long_src])
            self.assertEqual(len(added), 1)
            stored = added[0]
            self.assertLessEqual(len(stored), 100)
            meta = sess["slots"]["source_data"][0]
            self.assertEqual(meta["filename"], stored)
            self.assertEqual(meta["display_name"], long_src.name)
            self.assertTrue((tmp_ws / "_tmp" / job_id / "uploads" / "source_data" / stored).exists())

            await app_main.remove_slot_file(job_id, "source_data", stored)
            self.assertEqual(sess["slots"]["source_data"], [])
            self.assertFalse((tmp_ws / "_tmp" / job_id / "uploads" / "source_data" / stored).exists())

    def test_cleanup_flags_running_sessions_cancelled(self) -> None:
        tmp_ws = self.tmp / "ws2" / "_tmp"
        (tmp_ws / "job_old").mkdir(parents=True)
        old_sess = {"job_id": "job_old", "status": "running"}
        with (
            patch.object(app_main, "TEMP_WORKSPACES_DIR", tmp_ws),
            patch.dict(app_main.SESSIONS, {"job_old": old_sess}, clear=False),
        ):
            app_main._cleanup_temp_workspaces(keep_job_id="job_new")
            self.assertTrue(old_sess.get("cancelled"))
            self.assertNotIn("job_old", app_main.SESSIONS)


class TestBudgetAndChunking(unittest.TestCase):
    def test_token_estimate_is_korean_aware(self) -> None:
        self.assertGreater(large_source.estimate_tokens("가" * 1000), large_source.estimate_tokens("a" * 1000) * 3)

    def test_budget_resolves_api_provider_and_model_families(self) -> None:
        gem = large_source.resolve_token_budget({"api_key": "AIzaFake123"}, "api", "")
        self.assertEqual(gem["family"], "gemini_1m")
        self.assertEqual(large_source.resolve_token_budget({}, "api", "claude-sonnet-4-5")["family"], "claude_200k")
        self.assertEqual(large_source.resolve_token_budget({}, "openrouter", "google/gemini-2.5-pro")["family"], "gemini_1m")
        self.assertEqual(large_source.resolve_token_budget({}, "openai", "gpt-4o")["family"], "openai_128k")
        self.assertEqual(large_source.resolve_token_budget({}, "custom", "llama-3-70b")["family"], "conservative")

    def test_chunking_respects_page_boundaries_with_head_tail_overlap(self) -> None:
        pages = []
        for i in range(1, 31):
            body = f"TABLE-HEADER-{i} | Lot | Result\n" + ("row data 123.4 CFU\n" * 260)
            pages.append(f"--- [Page {i} / 30] ---\n{body}")
        text = "\n\n".join(pages)
        chunks = large_source.chunk_doc_text(text, limit=12_000)
        self.assertGreater(len(chunks), 2)
        for ch in chunks:
            self.assertTrue(ch["text"].lstrip().startswith("--- [Page"))
            self.assertRegex(ch["label"], r"^p\.\d+(~p\.\d+)?$")
        # second chunk overlap carries the previous page header (head) + tail
        self.assertIn("TABLE-HEADER-", chunks[1]["overlap"])
        self.assertIn("(중략)", chunks[1]["overlap"])
        # all pages present exactly once across chunks
        joined = "\n".join(c["text"] for c in chunks)
        for i in range(1, 31):
            self.assertEqual(joined.count(f"--- [Page {i} / 30] ---"), 1)

    def test_oversized_single_block_is_force_split(self) -> None:
        text = "--- [Sheet: Big] ---\n" + ("x" * 50_000) + "\nlast line"
        chunks = large_source.chunk_doc_text(text, limit=10_000)
        self.assertGreaterEqual(len(chunks), 5)
        self.assertTrue(all(len(c["text"]) <= 10_000 + 40 for c in chunks))
        self.assertTrue(chunks[1]["text"].startswith("--- [Sheet: Big] --- (계속)"))


class TestMapReduceCore(unittest.IsolatedAsyncioTestCase):
    def _entries(self, n_pages: int = 24) -> list[dict]:
        src_text = "\n\n".join(
            f"--- [Page {i} / {n_pages}] ---\n" + (f"측정 결과 {i}.5 CFU 적합 " * 120) for i in range(1, n_pages + 1)
        )
        return [
            {"slot": "source_data", "slot_label": "① 원천", "filename": "big.pdf", "page_count": n_pages, "text": src_text},
            {"slot": "exemplar", "slot_label": "② 선례", "filename": "ex.docx", "page_count": 3, "text": "선례 본문 " * 50},
        ]

    async def test_map_only_source_entries_and_keep_exemplar_verbatim(self) -> None:
        entries = self._entries()
        calls: list[dict] = []

        async def fake_call(prompt: str, **kw):
            calls.append(kw)
            m = re.search(r"\[추출 구간\] (\S+)", prompt)
            return (f"- 팩트 {m.group(1) if m else ''} [Page N]", "STOP", FAKE_META)

        budget = {"family": "t", "single_pass": 5_000, "reduce_max": 80_000}
        with patch.object(large_source, "_map_sleep", AsyncMock()):
            new_entries, info = await large_source.condense_entries_if_needed(
                "HEADER", entries, "TAIL", budget, fake_call,
                {"response_mode": "text", "quiet_log": True}, lambda _m: None, lambda: False,
            )
        self.assertTrue(info["applied"])
        self.assertEqual(new_entries[1]["text"], entries[1]["text"])  # exemplar untouched
        self.assertTrue(new_entries[0].get("map_reduced"))
        self.assertIn("1단계 무손실 팩트 추출본", new_entries[0]["text"])
        n_chunks = len(large_source.chunk_doc_text(entries[0]["text"]))
        self.assertEqual(len(calls), n_chunks)
        self.assertTrue(all(c.get("response_mode") == "text" and c.get("quiet_log") for c in calls))

    async def test_429_retry_uses_retry_after(self) -> None:
        entries = self._entries(4)
        state = {"n": 0}

        async def flaky(prompt: str, **kw):
            state["n"] += 1
            if state["n"] == 1:
                raise _Retry429(retry_after=2)
            return ("- 팩트 [Page 1]", "STOP", FAKE_META)

        sleep_mock = AsyncMock()
        budget = {"family": "t", "single_pass": 1_000, "reduce_max": 80_000}
        with patch.object(large_source, "_map_sleep", sleep_mock), patch.object(large_source, "MAP_STAGGER_SECONDS", 0):
            new_entries, info = await large_source.condense_entries_if_needed(
                "H", entries, "T", budget, flaky, {}, lambda _m: None, lambda: False,
            )
        self.assertTrue(info["applied"])
        sleep_mock.assert_any_await(2.0)

    async def test_max_tokens_triggers_auto_split_then_fail_fast(self) -> None:
        entries = self._entries(4)
        seq = {"n": 0}

        async def trunc_once(prompt: str, **kw):
            seq["n"] += 1
            if seq["n"] == 1:
                return ("partial", "MAX_TOKENS", FAKE_META)
            return ("- 팩트 [Page]", "STOP", FAKE_META)

        budget = {"family": "t", "single_pass": 1_000, "reduce_max": 80_000}
        with patch.object(large_source, "_map_sleep", AsyncMock()), patch.object(large_source, "MAP_CHUNK_CHAR_LIMIT", 10**9):
            with patch.object(large_source, "chunk_doc_text", lambda t, limit=None: [{"text": t, "label": "p.1~p.4", "overlap": ""}]):
                new_entries, _ = await large_source.condense_entries_if_needed(
                    "H", entries, "T", budget, trunc_once, {}, lambda _m: None, lambda: False,
                )
        self.assertEqual(seq["n"], 3)  # 1 truncated + 2 halves
        self.assertEqual(new_entries[0]["text"].count("- 팩트 [Page]"), 2)

        async def always_trunc(prompt: str, **kw):
            return ("partial", "MAX_TOKENS", FAKE_META)

        with patch.object(large_source, "_map_sleep", AsyncMock()):
            with self.assertRaises(large_source.MapStageError):
                await large_source.condense_entries_if_needed(
                    "H", self._entries(4), "T", budget, always_trunc, {}, lambda _m: None, lambda: False,
                )

    async def test_non_transient_error_fails_fast_and_cancel_stops(self) -> None:
        budget = {"family": "t", "single_pass": 1_000, "reduce_max": 80_000}

        async def boom(prompt: str, **kw):
            raise ValueError("invalid api key")

        with patch.object(large_source, "_map_sleep", AsyncMock()):
            with self.assertRaises(ValueError):
                await large_source.condense_entries_if_needed(
                    "H", self._entries(4), "T", budget, boom, {}, lambda _m: None, lambda: False,
                )

        never = AsyncMock(side_effect=AssertionError("must not call API after cancel"))
        with patch.object(large_source, "_map_sleep", AsyncMock()):
            with self.assertRaises(large_source.JobCancelled):
                await large_source.condense_entries_if_needed(
                    "H", self._entries(4), "T", budget, never, {}, lambda _m: None, lambda: True,
                )
        never.assert_not_awaited()

    async def test_chunk_ceiling_and_fixed_document_guard(self) -> None:
        budget = {"family": "t", "single_pass": 1_000, "reduce_max": 80_000}
        never = AsyncMock(side_effect=AssertionError("no call"))
        with patch.object(large_source, "MAP_MAX_CHUNKS", 1):
            with self.assertRaises(large_source.MapStageError):
                await large_source.condense_entries_if_needed(
                    "H", self._entries(40), "T", budget, never, {}, lambda _m: None, lambda: False,
                )
        huge_fixed = [
            {"slot": "exemplar", "slot_label": "②", "filename": "ex.docx", "text": "가" * 80_000},
            {"slot": "source_data", "slot_label": "①", "filename": "s.pdf", "text": "나" * 10_000},
        ]
        with self.assertRaises(large_source.MapStageError):
            await large_source.condense_entries_if_needed(
                "H", huge_fixed, "T", {"family": "t", "single_pass": 50_000, "reduce_max": 60_000},
                never, {}, lambda _m: None, lambda: False,
            )


class TestGenerationIntegration(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="df_large_int_"))
        self.out_dir = self.tmp / "out"
        self.out_dir.mkdir()

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    async def test_large_pdf_map_reduce_audit_sources_and_quick_refine(self) -> None:
        pdf = self.tmp / "vendor_120p.pdf"
        _make_pdf(pdf, 120, special={118: "Total count 7319.5 CFU observed"})
        job_dir = self.tmp / "job_big"
        job_dir.mkdir()
        job_state: dict = {"status": "draft", "logs": []}
        slot_files = {
            "source_data": [{"filename": pdf.name, "path": str(pdf)}],
            "exemplar": [],
            "target_draft": [],
            "reference": [],
        }
        text_calls = {"n": 0}

        async def fake_raw(prompt: str, settings, log_cb, **kw):
            if kw.get("response_mode") == "text":
                text_calls["n"] += 1
                return ("- 총균수 7319.5 CFU [Page 118]", "STOP", FAKE_META)
            return (json.dumps(VALID_SPEC, ensure_ascii=False), "STOP", FAKE_META)

        with (
            patch.object(orchestrator, "load_settings", return_value={"api_key": "AIzaFakeKey123"}),
            patch.object(orchestrator, "_call_direct_api_raw", side_effect=fake_raw),
            patch.object(orchestrator, "resolve_token_budget", return_value={"family": "t", "single_pass": 3_000, "reduce_max": 60_000}),
            patch.object(large_source, "_map_sleep", AsyncMock()),
            patch("app.docx_engine.build_docx_from_spec", return_value={"word_com_updated": False}),
        ):
            await orchestrator.run_generation_job(
                job_dir=job_dir,
                job_state=job_state,
                slot_files_meta=slot_files,
                routing=BASE_ROUTING,
                instructions="",
                prev_eff_date="",
                author="테스터",
                output_format="docx",
                provider="api",
                model="gemini-2.5-pro",
                output_dir=str(self.out_dir),
                output_filename="big_out",
                detail_level="balanced",
            )

        self.assertEqual(job_state["status"], "completed", msg=job_state.get("error"))
        self.assertGreater(text_calls["n"], 0)
        logs = "\n".join(job_state["logs"])
        self.assertIn("대용량 원천 감지", logs)
        self.assertIn("1단계 팩트 추출 진행 중", logs)

        result = json.loads((job_dir / "result.json").read_text(encoding="utf-8"))
        self.assertIn("vendor_120p.pdf", result["processing_note"])
        verified = {t["token"]: t["matched_source"] for t in result["audit"]["verified_traces"]}
        self.assertIn("(p.118)", verified.get("7319.5", ""))

        ctx = json.loads((job_dir / "bridge_context.json").read_text(encoding="utf-8"))
        self.assertNotIn("parsed_slots", ctx)
        self.assertEqual(ctx["audit_sources_file"], "audit_sources.json")
        audit_src = json.loads((job_dir / "audit_sources.json").read_text(encoding="utf-8"))
        pdf_doc = audit_src["source_data"][0]
        self.assertEqual(len(pdf_doc["pages"]), 120)
        self.assertNotIn("full_text", pdf_doc)  # no duplicate storage for paged docs

        # Quick Refine (no AI) re-audits using audit_sources.json
        refine_state: dict = {"status": "completed", "logs": []}
        never = AsyncMock(side_effect=AssertionError("AI must not be called"))
        with (
            patch.object(orchestrator, "load_settings", return_value={"api_key": "AIzaFakeKey123"}),
            patch.object(orchestrator, "_call_direct_api_raw", never),
            patch("app.docx_engine.build_docx_from_spec", return_value={"word_com_updated": False}),
        ):
            await orchestrator.run_quick_refine_job(job_dir, refine_state, "")
        self.assertEqual(refine_state["status"], "completed", msg=refine_state.get("error"))
        verified2 = {t["token"]: t["matched_source"] for t in refine_state["result"]["audit"]["verified_traces"]}
        self.assertIn("(p.118)", verified2.get("7319.5", ""))

    async def test_cancelled_job_never_calls_api(self) -> None:
        src = self.tmp / "s.txt"
        src.write_text("data 1.5", encoding="utf-8")
        job_dir = self.tmp / "job_cancel"
        job_dir.mkdir()
        job_state: dict = {"status": "draft", "logs": [], "cancelled": True}
        never = AsyncMock(side_effect=AssertionError("no API after cancel"))
        with (
            patch.object(orchestrator, "load_settings", return_value={"api_key": "AIzaFakeKey123"}),
            patch.object(orchestrator, "_call_direct_api_raw", never),
        ):
            await orchestrator.run_generation_job(
                job_dir=job_dir,
                job_state=job_state,
                slot_files_meta={"source_data": [{"filename": "s.txt", "path": str(src)}], "exemplar": [], "target_draft": [], "reference": []},
                routing=BASE_ROUTING,
                instructions="",
                prev_eff_date="",
                author="t",
                output_format="docx",
                provider="api",
                model="gemini-2.5-pro",
                output_dir=str(self.out_dir),
            )
        self.assertEqual(job_state["status"], "cancelled")
        never.assert_not_awaited()
        self.assertFalse((job_dir / "result.json").exists())


if __name__ == "__main__":
    unittest.main()
