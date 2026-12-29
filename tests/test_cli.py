import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from PyQt6.QtGui import QColor, QImage

ROOT = Path(__file__).resolve().parents[1]


class CLITests(unittest.TestCase):
    def run_cli(self, *args, cwd=None, input=None):
        return subprocess.run(
            [sys.executable, str(ROOT / "cli.py"), *args],
            cwd=cwd,
            input=input,
            text=True,
            capture_output=True,
            timeout=30,
        )

    def test_external_directory_stdin_preset_and_overwrite(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "letter.png"
            preset = Path(directory) / "layout.json"
            result = self.run_cli(
                "render",
                "--text-file",
                "-",
                "--output",
                str(output),
                "--offset-x",
                "-3",
                "--offset-y",
                "2",
                "--size-jitter",
                "6",
                "--jitter-x",
                "1",
                "--jitter-y",
                "2",
                "--stroke-jitter",
                "3",
                "--seed",
                "42",
                "--save-preset",
                str(preset),
                cwd=directory,
                input="你好 <世界> & 朋友\n第二行",
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout)["path"], str(output.resolve()))
            self.assertEqual(
                (QImage(str(output)).width(), QImage(str(output)).height()), (724, 1024)
            )
            params = json.loads(preset.read_text(encoding="utf-8"))
            self.assertEqual(
                (params["offset_x"], params["stroke_jitter"], params["seed"]), (-3, 3, 42)
            )
            initial = output.read_bytes()
            blocked = self.run_cli(
                "render", "--text", "替换", "--output", str(output), cwd=directory
            )
            self.assertNotEqual(blocked.returncode, 0)
            self.assertEqual(output.read_bytes(), initial)
            restored = self.run_cli(
                "render", "--preset", str(preset), "--output", str(output), "--force", cwd=directory
            )
            self.assertEqual(restored.returncode, 0, restored.stderr)
            self.assertEqual(output.read_bytes(), initial)

    def test_errors_and_assets(self):
        assets = self.run_cli("assets")
        self.assertEqual(assets.returncode, 0, assets.stderr)
        self.assertTrue(all(Path(font).is_file() for font in json.loads(assets.stdout)["fonts"]))
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "invalid.png"
            result = self.run_cli(
                "render", "--text", "test", "--width", "-1", "--output", str(output)
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertNotIn("Traceback", result.stderr)
            self.assertFalse(output.exists())

    def test_pdf_page_option_is_saved_in_preset(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pdf_path = root / "paper.pdf"
            pdf_path.write_bytes((Path(__file__).parent / "fixtures/two-pages.pdf").read_bytes())
            output = root / "page-two.png"
            preset = root / "layout.json"
            result = self.run_cli(
                "render",
                "--text",
                "千笔",
                "--background",
                str(pdf_path),
                "--pdf-page",
                "2",
                "--output",
                str(output),
                "--save-preset",
                str(preset),
                cwd=directory,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            image = QImage(str(output))
            self.assertEqual(
                image.pixelColor(image.width() // 2, image.height() // 2), QColor("blue")
            )
            self.assertEqual(json.loads(preset.read_text(encoding="utf-8"))["pdf_page"], 2)
            self.assertIn("千笔", self.run_cli("--help").stdout)


if __name__ == "__main__":
    unittest.main()
