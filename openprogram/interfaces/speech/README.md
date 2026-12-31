# `openprogram/interfaces/speech/`

> Speech: text to speech for CLI replies and speech to text for voice input.

## Overview

Importing the package registers speech to text with the core's
``openprogram.runtime.speech_link`` (:mod:`.link_registration`).

## Files in this directory

- **`audio.py`** — Audio for speech to text: ffmpeg conversion and the silence check
- **`diarize.py`** — Telling apart the speakers of one recording
- **`ingest.py`** — Unified audio attachment transcription: duration probing, 5-minute chunking,
- **`link_registration.py`** — The speech interface's implementation of the core's speech link
- **`speech_to_text.py`** — Speech to text for the composer's voice input
- **`text_to_speech.py`** — Text-to-speech playback for CLI chat replies and the page
- **`whisper_runner.py`** — Transcribe one WAV file with whisper.cpp through pywhispercpp, in a process of its own

_Auto-generated from `__init__.py` docstring — keep that as the source of truth; re-run `python scripts/generators/gen_dir_readmes.py` from the repo root to refresh._
