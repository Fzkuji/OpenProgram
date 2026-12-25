"use client";

/**
 * A one-time pairing code as a QR code and a link, for a phone to scan or
 * another computer to paste. The code works once for 10 minutes and is
 * replaced while it is shown. The link carries every address this
 * computer can be reached at (``/api/auth/pairings``), so the other side
 * tries each in turn and nobody picks an address.
 *
 * Under it stands what the new device may do: open all my devices, or, by
 * the small choice there, this computer only (``mine: false``).
 */
import { useCallback, useEffect, useState } from "react";

import { Button } from "@/components/ui/button";
import { CopyButton } from "@/components/ui/copy-button";
import { QrCode } from "@/components/ui/qr-code";
import { Spinner } from "@/components/ui/spinner";
import { useTranslation } from "@/lib/i18n";
import { nameList, namesIn, useMyDevices } from "@/lib/my-devices/store";
import { adoptRenewedToken } from "@/lib/net/auth/owner-auth-bootstrap";
import { jsonFetch } from "@/lib/net/fetch-client";

interface Pairing {
  code: string;
  expires_at: number;
  origins: string[];
  links: Record<string, string>;
  warnings?: string[];
  token?: string;
}

/** The link with every address: the first one's, which already names the others. */
function fullLink(pairing: Pairing): string {
  return pairing.origins.length ? pairing.links[pairing.origins[0]] ?? "" : "";
}

/** What the other device may do, and the small choice to connect this computer alone. ``opens``: it is this computer
 *  that uses the other's link. */
export function Access({ decides, mine, opens = false, onChange }: { decides: boolean; mine: boolean; opens?: boolean; onChange: (mine: boolean) => void }) {
  const { text } = useTranslation();
  const devices = useMyDevices((s) => s.devices);
  if (!devices.length) return null;
  const names = namesIn(devices);
  if (!decides) {
    return <p className="text-fs-sm">{text("Afterwards you are asked at a computer whether it is yours.", "添加之后，会在电脑上问你它是不是你的。")}</p>;
  }
  return (
    <div className="flex flex-col items-start gap-1 text-fs-sm">
      <p>
        {!mine ? opens ? text(
          "This computer can use it. It cannot use yours.",
          "这台电脑可以使用它，它不能使用你的设备。",
        ) : text(
          "Whoever uses it can run commands on this computer, and through it could reach your other devices. Only for someone you trust completely.",
          "使用它的人能在这台电脑上运行命令，也可能由此进入你的其他设备。只给完全信任的人。",
        ) : names.length > 1 ? text(
          `It will have full access to all your devices: ${nameList(names, text)}.`,
          `它可以完全使用你的所有设备：${nameList(names, text)}。`,
        ) : text(
          "It will have full access to this computer and to every device you add later.",
          "它可以完全使用这台电脑，以及你以后添加的所有设备。",
        )}
      </p>
      <Button type="button" variant="link" size="sm" className="h-auto px-0 text-text-muted" onClick={() => onChange(!mine)}>
        {mine ? text("Connect only this computer", "只连接这台电脑") : text("It is mine: connect all my devices", "这是我的设备：连接我的所有设备")}
      </Button>
    </div>
  );
}

