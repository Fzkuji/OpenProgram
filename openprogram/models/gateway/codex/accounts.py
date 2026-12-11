"""Codex's ChatGPT accounts: their allowances, routing, and the sign-in moved on.

Which account a turn goes to, and moving Codex on to the next when the one
it is on is spent.

After yetone/magpie ``internal/appdir/codex.go`` (``CodexHomes``),
``internal/provider/codex_switch.go`` (``NextLogin``, ``SwitchWhenSpent``,
``loginReturn``, ``codexLookEvery``, ``usedPast``, ``roomLeft``),
``logins.go`` (``SwitchLogin``, ``inUseOf``, ``nextWithRoom``),
``subscription_usage.go`` (``codexHeld``), ``codex_limits.go``
(``NoteCodexLimits``, ``CodexGoesOnCredits``), ``internal/gateway/
codex_limits.go`` and ``codex_backend.go`` (``codexAccounts``,
``codexAccountOut``) and ``codex_app_server.go`` (``codexAppAccountSwitched``,
``CodexAppBack``) (MIT License, Copyright (c) yetone).

The accounts are those OpenProgram remembers (``codex_logins.py``): the one
Codex is signed in to, those it was signed in to before, and those of the
user's other Codex folders (:func:`homes`: in the home folder and beside
``CODEX_HOME``, a folder whose name starts with ``codex`` or ``.codex``, or
one folder down in such a folder, holding ``auth.json`` or ``sessions/``).

**Allowance.** An account's windows are read as Codex's /status reads them,
``/backend-api/wham/usage`` on ``chatgpt.com`` (:func:`reading`), and kept
current between readings from what each reply on the account says
(:func:`note_limits`: the ``x-codex-primary-*``/``x-codex-secondary-*``
headers and a ``codex.rate_limits`` event; :func:`note_credits`: the
``x-codex-credits-*`` headers). It is held (:func:`held`) once the backend
says ``rate_limit.allowed`` false with no credits to go on with: the Codex
app then sends nothing at all, whichever model.

**Turns.** A turn on one of ChatGPT's own models is tried on the account
Codex is on and those in turn, ordered by the Codex row's Routing
(``codex_policy.py``; magpie's routings, Quota first by default: of those
with room the one whose biggest window renews soonest, one not known first
once, one running low after, one all but used up last) (:func:`turn_order`,
magpie ``codexAccounts`` through ``routes``). One at its usage cap, or at
100% of a window and set not to spend its credits, is left out till that
window renews (:func:`capped`); one set to spend its credits last goes
after every other once a window is used up; one the backend holds goes
last; one the backend turns away for the account is marked so, and the
next tried.

**The sign-in.** At each look (every :func:`look_every`: a minute while
the account is near out or near its cap, five minutes else, half an hour
while Codex has written no session for :data:`IDLE_AFTER`, looked at again
at once when it writes one; :func:`every_at`) Codex is signed in to the
next account in turn with room once the one it is on is spent (held, at
its routing's spent share or at its cap) and isn't set to spend its
credits first, or, every one spent too, to the one with the most room
left; and back to the one it was moved off once that has room again
(below :data:`BACK_SHARE`) where the row's choices have the sign-in go
back; kept signed in to one (Keep Signed In), to that one whatever it has
left (:func:`next_login`, :func:`switch_when_spent`). An account kept
access token only is never signed in to. A switch the user makes ends the
return. The Codex app follows a switch: its app-servers on the old account
end once no turn runs, and while one started before still runs the row
offers its Restart (:func:`app_back`).
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from .logins import Login, SwitchRefused, logins, live

_log = logging.getLogger(__name__)

#: How long a reading of an account's allowance is kept (magpie ``codexNearOutEvery``).
READ_EVERY = 60.0
#: How often the account Codex is on is looked at, near out and else (magpie ``codexLookEvery``).
NEAR_EVERY = 60.0
LOOK_EVERY = 300.0
#: How long no Codex session written counts idle, and how often the account
#: is looked at then (magpie ``codexIdleAfter``, ``codexIdleLookEvery``).
IDLE_AFTER = 1800.0
IDLE_EVERY = 1800.0
#: The share of a window past which the account counts near out (magpie ``codexNearShare``).
NEAR_SHARE = 90.0
#: The share past which an account is spent (magpie ``SpentShare``).
SPENT_SHARE = 98.0
#: The share below which the account moved off is signed back in to (magpie ``backShare``).
BACK_SHARE = 90.0
#: How much more room an account past its line needs than the one Codex is on to be moved to.
ROOM_MARGIN = 1.0
#: How far into a reply its ``codex.rate_limits`` event is looked for.
LIMITS_SCAN = 64 << 10
#: Workspace plans whose spending past the allowance carries them on, and those held all the same.
WORKSPACE_PLANS = ("free_workspace", "team", "self_serve_business_prolite", "self_serve_business_usage_based",
                   "business", "ent26", "enterprise_cbp_automation", "enterprise_cbp_trial",
                   "enterprise_cbp_usage_based", "enterprise_cbp_view_only", "enterprise", "hc", "finserv",
                   "law", "sci", "education", "edu", "edu_plus", "edu_pro", "quorum", "k12")
RESERVE_PLANS = ("team", "self_serve_business_prolite")

__all__ = ["SwitchRefused", "Login", "logins", "live"]


def main_home() -> Path:
    from ..agents.codex import home
    return home()


def _codex_home_at(folder: Path) -> bool:
    """Codex has run in ``folder``: it signed in there or kept a session."""
    return (folder / "auth.json").is_file() or (folder / "sessions").is_dir()


def homes(user_home: Optional[Path] = None) -> list[Path]:
    """Every Codex folder of the user's here, ``CODEX_HOME`` first (magpie ``CodexHomesIn``)."""
    user_home = Path(user_home) if user_home is not None else Path.home()
    main = main_home()
    out = [main]
    seen = {_key(main)}

    def add(folder: Path) -> None:
        if _key(folder) not in seen:
            seen.add(_key(folder))
            out.append(folder)
    roots = [user_home]
    if _key(main.parent) != _key(user_home):
        roots.append(main.parent)
    for root in roots:
        try:
            entries = sorted(os.scandir(root), key=lambda e: e.name)
        except OSError:
            continue
        for entry in entries:
            if not entry.name.lower().lstrip(".").startswith("codex"):
                continue
            folder = Path(entry.path)
            if not folder.is_dir():
                continue
            if _codex_home_at(folder):
                add(folder)
                continue
            try:
                subs = sorted(os.scandir(folder), key=lambda e: e.name)
            except OSError:
                continue
            for sub in subs:
                if Path(sub.path).is_dir() and _codex_home_at(Path(sub.path)):
                    add(Path(sub.path))
    return out


