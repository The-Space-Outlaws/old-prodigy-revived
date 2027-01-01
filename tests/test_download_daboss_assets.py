from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from download_daboss_assets import REPO_ROOT, main, output_dir_for


class OutputDirectoryTests(unittest.TestCase):
    def test_assets_are_nested_under_the_version_directory(self):
        self.assertEqual(
            output_dir_for("4-10-0"),
            REPO_ROOT / "oldprodigy" / "4-10-0" / "assets",
        )

    def test_version_must_be_a_single_safe_folder_name(self):
        for version in ("", ".", "..", "../outside", "nested/version", r"nested\version"):
            with self.subTest(version=version):
                with self.assertRaises(ValueError):
                    output_dir_for(version)

    def test_dry_run_reports_the_versioned_assets_directory(self):
        source = """this._assets = {
    "sample": { type: "json", url: "sample.json" }
};"""
        with TemporaryDirectory() as temp_dir:
            js_path = Path(temp_dir) / "game.min.js"
            js_path.write_text(source, encoding="utf-8")
            output = StringIO()
            with patch(
                "sys.argv",
                ["download_daboss_assets.py", "--js", str(js_path),
                 "--version", "1-2-3", "--dry-run"],
            ), redirect_stdout(output):
                self.assertEqual(main(), 0)

        self.assertIn(
            str(REPO_ROOT / "oldprodigy" / "1-2-3" / "assets"),
            output.getvalue(),
        )


if __name__ == "__main__":
    unittest.main()
