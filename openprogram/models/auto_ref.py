"""The reference that stands for "choose the model for each message".

A conversation or an Agent set to Auto stores the pair ``("auto", "auto")``
where another stores a provider and a model. It is never a provider: each
turn replaces it with the model ``models.listing.auto_model`` chooses before
anything is sent.
"""
from __future__ import annotations

from typing import Optional

AUTO = "auto"
AUTO_PAIR: tuple[str, str] = (AUTO, AUTO)
AUTO_REF = f"{AUTO}/{AUTO}"


def is_auto_provider(provider: Optional[str]) -> bool:
    return provider == AUTO


def is_auto_pick(provider: Optional[str], model: Optional[str]) -> bool:
    """Whether a stored pair is Auto. An outside agent can have a model of its
    own named ``auto`` (Cursor's), so the model alone does not say it."""
    return model == AUTO_REF or (model == AUTO and provider in (AUTO, None, ""))


def is_auto_ref(ref: Optional[str]) -> bool:
    """``ref`` (``provider/model``) names no model but the choice of one."""
    return ref in (AUTO_REF, AUTO)
