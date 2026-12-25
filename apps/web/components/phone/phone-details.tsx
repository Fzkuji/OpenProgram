"use client";

/**
 * A conversation's details on the phone, pushed over it: what the desktop
 * keeps in the right panel (changes, files, activity, resources), the
 * pull requests of the folder's repository, the way it is shown, and what can be done to it (components/chat/pane/
 * session-actions-menu.tsx, the same actions as the chat pane's menu).
 * Each panel opens as a page of its own.
 */

import { useCallback, useEffect, useRef, useState, type ReactNode } from "react";
import { Copy, Link2, Pencil, Pin, PinOff, type LucideIcon } from "lucide-react";
import { Block, BlockTitle, Button, List, ListButton, ListItem, Navbar, Page, Segmented } from "framework7-react";

import { PENDING_PANE, ReviewTabPane } from "@/components/app-core";
import { useSessionActions } from "@/components/chat/pane/session-actions-menu";
import { AgentMark } from "@/components/chat/top-bar/chips/model-mark";
import { shellPart } from "@/components/shell-part";
import { SolarIcon, type SolarIconName } from "@/components/solar-icons";
import { Button as PlainButton } from "@/components/ui/button";
import { displayTitle, type LegacyConv } from "@/components/sidebar/sessions/helpers";
import { addToDraft } from "@/lib/chat/add-to-draft";
import { hostWords, type GitHost } from "@/lib/git/hosts";
import { autoRenameSession } from "@/lib/chat/session-auto-rename";
import { saveAsRoutine } from "@/lib/routines/menu-actions";
import { copyConversation } from "@/lib/chat/copy-conversation";
import { exportConversation } from "@/lib/chat/export-conversation";
import { useCurrentProject } from "@/lib/files/files-shared";
import { useTranslation } from "@/lib/i18n";
import { setSimpleView } from "@/lib/interface-view/save";
import { useSimpleView } from "@/lib/interface-view/store";
import { navigate } from "@/lib/nav/navigate";
import { reportPath, useSessionResearch } from "@/lib/research/session-research";
import { useSessionStore } from "@/lib/session-store";
import { findMachine, machineKeepsFiles, projectFilesReadable, projectFolderHere, projectMachineId, useMachines } from "@/lib/machines/store";
import { agentName } from "@/lib/models/harnesses";
import { onReconnected } from "@/lib/net/ws/change-bus";
import { wsRequest } from "@/lib/net/ws/ws-request";
import { setSessionTranscriptView, type TranscriptView } from "@/lib/prefs/transcript-view";

import { askDelete, askRename } from "./phone-dialogs";
import { openDetails, openSessionWhenReady, type DetailsPage } from "./phone-nav";
import { backTo } from "./phone-router";

// What the details' rows open: read once the home screen has settled.
const PullRequestsView = shellPart(() => import("@/components/chat/top-bar/pull-requests/pull-requests-view").then((m) => m.PullRequestsView), PENDING_PANE);
const FileTree = shellPart(() => import("@/components/files/tree/file-tree").then((m) => m.FileTree), PENDING_PANE);
const FileViewer = shellPart(() => import("@/components/files/file-viewer").then((m) => m.FileViewer), PENDING_PANE);
const PhoneCommands = shellPart(() => import("@/components/project-commands/phone-commands").then((m) => m.PhoneCommands), PENDING_PANE);
const DetailPanel = shellPart(() => import("@/components/right-sidebar/detail-panel").then((m) => m.DetailPanel), PENDING_PANE);
const RunningPanel = shellPart(() => import("@/components/right-sidebar/running/running-panel").then((m) => m.RunningPanel), PENDING_PANE);
const SessionResourcesPanel = shellPart(() => import("@/components/session-resources/session-resources-panel").then((m) => m.SessionResourcesPanel), PENDING_PANE);

/** A row of the details: an icon on a colour of its own, as in Settings. */
function Row({ glyph, tone, label, trail, onClick }: {
  glyph: SolarIconName;
  tone: string;
  label: string;
  trail?: ReactNode;
  onClick: () => void;
}) {
  return (
    <ListItem link="#" title={label} onClick={onClick}>
      <span slot="media" className="phone-row-icon" style={{ background: tone }} aria-hidden="true" data-not-f7>
        <SolarIcon name={glyph} size={16} />
      </span>
      {trail ? <span slot="after">{trail}</span> : null}
    </ListItem>
  );
}

// Framework7's List puts its rows in its <ul> by their component's name.
Row.displayName = "f7-list-item-details";

