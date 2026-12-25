"""A stand-in ``cursor-agent`` for the engine's tests.

It answers ``--version`` and ``create-chat`` and runs ``-p --output-format
stream-json [--resume <id>] [--model <m>] [--force] <prompt>`` turns from a
scenario (``FAKE_CURSOR_SCENARIO``: a list of turns, each a list of lines to
write, ``{"sleep": s}`` to wait, ``{"run": [...]}`` to run a program to its end, ``{"exit": n, "stderr": "…"}`` to end there,
``{"signin": true}`` to show the screen a run without sign-in shows and
wait). Each run is logged (``FAKE_CURSOR_LOG``: argv, folder and PATH), and each
chat is kept as ``cursor-agent`` keeps it, a ``store.db`` under
``$CURSOR_CONFIG_DIR/chats/<md5 of its folder>/<id>/``, so the app's reader
reads it.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import time
import uuid
from pathlib import Path

HOME = Path(os.environ.get("CURSOR_CONFIG_DIR") or Path.home() / ".cursor")


def _log(row: dict) -> None:
    path = os.environ.get("FAKE_CURSOR_LOG")
    if path:
        with open(path, "a") as fh:
            fh.write(json.dumps(row) + "\n")


def _folder(cid: str, cwd: str) -> Path:
    return HOME / "chats" / hashlib.md5(cwd.encode()).hexdigest() / cid


def _varint(n: int) -> bytes:
    out = bytearray()
    while True:
        byte, n = n & 0x7F, n >> 7
        out.append(byte | (0x80 if n else 0))
        if not n:
            return bytes(out)


def _field(number: int, value: bytes) -> bytes:
    return _varint(number << 3 | 2) + _varint(len(value)) + value


def _save(folder: Path, messages: list) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "fake.json").write_text(json.dumps(messages))
    store = folder / "store.db"
    if store.exists():
        store.unlink()
    con = sqlite3.connect(store)
    con.execute("CREATE TABLE blobs (id TEXT PRIMARY KEY, data BLOB)")
    con.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")

    def put(data: bytes) -> bytes:
        digest = hashlib.sha256(data).digest()
        con.execute("INSERT OR REPLACE INTO blobs VALUES (?, ?)", (digest.hex(), data))
        return digest

    root = b"".join(_field(1, put(json.dumps(m).encode())) for m in messages)
    meta = {"agentId": folder.name, "name": "New Agent", "createdAt": 1790500000000,
            "latestRootBlobId": put(root).hex() if messages else ""}
    con.execute("INSERT INTO meta VALUES ('0', ?)", (json.dumps(meta).encode().hex(),))
    con.commit()
    con.close()


def _out(event: dict) -> None:
    sys.stdout.write(json.dumps(event) + "\n")
    sys.stdout.flush()


def _turn() -> list:
    scenario = os.environ.get("FAKE_CURSOR_SCENARIO")
    turns = json.loads(Path(scenario).read_text()) if scenario and Path(scenario).exists() else []
    state = Path(os.environ.get("FAKE_CURSOR_STATE") or HOME / "fake-turns")
    done = int(state.read_text()) if state.exists() else 0
    state.write_text(str(done + 1))
    return turns[done] if done < len(turns) else [{"type": "assistant", "message": {
        "role": "assistant", "content": [{"type": "text", "text": "ok"}]}}]


def main(argv: list[str]) -> int:
    cwd = os.getcwd()
    _log({"argv": argv, "cwd": cwd, "path": os.environ.get("PATH", "")})
    if argv[:1] in (["--version"], ["-v"]):
        print("2025.09.18-7ae6800")
        return 0
    if argv[:1] == ["create-chat"]:
        cid = str(uuid.uuid4())
        _save(_folder(cid, cwd), [])
        print(cid)
        return 0
    if "-p" not in argv:
        print("Press any key to sign in...", end="", flush=True)
        time.sleep(30)
        return 1
    prompt = argv[-1]
    cid = argv[argv.index("--resume") + 1] if "--resume" in argv else str(uuid.uuid4())
    folder = _folder(cid, cwd)
    if "--resume" in argv and not (folder / "fake.json").exists():
        sys.stderr.write(f"Error: chat {cid} not found\n")
        return 1
    turn = _turn()
    if turn and turn[0].get("signin"):
        print("\x1b[2J Press any key to sign in...", end="", flush=True)
        time.sleep(30)
        return 1
    messages = json.loads((folder / "fake.json").read_text()) if (folder / "fake.json").exists() else []
    messages.append({"role": "user", "content": [
        {"type": "text", "text": f"<user_info>OS: test</user_info>\n<user_query>{prompt}</user_query>"}]})
    _save(folder, messages)
    _out({"type": "system", "subtype": "init", "apiKeySource": "login", "cwd": cwd, "session_id": cid,
          "model": "Auto", "permissionMode": "default"})
    _out({"type": "user", "message": {"role": "user", "content": [{"type": "text", "text": prompt}]}, "session_id": cid})
    reply = ""
    for line in turn:
        if "sleep" in line:
            time.sleep(float(line["sleep"]))
            continue
        if "run" in line:
            subprocess.run(line["run"], check=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
            continue
        if "exit" in line:
            if line.get("stderr"):
                sys.stderr.write(line["stderr"] + "\n")
                sys.stderr.flush()
            return int(line["exit"])
        if line.get("type") == "assistant":
            reply += "".join(p.get("text", "") for p in line["message"]["content"])
        _out({**line, "session_id": cid})
    messages.append({"role": "assistant", "content": [{"type": "text", "text": reply}]})
    _save(folder, messages)
    _out({"type": "result", "subtype": "success", "is_error": False, "result": reply, "session_id": cid,
          "duration_ms": 5})
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
