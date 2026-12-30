import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from PyQt6.QtGui import QColor, QImage, QTextCursor

from rendering import (
    RenderConfig,
    _document,
    background_page,
    ensure_application,
    load_preset,
    render_image,
    resource_path,
    save_image,
    save_preset,
)


class RenderingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_application(headless=True)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name).resolve()
        background = QImage(240, 180, QImage.Format.Format_ARGB32)
        background.fill(QColor("white"))
        self.background = self.directory / "paper.png"
        self.assertTrue(background.save(str(self.background)))
        self.config = RenderConfig(
            text="你好 <b> & 文字\n第二行\n第三行",
            bg_path=str(self.background),
            x=10,
            y=10,
            rect_width=200,
            rect_height=35,
        )

    def test_literal_text_clip_and_original_canvas(self):
        document = _document(self.config)
        self.assertEqual(document.toPlainText(), self.config.text)
        result = render_image(self.config)
        self.assertEqual((result.width(), result.height()), (240, 180))
        self.assertTrue(
            any(
                result.pixelColor(x, y) != QColor("white")
                for y in range(10, 45)
                for x in range(10, 210)
            )
        )
        self.assertTrue(
            all(
                result.pixelColor(x, y) == QColor("white")
                for y in range(45, 180)
                for x in range(240)
            )
        )
        self.assertTrue(
            all(
                result.pixelColor(x, y) == QColor("white")
                for y in range(180)
                for x in range(210, 240)
            )
        )
        self.assertEqual(
            render_image(replace(self.config, text="")).pixelColor(20, 20), QColor("white")
        )

    def test_preview_hits_follow_wrapped_ink_with_and_without_variation(self):
        for jitter in (0, 3):
            config = replace(
                self.config,
                text="甲乙丙丁戊己",
                font_size=22,
                font_spacing=0.1,
                rect_width=75,
                rect_height=162,
                offset_x=3,
                jitter_y=jitter,
                size_jitter=jitter,
                stroke_jitter=jitter,
            )
            hits = []
            image = render_image(config, hits=hits)
            self.assertEqual(image, render_image(config))
            self.assertEqual([hit.start for hit in hits], list(range(6)))
            self.assertEqual([hit.line for hit in hits], [0, 0, 2, 2, 4, 4])
            for hit in hits:
                box = hit.bounds.toAlignedRect()
                self.assertTrue(
                    any(
                        image.pixelColor(x, y) != QColor("white")
                        for y in range(box.top(), box.bottom() + 1)
                        for x in range(box.left(), box.right() + 1)
                    )
                )
            render_image(replace(config, rect_height=36), hits=hits)
            self.assertEqual([hit.start for hit in hits], [0, 1])
            render_image(replace(config, text=""), hits=hits)
            self.assertEqual(hits, [])

    def test_repeated_characters_vary_in_shape_and_reproduce_with_seed(self):
        # With fixed 48 px advances, a change inside the individual ink bounds
        # cannot be explained by translating the entire character.
        config = replace(
            self.config, text="春春春春", font_size=36, font_spacing=0, rect_height=100
        )

        def ink_shapes(image):
            shapes = []
            for left in range(config.x, config.x + 192, 48):
                points = {
                    (x, y)
                    for y in range(config.y, config.y + 80)
                    for x in range(left, left + 48)
                    if image.pixelColor(x, y).red() < 160
                }
                self.assertTrue(points)
                x0 = min(x for x, y in points)
                y0 = min(y for x, y in points)
                shapes.append(frozenset((x - x0, y - y0) for x, y in points))
            return set(shapes)

        original = render_image(config)
        self.assertEqual(original, render_image(replace(config, seed=9)))
        varied = replace(config, stroke_jitter=5, seed=9)
        image = render_image(varied)
        self.assertEqual(len(ink_shapes(image)), 4)
        self.assertEqual(image, render_image(varied))
        self.assertNotEqual(image, render_image(replace(varied, seed=10)))
        for name in ("jitter_x", "jitter_y", "size_jitter"):
            with self.subTest(name=name):
                self.assertNotEqual(original, render_image(replace(config, **{name: 10})))

    def test_signed_offset_and_variations_stay_inside_the_clip(self):
        config = replace(self.config, text="\n春", rect_height=38)
        empty = render_image(replace(config, text=""))
        self.assertEqual(render_image(config), empty)
        for strength in (0, 4):
            shifted = replace(config, offset_y=-45, offset_x=14, stroke_jitter=strength)
            image = render_image(shifted)
            self.assertNotEqual(image, empty)
            self.assertEqual(
                image.copy(0, 0, 24, image.height()), empty.copy(0, 0, 24, image.height())
            )
        varied = replace(
            config,
            text="春春春春春春春\n秋秋秋秋秋秋",
            offset_x=-12,
            offset_y=-8,
            jitter_x=12,
            jitter_y=8,
            stroke_jitter=6,
            size_jitter=20,
        )
        image = render_image(varied)
        self.assertNotEqual(image, empty)
        for x, y, w, h in ((0, 0, 240, 10), (0, 48, 240, 132), (0, 0, 10, 180), (210, 0, 30, 180)):
            self.assertEqual(image.copy(x, y, w, h), empty.copy(x, y, w, h))

    def test_wujia_spacing_in_mixed_text_and_legacy_presets(self):
        def gap_after(document, position):
            cursor = QTextCursor(document)
            cursor.setPosition(position + 1)
            return cursor.charFormat().font().letterSpacing()

        preset = self.directory / "legacy.json"
        preset.write_text(
            json.dumps(
                {
                    "font_path": str(resource_path("fonts/未知手写体_1.ttf")),
                    "text": "编号2026-12-29 A1b2C3\r\n😀jjtt",
                    "font_spacing": -0.2,
                    "rect_width": 160,
                }
            ),
            encoding="utf-8",
        )
        legacy = load_preset(preset)
        for requested in (0.1, 0, -0.2, -0.35):
            with self.subTest(spacing=requested):
                config = replace(legacy, font_spacing=requested)
                document = _document(config)
                self.assertEqual(document.toPlainText(), config.text.replace("\r\n", "\n"))
                self.assertAlmostEqual(gap_after(document, 0), requested * 32, delta=0.02)
                # Include both hyphens and the final letter after a UTF-16 surrogate pair.
                for index in (1, 2, 6, 9, 13, 14, document.characterCount() - 2):
                    self.assertGreater(gap_after(document, index), 0)
                document.documentLayout().documentSize()
                self.assertGreater(document.begin().layout().lineCount(), 1)
                natural = _document(replace(config, size_jitter=6, jitter_x=1, stroke_jitter=3))
                self.assertGreater(gap_after(natural, 2), gap_after(document, 2))

        ordinary = _document(replace(self.config, text="A1b2C3", font_spacing=-0.2))
        self.assertAlmostEqual(gap_after(ordinary, 0), -6.4, delta=0.02)

    def test_preset_roundtrip_and_relative_resources(self):
        path = self.directory / "preset.json"
        save_preset(self.config, path)
        loaded = load_preset(path)
        self.assertEqual(loaded, self.config)
        self.assertIn('"bg_path": "paper.png"', path.read_text(encoding="utf-8"))
        path.write_text('{"font_size": 28}')
        self.assertEqual(load_preset(path), RenderConfig(font_size=28))
        path.write_text('{"font_size": "large"}')
        with self.assertRaises(ValueError):
            load_preset(path)

    def test_pdf_background_pages_render_and_preserve_page_selection(self):
        path = self.directory / "two-pages.pdf"
        path.write_bytes((Path(__file__).parent / "fixtures/two-pages.pdf").read_bytes())

        first = render_image(replace(self.config, bg_path=str(path)))
        second_config = replace(self.config, bg_path=str(path), pdf_page=2)
        self.assertEqual(background_page(second_config)[1], 2)
        second = render_image(second_config)
        self.assertEqual((first.width(), first.height()), (594, 840))
        self.assertEqual(first.size(), second.size())
        self.assertEqual(first.pixelColor(first.width() // 2, first.height() // 2), QColor("red"))
        self.assertEqual(
            second.pixelColor(second.width() // 2, second.height() // 2), QColor("blue")
        )
        self.assertEqual(second.pixelColor(0, 0), QColor("white"))

        preset = self.directory / "pdf-page.json"
        save_preset(second_config, preset)
        self.assertEqual(load_preset(preset), second_config)
        with self.assertRaisesRegex(ValueError, "PDF 页码超出范围"):
            render_image(replace(second_config, pdf_page=3))

    def test_invalid_pdf_reports_specific_error(self):
        path = self.directory / "broken.pdf"
        path.write_bytes(b"not a PDF document")
        with self.assertRaisesRegex(ValueError, "损坏或不是有效的 PDF"):
            render_image(replace(self.config, bg_path=str(path)))

    def test_invalid_inputs_fail_cleanly(self):
        for updates in (
            {"font_path": str(self.directory / "missing.ttf")},
            {"bg_path": str(self.directory / "missing.png")},
            {"font_size": 0},
            {"rect_height": -1},
            {"font_color": "invalid color"},
            {"line_spacing": float("nan")},
            {"offset_x": -8193},
            {"offset_y": 8193},
            {"size_jitter": 31},
            {"jitter_x": -1},
            {"jitter_y": True},
            {"stroke_jitter": 11},
            {"seed": 2_147_483_648},
        ):
            with self.subTest(updates=updates), self.assertRaises(ValueError):
                render_image(replace(self.config, **updates))
        bad_font = self.directory / "broken.ttf"
        bad_font.write_text("not a font")
        with self.assertRaises(ValueError):
            render_image(replace(self.config, font_path=str(bad_font)))

    def test_atomic_export_and_explicit_overwrite(self):
        image = render_image(self.config)
        path = self.directory / "result.png"
        self.assertEqual(save_image(image, path), path)
        self.assertEqual(QImage(str(path)).size(), image.size())
        old_data = path.read_bytes()
        with self.assertRaises(FileExistsError):
            save_image(image, path)
        self.assertEqual(old_data, path.read_bytes())
        save_image(image, path, overwrite=True)
        with self.assertRaises(ValueError):
            save_image(image, self.directory / "result.txt")
        nested = self.directory / "nested" / "result.png"
        save_image(image, nested)
        self.assertTrue(nested.is_file())
        with self.assertRaises(OSError):
            save_image(image, path / "result.png")

    def test_bundled_assets_do_not_depend_on_working_directory(self):
        previous = Path.cwd()
        try:
            os.chdir(self.directory)
            result = render_image(RenderConfig(text="跨目录启动"))
            self.assertEqual(result.size(), QImage(str(resource_path("bgs/letter.png"))).size())
        finally:
            os.chdir(previous)


if __name__ == "__main__":
    unittest.main()
