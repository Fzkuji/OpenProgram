/**
 * Asks for the OAuth client a service needs: its maker accepts only clients
 * registered with it, so the user registers one. Says where and with which
 * redirect address (openprogram/extensions/mcp/connectors.py, `client`).
 */
"use client";

import { useId, useState } from "react";

import { Button } from "@/components/ui/button";
import { CopyButton } from "@/components/ui/copy-button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { SecretInput } from "@/components/ui/secret-input";
import { useTranslation } from "@/lib/i18n";
import type { Connector, GivenClient } from "./connectors-section";
import type { ServerStatus } from "./mcp-detail-view";

export function OwnClientDialog({ connector, server, shared, onClose, onConnect }: {
  connector: Connector & { client: NonNullable<Connector["client"]> };
  /** The service's own server, when it is configured: its client is changed. */
  server?: ServerStatus;
  /** A connected service of the same maker whose client works here too. */
  shared?: { name: string; title: string };
  onClose: () => void;
  onConnect: (client: GivenClient) => void;
}) {
  const { text } = useTranslation();
  const { client } = connector;
  const stored = server?.auth?.client_id ?? "";
  const [clientId, setClientId] = useState(stored);
  const [secret, setSecret] = useState("");
  const id = useId();
  const keepsSecret = !!server?.auth?.has_client_secret && clientId.trim() === stored;
  const ready = !!clientId.trim() && (client.secret !== "required" || !!secret.trim() || keepsSecret);

  function submit() {
    if (!ready) return;
    onConnect({
      client_id: clientId.trim(),
      // Left out, a stored secret of the same client is kept.
      ...(secret.trim() ? { client_secret: secret.trim() } : keepsSecret ? {} : { client_secret: "" }),
    });
  }

  return (
    <Dialog open onOpenChange={(open) => { if (!open) onClose(); }}>
      <DialogContent className="flex max-h-[86vh] flex-col overflow-hidden sm:max-w-[520px]">
        <form className="flex min-h-0 min-w-0 flex-col gap-4" onSubmit={(event) => { event.preventDefault(); submit(); }}>
          <DialogHeader>
            <DialogTitle>{text(`Connect ${connector.title}`, `连接 ${connector.title}`)}</DialogTitle>
            <DialogDescription>
              {text(
                `${connector.title} accepts only OAuth clients registered with its maker. You register one of your own once, in a few minutes.`,
                `${connector.title} 只接受在其服务商处注册的 OAuth 客户端。你需要注册一个自己的客户端，只需一次，几分钟即可完成。`,
              )}
            </DialogDescription>
          </DialogHeader>
          <div className="flex min-h-0 flex-col gap-4 overflow-y-auto px-0.5 pr-1">
            {shared && (
              <div className="flex flex-wrap items-center gap-2 rounded-md border border-border bg-bg-secondary p-3 text-fs-sm">
                <span className="min-w-0 flex-1">{text(`The client you registered for ${shared.title} works here too.`, `你为 ${shared.title} 注册的客户端在这里也能使用。`)}</span>
                <Button type="button" size="xs" onClick={() => onConnect({ client_of: shared.name })}>{text("Use it", "使用它")}</Button>
              </div>
            )}
            <ol className="flex list-decimal flex-col gap-2 pl-5 text-fs-sm">
              {client.steps.map((step) => <li key={step.en}>{text(step.en, step.zh)}</li>)}
            </ol>
            <a href={client.page} target="_blank" rel="noreferrer" className="self-start text-fs-sm text-accent-blue hover:underline">
              {text("Open the maker's page", "打开服务商页面")}
            </a>
            <div className="flex flex-col gap-1.5">
              <span className="text-fs-sm font-medium">{text("Redirect address", "重定向地址")}</span>
              <span className="flex min-w-0 items-center gap-1">
                <code className="min-w-0 break-all text-fs-sm">{client.redirect_address}</code>
                <CopyButton value={client.redirect_address} label={text("Copy the redirect address", "复制重定向地址")} />
              </span>
            </div>
            <div className="flex flex-col gap-1.5">
              <Label htmlFor={`${id}-id`}>{text("Client ID", "客户端 ID")}</Label>
              <Input id={`${id}-id`} value={clientId} onChange={(event) => setClientId(event.target.value)}
                className="font-mono" autoComplete="off" autoCapitalize="none" spellCheck={false} />
            </div>
            {client.secret !== "none" && (
              <div className="flex flex-col gap-1.5">
                <Label htmlFor={`${id}-secret`}>
                  {client.secret === "optional" ? text("Client secret (only without PKCE)", "客户端密钥（仅在不使用 PKCE 时填写）") : text("Client secret", "客户端密钥")}
                </Label>
                <SecretInput id={`${id}-secret`} value={secret} onChange={(event) => setSecret(event.target.value)}
                  placeholder={keepsSecret ? text("stored — leave blank to keep", "已保存 — 留空则保持不变") : ""} />
              </div>
            )}
          </div>
          <DialogFooter>
            <Button type="button" variant="elevated" onClick={onClose}>{text("Cancel", "取消")}</Button>
            <Button type="submit" disabled={!ready}>{text("Connect", "连接")}</Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}
