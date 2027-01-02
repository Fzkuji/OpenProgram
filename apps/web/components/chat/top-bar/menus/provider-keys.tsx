"use client";

/**
 * The keys of a provider in the model menu
 * (docs/reference/design/providers/provider-management.html#chat), inline
 * under the provider's models so no third panel opens over the first:
 * "This conversation uses <name>", then Automatic (the
 * provider's order), each credential with its last four or why it cannot
 * be used now, and Manage keys… on the provider's page (a client-side
 * route change; with Cmd, Ctrl or Shift it opens in a new tab and this
 * page stays). The check on Automatic or on a row says whether it is
 * pinned. Picking one pins this conversation to it
 * (`POST /api/sessions/{sid}/credentials`); Automatic clears the pin.
 * Shown for a provider with two or more credentials in a saved conversation.
 */
import { useState } from "react";
import { useQuery, useQueryClient, type QueryClient } from "@tanstack/react-query";
import { Monitor } from "lucide-react";

import { DropdownMenuItem, DropdownMenuSeparator } from "@/components/ui/dropdown-menu";
import { MenuRow } from "@/components/ui/menu/menu-parts";
import { CHECK_SLOT_PAD, GROUP_LABEL, MENU_ITEM_STATES, MENU_SEPARATOR, itemCls } from "@/components/ui/menu/menu-styles";
import { MenuCheck } from "@/components/ui/menu/menu-check";
import { credentialName, credentialWord, readCredentials, strategyLabel, usableNow } from "@/components/settings/providers/detail/credential-model";
import type { CredentialList, SessionCredentials } from "@/components/settings/providers/types";
import { showToast } from "@/lib/format-utils/toast";
import { useTranslation } from "@/lib/i18n";
import { providerPage } from "@/lib/models/provider-state";
import { remotePinKey, type UnifiedModelRow } from "@/lib/models/unified-picker";
import { navigate } from "@/lib/nav/navigate";
import type { Model } from "@/lib/types";
import { cn } from "@/lib/utils";

/** A plain click on a link changes the route in the page; one with Cmd,
 *  Ctrl or Shift is left to the browser (a new tab or window), and the page
 *  stays where it is. */
export function openInPage(
  e: { metaKey: boolean; ctrlKey: boolean; shiftKey: boolean; preventDefault(): void },
  href: string, go: (href: string) => void,
): void {
  if (e.metaKey || e.ctrlKey || e.shiftKey) return;
  e.preventDefault();
  go(href);
}

export const sessionCredentialsKey = (sid: string) => ["session-credentials", sid] as const;
export const providerCredentialsKey = (provider: string) => ["provider-credentials", provider] as const;

async function readSession(sid: string): Promise<SessionCredentials> {
  const r = await fetch(`/api/sessions/${encodeURIComponent(sid)}/credentials`);
  if (!r.ok) throw new Error(String(r.status));
  return (await r.json()) as SessionCredentials;
}

export function useProviderCredentials(provider: string | undefined, enabled: boolean) {
  return useQuery({
    queryKey: providerCredentialsKey(provider ?? ""),
    queryFn: () => readCredentials(provider!),
    enabled: Boolean(provider && enabled),
  });
}

export function useSessionCredentials(sessionId: string | null) {
  return useQuery({
    queryKey: sessionCredentialsKey(sessionId ?? ""),
    queryFn: () => readSession(sessionId!),
    enabled: Boolean(sessionId),
  });
}

export async function pinSessionCredential(
  sessionId: string,
  provider: string,
  credentialId: string | null,
  queryClient: QueryClient,
  text: (en: string, zh: string) => string,
): Promise<boolean> {
  try {
    const r = await fetch(`/api/sessions/${encodeURIComponent(sessionId)}/credentials`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ provider, credential_id: credentialId }),
    });
    if (!r.ok) throw new Error(String(r.status));
    queryClient.setQueryData(sessionCredentialsKey(sessionId), (await r.json()) as SessionCredentials);
    return true;
  } catch {
    showToast(text("Could not change the key for this conversation.", "无法更改这个对话使用的密钥。"), { tone: "error" });
    return false;
  }
}

