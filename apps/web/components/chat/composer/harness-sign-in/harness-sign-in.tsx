"use client";

/**
 * What an outside agent still needs before the first message: its program, a
 * sign-in it said is missing, with the agent's own command, or a value of one
 * of its environment variables that is not on this computer; and an added
 * agent that was removed. The message can be sent all the same; an agent that
 * is signed in by then answers it.
 */
import { useState } from "react";
import { useQueryClient } from "@tanstack/react-query";

import { useBoundChat } from "@/components/chat/top-bar/bound-chat";
import { harnessName, useHarness } from "@/components/chat/top-bar/menus/harness-menu";
import { Button } from "@/components/ui/button";
import { CopyButton } from "@/components/ui/copy-button";
import { desktopBridge } from "@/lib/desktop/desktop-bridge";
import { showToast } from "@/lib/format-utils/toast";
import { useTranslation } from "@/lib/i18n";
import { checkHarness } from "@/lib/models/harness-listing";
import { editAddress, gatewayModel, harnessNeeds, isAddedAgent, machineProblem, startProblem } from "@/lib/models/harnesses";
import { navigate } from "@/lib/nav/navigate";
import { useCenterTabs } from "@/lib/tabs/center-tabs-store";
import { HarnessSetupDialog } from "./harness-setup-dialog";
import { openHarnessSetup } from "./harness-setup-store";
import styles from "./harness-sign-in.module.css";

export function HarnessSignInNotice() {
  return <><Notice /><HarnessSetupDialog /></>;
}

