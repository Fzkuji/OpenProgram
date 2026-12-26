"use client";

/**
 * "Continue on another computer": where the conversation goes, what goes
 * along, where its project will be, and what stays, before anything is
 * done; then how far it is, and the way to open it there. A conversation
 * of a paired computer is fetched to this one with the same dialog.
 *
 * Mounted once for the app (`AppNotices`); `askToContinue` opens it. Closing
 * it while the conversation is on its way stops nothing: Devices shows it,
 * and a notice says how it ended.
 */
import { useEffect, useState } from "react";

import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { DelayedLoading } from "@/components/ui/delayed-skeleton";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { RadioGroup, RadioGroupItem } from "@/components/ui/radio-group";
import { SimpleSelect } from "@/components/ui/select";
import { formatBytes } from "@/lib/files/archive";
import { showToast } from "@/lib/format-utils/toast";
import { useTranslation } from "@/lib/i18n";
import {
  cancelMove, failureWords, isOver, loadOwnComputers, moveAgain, moveOf, planMove, said, startMove, useOwnComputers,
  type Move, type MovePlan, type ProjectChoice, type Text,
} from "@/lib/own-computers/own-computers";
import { useSessionStore } from "@/lib/session-store";
import { navigate } from "@/lib/nav/navigate";
import { openSession } from "@/lib/tabs/navigation/open-session";
import { MoveOutcome, MoveProgress } from "./move-progress";

export function ContinueElsewhere() {
  const asked = useOwnComputers((s) => s.asked);
  const followed = useOwnComputers((s) => s.followed);
  return (
    <>
      {followed.map((id) => <MoveNotice key={id} id={id} />)}
      {asked ? (
        <ContinueDialog key={asked.sessionId} sessionId={asked.sessionId} machineId={asked.machineId}
          onClose={(onItsWay) => useOwnComputers.setState((s) => ({
            asked: null, followed: onItsWay && !s.followed.includes(onItsWay) ? [...s.followed, onItsWay] : s.followed,
          }))} />
      ) : null}
    </>
  );
}