def _key(folder: Path) -> str:
    try:
        return os.path.normcase(os.path.realpath(folder))
    except OSError:
        return os.path.normcase(str(folder))


# Who runs where

def running_in(folder: Path) -> list[int]:
    """The codex processes running on the Codex folder ``folder``."""
    from . import app as codex_app
    try:
        listed = codex_app.processes()
    except Exception:  # noqa: BLE001 - nothing listed: nothing known to run
        return []
    found = []
    for pid, args in listed:
        if "codex" not in args.lower() or pid == os.getpid():
            continue
        where = codex_app._home_of(pid)
        if where and _key(Path(where)) == _key(folder):
            found.append(pid)
    return found


# Allowance (magpie codexHeld, NoteCodexLimits, usedPast, roomLeft)

@dataclass
class Window:
    used: float
    span: float = 0.0
    resets: float = 0.0


@dataclass
class Quota:
    """An account's allowance as last known."""

    windows: list[Window] = field(default_factory=list)
    held: bool = False
    credits: Optional[bool] = None
    at: float = 0.0


_lock = threading.Lock()
_readings: dict[str, tuple[float, Optional[Quota]]] = {}
_heard: dict[str, Quota] = {}


def stale(key: str) -> None:
    """Forget what is known of the account's allowance: it was read under a
    sign-in replaced since (magpie ``StaleAllowance``)."""
    with _lock:
        _readings.pop(key, None)
        _heard.pop(key, None)


def forget_readings() -> None:
    with _lock:
        _readings.clear()
        _heard.clear()
    forget_routes()


def held(usage: Optional[dict[str, Any]]) -> bool:
    """The Codex app holds its composer for the account: the backend says
    ``rate_limit.allowed`` false, no credits carry it on, and no workspace
    spending past the allowance either (magpie ``codexHeld``)."""
    if not isinstance(usage, dict):
        return False
    limit = usage.get("rate_limit") if isinstance(usage.get("rate_limit"), dict) else {}
    if limit.get("allowed") is not False:
        return False
    credits = usage.get("credits") if isinstance(usage.get("credits"), dict) else None
    if credits is not None and goes_on_credits(bool(credits.get("has_credits")), bool(credits.get("unlimited")),
                                               str(credits.get("balance") or "")):
        return False
    spend = usage.get("spend_control") if isinstance(usage.get("spend_control"), dict) else {}
    reached = usage.get("rate_limit_reached_type") if isinstance(usage.get("rate_limit_reached_type"), dict) else {}
    why = isinstance(reached.get("type"), str) and reached.get("type") != "rate_limit_reached"
    plan = str(usage.get("plan_type") or "").lower()
    workspace = plan in WORKSPACE_PLANS and plan not in RESERVE_PLANS
    if workspace and credits is not None and credits.get("overage_limit_reached") is False \
            and not spend.get("reached") and not why:
        return False
    return True


def goes_on_credits(has: bool, unlimited: bool, balance: str) -> bool:
    """The account goes on past its allowance on credits (magpie ``CodexGoesOnCredits``)."""
    if unlimited:
        return True
    if not has:
        return False
    try:
        return float(balance.strip()) > 0
    except ValueError:
        return True


def quota_of(usage: dict[str, Any], now: Optional[float] = None) -> Quota:
    """``/wham/usage``'s windows and hold."""
    now = time.time() if now is None else now
    limit = usage.get("rate_limit") if isinstance(usage.get("rate_limit"), dict) else {}
    windows = []
    for name in ("primary_window", "secondary_window"):
        w = limit.get(name)
        if not isinstance(w, dict) or not isinstance(w.get("used_percent"), (int, float)):
            continue
        resets = float(w.get("reset_at") or 0)
        if not resets and w.get("reset_after_seconds"):
            resets = now + float(w["reset_after_seconds"])
        windows.append(Window(float(w["used_percent"]), float(w.get("limit_window_seconds") or 0), resets))
    credits = usage.get("credits") if isinstance(usage.get("credits"), dict) else None
    on = None
    if credits is not None:
        on = goes_on_credits(bool(credits.get("has_credits")), bool(credits.get("unlimited")),
                             str(credits.get("balance") or ""))
    return Quota(windows, held(usage), on, at=now)


