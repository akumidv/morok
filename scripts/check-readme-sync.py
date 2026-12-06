#!/usr/bin/env python3
"""Fail when the Russian README stops being a translation of the English one.

    python3 scripts/check-readme-sync.py

`README.en.md` is the **source**: the user-facing description is written in English and `README.md` is
translated from it (`AGENTS.md` §10). That direction is not enforceable by a checker — it is a rule about
how an edit is authored — but its consequence is: a translation may differ in wording and nothing else.
So every check below compares two structural facts that a translation has no reason to move, and reports
wherever the derived file carries something the source does not, or has lost something it does.

Compared, document-wide: the heading sequence and depth, fenced-block count, every `--option` token, every
three-digit HTTP status code, every inline `path/like/this`, every relative link, table column counts per
row. Compared, section by section (paired by position, since their titles are legitimately in two
languages): paragraph count, fenced blocks, table rows, and the set of numbers — a figure that appears in
one file and not in its counterpart section is drift, because both files quote the same recorded results
and the same flags. A word of Latin that survives only in the Russian file is reported as an untranslated
stretch.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SOURCE = ROOT / "README.en.md"
TRANSLATION = ROOT / "README.md"
PAIR = (TRANSLATION, SOURCE)

OPTION = re.compile(r"--[a-z][a-z0-9-]+")
STATUS = re.compile(r"(?<![0-9.])[1-5]0[0-9](?![0-9.])")
PATHISH = re.compile(r"`([^`\s]*/[^`\s]*)`")  # paths only where they are quoted as code
LINK = re.compile(r"\]\(([^)#\s]+)(?:#[^)]*)?\)")
SECTIONS = re.compile(r"§\s?\d+(?:\.\d+)?")
RATIOS = re.compile(r"×\s?[0-9]+(?:[.,][0-9]+)?")
PROSE_WORDS = re.compile(r"[A-Za-z]{4,}")
NUMBER = re.compile(r"\d[\d\s.,\u00a0]*\d|\d")
LEVEL2 = re.compile(r"^##\s+\S")


def read(path: Path) -> str:
    if not path.exists():
        raise SystemExit(f"error: {path.name} is missing; the pair is README.md and README.en.md")
    return path.read_text(encoding="utf-8")


def fence_mask(text: str) -> list[bool]:
    """Which lines sit inside a fenced code block (those hold commands, not prose)."""
    inside, mask = False, []
    for line in text.splitlines():
        if line.lstrip().startswith("```"):
            inside = not inside
            mask.append(True)
            continue
        mask.append(inside)
    return mask


def prose(text: str) -> str:
    """The document without its fenced blocks, for checks that speak about prose."""
    return "\n".join(line for keep, line in zip(fence_mask(text), text.splitlines(), strict=True)
                     if not keep)


def heading_levels(text: str) -> list[int]:
    """The depth of every heading in document order — a translation may not add, drop or move one."""
    mask = fence_mask(text)
    return [len(match.group(1))
            for keep, line in zip(mask, text.splitlines(), strict=True)
            if not keep and (match := re.match(r"^(#+)\s", line))]


def sections(text: str) -> list[dict]:
    """One entry per level-2 heading, carrying what a translation must preserve about its shape."""
    mask = fence_mask(text)
    lines = text.splitlines()
    out: list[dict] = []
    for position, line in enumerate(lines):
        if mask[position] or not LEVEL2.match(line):
            continue
        end = next((n for n in range(position + 1, len(lines))
                    if not mask[n] and LEVEL2.match(lines[n])), len(lines))
        body = lines[position + 1:end]
        body_mask = mask[position + 1:end]
        paragraphs, previous_prose = 0, False
        for keep, body_line in zip(body_mask, body, strict=True):
            here = not keep and body_line.strip() != ""
            paragraphs += int(here and not previous_prose)
            previous_prose = here
        out.append({"title": line.lstrip("# ").strip(), "text": "\n".join(body),
                    "paragraphs": paragraphs, "fences": body.count("```"),
                    "rows": len([b for b in body if b.lstrip().startswith("|")]),
                    "numbers": sorted({norm_number(t) for t in NUMBER.findall("\n".join(body))})})
    return out


def norm_number(token: str) -> str:
    """`33 554 432`, `33,554,432` and `33554432` are one figure; `1,45` and `1.45` are one ratio."""
    return re.sub(r",(?=\d)", ".", re.sub(r"[\s\u00a0]", "", token))


def compare(name: str, left: list, right: list, problems: list[str]) -> None:
    if sorted(left) != sorted(right):
        missing = sorted(set(left) - set(right))
        extra = sorted(set(right) - set(left))
        detail = ", ".join(filter(None, [f"only in README.md: {missing}" if missing else "",
                                        f"only in README.en.md: {extra}" if extra else ""]))
        problems.append(f"{name}: {detail or 'count differs'}")
    elif len(left) != len(right):
        problems.append(f"{name}: repeated a different number of times ({len(left)} vs {len(right)})")


def table_shape(text: str) -> list[int]:
    """Column count of every table row, so a table cannot gain or lose a cell in translation."""
    return [line.count("|") for line in text.splitlines() if line.lstrip().startswith("|")]


def compare_sections(ru: list[dict], en: list[dict], problems: list[str]) -> None:
    """Pair sections by position and report whatever a faithful translation would not change."""
    if len(ru) != len(en):
        problems.append(f"sections: README.md has {len(ru)}, README.en.md has {len(en)}")
    for index, (left, right) in enumerate(zip(ru, en, strict=False), start=1):
        where = f"section {index} ({right['title']} / {left['title']})"
        for field, label in (("paragraphs", "paragraphs"), ("fences", "code blocks"),
                             ("rows", "table rows")):
            if left[field] != right[field]:
                problems.append(f"{where}: {label} {left[field]} vs {right[field]}")
        if left["numbers"] != right["numbers"]:
            missing = sorted(set(right["numbers"]) - set(left["numbers"]))
            extra = sorted(set(left["numbers"]) - set(right["numbers"]))
            detail = ", ".join(filter(None, [f"missing {missing}" if missing else "",
                                             f"not in the source {extra}" if extra else ""]))
            problems.append(f"{where}: numbers {detail}")


def main() -> int:
    ru_text, en_text = (read(path) for path in PAIR)
    problems: list[str] = []

    if heading_levels(ru_text) != heading_levels(en_text):
        problems.append(f"heading sequence: {heading_levels(ru_text)} vs {heading_levels(en_text)}")
    if ru_text.count("```") != en_text.count("```"):
        problems.append(f"code blocks: {ru_text.count('```')} vs {en_text.count('```')} fences")

    ru_prose, en_prose = prose(ru_text), prose(en_text)
    for name, pattern, haystack in (
            ("options", OPTION, (ru_prose, en_prose)),
            ("status codes", STATUS, (ru_prose, en_prose)),
            ("section references", SECTIONS, (ru_prose, en_prose)),
            ("measured ratios", RATIOS, (ru_prose, en_prose)),
            ("paths", PATHISH, (ru_text, en_text))):
        compare(name, pattern.findall(haystack[0]), pattern.findall(haystack[1]), problems)

    # The two files point at each other by design, so each other's name is not drift.
    pair = {path.name for path in PAIR}
    compare("relative links", [m for m in LINK.findall(ru_text)
                              if not m.startswith("http") and m not in pair],
            [m for m in LINK.findall(en_text) if not m.startswith("http") and m not in pair], problems)
    compare("table rows", table_shape(ru_text), table_shape(en_text), problems)
    compare_sections(sections(ru_text), sections(en_text), problems)

    # Every English word left in the Russian file is an untranslated stretch, unless the source also has
    # it there (flag names, identifiers and status words are deliberately kept in Latin in both).
    latin_only = {w for w in PROSE_WORDS.findall(ru_text) if w.lower() not in en_text.lower()}
    if latin_only:
        problems.append("untranslated Russian-text words: " + ", ".join(sorted(latin_only)[:12]))

    for path in PAIR:
        for link in LINK.findall(path.read_text(encoding="utf-8")):
            if not link.startswith(("http", "mailto:")) and not (path.parent / link).exists():
                problems.append(f"{path.name}: broken link {link}")

    if problems:
        print(f"README.md drifted from its source README.en.md ({len(problems)} findings):")
        for problem in problems:
            print(f"  - {problem}")
        print("\nchange the English file only when the content itself changes; otherwise translate the "
              "difference into README.md")
        return 1
    print("README.md is a faithful translation of README.en.md: sections, headings, options, status "
          "codes, section references, ratios, numbers, paths, links and table shapes all match")
    return 0


if __name__ == "__main__":
    sys.exit(main())
