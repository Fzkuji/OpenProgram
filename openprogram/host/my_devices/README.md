# `openprogram/host/my_devices/`

> My devices: the one list of a person's computers and phones that all of them share.

## Overview

Each computer keeps the list itself (``store``) and passes it to the
devices in it; no server holds it. It is made of two facts, "added" and
"removed", each signed by the computer that wrote it with its own key
(``key``, ``facts``). A device is known by that key: its name, address,
hardware id and account never decide anything. Which facts count is
decided by one rule (``rules``), so that computers that have heard the
same facts and answers hold the same list.

The list says who belongs together. What opens a door is still a
credential per pair of devices (``interfaces/server/device_access.py``).

Design: docs/reference/design/integrations/remote-openprogram.html

## Files in this directory

- **`facts.py`** — Signed envelopes: the facts of the list, and the card on which a device says how it is reached
- **`join.py`** — Get a credential from a computer of the list without a code, at an address on its card
- **`key.py`** — This computer's own Ed25519 key: what proves which device it is to one it has never met
- **`rules.py`** — Which devices are in the list: the one rule every computer applies to the facts it has heard
- **`store.py`** — Where this computer keeps the list: ``<state>/web/my-devices.json``, and every change to it

_Auto-generated from `__init__.py` docstring — keep that as the source of truth; re-run `python scripts/generators/gen_dir_readmes.py` from the repo root to refresh._
