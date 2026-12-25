"use client";

/**
 * Share by a link: what is in the copy, who can open it, for how long, and a
 * password; then the address (lib/share/shared-links.ts). Opened by a
 * conversation's menus, a reply's actions, an HTML file's preview, the command
 * palette and `/share`. Nothing is made before Create link.
 */
import { useEffect, useId, useRef, useState } from "react";

import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Field, FieldContent, FieldDescription, FieldLabel, FieldTitle } from "@/components/ui/field";
import { SimpleSelect } from "@/components/ui/select";
import { Spinner } from "@/components/ui/spinner";
import { Switch } from "@/components/ui/switch";
import { showToast } from "@/lib/format-utils/toast";
import { useTranslation } from "@/lib/i18n";
import { navigate } from "@/lib/nav/navigate";
import { HttpError } from "@/lib/net/fetch-client";
import { refreshSettings, useSettingsData, useSettingsFailure } from "@/lib/prefs/settings-cache";
import { useSessionStore } from "@/lib/session-store";
import {
  closeShareDialog, endShare, makeShare, ONLY_WHILE_ON, shareProblem, SHARES_URL, useShareDialog,
  type ShareReply, type SharesReply, type ShareTarget,
} from "@/lib/share/shared-links";
import { hoursOf, ShareAccess, type Access } from "./share-access";
import { ShareLink } from "./share-link";

const PARTS = ["files", "tools", "thinking"] as const;

export function ShareDialog() {
  const target = useShareDialog((s) => s.target);
  return target ? <Open key={JSON.stringify(target)} target={target} /> : null;
}

