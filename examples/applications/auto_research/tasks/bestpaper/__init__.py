"""Abstract and Introduction written the way CVPR, ICCV and NeurIPS award papers are
(bestpaper_writing), with the bestpaper-writing skill kept unchanged in skill/."""

from ..proofread.workflow import apply_edit
from .workflow import bestpaper_writing

__all__ = ["apply_edit", "bestpaper_writing"]