function Notice() {
  const { text } = useTranslation();
  const client = useQueryClient();
  const { sessionId, chatKey } = useBoundChat();
  const state = useHarness();
  const [checking, setChecking] = useState(false);
  const entry = state.entry;
  // Codex and Claude Code run a model of OpenProgram without a sign-in of their own.
  const ownSignIn = !gatewayModel(state.model ?? "");
  const needs = !ownSignIn && entry?.installed && harnessNeeds(entry) === "setup" ? null : harnessNeeds(entry);
  const name = harnessName(state);
  if (state.removed) {
    return (
      <section className={styles.card} role="status" data-harness-needs="removed">
        <span className={styles.words}>
          {text(`${name} was removed from OpenProgram. Choose another harness to continue this chat.`,
            `${name} 已从 OpenProgram 移除。请选择其他 Harness 以继续这个对话。`)}
        </span>
        <Button variant="elevated" size="xs" onClick={() => navigate("/settings/harnesses")}>
          {text("Open Settings", "打开设置")}
        </Button>
      </section>
    );
  }
  if (state.harness && state.error) {
    return (
      <section className={styles.card} role="status" data-harness-needs="machine">
        <span className={styles.words}>{machineProblem(state.error, text)}</span>
        <Button variant="elevated" size="xs" onClick={() => navigate("/settings/machines")}>
          {text("Open Settings", "打开设置")}
        </Button>
      </section>
    );
  }
  if (!entry || !needs) return null;

  async function check() {
    setChecking(true);
    try {
      const found = await checkHarness(sessionId, entry!.id, state.machine?.projectId);
      await client.invalidateQueries({ queryKey: ["harnesses"] });
      if (found?.checkError) showToast(startProblem(found, text), { tone: "error" });
      else if (found && !harnessNeeds(found)) showToast(text(`${name} is ready.`, `${name} 已就绪。`));
      else if (found?.error === "unreachable") showToast(found.detail || text("The machine does not answer.", "该机器没有响应。"), { tone: "warn" });
      else if (found && !found.installed) showToast(text("It was not found yet.", "还没有找到它。"), { tone: "warn" });
      else showToast(text(`${name} is still not signed in.`, `${name} 仍未登录。`), { tone: "warn" });
    } catch (e) {
      showToast(text(`Could not ask ${name}: `, `无法询问 ${name}：`) + String(e), { tone: "error" });
    } finally {
      setChecking(false);
    }
  }

  const where = state.machine?.name ?? entry.setup?.machine ?? "";
  if (needs === "this_computer_only") {
    return (
      <section className={styles.card} role="status" data-harness-needs={needs}>
        <span className={styles.words}>
          {text(`${name} runs on this computer only, and this chat's project is on ${where}. Choose another harness.`,
            `${name} 只能在这台电脑上运行，而这个对话的项目在 ${where} 上。请选择其他 Harness。`)}
        </span>
      </section>
    );
  }
  if (needs === "unreachable" || needs === "setup") {
    return (
      <section className={styles.card} role="status" data-harness-needs={needs}>
        <span className={styles.words}>
          {needs === "unreachable"
            ? text(`${where} does not answer, so ${name} cannot run there now.`, `${where} 没有响应，${name} 现在无法在那里运行。`)
            : entry.installed
              ? where ? text(`${name} is not signed in on ${where}.`, `${name} 在 ${where} 上没有登录。`) : text(`${name} is not signed in.`, `${name} 未登录。`)
              : where ? text(`${name} is not installed on ${where}.`, `${where} 上没有安装 ${name}。`)
                : text(`${name} is not installed on this computer.`, `这台电脑上没有安装 ${name}。`)}
        </span>
        {needs === "setup" ? (
          <Button variant="elevated" size="xs" onClick={() => openHarnessSetup(chatKey, entry.id)}>
            {text("Show Commands", "查看命令")}
          </Button>
        ) : (
          <Button variant="elevated" size="xs" disabled={checking} onClick={() => void check()}>
            {checking ? text("Checking…", "正在检查…") : text("Check Again", "重新检查")}
          </Button>
        )}
      </section>
    );
  }
  if (needs === "variables") {
    const names = entry.missingEnv!.join(", ");
    return (
      <section className={styles.card} role="status" data-harness-needs="variables">
        <span className={styles.words}>
          {text(`${name} has no value for ${names} on this computer.`, `这台电脑上没有 ${name} 的环境变量 ${names} 的值。`)}
        </span>
        <Button variant="elevated" size="xs" onClick={() => navigate(editAddress(entry.id))}>
          {text("Edit Agent", "编辑 Agent")}
        </Button>
      </section>
    );
  }
  if (needs === "command" || needs === "start") {
    return (
      <section className={styles.card} role="status" data-harness-needs={needs}>
        <span className={styles.words}>
          {needs === "start" ? startProblem(entry, text) : where ? text(`The command of ${name} was not found on ${where}.`, `${where} 上找不到 ${name} 的命令。`)
            : text(`The command of ${name} was not found on this computer.`, `这台电脑上找不到 ${name} 的命令。`)}
        </span>
        {isAddedAgent(entry.id) ? (
          <Button variant="ghost" size="xs" onClick={() => navigate(editAddress(entry.id))}>
            {text("Edit Agent", "编辑 Agent")}
          </Button>
        ) : null}
        <Button variant="elevated" size="xs" disabled={checking} onClick={() => void check()}>
          {checking ? text("Checking…", "正在检查…") : text("Check Again", "重新检查")}
        </Button>
      </section>
    );
  }
  const command = entry.signIn?.command;
  const then = entry.signIn?.then;
  return (
    <section className={styles.card} role="status" data-harness-needs="sign-in">
      <span className={styles.words}>
        {entry.setup && where ? text(`${name} is not signed in on ${where}. `, `${name} 在 ${where} 上没有登录。`)
          : text(`${name} is not signed in. `, `${name} 未登录。`)}
        {command ? (
          <>
            {text("Run ", "请在终端运行 ")}
            <code className={styles.command}>{command}</code>
            {then ? <>{text(" in a terminal and enter ", "，然后输入 ")}<code className={styles.command}>{then}</code></>
              : text(" in a terminal", "")}
            {entry.setup?.connect ? <>{text(", after ", "。先用 ")}<code className={styles.command}>{entry.setup.connect}</code>{text(" opens one there", " 打开那里的终端")}</> : null}
            {text(".", "。")}
          </>
        ) : text("Sign in with its own command, from its documentation.", "请按它的文档，用它自己的命令登录。")}
      </span>
      {command ? <CopyButton value={command} label={text("Copy command", "复制命令")} /> : null}
      {command && desktopBridge()?.terminal ? (
        <Button variant="ghost" size="xs" onClick={() => useCenterTabs.getState().openBuiltinTab("terminal")}>
          {text("Open Terminal", "打开终端")}
        </Button>
      ) : null}
      <Button variant="elevated" size="xs" disabled={checking} onClick={() => void check()}>
        {checking ? text("Checking…", "正在检查…") : text("Check Again", "重新检查")}
      </Button>
    </section>
  );
}
