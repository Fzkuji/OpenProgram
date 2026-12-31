"""Validate the requirements configured for this paper."""

import re

from .base import finding


def format_(paper) -> list[dict]:
    found = []
    for line in paper.rules.required_source:
        if line not in paper.main_source:
            found.append(finding("FAIL", "format", f"Missing required line: {line}"))
    for text in paper.rules.forbidden_source:
        if text in paper.draft_flat:
            found.append(finding("FAIL", "format", f"Forbidden text present: {text}"))
    for section in paper.rules.required_sections:
        if not re.search(r"\\(?:sub)*section\*?\{" + re.escape(section), paper.draft_flat):
            found.append(finding("FAIL", "format", f"Required section missing: {section}"))
    return found


def authors(paper) -> list[dict]:
    block = re.search(r"\\author\{(.*?)\n\}", paper.main_source, re.S)
    text = block.group(1) if block else paper.main_source
    return [finding("FAIL", "authors", f"Author block lacks {item}") for item in paper.rules.required_authors
            if item not in text]


CHECKS = [format_, authors]
