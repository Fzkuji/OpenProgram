"use client";

/**
 * Keyboard shortcuts — every action of the Web UI and the desktop App with
 * the keys it has now, grouped by where it works, and a way to change each.
 *
 * Click a binding to record: the next key (or two, a chord) becomes it, Esc
 * cancels. A key another action has shows on the control itself, red, with
 * Replace (the key moves here) and Cancel. Reset gives one action its
 * default back, Reset all every one. The changes go to keybindings.json
 * through the Worker (lib/keybindings/store.ts), the file the terminal UI
 * reads, so an action both have (the command palette, the message input's
 * keys) changes in both. Built from the Settings parts (settings-ui.tsx),
 * Button, Kbd, SearchInput and the app's menu rows.
 */
import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { MoreHorizontal, Undo2 } from "lucide-react";

import { Button } from "@/components/ui/button";
import { Kbd } from "@/components/ui/kbd";
import { SearchInput } from "@/components/ui/search-input";
import { HoverTip } from "@/components/ui/tooltip";
import { DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuTrigger } from "@/components/ui/dropdown-menu";
import { MenuRow, type MenuGlyph } from "@/components/ui/menu/menu-parts";
import { MENU_ITEM_STATES, MENU_PANEL, itemCls } from "@/components/ui/menu/menu-styles";
import { useTranslation } from "@/lib/i18n";
import {
  GROUPS,
  actionDef,
  actionsFor,
  clashesWith,
  conflictsOf,
  formatSequence,
  planAssign,
  resolveBindings,
  sameSequence,
  takesChord,
  type ActionDef,
  type KeySequence,
  type Surface,
} from "@/lib/keybindings/core";
import { isModifierOnly, strokeFromEvent } from "@/lib/keybindings/keyboard-event";
import { IDLE, RECORD_CHORD_WAIT_MS, recorderStep, type RecordMode, type RecorderEvent, type RecorderState } from "@/lib/keybindings/recorder";
import { suspendShortcuts } from "@/lib/keybindings/registry";
import { resetKeybindings, saveKeybindings } from "@/lib/keybindings/store";
import { useKeybindings } from "@/lib/keybindings/use-keybindings";
import { showToast } from "@/lib/format-utils/toast";
import { cn } from "@/lib/utils";
import { SettingsPage, SettingsRow, SettingsSection } from "../settings-ui";
import { matchesShortcutQuery } from "./keyboard-search";

/** The page lists the desktop App's actions in a browser too: the file is
 *  the same, and so are the conflicts. */
const PAGE_SURFACES: Surface[] = ["web", "desktop"];

type Editing = { id: string; state: RecorderState };

