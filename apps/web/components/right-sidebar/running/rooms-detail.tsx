"use client";

/**
 * Lazy-loaded active Room detail surface & Create Room / Add Member modals
 * for `RoomsSection` (`apps/web/components/right-sidebar/running/rooms-section.tsx`).
 *
 * Kept in a separate chunk so the initial `Activity` shell (`page_code_shell`)
 * loads zero dialog, form, or board modules until a Multi-Agent Room exists or
 * the reader opens `+ New Room` / `+ Add Member`.
 */
import { memo, useMemo, useRef, useState } from "react";
import { Check, ChevronRight, Send, X } from "lucide-react";

import { AgentMark } from "@/components/chat/top-bar/chips/model-mark";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { MorphLabel, MotionDrawer } from "@/components/ui/disclosure-motion";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { SimpleSelect, type SimpleSelectOption } from "@/components/ui/select";
import { Textarea } from "@/components/ui/textarea";
import { ToggleGroup, ToggleGroupItem } from "@/components/ui/toggle-group";
import { useTranslation } from "@/lib/i18n";
import { agoText } from "@/lib/i18n/format";
import {
  normalizeHarnessId,
  workItemId,
  type AddRoomMemberInput,
  type CreateRoomInput,
  type CreateRoomWorkItemInput,
  type PostRoomMessageInput,
  type RoomDetail,
  type RoomMember,
  type RoomMessage,
  type RoomSummary,
  type RoomWorkItem,
  type UpdateRoomWorkItemInput,
} from "@/lib/rooms/rooms-client";
import { useSessionStore } from "@/lib/session-store";
import { cn } from "@/lib/utils";
import { StatusDot, type Tone } from "./running-rows";

const HARNESS_CHOICES: ReadonlyArray<{ value: string; label: string }> = [
  { value: "", label: "OpenProgram" }, // one language: product name
  { value: "claude-code", label: "Claude Code" }, // one language: product name
  { value: "codex", label: "Codex" }, // one language: product name
  { value: "antigravity", label: "Antigravity" }, // one language: product name
  { value: "cursor", label: "Cursor" }, // one language: product name
  { value: "gemini-cli", label: "Gemini CLI" }, // one language: product name
  { value: "deepseek-harness", label: "DeepSeek Harness" }, // one language: product name
  { value: "hermes", label: "Hermes" }, // one language: product name
];

function itemTone(status: string | undefined): Tone {
  if (status === "completed" || status === "done") return "ok";
  if (status === "failed") return "err";
  if (status === "in_progress" || status === "claimed" || status === "running") return "run";
  return "muted";
}

/** Highlight `@role` / `@all` tokens inside a board message without raw HTML. */
function renderBoardText(raw: string) {
  const parts = raw.split(/(@[a-zA-Z0-9_-]+)/g);
  return parts.map((part, idx) =>
    /^@[a-zA-Z0-9_-]+$/.test(part) ? (
      <span key={idx} className="font-mono font-medium text-primary">
        {part}
      </span>
    ) : (
      <span key={idx}>{part}</span>
    ),
  );
}

export interface RoomsDetailProps {
  showBody: boolean;
  sessionId: string | null;
  projectId?: string | null;
  rooms: ReadonlyArray<RoomSummary>;
  selectedRoomId: string;
  setSelectedRoomId: (roomId: string) => void;
  activeRoom: RoomDetail | null;
  busyAction: string | null;
  error: string | null;
  createOpen: boolean;
  setCreateOpen: (open: boolean) => void;
  addMemberOpen: boolean;
  setAddMemberOpen: (open: boolean) => void;
  createRoom: (input: CreateRoomInput) => Promise<boolean>;
  addMember: (roomId: string, input: AddRoomMemberInput) => Promise<boolean>;
  removeMember: (roomId: string, role: string) => Promise<boolean>;
  postMessage: (roomId: string, input: PostRoomMessageInput) => Promise<boolean>;
  createWorkItem: (roomId: string, input: CreateRoomWorkItemInput) => Promise<boolean>;
  updateWorkItem: (roomId: string, itemId: string, input: UpdateRoomWorkItemInput) => Promise<boolean>;
  onOpenMember: (destSessionId: string, branchHead?: string | null, split?: boolean) => void;
}

