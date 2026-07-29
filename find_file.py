#!/usr/bin/env python3
"""
Find and open project files from the terminal.

Examples:
    python find_file.py md schema
    python find_file.py ca scraper
    python find_file.py extract md
    python find_file.py md --include-data
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from pathlib import Path


DEFAULT_LIMIT = 25
ALWAYS_EXCLUDED_DIRS = {".git", ".venv", "__pycache__", "tmp"}
DATA_HEAVY_DIRS = {"data", "raw_pdfs", "raw_html", "logs", "archive", "backups", "outputs"}
VARIANT_WORD_PENALTIES = {
    "benchmark": 35,
    "longleaf": 30,
    "manual_template": 25,
    "pre_codex": 40,
}


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Search this project by incomplete filename/path terms and open "
            "the selected file in VS Code."
        )
    )
    parser.add_argument(
        "terms",
        nargs="*",
        help="Case-insensitive search terms. All terms must match somewhere in the path.",
    )
    parser.add_argument(
        "--include-data",
        action="store_true",
        help="Include data-heavy folders such as data, raw_pdfs, raw_html, logs, archive, backups, and outputs.",
    )
    parser.add_argument(
        "--print",
        dest="print_only",
        action="store_true",
        help="Print the selected path instead of opening it.",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help=f"Show all matches instead of the first {DEFAULT_LIMIT}.",
    )
    return parser.parse_args()


def should_skip_dir(path: Path, root: Path, include_data: bool) -> bool:
    name = path.name
    if name in ALWAYS_EXCLUDED_DIRS:
        return True

    if include_data:
        return False

    if name in DATA_HEAVY_DIRS:
        return True

    try:
        first_part = path.relative_to(root).parts[0]
    except (IndexError, ValueError):
        return False

    return first_part == "data"


def iter_project_files(root: Path, include_data: bool) -> list[Path]:
    files: list[Path] = []
    stack = [root]

    while stack:
        current = stack.pop()
        try:
            children = sorted(current.iterdir(), key=lambda item: item.name.lower())
        except OSError:
            continue

        for child in children:
            if child.is_dir():
                if not should_skip_dir(child, root, include_data):
                    stack.append(child)
            elif child.is_file():
                files.append(child)

    return files


def path_text(path: Path, root: Path) -> str:
    return path.relative_to(root).as_posix()


def matches_terms(path: Path, root: Path, terms: list[str]) -> bool:
    text = path_text(path, root).lower()
    return all(term in text for term in terms)


def score_match(path: Path, root: Path, terms: list[str]) -> tuple[int, int, str]:
    rel = path.relative_to(root)
    rel_text = rel.as_posix().lower()
    name = path.name.lower()
    stem = path.stem.lower()

    score = 0
    if all(term in name for term in terms):
        score += 100
    if all(term in stem for term in terms):
        score += 60

    for term in terms:
        if term == name or term == stem:
            score += 70
        elif name.startswith(term) or stem.startswith(term):
            score += 45
        elif term in name:
            score += 30
        elif term in rel_text:
            score += 10

    if path.suffix == ".py":
        score += 15
    elif path.suffix == ".json":
        score += 10

    if "schema" in terms and rel.parts and rel.parts[0] == "schema":
        score += 25
    if "scraper" in terms and "scrapers" in rel.parts:
        score += 25
    if "extract" in terms and "extraction_scripts" in rel.parts:
        score += 25

    for word, penalty in VARIANT_WORD_PENALTIES.items():
        if word in rel_text and not any(word in term for term in terms):
            score -= penalty

    return -score, len(rel.parts), rel_text


def find_matches(root: Path, terms: list[str], include_data: bool) -> list[Path]:
    candidates = iter_project_files(root, include_data)
    matches = [path for path in candidates if matches_terms(path, root, terms)]
    return sorted(matches, key=lambda path: score_match(path, root, terms))


def write_matches(matches: list[Path], root: Path, shown_count: int, total_count: int) -> None:
    for index, path in enumerate(matches[:shown_count], start=1):
        print(f"{index:>2}. {path_text(path, root)}")

    if shown_count < total_count:
        print()
        print(f"Showing {shown_count} of {total_count} matches. Use --all or add more search terms.")


def choose_match(matches: list[Path], root: Path, show_all: bool, print_only: bool) -> Path | None:
    if print_only and not sys.stdin.isatty():
        return matches[0]

    shown_count = len(matches) if show_all else min(DEFAULT_LIMIT, len(matches))
    write_matches(matches, root, shown_count, len(matches))

    if len(matches) == 1:
        return matches[0]

    if not sys.stdin.isatty():
        return matches[0]

    print()
    while True:
        choice = input("Open which file? Enter number, press Enter for 1, or q to quit: ").strip()
        if not choice:
            return matches[0]
        if choice.lower() in {"q", "quit", "exit"}:
            return None
        if choice.isdigit():
            index = int(choice)
            if 1 <= index <= shown_count:
                return matches[index - 1]
        print(f"Please enter a number from 1 to {shown_count}, or q to quit.")


def open_in_vscode(path: Path) -> int:
    code_command = shutil.which("code")
    if not code_command:
        print("Could not find the VS Code 'code' command. Selected file:", file=sys.stderr)
        print(str(path))
        return 1

    completed = subprocess.run([code_command, "-g", str(path)], check=False)
    return completed.returncode


def main() -> int:
    args = parse_args()
    root = Path(__file__).resolve().parent
    terms = [term.lower() for term in args.terms if term.strip()]

    if not terms:
        print("Please provide at least one search term.")
        print("Example: python find_file.py md schema")
        return 2

    matches = find_matches(root, terms, args.include_data)
    if not matches:
        print("No matches found.")
        if not args.include_data:
            print("Tip: try --include-data if the file may be in data, archive, or outputs.")
        return 1

    selected = choose_match(matches, root, args.all, args.print_only)
    if selected is None:
        print("Cancelled.")
        return 0

    if args.print_only:
        print(path_text(selected, root))
        return 0

    print(f"Opening {path_text(selected, root)}")
    return open_in_vscode(selected)


if __name__ == "__main__":
    raise SystemExit(main())