/** One of the actions under the chat's card: Framework7's tonal button,
 *  its icon over its name. */
function Tile({ icon: Icon, label, onClick }: { icon: LucideIcon; label: string; onClick: () => void }) {
  return (
    <Button tonal large className="phone-details-tile" onClick={onClick}>
      <Icon size={20} aria-hidden="true" />
      <span>{label}</span>
    </Button>
  );
}

interface FolderGit { is_repo: boolean; error?: string; code?: string; root?: string; branch?: string | null; host?: GitHost; changes?: { insertions: number; deletions: number } }

/** The folder's uncommitted lines, for the Changes row, its branch, and the
 *  service of its remote, which names the pull requests; `git` is null outside a repository, undefined until
 *  read. `unread`: no answer came yet, and `again` asks once more. */
function useFolderGit(path: string | undefined, machineId: string | undefined) {
  const folder = path ? `${machineId ?? ""}\u0000${path}` : "";
  const [answer, setAnswer] = useState<{ folder: string; status: FolderGit | null } | null>(null);
  const [reading, setReading] = useState(false);
  const newest = useRef(0);
  const read = useCallback(async () => {
    if (!path) return;
    const mine = ++newest.current;
    const data = await wsRequest<{ path: string; status: FolderGit }>(
      "git_folder_status", { path, include_branches: true, ...(machineId ? { machine_id: machineId } : {}) }, "git_folder_status",
    );
    if (mine !== newest.current) return;
    setReading(false);
    // A git that did not finish says nothing about the folder: what was read before stays.
    const status = data?.status && !(data.status.is_repo && data.status.error && !data.status.code) ? data.status : null;
    setAnswer((before) => (!status && before?.folder === folder && before.status ? before : { folder, status }));
  }, [path, machineId, folder]);
  useEffect(() => {
    void read();
    const again = () => void read();
    window.addEventListener("op:git-changed", again);
    const off = onReconnected(again);
    return () => { newest.current += 1; window.removeEventListener("op:git-changed", again); off(); };
  }, [read]);
  const status = answer && answer.folder === folder ? answer.status : undefined;
  return {
    git: status ? (status.is_repo ? status : null) : undefined,
    unread: status === null, reading, again: () => { setReading(true); void read(); },
  };
}

const PullsTitle = ({ className, children }: { className?: string; children: ReactNode }) => <h2 className={`text-fs-md font-medium ${className ?? ""}`}>{children}</h2>;
const PullsDescription = ({ className, children }: { className?: string; children: ReactNode }) => <p className={`text-text-muted ${className ?? ""}`}>{children}</p>;

/** The git menu's pull request window, as a page. */
function PullsPage({ path, machineId, git, sessionId }: { path: string; machineId?: string; git: FolderGit; sessionId: string }) {
  return (
    <div className="flex min-h-0 flex-col gap-[12px] px-4 pt-[8px] pb-[max(16px,env(safe-area-inset-bottom))] text-fs-base">
      <PullRequestsView
        path={path}
        machineId={machineId}
        root={git.root ?? null}
        branch={git.branch ?? null}
        host={git.host}
        sessionId={sessionId}
        onDraft={(prompt) => { addToDraft(sessionId, prompt); openSessionWhenReady(sessionId); }}
        onChanged={() => window.dispatchEvent(new CustomEvent("op:git-changed", { detail: { root: git.root } }))}
        onOpenSession={openSessionWhenReady}
        Title={PullsTitle}
        Description={PullsDescription}
      />
    </div>
  );
}