const RoomsDetail = memo(function RoomsDetail({
  showBody,
  sessionId,
  projectId,
  rooms,
  selectedRoomId,
  setSelectedRoomId,
  activeRoom,
  busyAction,
  error,
  createOpen,
  setCreateOpen,
  addMemberOpen,
  setAddMemberOpen,
  createRoom,
  addMember,
  removeMember,
  postMessage,
  createWorkItem,
  updateWorkItem,
  onOpenMember,
}: RoomsDetailProps) {
  const { text } = useTranslation();

  const [itemsOpen, setItemsOpen] = useState(false);
  const [boardInput, setBoardInput] = useState("");
  const [newItemTitle, setNewItemTitle] = useState("");
  const [newItemOwner, setNewItemOwner] = useState("");
  const boardInputRef = useRef<HTMLInputElement>(null);

  // Create Room dialog fields
  const [roomName, setRoomName] = useState("");
  const [roomGoal, setRoomGoal] = useState("");
  const [leadRole, setLeadRole] = useState("orchestrator");

  // Add Member dialog fields
  const [memberMode, setMemberMode] = useState<"spawn" | "attach">("spawn");
  const [memberRole, setMemberRole] = useState("");
  const [memberHarness, setMemberHarness] = useState("");
  const [memberModel, setMemberModel] = useState("");
  const [memberIsolation, setMemberIsolation] = useState("");
  const [memberBrief, setMemberBrief] = useState("");
  const [attachSessionPick, setAttachSessionPick] = useState("");
  const [attachManualTarget, setAttachManualTarget] = useState("");

  const members = activeRoom?.members ?? [];
  const messages = activeRoom?.messages ?? [];
  const items = activeRoom?.items ?? [];

  const mentionRoles = useMemo(() => {
    const roles = ["all"];
    for (const m of members) {
      const clean = m.role.replace(/^@+/, "");
      if (clean && !roles.includes(clean)) roles.push(clean);
    }
    return roles;
  }, [members]);

  const activeMentionQuery = useMemo(() => {
    const match = boardInput.match(/(?:^|\s)@([a-zA-Z0-9_-]*)$/);
    return match ? match[1].toLowerCase() : null;
  }, [boardInput]);

  const matchingMentions = useMemo(() => {
    if (activeMentionQuery === null) return [];
    return mentionRoles.filter((r) => r.toLowerCase().startsWith(activeMentionQuery));
  }, [activeMentionQuery, mentionRoles]);

  function insertMention(role: string) {
    const token = `@${role.replace(/^@+/, "")} `;
    setBoardInput((prev) => {
      if (/(?:^|\s)@[a-zA-Z0-9_-]*$/.test(prev)) {
        return prev.replace(/@[a-zA-Z0-9_-]*$/, token);
      }
      const sep = prev && !prev.endsWith(" ") ? " " : "";
      return `${prev}${sep}${token}`;
    });
    boardInputRef.current?.focus();
  }

  async function submitCreateRoom() {
    const trimmed = roomName.trim();
    if (!trimmed) return;
    const ok = await createRoom({
      name: trimmed,
      goal: roomGoal.trim() || undefined,
      project_id: projectId || undefined,
      role: leadRole.trim().replace(/^@+/, "") || "orchestrator",
      session_id: sessionId || undefined,
    });
    if (ok) {
      setCreateOpen(false);
      setRoomName("");
      setRoomGoal("");
    }
  }

  async function submitAddMember() {
    if (!activeRoom) return;
    const cleanRole = memberRole.trim().replace(/^@+/, "");
    if (!cleanRole) return;
    if (memberMode === "spawn") {
      const ok = await addMember(activeRoom.room_id, {
        action: "spawn",
        role: cleanRole,
        harness: memberHarness || undefined,
        model: memberModel.trim() || undefined,
        isolation: memberIsolation || undefined,
        brief: memberBrief.trim() || undefined,
      });
      if (ok) {
        setAddMemberOpen(false);
        setMemberRole("");
        setMemberModel("");
        setMemberBrief("");
      }
      return;
    }
    const rawTarget = (attachManualTarget.trim() || attachSessionPick).trim();
    if (!rawTarget) return;
    const colon = rawTarget.indexOf(":");
    const hasMachine = colon > 0 && !rawTarget.startsWith("local_");
    const ok = await addMember(activeRoom.room_id, {
      action: "attach",
      role: cleanRole,
      machine_id: hasMachine ? rawTarget.slice(0, colon) : undefined,
      session_id: hasMachine ? rawTarget.slice(colon + 1) : rawTarget,
    });
    if (ok) {
      setAddMemberOpen(false);
      setMemberRole("");
      setAttachManualTarget("");
    }
  }

  async function submitBoardPost() {
    if (!activeRoom) return;
    const body = boardInput.trim();
    if (!body) return;
    const ok = await postMessage(activeRoom.room_id, { text: body });
    if (ok) setBoardInput("");
  }

  async function submitNewItem() {
    if (!activeRoom) return;
    const title = newItemTitle.trim();
    if (!title) return;
    const ok = await createWorkItem(activeRoom.room_id, {
      title,
      owner_role: newItemOwner || undefined,
    });
    if (ok) {
      setNewItemTitle("");
      setNewItemOwner("");
    }
  }

  const attachOptions = useMemo<SimpleSelectOption[]>(() => {
    if (!addMemberOpen || memberMode !== "attach") return [];
    const convs = Object.values(useSessionStore.getState().conversations ?? {});
    return convs
      .filter((c) => c && c.id && !c.archived)
      .slice(0, 40)
      .map((c) => ({
        value: c.id,
        label: c.title || c.id.slice(0, 12),
      }));
  }, [addMemberOpen, memberMode]);

  const ownerSelectOptions = useMemo<SimpleSelectOption[]>(
    () => [
      { value: "", label: text("Unassigned", "未分配") },
      ...members.map((m) => ({
        value: m.role.replace(/^@+/, ""),
        label: `@${m.role.replace(/^@+/, "")}`,
      })),
    ],
    [members, text],
  );

  return (
    <>
      {showBody ? (
        <div className="flex flex-col gap-2 px-2 pb-2">
          {rooms.length > 1 ? (
            <SimpleSelect
              size="sm"
              className="w-full max-w-none"
              aria-label={text("Active room", "当前协作空间")}
              value={selectedRoomId}
              onValueChange={setSelectedRoomId}
              options={rooms.map((room) => ({
                value: room.room_id,
                label: room.name || room.room_id,
              }))}
            />
          ) : activeRoom ? (
            <div className="flex items-center justify-between gap-2 px-1">
              <span className="truncate text-fs-xs font-medium text-text-bright">
                {activeRoom.name}
              </span>
              {activeRoom.status ? (
                <Badge variant="secondary">{activeRoom.status}</Badge>
              ) : null}
            </div>
          ) : null}

          {activeRoom?.goal ? (
            <p className="m-0 px-1 text-fs-xs text-text-secondary line-clamp-2">
              {activeRoom.goal}
            </p>
          ) : null}

          {error ? (
            <div role="alert" className="rounded-md bg-destructive/10 px-2 py-1 text-fs-xs text-destructive">
              {error}
            </div>
          ) : null}

          {activeRoom ? (
            <div className="flex flex-col gap-1" role="list" aria-label={text("Room members", "协作空间成员")}>
              {members.map((member: RoomMember) => {
                const role = member.role.replace(/^@+/, "");
                const unread = member.unread_count ?? 0;
                return (
                  <div
                    key={`${role}:${member.session_id}`}
                    role="listitem"
                    className="group/member flex items-center gap-1 rounded-md px-1.5 py-1 hover:bg-bg-hover"
                  >
                    <button
                      type="button"
                      className="flex min-w-0 flex-1 cursor-pointer items-center gap-2 border-0 bg-transparent p-0 text-left outline-none"
                      data-tip={text("Open side by side in Split View", "在分屏视图中并排打开")}
                      onClick={() => {
                        if (member.session_id) {
                          onOpenMember(member.session_id, member.branch_id ?? undefined, true);
                        }
                      }}
                    >
                      <AgentMark harness={normalizeHarnessId(member.harness)} size={16} fit="contain" />
                      <span className="shrink-0 font-mono text-fs-xs font-medium text-text-bright">
                        @{role}
                      </span>
                      <span className="min-w-0 flex-1 truncate text-fs-xs text-text-secondary">
                        {member.title || member.model || member.harness || "OpenProgram"}
                      </span>
                      <StatusDot tone={member.busy ? "run" : "ok"} />
                      {unread > 0 ? (
                        <Badge variant="secondary">{unread}</Badge>
                      ) : null}
                    </button>
                    <Button
                      type="button"
                      variant="ghost"
                      size="icon-xs"
                      className="opacity-0 group-hover/member:opacity-100 focus-visible:opacity-100"
                      disabled={busyAction === `remove:${role}`}
                      aria-label={text(`Remove @${role}`, `移除 @${role}`)}
                      data-tip={text(`Remove @${role}`, `移除 @${role}`)}
                      onClick={() => void removeMember(activeRoom.room_id, role)}
                    >
                      <X size={12} aria-hidden />
                    </Button>
                  </div>
                );
              })}
              {members.length === 0 ? (
                <div className="px-1 text-fs-xs text-text-muted">
                  {text("No members attached yet.", "尚未添加成员。")}
                </div>
              ) : null}
            </div>
          ) : null}

          {activeRoom ? (
            <div className="flex flex-col gap-1.5 rounded-lg border border-border bg-bg-secondary p-2">
              <div
                className="flex max-h-[200px] flex-col gap-1.5 overflow-y-auto pr-0.5"
                aria-label={text("Shared message board", "共享消息板")}
              >
                {messages.length === 0 ? (
                  <p className="m-0 py-1 text-fs-xs text-text-muted">
                    {text(
                      "No board posts yet. Mention @all or @role to wake members.",
                      "暂无看板消息。提及 @all 或 @角色 即可唤醒成员。",
                    )}
                  </p>
                ) : (
                  messages.map((msg: RoomMessage) => (
                    <div key={msg.seq} className="flex flex-col gap-0.5 text-fs-xs">
                      <div className="flex items-baseline justify-between gap-2">
                        <span className="font-mono text-fs-2xs font-medium text-text-secondary">
                          #{msg.seq} @{msg.sender_role?.replace(/^@+/, "") || "owner"}
                        </span>
                        {msg.created_at ? (
                          <span className="shrink-0 text-fs-2xs text-text-muted">
                            {agoText(text, msg.created_at)}
                          </span>
                        ) : null}
                      </div>
                      <div className="break-words text-text-primary">
                        {renderBoardText(msg.text)}
                      </div>
                    </div>
                  ))
                )}
              </div>

              <div className="flex flex-wrap items-center gap-1 pt-0.5">
                {(matchingMentions.length > 0 ? matchingMentions : mentionRoles.slice(0, 6)).map((role) => (
                  <button
                    key={role}
                    type="button"
                    onClick={() => insertMention(role)}
                    className="cursor-pointer rounded-sm border-0 bg-bg-hover px-1.5 py-0.5 font-mono text-fs-2xs text-text-secondary hover:text-text-bright"
                  >
                    @{role}
                  </button>
                ))}
              </div>

              <div className="flex items-center gap-1.5">
                <Input
                  type="text"
                  ref={boardInputRef}
                  value={boardInput}
                  onChange={(e) => setBoardInput(e.target.value)}
                  onKeyDown={(e) => {
                    if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
                      e.preventDefault();
                      void submitBoardPost();
                    }
                  }}
                  placeholder={text("Post to board (@all, @coder)…", "发送到看板（@all、@coder）…")}
                  aria-label={text("Message board input", "共享消息板输入")}
                />
                <Button
                  type="button"
                  variant="default"
                  size="icon-sm"
                  disabled={!boardInput.trim() || busyAction === "post-message"}
                  aria-label={text("Post message", "发送消息")}
                  onClick={() => void submitBoardPost()}
                >
                  <Send size={14} aria-hidden />
                </Button>
              </div>
            </div>
          ) : null}

          {activeRoom ? (
            <div className="rounded-lg border border-border bg-bg-secondary px-2 py-1.5">
              <button
                type="button"
                aria-expanded={itemsOpen}
                onClick={() => setItemsOpen((prev) => !prev)}
                className="flex w-full cursor-pointer items-center gap-1.5 border-0 bg-transparent p-0 text-left text-fs-xs font-medium text-text-secondary hover:text-text-bright"
              >
                <ChevronRight
                  size={14}
                  aria-hidden
                  className={cn("shrink-0 text-text-muted op-disclosure-chev", itemsOpen && "rotate-90")}
                />
                <MorphLabel
                  text={text(`Work items (${items.length})`, `工作项 (${items.length})`)}
                />
              </button>
              <MotionDrawer open={itemsOpen}>
                <div className="mt-2 flex flex-col gap-1.5">
                  {items.map((item: RoomWorkItem) => {
                    const id = workItemId(item);
                    const done = item.status === "completed" || item.status === "done";
                    return (
                      <div key={id} className="flex items-center gap-1.5 text-fs-xs">
                        <StatusDot tone={itemTone(item.status)} />
                        <span className={cn("min-w-0 flex-1 truncate", done && "line-through text-text-muted")}>
                          {item.title}
                        </span>
                        {item.owner_role ? (
                          <span className="shrink-0 font-mono text-fs-2xs text-text-secondary">
                            @{item.owner_role.replace(/^@+/, "")}
                          </span>
                        ) : null}
                        {!done ? (
                          <Button
                            type="button"
                            variant="ghost"
                            size="icon-xs"
                            disabled={busyAction === `item:${id}`}
                            aria-label={text(`Complete ${item.title}`, `完成 ${item.title}`)}
                            data-tip={text("Mark complete", "标记完成")}
                            onClick={() => void updateWorkItem(activeRoom.room_id, id, { action: "complete" })}
                          >
                            <Check size={12} aria-hidden />
                          </Button>
                        ) : null}
                      </div>
                    );
                  })}

                  <div className="flex flex-col gap-1.5 pt-1">
                    <Input
                      type="text"
                      value={newItemTitle}
                      onChange={(e) => setNewItemTitle(e.target.value)}
                      onKeyDown={(e) => {
                        if (e.key === "Enter" && !e.nativeEvent.isComposing) {
                          e.preventDefault();
                          void submitNewItem();
                        }
                      }}
                      placeholder={text("New work item…", "新建工作项…")}
                      aria-label={text("New work item title", "新建工作项标题")}
                    />
                    <div className="flex items-center gap-1.5">
                      <SimpleSelect
                        size="sm"
                        className="flex-1 max-w-none"
                        aria-label={text("Assign owner role", "分配负责角色")}
                        value={newItemOwner}
                        onValueChange={setNewItemOwner}
                        options={ownerSelectOptions}
                      />
                      <Button
                        type="button"
                        variant="elevated"
                        size="sm"
                        disabled={!newItemTitle.trim() || busyAction === "create-item"}
                        onClick={() => void submitNewItem()}
                      >
                        {text("Add", "添加")}
                      </Button>
                    </div>
                  </div>
                </div>
              </MotionDrawer>
            </div>
          ) : null}
        </div>
      ) : null}

      {createOpen ? (
        <Dialog open={createOpen} onOpenChange={setCreateOpen}>
          <DialogContent>
            <DialogHeader>
              <DialogTitle>{text("Create Multi-Agent Room", "新建多 Agent 协作空间")}</DialogTitle>
              <DialogDescription>
                {text(
                  "Coordinate conversations across OpenProgram, Claude Code, Codex, Antigravity, Cursor, and Gemini CLI with @role mentions and a shared work board.",
                  "通过 @角色 提及与共享工作板，跨 OpenProgram、Claude Code、Codex、Antigravity、Cursor 和 Gemini CLI 协同多个对话。",
                )}
              </DialogDescription>
            </DialogHeader>
            <div className="flex flex-col gap-3">
              <div className="flex flex-col gap-1.5">
                <Label htmlFor="room-create-name">{text("Room name", "空间名称")}</Label>
                <Input
                  type="text"
                  id="room-create-name"
                  value={roomName}
                  onChange={(e) => setRoomName(e.target.value)}
                  placeholder={text("e.g. Auth Refactor Sprint", "例如：鉴权架构重构")}
                />
              </div>
              <div className="flex flex-col gap-1.5">
                <Label htmlFor="room-create-role">{text("Your role", "当前对话角色")}</Label>
                <Input
                  type="text"
                  id="room-create-role"
                  value={leadRole}
                  onChange={(e) => setLeadRole(e.target.value)}
                  placeholder="orchestrator"
                />
              </div>
              <div className="flex flex-col gap-1.5">
                <Label htmlFor="room-create-goal">{text("Shared goal (optional)", "共同目标（可选）")}</Label>
                <Textarea
                  id="room-create-goal"
                  rows={3}
                  value={roomGoal}
                  onChange={(e) => setRoomGoal(e.target.value)}
                  placeholder={text("What done looks like for the room…", "描述该协作空间的交付目标…")}
                />
              </div>
            </div>
            <DialogFooter>
              <Button type="button" variant="elevated" onClick={() => setCreateOpen(false)}>
                {text("Cancel", "取消")}
              </Button>
              <Button
                type="button"
                disabled={!roomName.trim() || busyAction === "create-room"}
                onClick={() => void submitCreateRoom()}
              >
                {busyAction === "create-room"
                  ? text("Creating…", "正在创建…")
                  : text("Create Room", "创建空间")}
              </Button>
            </DialogFooter>
          </DialogContent>
        </Dialog>
      ) : null}

      {addMemberOpen ? (
        <Dialog open={addMemberOpen} onOpenChange={setAddMemberOpen}>
          <DialogContent>
            <DialogHeader>
              <DialogTitle>{text("Add Room Member", "添加协作空间成员")}</DialogTitle>
              <DialogDescription>
                {text(
                  "Spawn a new specialist agent or attach an existing local or paired-computer conversation under an @role.",
                  "启动新的专业 Agent，或将本机及配对设备上的现有对话绑定为 @角色。",
                )}
              </DialogDescription>
            </DialogHeader>
            <div className="flex flex-col gap-3">
              <ToggleGroup
                type="single"
                variant="segmented"
                value={memberMode}
                onValueChange={(v) => { if (v === "spawn" || v === "attach") setMemberMode(v); }}
                aria-label={text("Member source", "成员来源")}
              >
                <ToggleGroupItem value="spawn">{text("Spawn Agent", "新建 Agent")}</ToggleGroupItem>
                <ToggleGroupItem value="attach">{text("Attach Conversation", "接入现有对话")}</ToggleGroupItem>
              </ToggleGroup>

              <div className="flex flex-col gap-1.5">
                <Label htmlFor="room-member-role">{text("Role (@handle)", "角色名（@标识）")}</Label>
                <Input
                  type="text"
                  id="room-member-role"
                  value={memberRole}
                  onChange={(e) => setMemberRole(e.target.value)}
                  placeholder={text("e.g. coder, reviewer, verifier", "例如：coder、reviewer、verifier")}
                />
              </div>

              {memberMode === "spawn" ? (
                <>
                  <div className="flex flex-col gap-1.5">
                    <Label>{text("Harness engine", "运行引擎")}</Label>
                    <SimpleSelect
                      className="w-full"
                      aria-label={text("Harness engine", "运行引擎")}
                      value={memberHarness}
                      onValueChange={setMemberHarness}
                      options={HARNESS_CHOICES.map((h) => ({ value: h.value, label: h.label }))}
                    />
                  </div>
                  <div className="flex flex-col gap-1.5">
                    <Label htmlFor="room-member-model">{text("Model (optional)", "模型（可选）")}</Label>
                    <Input
                      type="text"
                      id="room-member-model"
                      value={memberModel}
                      onChange={(e) => setMemberModel(e.target.value)}
                      placeholder={text("Default model for harness", "使用所选引擎默认模型")}
                    />
                  </div>
                  <div className="flex flex-col gap-1.5">
                    <Label>{text("Workspace isolation", "工作区隔离")}</Label>
                    <SimpleSelect
                      className="w-full"
                      aria-label={text("Workspace isolation", "工作区隔离")}
                      value={memberIsolation}
                      onValueChange={setMemberIsolation}
                      options={[
                        { value: "", label: text("Shared project folder", "共享项目目录") },
                        { value: "worktree", label: text("Isolated git worktree", "独立 Git Worktree") },
                      ]}
                    />
                  </div>
                  <div className="flex flex-col gap-1.5">
                    <Label htmlFor="room-member-brief">{text("Onboarding brief", "初始任务简报")}</Label>
                    <Textarea
                      id="room-member-brief"
                      rows={3}
                      value={memberBrief}
                      onChange={(e) => setMemberBrief(e.target.value)}
                      placeholder={text("Posted to the board to wake @role immediately…", "发布到消息板并立即唤醒该 @角色…")}
                    />
                  </div>
                </>
              ) : (
                <>
                  {attachOptions.length > 0 ? (
                    <div className="flex flex-col gap-1.5">
                      <Label>{text("Recent conversation", "最近对话")}</Label>
                      <SimpleSelect
                        className="w-full"
                        aria-label={text("Recent conversation", "最近对话")}
                        value={attachSessionPick}
                        onValueChange={setAttachSessionPick}
                        placeholder={text("Choose a conversation…", "选择一个对话…")}
                        options={attachOptions}
                      />
                    </div>
                  ) : null}
                  <div className="flex flex-col gap-1.5">
                    <Label htmlFor="room-member-target">
                      {text("Conversation ID or machine:conversation", "对话 ID 或 设备:对话 ID")}
                    </Label>
                    <Input
                      type="text"
                      id="room-member-target"
                      value={attachManualTarget}
                      onChange={(e) => setAttachManualTarget(e.target.value)}
                      placeholder={text("local_… or mac-studio:local_…", "local_… 或 mac-studio:local_…")}
                    />
                  </div>
                </>
              )}
            </div>
            <DialogFooter>
              <Button type="button" variant="elevated" onClick={() => setAddMemberOpen(false)}>
                {text("Cancel", "取消")}
              </Button>
              <Button
                type="button"
                disabled={
                  !memberRole.trim().replace(/^@+/, "")
                  || (memberMode === "attach" && !(attachManualTarget.trim() || attachSessionPick))
                  || busyAction === "add-member"
                }
                onClick={() => void submitAddMember()}
              >
                {busyAction === "add-member"
                  ? text("Adding…", "正在添加…")
                  : memberMode === "spawn"
                    ? text("Spawn & Wake", "创建并唤醒")
                    : text("Attach Member", "接入成员")}
              </Button>
            </DialogFooter>
          </DialogContent>
        </Dialog>
      ) : null}
    </>
  );
});

export default RoomsDetail;
