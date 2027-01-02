"use client";

/**
 * Devices — My devices: the person's own computers and phones, which all open
 * one another (``lib/my-devices``), each on one line (``devices/paired-lines``).
 * Below it what is connected to this computer alone (SSH servers, Docker, a
 * device paired for it only), the development versions and the browsers. What
 * the list has to ask or tell stands above it (``devices/my-devices-notices``).
 * One Add device
 * button asks what the device is and then one thing (``devices/add-device-dialog``);
 * the ways in are switched below (``devices/access-section``).
 *
 * This computer's row opens the unified Settings -> Permissions page
 * (``settings/permissions``), where OS grants and paired-device access live. Each
 * other row's menu edits, tests,
 * switches off or removes a computer, or renames or revokes a phone or browser.
 * Same registry as ``openprogram machines``; every change is broadcast so
 * open composers refresh their picker.
 */
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useRouter } from "next/navigation";
import { useCallback, useEffect, useMemo, useState } from "react";
import { ChevronRight, Globe, Monitor, MoreHorizontal, Smartphone } from "lucide-react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { confirmAction } from "@/components/ui/confirm-dialog";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Input } from "@/components/ui/input";
import { MenuRow, type MenuGlyph } from "@/components/ui/menu/menu-parts";
import { MENU_ITEM_STATES, MENU_PANEL, MENU_SEPARATOR, itemCls } from "@/components/ui/menu/menu-styles";
import { cn } from "@/lib/utils";
import { MachineIcon } from "@/components/machines/machine-icon";
import { showToast } from "@/lib/format-utils/toast";
import { useTranslation } from "@/lib/i18n";
import { agoText } from "@/lib/i18n/format";
import { jsonFetch } from "@/lib/net/fetch-client";
import { wsRequest } from "@/lib/net/ws/ws-request";
import { systemAccessQuery } from "@/lib/settings/system-page-queries";
import {
  LOCAL_ID,
  connectionSummary,
  ensureMachines,
  hasUnknownConnection,
  isRemoteOpenProgram,
  useMachines,
  type MachineInfo,
} from "@/lib/machines/store";
import { SettingsPage, SettingsSection } from "./settings-ui";
import { AccessSection, host as extractHost, useWays } from "./devices/access-section";
import { AddDeviceDialog } from "./devices/add-device-dialog";
import { CHANGE_WAIT_MS, machineRequest, readPairedDevices, SAVE_WAIT_MS, TEST_WAIT_MS, type PairedDevice, type Text } from "./devices/device-requests";
import { SameSetupSection } from "./devices/same-setup-section";
import { ManualDeviceDialog } from "./devices/manual-device-dialog";
import { MyDevicesNotices } from "./devices/my-devices-notices";
import { pairedLines, type PairedLine } from "./devices/paired-lines";
import { RemoveDeviceDialog } from "./devices/remove-device-dialog";
import {
  deviceName, editMyDevices, nameList, useMyDevices, type MyDevice, type MyDevicesEdit,
} from "@/lib/my-devices/store";
import { openPermissionsSettings } from "@/lib/access/open-permissions-settings";
import { invalidate } from "@/lib/prefs/settings-cache";
import type { DetectedPaired, DetectedPayload } from "@/lib/settings/provider-status.generated";
import { CATALOGUE_URL, DETECTED_URL } from "./providers/add/data";
import { STATUS_URL } from "./providers/status/use-provider-status";
import { refreshAgentChip } from "./providers/types";
import { permissionsReady, switchable } from "./devices/this-computer-dialog";

export function summary(machine: MachineInfo, kinds: ReturnType<typeof useMachines.getState>["kinds"], locale: string, text: Text): string {
  if (machine.id === LOCAL_ID) return text("Runs your conversations", "运行你的对话");
  if (isRemoteOpenProgram(machine)) {
    const rawWhere = machine.connection?.where?.trim() || "";
    const endpoint = rawWhere ? extractHost(rawWhere) : machine.id.slice(0, 8);
    return endpoint
      ? text(`Another OpenProgram · ${endpoint} · its projects are in your sidebar`, `另一台 OpenProgram · ${endpoint} · 它的项目在侧边栏里`)
      : text("Another OpenProgram · its projects are in your sidebar", "另一台 OpenProgram · 它的项目在侧边栏里");
  }
  return machine.connection ? connectionSummary(machine.connection, kinds, locale) : "";
}

