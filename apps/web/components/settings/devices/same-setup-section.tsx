"use client";

/**
 * Devices → Same setup: each paired computer with the switch that keeps its
 * setup the same as here, how the last run ended, and what can be done about
 * it. Turning it on, and everything that needs a choice, opens the list of
 * differences (same-setup-dialog.tsx). Below them the last runs with Undo,
 * and the conversations that are moving or could not be moved.
 *
 * Without a paired computer there is nothing here: Add device above it is
 * where one is paired.
 */
import { useEffect, useState } from "react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { confirmAction } from "@/components/ui/confirm-dialog";
import { Switch } from "@/components/ui/switch";
import { MoveProgress, MoveOutcome } from "@/components/own-computers/move-progress";
import { isRemoteOpenProgram, useMachines } from "@/lib/machines/store";
import { formatRelativeTime } from "@/lib/format-utils/format";
import { showToast } from "@/lib/format-utils/toast";
import { useTranslation } from "@/lib/i18n";
import {
  cancelMove, failureWords, keepSameSetup, loadOwnComputers, moveAgain, sameSetup, standingWords, undoSetupRun, useOwnComputers,
  type Move, type OwnComputer, type SetupRun,
} from "@/lib/own-computers/own-computers";
import { SettingsRow, SettingsSection } from "../settings-ui";
import { SameSetupDialog } from "./same-setup-dialog";

const SHOWN_RUNS = 5;

