"use client";

/**
 * My devices — the one list of a person's own computers and phones, as the
 * Worker sees it. Each device in it opens every other.
 *
 * The Worker answers ``my_devices_view`` with the view below. A window asks
 * once on each connection, and is sent it after every change from then on. The page only shows
 * it and sends what the person decided (``my_devices_edit``); who is in the
 * list is the Worker's to say.
 */
import { create } from "zustand";

import { showToast } from "@/lib/format-utils/toast";
import { translateText } from "@/lib/i18n";
import { adoptRenewedToken } from "@/lib/net/auth/owner-auth-bootstrap";
import { onReconnected } from "@/lib/net/ws/change-bus";
import { wsRequest } from "@/lib/net/ws/ws-request";

export interface MyDevice {
  key: string;
  name: string;
  kind: "computer" | "phone";
  system?: string;
  /** This computer. */
  here?: boolean;
  /** It is one of my devices; left out ones are known, and may be paired with this computer alone. */
  in: boolean;
  /** Its pairings with this computer (``/api/auth/devices``), and its entry in the machine list. */
  row_ids?: string[];
  machine_id?: string;
  /** How this computer reaches it: ``none`` when no address works, ``started_again`` when it left the list
   *  for one of its own, ``""`` while that is not known or, of a phone, not wanted. */
  reach?: string;
  /** Computers of the list that have not heard yet that this one was removed. */
  unaware?: string[];
  /** It was in the list this computer left with ``start_again``: to be paired again by hand. */
  again?: boolean;
  /** The person said here that it is theirs, and has yet to say so on it. */
  waits?: boolean;
  /** Its addresses. */
  ways?: { way: string; url: string }[];
  /** Who had it added (``by``), on which computer (``on``), and when. */
  added?: { by: string; on: string; at: number } | null;
}

/** Something to ask: a fact a removed device had made (``add``, ``remove``), whether two groups become one
 *  (``connect``), which paired devices are the person's own (``mine``), whether this is the same computer
 *  after a repair (``moved``), whether a device takes the place of an earlier one on the same computer
 *  (``again``). ``of`` names it in the answer. */
export interface MyDevicesQuestion {
  t: string;
  of: string;
  /** ``add``, ``remove``: the device it is about; ``connect``: the one just paired. */
  id?: string;
  on?: string;
  by?: string;
  /** ``connect``: everybody who would be in; ``mine``: the devices asked about; ``moved``, ``again``: the earlier name. */
  names?: string[];
  devices?: { key: string; name: string; kind: string; last_used_at?: number; ticked?: boolean }[];
  name?: string;
}

/** Something to tell once: a device was ``added`` on another computer or ``kept_out`` by this one, or this
 *  computer ``joined`` the devices of another. */
export interface MyDevicesNews {
  t: string;
  of: string;
  id: string;
  on: string;
  by: string;
}

export interface MyDevicesView {
  /** Every device a card is known of, this computer included; empty on a Worker that keeps no list (the
   *  development version). */
  devices: MyDevice[];
  questions: MyDevicesQuestion[];
  news: MyDevicesNews[];
  /** The computer that removed this one, or "". */
  removed_by: string;
}

interface MyDevicesState extends MyDevicesView {
  loaded: boolean;
}

export const useMyDevices = create<MyDevicesState>(() => ({
  devices: [], questions: [], news: [], removed_by: "", loaded: false,
}));

export type Text = (en: string, zh: string) => string;

/** A device's name by its key; one no card is known of has none. */
export function deviceName(devices: readonly MyDevice[], key: string | undefined, text: Text): string {
  return devices.find((device) => device.key === key)?.name || text("Another device", "另一台设备");
}

/** "Mac, Omen, iPhone", this computer first. */
export function nameList(names: readonly string[], text: Text): string {
  return names.join(text(", ", "、"));
}

/** The names of everything in the list, this computer first. */
export function namesIn(devices: readonly MyDevice[]): string[] {
  return devices.filter((device) => device.in).sort((a, b) => Number(!!b.here) - Number(!!a.here)).map((device) => device.name);
}