function Open({ target }: { target: ShareTarget }) {
  const { text } = useTranslation();
  const id = useId();
  const listing = useSettingsData<SharesReply>(SHARES_URL);
  const failure = useSettingsFailure(SHARES_URL);
  const reach = listing?.reach;
  const [upTo, setUpTo] = useState(target.kind === "conversation" ? target.messageId ?? "" : "");
  const [parts, setParts] = useState({ files: false, tools: false, thinking: false });
  const [folder, setFolder] = useState(false);
  const [access, setAccess] = useState<Access>({ ways: ["lan"], lasting: "24", password: "" });
  const [touched, setTouched] = useState(false);
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState("");
  const [made, setMade] = useState<ShareReply | null>(null);
  // The networks of this moment, not of the last look.
  useEffect(() => { void refreshSettings(SHARES_URL); }, []);
  // Closed while the copy is being made means no link: the Worker finishes it, and it is ended at once.
  const open = useRef(true);
  useEffect(() => { open.current = true; return () => { open.current = false; }; }, []);
  // Without a local network the tailnet is the one way there is, until the person chooses.
  const ways = !touched && reach && !reach.lan && reach.tailnet ? (["tailnet"] as const) : access.ways;
  const nowhere = !!reach && !reach.lan && !reach.tailnet;
  const conversation = useSessionStore((s) => (target.kind === "conversation" ? s.conversations[target.sessionId] : undefined));
  // What the Worker would refuse is said before anything is chosen.
  const refused = conversation?.machine_id ? "no_conversation" : conversation?.private ? "private" : "";
  const others = listing?.shares.filter((share) => (target.kind === "conversation"
    ? share.kind === "conversation" && share.session_id === target.sessionId : share.kind === "page" && share.path === target.path)).length ?? 0;

  async function create() {
    setBusy(true);
    setProblem("");
    const common = { ways: [...ways], hours: hoursOf(access.lasting), password: access.password };
    try {
      const reply = await makeShare(target.kind === "conversation"
        ? { kind: "conversation", session_id: target.sessionId, head_id: upTo, ...parts, language: text("en", "zh"), ...common }
        : { kind: "page", path: target.path, ...(target.sessionId ? { session_id: target.sessionId } : {}), ...(target.projectId ? { project_id: target.projectId } : {}), folder, ...common });
      if (open.current) setMade(reply);
      else await endShare(reply.share.id).catch(() => showToast(text("The link was made after all. End it under Settings › Shared links.", "链接仍已生成，请在“设置 › 分享链接”中结束它。"), { tone: "error" }));
    } catch (error) {
      setProblem(shareProblem(error, text));
    }
    setBusy(false);
  }

  async function end(share: string) {
    setBusy(true);
    try {
      await endShare(share);
      showToast(text("The link has ended", "链接已结束"));
      closeShareDialog();
    } catch (error) {
      setProblem(shareProblem(error, text));
      setBusy(false);
    }
  }

  const words = {
    files: [text("Files", "文件"), text("Files and pictures the messages name.", "消息中提到的文件和图片。")],
    tools: [text("Tool calls", "工具调用"), text("What the tools were asked and what they answered.", "工具的参数和返回结果。")],
    thinking: [text("Thinking", "思考过程"), text("What the model wrote before its answers.", "模型在回答之前写下的内容。")],
  };
  const title = target.kind === "conversation" ? text("Share this conversation", "分享这个会话") : text("Share this page", "分享这个页面");
  const manage = () => { closeShareDialog(); navigate("/settings/shares"); };

  return (
    <Dialog open onOpenChange={(open) => { if (!open) closeShareDialog(); }}>
      <DialogContent className="max-h-[calc(100dvh-2rem)] overflow-y-auto sm:max-w-md" data-share-dialog={target.kind}>
        <DialogHeader>
          <DialogTitle>{made ? text("The link is ready", "链接已生成") : title}</DialogTitle>
          <DialogDescription>
            {made ? text("Everyone who has it sees the copy and can change nothing.", "拿到链接的人只能查看副本，不能更改任何内容。")
              : target.kind === "conversation"
                ? text("A link opens a copy of it as it is now. Later messages are not in it until you update it.", "链接打开的是当前内容的副本。之后的消息不会出现在其中，除非你更新副本。")
                : text("A link opens a copy of the page and the files it names, and runs it in the visitor's browser.", "链接打开页面及其引用文件的副本，并在访问者的浏览器中运行。")}
          </DialogDescription>
        </DialogHeader>
        {made ? <ShareLink share={made.share} reach={made.reach} /> : (
          <form id={`${id}-form`} className="grid gap-4" onSubmit={(event) => { event.preventDefault(); if (!busy) void create(); }}>
            {target.kind === "conversation" ? (
              <>
                {target.messageId ? (
                  <Field orientation="horizontal">
                    <FieldTitle className="flex-1">{text("Messages", "消息")}</FieldTitle>
                    <SimpleSelect
                      className="w-[180px]"
                      value={upTo ? "part" : "all"}
                      onValueChange={(value) => setUpTo(value === "part" ? target.messageId! : "")}
                      aria-label={text("Messages", "消息")}
                      options={[{ value: "part", label: text("Up to this reply", "到这条回复为止") }, { value: "all", label: text("All of them", "全部") }]}
                    />
                  </Field>
                ) : null}
                <div role="group" aria-labelledby={`${id}-parts`} className="grid gap-2.5">
                  <FieldTitle id={`${id}-parts`}>{text("Besides the messages, include", "除消息外还包含")}</FieldTitle>
                  {PARTS.map((part) => (
                    <Field key={part} orientation="horizontal">
                      <FieldContent className="gap-0.5">
                        <FieldLabel htmlFor={`${id}-${part}`}>{words[part][0]}</FieldLabel>
                        <FieldDescription>{words[part][1]}</FieldDescription>
                      </FieldContent>
                      <Switch id={`${id}-${part}`} checked={parts[part]} onCheckedChange={(on) => setParts((held) => ({ ...held, [part]: on }))} />
                    </Field>
                  ))}
                </div>
              </>
            ) : (
              <Field orientation="horizontal">
                <FieldContent className="gap-0.5">
                  <FieldLabel htmlFor={`${id}-folder`}>{text("Everything in its folder", "包含所在文件夹的全部内容")}</FieldLabel>
                  <FieldDescription>{text("For a page that finds its files while it runs. Hidden files stay out.", "用于运行时才确定要读取哪些文件的页面。不包含隐藏文件。")}</FieldDescription>
                </FieldContent>
                <Switch id={`${id}-folder`} checked={folder} onCheckedChange={setFolder} />
              </Field>
            )}
            <ShareAccess value={{ ...access, ways: [...ways] }} reach={reach} onChange={(next) => { setTouched(true); setAccess(next); }} />
            <p className="text-fs-sm text-text-muted">
              {text(`${ONLY_WHILE_ON.en} Known keys and passwords are removed from the copy.`, `${ONLY_WHILE_ON.zh}已知的密钥和密码会从副本中移除。`)}
            </p>
          </form>
        )}
        {refused || problem || nowhere || (failure && !listing) ? (
          <p role="alert" className="text-fs-base text-destructive">
            {refused ? shareProblem(new HttpError("", 409, refused), text) : problem || (nowhere
              ? text("This computer is on no network a link could be opened from. Connect it, then try again.", "这台电脑没有连接可以打开链接的网络，请连接后重试。")
              : text(`The networks of this computer could not be read: ${failure}`, `无法读取这台电脑的网络：${failure}`))}
          </p>
        ) : null}
        <DialogFooter>
          {made ? (
            <>
              <Button type="button" variant="destructive" disabled={busy} onClick={() => void end(made.share.id)}>{text("End the link", "结束链接")}</Button>
              <Button type="button" variant="elevated" onClick={manage}>{text("All links", "所有链接")}</Button>
              <Button type="button" onClick={closeShareDialog}>{text("Done", "完成")}</Button>
            </>
          ) : (
            <>
              {others ? (
                <Button type="button" variant="ghost" className="sm:mr-auto" onClick={manage}>
                  {text(`Shared already: ${others} ${others === 1 ? "link" : "links"}`, `已有 ${others} 个链接`)}
                </Button>
              ) : null}
              <Button type="button" variant="elevated" onClick={closeShareDialog}>{text("Cancel", "取消")}</Button>
              <Button type="submit" form={`${id}-form`} disabled={busy || nowhere || refused !== "" || !ways.length}>
                {busy ? <Spinner /> : null}
                {busy ? text("Making the copy…", "正在生成副本…") : text("Create link", "生成链接")}
              </Button>
            </>
          )}
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