/** Build per-device summary lines, appending a short ID suffix whenever two
 *  devices share the exact same display name and base summary. */
export function machineSummaries(
  items: readonly MachineInfo[],
  kinds: ReturnType<typeof useMachines.getState>["kinds"],
  locale: string,
  text: Text,
): Map<string, string> {
  const baseById = new Map<string, string>();
  const keyCounts = new Map<string, number>();
  for (const machine of items) {
    const base = summary(machine, kinds, locale, text);
    baseById.set(machine.id, base);
    if (machine.id !== LOCAL_ID) {
      const key = `${machine.name.trim().toLowerCase()}|${base.trim().toLowerCase()}`;
      keyCounts.set(key, (keyCounts.get(key) ?? 0) + 1);
    }
  }
  const result = new Map<string, string>();
  for (const machine of items) {
    const base = baseById.get(machine.id) ?? "";
    if (machine.id === LOCAL_ID) {
      result.set(machine.id, base);
      continue;
    }
    const key = `${machine.name.trim().toLowerCase()}|${base.trim().toLowerCase()}`;
    const duplicate = (keyCounts.get(key) ?? 0) > 1;
    const shortId = machine.id.slice(0, 8);
    result.set(machine.id, duplicate && shortId ? (base ? `${base} · #${shortId}` : `#${shortId}`) : base);
  }
  return result;
}

function stateText(machine: MachineInfo, text: Text): string {
  if (machine.enabled === false) return text("Off", "已关闭");
  const state = machine.status?.state;
  if (state === "connected") return text("Online", "在线");
  if (state === "error") return text("Can't reach it", "连不上");
  return "";
}

/** Concise localized diagnostic subtitle when a machine is in error state. */
function statusErrorDetail(machine: MachineInfo, locale: string, text: Text): string {
  if (machine.enabled === false || machine.status?.state !== "error") return "";
  const raw = (locale === "zh" ? machine.status.message_zh : undefined) || machine.status.message || "";
  const message = raw.trim();
  if (!message) return "";
  const where = machine.connection?.where?.trim() || "";
  const isTsNet = isRemoteOpenProgram(machine) && (
    extractHost(where).toLowerCase().endsWith(".ts.net") || /\.ts\.net\b/i.test(message)
  );
  const isConnectOrTls = /(ConnectError|ConnectTimeout|ProxyError|SSLError|SSLEOFError|TLS|SSL|EOF|timed out|refused|gaierror|nodename|DNS)/i.test(message);
  if (isTsNet && isConnectOrTls && !/Anywhere|任何地方|proxy|VPN|代理/i.test(message)) {
    return text(
      `${message} — Check Anywhere on that computer and proxy/VPN access for *.ts.net.`,
      `${message} — 请确认对方电脑已开启“任何地方”，并检查当前网络的 *.ts.net 代理或 VPN。`,
    );
  }
  return message;
}

/** A device of the list that cannot be opened from here: what to do about it. */
function reachText(device: MyDevice | undefined, name: string, text: Text): string {
  if (device?.reach === "started_again") {
    return text(`${name} has left your devices. Pair it again or remove it.`, `${name} 已离开你的设备，请重新配对或移除。`);
  }
  if (device?.reach === "none") {
    // Over https it is reached from anywhere, so nothing there is to be switched on.
    if (device.ways?.some((way) => way.url.startsWith("https:"))) {
      return text(`${name} is off or cannot be reached now.`, `${name} 没开，或现在连不上。`);
    }
    return text(`Not reachable from here. Turn on Anywhere on ${name}.`, `从这里连不上。请在 ${name} 上打开“任何地方”。`);
  }
  return "";
}

/** The name a pairing gets by itself: "OpenProgram on Omen", "OpenProgram app on iPhone". */
const AUTOMATIC_LABEL = /^OpenProgram (?:app )?on /;

function RowMenu({ children, label }: { children: React.ReactNode; label: string }) {
  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <Button variant="ghost" size="icon-sm" aria-label={label}>
          <MoreHorizontal className="size-4" />
        </Button>
      </DropdownMenuTrigger>
      <DropdownMenuContent align="end" sideOffset={4} className={cn(MENU_PANEL, "min-w-[170px] text-text-primary")}>
        {children}
      </DropdownMenuContent>
    </DropdownMenu>
  );
}

