#!/usr/bin/env python3
"""Generate and verify deterministic README badges for production and test LOC.

Counts nonblank, noncomment, nondocstring physical code lines tracked by Git:
- `docs/badges/production-code.svg`: runtime code in `audacity_lossless_export/**/*.py`,
  `audacity-lossless-export`, and `audacity3-module/*.{h,cpp}` (excluding `test_*.cpp`).
- `docs/badges/test-code.svg`: test code in `tests/**/*.py`, `tools/test_*.py`,
  and `audacity3-module/test_*.cpp`.
"""

from __future__ import annotations

import argparse
import ast
import io
import json
import subprocess
import tokenize
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]
PRODUCTION_BADGE = Path("docs/badges/production-code.svg")
TEST_BADGE = Path("docs/badges/test-code.svg")
README_PATH = Path("README.md")
PRODUCTION_ENTRYPOINTS = frozenset({"audacity-lossless-export"})


def python_code_line_numbers(source: bytes) -> set[int]:
    """Return 1-based code line numbers in Python source, excluding comments & docstrings."""
    tree = ast.parse(source)
    docstring_spans: set[tuple[int, int]] = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
            and node.body
            and isinstance(node.body[0], ast.Expr)
            and isinstance(node.body[0].value, ast.Constant)
            and isinstance(node.body[0].value.value, str)
        ):
            doc_node = node.body[0].value
            if doc_node.lineno is not None and doc_node.end_lineno is not None:
                docstring_spans.add((doc_node.lineno, doc_node.end_lineno))

    raw_lines = source.decode("utf-8").splitlines()
    code_lines: set[int] = set()
    ignored_types = {
        tokenize.COMMENT,
        tokenize.NL,
        tokenize.NEWLINE,
        tokenize.INDENT,
        tokenize.DEDENT,
        tokenize.ENCODING,
        tokenize.ENDMARKER,
    }
    for tok in tokenize.tokenize(io.BytesIO(source).readline):
        if tok.type in ignored_types:
            continue
        if tok.type == tokenize.STRING and (tok.start[0], tok.end[0]) in docstring_spans:
            continue
        for line_no in range(tok.start[0], tok.end[0] + 1):
            if 1 <= line_no <= len(raw_lines) and raw_lines[line_no - 1].strip():
                code_lines.add(line_no)
    return code_lines


def cpp_code_line_numbers(source: bytes) -> set[int]:
    """Return 1-based code line numbers in C++ source, excluding comments & blank lines."""
    text = source.decode("utf-8", errors="replace")
    n = len(text)
    i = 0
    cleaned: list[str] = []
    while i < n:
        ch = text[i]
        # Line comment // ...
        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            i += 2
            while i < n and text[i] != "\n":
                i += 1
            continue
        # Block comment /* ... */
        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            i += 2
            while i < n:
                if text[i] == "*" and i + 1 < n and text[i + 1] == "/":
                    i += 2
                    break
                if text[i] == "\n":
                    cleaned.append("\n")
                i += 1
            continue
        # Double-quoted or single-quoted literal
        if ch in ('"', "'"):
            quote = ch
            cleaned.append(ch)
            i += 1
            while i < n:
                c = text[i]
                cleaned.append(c)
                i += 1
                if c == "\\" and i < n:
                    cleaned.append(text[i])
                    i += 1
                elif c == quote:
                    break
            continue
        cleaned.append(ch)
        i += 1

    return {idx for idx, line in enumerate("".join(cleaned).splitlines(), start=1) if line.strip()}


def compute_counts(root: Path, tracked: set[str]) -> tuple[dict[str, int], dict[str, int]]:
    """Return (production_by_file, test_by_file) line counts for tracked source files."""
    prod_counts: dict[str, int] = {}
    test_counts: dict[str, int] = {}

    for rel in sorted(tracked):
        path = PurePosixPath(rel)
        is_py_prod = (
            rel.startswith("audacity_lossless_export/") and path.suffix == ".py"
        ) or rel in PRODUCTION_ENTRYPOINTS
        is_py_test = path.suffix == ".py" and (
            rel.startswith("tests/") or (rel.startswith("tools/") and path.name.startswith("test_"))
        )
        is_cpp = rel.startswith("audacity3-module/") and path.suffix in (".h", ".hpp", ".cpp")
        is_cpp_test = is_cpp and path.name.startswith("test_")
        is_cpp_prod = is_cpp and not is_cpp_test

        if is_py_prod or is_py_test:
            lines = python_code_line_numbers((root / path).read_bytes())
        elif is_cpp_prod or is_cpp_test:
            lines = cpp_code_line_numbers((root / path).read_bytes())
        else:
            continue

        if not lines:
            continue
        if is_py_prod or is_cpp_prod:
            prod_counts[rel] = len(lines)
        else:
            test_counts[rel] = len(lines)

    return prod_counts, test_counts


