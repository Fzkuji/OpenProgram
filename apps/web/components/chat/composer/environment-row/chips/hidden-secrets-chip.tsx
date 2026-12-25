"use client";

import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";

import { SolarIcon } from "@/components/solar-icons";
import { buttonVariants } from "@/components/ui/button";
import { GROUP_LABEL, MENU_NOTE, MENU_NOTE_ERROR, MENU_PANEL, MENU_SEPARATOR, itemCls } from "@/components/ui/menu/menu-styles";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { SimpleSelect } from "@/components/ui/select";
import { HoverTip, TipBody } from "@/components/ui/tooltip";
import { useTranslation } from "@/lib/i18n";
import { navigate } from "@/lib/nav/navigate";
import { useChanged } from "@/lib/net/ws/changes";
import {
  allowSecret, placeText, readHiddenSecrets, redactionError, type ConversationSecrets, type SecretAllowance,
} from "@/lib/settings/request-redaction";
import { cn } from "@/lib/utils";
import { useBoundChat } from "../../../top-bar/bound-chat";

/** The keys, tokens and passwords of this conversation that go to the model
 *  provider as placeholders, by kind and name. The menu lets the model see one:
 *  for one reply, in the project or always, and hides it again. Drawn once
 *  something was hidden, with what its caller read (`given`). */
export function HiddenSecretsChip({ given }: { given: ConversationSecrets | null }) {
  const { text } = useTranslation();
  const { sessionId } = useBoundChat();
  const [view, setView] = useState<ConversationSecrets | null>(given);
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [drawnSession, setDrawnSession] = useState(sessionId);
  if (drawnSession !== sessionId) {
    setDrawnSession(sessionId);
    setError("");
    setOpen(false);
  }
  const [taken, setTaken] = useState(given);
  if (taken !== given) {
    setTaken(given);
    setView(given);
  }
  const shown = useRef(sessionId);
  useLayoutEffect(() => { shown.current = sessionId; });

  const refresh = useCallback(async () => {
    if (!sessionId) return;
    const read = await readHiddenSecrets(sessionId);
    if (shown.current === sessionId) setView(read);
  }, [sessionId]);

  // An allowance for one reply ends with the turn that used it.
  useChanged("runs", () => (view?.secrets.some((row) => row.allowed === "once") ? refresh() : undefined), sessionId ? [sessionId] : []);
  useEffect(() => {
    const close = () => setOpen(false);
    window.addEventListener("topbar-close-menus", close);
    return () => window.removeEventListener("topbar-close-menus", close);
  }, []);

  if (!sessionId || !view?.secrets.length) return null;

  const hidden = view.secrets.filter((row) => !row.allowed).length;
  const label = !view.enabled ? text("Redaction off", "未隐去密钥") : hidden ? text(`${hidden} hidden`, `已隐去 ${hidden} 项`) : text("Secrets shown", "密钥可见");
  const options: { value: SecretAllowance; label: string }[] = [
    { value: "", label: text("Hidden", "隐去") },
    { value: "once", label: text("Show for one reply", "仅在一次回复中可见") },
    ...(view.project.id ? [{ value: "project" as const, label: text(`Show in ${view.project.name}`, `在 ${view.project.name} 中可见`) }] : []),
    { value: "always", label: text("Always show", "始终可见") },
  ];
  const allow = async (id: string, scope: SecretAllowance) => {
    if (busy) return;
    setBusy(true);
    setError("");
    try {
      const next = await allowSecret(sessionId, id, scope);
      if (shown.current === sessionId) setView(next);
    } catch (failure) {
      setError(redactionError(failure, text));
    } finally {
      setBusy(false);
    }
  };
  const onOpenChange = (next: boolean) => {
    if (next) {
      window.dispatchEvent(new Event("topbar-close-menus"));
      void refresh().catch(() => undefined);
    }
    setOpen(next);
  };
  const title = text("Secrets hidden from the model provider", "未发给模型服务商的密钥");

  return (
    <Popover open={open} onOpenChange={onOpenChange}>
      <HoverTip label={<TipBody title={title}
        detail={text("The provider gets a placeholder. Files, commands and this chat keep the real value.", "服务商收到的是占位符。文件、命令和这个会话里仍是真实值。")} />}>
        <PopoverTrigger asChild>
          <button type="button" className={cn(buttonVariants({ variant: "elevated", size: "sm" }), "status-badge")}
            aria-label={`${title}: ${label}`} data-hidden-secrets={view.enabled ? hidden : 0}>
            <SolarIcon name={view.enabled && hidden ? "eye-closed" : "key-minimalistic"} size={16} fit="fill" aria-hidden="true" />
            <span className="badge-short">{label}</span>
          </button>
        </PopoverTrigger>
      </HoverTip>
      <PopoverContent side="top" align="start" sideOffset={10} className="w-auto border-0 bg-transparent p-0 shadow-none">
        <div className={cn(MENU_PANEL, "w-[320px]")}>
          <div className={GROUP_LABEL}>{title}</div>
          <div className={cn(MENU_NOTE, "max-w-none whitespace-normal")}>
            {view.enabled
              ? text("The provider gets a placeholder. Files, commands and this chat keep the real value.", "服务商收到的是占位符。文件、命令和这个会话里仍是真实值。")
              : text("Redaction is off now: new requests hold the real values.", "隐去密钥现已关闭：新的请求包含真实值。")}
          </div>
          {view.secrets.map((row) => (
            <div key={row.id} className="flex flex-col gap-1 px-1.5 py-1" data-secret={row.id}>
              <div className="flex min-w-0 items-baseline gap-1.5 text-fs-base">
                <span className="shrink-0">{text(row.label, row.label_zh)}</span>
                {row.name ? <code className="min-w-0 truncate font-mono text-fs-xs text-text-muted">{row.name}</code> : null}
              </div>
              <div className="flex items-center justify-between gap-2">
                <span className="min-w-0 truncate text-fs-xs text-text-muted">{placeText(row.place, text)}</span>
                <SimpleSelect
                  size="sm"
                  value={row.allowed}
                  disabled={busy || !view.enabled}
                  onValueChange={(scope) => void allow(row.id, scope)}
                  aria-label={text(`What the provider gets for ${row.name || row.label}`, `服务商收到的 ${row.name || row.label_zh}`)}
                  options={options}
                />
              </div>
            </div>
          ))}
          {error ? <div className={cn(MENU_NOTE, MENU_NOTE_ERROR, "whitespace-normal")} role="alert">{error}</div> : null}
          <div className={MENU_SEPARATOR} />
          <button type="button" className={cn(itemCls(false), "w-full text-left")}
            onClick={() => { setOpen(false); navigate("/settings/providers?show=behavior#request-redaction"); }}>
            <SolarIcon name="shield-check" size={16} fit="fill" aria-hidden="true" />
            <span className="min-w-0 flex-1 truncate">{text("Redaction settings", "隐去密钥的设置")}</span>
          </button>
        </div>
      </PopoverContent>
    </Popover>
  );
}