function Item({ glyph, label, danger = false, onSelect }: { glyph: MenuGlyph; label: string; danger?: boolean; onSelect: () => void }) {
  return (
    <DropdownMenuItem className={cn(itemCls(false, danger), MENU_ITEM_STATES)} onSelect={onSelect}>
      <MenuRow glyph={glyph} label={label} danger={danger} />
    </DropdownMenuItem>
  );
}

export function MachinesSettings() {
  const { text, locale } = useTranslation();
  const router = useRouter();
  const queryClient = useQueryClient();
  const items = useMachines((s) => s.items);
  const kinds = useMachines((s) => s.kinds);
  const loaded = useMachines((s) => s.loaded);
  const access = useQuery(systemAccessQuery);
  const [ways, changeWays] = useWays();
  const [phones, setPhones] = useState<{ devices: PairedDevice[]; current: string | null } | null>(null);
  const [pairedModels, setPairedModels] = useState<Map<string, DetectedPaired>>(new Map());
  const [status, setStatus] = useState<Record<string, { ok: boolean; msg: string }>>({});
  const [adding, setAdding] = useState(false);
  const [manual, setManual] = useState<MachineInfo | null | undefined>(undefined);
  const [renaming, setRenaming] = useState<{ line: PairedLine; label: string } | null>(null);
  const [removing, setRemoving] = useState<{ device: MyDevice; line?: PairedLine } | null>(null);
  const my = useMyDevices();
  const paired = useMemo(() => pairedLines(phones?.devices ?? [], items, my.devices), [phones, items, my.devices]);

  const readPhones = useCallback(() => readPairedDevices().then(setPhones).catch(() => {}), []);
  const readPairedModels = useCallback(() => {
    void jsonFetch<DetectedPayload>(DETECTED_URL)
      .then((data) => {
        const map = new Map<string, DetectedPaired>();
        for (const row of data?.paired ?? []) map.set(row.machine_id, row);
        setPairedModels(map);
      })
      .catch(() => {});
  }, []);

  // The kept list shows at once; this reads it again behind (the store
  // retries a read that gets no answer).
  useEffect(() => {
    void ensureMachines(true);
    readPairedModels();
  }, [readPairedModels]);
  // A device that joined or was removed changes the pairings too.
  useEffect(() => void readPhones(), [my.devices, readPhones]);

  function note(id: string, ok: boolean, msg: string) {
    setStatus((s) => ({ ...s, [id]: { ok, msg } }));
  }

  /** Each conversation gets its own instance there, which switching it off or removing it deletes. */
  function perConversation(machine: MachineInfo): boolean {
    return machine.shell?.instance_scope === "conversation";
  }

  async function setEnabled(machine: MachineInfo, enabled: boolean) {
    const res = await machineRequest("set_machine_enabled", { id: machine.id, enabled }, text);
    if (!res.ok) note(machine.id, false, res.error || "");
  }

  async function edit(change: MyDevicesEdit): Promise<boolean> {
    const problem = await editMyDevices(change, text);
    if (problem) showToast(problem, { tone: "error" });
    return !problem;
  }

  /** From all my devices. A pairing that only says it is that device ends with it. */
  async function removeMine(device: MyDevice, line: PairedLine | undefined, lost: boolean, also: string[]) {
    setRemoving(null);
    for (const key of [device.key, ...also]) {
      if (!(await edit({ do: "remove", key, ...(lost ? { lost } : {}) }))) return;
    }
    const said = line?.filter((row) => !device.row_ids?.includes(row.id)) ?? [];
    if (said.length) await signOut(said);
  }

  async function startAgain() {
    const others = [
      ...my.devices.filter((device) => device.in && !device.here).map((device) => device.name),
      ...paired.browsers.map((line) => line[0].label),
    ];
    if (await confirmAction({
      title: text("Start again from this computer?", "从这台电脑重新开始？"),
      description: text(
        `${others.length ? `${nameList(others, text)} can no longer open it and must be paired again. ` : ""}Its chats and files stay.`,
        `${others.length ? `${nameList(others, text)} 将不能再打开它，需要重新配对。` : ""}它的对话和文件都会保留。`,
      ),
      confirmLabel: text("Start again", "重新开始"),
      destructive: true,
    })) await edit({ do: "start_again" });
  }

  /** `opens`: what lets this computer open ours too, which goes with it. */
  async function remove(machine: MachineInfo, opens?: PairedLine) {
    if (!(await confirmAction({
      title: text(`Remove "${machine.name}"?`, `删除“${machine.name}”？`),
      description: perConversation(machine)
        ? text(
          "Conversations and agents can no longer use it. Each conversation's container on it is removed, with its files.",
          "对话和 Agent 将不能再使用它。每个对话在它上面的容器会被删除，连同其中的文件。",
        )
        : isRemoteOpenProgram(machine)
          ? opens
            ? text(
              "Conversations and agents can no longer use it or its models, and it can no longer open this computer. Nothing on that device is deleted.",
              "对话和 Agent 将不能再使用它和它的模型，它也不能再打开这台电脑。那台设备上的内容不会被删除。",
            )
            : text(
              "Conversations and agents can no longer use it or its models. Nothing on that device is deleted.",
              "对话和 Agent 将不能再使用它和它的模型。那台设备上的内容不会被删除。",
            )
          : text(
            "Conversations and agents can no longer use it. Nothing on that device is deleted.",
            "对话和 Agent 将不能再使用它。那台设备上的内容不会被删除。",
          ),
      confirmLabel: text("Remove", "删除"),
      destructive: true,
    }))) return;
    note(machine.id, true, text("Removing…", "正在删除…"));
    const res = await machineRequest(
      "delete_machine", { id: machine.id }, text, isRemoteOpenProgram(machine) ? SAVE_WAIT_MS : CHANGE_WAIT_MS,
    );
    if (!res.ok) {
      note(machine.id, false, res.error || "");
      return;
    }
    setStatus(({ [machine.id]: _removed, ...rest }) => rest);
    if (res.note === "still_listed") {
      showToast(text(
        `Could not check whether ${machine.name} still lists this computer.`,
        `无法确认 ${machine.name} 那里是否仍列着这台电脑。`,
      ), { tone: "warn", duration: 8000 });
    }
    if (opens) await signOut(opens);
  }

  async function connectModelsOf(machine: MachineInfo) {
    note(machine.id, true, text("Connecting models…", "正在接入模型…"));
    try {
      const res = await jsonFetch<{
        ok?: boolean;
        id?: string;
        fetched?: number;
        added?: number;
        error?: string;
        fetch_error?: string;
      }>("/api/providers/remote-machine", {
        method: "POST",
        body: JSON.stringify({ machine_id: machine.id }),
      });
      if (!res?.ok || !res.id) {
        note(machine.id, false, res?.error || text("Could not connect its models.", "无法接入这台电脑的模型。"));
        return;
      }
      invalidate(STATUS_URL);
      invalidate(DETECTED_URL);
      invalidate(CATALOGUE_URL);
      void queryClient.invalidateQueries({ queryKey: ["models-enabled"] });
      refreshAgentChip();
      readPairedModels();
      if (res.fetch_error) {
        note(machine.id, false, res.fetch_error);
      } else {
        note(
          machine.id,
          true,
          text(
            `Models connected (${res.fetched ?? 0} available).`,
            `已接入模型（可用 ${res.fetched ?? 0} 个）。`,
          ),
        );
      }
    } catch (e) {
      note(machine.id, false, e instanceof Error ? e.message : text("Could not connect its models.", "无法接入这台电脑的模型。"));
    }
  }

  async function test(machine: MachineInfo) {
    note(machine.id, true, text("Testing…", "测试中…"));
    const res = await wsRequest<{ id: string; ok: boolean; message: string }>(
      "test_machine", { id: machine.id }, "machine_test", (d) => d?.id === machine.id, TEST_WAIT_MS, { requestId: true },
    ).catch(() => null);
    if (!res) note(machine.id, false, text("The worker did not answer.", "后台没有响应。"));
    else note(machine.id, res.ok, res.message);
  }

  /** End every credential of a line; this page's own last, as it can end no other after that. */
  async function signOut(line: PairedLine) {
    const current = phones?.current;
    for (const device of [...line].sort((a, b) => Number(a.id === current) - Number(b.id === current))) {
      await jsonFetch(`/api/auth/devices/${encodeURIComponent(device.id)}`, { method: "DELETE" }).catch(() => {});
    }
    await readPhones();
  }

  async function revoke(line: PairedLine, name = line[0].label) {
    const ok = await confirmAction({
      title: text(`Revoke "${name}"?`, `吊销“${name}”？`),
      description: text("It is signed out at once and must be added again to come back.", "它会立即退出，之后要重新添加才能再连接。"),
      confirmLabel: text("Revoke", "吊销"),
      destructive: true,
    });
    if (ok) await signOut(line);
  }

  async function removeOthers(line: PairedLine) {
    const others = line.filter((device) => device.id !== phones?.current);
    const ok = await confirmAction({
      title: text(`Remove the other ${others.length} "${line[0].label}"?`, `删除另外 ${others.length} 个“${line[0].label}”？`),
      description: text("They are signed out at once and must be added again to come back.", "它们会立即退出，之后要重新添加才能再连接。"),
      confirmLabel: text("Remove", "删除"),
      destructive: true,
    });
    if (ok) await signOut(others);
  }

  async function removeAll(line: PairedLine) {
    const here = line.some((device) => device.id === phones?.current);
    const ok = await confirmAction({
      title: text(`Remove all ${line.length} "${line[0].label}"?`, `删除全部 ${line.length} 个“${line[0].label}”？`),
      description: here
        ? text(
          "They are signed out at once and must be added again to come back. The browser you are using is one of them.",
          "它们会立即退出，之后要重新添加才能再连接。你正在用的浏览器也在其中。",
        )
        : text("They are signed out at once and must be added again to come back.", "它们会立即退出，之后要重新添加才能再连接。"),
      confirmLabel: text("Remove all", "全部删除"),
      destructive: true,
    });
    if (ok) await signOut(line);
  }

  async function rename() {
    if (renaming?.label.trim()) {
      for (const device of renaming.line) {
        await jsonFetch(`/api/auth/devices/${encodeURIComponent(device.id)}`, {
          method: "PATCH",
          body: JSON.stringify({ label: renaming.label.trim() }),
        }).catch(() => {});
      }
      await readPhones();
    }
    setRenaming(null);
  }

  const ready = permissionsReady(access.data?.capabilities);
  const missing = switchable(access.data?.capabilities ?? []).filter((row) => row.status !== "granted").length;
  const summaries = useMemo(() => machineSummaries(items, kinds, locale, text), [items, kinds, locale, text]);
  // The development version keeps no list. A paired browser sees it and changes nothing in it.
  const keepsList = my.devices.some((device) => device.here);
  const decides = !phones?.current;
  const ofMachine = (machine: MachineInfo) => my.devices.find((device) => device.machine_id === machine.id);
  const ofLine = (line: PairedLine) => my.devices.find((device) => line.some((row) => device.row_ids?.includes(row.id)));

  /** What a computer or phone outside the list needs to come in; nothing for one that is not the person's. */
  function joinText(known: MyDevice | undefined, line: PairedLine | undefined, name: string): string {
    return !keepsList || known || line?.some((row) => row.mine === false) ? "" : text(
      `Update OpenProgram on ${name} and open it once, and it can join your devices.`,
      `更新 ${name} 上的 OpenProgram 并打开一次，它就能加入你的设备。`,
    );
  }

  /** ``profile``: of a development version or another profile, which stays apart. */
  function joinItem(known: MyDevice | undefined, profile: string | undefined) {
    return known && !known.in && !profile && keepsList && decides ? (
      <Item glyph="add-circle" label={text("Add to my devices", "加入我的设备")} onSelect={() => void edit({ do: "add", key: known.key })} />
    ) : null;
  }

  /** A device of the list that is connected here in no way (yet). */
  function listedRow(device: MyDevice) {
    const Icon = device.kind === "computer" ? Monitor : Smartphone;
    return (
      <div key={device.key} className="flex min-w-0 items-center gap-3 py-4" data-my-device={device.name}>
        <Icon className="size-5 shrink-0 text-text-muted" aria-hidden="true" />
        <div className="flex min-w-0 flex-1 flex-col gap-0.5">
          <span className="truncate text-fs-base font-medium text-text-primary">{device.name}</span>
          <span className="text-fs-sm text-text-muted [overflow-wrap:anywhere]">
            {reachText(device, device.name, text) || (device.added
              ? text(`Added on ${deviceName(my.devices, device.added.on, text)}`, `在 ${deviceName(my.devices, device.added.on, text)} 上添加`)
              : text("Not connected yet", "还没有连接过"))}
          </span>
        </div>
        {decides ? (
          <RowMenu label={text("More", "更多")}>
            <Item glyph="trash-bin-trash" danger label={text("Remove", "移除")} onSelect={() => setRemoving({ device })} />
          </RowMenu>
        ) : null}
      </div>
    );
  }

  function pairedRow(line: PairedLine) {
    const device = line[0];
    const browser = device.kind === "browser";
    const known = ofLine(line);
    const mine = known?.in ? known : undefined;
    const name = keepsList ? device.label.replace(AUTOMATIC_LABEL, "") : device.label;
    const join = browser || device.profile ? "" : joinText(known, line, name);
    const several = browser && line.length > 1;
    const Icon = browser ? Globe : device.kind === "computer" ? Monitor : Smartphone;
    const used = agoText(text, device.last_used_at);
    return (
      <div key={device.id} className="flex min-w-0 items-center gap-3 py-4" data-paired-device={device.id}>
        <Icon className="size-5 shrink-0 text-text-muted" aria-hidden="true" />
        <div className="flex min-w-0 flex-1 flex-col gap-0.5">
          {renaming?.line.some((d) => d.id === device.id) ? (
            <Input
              autoFocus
              value={renaming.label}
              maxLength={64}
              aria-label={text("Name", "名称")}
              onChange={(event) => setRenaming({ line, label: event.target.value })}
              onBlur={() => void rename()}
              onKeyDown={(event) => {
                if (event.key === "Enter") void rename();
                if (event.key === "Escape") setRenaming(null);
              }}
            />
          ) : (
            <div className="flex min-w-0 items-center gap-2 text-fs-base font-medium text-text-primary">
              <span className="truncate">{name}</span>
              {line.some((d) => d.id === phones?.current) ? (
                <Badge variant="secondary">{text("This device", "当前设备")}</Badge>
              ) : null}
            </div>
          )}
          <div className="truncate text-fs-sm text-text-muted">
            {several
              ? text(`${line.length} with this name · used ${used}`, `${line.length} 个同名 · ${used}使用过`)
              : text(`Opens this computer · used ${used}`, `打开这台电脑 · ${used}使用过`)}
          </div>
          {join ? <div className="text-fs-xs text-text-muted [overflow-wrap:anywhere]">{join}</div> : null}
        </div>
        <div className="ml-auto flex shrink-0 items-center gap-2">
          <RowMenu label={text("More", "更多")}>
            {several ? (
              <>
                {line.some((d) => d.id === phones?.current) ? (
                  <Item glyph="trash-bin-trash" danger label={text("Remove all but this one", "删除其他的")} onSelect={() => void removeOthers(line)} />
                ) : null}
                <Item glyph="trash-bin-trash" danger label={text("Remove all", "全部删除")} onSelect={() => void removeAll(line)} />
              </>
            ) : (
              <>
                <Item glyph="pen" label={text("Rename", "改名")} onSelect={() => setRenaming({ line, label: device.label })} />
                {joinItem(known, device.profile)}
                {mine && !decides ? null : (
                  <>
                    <DropdownMenuSeparator className={MENU_SEPARATOR} />
                    {mine
                      ? <Item glyph="trash-bin-trash" danger label={text("Remove", "移除")} onSelect={() => setRemoving({ device: { ...mine, name }, line })} />
                      : <Item glyph="trash-bin-trash" danger label={text("Revoke", "吊销")} onSelect={() => void revoke(line, name)} />}
                  </>
                )}
              </>
            )}
          </RowMenu>
        </div>
      </div>
    );
  }

  function machineRow(machine: MachineInfo) {
    const local = machine.id === LOCAL_ID;
    const off = machine.enabled === false;
    const found = machine.discovered === true;
    const st = status[machine.id];
    const state = stateText(machine, text);
    const opens = paired.machines.get(machine.id);
    const known = ofMachine(machine);
    const mine = known?.in ? known : undefined;
    const here = local ? my.devices.find((device) => device.here) : undefined;
    const where = summaries.get(machine.id) ?? summary(machine, kinds, locale, text);
    const line = here ? `${here.name} · ${where}` : opens && !mine ? text(`${where} · opens this computer too`, `${where} · 也能打开这台电脑`) : where;
    const problem = reachText(mine, machine.name, text);
    const join = isRemoteOpenProgram(machine) && !machine.host_profile ? joinText(known, opens, machine.name) : "";
    const statusDetail = !st ? statusErrorDetail(machine, locale, text) : "";
    const machineBody = (
      <>
        <MachineIcon machine={machine} size={20} />
        <span className="flex min-w-0 flex-1 flex-col gap-0.5 text-left">
          <span className="truncate text-fs-base font-medium text-text-primary">
            {local ? text("This computer", "这台电脑") : machine.name}
          </span>
          <span className={cn("text-fs-sm text-text-muted", problem ? "[overflow-wrap:anywhere]" : "truncate")}>
            {problem || line}
          </span>
          {join ? <span className="text-fs-xs text-text-muted [overflow-wrap:anywhere]">{join}</span> : null}
          {machine.copy_of ? (
            <span className="text-fs-xs text-danger-soft [overflow-wrap:anywhere]">
              {text(
                `This computer is a copy of ${machine.copy_of}. Pair it with ${machine.name} again.`,
                `这台电脑是 ${machine.copy_of} 的副本，请和 ${machine.name} 重新配对一次。`,
              )}
            </span>
          ) : null}
          {st ? (
            <span className={cn("text-fs-xs [overflow-wrap:anywhere]", st.ok ? "text-accent-green" : "text-danger-soft")}>
              {st.msg}
            </span>
          ) : statusDetail ? (
            <span
              data-machine-status-detail
              data-tip={statusDetail}
              className="line-clamp-2 text-fs-xs text-danger-soft [overflow-wrap:anywhere]"
            >
              {statusDetail}
            </span>
          ) : null}
        </span>
      </>
    );
    if (local) {
      return (
        <div key={machine.id} className="py-1" data-machine={machine.id}>
          <div className="flex -mx-2">
            <button
              type="button"
              className="flex flex-1 min-w-0 items-center gap-3 rounded-lg px-2 py-3 text-left transition-colors hover:bg-bg-hover focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
              onClick={() => openPermissionsSettings({ capabilities: [], returnTo: "/settings/machines", source: "devices" })}
            >
              {machineBody}
              <span className="ml-auto flex shrink-0 items-center gap-2">
                {ready === null ? null : ready ? (
                  <Badge variant="success" dot>{text("Permissions ready", "权限已就绪")}</Badge>
                ) : (
                  <Badge variant="warning" dot>
                    {text(`${missing} permission${missing === 1 ? "" : "s"} to turn on`, `${missing} 项权限未打开`)}
                  </Badge>
                )}
                <ChevronRight className="size-4 text-text-muted" aria-hidden="true" />
              </span>
            </button>
          </div>
        </div>
      );
    }
    return (
      <div key={machine.id} className="flex min-w-0 items-center gap-3 py-4" data-machine={machine.id}>
        {machineBody}
        <div className="ml-auto flex shrink-0 items-center gap-2">
          {state ? (
            <Badge variant={machine.status?.state === "connected" && !off ? "success" : machine.status?.state === "error" ? "destructive" : "secondary"} dot>
              {state}
            </Badge>
          ) : null}
          {found ? null : (
            <RowMenu label={text("More", "更多")}>
              {!isRemoteOpenProgram(machine) && !hasUnknownConnection(machine) ? (
                <Item glyph="pen" label={text("Edit", "编辑")} onSelect={() => setManual(machine)} />
              ) : null}
              {isRemoteOpenProgram(machine) && !off ? (() => {
                const pm = pairedModels.get(machine.id);
                return pm?.provider_id && pm.enabled ? (
                  <Item
                    glyph="cpu"
                    label={text("Model settings", "模型设置")}
                    onSelect={() => router.push(`/settings/providers/${encodeURIComponent(pm.provider_id!)}`)}
                  />
                ) : (
                  <Item
                    glyph="cpu"
                    label={text("Use its models", "使用这台电脑的模型")}
                    onSelect={() => void connectModelsOf(machine)}
                  />
                );
              })() : null}
              <Item glyph="refresh" label={text("Test", "测试")} onSelect={() => void test(machine)} />
              <Item
                glyph={off ? "play" : "close-circle"}
                label={off ? text("Switch on", "打开") : text("Switch off", "关闭")}
                onSelect={() => void setEnabled(machine, off)}
              />
              {joinItem(known, machine.host_profile)}
              {opens && !mine ? (
                <Item
                  glyph="close-circle"
                  label={text("Stop it opening this computer", "不再让它打开这台电脑")}
                  onSelect={() => void revoke(opens, machine.name)}
                />
              ) : null}
              {mine && !decides ? null : (
                <>
                  <DropdownMenuSeparator className={MENU_SEPARATOR} />
                  {mine
                    ? <Item glyph="trash-bin-trash" danger label={text("Remove", "移除")} onSelect={() => setRemoving({ device: { ...mine, name: machine.name }, line: opens })} />
                    : <Item glyph="trash-bin-trash" danger label={text("Remove", "删除")} onSelect={() => void remove(machine, opens)} />}
                </>
              )}
            </RowMenu>
          )}
        </div>
      </div>
    );
  }

  // Which heading a line stands under. Without a list there is one, as every connection is this computer's own.
  const inList = (known: MyDevice | undefined) => !keepsList || !!known?.in;
  const shown = loaded && my.loaded;
  const machines = shown ? items : loaded ? items.filter((machine) => machine.id === LOCAL_ID) : [];
  const lines = shown ? paired.devices : [];
  const isMine = (machine: MachineInfo) => machine.id === LOCAL_ID || inList(ofMachine(machine));
  const mine = [...machines.filter(isMine).map(machineRow), ...lines.filter((line) => inList(ofLine(line))).map(pairedRow)];
  const others = machines.filter((machine) => !isMine(machine));
  const otherLines = lines.filter((line) => !inList(ofLine(line)));
  const only = [...others.filter((machine) => !machine.host_profile).map(machineRow), ...otherLines.filter((line) => !line[0].profile).map(pairedRow)];
  const development = [...others.filter((machine) => machine.host_profile).map(machineRow), ...otherLines.filter((line) => line[0].profile).map(pairedRow)];
  const connected = new Set([...items.map(ofMachine), ...paired.devices.map(ofLine)].map((device) => device?.key));
  const listed = shown ? my.devices.filter((device) => device.in && !device.here && !connected.has(device.key)) : [];
  const again = my.devices.filter((device) => device.again && !device.in && !connected.has(device.key));

  return (
    <SettingsPage
      title={text("Devices", "设备")}
      description={my.loaded && !keepsList ? text(
        "Computers OpenProgram works on, and phones and computers that open this one.",
        "OpenProgram 操作的电脑，以及能打开这台电脑的手机和电脑。",
      ) : text(
        "Your computers and phones. Pair with one of them and it is connected with all.",
        "你的电脑和手机。和其中一台配对，就和全部连上了。",
      )}
    >
      {shown ? <MyDevicesNotices edit={edit} can={decides} /> : null}
      <SettingsSection
        title={keepsList ? text("My devices", "我的设备") : text("Connected devices", "已连接设备")}
        action={(
          <>
            <Button onClick={() => setAdding(true)}>{text("Add device", "添加设备")}</Button>
            {keepsList && decides ? (
              <RowMenu label={text("More", "更多")}>
                <Item glyph="restart" danger label={text("Start again from this computer", "从这台电脑重新开始")} onSelect={() => void startAgain()} />
              </RowMenu>
            ) : null}
          </>
        )}
      >
        {mine}
        {listed.map(listedRow)}
        {again.length ? (
          <p className="py-4 text-fs-sm text-text-muted">
            {text(
              `To pair again: ${nameList(again.map((device) => device.name), text)}.`,
              `需要重新配对：${nameList(again.map((device) => device.name), text)}。`,
            )}
          </p>
        ) : null}
      </SettingsSection>

      {only.length ? (
        <SettingsSection
          title={text("Only this computer", "只连接这台电脑")}
          description={text("Your other devices do not see these.", "你的其他设备看不到它们。")}
        >
          {only}
        </SettingsSection>
      ) : null}

      {development.length ? (
        <SettingsSection title={text("Development version", "开发版")}>{development}</SettingsSection>
      ) : null}

      {paired.browsers.length ? (
        <SettingsSection
          title={text("Browsers", "浏览器")}
          description={text("A browser counts once for each address it opens.", "同一个浏览器，每打开一个地址算一个。")}
        >
          {paired.browsers.map(pairedRow)}
        </SettingsSection>
      ) : null}

      <SameSetupSection />

      <AccessSection ways={ways} change={changeWays} />

      {adding ? (
        <AddDeviceDialog
          ways={ways}
          change={changeWays}
          decides={decides}
          onManual={() => { setAdding(false); setManual(null); }}
          onClose={() => { setAdding(false); void readPhones(); }}
        />
      ) : null}
      {removing ? (
        <RemoveDeviceDialog
          device={removing.device}
          devices={my.devices}
          onCancel={() => setRemoving(null)}
          onRemove={(lost, also) => void removeMine(removing.device, removing.line, lost, also)}
        />
      ) : null}
      {manual !== undefined ? <ManualDeviceDialog machine={manual} onClose={() => setManual(undefined)} /> : null}
    </SettingsPage>
  );
}
