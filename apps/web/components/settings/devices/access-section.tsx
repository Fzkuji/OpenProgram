"use client";

/**
 * How other devices reach this computer: Same Wi-Fi (a listener on the
 * local-network address), Anywhere (Tailscale built into OpenProgram,
 * through a public https address) and Own address (an https address the
 * owner has made lead here). Each applies at once. Reaching an address is not
 * enough to sign in: every device is added with a one-time code first.
 *
 * Route: ``/api/auth/remote-access``.
 */
import { useCallback, useEffect, useState, type FormEvent } from "react";

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Switch } from "@/components/ui/switch";
import { useTranslation } from "@/lib/i18n";
import { jsonFetch } from "@/lib/net/fetch-client";
import { SettingsRow, SettingsSection } from "../settings-ui";

export interface Lan {
  on: boolean;
  address: string;
  warning?: string;
}

export interface Anywhere {
  on: boolean;
  state: "off" | "starting" | "needs_login" | "needs_funnel" | "running" | "error";
  address: string | null;
  login_url: string | null;
  enable_url: string | null;
  message: string | null;
  /** When the Tailscale sign-in runs out, in seconds since 1970; near that ``login_url`` renews it. */
  expires?: number | string | null;
}

export interface Ways {
  lan: Lan;
  anywhere?: Anywhere;
  /** The owner's own addresses. */
  own?: string[];
}

export type ChangeWays = (change: { lan?: boolean; anywhere?: boolean; own?: string[] }) => Promise<string>;

/** The ways in, read now and again every few seconds while Anywhere is still starting or waiting on a sign-in. */
export function useWays(): [Ways | null, ChangeWays] {
  const [ways, setWays] = useState<Ways | null>(null);
  const read = useCallback(() => jsonFetch<Ways>("/api/auth/remote-access").then(setWays).catch(() => {}), []);
  useEffect(() => {
    void read();
  }, [read]);
  const waiting = !!ways?.anywhere?.on && ways.anywhere.state !== "running" && ways.anywhere.state !== "error";
  useEffect(() => {
    if (!waiting) return;
    const poll = () => {
      if (typeof document !== "undefined" && document.hidden) return;
      void read();
    };
    const timer = window.setInterval(poll, 2000);
    const onVisibility = () => {
      if (typeof document !== "undefined" && !document.hidden) void read();
    };
    document.addEventListener("visibilitychange", onVisibility);
    return () => {
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", onVisibility);
    };
  }, [waiting, read]);
  const change = useCallback<ChangeWays>(async (body) => {
    try {
      setWays(await jsonFetch<Ways>("/api/auth/remote-access", { method: "PUT", body: JSON.stringify(body) }));
      return "";
    } catch (error) {
      return (error as Error).message;
    }
  }, []);
  return [ways, change];
}

export function host(address: string): string {
  try {
    return new URL(address).host;
  } catch {
    return address;
  }
}

/** Whole days until the sign-in runs out once that is two weeks away or less, 0 when it has; null before. */
export function daysLeft(expires: Anywhere["expires"], now = Date.now()): number | null {
  if (!expires) return null;
  const days = Math.max(0, Math.ceil((Number(expires) * 1000 - now) / 86_400_000));
  return days <= 14 ? days : null;
}

function OwnAddress({ own, change }: { own: string[]; change: ChangeWays }) {
  const { text } = useTranslation();
  const [draft, setDraft] = useState<string | null>(null);
  const [problem, setProblem] = useState("");
  const value = draft?.trim() ?? "";

  async function save(next: string[]) {
    const failed = await change({ own: next });
    setProblem(failed === "own_address_needed"
      ? text("Other devices reach this computer only at this address. Add another one first.", "其他设备只能用这个地址连到这台电脑。请先添加另一个地址。")
      : failed === "own_address_invalid" ? text("Enter an https address of another host than this computer itself.", "请输入一个 https 地址，不能是本机地址。") : failed);
    if (!failed) setDraft(null);
  }

  async function add(event: FormEvent) {
    event.preventDefault();
    let origin = "";
    try {
      const url = new URL(value);
      if (url.protocol === "https:") origin = url.origin;
    } catch { /* said below */ }
    if (!origin) setProblem(text("It must begin with https://", "地址必须以 https:// 开头"));
    else await save([...own.filter((address) => address !== origin), origin]);
  }

  return (
    <SettingsRow
      stacked
      label={text("Own address", "自己的地址")}
      description={text(
        "An https address that leads to this computer, such as your own domain. No other company is needed to pass the connection on. If you use a tunnel service, that service may be able to read it. It needs a domain, a certificate and a setting in your router or on a server.",
        "一个通到这台电脑的 https 地址，比如你自己的域名。不需要别的公司转发连接；如果用隧道服务，那个服务可能读得到内容。需要有域名、证书，并在路由器或服务器上设置好。",
      )}
      action={draft === null ? (
        <Button variant="elevated" onClick={() => setDraft("https://")}>{text("Add address", "添加地址")}</Button>
      ) : null}
    >
      {own.map((address) => (
        <div key={address} className="flex min-w-0 items-center justify-between gap-2 text-fs-sm">
          <span className="min-w-0 truncate font-mono">{address}</span>
          <Button variant="ghost" size="sm" onClick={() => void save(own.filter((other) => other !== address))}>
            {text("Remove", "删除")}
          </Button>
        </div>
      ))}
      {draft !== null ? (
        <form onSubmit={(event) => void add(event)} className="flex items-center gap-2">
          <Input
            autoFocus
            spellCheck={false}
            className="min-w-0 flex-1 font-mono"
            aria-label={text("Own address", "自己的地址")}
            value={draft}
            onChange={(event) => setDraft(event.target.value)}
          />
          <Button type="button" variant="elevated" onClick={() => { setDraft(null); setProblem(""); }}>{text("Cancel", "取消")}</Button>
          <Button type="submit" disabled={!value || value === "https://"}>{text("Add", "添加")}</Button>
        </form>
      ) : null}
      {problem ? <p role="alert" className="text-fs-sm text-destructive">{problem}</p> : null}
    </SettingsRow>
  );
}