def _merged(read: Optional[Quota], heard: Optional[Quota]) -> Optional[Quota]:
    """A reading with what replies told since put over its windows of the same span."""
    if read is None:
        return heard
    if heard is None or heard.at < read.at:
        return read
    windows = []
    for w in read.windows:
        told = next((h for h in heard.windows if h.span and h.span == w.span), None)
        windows.append(Window(told.used, w.span, told.resets or w.resets) if told else w)
    out = Quota(windows, read.held, read.credits, read.at)
    if heard.credits is not None:
        out.credits = heard.credits
        if heard.credits:
            out.held = False
    if heard.held:
        out.held = True
    return out


def known(key: str) -> Optional[Quota]:
    """What is known of the account's allowance now, read or told; ``None`` for nothing."""
    with _lock:
        hit = _readings.get(key)
        heard = _heard.get(key)
    return _merged(hit[1] if hit else None, heard)


def reading(key: str, now: Optional[float] = None) -> Optional[Quota]:
    """The account's allowance, read from ``/wham/usage`` at most every
    :data:`READ_EVERY`, what replies told since over it; ``None`` when
    nothing is known."""
    mono = time.monotonic() if now is None else now
    with _lock:
        hit = _readings.get(key)
    if hit and mono - hit[0] < READ_EVERY:
        return known(key)
    from . import beside as codex_beside, logins as codex_logins
    got: Optional[Quota] = None
    try:
        token, account = codex_logins.sign(key)
        sign = codex_beside.SignIn(token, account, key)
        with codex_beside._client() as client:
            reply = client.get(codex_beside.USAGE_URL, follow_redirects=False,
                               headers=codex_beside.upstream_headers(codex_beside.client_headers(), sign))
        data = reply.json() if reply.status_code < 300 else None
        got = quota_of(data) if isinstance(data, dict) else None
    except Exception as exc:  # noqa: BLE001 - unread: unknown, nothing follows from it
        _log.info("a Codex account's allowance not read: %s", type(exc).__name__)
    with _lock:
        _readings[key] = (mono, got)
        heard = _heard.get(key)
        if got is not None and heard is not None and heard.at <= got.at:
            _heard.pop(key, None)
    return known(key)


def note_limits(key: str, windows: list[Window]) -> None:
    """Keep what a reply said of the account's windows (magpie ``NoteCodexLimits``)."""
    if not key or not windows:
        return
    with _lock:
        was = _heard.get(key) or Quota()
        spans = {w.span for w in windows}
        kept = [w for w in was.windows if w.span not in spans]
        _heard[key] = Quota(kept + list(windows), was.held, was.credits, time.time())


def note_credits(key: str, on: bool) -> None:
    """Keep what a reply said of the account's credits (magpie ``NoteCodexCredits``)."""
    if not key:
        return
    with _lock:
        was = _heard.get(key) or Quota()
        _heard[key] = Quota(was.windows, was.held and not on, on, time.time())


def note_out(key: str) -> None:
    """The backend turned a turn away for the account: out of its allowance."""
    if not key:
        return
    with _lock:
        was = _heard.get(key) or Quota()
        _heard[key] = Quota(was.windows, True, was.credits, time.time())
    drained(key)


def _reset_passed(w: Window, now: float) -> bool:
    return bool(w.resets) and now >= w.resets


def used_past(q: Quota, share: float, now: Optional[float] = None) -> bool:
    """One of the account's windows is at ``share`` or past (magpie ``usedPast``)."""
    now = time.time() if now is None else now
    return any(w.used >= share and not _reset_passed(w, now) for w in q.windows)


def room_left(q: Quota, share: float, now: Optional[float] = None, line: float = 0.0) -> float:
    """How far the fullest window is below ``share``, or below the account's
    own cap ``line`` when that is lower (magpie ``roomLeft``)."""
    now = time.time() if now is None else now
    if line > 0:
        share = min(share, line)
    room = share
    for w in q.windows:
        if not _reset_passed(w, now):
            room = min(room, share - w.used)
    return room


def cap_line(key: str) -> float:
    """The share of each window the account is held at: its usage cap, or
    100% when it is set not to spend its credits; 0 for none (magpie
    ``HoldCaps``)."""
    from . import policy as codex_policy
    own = codex_policy.cap(key)
    if own:
        return float(own)
    return 100.0 if codex_policy.credits(key) == codex_policy.CREDITS_OFF else 0.0


def capped(key: str, q: Optional[Quota], now: Optional[float] = None) -> bool:
    """A window of the account is at its cap or past, not renewed since
    (magpie ``capReached``): it is spent for OpenProgram, which sends it
    nothing more and signs Codex in to it no more till that window renews."""
    line = cap_line(key)
    return q is not None and line > 0 and used_past(q, line, now)