/** Says once how a move ended whose dialog was closed. */
function MoveNotice({ id }: { id: string }) {
  const { text } = useTranslation();
  const move = useOwnComputers((s) => moveOf(s.state, id));
  const shown = useOwnComputers((s) => Boolean(s.asked && move && s.asked.sessionId === move.session_id));
  const over = move ? isOver(move) : false;
  useEffect(() => {
    if (!move || !over) return;
    useOwnComputers.setState((s) => ({ followed: s.followed.filter((each) => each !== id) }));
    if (shown || move.state === "cancelled") return;
    const title = move.title || text("The conversation", "对话");
    if (move.state === "done" && move.new_session_id) {
      const to = move.new_session_id;
      showToast(move.way === "there" ? text(`${title} is on ${move.name}`, `${title} 已在 ${move.name} 上`) : text(`${title} is on this computer`, `${title} 已在这台电脑上`),
        { duration: 10_000, action: { label: text("Open it", "打开"), run: () => openSession(to) } });
    } else {
      showToast(text(`${title} was not moved. ${said(move, text)}`, `${title} 未移动。${said(move, text)}`),
        { tone: "error", duration: 10_000, action: { label: text("Show", "查看"), run: () => navigate("/settings/machines") } });
    }
    // The end of this one move is said once, whatever else changes.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [id, over]);
  return null;
}

function choiceWords(choice: ProjectChoice, plan: MovePlan, text: Text): { label: string; about: string } {
  const where = plan.way === "there" ? plan.name : text("this computer", "这台电脑");
  if (choice.how === "forward") {
    return {
      label: text(`Into the project ${choice.name}`, `放入项目 ${choice.name}`),
      about: text(`${choice.path} on ${where} has no changes of its own and is brought up to date.`, `${where} 上的 ${choice.path} 没有自己的改动，将更新到最新状态。`),
    };
  }
  if (choice.how === "worktree") {
    return {
      label: text(`Beside the project ${choice.name}, in a worktree`, `放在项目 ${choice.name} 旁的 worktree 中`),
      about: choice.changes
        ? text(`The project there has ${choice.changes} uncommitted ${choice.changes === 1 ? "change" : "changes"}, which stay untouched.`, `那里的项目有 ${choice.changes} 处未提交的改动，不会受影响。`)
        : text("On a branch of its own. The files of the project there stay as they are.", "使用单独的分支。那里的项目文件保持不变。"),
    };
  }
  if (choice.how === "new") {
    return { label: text("In a new folder", "放入新文件夹"), about: text(`The project is made on ${where}, with its history.`, `在 ${where} 上创建该项目，包含其历史。`) };
  }
  return { label: text("Only the conversation", "仅移动对话"), about: text("The project's files stay where they are.", "项目文件留在原处。") };
}

function ContinueDialog({ sessionId, machineId, onClose }: { sessionId: string; machineId?: string; onClose: (onItsWay?: string) => void }) {
  const { text, locale } = useTranslation();
  const state = useOwnComputers((s) => s.state);
  const stateFailure = useOwnComputers((s) => s.failure);
  // A conversation that is listed from a paired computer comes from there.
  const from = useSessionStore((s) => (s.conversations[sessionId] as { machine_id?: string } | undefined)?.machine_id);
  const computers = (state?.computers ?? []).filter((computer) => computer.enabled || computer.id === (machineId ?? from));
  const fixed = machineId ?? from;
  const [picked, setPicked] = useState<string | null>(null);
  const target = fixed ?? picked ?? computers[0]?.id ?? "";
  const way = fixed ? "here" as const : "there" as const;
  const name = computers.find((computer) => computer.id === target)?.name ?? text("the other computer", "另一台电脑");
  const [plan, setPlan] = useState<MovePlan | null>(null);
  const [how, setHow] = useState<ProjectChoice["how"]>("none");
  const [path, setPath] = useState("");
  const [failure, setFailure] = useState("");
  const [round, setRound] = useState(0);
  const [ignored, setIgnored] = useState<string[]>([]);
  const [startedId, setMoveId] = useState<string | undefined>();
  // Also one that is on its way already, from another window or the terminal.
  const moveId = startedId ?? state?.moves.find((each) => each.session_id === sessionId && each.state === "running")?.id;
  const [started, setStarted] = useState<Move | null>(null);
  const [busy, setBusy] = useState(false);
  const move = moveOf(state, moveId) ?? started ?? undefined;

  useEffect(() => { void loadOwnComputers(); }, []);

  const question = state && target && !moveId ? [sessionId, target, way, round].join("\n") : null;
  const [asked, setAsked] = useState(question);
  if (asked !== question) {
    setAsked(question);
    if (question !== null) {
      setPlan(null);
      setIgnored([]);
      setFailure("");
    }
  }
  useEffect(() => {
    if (question === null) return;
    let current = true;
    planMove(sessionId, target, way)
      .then((answer) => {
        if (!current) return;
        setPlan(answer);
        setHow(answer.choices[0]?.how ?? "none");
        setPath(answer.choices.find((choice) => choice.how === "new")?.path ?? "");
      })
      .catch((error: unknown) => { if (current) setFailure(failureWords(error)); });
    return () => { current = false; };
    // Asked again for another computer or by Try again, not when a name or the language changes.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [question]);

  async function run(work: () => Promise<Move>): Promise<boolean> {
    setBusy(true);
    setFailure("");
    try {
      const next = await work();
      setStarted(next);
      setMoveId(next.id);
      await loadOwnComputers();
      return true;
    } catch (error) {
      setFailure(failureWords(error));
      void loadOwnComputers();
      return false;
    } finally {
      setBusy(false);
    }
  }

  async function chooseAgain(id: string) {
    // It may be there already, which only the other computer knows: then there is nothing to choose any more.
    if (await run(() => cancelMove(id))) {
      setMoveId(undefined);
      setStarted(null);
    }
  }

  function go() {
    const choice = plan?.choices.find((each) => each.how === how) ?? null;
    void run(() => startMove(sessionId, target, way, choice && {
      ...choice, ...(choice.how === "new" ? { path: path.trim() } : {}), ...(choice.how !== "none" && ignored.length ? { ignored } : {}),
    }));
  }

  const title = way === "there" ? text("Continue on another computer", "在另一台电脑上继续") : text("Continue on this computer", "在这台电脑上继续");
  const nobody = state && !computers.length && !move;
  const unanswered = state?.not_asked?.map((computer) => computer.name).join(", ");
  const over = move && isOver(move);
  const close = () => onClose(move && !over ? move.id : undefined);
  const uncommitted = (plan?.project.changed ?? 0) + (plan?.project.untracked ?? 0);
  const size = plan?.project.bytes ? ` (${formatBytes(plan.project.bytes)})` : "";

  return (
    <Dialog open onOpenChange={(open) => { if (!open) close(); }}>
      <DialogContent className="flex max-h-[86vh] flex-col overflow-hidden sm:max-w-[560px]">
        <DialogHeader>
          <DialogTitle>{title}</DialogTitle>
          <DialogDescription>
            {way === "there"
              ? text("The conversation moves with its history and attachments. The copy here is archived.", "对话连同历史和附件一起移动。这里的副本会被归档。")
              : text(`The conversation comes from ${name} with its history and attachments. The copy there is archived.`, `对话连同历史和附件从 ${name} 移过来。那里的副本会被归档。`)}
          </DialogDescription>
        </DialogHeader>

        <div className="flex min-h-0 flex-1 flex-col gap-4 overflow-y-auto px-1 py-1">
          {nobody ? (
            <p className="text-fs-base text-text-muted">
              {unanswered
                ? text(
                  `Is ${unanswered} yours? Answer that in Settings > Devices first. If nothing is asked there, pair the two again.`,
                  `${unanswered} 是你的吗？请先在“设置 > 设备”中回答。如果那里没有提问，请重新配对这两台电脑。`,
                )
                : text("No other computer of yours is paired with this one yet. Pair it in Devices; both need OpenProgram.", "你的其他电脑还没有与这台配对。请在“设备”中配对；两台电脑都需要安装 OpenProgram。")}
            </p>
          ) : null}
          {!state && stateFailure ? <p role="alert" className="text-fs-base text-destructive">{stateFailure}</p> : null}
          {!fixed && !move && computers.length > 1 ? (
            <div className="flex flex-col gap-2">
              <Label>{text("Computer", "电脑")}</Label>
              <SimpleSelect className="w-full" label={text("Computer", "电脑")} value={target} onValueChange={setPicked} disabled={busy}
                options={computers.map((computer) => ({ value: computer.id, label: computer.name }))} />
            </div>
          ) : null}

          {move ? (move.state === "running" ? <MoveProgress move={move} /> : <MoveOutcome move={move} />) : null}
          {!move && target && !plan && !failure && !(state === null && stateFailure) ? <DelayedLoading delayMs={180} rows={3} /> : null}

          {!move && plan?.refused ? <p role="alert" className="text-fs-base text-text-primary">{said(plan.refused, text)}</p> : null}
          {!move && plan && !plan.refused ? (
            <>
              {plan.choices.length > 1 ? (
                <div className="flex flex-col gap-2">
                  <Label id="continue-project">
                    {text(`Project ${plan.project.project ?? ""}`, `项目 ${plan.project.project ?? ""}`)}
                    {plan.project.branch ? ` · ${plan.project.branch}` : ""}
                    {uncommitted ? text(` · ${uncommitted} uncommitted ${uncommitted === 1 ? "file goes" : "files go"} along${size}`, ` · ${uncommitted} 个未提交的文件一起移动${size}`) : ""}
                    {plan.project.kind === "plain" ? text(` · ${plan.project.files ?? 0} files${size}`, ` · ${plan.project.files ?? 0} 个文件${size}`) : ""}
                  </Label>
                  <RadioGroup aria-labelledby="continue-project" value={how} onValueChange={(value) => setHow(value as ProjectChoice["how"])} disabled={busy}>
                    {plan.choices.map((choice) => {
                      const words = choiceWords(choice, plan, text);
                      return (
                        <label key={choice.how} className="flex items-start gap-3 py-1">
                          <RadioGroupItem value={choice.how} className="mt-1" />
                          <span className="flex min-w-0 flex-1 flex-col">
                            <span className="text-fs-base text-text-primary">{words.label}</span>
                            <span className="text-fs-sm text-text-muted [overflow-wrap:anywhere]">{words.about}</span>
                          </span>
                        </label>
                      );
                    })}
                  </RadioGroup>
                  {how === "new" ? (
                    <Input type="text" className="font-mono" spellCheck={false} value={path} disabled={busy}
                      aria-label={text("New folder", "新文件夹")} onChange={(event) => setPath(event.target.value)} />
                  ) : null}
                </div>
              ) : null}
              {how !== "none" && plan.ignored_files?.length ? (
                <fieldset className="flex flex-col gap-1" disabled={busy}>
                  <legend className="pb-1 text-fs-base text-text-primary">{text("Take along files that Git ignores", "同时移动 Git 忽略的文件")}</legend>
                  <span className="text-fs-sm text-text-muted">{text("They may hold keys. A file of that name that is there already stays.", "其中可能含有密钥。目标位置已有的同名文件会保留。")}</span>
                  <div className="flex max-h-32 flex-col gap-2 overflow-y-auto py-1">
                    {plan.ignored_files.map((file) => (
                      <label key={file.path} className="flex items-center gap-2 text-fs-base text-text-primary">
                        <Checkbox checked={ignored.includes(file.path)} disabled={busy}
                          onCheckedChange={(on) => setIgnored((now) => (on === true ? [...now, file.path] : now.filter((each) => each !== file.path)))} />
                        <span className="min-w-0 font-mono [overflow-wrap:anywhere]">{file.path}</span>
                        <span className="text-fs-sm text-text-muted">{formatBytes(file.size)}</span>
                      </label>
                    ))}
                  </div>
                </fieldset>
              ) : null}
              {plan.notes.length ? (
                <ul className="flex list-disc flex-col gap-1 pl-5 text-fs-sm text-text-muted" aria-label={text("What stays or is different", "不会移动或有所不同的内容")}>
                  {plan.notes.map((note) => <li key={note.code} className="[overflow-wrap:anywhere]">{locale === "zh" ? note.text_zh : note.text}</li>)}
                </ul>
              ) : null}
            </>
          ) : null}
          {failure ? <p role="alert" className="text-fs-base text-destructive">{failure}</p> : null}
        </div>

        <DialogFooter>
          {move && !over ? (
            <>
              <Button variant="ghost" disabled={busy || Boolean(move.new_session_id)} onClick={() => void run(() => cancelMove(move.id))}>{text("Cancel the move", "取消移动")}</Button>
              <Button variant="elevated" onClick={close}>{text("Close", "关闭")}</Button>
            </>
          ) : move ? (
            <>
              <Button variant="ghost" onClick={close}>{text("Close", "关闭")}</Button>
              {move.state === "done" && move.new_session_id ? (
                <Button onClick={() => { onClose(); openSession(move.new_session_id as string); }}>{text("Open it", "打开")}</Button>
              ) : null}
              {move.state === "failed" || move.state === "interrupted" ? (
                <>
                  {move.new_session_id ? null : (
                    <Button variant="ghost" disabled={busy} onClick={() => void chooseAgain(move.id)}>
                      {text("Choose again", "重新选择")}
                    </Button>
                  )}
                  <Button disabled={busy} onClick={() => void run(() => moveAgain(move.id))}>{text("Try again", "重试")}</Button>
                </>
              ) : null}
            </>
          ) : (
            <>
              <Button variant="ghost" onClick={close}>{text("Cancel", "取消")}</Button>
              {nobody ? (
                <Button onClick={() => { onClose(); navigate("/settings/machines"); }}>{text("Open Devices", "打开“设备”")}</Button>
              ) : !state && stateFailure ? (
                <Button onClick={() => void loadOwnComputers()}>{text("Try again", "重试")}</Button>
              ) : failure && !plan ? (
                <Button onClick={() => setRound((n) => n + 1)}>{text("Try again", "重试")}</Button>
              ) : (
                <Button disabled={busy || !plan || Boolean(plan.refused) || (how === "new" && !path.trim())} onClick={go}>
                  {way === "there" ? text(`Continue on ${name}`, `在 ${name} 上继续`) : text("Continue here", "在这台电脑上继续")}
                </Button>
              )}
            </>
          )}
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
