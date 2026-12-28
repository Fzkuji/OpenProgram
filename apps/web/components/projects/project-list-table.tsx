"use client";

/**
 * Projects list rendered as a table (Name, Sources, Updated, Actions).
 * Clicking a row's expand toggle fetches and displays its sessions inline via
 * `list_project_sessions`. Actions: Open, New session, and `...` menu
 * (Rename, Settings, Remove).
 */
import { Fragment, useCallback, useMemo, useState } from "react";
import { ChevronRight, MessageSquare, MoreHorizontal, Plus } from "lucide-react";

import { useTranslation } from "@/lib/i18n";
import { agoText, dateText } from "@/lib/i18n/format";
import { wsRequest } from "@/lib/net/ws/ws-request";
import { navigate } from "@/lib/nav/navigate";
import { cn } from "@/lib/utils";
import { Button } from "@/components/ui/button";
import { Badge } from "@/components/ui/badge";
import { Input } from "@/components/ui/input";
import { HoverTip } from "@/components/ui/tooltip";
import { DelayedLoading } from "@/components/ui/delayed-skeleton";
import { MotionDrawer } from "@/components/ui/disclosure-motion";
import { ManageEmptyState } from "@/components/ui/manage-page";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { MenuRow } from "@/components/ui/menu/menu-parts";
import {
  MENU_ITEM_STATES,
  MENU_PANEL,
  MENU_SEPARATOR,
  itemCls,
} from "@/components/ui/menu/menu-styles";
import { SolarIcon } from "@/components/solar-icons";
import { ProjectOperationDialog } from "@/components/sidebar/projects/project-operation-dialog";
import type { EditableProject } from "@/components/sidebar/projects/project-editor";
import { ProjectIcon } from "./project-icon";

export interface TableProject extends EditableProject {
  id: string;
  name: string;
  path: string;
  is_default: boolean;
  path_missing?: boolean;
  path_replaced?: boolean;
  location_state?: string;
  status: string;
  updated_at?: number;
}

interface ProjectSessionRow {
  id: string;
  title: string;
  created_at: number;
  updated_at?: number;
  preview?: string | null;
}

const MENU_ITEM = itemCls(false) + " " + MENU_ITEM_STATES;

function formatRelative(tsSeconds: number, text: (en: string, zh: string) => string): string {
  if (!tsSeconds || !Number.isFinite(tsSeconds)) return text("—", "—");
  const diffSec = Math.max(0, Math.floor(Date.now() / 1000 - tsSeconds));
  if (diffSec < 30 * 86400) return agoText(text, tsSeconds) || text("—", "—");
  return dateText(text, tsSeconds, "date") || text("—", "—");
}