export function AccessSection({ ways, change }: { ways: Ways | null; change: ChangeWays }) {
  const { text } = useTranslation();
  const [problem, setProblem] = useState("");
  const lan = ways?.lan;
  const anywhere = ways?.anywhere;

  async function flip(way: "lan" | "anywhere", on: boolean) {
    setProblem(await change({ [way]: on }));
  }

  let anywhereText = text(
    "Away from home too, through Tailscale built into OpenProgram. Nothing to install on your phone.",
    "离开家也能用，通过 OpenProgram 内置的 Tailscale。手机上什么都不用装。",
  );
  let anywhereAction = null;
  if (anywhere?.on) {
    const days = daysLeft(anywhere.expires);
    const signIn = anywhere.login_url ? (
      <Button onClick={() => window.open(anywhere.login_url!, "_blank", "noopener")}>
        {text("Sign in", "登录")}
      </Button>
    ) : null;
    if (anywhere.state === "running" && anywhere.address) {
      anywhereText = text(`At ${host(anywhere.address)}`, `地址：${host(anywhere.address)}`);
      if (days !== null) {
        anywhereText = text(
          `Anywhere stops ${days > 1 ? `in ${days} days` : "within a day"}. Sign in again.`,
          `“任何地方”${days > 1 ? `将在 ${days} 天后` : "将在一天内"}停用，请重新登录。`,
        );
        anywhereAction = signIn;
      }
    } else if (anywhere.state === "needs_login" && anywhere.login_url) {
      anywhereText = days === 0
        ? text("Anywhere has stopped, because the sign-in to Tailscale ran out. Sign in again.", "“任何地方”已停用：Tailscale 登录已过期，请重新登录。")
        : text("Sign in to Tailscale once to finish. It's free.", "登录一次 Tailscale 即可完成，免费。");
      anywhereAction = signIn;
    } else if (anywhere.state === "needs_funnel" && anywhere.enable_url) {
      anywhereText = text("One more click in Tailscale lets your phone reach it.", "在 Tailscale 里再点一下，手机就能连上。");
      anywhereAction = (
        <Button onClick={() => window.open(anywhere.enable_url!, "_blank", "noopener")}>
          {text("Allow", "允许")}
        </Button>
      );
    } else if (anywhere.state === "error") {
      anywhereText = anywhere.message || anywhereText;
    }
  }

  return (
    <SettingsSection title={text("How other devices reach this computer", "其他设备怎样连到这台电脑")}>
      <SettingsRow
        label={text("Same Wi-Fi", "同一 Wi-Fi")}
        description={!lan ? undefined : lan.address
          ? !lan.on && anywhere?.on ? text(
            "Switch this on too, so your devices still work at home if Tailscale is unavailable.",
            "建议也打开：Tailscale 不可用时，你的设备在家里仍能连上。",
          ) : text(
            `Phones and computers on this network, at ${host(lan.address)}.`,
            `这个网络里的手机和电脑，地址：${host(lan.address)}。`,
          )
          : text("This computer is not on a local network.", "这台电脑没有连接局域网。")}
      >
        <Switch
          aria-label={text("Same Wi-Fi", "同一 Wi-Fi")}
          checked={!!lan?.on}
          disabled={!lan?.address}
          onCheckedChange={(on) => void flip("lan", on)}
        />
      </SettingsRow>
      {lan?.on && lan.warning ? (
        <div
          role="status"
          className="mb-3 rounded-md border border-border bg-bg-tertiary/60 px-3 py-2 text-fs-sm text-text-secondary break-words"
        >
          {lan.warning}
        </div>
      ) : null}
      {anywhere ? (
        <SettingsRow label={text("Anywhere", "任何地方")} description={anywhereText}>
          {anywhereAction}
          <Switch
            aria-label={text("Anywhere", "任何地方")}
            checked={anywhere.on}
            onCheckedChange={(on) => void flip("anywhere", on)}
          />
        </SettingsRow>
      ) : null}
      {ways?.own ? <OwnAddress own={ways.own} change={change} /> : null}
      {problem ? <p className="py-3 text-fs-base text-destructive">{problem}</p> : null}
    </SettingsSection>
  );
}