export function KeyboardSettings() {
  const { text } = useTranslation();
  const { overrides, resolved: live, path } = useKeybindings();
  const platform = live.platform;
  const resolved = useMemo(
    () => resolveBindings(overrides, { surfaces: PAGE_SURFACES, platform }),
    [overrides, platform],
  );
  const [query, setQuery] = useState("");
  const [editing, setEditing] = useState<Editing | null>(null);

  const titleOf = (id: string) => {
    const action = actionDef(id);
    return action ? text(action.title.en, action.title.zh) : id;
  };
  const label = (sequence: KeySequence) => formatSequence(sequence, platform);

  const actions = actionsFor(PAGE_SURFACES);
  const shown = (action: ActionDef) => matchesShortcutQuery(
    action,
    resolved.byAction[action.id] ?? [],
    platform,
    query,
  );
  const groups = GROUPS
    .map((group) => ({ group, rows: actions.filter((a) => a.group === group.id && !a.reserved && shown(a)) }))
    .filter(({ rows }) => rows.length > 0);
  const changed = actions.filter((a) => a.id in overrides).map((a) => a.id);

  // A write the Worker refuses leaves the file, and so the row, as it was.
  function write(changes: Record<string, string | string[] | null>) {
    saveKeybindings(changes).catch((error: Error) => {
      console.warn("[keybindings] save failed", error);
      showToast(
        error.message
          ? text(`Could not save shortcut: ${error.message}`, `无法保存快捷键：${error.message}`)
          : text("Could not save shortcut.", "无法保存快捷键。"),
        { tone: "error" },
      );
    });
  }

  function assign(id: string, mode: RecordMode, sequence: KeySequence) {
    const current = resolved.byAction[id] ?? [];
    const next = mode === "add" ? [...current.filter((s) => !sameSequence(s, sequence)), sequence] : [sequence];
    setEditing(null);
    write(planAssign(resolved, overrides, id, next));
  }

  function recorded(id: string, mode: RecordMode, sequence: KeySequence) {
    const clashes = clashesWith(resolved, id, sequence);
    if (clashes.length) setEditing({ id, state: { status: "conflict", mode, sequence, clashes } });
    else assign(id, mode, sequence);
  }

  const step = (id: string, event: RecorderEvent) => {
    if (!editing || editing.id !== id) return;
    const action = actionDef(id);
    const result = recorderStep(editing.state, event, action ? takesChord(action) : false);
    const mode = editing.state.status === "idle" ? "replace" : editing.state.mode;
    setEditing(result.state.status === "idle" ? null : { id, state: result.state });
    if (result.done) recorded(id, mode, result.done);
  };

  return (
    <SettingsPage
      title={text("Keyboard shortcuts", "快捷键")}
      description={(
        <>
          <span className="block">
            {text(
              "Click a shortcut and press the keys you want; Esc cancels. Changes go to keybindings.json, which the terminal UI reads too.",
              "点一个快捷键，再按下想用的键；Esc 取消。改动写进 keybindings.json，终端界面也读这个文件。",
            )}
          </span>
          {path ? (
            <span className="mt-1 block text-fs-sm text-text-muted">
              {text("Saved in", "保存在")} <code className="font-mono text-fs-xs">{path}</code>
            </span>
          ) : null}
        </>
      )}
      actions={(
        <div className="flex w-full flex-wrap items-center gap-2 sm:w-auto">
          <SearchInput
            value={query}
            onChange={setQuery}
            placeholder={text("Search shortcuts", "搜索快捷键")}
            aria-label={text("Search shortcuts", "搜索快捷键")}
            className="min-w-0 flex-1 sm:w-56 sm:flex-none"
          />
          <Button
            variant="elevated"
            disabled={changed.length === 0}
            onClick={() => {
              setEditing(null);
              resetKeybindings(changed).catch((error: Error) => {
                console.warn("[keybindings] reset failed", error);
                showToast(
                  error.message
                    ? text(`Could not reset shortcuts: ${error.message}`, `无法恢复默认快捷键：${error.message}`)
                    : text("Could not reset shortcuts.", "无法恢复默认快捷键。"),
                  { tone: "error" },
                );
              });
            }}
          >
            {text("Reset all", "全部恢复默认")}
          </Button>
        </div>
      )}
    >
      {groups.length === 0 ? (
        <p className="text-fs-base text-text-muted">{text("No shortcut matches.", "没有匹配的快捷键。")}</p>
      ) : groups.map(({ group, rows }) => (
        <SettingsSection key={group.id} title={text(group.title.en, group.title.zh)}>
          {rows.map((action) => {
            const state = editing?.id === action.id ? editing.state : IDLE;
            const sequences = resolved.byAction[action.id] ?? [];
            const fileConflicts = conflictsOf(resolved, action.id);
            const note = action.surfaces.includes("tui")
              ? text("Also in the terminal UI", "终端界面里也是这个键")
              : !action.surfaces.includes("web") ? text("In the desktop App", "桌面 App 里") : undefined;
            return (
              <SettingsRow
                key={action.id}
                label={titleOf(action.id)}
                description={note}
                className="py-3"
              >
                <ShortcutControl
                  state={state}
                  sequences={sequences}
                  label={label}
                  overridden={action.id in overrides}
                  conflictWith={fileConflicts.map((c) => titleOf(c.other))}
                  clashTitles={state.status === "conflict" ? state.clashes.map(titleOf) : []}
                  onRecord={(mode) => { setEditing({ id: action.id, state: recorderStep(IDLE, { type: "start", mode }, false).state }); }}
                  onStep={(event) => step(action.id, event)}
                  onReplace={() => { if (state.status === "conflict") assign(action.id, state.mode, state.sequence); }}
                  onCancel={() => setEditing(null)}
                  onRemove={() => write(planAssign(resolved, overrides, action.id, []))}
                  onReset={() => write({ [action.id]: null })}
                />
              </SettingsRow>
            );
          })}
        </SettingsSection>
      ))}
    </SettingsPage>
  );
}

