# `openprogram/host/_platform/`

> Platform operations that differ between POSIX and Windows, one module per area.

## Overview

Callers import the module that owns the operation: ``filesystem`` (paths,
owner-only permissions, directory handles), ``locking`` (``flock``),
``processes`` (liveness, kill trees, port owners), ``process_exits``
(learning the moment a process ends), ``changes`` and ``file_events``
(learning that something changed), ``process_launcher`` (starting a
command without copying this process), ``process_ownership``
(process groups and Windows jobs), ``command_shell`` (which shell a
command runs in), ``terminal`` (shell invocations, PTYs, bundled tools),
``terminal_process`` (a program in a Windows pseudo console, like a ``Popen``),
``environment`` (browser, WSL, release and service backends),
``tool_folders`` (where a Windows user's command-line tools are besides PATH),
``ripgrep`` (the ``rg`` the search tools run, the computer's own or the bundled one),
``own_browser`` (the switches that keep a browser OpenProgram starts from asking
for a password),
``screen_capture_audio`` (audio-only ScreenCaptureKit streams on macOS),
``process_loopback_audio`` (what programs on Windows play),
``system_sound`` (the computer's sound cut into chunks for an application's recording),
``architecture`` (the CPU architecture the interpreter runs as, which
picks packages), ``front`` (giving the front back to the application the user is in),
``power`` (holding the system awake during an execution), ``suspension``
(how long the computer has slept),
``keychain`` (the one way to macOS' keychain, by an act of the person),
``timer_resolution`` (the fine system timer a Windows Worker asks for),
``scheduled_task`` (what a Windows scheduled task runs, without a window),
``clipboard`` (copying text), ``language`` (the language a person reads, and the system's),
``json_codec`` (large JSON, with exact rules)
and ``asyncio``.

## Files in this directory

- **`architecture.py`** — The CPU architecture this Python runs as, in the release matrix's words
- **`asyncio.py`** — Platform asyncio
- **`atomic_file.py`** — Atomic whole-file writes, for the small state files that are replaced
- **`background_passes.py`** — What a process does on its own: how often, why, and what processor time it takes
- **`changes.py`** — How a Worker learns that something changed, instead of looking again
- **`clipboard.py`** — Putting text on the system clipboard with the tool each platform ships
- **`cloud_files.py`** — Files whose content a cloud folder keeps elsewhere: iCloud Drive, OneDrive and others
- **`command_shell.py`** — Which shell a command runs in, decided in one place
- **`dev_releases.py`** — The releases of the development runtime (``~/.openprogram-dev/runtime``)
- **`disk_space.py`** — How much space a disk has, what a folder takes on it, and which errors mean that it is full
- **`environment.py`** — Platform environment
- **`file_event_sources.py`** — How each platform tells of changed files: what :mod:`file_events` asks for its notices
- **`file_events.py`** — Changes other processes make to files, told to a topic of :mod:`changes`
- **`file_manager.py`** — Show a file in the file manager, or start an exported application, on this computer
- **`filesystem.py`** — Platform filesystem
- **`front.py`** — What the user has in front stays in front while an agent operates something else
- **`git_locks.py`** — Lock files of git commands that are ended before they finish
- **`host_facts.py`** — What the layers above tell the platform layer
- **`json_codec.py`** — JSON of the logs, sockets, imports and transcripts: ``orjson`` with exact rules
- **`keychain.py`** — macOS' keychain: the one way to it, and when it may be taken
- **`language.py`** — The language a person reads: English or Chinese
- **`lean_imports.py`** — Leave out what third-party packages import for features OpenProgram never uses
- **`locking.py`** — Advisory file locking with the POSIX ``fcntl.flock`` surface on every platform
- **`own_browser.py`** — How a browser OpenProgram starts for itself is kept from the person's stored passwords
- **`own_responsibility.py`** — Start a macOS process that answers for its own privacy grants
- **`playing_programs.py`** — The programs on Windows that play sound or have opened a sound output
- **`power.py`** — Optional idle-system-sleep assertion for active agent execution
- **`process_exits.py`** — Learning that a process ended the moment it ends
- **`process_launcher.py`** — Start an external command at a cost that does not depend on this process's memory
- **`process_loopback_audio.py`** — What programs on Windows play, captured through WASAPI process loopback
- **`process_ownership.py`** — Platform process ownership
- **`processes.py`** — Platform processes
- **`ripgrep.py`** — The ripgrep program (``rg``) that the search tools run and that commands find on ``PATH``
- **`runtime_layout.py`** — Where everything lives under ``<state>/runtime``, and whether we run from it
- **`scheduled_task.py`** — What a Windows scheduled task runs, with a console that has no window
- **`screen_capture_audio.py`** — Audio-only ScreenCaptureKit streams on macOS, and the WAV their samples become
- **`screen_windows.py`** — The windows on screen, front to back, with their frames: what a screenshot snaps to
- **`served_version.py`** — Which sealed version this process serves files from
- **`stopping.py`** — The process is stopping: long passes end at their next item
- **`suspension.py`** — How long the computer has been suspended, on every system
- **`system_sound.py`** — The computer's sound, recorded in the worker and cut into chunks
- **`terminal.py`** — Platform terminal
- **`terminal_process.py`** — A program in a Windows pseudo console (ConPTY), handled like a ``Popen``
- **`thread_times.py`** — The processor time each live thread of this process has used, asked from the system
- **`timer_resolution.py`** — Ask Windows for a one-millisecond timer while the Worker runs
- **`tool_folders.py`** — The folders command-line tools are in that a running process's PATH may lack on Windows
- **`windows_ocr.py`** — Text in an image, read by the OCR engine Windows ships (``Windows.Media.Ocr``)

_Auto-generated from `__init__.py` docstring — keep that as the source of truth; re-run `python scripts/generators/gen_dir_readmes.py` from the repo root to refresh._
