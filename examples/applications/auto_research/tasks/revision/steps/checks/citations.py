"""Check references using the citation keys supplied by the paper."""

import re

from .base import finding


def cite_keys(paper) -> list[dict]:
    keys = set(re.findall(r"@\w+\s*\{\s*([^,\s]+)", paper.bib_text))
    cited = {k.strip() for group in re.findall(r"\\cite[a-z]*\*?(?:\[[^\]]*\])*\{([^}]*)\}", paper.draft_flat)
             for k in group.split(",") if k.strip()}
    return [finding("FAIL", "cite-keys", f"Citation {k} has no entry in the .bib file") for k in sorted(cited - keys)]


CHECKS = [cite_keys]
