import hashlib
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

import vk_output


class PreviewTests(unittest.TestCase):
    def setUp(self):
        self.log = Path(self.enterContext(tempfile.TemporaryDirectory())) / "build.log"

    def preview(self, cursor=None):
        with self.log.open("rb") as stream:
            result = vk_output.preview(stream, cursor)
        summary, cursor = result.rsplit("--since ", 1)
        return summary, cursor

    def test_diagnostic_in_middle_and_bound(self):
        lines = [f"normal {n}" for n in range(5000)]
        lines[2499] = "Traceback in the middle"
        self.log.write_text("\n".join(lines) + "\n")
        text, cursor = self.preview()
        self.assertIn("2500 | Traceback in the middle", text)
        self.assertIn("4990 lines omitted", text)
        self.assertIn("5000 | normal 4999", text)
        self.assertIn(hashlib.sha256(self.log.read_bytes()).hexdigest(), cursor)
        self.assertLess(len(text), 1000)

    def test_same_content_appended_is_still_meaningful(self):
        self.log.write_text("failed\n")
        _, cursor = self.preview()
        empty, same = self.preview(cursor)
        self.assertEqual(cursor, same)
        self.assertIn("0 lines", empty)
        with self.log.open("a") as stream:
            stream.write("failed\n")
        result, _ = self.preview(cursor)
        self.assertNotIn("1 | failed", result)
        self.assertIn("2 | failed", result)

    def test_rewrite_truncation_and_invalid_cursor(self):
        self.log.write_text("original\n")
        _, cursor = self.preview()
        for text in ("modified\nmore\n", "", "x"):
            self.log.write_text(text)
            with self.assertRaises(ValueError):
                self.preview(cursor)
        with self.assertRaises(ValueError):
            self.preview("bogus")

    def test_partial_line_is_rechecked(self):
        self.log.write_bytes(b"ok\nER")
        result, cursor = self.preview()
        self.assertIn("Unfinished", result)
        with self.log.open("ab") as stream:
            stream.write(b"ROR happened\n")
        result, _ = self.preview(cursor)
        self.assertIn("1 pattern hits", result)
        self.assertIn("2 | ERROR happened", result)

    def test_long_line_and_bounded_diagnostics(self):
        self.log.write_text(("a" * (vk_output.CHUNK - 3) + " ERROR " + "b" * 90 + "\n") * 50)
        result, _ = self.preview()
        self.assertIn("50 pattern hits", result)
        self.assertIn("[clipped]", result)
        self.assertLess(len(result), 7500)

    def test_rejects_binary(self):
        self.log.write_bytes(b"\x00\xff")
        with self.assertRaises(ValueError):
            self.preview()

    def test_literal_filter_preserves_error_matches(self):
        self.log.write_text("ok\n" * 10 + "Device[2]\nerror 33\n" + "ok\n" * 10)
        result = subprocess.check_output(
            [sys.executable, "-B", vk_output.__file__, str(self.log), "--match", "device[2]"],
            text=True,
        )
        self.assertIn("2 pattern hits", result)
        self.assertIn("Device[2]", result)
        self.assertIn("error 33", result)
        self.assertTrue(re.search(r"--since [0-9]+:[a-f0-9]{64}", result))


if __name__ == "__main__":
    unittest.main()
