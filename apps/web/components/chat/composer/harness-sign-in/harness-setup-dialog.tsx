"use client";

/**
 * The commands that make an outside agent usable on this computer, or on the
 * WSL distribution or SSH host of the chat's project: open a terminal there,
 * install the agent, sign in. OpenProgram runs none of them: installing a
 * program and signing in are the person's own steps. "Check Again" reads the
 * agent again, and one that is ready is chosen for the chat.
 */
import { useState, type ReactNode } from "react";
import { useQueryClient } from "@tanstack/react-query";

import { useBoundChat } from "@/components/chat/top-bar/bound-chat";
import { useHarness, useHarnessPick } from "@/components/chat/top-bar/menus/harness-menu";
import { Button } from "@/components/ui/button";
import { CopyButton } from "@/components/ui/copy-button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { desktopBridge } from "@/lib/desktop/desktop-bridge";
import { showToast } from "@/lib/format-utils/toast";
import { useTranslation } from "@/lib/i18n";
import { checkHarness } from "@/lib/models/harness-listing";
import { unavailable, type Harness } from "@/lib/models/harnesses";
import { useCenterTabs } from "@/lib/tabs/center-tabs-store";
import { closeHarnessSetup, useHarnessSetup } from "./harness-setup-store";
import styles from "./harness-sign-in.module.css";

function Command({ label, value, children }: { label: string; value: string; children?: ReactNode }) {
  const { text } = useTranslation();
  return (
    <li className="min-w-0">
      <span>{label}</span>
      <div className={styles.line}>
        <code className={styles.command}>{value}</code>
        <CopyButton value={value} label={text("Copy command", "复制命令")} />
      </div>
      {children}
    </li>
  );
}

export function HarnessSetupDialog() {
  const { chatKey } = useBoundChat();
  const open = useHarnessSetup((s) => (s.open && s.open.chatKey === chatKey ? s.open.harness : null));
  return open ? <Setup harness={open} /> : null;
}

function Setup({ harness }: { harness: string }) {
  const { text } = useTranslation();
  const client = useQueryClient();
  const { sessionId } = useBoundChat();
  const state = useHarness(true);
  const pick = useHarnessPick(state, closeHarnessSetup);
  const [checking, setChecking] = useState(false);
  /** What the last check found, when it still cannot be used. */
  const [found, setFound] = useState<Harness | null>(null);
  const entry = found ?? state.harnesses?.find((row) => row.id === harness);
  const setup = entry?.setup;
  if (!entry || !setup) return null;
  const there = setup.machine;

  async function check() {
    setChecking(true);
    try {
      const now = await checkHarness(sessionId, harness, state.machine?.projectId);
      await client.invalidateQueries({ queryKey: ["harnesses"] });
      if (now && !unavailable(now)) {
        showToast(there ? text(`${now.label} is ready on ${there}.`, `${now.label} 已在 ${there} 上就绪。`)
          : text(`${now.label} is ready.`, `${now.label} 已就绪。`));
        await pick(harness, now);
        return;
      }
      setFound(now?.setup ? now : null);
      const why = now?.checkError || now?.detail
        || (now?.installed ? text(`${now.label} is installed, but not signed in yet.`, `已安装 ${now.label}，但还没有登录。`)
          : text("It was not found yet.", "还没有找到它。"));
      showToast(why, { tone: "warn" });
    } catch (e) {
      showToast(text("Could not check: ", "检查失败：") + String(e), { tone: "error" });
    } finally {
      setChecking(false);
    }
  }

  return (
    <Dialog open onOpenChange={(next) => { if (!next) closeHarnessSetup(); }}>
      <DialogContent className="sm:max-w-lg">
        <DialogHeader>
          <DialogTitle>{there ? text(`Set Up ${entry.label} on ${there}`, `在 ${there} 上设置 ${entry.label}`)
            : text(`Set Up ${entry.label}`, `设置 ${entry.label}`)}</DialogTitle>
          <DialogDescription>
            {there ? text(
              `This chat's project is on ${there}, so ${entry.label} runs there and has its own sign-in there. Run these commands in a terminal.`,
              `这个对话的项目在 ${there} 上，所以 ${entry.label} 在那里运行，并在那里单独登录。请在终端中运行这些命令。`,
            ) : text(
              `${entry.label} runs on this computer with its own sign-in. Run these commands in a terminal, then check again.`,
              `${entry.label} 在这台电脑上运行，使用它自己的登录。请在终端中运行这些命令，然后重新检查。`,
            )}
          </DialogDescription>
        </DialogHeader>
        <ol className={styles.steps}>
          {setup.connect ? <Command label={text(`Open a terminal on ${there}`, `打开 ${there} 的终端`)} value={setup.connect} /> : null}
          {entry.installed ? null : setup.install
            ? <Command label={text(`Install ${entry.label}`, `安装 ${entry.label}`)} value={setup.install} />
            : <li className="min-w-0">{text(`Install ${entry.label} as its documentation says.`, `按 ${entry.label} 的文档安装。`)}</li>}
          {setup.signIn ? (
            <Command label={text("Sign in", "登录")} value={setup.signIn}>
              {setup.then ? <span>{text("Then enter ", "然后输入 ")}<code className={styles.command}>{setup.then}</code></span> : null}
            </Command>
          ) : null}
        </ol>
        {setup.url ? (
          <a className="w-fit text-fs-sm text-text-muted underline" href={setup.url} target="_blank" rel="noreferrer">
            {text(`${entry.label} documentation`, `${entry.label} 文档`)}
          </a>
        ) : null}
        <DialogFooter>
          {desktopBridge()?.terminal ? (
            <Button variant="ghost" onClick={() => useCenterTabs.getState().openBuiltinTab("terminal")}>
              {text("Open Terminal", "打开终端")}
            </Button>
          ) : null}
          <Button disabled={checking} onClick={() => void check()}>
            {checking ? text("Checking…", "正在检查…") : text("Check Again", "重新检查")}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
