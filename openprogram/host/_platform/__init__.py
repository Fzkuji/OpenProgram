"""Platform operations that differ between POSIX and Windows, one module per area.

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
"""