/** Unified Level-3 submenu body for one model: local keys (with Automatic +
 *  per-key rows) symmetrically paired with remote OpenProgram computers and
 *  their keys. */
export function ModelSourcesMenu({
  row,
  localCredList,
  session,
  sessionId,
  isActive,
  onPickModel,
  onClose,
}: {
  row: UnifiedModelRow;
  localCredList?: CredentialList;
  session?: SessionCredentials;
  sessionId: string | null;
  isActive: (m: Model) => boolean;
  onPickModel: (provider: string, modelId: string) => void | Promise<void>;
  onClose: () => void;
}) {
  const { text } = useTranslation();
  const queryClient = useQueryClient();
  const [now] = useState(() => Date.now() / 1000);

  const localModel = row.localModel;
  const localProvider = localModel?.provider;
  const localCreds = localCredList?.credentials ?? [];
  const hasMultiLocalKeys = Boolean(localModel && localProvider && sessionId && localCredList && localCreds.length >= 2);
  const localActive = Boolean(localModel && isActive(localModel));
  const localPin = localProvider ? (session?.pin[localProvider] ?? null) : null;
  const localUsing = localProvider ? (localPin ?? session?.binding[localProvider] ?? localCredList?.active) : undefined;
  const localCurrent = localCreds.find((r) => r.id === localUsing);

  async function pickLocalKey(credentialId: string | null) {
    if (!localModel || !localProvider) return;
    if (sessionId && hasMultiLocalKeys) {
      await pinSessionCredential(sessionId, localProvider, credentialId, queryClient, text);
    }
    await onPickModel(localModel.provider, localModel.id);
  }

  async function pickRemote(rm: Model, credentialId: string | null) {
    const origProv = rm.remoteProvider || rm.id.split("/")[0] || "";
    if (sessionId && origProv) {
      const key = remotePinKey(rm.provider, origProv);
      const currentPin = session?.pin[key] ?? null;
      if (credentialId !== null || currentPin !== null) {
        await pinSessionCredential(sessionId, key, credentialId, queryClient, text);
      }
    }
    await onPickModel(rm.provider, rm.id);
  }

  const hasMultiKeyRemote = row.remoteModels.some((rm) => (rm.remoteCredentials?.length ?? 0) >= 2 && Boolean(sessionId));
  const transportLabel = (kind?: string) =>
    kind === "lan" ? text("LAN", "局域网") : kind === "remote" ? text("Remote", "远端") : "";

  return (
    <div
      data-picker-sources={row.canonicalId}
      {...(hasMultiLocalKeys && localProvider ? { "data-picker-keys": localProvider, "data-current-key": localCurrent?.id } : {})}
    >
      {localModel ? (
        <>
          <div className={cn(GROUP_LABEL, "truncate")}>
            {hasMultiLocalKeys && localCurrent
              ? `${text("This computer", "本机")} · ${credentialName(localCurrent, text)}`
              : text("This computer", "本机")}
          </div>
          {hasMultiLocalKeys && localCredList ? (
            <>
              <DropdownMenuItem
                className={cn(itemCls(false), MENU_ITEM_STATES)}
                onSelect={() => void pickLocalKey(null)}
                data-credential-choice="auto"
              >
                <MenuRow
                  label={text(`Automatic (${strategyLabel(localCredList.strategy, text).toLowerCase()})`, `自动（${strategyLabel(localCredList.strategy, text)}）`)}
                  checked={localActive && !localPin}
                />
              </DropdownMenuItem>
              {localCreds.map((credRow) => {
                const word = credentialWord(credRow, now, text);
                return (
                  <DropdownMenuItem
                    key={credRow.id}
                    className={cn(itemCls(false), MENU_ITEM_STATES)}
                    disabled={!usableNow(credRow, now) && localPin !== credRow.id}
                    onSelect={() => void pickLocalKey(credRow.id)}
                    data-credential-choice={credRow.id}
                  >
                    <MenuRow
                      label={credentialName(credRow, text)}
                      trail={word ? <span className={cn("text-text-muted", usableNow(credRow, now) && credRow.key_tail && "font-mono")}>{word}</span> : undefined}
                      checked={localActive && localPin === credRow.id}
                    />
                  </DropdownMenuItem>
                );
              })}
            </>
          ) : (
            <DropdownMenuItem
              className={cn(itemCls(false), MENU_ITEM_STATES)}
              onSelect={() => void pickLocalKey(null)}
              data-source-choice="local"
            >
              <MenuRow
                label={localCreds[0] ? credentialName(localCreds[0], text) : text("This computer", "本机")}
                trail={localCreds[0]?.key_tail ? <span className="font-mono text-text-muted">····{localCreds[0].key_tail}</span> : undefined}
                checked={localActive}
              />
            </DropdownMenuItem>
          )}
        </>
      ) : null}

      {row.remoteModels.length > 0 ? (
        <>
          {localModel ? <DropdownMenuSeparator className={MENU_SEPARATOR} /> : null}
          {!hasMultiKeyRemote ? (
            <div className={GROUP_LABEL}>{text("Remote computers", "远端电脑")}</div>
          ) : null}
          {row.remoteModels.map((rm, idx) => {
            const rCreds = rm.remoteCredentials ?? [];
            const rActive = isActive(rm);
            const origProv = rm.remoteProvider || rm.id.split("/")[0] || "";
            const rPinKey = origProv ? remotePinKey(rm.provider, origProv) : "";
            const rPin = rPinKey ? (session?.pin[rPinKey] ?? null) : null;
            const machine = rm.remoteMachine || rm.providerLabel || rm.provider;
            const via = transportLabel(rm.remoteTransport);

            if (rCreds.length >= 2 && sessionId) {
              return (
                <div key={`${rm.provider}:${rm.id}`} data-remote-source={rm.provider}>
                  {idx > 0 ? <DropdownMenuSeparator className={MENU_SEPARATOR} /> : null}
                  <div className={cn(GROUP_LABEL, "justify-between")}>
                    <span className="flex min-w-0 items-center gap-1.5 truncate">
                      <Monitor className="size-3.5 shrink-0" aria-hidden="true" />
                      <span className="truncate">{machine}</span>
                    </span>
                    {via ? <span className="shrink-0 font-normal">{via}</span> : null}
                  </div>
                  <DropdownMenuItem
                    className={cn(itemCls(false), MENU_ITEM_STATES)}
                    onSelect={() => void pickRemote(rm, null)}
                    data-remote-credential-choice={`${rm.provider}:auto`}
                  >
                    <MenuRow
                      label={text(
                        `Automatic (${strategyLabel(rm.remoteCredentialStrategy || "in_order", text).toLowerCase()})`,
                        `自动（${strategyLabel(rm.remoteCredentialStrategy || "in_order", text)}）`,
                      )}
                      checked={rActive && !rPin}
                    />
                  </DropdownMenuItem>
                  {rCreds.map((rc) => (
                    <DropdownMenuItem
                      key={rc.id}
                      className={cn(itemCls(false), MENU_ITEM_STATES)}
                      disabled={rc.usable === false && rPin !== rc.id}
                      onSelect={() => void pickRemote(rm, rc.id)}
                      data-remote-credential-choice={`${rm.provider}:${rc.id}`}
                    >
                      <MenuRow
                        label={rc.label || rc.email || rc.id}
                        trail={rc.key_tail ? <span className="font-mono text-text-muted">{rc.key_tail}</span> : undefined}
                        checked={rActive && rPin === rc.id}
                      />
                    </DropdownMenuItem>
                  ))}
                </div>
              );
            }

            const singleCred = rCreds[0];
            const trailText = singleCred?.key_tail || via;
            return (
              <DropdownMenuItem
                key={`${rm.provider}:${rm.id}`}
                className={cn(itemCls(false), MENU_ITEM_STATES)}
                onSelect={() => void pickRemote(rm, null)}
                data-remote-source={rm.provider}
              >
                <Monitor className="size-4 shrink-0 text-text-muted" aria-hidden="true" />
                <span className="min-w-0 flex-1 truncate">{machine}</span>
                {trailText ? (
                  <span className={cn("ms-3 shrink-0 text-fs-xs text-text-muted", singleCred?.key_tail && "font-mono")}>
                    {trailText}
                  </span>
                ) : null}
                {rActive ? <MenuCheck /> : <span className={CHECK_SLOT_PAD} />}
              </DropdownMenuItem>
            );
          })}
        </>
      ) : null}

      {hasMultiLocalKeys && localProvider ? (
        <>
          <DropdownMenuSeparator className={MENU_SEPARATOR} />
          <DropdownMenuItem asChild className={cn(itemCls(false), MENU_ITEM_STATES, "no-underline")} onSelect={onClose}>
            <a
              href={providerPage(localProvider)}
              data-picker-manage-keys
              onClick={(e) => openInPage(e, providerPage(localProvider), navigate)}
            >
              <MenuRow glyph="key-minimalistic" label={text("Manage keys…", "管理密钥…")} />
            </a>
          </DropdownMenuItem>
        </>
      ) : null}
    </div>
  );
}

