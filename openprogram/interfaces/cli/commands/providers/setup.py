"""``openprogram providers setup`` — the interactive first-time credential wizard."""
from __future__ import annotations
import sys
from typing import Any
from openprogram.host._platform.language import said, tr
from openprogram.models.auth.store import get_store
from openprogram.models.auth.types import Credential


def _already_held(store, cred: Credential) -> bool:
    """The provider's list already holds this sign-in's secret."""
    held = {c.payload.auth_value for c in store.stored(cred.provider_id).credentials}
    return bool(cred.payload.auth_value) and cred.payload.auth_value in held


def _cmd_setup() -> int:
    """Interactive wizard — arrow-key menus when questionary is
    installed, plain input() fallback otherwise.

    The questionary path is the primary UX (modelled after OpenClaw's
    clack-based setup). The fallback exists so environments without the
    dep — minimal installs, some CI sandboxes — still get a usable
    wizard, just without the navigation ergonomics.
    """
    try:
        from .interactive import run_interactive_setup
        return run_interactive_setup()
    except (KeyboardInterrupt, EOFError):
        print(tr("\n\nSetup interrupted. Run `openprogram providers setup` again "
                 "when you're ready. Progress so far is already saved.",
                 "\n\n设置已中断，已完成的部分已保存。需要时再次运行 `openprogram providers setup`。"),
              file=sys.stderr)
        return 130



def _run_setup() -> int:
    from .formatting import _confirm, _payload_summary, _popular
    from .keys import _cmd_add
    from openprogram.models.auth.adoption import _sources

    store = get_store()

    print("═" * 60)
    print(tr("  OpenProgram — provider setup", "  OpenProgram：设置服务商"))
    print("═" * 60)
    print()
    print(tr("This wizard walks you through connecting AI providers.\n"
             "We'll scan for sign-ins other tools hold (Codex, Qwen, GitHub\n"
             "CLIs) and offer to import them. You can skip any\n"
             "step. Nothing is sent anywhere; everything stays on this box.",
             "这个向导帮助你连接 AI 服务商。\n"
             "它会扫描其他工具（Codex、Qwen、GitHub CLI）已有的登录，并询问是否导入。\n"
             "任何一步都可以跳过。不会发送任何内容，所有数据都留在这台电脑上。"))
    print()
    if _confirm(tr("Start?", "开始？"), default=True) is False:
        print(tr("Cancelled.", "已取消。"))
        return 0

    # --- step 1: scan -----------------------------------------------------
    print(tr("\n[1/3] Scanning for existing credentials...\n", "\n[1/3] 正在扫描已有的凭据...\n"))
    findings: list[tuple[Any, list[Credential]]] = []
    for src in _sources():
        try:
            creds = src.try_import(store.root)
        except Exception:
            continue
        if creds:
            findings.append((src, creds))

    if not findings:
        print(tr("  (nothing detected)", "  （没有检测到）"))
    else:
        count = sum(len(c) for _, c in findings)
        print(tr(f"  Found {count} adoptable credential(s):", f"  找到 {count} 个可以导入的凭据："))
        for src, creds in findings:
            for c in creds:
                print(f"    · {src.source_id:24s} → {c.provider_id} "
                      f"({_payload_summary(c)})")

    # --- step 2: adopt ----------------------------------------------------
    adopted = 0
    if findings:
        print()
        adopt_all = _confirm(tr("Import all of them?", "全部导入？"), default=True)
        for src, creds in findings:
            for cred in creds:
                if adopt_all is False:
                    pick = _confirm(
                        tr(f"  Import {src.source_id} → {cred.provider_id}?", f"  导入 {src.source_id} → {cred.provider_id}？"),
                        default=True,
                    )
                    if not pick:
                        continue
                if _already_held(store, cred):
                    continue
                try:
                    store.add_credential(cred)
                    adopted += 1
                except Exception as e:
                    print(tr(f"    (failed to add: {e})", f"    （添加失败：{said(e)}）"))
        print(tr(f"\n  Imported {adopted} credential(s).", f"\n  已导入 {adopted} 个凭据。"))

    # --- step 3: manual login for missing popular providers ---------------
    print(tr("\n[2/3] Manual login for providers not yet covered...\n", "\n[2/3] 手动登录尚未添加的服务商...\n"))
    for prov_id, label in _popular()[:5]:
        if store.get(prov_id).credentials:
            continue
        pick = _confirm(tr(f"  Log into {label} now?", f"  现在登录 {label}？"), default=False)
        if not pick:
            continue
        try:
            rc = _cmd_add(prov_id)
            if rc != 0:
                print(tr(f"    (skipped — {prov_id} login exited {rc})", f"    （已跳过：{prov_id} 登录的退出代码为 {rc}）"))
        except (KeyboardInterrupt, EOFError):
            print(tr("\n    (aborted)", "\n    （已取消）"))
            continue

    # --- outro ------------------------------------------------------------
    print(tr("\n[3/3] Done.\n", "\n[3/3] 完成。\n"))
    print(tr("  Verify anytime:", "  随时可以检查："))
    print("    openprogram providers list")
    print("    openprogram providers doctor")
    print(tr("    openprogram providers keys <provider> list", "    openprogram providers keys <服务商> list"))
    print()
    return 0