export function PhoneDetails({ sessionId, page }: { sessionId: string; page: DetailsPage | null }) {
  const { t, text } = useTranslation();
  const research = useSessionResearch(sessionId);
  // A deleted conversation leaves for the list, not for a new chat.
  const { conv, transcriptView, actions, rename, remove, title: name } = useSessionActions(() => {
    setTimeout(() => window.history.replaceState(null, "", "/chats"), 0);
  }, sessionId);
  const project = useCurrentProject({ sessionId, chatKey: sessionId });
  const filesReadable = useMachines((s) => projectFilesReadable(project, s.items));
  const [previewFile, setPreviewFile] = useState<string | null>(null);
  const [previewLine, setPreviewLine] = useState<number>();
  const activePreviewFile = page === "files" ? previewFile : null;
  const title = (conv && displayTitle(conv as LegacyConv)) || text("New chat", "新对话");
  // Read by the git of this computer, or of the machine that keeps the folder.
  const folderHere = useMachines((s) => projectFolderHere(project, s.items));
  const machineId = projectMachineId(project);
  const gitMachine = useMachines((s) => (!folderHere && machineKeepsFiles(findMachine(s.items, machineId)) ? machineId : undefined));
  const gitReadable = folderHere || !!gitMachine;
  const simple = useSimpleView();
  const { git, unread, reading, again } = useFolderGit((page ? page !== "pulls" : simple) || !gitReadable ? undefined : project?.path, gitMachine);
  const { isGitLab } = hostWords(git?.host);
  const pullsName = isGitLab ? text("Merge requests", "合并请求") : text("Pull requests", "拉取请求");
  const lines = git?.changes && (git.changes.insertions || git.changes.deletions) ? git.changes : null;

  if (page) {
    const names: Record<DetailsPage, string> = {
      changes: text("Changes", "改动"),
      pulls: pullsName,
      files: activePreviewFile ? (activePreviewFile.split("/").pop() || text("Files", "文件")) : text("Files", "文件"),
      commands: text("Commands", "命令"),
      activity: text("Activity", "运行记录"),
      resources: text("Resources", "资源"),
      step: text("Step", "步骤"),
    };
    return (
      <Page pageContent={false} className="phone-details-page" data-page={page}>
        {page === "files" && activePreviewFile ? (
          <Navbar
            backLink={text("Files", "文件")}
            onBackClick={() => setPreviewFile(null)}
            title={names[page]}
          />
        ) : (
          <Navbar {...backTo(page === "step" ? text("Chat", "对话") : text("Details", "详情"))} title={names[page]} />
        )}
        <div className="phone-details-panel" data-not-f7>
          {page === "changes" ? <ReviewTabPane sessionId={sessionId} initialScope="unstaged" /> : null}
          {page === "pulls" ? (
            !project?.path || !gitReadable ? (
              <p className="phone-details-empty">{text("This chat has no project folder whose Git can be read", "这个对话没有可以读取 Git 的项目文件夹")}</p>
            ) : git ? <PullsPage path={project.path} machineId={gitMachine} git={git} sessionId={sessionId} />
              : git === null ? <p className="phone-details-empty">{text("This folder is not in a Git repository", "此文件夹不在 Git 仓库中")}</p>
                : unread ? (
                  <div className="phone-details-empty flex flex-col items-center gap-3">
                    <p role="alert">{gitMachine
                      ? text("The folder's Git did not answer. The machine may be off or out of reach.", "这个文件夹的 Git 没有响应，机器可能已关机或无法连接。")
                      : text("The folder's Git did not answer.", "这个文件夹的 Git 没有响应。")}</p>
                    <PlainButton variant="elevated" disabled={reading} onClick={again}>
                      {reading ? text("Trying…", "正在重试…") : text("Try again", "重试")}
                    </PlainButton>
                  </div>
                ) : PENDING_PANE
          ) : null}
          {page === "files" ? (
            !project?.id ? (
              <p className="phone-details-empty">{text("This chat has no project folder", "这个对话没有绑定项目文件夹")}</p>
            ) : !filesReadable ? (
              <p className="phone-details-empty">{text("Files live on the remote machine", "文件位于远程机器上")}</p>
            ) : activePreviewFile ? (
              // By project and relative path, which also reaches a project on another machine. It is shown, not edited.
              <FileViewer key={`${activePreviewFile}:${previewLine ?? ""}`} projectId={project.id} path={activePreviewFile} line={previewLine} />
            ) : null
          ) : null}
          {page === "files" && project?.id && filesReadable ? (
            // It stays while a file is shown: Back returns to the same folders, or to what a search found.
            <div className="phone-details-files" hidden={!!activePreviewFile}>
              <FileTree projectId={project.id} active={!activePreviewFile}
                onOpenFile={(path, line) => { setPreviewFile(path); setPreviewLine(line); }} />
            </div>
          ) : null}
          {page === "commands" ? (
            <PhoneCommands sessionId={sessionId} onAsk={(question) => { addToDraft(sessionId, question); openSessionWhenReady(sessionId); }} />
          ) : null}
          {page === "activity" ? <RunningPanel sessionId={sessionId} active /> : null}
          {page === "resources" ? <SessionResourcesPanel sessionId={sessionId} active /> : null}
          {page === "step" ? <DetailPanel /> : null}
        </div>
      </Page>
    );
  }

  const views: [TranscriptView, string][] = [
    ["normal", text("Normal", "普通")],
    ["thinking", text("Thinking", "显示思考")],
    ["verbose", text("Verbose", "详细")],
  ];
  const harness = conv?.harness ? agentName(conv.harness) ?? conv.harness : "OpenProgram";
  // Laid out as Settings is: the chat as the card at the top (the agent's
  // mark, its name, where it runs), the common actions under it, then
  // grouped cards, the dangerous ones last.
  return (
    <Page className="phone-details">
      <Navbar {...backTo(text("Chat", "对话"))} title={text("Details", "详情")} />
      <List strong inset dividersIos mediaList>
        <ListItem title={title} text={[conv?.project, harness].filter(Boolean).join(" · ")}>
          <span slot="media" className="phone-details-mark" aria-hidden="true" data-not-f7>
            {conv?.harness
              ? <AgentMark harness={conv.harness} size={40} fit="contain" />
              : <img src="/icons/icon-192.png" alt="" />}
          </span>
        </ListItem>
      </List>
      <Block>
        <div className="grid grid-cols-4 grid-gap">
          <Tile icon={conv?.pinned ? PinOff : Pin} label={conv?.pinned ? t("sidebar.unpin") : t("sidebar.pin")} onClick={actions.p} />
          <Tile icon={Pencil} label={t("sidebar.rename")} onClick={() => askRename(text, name, rename)} />
          <Tile icon={Link2} label={t("sidebar.copy_link")} onClick={actions.c} />
          <Tile icon={Copy} label={text("Copy chat", "复制对话")} onClick={() => void copyConversation(sessionId, text)} />
        </div>
      </Block>
      <List strong inset dividersIos>
        {simple ? null : <Row glyph="git-pull-request" tone="#34c759" label={text("Changes", "改动")} onClick={() => openDetails(sessionId, "changes")}
          trail={lines ? <>+{lines.insertions} −{lines.deletions}</> : undefined} />}
        {git ? <Row glyph="git-branch" tone="#5856d6" label={pullsName} onClick={() => openDetails(sessionId, "pulls")} /> : null}
        <Row glyph="folder-open" tone="#007aff" label={text("Files", "文件")} onClick={() => openDetails(sessionId, "files")} />
        {folderHere ? <Row glyph="programming" tone="#30b0c7" label={text("Commands", "命令")} onClick={() => openDetails(sessionId, "commands")} /> : null}
        {simple ? null : <Row glyph="history" tone="#af52de" label={text("Activity", "运行记录")} onClick={() => openDetails(sessionId, "activity")} />}
        <Row glyph="box" tone="#ff9500" label={text("Resources", "资源")} onClick={() => openDetails(sessionId, "resources")} />
        {research ? <Row glyph="book-2" tone="#ff2d55" label={research.report ? text("Research report", "研究报告") : text("Research", "研究")}
          onClick={() => navigate(reportPath(sessionId, research.id))} /> : null}
      </List>
      {simple ? (
        <List strong inset dividersIos>
          <ListButton title={text("Show all details (full view)", "显示全部细节（完整视图）")} onClick={() => void setSimpleView(false)} />
        </List>
      ) : <BlockTitle>{text("Show", "显示方式")}</BlockTitle>}
      {simple ? null : <Block>
        <Segmented strong>
          {views.map(([view, label]) => (
            <Button key={view} active={view === transcriptView} onClick={() => setSessionTranscriptView(sessionId, view)}>{label}</Button>
          ))}
        </Segmented>
      </Block>}
      <List strong inset dividersIos>
        <ListButton title={t("sidebar.auto_rename")} onClick={() => void autoRenameSession(sessionId)} />
        <ListButton title={t("sidebar.save_routine")} onClick={() => saveAsRoutine(sessionId)} />
        {conv?.private ? null : <ListButton title={t("sidebar.share")} onClick={actions.s} />}
        {conv?.private ? null : <ListButton title={text("Export as PDF", "导出为 PDF")} onClick={() => exportConversation(sessionId, "pdf")} />}
        {conv?.private ? null : <ListButton title={text("Export as Markdown", "导出为 Markdown")} onClick={() => exportConversation(sessionId, "md")} />}
      </List>
      <List strong inset dividersIos>
        <ListButton title={conv?.archived ? t("sidebar.unarchive") : t("sidebar.archive")} onClick={actions.a} />
        <ListButton color="red" title={t("sidebar.delete")} onClick={() => askDelete(text, name, remove)} />
      </List>
    </Page>
  );
}
