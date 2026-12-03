"""mu (qybaihe/mu, npm's mu-agent, the ``mu`` command and the mu desktop app):
Pi with a judgment kernel added as an extension. Its kyrn/bin/mu.mjs starts
Pi named mu, so Pi's ``settings.json`` and ``models.json`` live in mu's own
agent folder, and the desktop app runs the same Pi on the same folder.

After yetone/magpie ``internal/agent/mu.go`` (MIT License, Copyright (c)
yetone); wired as Pi is (``pi_like.py``). mu's first-run check asks for
``mu setup`` only while models.json has no provider and settings.json no
defaultProvider, so this wiring is a setup it takes. Its requests say
``pi/<version>``, as Pi's do, so the key it is given names it. Its judge
(mu.json, MU_JUDGE) is mu's own and left alone; Gemini's API is left out as
in Pi's folder.

mu's desktop app (io.github.qybaihe.mu, productName and executable mu)
carries mu-agent itself and runs it on the same agent folder, so it needs no
CLI: with the app installed and no ``mu`` command, mu is no leftover
(``desktop_apps.DESKTOP``, magpie ``desktopApps["mu"]``). Its Windows
installer is per-user NSIS, registered under the UUID v5 of the appId; its
.deb installs /opt/mu, whose /usr/bin/mu link is no mu-agent
(:func:`not_mu_agent`).
"""
from __future__ import annotations

import os
from pathlib import Path

from .base import Agent, App
from .pi_like import env_dir, pi_like

APP = App("io.github.qybaihe.mu", ("mu.app",), win="mu/mu.exe", guid="8be59721-9051-5f2b-8372-96932fdbf5da",
          linux_dirs=("/opt/mu",), linux_exe="mu", linux_name="mu", linux_scheme="mu")


def folder() -> Path:
    """``$MU_AGENT_DIR``, ``$KYRN_AGENT_DIR``, ``$MU_CODING_AGENT_DIR`` or
    ``$KYRN_CODING_AGENT_DIR``, else ``agent`` in ``~/.mu``, or in
    ``~/.kyrn``, its old name, while that is a folder and ``~/.mu`` isn't
    (mu.mjs ``agentDirFor``)."""
    found = env_dir("MU_AGENT_DIR", "KYRN_AGENT_DIR", "MU_CODING_AGENT_DIR", "KYRN_CODING_AGENT_DIR")
    if found is not None:
        return found
    home = Path.home()
    if not (home / ".mu").is_dir() and (home / ".kyrn").is_dir():
        return home / ".kyrn" / "agent"
    return home / ".mu" / "agent"


def not_mu_agent(found: str) -> bool:
    """A ``mu`` on PATH is another program's (maildir-utils' mu, a compiled
    program); mu-agent's is its mu.mjs, through a link or a shim naming it
    (magpie ``notMuAgent``)."""
    real = os.path.realpath(found)
    normal = real.replace("\\", "/")
    if normal.endswith("/mu.mjs") or "/mu-agent/" in normal:
        return False
    try:
        with open(real, "rb") as handle:
            head = handle.read(8 << 10)
    except OSError:
        return True
    return b"mu.mjs" not in head and b"mu-agent" not in head


def agent() -> Agent:
    return pi_like("mu", "mu", folder, named_key=True, drop_gemini=True, aliases=("mu-agent",),
                   bin_not=not_mu_agent)
