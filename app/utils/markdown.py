"""Tidy the markdown a model wrote, without changing what it says.

Models pad their output: trailing spaces, runs of blank lines, one horizontal rule after another. None of that
carries meaning in markdown, and all of it shows up in the chat as gaps and stray separators. Only whitespace
and repeated separators are touched here; the words, their order and every markdown construct stay as written.

Self-contained: stdlib only, no app imports.
"""

from __future__ import annotations

import re

# Repeated spaces collapse only after a visible character, so the leading indentation that nests a list, and
# the blocks that hang under a numbered step, survive.
_MID_LINE_RUNS = re.compile(r"(?<=\S)[ \t]{2,}")
_TRAILING_SPACE = re.compile(r"[ \t]+$", re.MULTILINE)
_SPACE_BEFORE_PUNCTUATION = re.compile(r"[ \t]+([.,;:!?])")
_BLANK_RUNS = re.compile(r"\n{3,}")
# A horizontal rule alone on its line. "---" directly under text is a heading underline instead, which is why
# rules are compared with the line before them in drop_repeated_rules rather than matched on their own.
_RULE_LINE = re.compile(r"^[ \t]*(?:-{3,}|\*{3,}|_{3,})[ \t]*$")


def drop_repeated_rules(text: str) -> str:
    """Keep the first of a run of horizontal rules; the rules after it separate nothing.

    A rule that directly follows text is a heading underline, not a separator, and is never removed.
    """
    kept: list[str] = []
    previous_was_rule = False
    for line in text.split("\n"):
        is_rule = bool(_RULE_LINE.match(line))
        if is_rule and previous_was_rule:
            continue
        if is_rule or line.strip():  # blank lines leave the last seen line in place, so "rule, blank, rule" pairs up
            previous_was_rule = is_rule
        kept.append(line)
    return "\n".join(kept)


def tidy_markdown(text: str) -> str:
    """Normalise the spacing of `text` for display: no padding, no stray separators, indentation intact."""
    if not text:
        return ""
    cleaned = text.replace("\r\n", "\n").replace("\r", "\n")
    cleaned = _MID_LINE_RUNS.sub(" ", cleaned)
    cleaned = _SPACE_BEFORE_PUNCTUATION.sub(r"\1", cleaned)
    cleaned = _TRAILING_SPACE.sub("", cleaned)
    cleaned = drop_repeated_rules(cleaned)
    return _BLANK_RUNS.sub("\n\n", cleaned).strip()