export function SameSetupSection() {
  const { text, locale } = useTranslation();
  const state = useOwnComputers((s) => s.state);
  const failure = useOwnComputers((s) => s.failure);
  const [review, setReview] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const ago = (at: number) => formatRelativeTime(at, locale === "zh" ? "zh" : "en");

  // Read again when a computer is paired, removed or switched off above.
  const paired = useMachines((s) => s.items.filter(isRemoteOpenProgram).map((machine) => `${machine.id} ${machine.enabled} ${machine.mine}`).join("\n"));
  useEffect(() => { void loadOwnComputers(); }, [paired]);

  const computers = state?.computers ?? [];
  const notAsked = state?.not_asked ?? [];
  const runs = (state?.runs ?? []).slice(0, SHOWN_RUNS);
  const moves = (state?.moves ?? []).filter((move) => ["running", "failed", "interrupted"].includes(move.state));
  const reviewed = computers.find((computer) => computer.id === review);

  async function act(id: string, name: string, work: () => Promise<string | void>) {
    setBusy(id);
    try {
      const said = await work();
      if (said) showToast(said);
    } catch (error) {
      showToast(failureWords(error, name, text), { tone: "error" });
    } finally {
      setBusy(null);
      await loadOwnComputers();
    }
  }

  const syncNow = (computer: OwnComputer) => act(computer.id, computer.name, async () => {
    const done = await sameSetup(computer.id);
    const changed = (done.sent ?? 0) + (done.fetched ?? 0);
    if (done.waiting?.length || done.removals) setReview(computer.id);
    return changed && done.worked_at === done.at
      ? text(`${changed} ${changed === 1 ? "item" : "items"} updated`, `已更新 ${changed} 项`)
      : text("Nothing had to change", "没有需要更新的内容");
  });

  async function undo(run: SetupRun) {
    const ok = await confirmAction({
      title: text("Undo this change of the setup?", "撤销这次配置改动？"),
      description: run.from_there
        ? text("What it replaced on this computer is put back. The other computer takes that over at its next run.",
          "会恢复它在这台电脑上替换的内容。另一台电脑会在下一次同步时跟随这一改动。")
        : text(`What it replaced on this computer and on ${run.name} is put back. Those items then stay different until you share them again.`,
          `会恢复它在这台电脑和 ${run.name} 上替换的内容。之后这些项目保持不同，直到你重新共享。`),
      confirmLabel: text("Undo", "撤销"),
    });
    if (!ok) return;
    await act(run.id, run.name, async () => {
      const back = await undoSetupRun(run.id);
      return back.kept.length
        ? text(`${back.undone} put back. ${back.kept.length} changed since and stay.`, `已恢复 ${back.undone} 项。${back.kept.length} 项之后有改动，保持不变。`)
        : text(`${back.undone} put back`, `已恢复 ${back.undone} 项`);
    });
  }

  if (!computers.length && !notAsked.length && !runs.length && !moves.length) return failure && state === null ? (
    <SettingsSection title={text("Same setup on your computers", "所有电脑使用相同配置")}>
      <div className="flex flex-wrap items-center justify-between gap-3 py-4">
        <p role="alert" className="min-w-0 flex-1 text-fs-base text-destructive">{failure}</p>
        <Button variant="elevated" onClick={() => void loadOwnComputers()}>{text("Try again", "重试")}</Button>
      </div>
    </SettingsSection>
  ) : null;

  return (
    <>
      <SettingsSection
        title={text("Same setup on your computers", "所有电脑使用相同配置")}
        description={text(
          "Settings, skills, commands, MCP servers, instructions and your own model services. You see what would change before the first time; after that, a change on one goes to the other while both are on.",
          "设置、技能、命令、MCP 服务器、指令和你添加的模型服务。第一次同步前会先显示将要改动的内容；之后两台电脑都开着时，一台上的改动会同步到另一台。",
        )}
      >
        {notAsked.map((computer) => (
          <SettingsRow key={computer.id} label={computer.name} description={text(
            "Is it yours? Answer the question above first. If nothing is asked there, pair the two again.",
            "它是你的吗？请先回答上方的问题。如果上方没有提问，请重新配对这两台电脑。",
          )} />
        ))}
        {computers.map((computer) => (
          <SettingsRow
            key={computer.id}
            label={computer.name}
            description={computer.enabled ? standingWords(computer, ago, text) : text("Switched off above", "已在上方关闭")}
          >
            {computer.waiting ? <Badge variant="warning" dot>{text("Choose", "待选择")}</Badge> : null}
            {computer.on || computer.last ? (
              <Button variant="ghost" disabled={busy !== null || !computer.enabled} onClick={() => setReview(computer.id)}>
                {text("Review", "查看")}
              </Button>
            ) : null}
            {computer.on ? (
              <Button variant="elevated" disabled={busy !== null || !computer.enabled} onClick={() => void syncNow(computer)}>
                {busy === computer.id ? text("Comparing…", "正在比较…") : text("Sync now", "立即同步")}
              </Button>
            ) : null}
            <Switch
              checked={computer.on}
              disabled={busy !== null || !computer.enabled}
              aria-label={text(`Same setup on ${computer.name}`, `${computer.name} 使用相同配置`)}
              onCheckedChange={(on) => {
                if (on) setReview(computer.id);
                else void act(computer.id, computer.name, async () => {
                  await keepSameSetup(computer.id, false);
                  return text("Off. What was shared stays on both computers.", "已关闭。已共享的内容保留在两台电脑上。");
                });
              }}
            />
          </SettingsRow>
        ))}
        {runs.map((run) => (
          <SettingsRow key={run.id} label={runTitle(run, text)} description={`${ago(run.at)} · ${runItems(run, locale)}`}>
            {run.undone
              ? <Badge variant="secondary">{text("Undone", "已撤销")}</Badge>
              : <Button variant="ghost" disabled={busy !== null} onClick={() => void undo(run)}>{text("Undo", "撤销")}</Button>}
          </SettingsRow>
        ))}
      </SettingsSection>

      {moves.length ? (
        <SettingsSection title={text("Conversations on their way", "正在移动的会话")}>
          {moves.map((move) => (
            <SettingsRow key={move.id} stacked label={move.title || text("Conversation", "会话")} action={<MoveButtons move={move} busy={busy !== null} act={act} />}>
              {move.state === "running" ? <MoveProgress move={move} /> : <MoveOutcome move={move} />}
            </SettingsRow>
          ))}
        </SettingsSection>
      ) : null}

      {reviewed ? <SameSetupDialog computer={reviewed} onClose={() => { setReview(null); void loadOwnComputers(); }} /> : null}
    </>
  );
}

function runTitle(run: SetupRun, text: (en: string, zh: string) => string): string {
  if (run.from_there) return text(`Changed here by ${run.name}: ${run.fetched}`, `由 ${run.name} 更新：${run.fetched} 项`);
  return text(`${run.name}: ${run.sent} sent, ${run.fetched} received`, `${run.name}：发送 ${run.sent} 项，接收 ${run.fetched} 项`);
}

function runItems(run: SetupRun, locale: string): string {
  const names = run.items.slice(0, 4).map((item) => (locale === "zh" && item.label_zh) || item.label);
  return names.join(", ") + (run.items.length > names.length ? " …" : "");
}

function MoveButtons({ move, busy, act }: {
  move: Move; busy: boolean; act: (id: string, name: string, work: () => Promise<string | void>) => Promise<void>;
}) {
  const { text } = useTranslation();
  return (
    <>
      <Button variant="ghost" disabled={busy || Boolean(move.new_session_id)} onClick={() => void act(move.id, move.name, async () => { await cancelMove(move.id); })}>
        {text("Cancel", "取消")}
      </Button>
      {move.state === "running" ? null : (
        <Button variant="elevated" disabled={busy} onClick={() => void act(move.id, move.name, async () => { await moveAgain(move.id); })}>
          {text("Try again", "重试")}
        </Button>
      )}
    </>
  );
}