export function PairingCode({ onNoRoute, hint, decides, phone = false }: { phone?: boolean; decides: boolean; onNoRoute?: () => void; hint?: string }) {
  const { text } = useTranslation();
  // Whose it is can be said here only where there is a list to be in, and not on a paired browser.
  const listed = useMyDevices((s) => s.devices.length > 0);
  const [mine, setMine] = useState(true);
  const [attempt, setAttempt] = useState(0);
  const [state, setState] = useState<{
    attempt: number;
    pairing: Pairing | null;
    error: string | null;
  }>({ attempt: -1, pairing: null, error: null });
  const [now, setNow] = useState(() => Date.now() / 1000);

  const retry = useCallback(() => {
    setAttempt((n) => n + 1);
  }, []);

  useEffect(() => {
    let active = true;
    void jsonFetch<Pairing>("/api/auth/pairings", { method: "POST", body: JSON.stringify(decides && listed ? { mine } : {}) })
      .then((data) => {
        adoptRenewedToken(data);
        if (!active) return;
        let error: string | null = null;
        if (!data.origins.length) {
          onNoRoute?.();
          error = text("No reachable address is available for pairing right now.", "当前没有可用于配对的可达地址。");
        } else if (!fullLink(data)) {
          error = text("Could not build a pairing link from the server response.", "无法从服务响应生成配对链接。");
        }
        setState({ attempt, pairing: data, error });
      })
      .catch((err) => {
        if (!active) return;
        const message = err instanceof Error && err.message
          ? err.message
          : text("Could not create a pairing code. Check the connection and retry.", "无法生成配对码，请检查连接后重试。");
        setState({ attempt, pairing: null, error: message });
      });
    return () => {
      active = false;
    };
  }, [attempt, decides, listed, mine, onNoRoute, text]);

  const loading = state.attempt !== attempt;
  const pairing = loading ? null : state.pairing;
  const error = loading ? null : state.error;

  useEffect(() => {
    const timer = window.setInterval(() => {
      const current = Date.now() / 1000;
      setNow(current);
      if (pairing && pairing.origins.length > 0 && Math.round(pairing.expires_at - current) <= 0) {
        setAttempt((n) => n + 1);
      }
    }, 1000);
    return () => window.clearInterval(timer);
  }, [pairing]);

  const left = pairing ? Math.max(0, Math.round(pairing.expires_at - now)) : 0;

  // Keep both the one-time code and private routes out of the website request.
  const direct = pairing ? fullLink(pairing) : "";
  const link = phone && direct ? `https://openprogram.io/pair.html#link=${encodeURIComponent(direct)}` : direct;
  const clock = `${Math.floor(left / 60)}:${String(left % 60).padStart(2, "0")}`;

  if (error) {
    return (
      <div
        role="alert"
        className="flex min-h-[160px] flex-col items-start justify-center gap-3 rounded-lg border border-border bg-bg-tertiary/60 p-4 text-fs-sm text-destructive"
      >
        <p className="break-words">{error}</p>
        <Button type="button" variant="elevated" size="sm" onClick={retry}>
          {text("Retry", "重试")}
        </Button>
      </div>
    );
  }
  if (loading || !pairing || !link) {
    return (
      <div role="status" className="flex h-[200px] items-center justify-center gap-2 text-fs-sm text-text-muted">
        <Spinner />
        <span>{text("Generating pairing code…", "正在生成配对码…")}</span>
      </div>
    );
  }
  return (
    <div className="flex flex-col gap-4">
      <div className="flex flex-col gap-5 sm:flex-row sm:items-center">
        <QrCode value={link} label={text("Pairing QR code", "配对二维码")} className="w-[184px] shrink-0 border p-2" />
        <div className="flex min-w-0 flex-1 flex-col gap-3">
          {hint ? <p className="text-fs-base">{hint}</p> : null}
          <div className="flex min-w-0 items-center gap-2 rounded-md border px-3 py-1.5">
            <span className="min-w-0 flex-1 truncate font-mono text-fs-sm">{link}</span>
            <CopyButton value={link} label={text("Copy link", "复制链接")} />
          </div>
          <p className="text-fs-sm text-text-muted">
            {text(`Works once. A new code comes in ${clock}.`, `只能用一次，${clock} 后自动换新码。`)}
          </p>
          {pairing.warnings?.length ? (
            <div
              role="status"
              className="flex flex-col gap-1.5 rounded-md border border-border bg-bg-tertiary/60 px-3 py-2 text-fs-sm text-text-secondary break-words"
            >
              {pairing.warnings.map((warning) => (
                <p key={warning}>{warning}</p>
              ))}
            </div>
          ) : null}
        </div>
      </div>
      <Access
        decides={decides}
        mine={mine}
        onChange={(next) => {
          setMine(next);
          setAttempt((n) => n + 1);
        }}
      />
    </div>
  );
}