export function ProjectListTable({
  projects,
  chatCounts,
  latestByProject,
  query,
  onOpenProject,
  onOpenSettings,
  onNewSession,
  onAddProject,
  onProjectChanged,
}: {
  projects: TableProject[];
  chatCounts?: Record<string, number>;
  latestByProject: Map<string, number>;
  query?: string;
  onOpenProject: (projectId: string) => void;
  onOpenSettings: (projectId: string) => void;
  onNewSession: (projectId: string) => void;
  onAddProject?: () => void;
  onProjectChanged: (updated?: EditableProject) => void;
}) {
  const { text } = useTranslation();
  const [expanded, setExpanded] = useState<Record<string, boolean>>({});
  const [sessionsByProject, setSessionsByProject] = useState<Record<string, ProjectSessionRow[]>>({});
  const [loadingSessions, setLoadingSessions] = useState<Record<string, boolean>>({});
  const [renaming, setRenaming] = useState<TableProject | null>(null);
  const [removing, setRemoving] = useState<TableProject | null>(null);
  const [error, setError] = useState<string | null>(null);

  const normalizedQuery = (query ?? "").trim().toLowerCase();

  const rows = useMemo(() => {
    const filtered = projects.filter((p) => {
      if (!normalizedQuery) return true;
      if (p.name.toLowerCase().includes(normalizedQuery)) return true;
      if (p.path.toLowerCase().includes(normalizedQuery)) return true;
      return (p.source_folders ?? []).some((f) => f.toLowerCase().includes(normalizedQuery));
    });
    const tsOf = (p: TableProject) => Math.max(p.updated_at ?? 0, latestByProject.get(p.id) ?? 0);
    return [...filtered].sort((a, b) => tsOf(b) - tsOf(a) || a.name.localeCompare(b.name));
  }, [projects, normalizedQuery, latestByProject]);

  const loadSessions = useCallback(async (projectId: string) => {
    setLoadingSessions((prev) => ({ ...prev, [projectId]: true }));
    try {
      const reply = await wsRequest<{ project_id: string; sessions?: ProjectSessionRow[] }>(
        "list_project_sessions",
        { project_id: projectId },
        "project_sessions",
        (data) => data.project_id === projectId,
      );
      if (reply?.sessions) {
        setSessionsByProject((prev) => ({ ...prev, [projectId]: reply.sessions ?? [] }));
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setLoadingSessions((prev) => ({ ...prev, [projectId]: false }));
    }
  }, []);

  const toggleExpand = useCallback((projectId: string) => {
    setExpanded((prev) => {
      const nextOpen = !prev[projectId];
      if (nextOpen) void loadSessions(projectId);
      return { ...prev, [projectId]: nextOpen };
    });
  }, [loadSessions]);

  if (rows.length === 0) {
    return (
      <div className="flex min-h-0 flex-1 items-center justify-center px-6 py-8">
        <ManageEmptyState
          compact
          icon={<SolarIcon name="folder" size={20} motionPreset="none" className="text-[var(--folder-color)]" aria-hidden="true" />}
          title={normalizedQuery ? text("No matching projects", "没有匹配的项目") : text("No projects yet", "还没有项目")}
          description={
            normalizedQuery
              ? text("Try another name, path, or source folder.", "换一个名称、路径或源文件夹试试。")
              : text("Add a folder to organize chats and settings by project.", "添加文件夹以按项目组织对话和设置。")
          }
          action={!normalizedQuery && onAddProject ? (
            <Button onClick={onAddProject}>
              <SolarIcon name="add-folder" size={16} motionPreset="none" aria-hidden="true" />
              {text("Add project folder…", "添加项目文件夹…")}
            </Button>
          ) : undefined}
        />
      </div>
    );
  }

  return (
    <div className="flex min-h-0 flex-1 flex-col overflow-hidden">
      {error && (
        <div role="alert" className="px-6 py-2 text-fs-xs text-accent-orange">
          {error}
        </div>
      )}
      <div className="min-h-0 flex-1 overflow-auto px-6 py-4 max-[760px]:px-4">
        <table className="w-full border-collapse text-left">
          <thead>
            <tr className="border-b border-border text-fs-xs font-medium text-text-muted">
              <th scope="col" className="py-2 pr-4 font-medium">{text("Name", "名称")}</th>
              <th scope="col" className="py-2 pr-4 font-medium">{text("Sources", "来源")}</th>
              <th scope="col" className="py-2 pr-4 font-medium">{text("Updated", "更新时间")}</th>
              <th scope="col" className="py-2 text-right font-medium">{text("Actions", "操作")}</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-border/60">
            {rows.map((project) => {
              const isOpen = Boolean(expanded[project.id]);
              const sessions = sessionsByProject[project.id] ?? [];
              const isLoading = Boolean(loadingSessions[project.id]);
              const sourceCount = project.source_folders?.length ?? 0;
              const sessionCount = chatCounts?.[project.id] ?? 0;
              const updatedAt = Math.max(project.updated_at ?? 0, latestByProject.get(project.id) ?? 0);
              const sourcesLabel = sourceCount > 0
                ? text(`${sourceCount} folder${sourceCount === 1 ? "" : "s"}`, `${sourceCount} 个文件夹`)
                : text("Main folder", "主目录");
              const sourcesTip = sourceCount > 0
                ? (project.source_folders ?? []).join("\n")
                : project.path;

              return (
                <Fragment key={project.id}>
                  <tr className="group transition-colors hover:bg-bg-hover/50">
                    <td className="py-2.5 pr-4 align-middle">
                      <div className="flex min-w-0 items-center gap-2">
                        <button
                          type="button"
                          onClick={() => toggleExpand(project.id)}
                          aria-expanded={isOpen}
                          aria-label={isOpen
                            ? text(`Collapse ${project.name} sessions`, `收起 ${project.name} 的对话`)
                            : text(`Expand ${project.name} sessions`, `展开 ${project.name} 的对话`)}
                          className="inline-flex size-6 shrink-0 items-center justify-center rounded-md text-text-muted transition-colors hover:bg-bg-hover hover:text-text-primary"
                        >
                          <ChevronRight
                            size={14}
                            aria-hidden="true"
                            className={cn("op-disclosure-chev", isOpen && "rotate-90")}
                          />
                        </button>
                        <ProjectIcon
                          logoUrl={project.logo_url}
                          icon={project.icon}
                          size={16}
                          open={isOpen}
                        />
                        <div className="min-w-0 flex-1">
                          <div className="flex min-w-0 items-center gap-1.5">
                            <button
                              type="button"
                              onClick={() => onOpenProject(project.id)}
                              className="truncate border-0 bg-transparent p-0 text-left text-fs-base font-medium text-text-primary hover:underline"
                            >
                              {project.name}
                            </button>
                            {project.hidden && (
                              <Badge variant="muted">{text("Hidden", "已隐藏")}</Badge>
                            )}
                            {project.path_missing && (
                              <Badge variant="warning" dot>{text("Missing", "缺失")}</Badge>
                            )}
                          </div>
                          {!project.is_default && (
                            <HoverTip label={project.path}>
                              <div className="truncate text-fs-xs text-text-muted">
                                {project.path}
                              </div>
                            </HoverTip>
                          )}
                        </div>
                      </div>
                    </td>
                    <td className="py-2.5 pr-4 align-middle whitespace-nowrap">
                      <div className="flex items-center gap-2">
                        <HoverTip label={sourcesTip}>
                          <span className="text-fs-sm text-text-secondary">{sourcesLabel}</span>
                        </HoverTip>
                        {sessionCount > 0 && (
                          <Badge variant="muted">
                            {text(`${sessionCount}`, `${sessionCount}`)}
                          </Badge>
                        )}
                      </div>
                    </td>
                    <td className="py-2.5 pr-4 align-middle whitespace-nowrap text-fs-sm text-text-muted">
                      {formatRelative(updatedAt, text)}
                    </td>
                    <td className="py-2.5 text-right align-middle whitespace-nowrap">
                      <div className="inline-flex items-center justify-end gap-1">
                        <Button
                          type="button"
                          variant="ghost"
                          size="xs"
                          onClick={() => onOpenProject(project.id)}
                        >
                          {text("Open", "打开")}
                        </Button>
                        <Button
                          type="button"
                          variant="ghost"
                          size="xs"
                          onClick={() => onNewSession(project.id)}
                        >
                          <Plus size={12} aria-hidden="true" />
                          {text("New session", "新对话")}
                        </Button>
                        <DropdownMenu>
                          <DropdownMenuTrigger asChild>
                            <Button
                              type="button"
                              variant="ghost"
                              size="icon-xs"
                              aria-label={text(`More actions for ${project.name}`, `${project.name} 的更多操作`)}
                            >
                              <MoreHorizontal size={14} aria-hidden="true" />
                            </Button>
                          </DropdownMenuTrigger>
                          <DropdownMenuContent
                            side="bottom"
                            align="end"
                            sideOffset={4}
                            className={MENU_PANEL + " min-w-[180px]"}
                          >
                            <DropdownMenuItem className={MENU_ITEM} onSelect={() => setRenaming(project)}>
                              <MenuRow glyph="pen" label={text("Rename", "重命名")} />
                            </DropdownMenuItem>
                            <DropdownMenuItem className={MENU_ITEM} onSelect={() => onOpenSettings(project.id)}>
                              <MenuRow glyph="settings" label={text("Settings", "设置")} />
                            </DropdownMenuItem>
                            {!project.is_default && (
                              <>
                                <DropdownMenuSeparator className={MENU_SEPARATOR} />
                                <DropdownMenuItem className={MENU_ITEM} onSelect={() => setRemoving(project)}>
                                  <MenuRow glyph="close-circle" label={text("Remove", "移除")} />
                                </DropdownMenuItem>
                              </>
                            )}
                          </DropdownMenuContent>
                        </DropdownMenu>
                      </div>
                    </td>
                  </tr>
                  <tr>
                    <td colSpan={4} className="p-0 border-b-0">
                      <MotionDrawer open={isOpen}>
                        <div className="border-b border-border/60 bg-bg-secondary/40 py-1.5 pl-10 pr-4">
                          {isLoading && sessions.length === 0 ? (
                            <DelayedLoading loading rows={2} compact />
                          ) : sessions.length === 0 ? (
                            <p className="py-1 text-fs-xs text-text-muted">
                              {text("No sessions in this project yet.", "此项目暂无对话。")}
                            </p>
                          ) : (
                            <div className="flex flex-col gap-px">
                              {sessions.map((session) => (
                                <button
                                  key={session.id}
                                  type="button"
                                  onClick={() => navigate(`/s/${encodeURIComponent(session.id)}`)}
                                  className="ui-list-item w-full text-left"
                                >
                                  <MessageSquare size={14} className="shrink-0 text-text-muted" aria-hidden="true" />
                                  <span className="min-w-0 flex-1 truncate text-fs-sm text-text-primary">
                                    {session.title}
                                  </span>
                                  <span className="shrink-0 text-fs-xs text-text-muted">
                                    {formatRelative(session.updated_at || session.created_at, text)}
                                  </span>
                                </button>
                              ))}
                            </div>
                          )}
                        </div>
                      </MotionDrawer>
                    </td>
                  </tr>
                </Fragment>
              );
            })}
          </tbody>
        </table>
      </div>

      {renaming && (
        <RenameProjectDialog
          project={renaming}
          onClose={() => setRenaming(null)}
          onRenamed={(updated) => {
            setRenaming(null);
            onProjectChanged(updated);
          }}
        />
      )}
      {removing && (
        <ProjectOperationDialog
          project={removing}
          operation="remove_project"
          onClose={() => setRemoving(null)}
          onSaved={(updated) => {
            setRemoving(null);
            onProjectChanged(updated);
          }}
        />
      )}
    </div>
  );
}

function RenameProjectDialog({
  project,
  onClose,
  onRenamed,
}: {
  project: TableProject;
  onClose: () => void;
  onRenamed: (updated: EditableProject) => void;
}) {
  const { text } = useTranslation();
  const [name, setName] = useState(project.name);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");

  async function submit(event: React.FormEvent) {
    event.preventDefault();
    const trimmed = name.trim();
    if (!trimmed) {
      setError(text("Project name cannot be empty.", "项目名称不能为空。"));
      return;
    }
    setSaving(true);
    setError("");
    try {
      const reply = await wsRequest<{ ok: boolean; project?: EditableProject; error?: string }>(
        "rename_project",
        { project_id: project.id, name: trimmed },
        "project_renamed",
      );
      if (!reply?.ok || !reply.project) {
        throw new Error(reply?.error || text("Could not rename project.", "重命名项目失败。"));
      }
      window.dispatchEvent(new Event("project-changed"));
      onRenamed(reply.project);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setSaving(false);
    }
  }

  return (
    <Dialog open onOpenChange={(open) => { if (!open && !saving) onClose(); }}>
      <DialogContent className="max-w-md">
        <DialogHeader>
          <DialogTitle>{text("Rename project", "重命名项目")}</DialogTitle>
          <DialogDescription>
            {text("Update the display name for this project. Its folder path stays unchanged.", "更新此项目的显示名称，文件夹路径保持不变。")}
          </DialogDescription>
        </DialogHeader>
        <form onSubmit={submit} className="grid gap-3">
          <Input
            value={name}
            onChange={(e) => setName(e.target.value)}
            maxLength={200}
            autoFocus
            disabled={saving}
            aria-label={text("Project name", "项目名称")}
          />
          {error && <p role="alert" className="text-fs-xs text-accent-orange">{error}</p>}
          <DialogFooter>
            <Button type="button" variant="ghost" onClick={onClose} disabled={saving}>
              {text("Cancel", "取消")}
            </Button>
            <Button type="submit" disabled={saving || !name.trim()}>
              {saving ? text("Saving…", "保存中…") : text("Rename", "重命名")}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}
