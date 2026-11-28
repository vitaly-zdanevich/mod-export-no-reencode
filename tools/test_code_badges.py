"""Unit tests for tools/code_badges.py."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from tools.code_badges import badge_svg, compute_counts


class CodeBadgesTest(unittest.TestCase):
    def test_counts_production_and_test_python_files_excluding_docstrings_and_comments(
        self,
    ) -> None:
        sample_prod = '''\
"""Module docstring excluded."""

from __future__ import annotations


def add(a: int, b: int) -> int:
    """Function docstring excluded."""
    # Inline comment line excluded
    note = "# string literal is code, not a comment"
    return a + b + len(note)  # trailing comment ignored
'''
        sample_test = '''\
"""Test module docstring excluded."""

import unittest


class SampleTest(unittest.TestCase):
    """Class docstring excluded."""

    def test_ok(self) -> None:
        """Method docstring excluded."""
        # Comment excluded
        value = 1 + 1
        self.assertEqual(value, 2)
'''
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "audacity_lossless_export").mkdir()
            (root / "tests").mkdir()
            (root / "tools").mkdir()
            (root / "audacity_lossless_export" / "core.py").write_text(
                sample_prod, encoding="utf-8"
            )
            (root / "audacity-lossless-export").write_text(
                "#!/usr/bin/env python3\nfrom audacity_lossless_export.cli import main\nmain()\n",
                encoding="utf-8",
            )
            (root / "tests" / "test_core.py").write_text(sample_test, encoding="utf-8")
            (root / "tools" / "test_helper.py").write_text("x = 1\n", encoding="utf-8")
            (root / "tools" / "helper.py").write_text("y = 2\n", encoding="utf-8")

            prod, tests = compute_counts(
                root,
                {
                    "audacity_lossless_export/core.py",
                    "audacity-lossless-export",
                    "tests/test_core.py",
                    "tools/test_helper.py",
                    "tools/helper.py",
                },
            )
            # core.py: from ..., def ..., note = ..., return ... = 4 lines; entrypoint = 2 lines
            self.assertEqual(
                prod,
                {
                    "audacity-lossless-export": 2,
                    "audacity_lossless_export/core.py": 4,
                },
            )
            # test_core.py: import, class, def, value=, assertEqual = 5 lines; test_helper.py = 1
            self.assertEqual(
                tests,
                {
                    "tests/test_core.py": 5,
                    "tools/test_helper.py": 1,
                },
            )

    def test_counts_cpp_module_and_test_files_ignoring_comments(self) -> None:
        sample_cpp = """\
// Header comment
/* Multi-line
   block comment */
int add(int a, int b) {
    const char* s = "// not a comment";
    return a + b + (s[0] != 0); // trailing comment
}
"""
        sample_cpp_test = """\
// Test comment
int main() {
    return 0;
}
"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "audacity3-module").mkdir()
            (root / "audacity3-module" / "core.cpp").write_text(sample_cpp, encoding="utf-8")
            (root / "audacity3-module" / "test_core.cpp").write_text(
                sample_cpp_test, encoding="utf-8"
            )
            prod, tests = compute_counts(
                root,
                {"audacity3-module/core.cpp", "audacity3-module/test_core.cpp"},
            )
            self.assertEqual(prod, {"audacity3-module/core.cpp": 4})
            self.assertEqual(tests, {"audacity3-module/test_core.cpp": 3})

    def test_badge_svg_is_pure_ascii_and_contains_formatted_count(self) -> None:
        svg = badge_svg(4812, scope="production")
        self.assertTrue(svg.isascii())
        self.assertIn("production code", svg)
        self.assertIn("4,812", svg)

        test_svg = badge_svg(1234, scope="test")
        self.assertTrue(test_svg.isascii())
        self.assertIn("test code", test_svg)
        self.assertIn("1,234", test_svg)


if __name__ == "__main__":
    unittest.main()
