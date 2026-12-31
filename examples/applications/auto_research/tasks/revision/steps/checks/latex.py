"""Detect unresolved merge conflicts in LaTeX sources."""

import re

from .base import finding


def conflicts(paper) -> list[dict]:
    if re.search(r"(?m)^<{7} .+?$[\s\S]*?^={7}$[\s\S]*?^>{7} ", paper.draft_flat):
        return [finding("FAIL", "placeholder", "Resolve the merge conflict in the draft")]
    return []


CHECKS = [conflicts]
