"use client";

/** A link as its owner gives it away: its addresses, a QR code, and what to know of the copy behind it. */
import { useState } from "react";

import { CopyButton } from "@/components/ui/copy-button";
import { Input } from "@/components/ui/input";
import { QrCode } from "@/components/ui/qr-code";
import { useTranslation } from "@/lib/i18n";
import { copyNotes, ONLY_WHILE_ON, wayText, type Reach, type SharedLink } from "@/lib/share/shared-links";

const WHEN = { dateStyle: "medium", timeStyle: "short" } as const;
const FORMAT = { en: new Intl.DateTimeFormat(undefined, WHEN), zh: new Intl.DateTimeFormat("zh-CN", WHEN) };

export function useUntil(): (share: Pick<SharedLink, "expires_at">) => string {
  const { text, locale } = useTranslation();
  return ({ expires_at }) => {
    if (expires_at === null) return text("until you end it", "在你结束前一直有效");
    const at = FORMAT[locale].format(expires_at * 1000);
    return text(`until ${at}`, `有效期至 ${at}`);
  };
}

/** What keeps other devices out, and the command against it. */
export function FirewallNote({ reach }: { reach: Reach }) {
  const { text } = useTranslation();
  const command = reach.firewall_command;
  return (
    <div role="status" className="grid gap-1 rounded-md border border-border bg-bg-tertiary/60 px-3 py-2 text-fs-sm break-words text-text-secondary">
      {command ? (
        <>
          <span>{text("Windows Firewall keeps other devices from opening the link. To let them, run this in PowerShell as administrator:", "Windows 防火墙阻止了其他设备打开链接。要允许访问，请以管理员身份在 PowerShell 中运行：")}</span>
          <div className="flex items-center gap-1">
            <code className="min-w-0 flex-1 font-mono break-all">{command}</code>
            <CopyButton size="icon-sm" value={command} label={text("Copy the command", "复制命令")} />
          </div>
        </>
      ) : reach.warning}
    </div>
  );
}

export function ShareLink({ share, reach }: { share: SharedLink; reach: Reach }) {
  const { text } = useTranslation();
  const until = useUntil();
  const [shown, setShown] = useState(0);
  const open = share.links.filter((link) => link.url);
  const code = open[Math.min(shown, open.length - 1)];
  return (
    <div className="grid min-w-0 gap-3">
      {share.links.map((link) => (link.url ? (
        <div key={link.way} className="grid gap-1">
          <span className="text-fs-sm text-text-muted">{wayText(link.way, text)}</span>
          <div className="flex items-center gap-1">
            <Input
              readOnly
              className="min-w-0 flex-1 font-mono text-fs-sm"
              value={link.url}
              aria-label={text(`Address for ${wayText(link.way, text)}`, `${wayText(link.way, text)}的地址`)}
              onFocus={(event) => { event.currentTarget.select(); setShown(open.indexOf(link)); }}
            />
            <CopyButton size="icon-sm" value={link.url} label={text("Copy the address", "复制地址")} />
          </div>
        </div>
      ) : (
        <p key={link.way} role="status" className="text-fs-sm text-text-muted">
          {reach.problem
            ? text("No port is free for the links on this computer, so none opens. OpenProgram tries again by itself.", "这台电脑上没有可供链接使用的端口，链接暂时无法打开。OpenProgram 会自动重试。")
            : link.way === "lan"
              ? text("No address on a local network now. The link gets one when this computer is on a network.", "当前没有局域网地址。这台电脑连接网络后，链接会获得地址。")
              : text("No address on your tailnet now. The link gets one when Tailscale is connected.", "当前没有 Tailscale 地址。连接 Tailscale 后，链接会获得地址。")}
        </p>
      )))}
      {code ? <QrCode className="w-[132px] justify-self-center" value={code.url} label={text("QR code of the address", "地址的二维码")} /> : null}
      <p className="text-fs-sm text-text-muted">
        {text(`It works ${until(share)}. ${ONLY_WHILE_ON.en}`, `链接${until(share)}。${ONLY_WHILE_ON.zh}`)}
      </p>
      {copyNotes(share, text).map((note) => <p key={note} className="text-fs-sm text-text-secondary">{note}</p>)}
      {reach.warning && share.ways.includes("lan") ? (
        <FirewallNote reach={reach} />
      ) : null}
    </div>
  );
}