function ShortcutControl({
  state, sequences, label, overridden, conflictWith, clashTitles,
  onRecord, onStep, onReplace, onCancel, onRemove, onReset,
}: {
  state: RecorderState;
  sequences: KeySequence[];
  label: (sequence: KeySequence) => string;
  overridden: boolean;
  /** Titles of the actions the file also gives one of these keys. */
  conflictWith: string[];
  /** While a recorded key waits: the actions that have it. */
  clashTitles: string[];
  onRecord(mode: RecordMode): void;
  onStep(event: RecorderEvent): void;
  onReplace(): void;
  onCancel(): void;
  onRemove(): void;
  onReset(): void;
}) {
  const { text } = useTranslation();
  const rootRef = useRef<HTMLDivElement>(null);
  const stepRef = useRef(onStep);
  useLayoutEffect(() => { stepRef.current = onStep; });
  const recording = state.status === "recording";
  const pendingFirst = recording ? state.first : null;

  // While recording every key is the recorder's: no shortcut fires, and the
  // page's own keys (Tab, Space on the button) do nothing. A press anywhere
  // else on the page cancels.
  useEffect(() => {
    if (!recording) return;
    const resume = suspendShortcuts();
    const onKey = (event: KeyboardEvent) => {
      event.preventDefault();
      event.stopPropagation();
      if (event.isComposing || isModifierOnly(event) || event.repeat) return;
      const plainEscape = event.key === "Escape" && !event.ctrlKey && !event.altKey && !event.metaKey && !event.shiftKey;
      if (plainEscape) { stepRef.current({ type: "escape" }); return; }
      const stroke = strokeFromEvent(event);
      if (stroke) stepRef.current({ type: "key", stroke });
    };
    const onPointer = (event: PointerEvent) => {
      if (!rootRef.current?.contains(event.target as Node)) stepRef.current({ type: "escape" });
    };
    window.addEventListener("keydown", onKey, true);
    window.addEventListener("pointerdown", onPointer, true);
    return () => {
      window.removeEventListener("keydown", onKey, true);
      window.removeEventListener("pointerdown", onPointer, true);
      resume();
    };
  }, [recording]);

  // A chord's first key waits a moment for the second.
  useEffect(() => {
    if (!pendingFirst) return;
    const timer = setTimeout(() => stepRef.current({ type: "timeout" }), RECORD_CHORD_WAIT_MS);
    return () => clearTimeout(timer);
  }, [pendingFirst]);

  const invalid = state.status === "conflict" || conflictWith.length > 0;
  const shownKeys = state.status === "conflict" ? [state.sequence] : sequences;

  return (
    <div ref={rootRef} className="flex min-w-0 flex-col items-end gap-1.5">
      <div className="flex items-center gap-1">
        <Button
          variant="elevated"
          size="sm"
          className={cn(
            "min-w-24 justify-center sm:min-w-32",
            recording && "border-primary/60 ring-2 ring-primary/35",
          )}
          aria-pressed={recording}
          aria-invalid={invalid || undefined}
          aria-label={recording ? text("Recording a shortcut. Press keys, or Esc to cancel.", "正在录制快捷键，按下按键，或按 Esc 取消。") : text("Change shortcut", "修改快捷键")}
          onClick={() => { if (!recording) onRecord("replace"); }}
        >
          {recording ? (
            pendingFirst ? (
              <span className="inline-flex items-center gap-1"><Kbd className="bg-transparent px-0 text-text-primary">{label([pendingFirst])}</Kbd><span className="text-primary">…</span></span>
            ) : (
              <span className="font-medium text-primary">{text("Press keys…", "按下快捷键…")}</span>
            )
          ) : shownKeys.length ? (
            <span className="inline-flex flex-wrap items-center justify-center gap-1.5">
              {shownKeys.map((sequence) => (
                <Kbd
                  key={label(sequence)}
                  className={cn("bg-transparent px-0 text-text-primary", invalid && "text-destructive")}
                >
                  {label(sequence)}
                </Kbd>
              ))}
            </span>
          ) : (
            <span className="text-text-muted">{text("None", "无")}</span>
          )}
        </Button>
        {overridden ? (
          <HoverTip label={text("Reset to default", "恢复默认")}>
            <Button
              variant="ghost"
              size="icon-sm"
              aria-label={text("Reset to default", "恢复默认")}
              onClick={onReset}
            >
              <Undo2 />
            </Button>
          </HoverTip>
        ) : null}
        <DropdownMenu>
          <DropdownMenuTrigger asChild>
            <Button variant="ghost" size="icon-sm" aria-label={text("More", "更多")}>
              <MoreHorizontal className="size-4" />
            </Button>
          </DropdownMenuTrigger>
          <DropdownMenuContent align="end" sideOffset={4} className={cn(MENU_PANEL, "min-w-[180px] text-text-primary")}>
            <Item glyph="record" label={text("Record a new shortcut", "录制新快捷键")} onSelect={() => onRecord("replace")} />
            <Item glyph="add-circle" label={text("Add another shortcut", "再加一个快捷键")} onSelect={() => onRecord("add")} />
            <Item glyph="close-circle" label={text("Remove shortcut", "移除快捷键")} disabled={!sequences.length} onSelect={onRemove} />
            <Item glyph="undo-left-round" label={text("Reset to default", "恢复默认")} disabled={!overridden} onSelect={onReset} />
          </DropdownMenuContent>
        </DropdownMenu>
      </div>
      {state.status === "conflict" ? (
        <div className="flex max-w-80 flex-wrap items-center justify-end gap-1.5 text-fs-xs" role="alert">
          <span className="text-destructive">
            {text(`Used by ${clashTitles.join(", ")}`, `已被「${clashTitles.join("」「")}」使用`)}
          </span>
          <Button size="xs" variant="destructive" onClick={onReplace}>{text("Replace", "替换")}</Button>
          <Button size="xs" variant="elevated" onClick={onCancel}>{text("Cancel", "取消")}</Button>
        </div>
      ) : conflictWith.length ? (
        <span className="max-w-80 text-right text-fs-xs text-destructive">
          {text(`Also bound to ${conflictWith.join(", ")}`, `「${conflictWith.join("」「")}」也用这个键`)}
        </span>
      ) : null}
    </div>
  );
}

function Item({ glyph, label, disabled = false, onSelect }: { glyph: MenuGlyph; label: string; disabled?: boolean; onSelect: () => void }) {
  return (
    <DropdownMenuItem className={cn(itemCls(false), MENU_ITEM_STATES)} disabled={disabled} onSelect={onSelect}>
      <MenuRow glyph={glyph} label={label} />
    </DropdownMenuItem>
  );
}