def cap_near(key: str, q: Optional[Quota], now: Optional[float] = None) -> bool:
    """A window of the account is within :data:`NEAR_SHARE`'s distance of its
    cap, or past it (magpie ``capNear``)."""
    line = cap_line(key)
    return q is not None and line > 0 and used_past(q, line - (100.0 - NEAR_SHARE), now)


def spends_first(key: str, q: Optional[Quota]) -> bool:
    """The account is set to spend its credits before another account and
    holds some (magpie ``spendsFirst``)."""
    from . import policy as codex_policy
    return q is not None and bool(q.credits) and codex_policy.credits(key) == codex_policy.CREDITS_FIRST


def spent(q: Optional[Quota], now: Optional[float] = None) -> bool:
    return q is not None and (q.held or used_past(q, SPENT_SHARE, now))


def used_up_known() -> bool:
    """The account Codex is on is known to be held (magpie ``CodexUsedUpKnown``), read from nothing new."""
    current = live()
    q = known(current.key) if current is not None else None
    return bool(q and q.held)


# Which account a turn goes to (magpie gateway codexAccounts, routes.Smart,
# Ordered, Drain, PaceDrain, Rotate, LeastUsed, Pace, Weighted, FreeFirst,
# Fastest)

#: The share past which an account runs low, and the one past which it is all but used up (magpie ``LowShare``, ``UsedShare``).
LOW_SHARE = 90.0
USED_SHARE = SPENT_SHARE
#: Codex's reviewer model, free on a paid ChatGPT plan (magpie ``CodexAutoReview``, ``ChatGPTReviewFree``).
AUTO_REVIEW = "codex-auto-review"
#: How long an account's speed is kept, how far apart two count alike, and
#: how often one not measured gets a turn (magpie ``ProbeEvery``, ``alike``).
SPEED_FOR = 3600.0
SPEED_ALIKE = 1.1
PROBE_EVERY = 5


@dataclass
class Seat:
    """An account as a routing weighs it (magpie ``routes.Seat``)."""

    key: str
    known: bool = False
    used: float = 0.0
    held: bool = False
    credits: bool = False
    first: bool = False
    last: bool = False
    soon: list[float] = field(default_factory=list)
    pace: float = 0.0
    week_low: bool = False
    learns: bool = False
    free: bool = False
    weight: int = 1
    ttft: float = 0.0


_route_lock = threading.Lock()
_learned: set[str] = set()
_drain: dict[str, Any] = {"key": "", "past": False}
_rotation = 0
_round: dict[str, int] = {}
_probe = {"n": 0, "turns": 0}
_speeds: dict[tuple[str, str], tuple[float, float]] = {}


def forget_routes() -> None:
    """Forget where the routings are: a test starts each anew."""
    global _rotation
    with _route_lock:
        _learned.clear()
        _drain.update(key="", past=False)
        _rotation = 0
        _round.clear()
        _probe.update(n=0, turns=0)
        _speeds.clear()


def drained(key: str) -> None:
    """The backend refused the account for its quota or credits: Until used up
    goes on from it at the next turn, though it renews before then (magpie
    ``routes.Drained``)."""
    with _route_lock:
        if _drain.get("key") == key:
            _drain["past"] = True


def note_speed(key: str, model: str, ms: float) -> None:
    """Keep how long the account took to its first token on ``model``, a
    decayed average (magpie gateway ``speed.go``)."""
    if not key or ms <= 0:
        return
    with _route_lock:
        was = _speeds.get((key, model))
        avg = ms if was is None or time.time() - was[1] > SPEED_FOR else 0.7 * was[0] + 0.3 * ms
        _speeds[(key, model)] = (avg, time.time())


def _ttft(key: str, model: str, now: float) -> float:
    hit = _speeds.get((key, model))
    return hit[0] if hit and now - hit[1] <= SPEED_FOR else 0.0


def _seat(login: Login, model: str, now: float) -> Seat:
    from . import policy as codex_policy
    q = known(login.key)
    seat = Seat(login.key, weight=codex_policy.weight(login.key),
                free=model.strip().lower() == AUTO_REVIEW and login.plan.strip().lower() != "free",
                ttft=_ttft(login.key, model, now))
    if q is None:
        seat.learns = login.key not in _learned
        seat.pace = 100.0 / 168.0
        return seat
    windows = [w for w in q.windows if not _reset_passed(w, now)]
    seat.known = True
    seat.held = q.held
    seat.used = max((w.used for w in windows), default=0.0)
    seat.credits = bool(q.credits)
    mode = codex_policy.credits(login.key)
    seat.first = seat.credits and mode == codex_policy.CREDITS_FIRST
    seat.last = seat.credits and mode == codex_policy.CREDITS_LAST
    biggest = sorted(windows, key=lambda w: -w.span)
    seat.soon = [w.resets or (now + w.span if w.span else 0.0) for w in biggest]
    if biggest:
        week = biggest[0]
        hours = (week.resets - now) / 3600.0 if week.resets > now else (week.span / 3600.0 if week.span else 168.0)
        seat.pace = max(0.0, 100.0 - week.used) / max(hours, 1.0 / 60.0)
        seat.week_low = week.used >= LOW_SHARE and all(w.used < LOW_SHARE for w in biggest[1:])
    else:
        seat.pace = 100.0 / 168.0
    return seat


