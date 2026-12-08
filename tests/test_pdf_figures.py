from __future__ import annotations

import io
import shutil
import tempfile
import unittest
from pathlib import Path

import pymupdf
from PIL import Image, ImageDraw

from app.pdf_figures import (
    extract_selected_figures,
    format_figure_anchor,
    scan_pdf_figures,
)


def _make_png_bytes(width: int, height: int, color: tuple[int, int, int], accent: tuple[int, int, int] = (20, 90, 180)) -> bytes:
    img = Image.new("RGB", (width, height), color)
    draw = ImageDraw.Draw(img)
    draw.rectangle([4, 4, max(5, width - 5), max(5, height - 5)], outline=accent, width=3)
    draw.line([0, 0, width, height], fill=accent, width=2)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


class PdfFiguresTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="df_pdffig_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_repeated_logo_filtered_by_md5_digest(self) -> None:
        pdf_path = self.tmp_dir / "logos.pdf"
        logo_bytes = _make_png_bytes(220, 90, (240, 240, 240), (10, 40, 120))
        real_bytes = _make_png_bytes(420, 280, (225, 240, 255), (0, 100, 200))

        doc = pymupdf.open()
        for idx in range(8):
            page = doc.new_page(width=595, height=842)
            # Header logo inside top band
            page.insert_image(pymupdf.Rect(420, 20, 560, 55), stream=logo_bytes)
            # Also put same logo bytes in body on every page (even with new stream copy -> same MD5 digest)
            page.insert_image(pymupdf.Rect(50, 120, 200, 200), stream=bytes(logo_bytes))
            if idx == 3:
                page.insert_image(pymupdf.Rect(100, 260, 480, 500), stream=real_bytes)
                page.insert_text((100, 520), "Figure 1: Main Manipulator Overview", fontsize=11)
        doc.save(pdf_path)
        doc.close()

        cat = scan_pdf_figures(pdf_path, id_prefix="T1")
        self.assertEqual(cat["figure_count"], 1)
        fig = cat["figures"][0]
        self.assertEqual(fig["page"], 4)
        self.assertIn("Figure 1: Main Manipulator Overview", fig["caption"])
        self.assertGreaterEqual(cat["filtered_repeated_digests"], 1)

    def test_embedded_vs_nested_overlay_classification(self) -> None:
        pdf_path = self.tmp_dir / "nested.pdf"
        hmi_base = _make_png_bytes(600, 360, (210, 225, 240), (30, 60, 140))
        hmi_clean = _make_png_bytes(620, 360, (200, 235, 220), (20, 120, 80))
        popup_img = _make_png_bytes(240, 160, (255, 230, 180), (180, 50, 20))

        doc = pymupdf.open()
        p1 = doc.new_page(width=595, height=842)
        p1.insert_text((80, 160), "9.7.4 Start screen - 1", fontsize=12)
        p1.insert_image(pymupdf.Rect(120, 200, 500, 420), stream=hmi_clean)

        p2 = doc.new_page(width=595, height=842)
        p2.insert_text((80, 160), "9.7.5.1 Login", fontsize=12)
        p2.insert_image(pymupdf.Rect(120, 200, 500, 420), stream=hmi_base)
        p2.insert_image(pymupdf.Rect(220, 250, 400, 365), stream=popup_img)
        doc.save(pdf_path)
        doc.close()

        cat = scan_pdf_figures(pdf_path, id_prefix="HMI")
        self.assertEqual(cat["figure_count"], 2)
        f1, f2 = cat["figures"]
        self.assertEqual(f1["page"], 1)
        self.assertEqual(f1["extraction_mode"], "embedded")
        self.assertEqual(f2["page"], 2)
        self.assertEqual(f2["extraction_mode"], "rendered_crop")
        self.assertEqual(f2["member_count"], 2)

    def test_composite_callouts_included_and_legend_table_excluded(self) -> None:
        pdf_path = self.tmp_dir / "composite.pdf"
        base_img = _make_png_bytes(400, 300, (230, 235, 240), (40, 40, 40))

        doc = pymupdf.open()
        page = doc.new_page(width=595, height=842)
        page.insert_text((70, 120), "3.2 Laminar Flow Unit", fontsize=13)
        page.insert_image(pymupdf.Rect(140, 160, 340, 320), stream=base_img)
        # Vector arrow extending to the right toward callout label "Valve A"
        shape = page.new_shape()
        shape.draw_line(pymupdf.Point(330, 230), pymupdf.Point(395, 230))
        shape.finish(color=(0, 0, 0), width=1.5)
        shape.commit()
        page.insert_text((400, 233), "Valve A", fontsize=10)
        page.insert_text((140, 342), "Figure 5: Laminar flow unit", fontsize=10)
        # Legend table below caption that MUST NOT leak into crop
        page.insert_text((140, 380), "Pos. Designation", fontsize=10)
        shape2 = page.new_shape()
        shape2.draw_rect(pymupdf.Rect(135, 368, 460, 430))
        shape2.finish(color=(0, 0, 0), width=1.0)
        shape2.commit()
        doc.save(pdf_path)
        doc.close()

        cat = scan_pdf_figures(pdf_path, id_prefix="CMP")
        self.assertEqual(cat["figure_count"], 1)
        fig = cat["figures"][0]
        self.assertEqual(fig["extraction_mode"], "rendered_crop")
        self.assertIn("Valve A", " ".join(fig["callout_labels"]))

        extracted = extract_selected_figures(
            cat["figures"],
            [fig["figure_id"]],
            self.tmp_dir / "out",
            use_layout_assist=False,
        )
        res = extracted[fig["figure_id"]]
        clip = res["clip_bbox"]
        # Extended right to include "Valve A" (> 395pt)
        self.assertGreater(clip[2], 395.0)
        # Stopped cleanly ABOVE "Figure 5" caption (342) and "Pos. Designation" (380)
        self.assertLess(clip[3], 342.0)

    def test_side_by_side_pair_merged_under_single_caption(self) -> None:
        pdf_path = self.tmp_dir / "pair.pdf"
        left_img = _make_png_bytes(220, 340, (235, 240, 245), (20, 80, 120))
        right_img = _make_png_bytes(220, 340, (240, 235, 245), (120, 40, 80))

        doc = pymupdf.open()
        page = doc.new_page(width=595, height=842)
        page.insert_text((130, 165), "Front side", fontsize=10)
        page.insert_text((360, 165), "Backside", fontsize=10)
        page.insert_image(pymupdf.Rect(120, 180, 240, 380), stream=left_img)
        page.insert_image(pymupdf.Rect(330, 180, 450, 380), stream=right_img)
        page.insert_text((120, 405), "Figure 24 Material Transfer Chamber (MTC)", fontsize=10)
        doc.save(pdf_path)
        doc.close()

        cat = scan_pdf_figures(pdf_path, id_prefix="PR")
        self.assertEqual(cat["figure_count"], 1)
        fig = cat["figures"][0]
        self.assertEqual(fig["member_count"], 2)
        self.assertEqual(fig["caption"], "Figure 24 Material Transfer Chamber (MTC)")
        self.assertLessEqual(fig["bbox"][0], 121.0)
        self.assertGreaterEqual(fig["bbox"][2], 449.0)

    def test_toc_list_of_figures_page_skipped(self) -> None:
        pdf_path = self.tmp_dir / "toc.pdf"
        img_bytes = _make_png_bytes(300, 200, (230, 230, 230), (10, 10, 10))
        doc = pymupdf.open()
        page = doc.new_page(width=595, height=842)
        page.insert_image(pymupdf.Rect(120, 150, 420, 350), stream=img_bytes)
        for i in range(1, 7):
            page.insert_text((80, 400 + i * 20), f"Figure {i} Something on plant ........................................ {10 + i}", fontsize=10)
        doc.save(pdf_path)
        doc.close()

        cat = scan_pdf_figures(pdf_path, id_prefix="TOC")
        self.assertEqual(cat["figure_count"], 0)
        self.assertEqual(cat["toc_pages_skipped"], [1])

    def test_pure_vector_figure_recovered_via_cluster_drawings(self) -> None:
        pdf_path = self.tmp_dir / "vector.pdf"
        doc = pymupdf.open()
        page = doc.new_page(width=595, height=842)
        page.insert_text((70, 120), "6.1 Pneumatic Seal Schematic", fontsize=12)
        sh = page.new_shape()
        sh.draw_rect(pymupdf.Rect(140, 180, 440, 360))
        sh.draw_line(pymupdf.Point(140, 270), pymupdf.Point(440, 270))
        sh.draw_circle(pymupdf.Point(290, 270), 40)
        sh.finish(color=(0.1, 0.2, 0.7), width=2.0)
        sh.commit()
        page.insert_text((140, 385), "Figure 3: Example pneumatic gaskets", fontsize=10)
        doc.save(pdf_path)
        doc.close()

        cat = scan_pdf_figures(pdf_path, id_prefix="VEC")
        self.assertEqual(cat["figure_count"], 1)
        fig = cat["figures"][0]
        self.assertEqual(fig["extraction_mode"], "vector_crop")
        self.assertEqual(fig["caption"], "Figure 3: Example pneumatic gaskets")

        extracted = extract_selected_figures(
            cat["figures"],
            [fig["figure_id"]],
            self.tmp_dir / "vec_out",
            use_layout_assist=False,
        )
        out_p = Path(extracted[fig["figure_id"]]["output_path"])
        self.assertTrue(out_p.is_file())
        with Image.open(out_p) as im:
            self.assertGreater(im.width, 100)
            self.assertGreater(im.height, 80)

    def test_extract_image_trim_and_resize(self) -> None:
        pdf_path = self.tmp_dir / "wide.pdf"
        # Create a 2000x1000 raster with wide white margin around a central colored box
        raw = Image.new("RGB", (2000, 1000), (255, 255, 255))
        draw = ImageDraw.Draw(raw)
        draw.rectangle([300, 200, 1700, 800], fill=(200, 220, 245), outline=(10, 50, 130), width=6)
        buf = io.BytesIO()
        raw.save(buf, format="PNG")

        doc = pymupdf.open()
        page = doc.new_page(width=595, height=842)
        page.insert_text((70, 120), "9.7.10 Wide Overview", fontsize=12)
        page.insert_image(pymupdf.Rect(70, 160, 520, 385), stream=buf.getvalue())
        doc.save(pdf_path)
        doc.close()

        cat = scan_pdf_figures(pdf_path, id_prefix="RSZ")
        self.assertEqual(cat["figure_count"], 1)
        fig = cat["figures"][0]
        extracted = extract_selected_figures(
            cat["figures"],
            [fig["figure_id"]],
            self.tmp_dir / "rsz_out",
            max_width_px=900,
            use_layout_assist=False,
        )
        res = extracted[fig["figure_id"]]
        self.assertEqual(res["width_px"], 900)
        # Trimming 300px outer margins turns 1400x600 content (~2.33:1) instead of 2.0:1
        self.assertLess(res["height_px"], 440)
        self.assertTrue(Path(res["output_path"]).is_file())

    def test_format_figure_anchor(self) -> None:
        f_cap = {
            "figure_id": "IMG-004",
            "source_filename": "FDS.pdf",
            "page": 28,
            "caption": "Figure 4: Overview manipulation unit",
            "section_heading": "3.1 Manipulation unit",
            "near_title": "",
            "callout_labels": ["1", "Isolator Doors", "Transfer port"],
        }
        anchor1 = format_figure_anchor(f_cap)
        self.assertIn("[도해 자산: IMG-004 | FDS.pdf p.28 | Figure 4: Overview manipulation unit | 라벨: Isolator Doors, Transfer port]", anchor1)

        f_hmi = {
            "figure_id": "IMG-089",
            "source_filename": "IFO.pdf",
            "page": 210,
            "caption": "",
            "section_heading": "9.7.13.1 Operator / General / Mode – 400012",
            "near_title": "Open screen 400012 Operator / Mode",
            "callout_labels": [],
        }
        anchor2 = format_figure_anchor(f_hmi)
        self.assertEqual(
            anchor2,
            "[도해 자산: IMG-089 | IFO.pdf p.210 | 9.7.13.1 Operator / General / Mode – 400012 — Open screen 400012 Operator / Mode]",
        )

    def test_bitmap_numbered_bold_heading_and_short_prose_keep_hmi_embedded(self) -> None:
        pdf_path = self.tmp_dir / "optima_hmi.pdf"
        badge_bytes = _make_png_bytes(91, 25, (255, 255, 255), (0, 0, 0))
        hmi_bytes = _make_png_bytes(1094, 615, (220, 225, 230), (30, 90, 160))

        doc = pymupdf.open()
        page = doc.new_page(width=595, height=842)
        # Mimic Optima IFO page 111: bitmap section number '5.2.15' + bold unnumbered heading + HMI screenshot + short prose below
        page.insert_image(pymupdf.Rect(71.2, 114.6, 104.2, 123.9), stream=badge_bytes)
        page.insert_text((127.6, 124.0), "Security functions - Screen 000056", fontsize=12, fontname="hebo")
        page.insert_image(pymupdf.Rect(127.6, 134.0, 521.6, 355.6), stream=hmi_bytes)
        page.insert_text((127.6, 372.0), "Functions can be switched on or off.", fontsize=11, fontname="helv")
        doc.save(pdf_path)
        doc.close()

        cat = scan_pdf_figures(pdf_path, id_prefix="OPT")
        self.assertEqual(cat["figure_count"], 1)
        fig = cat["figures"][0]
        self.assertEqual(fig["extraction_mode"], "embedded")
        self.assertEqual(fig["section_heading"], "Security functions - Screen 000056")
        self.assertEqual(fig["callout_labels"], [])

        extracted = extract_selected_figures(
            cat["figures"],
            [fig["figure_id"]],
            self.tmp_dir / "opt_out",
            use_layout_assist=False,
        )
        res = extracted[fig["figure_id"]]
        self.assertEqual(res["used_extraction_mode"], "embedded")
        self.assertEqual(res["width_px"], 1094)
        self.assertEqual(res["height_px"], 615)

    def test_composite_excludes_top_bold_heading_and_bottom_numbered_legend_while_keeping_icon(self) -> None:
        pdf_path = self.tmp_dir / "optima_composite.pdf"
        badge_bytes = _make_png_bytes(72, 25, (255, 255, 255), (0, 0, 0))
        base_bytes = _make_png_bytes(600, 380, (235, 238, 242), (40, 40, 40))
        icon_bytes = _make_png_bytes(100, 87, (255, 210, 0), (0, 0, 0))

        doc = pymupdf.open()
        page = doc.new_page(width=595, height=842)
        # Top left bitmap badge + bold heading just above the diagram
        page.insert_image(pymupdf.Rect(71.2, 114.6, 97.3, 123.9), stream=badge_bytes)
        page.insert_text((127.6, 124.0), "Structure of the screens", fontsize=12, fontname="hebo")
        # Base diagram
        page.insert_image(pymupdf.Rect(150.0, 145.0, 450.0, 340.0), stream=base_bytes)
        # Leader line extending right to small warning icon + callout '1'
        sh = page.new_shape()
        sh.draw_line(pymupdf.Point(440.0, 230.0), pymupdf.Point(490.0, 230.0))
        sh.finish(color=(0, 0, 0), width=1.5)
        sh.commit()
        page.insert_image(pymupdf.Rect(486.0, 215.0, 520.0, 245.0), stream=icon_bytes)
        page.insert_text((525.0, 234.0), "1", fontsize=11, fontname="helv")
        # Numbered legend entry directly below diagram that MUST NOT leak into crop
        page.insert_text((150.0, 362.0), "1 Status bar (header)", fontsize=11, fontname="hebo")
        doc.save(pdf_path)
        doc.close()

        cat = scan_pdf_figures(pdf_path, id_prefix="OCMP")
        self.assertEqual(cat["figure_count"], 1)
        fig = cat["figures"][0]
        self.assertEqual(fig["extraction_mode"], "rendered_crop")
        self.assertEqual(fig["section_heading"], "Structure of the screens")

        extracted = extract_selected_figures(
            cat["figures"],
            [fig["figure_id"]],
            self.tmp_dir / "ocmp_out",
            use_layout_assist=False,
        )
        clip = extracted[fig["figure_id"]]["clip_bbox"]
        # Top edge must be strictly below the heading & badge (y1 ~ 126.0)
        self.assertGreater(clip[1], 126.0)
        # Bottom edge must be strictly above "1 Status bar (header)" (y0 ~ 351.0)
        self.assertLess(clip[3], 351.0)
        # Right edge must include both the warning icon (520.0) and callout '1' (> 525.0)
        self.assertGreater(clip[2], 525.0)


if __name__ == "__main__":
    unittest.main()