export function newsText(news: MyDevicesNews, devices: readonly MyDevice[], text: Text): string {
  const [name, on] = [deviceName(devices, news.id, text), deviceName(devices, news.on, text)];
  if (news.t === "kept_out") {
    return text(`${name} was kept out: a device you removed had added it.`, `${name} 没有加入：它是你移除的设备添加的。`);
  }
  if (news.t === "joined") {
    const others = nameList(devices.filter((device) => device.in && !device.here).map((device) => device.name), text);
    return text(`This computer now belongs with ${others}.`, `这台电脑现在和 ${others} 是一起的。`);
  }
  return text(`${name} was added on ${on}.`, `在 ${on} 上添加了 ${name}。`);
}

const told = new Set<string>();

/** Apply an answer or a broadcast. News is told once in each window, wherever it is; what it asks stays under
 *  Settings → Devices until it is answered. */
export function onMyDevices(data: unknown): void {
  const view = data as Partial<MyDevicesView> | null;
  if (!view || !Array.isArray(view.devices)) return;
  const { devices, questions = [], news = [], removed_by = "" } = view;
  const fresh = news.filter((item) => !told.has(item.of));
  useMyDevices.setState({ devices, questions, news, removed_by, loaded: true });
  for (const item of fresh) told.add(item.of);
  if (!fresh.length || location.pathname.startsWith("/settings/machines")) return;
  showToast(newsText(fresh[fresh.length - 1], devices, translateText), {
    duration: 10000,
    link: { label: translateText("Show", "查看"), href: "/settings/machines" },
  });
}

type Answer = MyDevicesView & { token?: string; status?: string; error?: string; error_code?: string };

const ask = (action: string, payload: Record<string, unknown> = {}) =>
  wsRequest<Answer>(action, payload, "my_devices_view", { requestId: true }, 60_000);

async function readMyDevices(): Promise<void> {
  const view = await ask("my_devices_view");
  if (view?.devices) onMyDevices(view);
  // A Worker without an answer keeps no list; its devices are still to be shown.
  else useMyDevices.setState({ loaded: true });
}

onReconnected(() => void readMyDevices());

/** What the person decided. ``of`` answers a question or closes a piece of news. An answer to news that agrees
 *  with how it stands (``yes`` to "added", ``no`` to "kept out") only closes it, as ``yes`` with the key of a
 *  removed device closes the notice who has yet to hear of it. ``connect`` takes
 *  ``connect_all`` or ``only``. ``yes`` to ``mine`` names those that are (``keys``); the others are not asked
 *  about again. */
export type MyDevicesEdit =
  | { do: "add"; key: string }
  | { do: "remove"; key: string; lost?: boolean }
  | { do: "yes" | "no" | "connect_all" | "only"; of: string; keys?: string[] }
  | { do: "start_again" | "leave" };

/** Send it; the answer is the new view. Gives what went wrong, or "". */
export async function editMyDevices(edit: MyDevicesEdit, text: Text): Promise<string> {
  const answer = await ask("my_devices_edit", { ...edit });
  if (!answer) return text("The worker did not answer.", "后台没有响应。");
  adoptRenewedToken(answer);
  if (answer.status !== "error") {
    onMyDevices(answer);
    return "";
  }
  switch (answer.error_code) {
    case "list_full":
      return text(
        "The list of your devices is full. Use “Start again from this computer” in its menu.",
        "设备列表已满。请用列表菜单里的“从这台电脑重新开始”。",
      );
    case "unknown_device":
      return text("That device is not known here.", "这里不认识那台设备。");
    case "not_yours":
      return text("That device cannot be one of yours.", "那台设备不能加入你的设备。");
    case "not_allowed":
      return text("Do this at a computer or in the iPhone app.", "请在电脑上或 iPhone 应用里操作。");
    default:
      return answer.error || text("That did not work. Try again.", "没有成功，请重试。");
  }
}
