"""Research decisions learned from papers, as PESTO (arXiv 2612.15445) builds them:
a paper turned into question-and-rubric tasks that score a model's research advice
(paper_decisions), and a paper extended decision by decision (paper_extension)."""

from .decisions import paper_decisions
from .extension import paper_extension

__all__ = ["paper_decisions", "paper_extension"]