def badge_svg(count: int, *, scope: str) -> str:
    """Render a deterministic local SVG badge matching the repository style."""
    value = f"{count:,}"
    label, excluded, label_width = {
        "production": ("production code", "tests, comments, blank lines and dependencies", 115),
        "test": ("test code", "comments, blank lines and dependencies", 115),
    }[scope]
    width = label_width + 75
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="20" '
        f'role="img" aria-label="{label}: {value} lines">\n'
        f"\t<title>{label.capitalize()}: {value} lines; excludes {excluded}</title>\n"
        '\t<linearGradient id="shade" x2="0" y2="100%">'
        '<stop offset="0" stop-color="#fff" stop-opacity=".1"/>'
        '<stop offset="1" stop-opacity=".1"/></linearGradient>\n'
        f'\t<clipPath id="round"><rect width="{width}" height="20" rx="3"/></clipPath>\n'
        f'\t<g clip-path="url(#round)">'
        f'<path fill="#555" d="M0 0h{label_width}v20H0z"/>'
        f'<path fill="#007ec6" d="M{label_width} 0h75v20h-75z"/>'
        f'<path fill="url(#shade)" d="M0 0h{width}v20H0z"/></g>\n'
        '\t<g fill="#fff" text-anchor="middle" '
        'font-family="Verdana,Geneva,DejaVu Sans,sans-serif" font-size="11">\n'
        f'\t\t<text x="{label_width / 2:g}" y="15" fill="#010101" fill-opacity=".3">{label}</text>'
        f'<text x="{label_width / 2:g}" y="14">{label}</text>\n'
        f'\t\t<text x="{label_width + 37.5:g}" y="15" fill="#010101" fill-opacity=".3">{value}</text>'
        f'<text x="{label_width + 37.5:g}" y="14">{value}</text>\n'
        "\t</g>\n"
        "</svg>\n"
    )


def tracked_files(root: Path) -> set[str]:
    output = subprocess.check_output(["git", "ls-files", "-z"], cwd=root).decode("utf-8")
    return set(output.split("\0")) - {""}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--write", action="store_true", help="regenerate checked-in SVG badges")
    mode.add_argument(
        "--check",
        action="store_true",
        help="fail if SVG badges or README links are missing/stale",
    )
    args = parser.parse_args()

    tracked = tracked_files(ROOT)
    prod_files, test_files = compute_counts(ROOT, tracked)
    prod_total = sum(prod_files.values())
    test_total = sum(test_files.values())

    print(
        json.dumps(
            {
                "production": {"total": prod_total, "files": prod_files},
                "tests": {"total": test_total, "files": test_files},
            },
            indent=2,
        )
    )

    badges = [
        (PRODUCTION_BADGE, badge_svg(prod_total, scope="production")),
        (TEST_BADGE, badge_svg(test_total, scope="test")),
    ]

    for badge_rel, expected_svg in badges:
        target = ROOT / badge_rel
        if args.write:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(expected_svg, encoding="utf-8")
        elif args.check and (
            not target.is_file() or target.read_text(encoding="utf-8") != expected_svg
        ):
            parser.exit(
                1,
                f"{badge_rel} is missing or stale. Run: python3 tools/code_badges.py --write\n",
            )

    if args.check:
        readme_text = (ROOT / README_PATH).read_text(encoding="utf-8")
        for badge_rel, _ in badges:
            if badge_rel.as_posix() not in readme_text:
                parser.exit(1, f"{README_PATH} does not reference {badge_rel.as_posix()}\n")


if __name__ == "__main__":
    main()