export function ProviderKeys({ provider, sessionId, onClose }: {
  provider: string;
  sessionId: string | null;
  onClose: () => void;
}) {
  const { text } = useTranslation();
  const queryClient = useQueryClient();
  const { data: list } = useProviderCredentials(provider, true);
  const { data: session } = useSessionCredentials(sessionId);
  const [now] = useState(() => Date.now() / 1000);
  const rows = list?.credentials ?? [];
  if (!sessionId || rows.length < 2 || !list) return null;

  const pin = session?.pin[provider] ?? null;
  const using = pin ?? session?.binding[provider] ?? list.active;
  const current = rows.find((r) => r.id === using);
  const manage = providerPage(provider);

  async function choose(credential: string | null) {
    onClose();
    await pinSessionCredential(sessionId!, provider, credential, queryClient, text);
  }

  return (
    <div data-picker-keys={provider} data-current-key={current?.id}>
      <DropdownMenuSeparator className={MENU_SEPARATOR} />
      <div className={cn(GROUP_LABEL, "truncate")}>
        {text("This conversation uses", "这个对话使用")}{current ? ` ${credentialName(current, text)}` : ""}
      </div>
      <DropdownMenuItem className={cn(itemCls(false), MENU_ITEM_STATES)} onSelect={() => void choose(null)} data-credential-choice="auto">
        <MenuRow label={text(`Automatic (${strategyLabel(list.strategy, text).toLowerCase()})`, `自动（${strategyLabel(list.strategy, text)}）`)} checked={!pin} />
      </DropdownMenuItem>
      <DropdownMenuSeparator className={MENU_SEPARATOR} />
      {rows.map((row) => {
        const word = credentialWord(row, now, text);
        return (
          <DropdownMenuItem
            key={row.id}
            className={cn(itemCls(false), MENU_ITEM_STATES)}
            disabled={!usableNow(row, now) && pin !== row.id}
            onSelect={() => void choose(row.id)}
            data-credential-choice={row.id}
          >
            <MenuRow
              label={credentialName(row, text)}
              trail={word ? <span className={cn("text-text-muted", usableNow(row, now) && row.key_tail && "font-mono")}>{word}</span> : undefined}
              checked={pin === row.id}
            />
          </DropdownMenuItem>
        );
      })}
      <DropdownMenuSeparator className={MENU_SEPARATOR} />
      <DropdownMenuItem asChild className={cn(itemCls(false), MENU_ITEM_STATES, "no-underline")} onSelect={onClose}>
        {/* A plain click (or Enter) changes the route in the page; with a
            modifier the browser opens the href in a new tab and this page stays. */}
        <a href={manage} data-picker-manage-keys
          onClick={(e) => openInPage(e, manage, navigate)}>
          <MenuRow glyph="key-minimalistic" label={text("Manage keys…", "管理密钥…")} />
        </a>
      </DropdownMenuItem>
    </div>
  );
}
