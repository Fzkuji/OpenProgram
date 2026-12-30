# `openprogram/interfaces/channels/`

> Chat-channel registry.

## Overview

A *channel* is a platform (wechat, telegram, discord, slack, feishu,
dingtalk — plus any externally-registered platform).
A *channel account* is one specific bot login of that platform — e.g.
a single Telegram bot token, one WeChat QR-scan session, or one Feishu /
DingTalk enterprise bot app.

Each channel class takes ``account_id`` in ``__init__`` and reads
its credentials from
``<state>/channels/<channel>/accounts/<account_id>/credentials.json``.

Built-in platforms (telegram / discord / slack / wechat / feishu /
dingtalk) are registered lazily in :data:`CHANNEL_CLASSES` so importing
the package does not eagerly load unused channel modules. External
plugins register additional platforms via:

1. ``importlib.metadata`` entry-points under group
   ``openprogram.channels``. Plugin ``pyproject.toml`` example::

        [project.entry-points."openprogram.channels"]
        whatsapp = "my_pkg.whatsapp:WhatsAppChannel"

2. Imperative :func:`register_channel` call (在 plugin 的
   ``hooks.session_start`` 或 ``__init__`` 里). 适合代码内动态注册.

修 audit 缺陷 10: 之前 CHANNEL_CLASSES 是硬编码 dict, 加新 platform
要改源码 + 4 个 helper. 现在 plugin 可以直接挂.

## Files in this directory

- **`_broadcast.py`** — Channel turn 完成后给 webui 推 WS event
- **`_heartbeats.py`** — Channel adapter running marks
- **`_wechat_media.py`** — WeChat (iLink) 媒体
- **`accounts.py`** — Multi-account channel credential store
- **`base.py`** — Channel 抽象
- **`bindings.py`** — Channel → Agent routing
- **`link_registration.py`** — The channels interface's implementation of the core's channel link
- **`outbound.py`** — Outbound

## Sub-packages

- **`delivery/`** — Getting a reply onto the platform: transport of the bytes,
- **`implementations/`** — Channel implementations
- **`inbound/`** — From a platform message to an agent turn: the access gate, the room

_Auto-generated from `__init__.py` docstring — keep that as the source of truth; re-run `python scripts/generators/gen_dir_readmes.py` from the repo root to refresh._