def _tier(share: float) -> int:
    return 2 if share >= USED_SHARE else 1 if share >= LOW_SHARE else 0


def _seat_tier(s: Seat) -> int:
    """Smart's tier of a seat: one spending its credits first, or running low
    on its week alone, has room (magpie ``seatTier``)."""
    if s.first:
        return 0
    t = _tier(s.used)
    return 0 if t == 1 and s.week_low else t


def _hour(at: float) -> float:
    return float(int(at // 3600)) if at else 0.0


def _renews_before(a: Seat, b: Seat) -> int:
    """Smart's order of two seats with room: the one learning first, then the
    one whose biggest window renews sooner, to the hour, one not known after."""
    if a.learns != b.learns:
        return -1 if a.learns else 1
    for k in range(max(len(a.soon), len(b.soon))):
        x = _hour(a.soon[k]) if k < len(a.soon) else 0.0
        y = _hour(b.soon[k]) if k < len(b.soon) else 0.0
        if x == y:
            continue
        if not x or not y:
            return -1 if not y else 1
        return -1 if x < y else 1
    return 0


def _smart(seats: list[Seat]) -> list[Seat]:
    from functools import cmp_to_key
    fine = [s for s in seats if _seat_tier(s) == 0]
    low = sorted((s for s in seats if _seat_tier(s) == 1), key=lambda s: s.used)
    gone = sorted((s for s in seats if _seat_tier(s) == 2), key=lambda s: (not s.credits, s.used))
    return sorted(fine, key=cmp_to_key(_renews_before)) + low + gone


def _drain_spent(s: Seat) -> bool:
    return s.held or (not s.first and s.known and s.used >= 100.0)


def _until_used_up(seats: list[Seat]) -> list[Seat]:
    """Until used up (magpie ``routes.Drain``)."""
    with _route_lock:
        at = next((i for i, s in enumerate(seats) if s.key == _drain.get("key")), -1)
        if at < 0:
            at = next((i for i, s in enumerate(seats) if not _drain_spent(s)), 0)
        elif _drain.get("past") or _drain_spent(seats[at]):
            for k in range(1, len(seats)):
                i = (at + k) % len(seats)
                if not _drain_spent(seats[i]):
                    at = i
                    break
        _drain.update(key=seats[at].key, past=False)
    return seats[at:] + seats[:at]


def _pace(seats: list[Seat]) -> list[Seat]:
    """Use before expiry (magpie ``routes.Pace``)."""
    from functools import cmp_to_key
    by_pace = sorted((s for s in seats if _seat_tier(s) == 0 and not s.learns), key=lambda s: -s.pace)
    band: dict[str, int] = {}
    top = 0.0
    for k, s in enumerate(by_pace):
        if k == 0:
            band[s.key], top = 0, s.pace
        elif s.pace < 0.9 * top:
            band[s.key], top = band[by_pace[k - 1].key] + 1, s.pace
        else:
            band[s.key] = band[by_pace[k - 1].key]

    def order(a: Seat, b: Seat) -> int:
        ta, tb = _seat_tier(a), _seat_tier(b)
        if ta != tb:
            return -1 if ta < tb else 1
        if ta == 2 and a.credits != b.credits:
            return -1 if a.credits else 1
        if ta > 0:
            return (a.used > b.used) - (a.used < b.used)
        if a.learns != b.learns:
            return -1 if a.learns else 1
        ba, bb = band.get(a.key, 0), band.get(b.key, 0)
        return (ba > bb) - (ba < bb)
    return sorted(seats, key=cmp_to_key(order))


def _pace_until_used_up(seats: list[Seat]) -> list[Seat]:
    """Before expiry, one by one (magpie ``routes.PaceDrain``)."""
    paced = _pace(seats)
    with _route_lock:
        on = next((s for s in seats if s.key == _drain.get("key")), None)
        if on is None or _drain.get("past") or _drain_spent(on):
            pick = next((s for s in paced if not _drain_spent(s) and not s.learns), None) \
                or next((s for s in paced if not _drain_spent(s)), None)
            on = pick or on or paced[0]
        _drain.update(key=on.key, past=False)
    learners = [s for s in paced if s is not on and s.learns and not _drain_spent(s) and not on.learns]
    return learners + [on] + [s for s in paced if s is not on and s not in learners]


def _in_turn(seats: list[Seat], new_turn: bool) -> list[Seat]:
    """In turn: each message the user sends starts one further along, its
    tool calls staying on the same account (magpie ``routes.Rotate`` with
    ``new-turn`` affinity)."""
    global _rotation
    with _route_lock:
        if new_turn:
            _rotation += 1
        n = _rotation % len(seats)
    return seats[n:] + seats[:n]


def _least_used(seats: list[Seat]) -> list[Seat]:
    """Least used first (magpie ``routes.LeastUsed``)."""
    def place(s: Seat) -> int:
        t = _tier(s.used)
        if s.learns:
            return 0
        shared = s.known and (s.used > 0 or any(s.soon))
        if t == 0:
            return 1 if shared else 2
        return t + 2
    return sorted(seats, key=lambda s: (place(s), not (s.credits and _tier(s.used) == 2), s.used))


def _by_weight(seats: list[Seat]) -> list[Seat]:
    """By weight: a smooth weighted round, as NGINX's (magpie ``routes.Weighted``, ``Round``)."""
    with _route_lock:
        for key in [k for k in _round if k not in {s.key for s in seats}]:
            del _round[key]
        total, best = 0, None
        for s in seats:
            _round[s.key] = _round.get(s.key, 0) + s.weight
            total += s.weight
            if best is None or _round[s.key] > _round[best.key]:
                best = s
        if best is None:
            return seats
        _round[best.key] -= total
    return [best] + [s for s in seats if s is not best]


def _free_first(seats: list[Seat]) -> list[Seat]:
    """Free first (magpie ``routes.FreeFirst``)."""
    return [s for s in seats if s.free] + [s for s in seats if not s.free]


def _fastest(seats: list[Seat]) -> list[Seat]:
    """Speed first (magpie ``routes.Fastest``), by the time to the first token."""
    gone = [s for s in seats if _seat_tier(s) == 2]
    fast = sorted((s for s in seats if _seat_tier(s) < 2 and s.ttft > 0), key=lambda s: s.ttft)
    unmeasured = [s for s in seats if _seat_tier(s) < 2 and s.ttft <= 0]
    band: dict[str, int] = {}
    top = 0.0
    for k, s in enumerate(fast):
        if k == 0:
            band[s.key], top = 0, s.ttft
        elif s.ttft > SPEED_ALIKE * top:
            band[s.key], top = band[fast[k - 1].key] + 1, s.ttft
        else:
            band[s.key] = band[fast[k - 1].key]
    place = {s.key: i for i, s in enumerate(seats)}
    fast.sort(key=lambda s: (band[s.key], place[s.key]))
    awake = fast + unmeasured
    if fast and unmeasured:
        with _route_lock:
            _probe["n"] += 1
            if _probe["n"] >= PROBE_EVERY:
                pick = unmeasured[_probe["turns"] % len(unmeasured)]
                _probe.update(n=0, turns=_probe["turns"] + 1)
                awake = [pick] + [s for s in awake if s is not pick]
    return awake + gone


def turn_order(now: Optional[float] = None, model: str = "", new_turn: bool = True) -> list[str]:
    """The accounts a turn on one of ChatGPT's own models is tried on, in
    order (magpie ``codexAccounts`` through its routing): the account Codex
    is on and those in turn, ordered by the Codex row's Routing; one at its
    usage cap, or at 100% of a window and set not to spend its credits, left
    out till that window renews; one set to spend its credits last after
    every other once a window is used up; one the backend holds last. Under
    Keep Signed In's Only switch, the account Codex is on alone."""
    from . import policy as codex_policy
    now = time.time() if now is None else now
    listed = logins()
    active = next((l for l in listed if l.active), None)
    spares = [] if codex_policy.switch_only() and active is not None else \
        [l for l in listed if not l.active and l.on and not l.lapsed]
    seats = [_seat(l, model, now) for l in ([active] if active is not None else []) + spares]
    seats = [s for s in seats if not capped(s.key, known(s.key), now)]
    awake = [s for s in seats if not s.held]
    asleep = [s for s in seats if s.held]
    if awake:
        route = codex_policy.routing()
        if route == "order":
            awake = list(awake)
        elif route == "drain":
            awake = _until_used_up(awake)
        elif route == "pace-drain":
            awake = _pace_until_used_up(awake)
        elif route == "rotate":
            awake = _in_turn(awake, new_turn)
        elif route == "usage":
            awake = _least_used(awake)
        elif route == "pace":
            awake = _pace(awake)
        elif route == "weight":
            awake = _by_weight(awake)
        elif route == "free":
            awake = _free_first(awake)
        elif route == "fast":
            awake = _fastest(awake)
        else:
            awake = _smart(awake)
        late = [s for s in awake if s.last and s.used >= 100.0]
        awake = [s for s in awake if s not in late] + late
        if awake[0].learns:
            with _route_lock:
                _learned.add(awake[0].key)
    return [s.key for s in awake + asleep]


# The sign-in moved on (magpie NextLogin, SwitchWhenSpent, loginReturn)

def _returns_path() -> Path:
    from ..keys import gateway_dir
    return gateway_dir() / "codex-login-returns.json"


def _return() -> dict[str, str]:
    try:
        doc = json.loads(_returns_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {k: str(v) for k, v in doc.items() if k in ("back", "to") and isinstance(v, str)} \
        if isinstance(doc, dict) else {}


def _set_return(back: str = "", to: str = "") -> None:
    from ..edit import write_bytes_atomic
    path = _returns_path()
    if not back:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    write_bytes_atomic(path, json.dumps({"back": back, "to": to}).encode("utf-8") + b"\n",
                       keep_mode=False, mode=0o600)


def return_of(active: str) -> str:
    """The account to sign Codex back in to while it is still on the one it
    was moved to, ``""`` for none (magpie ``loginReturnOf``)."""
    r = _return()
    if not r.get("back") or r.get("to") != active or r.get("back") == active:
        return ""
    return r["back"]


@dataclass(frozen=True)
class Move:
    frm: str
    to: str
    back: bool


def _switchable(login: Login) -> bool:
    """Codex can be signed in to it: not lapsed, not Codex's in another
    folder, not kept access token only (magpie ``switchable``)."""
    from . import policy as codex_policy
    return not login.lapsed and login.switchable and not codex_policy.access_only(login.key)


def next_login(now: Optional[float] = None) -> Optional[Move]:
    """The account Codex should be signed in to instead of the one it is on
    (magpie ``NextLogin``): kept signed in to one (Keep Signed In), that
    one, whatever it has left; else the one it was moved off, at once when
    kept on it, or once that has room again where the sign-in goes back
    (``codex_policy.returns_to_first``); else, when the one it is on is
    spent (held, at its routing's spent share or at its usage cap) and
    isn't set to spend its credits first, the first other in turn whose
    allowance is known and has room, or, every one spent too, the one with
    the most room left by :data:`ROOM_MARGIN`."""
    from . import policy as codex_policy
    now = time.time() if now is None else now
    listed = logins()
    active = next((l for l in listed if l.active), None)
    if active is None:
        return None
    kept_as = codex_policy.kept_as()
    if kept_as:
        target = next((l for l in listed if l.key == kept_as), None)
        if target is None or target.active or not _switchable(target):
            return None
        return Move(active.key, target.key, True)
    spares = [l for l in listed if not l.active and l.on and _switchable(l)]
    if not spares:
        return None
    share = codex_policy.spent_share()
    keep = codex_policy.keeps_login()
    back = return_of(active.key)
    first = next((l for l in spares if l.key == back), None)
    if keep:
        return Move(active.key, first.key, True) if first is not None else None
    if first is not None and codex_policy.returns_to_first():
        q = reading(first.key)
        if q is not None and not q.held and not used_past(q, BACK_SHARE, now) and not capped(first.key, q, now):
            return Move(active.key, first.key, True)
    q = reading(active.key)
    if q is None or (not q.held and not used_past(q, share, now) and not capped(active.key, q, now)):
        return None
    if not q.held and not capped(active.key, q, now) and spends_first(active.key, q):
        return None
    best = ""
    most = float("-inf") if q.held else room_left(q, share, now, cap_line(active.key)) + ROOM_MARGIN
    for spare in spares:
        got = reading(spare.key)
        if got is None or got.held:
            continue
        if not used_past(got, share, now) and not capped(spare.key, got, now):
            return Move(active.key, spare.key, False)
        room = room_left(got, share, now, cap_line(spare.key))
        if room > most:
            best, most = spare.key, room
    return Move(active.key, best, False) if best else None


_switched_at = 0.0
_switch_lock = threading.Lock()


def _switched(home: Path) -> None:
    global _switched_at
    _switched_at = time.time()
    from . import app as codex_app, beside as codex_beside
    codex_beside.forget_lists()
    codex_app.account_switched(home)


def switch(key: str) -> Optional[str]:
    """Sign Codex in to the account ``key``, the user's choice (magpie
    ``SwitchLogin``): OpenProgram no longer signs it back in to one it moved
    it off. The key of the account Codex was on, ``None`` when it stays."""
    with _switch_lock:
        _set_return()
        from . import logins as codex_logins
        was = codex_logins.switch(key)
    if was is not None:
        _switched(main_home())
    return was


def switch_when_spent(now: Optional[float] = None) -> Optional[str]:
    """Sign Codex in to the next account when the one it is on is spent, or
    back to the one it moved off once that has room (:func:`next_login`);
    the account it signed it in to, ``None`` when it stayed."""
    with _switch_lock:
        move = next_login(now)
        if move is None:
            return None
        r = _return()
        from . import logins as codex_logins
        try:
            codex_logins.switch(move.to)
        except SwitchRefused as exc:
            _log.info("Codex not moved to another of its ChatGPT accounts: %s", exc)
            return None
        if move.back:
            _set_return()
            _log.info("Codex's first ChatGPT account has room again; signed it back in to it")
        else:
            _set_return(r.get("back") if r.get("to") == move.frm and r.get("back") else move.frm, move.to)
            _log.info("Codex's ChatGPT account is spent; signed it in to the next in turn")
    _switched(main_home())
    return move.to


def look_every() -> float:
    """When the account Codex is on is looked at next (magpie ``codexLookEvery``)."""
    current = live()
    q = known(current.key) if current is not None else None
    if q is not None and (q.held or used_past(q, NEAR_SHARE) or cap_near(current.key, q)):
        return NEAR_EVERY
    return LOOK_EVERY


def idle(now: Optional[float] = None) -> bool:
    """Codex has written no session in :data:`IDLE_AFTER` (magpie ``codexIdle``)."""
    from . import app as codex_app
    return codex_app.sessions_quiet(main_home(), now, IDLE_AFTER)


def every_at(every: float, now: Optional[float] = None) -> tuple[float, bool]:
    """How long after a look the next reads Codex's accounts, given ``every``
    (:func:`look_every`), and whether that is for Codex being idle: only an
    account not near out waits the longer while idle (magpie ``codexEveryAt``)."""
    if every >= LOOK_EVERY and idle(now):
        return IDLE_EVERY, True
    return every, False


def switched_at() -> float:
    return _switched_at


def app_back(home: Optional[Path] = None) -> bool:
    """The Codex app still runs an app-server it started before Codex last
    switched accounts, which shows the account it read then (magpie
    ``CodexAppBack``): the row offers its Restart."""
    if not _switched_at:
        return False
    from . import app as codex_app
    return codex_app.server_behind(home or main_home(), _switched_at)


# What a reply says of its account (magpie gateway codex_limits.go)

def _limit_name_image(value: str) -> bool:
    name = value.strip().lower().replace("-", "_")
    return bool(name) and "image" in name


def header_limits(headers: Any, now: Optional[float] = None) -> list[Window]:
    """The windows the ``x-codex-primary-*`` and ``x-codex-secondary-*``
    headers tell (magpie ``codexHeaderLimits``)."""
    now = time.time() if now is None else now
    get = lambda name: str(headers.get(name) or "").strip()  # noqa: E731
    if _limit_name_image(get("x-codex-active-limit")):
        return []
    out = []
    for which in ("primary", "secondary"):
        pre = f"x-codex-{which}-"
        try:
            used = float(get(pre + "used-percent"))
            minutes = int(get(pre + "window-minutes"))
        except ValueError:
            continue
        if minutes <= 0:
            continue
        resets = 0.0
        try:
            resets = float(int(get(pre + "reset-at")))
        except ValueError:
            try:
                after = int(get(pre + "reset-after-seconds"))
                resets = now + after if after > 0 else 0.0
            except ValueError:
                pass
        out.append(Window(used, minutes * 60.0, resets))
    return out


def _bool(value: str) -> Optional[bool]:
    value = value.strip().lower()
    if value in ("true", "1"):
        return True
    if value in ("false", "0"):
        return False
    return None


def header_credits(headers: Any) -> Optional[bool]:
    """Whether the account goes on on credits, as ``x-codex-credits-*`` tell (magpie ``codexHeaderCredits``)."""
    if _limit_name_image(str(headers.get("x-codex-active-limit") or "")):
        return None
    has = _bool(str(headers.get("x-codex-credits-has-credits") or ""))
    unlimited = _bool(str(headers.get("x-codex-credits-unlimited") or ""))
    if has is None or unlimited is None:
        return None
    return goes_on_credits(has, unlimited, str(headers.get("x-codex-credits-balance") or ""))


def event_limits(data: Any, now: Optional[float] = None) -> tuple[list[Window], Optional[bool]]:
    """The windows and credits a ``codex.rate_limits`` event tells (magpie
    ``codexEventLimits``, ``codexEventCredits``); none for one of a limit
    other than the account's own."""
    now = time.time() if now is None else now
    if not isinstance(data, dict) or data.get("type") != "codex.rate_limits":
        return [], None
    metered = str(data.get("metered_limit_name") or "").strip().lower().replace("-", "_")
    if metered and metered != "codex":
        return [], None
    out = []
    limits = data.get("rate_limits") if isinstance(data.get("rate_limits"), dict) else {}
    for which in ("primary", "secondary"):
        w = limits.get(which)
        if not isinstance(w, dict) or not isinstance(w.get("used_percent"), (int, float)):
            continue
        minutes = int(w.get("window_minutes") or 0)
        if minutes <= 0:
            continue
        resets = float(w.get("reset_at") or 0)
        if not resets and w.get("reset_after_seconds"):
            resets = now + float(w["reset_after_seconds"])
        out.append(Window(float(w["used_percent"]), minutes * 60.0, resets))
    credits = data.get("credits") if isinstance(data.get("credits"), dict) else None
    on = None
    if credits is not None and isinstance(credits.get("has_credits"), bool) and isinstance(credits.get("unlimited"), bool):
        on = goes_on_credits(credits["has_credits"], credits["unlimited"], str(credits.get("balance") or ""))
    return out, on


def heard(key: str, headers: Any) -> None:
    """Keep what a reply's headers say of the account."""
    note_limits(key, header_limits(headers))
    on = header_credits(headers)
    if on is not None:
        note_credits(key, on)


async def tapped(key: str, chunks: Any, model: str = "", started: float = 0.0) -> Any:
    """A reply passed on as it comes, its ``codex.rate_limits`` event, in its
    first :data:`LIMITS_SCAN` bytes, kept for the account, and the time from
    ``started`` (``time.monotonic``) to its first bytes kept as its speed."""
    buffer, done = b"", False
    async for chunk in chunks:
        if started and chunk:
            note_speed(key, model, (time.monotonic() - started) * 1000.0)
            started = 0.0
        if not done:
            buffer += chunk
            while b"\n" in buffer and not done:
                line, buffer = buffer.split(b"\n", 1)
                line = line.strip()
                if not line.startswith(b"data:") or b'"codex.rate_limits"' not in line:
                    continue
                try:
                    event = json.loads(line[5:].strip())
                except ValueError:
                    event = None
                windows, on = event_limits(event)
                note_limits(key, windows)
                if on is not None:
                    note_credits(key, on)
                done, buffer = True, b""
            if len(buffer) > LIMITS_SCAN:
                done, buffer = True, b""
        yield chunk


def account_out(status: int, body: bytes) -> bool:
    """The backend turned the turn away for the account, not the request: out
    of its allowance, its credits, or rate limited (magpie ``codexAccountOut``).
    A 401 is never one."""
    if status == 401:
        return False
    text = body[:4096].decode("utf-8", "replace").lower()
    if status == 403 and "usage_not_included" in text:
        return True
    if status == 429:
        return True
    return status in (402, 403) and any(word in text for word in ("usage_limit", "quota", "credit"))
