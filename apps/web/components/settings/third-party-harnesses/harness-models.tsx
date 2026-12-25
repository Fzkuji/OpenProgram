"use client";

// Settings → Third-Party Harnesses → the model each outside agent uses
// (GET/PUT /api/harnesses/models, backed by the agent registry in
// openprogram/models/gateway/agents). "Through OpenProgram" sends the
// agent's model calls to the Worker's gateway. Each client's model choice
// applies to that client's configuration, apart from OpenProgram conversations. An agent with only its own models (Cursor CLI, Devin) picks
// among those, its model field's choices; one that reaches models of its own
// beside OpenProgram's (DeepSeek Harness) offers them above OpenProgram's. A
// multi field (Kimi Code's subagent pool) is a menu of checks, its value one
// choice per line. Going back to the agent's own
// setup restores what was there. An agent with no model to pick (it lists
// the gateway's models itself) is a switch; an app that takes the gateway
// only through its own import link is handed that link
// (POST /api/harnesses/import) to confirm in the app. What the agent says
// after a change (how to start agy on the gateway, a restart to pick it up)
// sits under its rows until the next change, as magpie shows an agent's
// notice after a pick; a start notice stays for as long as it is true.

import { Fragment, useMemo, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";

import { SettingsRow } from "../settings-ui";
import { ProviderIcon } from "../providers/icons/provider-icon";
import local from "./harnesses.module.css";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { DelayedLoading } from "@/components/ui/delayed-skeleton";
import { MotionDrawer } from "@/components/ui/disclosure-motion";
import { DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuTrigger } from "@/components/ui/dropdown-menu";
import { FieldDescription } from "@/components/ui/field";
import { MenuRow } from "@/components/ui/menu/menu-parts";
import { GROUP_LABEL, MENU_ITEM_STATES, MENU_PANEL, itemCls } from "@/components/ui/menu/menu-styles";
import { SELECT_TRIGGER, SimpleSelect, type SimpleSelectGroup, type SimpleSelectOption } from "@/components/ui/select";
import { Switch } from "@/components/ui/switch";
import { HoverTip } from "@/components/ui/tooltip";
import { api } from "@/lib/net/api";
import { HttpError, jsonFetch } from "@/lib/net/fetch-client";
import { PICKER_QUERY_KEY } from "@/lib/models/provider-state";
import { useTranslation } from "@/lib/i18n";
import { cn } from "@/lib/utils";
import { ChevronDownIcon, ChevronRight, MoreHorizontalIcon } from "lucide-react";

/** A field with `options` is a choice (Codex's "applies to", Kiro Crew's harness), not a model. */
/** `kept`: the user's own setting (agy's fast tools), shown and set while disconnected too. */
/** `multi`: several of its options at once, one per line. `withCatalog`: the model field's options are
 *  the agent's own models offered beside OpenProgram's. */
type AgentField = {
  key: string;
  label: string;
  quiet: boolean;
  follows: string;
  kept?: boolean;
  multi?: boolean;
  withCatalog?: boolean;
  /** The user's permission to use macOS' keychain for this agent: its row says what for before it is given. */
  keychain?: boolean;
  /** `note`: what picking it does, shown before it is picked (magpie Option.Note). */
  options?: (SimpleSelectOption & { note?: string })[];
};
type HarnessRow = {
  id: string;
  label: string;
  icon: string;
  /** OpenProgram also runs it in its own chats: the pick is a setting, the terminal a switch. */
  fields: AgentField[];
  /** Its folder is here but nothing runs it any more. */
  cliGone: boolean;
  installed?: boolean;
  /** Its app is running on the config from before the change. */
  restart: boolean;
  /** No model to pick: it lists the gateway's models itself, and is only turned on or off. */
  switch?: boolean;
  /** It takes the gateway only through an import link of its own, confirmed in the app. */
  link?: boolean;
  /** On OpenProgram through another app while not connected on its own row, in words (agy through the
   *  Antigravity app; the Code tab folder of Claude Desktop's isolated copy); "" when it isn't. */
  through?: string;
  /** Whether the app has the gateway already; null when that can't be read. */
  added?: boolean | null;
  model: string;
  terminal: boolean;
  /** Present only for desktop clients that can follow their CLI. */
  follow_cli_enabled?: boolean;
  follow_cli_source?: string;
  follow_cli_error?: string;
  follow_cli_error_zh?: string;
  tiers?: Record<string, string>;
  /** False for an agent with only its own models: `model` is one of its model field's options. */
  gateway?: boolean;
  /** What to know after a change: how to start it, a restart it needs. */
  notice?: string;
  /** How to start it on its settings where typing its command doesn't: true now, not only after a change. */
  startNotice?: string;
  /** The account whose sign-in its connection replaces ("Anthropic"); "" or absent when its sign-in stays. */
  signIn?: string;
  config: { path: string; applied: boolean; drift: string[]; error: string | null };
};

const QUERY_KEY = ["harness-models"] as const;

export function HarnessModels() {
  const { text } = useTranslation();
  const client = useQueryClient();
  const { data } = useQuery({
    queryKey: QUERY_KEY,
    queryFn: () => jsonFetch<{ harnesses: HarnessRow[] }>("/api/harnesses/models").then((d) => d.harnesses),
  });
  const { data: picker } = useQuery({ queryKey: PICKER_QUERY_KEY, queryFn: api.listPickerModels });
  const [expanded, setExpanded] = useState<string | null>(null);
  const [openNotes, setOpenNotes] = useState<Record<string, boolean>>({});
  const [failed, setFailed] = useState<Record<string, string>>({});
  const [notices, setNotices] = useState<Record<string, string>>({});

  const groups = useMemo<SimpleSelectGroup[]>(() => {
    const byProvider = new Map<string, SimpleSelectGroup>();
    for (const m of picker?.models ?? []) {
      const group = byProvider.get(m.provider) ?? {
        label: text(`Through OpenProgram · ${m.providerLabel ?? m.provider}`, `通过 OpenProgram · ${m.providerLabel ?? m.provider}`),
        options: [],
      };
      group.options.push({ value: `${m.provider}/${m.id}`, label: m.name });
      byProvider.set(m.provider, group);
    }
    return [...byProvider.values()];
  }, [picker, text]);

  async function save(row: HarnessRow, patch: Partial<Pick<HarnessRow, "model" | "terminal" | "tiers" | "follow_cli_enabled">> & { restore_sign_in?: true }) {
    try {
      const next = await jsonFetch<HarnessRow>("/api/harnesses/models", {
        method: "PUT",
        body: JSON.stringify({ harness: row.id, ...patch }),
      });
      client.setQueryData<HarnessRow[]>(QUERY_KEY, (rows) => rows?.map((r) => (r.id === row.id ? next : r)));
      const followers = client.getQueryData<HarnessRow[]>(QUERY_KEY)?.some((r) => r.follow_cli_enabled && r.follow_cli_source === row.id);
      if (patch.follow_cli_enabled !== undefined || followers) void client.invalidateQueries({ queryKey: QUERY_KEY });
      setFailed(({ [row.id]: _gone, ...rest }) => rest);
      setNotices((n) => ({ ...n, [row.id]: next.notice ?? "" }));
    } catch (e) {
      setFailed((f) => ({ ...f, [row.id]: e instanceof Error ? e.message : String(e) }));
      void client.invalidateQueries({ queryKey: QUERY_KEY });
    }
  }

  async function importLink(row: HarnessRow) {
    try {
      const next = await jsonFetch<HarnessRow>("/api/harnesses/import", {
        method: "POST",
        body: JSON.stringify({ harness: row.id }),
      });
      client.setQueryData<HarnessRow[]>(QUERY_KEY, (rows) => rows?.map((r) => (r.id === row.id ? next : r)));
      setFailed(({ [row.id]: _gone, ...rest }) => rest);
    } catch (e) {
      setFailed((f) => ({ ...f, [row.id]: e instanceof Error ? e.message : String(e) }));
    }
  }

  async function restart(row: HarnessRow) {
    try {
      await jsonFetch("/api/harnesses/restart", { method: "POST", body: JSON.stringify({ harness: row.id }) });
    } finally {
      void client.invalidateQueries({ queryKey: QUERY_KEY });
    }
  }

  if (!data) return <DelayedLoading delayMs={180} rows={5} />;
  const agy = data.find((row) => row.id === "agy");
  const hasAntigravity = data.some((row) => row.id === "antigravity");
  const installedApp = data.some((row) => row.id === "antigravity" && row.installed === true);
  const missingAgy = !agy || (installedApp && agy.cliGone && !agy.config.applied && !agy.config.error);
  const visible = data.filter((row) => (row.id !== "gemini") && !(hasAntigravity && row.id === "agy"))
    .flatMap((row) => row.id === "antigravity" && agy && !missingAgy ? [row, agy] : [row]);
  return (
    <>
      <div className={local.modelList}>
        {visible.map((row) => {
          // An agent with only its own models (Cursor CLI, Devin) picks among them, not OpenProgram's.
          const ownModels = row.gateway === false;
          const sourceAvailable = visible.some((source) => source.id === row.follow_cli_source && source.installed !== false && !source.cliGone);
          const followSource = ({ codex_cli: "Codex CLI", claude_code: "Claude Code", agy: "Antigravity CLI" } as Record<string, string>)[row.follow_cli_source ?? ""] ?? "CLI";
          const own: SimpleSelectOption = {
            value: "",
            label: row.id === "agy" && row.through
              ? text("Use Antigravity App gateway", "使用 Antigravity 桌面网关")
              : text("Client Default", "客户端默认"),
          };
          const modelField = row.fields.find((f) => f.key === "model");
          const beside = modelField?.withCatalog && modelField.options?.length
            ? [{ label: row.label, options: modelField.options }]
            : [];
          // A model the field already offers as its own (Grok's rows for the account it is signed in
          // to) is listed there alone, not again under its provider (magpie's picker folds them).
          const offered = new Set(beside.flatMap((g) => g.options.map((o) => o.value)));
          const through = offered.size
            ? groups
              .map((g) => ({ ...g, options: g.options.filter((o) => !offered.has(o.value)) }))
              .filter((g) => g.options.length > 0)
            : groups;
          const choices: SimpleSelectGroup[] = ownModels
            ? [{ label: row.label, options: modelField?.options ?? [] }]
            : [...beside, ...through];
          const known = choices.some((g) => g.options.some((o) => o.value === row.model));
          const options: (SimpleSelectOption | SimpleSelectGroup)[] = [own, ...choices];
          if (row.model && !known) options.push({ value: row.model, label: row.model });
          const sameModel: SimpleSelectOption = { value: "", label: text("Same Model", "同一模型") };
          const drift = row.config.applied && (row.config.drift.length > 0 || !!row.config.error);
          // off the gateway only the agent's own settings (kept fields) are left to pick
          const tiers = row.fields.filter((f) => f.quiet && (row.model || row.follow_cli_enabled || f.kept));
          const keychainUse = row.id === "zed"
            ? text("Zed reads its API key from the macOS keychain only. On, OpenProgram saves its own gateway key there as you connect Zed, and macOS may ask you to allow it. Off or disconnected, the key is taken out.",
              "Zed 只从 macOS 钥匙串读取 API 密钥。开启后，OpenProgram 会在你接入 Zed 时把自己的网关密钥存进去，macOS 可能会请你允许。关闭或断开 Zed 时，会把这个密钥取出。")
            : text("agy keeps its Google sign-in in the macOS keychain only. On, OpenProgram reads it as you turn this on and as you pick an account, and writes the account you pick; macOS may ask you to allow it. Off, the keychain isn't used.",
              "agy 的 Google 登录只保存在 macOS 钥匙串里。开启后，OpenProgram 只在你打开此项或选择账号时读取它，并写入你选的账号，macOS 可能会请你允许。关闭后不再使用钥匙串。");
          const tierRows = tiers.map((tier) => tier.multi ? (
            <SettingsRow key={tier.key} label={tier.label}>
              <MultiPick
                field={tier}
                value={row.tiers?.[tier.key] ?? ""}
                empty={text("Default", "默认")}
                label={(value) => {
                  const found = groups.flatMap((g) => g.options)
                    .find((o) => o.value === value.replace(/^openprogram\//, ""))?.label;
                  return typeof found === "string" ? found : value;
                }}
                onChange={(value) => void save(row, { tiers: { ...(row.tiers ?? {}), [tier.key]: value } })}
              />
            </SettingsRow>
          ) : (
            <SettingsRow key={tier.key} label={tier.label} description={tier.keychain ? keychainUse : undefined}>
              {tier.options ? (
                <OptionPick field={tier} value={row.tiers?.[tier.key] ?? ""} empty={text("Default", "默认")}
                  onChange={(value) => void save(row, { tiers: { ...(row.tiers ?? {}), [tier.key]: value } })} />
              ) : (
                <SimpleSelect
                  contentClassName={cn(local.modelMenu, "max-w-[min(480px,calc(100vw-24px))]")}
                  aria-label={tier.label}
                  value={row.tiers?.[tier.key] ?? ""}
                  onValueChange={(value) => void save(row, { tiers: { ...(row.tiers ?? {}), [tier.key]: value } })}
                  options={[tier.follows ? sameModel : {
                    value: "",
                    label: text("Client Default", "客户端默认"),
                  }, ...groups]}
                />
              )}
            </SettingsRow>
          ));
          const providerNotes = row.fields.filter((field) => field.key === "provider" && !field.quiet)
            .flatMap((field) => (field.options ?? []).map((option) => option.note).filter((note): note is string => Boolean(note)));
          const hasDetails = tierRows.length > 0 || row.id === "claude_code";
          const isExpanded = expanded === row.id;
          const missingSourceError = row.follow_cli_enabled && !sourceAvailable
            && row.follow_cli_error === `${row.follow_cli_source} is not installed`;
          const canFollow = typeof row.follow_cli_enabled === "boolean" && (row.follow_cli_enabled || sourceAvailable);
          const followLabel = row.follow_cli_enabled && !sourceAvailable
            ? text(`${followSource} not found`, `找不到 ${followSource}`)
            : text(`Follow ${followSource}`, `跟随 ${followSource}`);
          const restoreSignIn = Boolean(row.signIn) && row.config.applied;
          // Its files are on OpenProgram, but no pick here says so: the connection isn't recorded.
          const unrecorded = restoreSignIn && !row.model;
          // One quiet line under the name says where its model calls go, so the picker needs no prefix.
          const status = row.follow_cli_enabled ? (sourceAvailable ? text(`Following ${followSource}`, `跟随 ${followSource}`) : followLabel)
            : row.link ? (row.added ? text("Added", "已添加") : text("Not added yet", "尚未添加"))
            : row.switch ? (row.terminal ? text("Through OpenProgram", "通过 OpenProgram") : text("Uses its own account", "使用它自己的账号"))
            : unrecorded ? text("Through OpenProgram", "通过 OpenProgram")
            : row.model ? (ownModels ? text("Uses its own models", "使用它自己的模型") : text("Through OpenProgram", "通过 OpenProgram"))
            : row.through ? row.through
            : ownModels ? text("Uses its own models", "使用它自己的模型")
            : text("Uses its own account", "使用它自己的账号");
          const statusLine = row.restart ? `${status} · ${text("restart it to apply", "重启后生效")}` : status;
          const restoreLabel = text(`Restore ${row.signIn} Sign-In`, `恢复 ${row.signIn} 登录`);
          const signInNote = !row.signIn ? "" : unrecorded
            ? text(`${row.label}'s settings still point to OpenProgram, so it doesn't use your ${row.signIn} sign-in.`,
              `${row.label} 的设置仍指向 OpenProgram，因此没有使用你的 ${row.signIn} 登录。`)
            : row.config.applied ? "" : text(
              `While connected, ${row.label} runs on OpenProgram instead of your ${row.signIn} sign-in; choose Client Default here to get the sign-in back.`,
              `接入后，${row.label} 通过 OpenProgram 运行，不再使用你的 ${row.signIn} 登录；在这里选“客户端默认”即可恢复登录。`);
          const hasMenu = canFollow || hasDetails || row.restart || restoreSignIn;
          return (
            <Fragment key={row.id}>
            <div className={local.modelAgent}>
              <div className="grid grid-cols-[minmax(0,1fr)_240px_var(--ui-button-h-sm)] @max-[520px]:grid-cols-[minmax(0,1fr)_var(--ui-button-h-sm)] items-center gap-x-3 gap-y-2 py-2.5 pr-2.5 pl-[14px]">
                <div className={`${local.modelIdentity} flex items-center gap-2.5 min-w-0`}>
                  <ProviderIcon id={row.icon || row.id} size={20} />
                  <div className="flex min-w-0 flex-col gap-[2px]">
                    <div className="flex min-w-0 flex-wrap items-center gap-2">
                      <span className={local.agentName}>{row.label}</span>
                      {failed[row.id] ? (
                        <HoverTip label={failed[row.id]}>
                          <Badge variant="destructive" tabIndex={0}>{text("Not Saved", "未保存")}</Badge>
                        </HoverTip>
                      ) : drift ? (
                        <HoverTip label={row.config.error ?? `${row.config.path}: ${row.config.drift.join(", ")}`}>
                          <Badge variant="warning" tabIndex={0}>{text("Config Changed Elsewhere", "配置已在别处修改")}</Badge>
                        </HoverTip>
                      ) : row.cliGone ? (
                        <Badge variant="secondary">{text("Command Not Found", "找不到命令")}</Badge>
                      ) : null}
                    </div>
                    <div className={local.modelStatus}>{statusLine}</div>
                  </div>
                </div>
                <div className={local.modelPrimary}>
                  {row.link ? (
                    <Button variant="elevated" size="sm" onClick={() => void importLink(row)}>
                      {text(`Add in ${row.label}`, `在 ${row.label} 中添加`)}
                    </Button>
                  ) : row.switch ? (
                    <div className={local.modelSwitch}>
                      {text("Through OpenProgram", "通过 OpenProgram")}
                      <Switch checked={row.terminal} aria-label={text(`${row.label} through OpenProgram`, `${row.label} 通过 OpenProgram`)} onCheckedChange={(terminal) => void save(row, { terminal })} />
                    </div>
                  ) : (
                    <div className={`${local.modelPicker} flex flex-col gap-1`}>
                      <SimpleSelect
                        contentClassName={cn(local.modelMenu, "max-w-[min(480px,calc(100vw-24px))]")}
                        aria-label={text(`${row.label} models`, `${row.label} 模型`)}
                        value={row.model}
                        disabled={row.follow_cli_enabled === true}
                        onValueChange={(model) => void save(row, { model })}
                        options={options}
                      />
                    </div>
                  )}
                  {!row.config.applied && providerNotes.length > 0 && (() => {
                    const noteOpen = Boolean(openNotes[row.id]);
                    return (
                      <div className={local.providerNote}>
                        <Button
                          type="button"
                          variant="ghost"
                          size="xs"
                          aria-expanded={noteOpen}
                          className="px-0 has-data-[icon=inline-start]:pl-0 text-text-secondary hover:bg-transparent hover:text-text-primary aria-expanded:bg-transparent aria-expanded:text-text-primary dark:hover:bg-transparent"
                          onClick={() => setOpenNotes((n) => ({ ...n, [row.id]: !noteOpen }))}
                        >
                          <ChevronRight data-icon="inline-start" className={cn("op-disclosure-chev", noteOpen && "rotate-90")} aria-hidden="true" />
                          {text("Connection details", "接入说明")}
                        </Button>
                        <MotionDrawer open={noteOpen} slidePx={4} scaleFrom={0.99} innerClassName="pt-1 flex flex-col gap-1">
                          {providerNotes.map((note) => <FieldDescription key={note}>{note}</FieldDescription>)}
                        </MotionDrawer>
                      </div>
                    );
                  })()}
                </div>
                <div className={`${local.modelMore} flex justify-end`}>
                  {hasMenu && (
                    <DropdownMenu>
                      <DropdownMenuTrigger asChild>
                        <Button variant="ghost" size="icon-sm" aria-label={text(`${row.label} options`, `${row.label} 选项`)}>
                          <MoreHorizontalIcon />
                        </Button>
                      </DropdownMenuTrigger>
                      <DropdownMenuContent align="end" className={MENU_PANEL}>
                        {canFollow && (
                          <DropdownMenuItem
                            className={cn(itemCls(false), MENU_ITEM_STATES)}
                            aria-label={text(`${row.label} follows ${followSource}`, `${row.label} 跟随 ${followSource}`)}
                            onSelect={() => void save(row, { follow_cli_enabled: !row.follow_cli_enabled })}
                          >
                            <MenuRow label={followLabel} checked={row.follow_cli_enabled === true} />
                          </DropdownMenuItem>
                        )}
                        {hasDetails && (
                          <DropdownMenuItem className={cn(itemCls(false), MENU_ITEM_STATES)} onSelect={() => setExpanded(isExpanded ? null : row.id)}>
                            <MenuRow label={isExpanded ? text("Hide Advanced", "收起高级设置") : text("Advanced", "高级设置")} />
                          </DropdownMenuItem>
                        )}
                        {restoreSignIn && (
                          <DropdownMenuItem className={cn(itemCls(false), MENU_ITEM_STATES)} onSelect={() => void save(row, { restore_sign_in: true })}>
                            <MenuRow label={restoreLabel} />
                          </DropdownMenuItem>
                        )}
                        {row.restart && (
                          <DropdownMenuItem className={cn(itemCls(false), MENU_ITEM_STATES)} onSelect={() => void restart(row)}>
                            <MenuRow label={text(`Restart ${row.label}`, `重启 ${row.label}`)} />
                          </DropdownMenuItem>
                        )}
                      </DropdownMenuContent>
                    </DropdownMenu>
                  )}
                </div>
              </div>
              {row.follow_cli_error && !missingSourceError && (
                <FieldDescription className="mt-0 mr-[14px] mb-3 ml-[44px] @max-[520px]:ml-[14px]" role="status">
                  {text("Follow failed", "跟随失败")}：{text(row.follow_cli_error, row.follow_cli_error_zh || row.follow_cli_error)}
                </FieldDescription>
              )}
              {signInNote && (
                <div className="mt-0 mr-[14px] mb-3 ml-[44px] flex flex-wrap items-center gap-2 @max-[520px]:ml-[14px]">
                  <FieldDescription>{signInNote}</FieldDescription>
                  {unrecorded && <Button variant="elevated" size="xs" onClick={() => void save(row, { restore_sign_in: true })}>{restoreLabel}</Button>}
                </div>
              )}
              {notices[row.id] && <FieldDescription className="mt-0 mr-[14px] mb-3 ml-[44px] @max-[520px]:ml-[14px]">{notices[row.id]}</FieldDescription>}
              {row.startNotice && <FieldDescription className="mt-0 mr-[14px] mb-3 ml-[44px] @max-[520px]:ml-[14px]">{row.startNotice}</FieldDescription>}
              {hasDetails && (
                <MotionDrawer open={isExpanded} id={`harness-details-${row.id}`} slidePx={6} scaleFrom={0.99}>
                  <div className={`${local.modelDetails} pt-0 pr-[14px] pb-[14px] pl-[44px] @max-[520px]:pl-[14px]`}>
                    <div className={`${local.modelRows} mt-1 flex flex-col`}>
                      {row.id === "claude_code" && <ClaudePlanSignIn />}
                      {(!row.switch || row.terminal) && tierRows}
                    </div>
                  </div>
                </MotionDrawer>
              )}
            </div>
            {row.id === "antigravity" && row.installed === true && missingAgy && (
              <div className={local.modelAgent}>
                <div className="grid grid-cols-[minmax(0,1fr)_240px_var(--ui-button-h-sm)] @max-[520px]:grid-cols-[minmax(0,1fr)_var(--ui-button-h-sm)] items-center gap-x-3 gap-y-2 py-2.5 pr-2.5 pl-[14px]">
                  <div className={`${local.modelIdentity} flex items-center gap-2.5 min-w-0`}>
                    <ProviderIcon id="antigravity-color" size={20} />
                    <div className="flex min-w-0 flex-col gap-[2px]">
                      {/* one language: a product's name */}
                      <span className={local.agentName}>Antigravity CLI (agy)</span>
                      <div className={local.modelStatus}>{text("Not installed", "未安装")}</div>
                    </div>
                  </div>
                </div>
              </div>
            )}
            </Fragment>
          );
        })}
      </div>
    </>
  );
}

function ClaudePlanSignIn() {
  const { text } = useTranslation();
  const client = useQueryClient();
  const [waiting, setWaiting] = useState(false);
  const [result, setResult] = useState("");
  async function signIn() {
    setWaiting(true);
    setResult("");
    try {
      await jsonFetch("/api/harnesses/claude-code/sign-in", { method: "POST" });
      setResult(text("Signed in to Claude Code.", "已登录 Claude Code。"));
      void client.invalidateQueries({ queryKey: ["harnesses"] });
    } catch (error) {
      const code = error instanceof HttpError ? error.code : "";
      setResult(code === "not_installed" ? text("Install Claude Code first.", "请先安装 Claude Code。")
        : code === "local_owner_required" ? text("Sign in from OpenProgram on this computer.", "请在本机打开 OpenProgram 登录。")
        : code === "sign_in_in_progress" ? text("A sign-in is already open.", "已有登录正在进行。")
        : code === "sign_in_timeout" ? text("Sign-in timed out. Try again or run claude auth login in a terminal.", "登录超时。请重试，或在终端运行 claude auth login。")
        : text("Claude Code could not finish sign-in. Try again or run claude auth login in a terminal.", "Claude Code 未完成登录。请重试，或在终端运行 claude auth login。"));
    } finally {
      setWaiting(false);
    }
  }
  return (
    <>
      <SettingsRow label={text("Claude Subscription", "Claude 订阅")}>
        <Button variant="elevated" size="sm" disabled={waiting} onClick={() => void signIn()}>
          {waiting ? text("Waiting for browser…", "等待浏览器授权…") : text("Sign In", "登录")}
        </Button>
      </SettingsRow>
      {(waiting || result) && <FieldDescription role="status">{waiting
        ? text("Finish signing in in the browser Claude Code opens.", "请在 Claude Code 打开的浏览器中完成登录。")
        : result}</FieldDescription>}
    </>
  );
}

/** Choices with explanations keep each explanation next to its option. */
function OptionPick({ field, value, empty, onChange }: {
  field: AgentField; value: string; empty: string; onChange: (value: string) => void;
}) {
  const options = [{ value: "", label: empty }, ...(field.options ?? [])];
  const selected = options.find((option) => option.value === value);
  return (
    <DropdownMenu>
      <DropdownMenuTrigger aria-label={field.label} className={cn(SELECT_TRIGGER, local.optionTrigger, "w-full max-w-48 min-w-0")} data-size="default">
        <span className="truncate">{selected?.label ?? value}</span><ChevronDownIcon className="pointer-events-none size-4 text-text-muted" />
      </DropdownMenuTrigger>
      <DropdownMenuContent align="start" className={cn(MENU_PANEL, local.modelMenu, "max-w-[min(480px,calc(100vw-24px))]")}>
        <div className={GROUP_LABEL}>{field.label}</div>
        {options.map((option) => (
          <DropdownMenuItem key={option.value} className={cn(itemCls(false), MENU_ITEM_STATES)} onSelect={() => onChange(option.value)}>
            <div className="min-w-0 max-w-[380px]">
              <MenuRow label={typeof option.label === "string" ? option.label : option.value} checked={option.value === value} />
              {"note" in option && option.note && <span className={local.optionNote}>{option.note}</span>}
            </div>
          </DropdownMenuItem>
        ))}
      </DropdownMenuContent>
    </DropdownMenu>
  );
}

/** A field picked several at once (Kimi Code's subagent pool): a menu of
 *  checks that stays open, its value the picks one per line. */
function MultiPick({ field, value, empty, label, onChange }: {
  field: AgentField;
  value: string;
  empty: string;
  label: (value: string) => string;
  onChange: (value: string) => void;
}) {
  const picked = value.split("\n").filter(Boolean);
  const toggle = (choice: string) =>
    onChange((picked.includes(choice) ? picked.filter((c) => c !== choice) : [...picked, choice]).join("\n"));
  return (
    <DropdownMenu>
      <DropdownMenuTrigger aria-label={field.label} className={cn(SELECT_TRIGGER, local.optionTrigger, "w-full max-w-48 min-w-0")} data-size="default">
        <span className="truncate">{picked.length ? picked.map(label).join(", ") : empty}</span>
        <ChevronDownIcon className="pointer-events-none size-4 text-text-muted" />
      </DropdownMenuTrigger>
      <DropdownMenuContent align="start" className={cn(MENU_PANEL, local.modelMenu, "max-w-[min(480px,calc(100vw-24px))]")}>
        <div className={GROUP_LABEL}>{field.label}</div>
        {(field.options ?? []).map((option) => (
          <DropdownMenuItem
            key={option.value}
            className={cn(itemCls(false), MENU_ITEM_STATES)}
            // several are picked: the menu stays open
            onSelect={(e) => { e.preventDefault(); toggle(option.value); }}
          >
            <div className="min-w-0 max-w-[380px]">
              <MenuRow label={typeof option.label === "string" ? option.label : option.value} checked={picked.includes(option.value)} />
              {option.note && <span className={local.optionNote}>{option.note}</span>}
            </div>
          </DropdownMenuItem>
        ))}
      </DropdownMenuContent>
    </DropdownMenu>
  );
}
