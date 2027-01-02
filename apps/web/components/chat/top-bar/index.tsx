/**
 * Top-bar chip components — the session-scope chips that used to live
 * in the 48px `.topbar` row above the chat. That row is gone (chat
 * chrome is just the 40px tab strip now); the chips live on elsewhere:
 *
 *   - ProjectBadge / AgentBadge (model) / AgentConfigBadge (Agent) /
 *     PermissionBadge → composer bottom row (see composer/index.tsx,
 *     `.sessionChips`)
 *   - connection status → the composer's environment chip; channel
 *     binding → the composer's channel chip (ChannelMenu popover) and
 *     the "+" menu's Channel submenu (environment-row/chips/)
 *
 * Dropdowns delegate to the submodules here (project-menu /
 * agent-selector / permission-menu / channel-menu).
 * 分支入口只剩右栏 History 的 BranchesPanel（原 BranchBadge chip 已删，
 * 与列表重复）。
 */
"use client";

import { useEffect, useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";

import { useSessionStore } from "@/lib/session-store";
import { api } from "@/lib/net/api";
import { useTranslation } from "@/lib/i18n";

import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { HoverTip, TipBody } from "@/components/ui/tooltip";

import { AgentSelector, PICKER_PANEL } from "./menus/agent-selector";
import { TriggerMark } from "./menus/provider-quota";
import { PICKER_QUERY_KEY, triggerMark } from "@/lib/models/provider-state";
import { readCachedModelNames } from "@/lib/session-store/session-ui-snapshot";
import { ModelMark } from "./chips/model-mark";
import { autoDetail, autoLabel, isAuto } from "@/lib/models/auto-model";
import { MENU_PANEL } from "@/components/ui/menu/menu-styles";
import { useBoundChat } from "./bound-chat";
import { useHarness } from "./menus/harness-menu";
import {
  activeHarnessEffort,
  antigravityEffortLabel,
  gatewayModel,
  harnessProvider,
  listedModel,
  listedModelLabel,
  listedModelProvider,
  listedModelVariant,
} from "@/lib/models/harnesses";
import { buttonVariants } from "@/components/ui/button";
import { cn } from "@/lib/utils";

export { ProjectBadge } from "./menus/project-menu";
export { WorkingDirChips } from "./chips/working-dir-chips";
export { PermissionBadge } from "./menus/permission-menu";
export { AgentConfigBadge } from "./menus/agent-config-menu";
export { HarnessBadge } from "./menus/harness-menu";

/* ---- Chips --------------------------------------------------------- */

/** Strip a leading `provider:` qualifier from a model string. The chat
 *  model often arrives provider-qualified ("openai-codex:gpt-5.5") while
 *  the exec model is bare ("gpt-5.5"); this reduces both to the bare id. */
function bareModelId(provider?: string, model?: string): string {
  if (!model) return "";
  return provider && model.startsWith(provider + ":")
    ? model.slice(provider.length + 1)
    : model;
}

/** Agent-chip label: the model's display name (e.g. "GPT-5.5",
 *  "Claude Opus 4.8") — NOT the provider prefix or the lowercase id.
 *  Looks the bare id up in the enabled-models list (which carries each
 *  model's `name`); falls back to the bare id when the model isn't in
 *  that list (custom / not-yet-enabled). */
function fmtAgentLabel(
  provider: string | undefined,
  model: string | undefined,
  nameById: Map<string, string>,
): string {
  const bare = bareModelId(provider, model);
  if (!bare) return "";
  return nameById.get(`${provider ?? ""}:${bare}`) ?? nameById.get(bare) ?? bare;
}

/** The conversation's model as the chip names it: the model the Agent
 *  resolved to when one did, its display name, the provider whose mark it
 *  shows, a mark when that provider needs action, and the harness it runs
 *  in. Shared by the chip and the phone's settings sheet. */
export function useChatModel(rawProvider: string | undefined, rawModel: string | undefined, harnessOpen = false) {
  const { text } = useTranslation();
  const { sessionId, chatKey } = useBoundChat();
  const thinkingKey = sessionId || (chatKey && chatKey !== "__new__" ? chatKey : "");
  const currentThinking = useSessionStore((state) => (thinkingKey
    ? state.composerSettingsBySession[thinkingKey]?.thinking : "") || "");
  const invocation = useSessionStore((state) => chatKey
    ? state.composerSettingsBySession[chatKey]?.agentInvocation : undefined);
  const provider = invocation?.resolvedModel?.provider ?? rawProvider;
  const model = invocation?.resolvedModel?.id ?? rawModel;
  // Enabled-models list (shared cache with the AgentSelector dropdown —
  // same PICKER_QUERY_KEY, so the menu adds no extra fetch) → id-to-display-name map
  // so the chip shows "GPT-5.5" instead of "openai-codex:gpt-5.5". Keyed
  // both by "provider:id" and bare "id" for whichever form the chip has.
  // The same read carries each provider's picker state for the mark.
  const { data: picker } = useQuery({
    queryKey: PICKER_QUERY_KEY,
    queryFn: api.listPickerModels,
  });
  const enabledModels = picker?.models;
  // A small mark on the chip only when this model's provider needs action
  // or its quota warns; the tooltip says which.
  const mark = triggerMark(provider ? picker?.providers[provider] : undefined, text);
  const nameById = useMemo(() => {
    const m = new Map<string, string>();
    if (enabledModels) {
      for (const mdl of enabledModels) {
        if (!mdl.name) continue;
        m.set(`${mdl.provider}:${mdl.id}`, mdl.name);
        m.set(mdl.id, mdl.name);
      }
      return m;
    }
    const cachedNames = readCachedModelNames();
    if (cachedNames) {
      for (const [k, name] of Object.entries(cachedNames)) {
        m.set(k, name);
        const colon = k.indexOf(":");
        if (colon >= 0) m.set(k.slice(colon + 1), name);
      }
    }
    return m;
  }, [enabledModels]);

  // In a harness (Codex) the model is one of its own, named by its listing,
  // or an OpenProgram model run through it, which shows as that model.
  const harness = useHarness(harnessOpen);
  const routed = harness.harness ? gatewayModel(model) : null;
  const activeRemote = !harness.harness && provider && model
    ? enabledModels?.find((m) => m.remoteOpenProgram && m.provider === provider && m.id === model)
    : undefined;
  const markProvider = routed?.provider
    ?? (harness.harness
      ? listedModelProvider(harness.entry, model, provider)
      : activeRemote?.remoteProvider || provider);
  const antigravityModel = harness.harness === "antigravity" && !routed
    ? listedModel(harness.entry, model)
    : undefined;
  const antigravityVariant = antigravityModel ? listedModelVariant(antigravityModel, model) : undefined;
  const antigravityEffort = antigravityModel
    ? activeHarnessEffort(antigravityModel, model, currentThinking, true)
    : "";
  const detail = antigravityModel
    ? (antigravityVariant
        ? (antigravityVariant.default ? text("App default", "沿用 App 设置") : antigravityVariant.label)
        : antigravityEffort ? antigravityEffortLabel(antigravityEffort) : "")
    : activeRemote?.remoteMachine ?? "";
  const harnessLabel = harness.harness && !routed
    // Antigravity splits base label and effort/variant detail onto the same chip.
    ? (antigravityModel?.label ?? listedModelLabel(harness.entry, model) ?? (model ?? "").replace(/^[^:/]+:/, ""))
    : null;
  const label = harnessLabel ?? (!routed && isAuto(provider) ? autoLabel(text) : routed
    ? fmtAgentLabel(routed.provider, routed.model, nameById)
    : fmtAgentLabel(provider, model, nameById));
  const providerLabel = (provider && enabledModels?.find((m) => m.provider === provider)?.providerLabel) || provider;
  // `ready` once the model list is read: until then the label may be
  // an id or empty, not the name it will settle on.
  return { provider, model, label, detail, mark, markProvider, harness, providerLabel, ready: !!picker };
}

/** The model menu's rows for a conversation's model (AgentSelector), in
 *  whichever menu holds them: the chip's dropdown or the phone's sheet. */
export function ChatModelMenuBody({ chat, onClose }: {
  chat: ReturnType<typeof useChatModel>;
  onClose: () => void;
}) {
  const { harness, provider, model } = chat;
  return (
    <AgentSelector
      currentProvider={provider}
      currentModel={model}
      onClose={onClose}
      harness={harness.harness ? {
        id: harness.harness,
        provider: harnessProvider(harness.harness) ?? provider ?? "",
        entry: harness.entry,
      } : undefined}
    />
  );
}

/** The conversation's chat model chip. Which Agent it runs with is the
 *  neighbouring AgentConfigBadge. */
export function AgentBadge({
  id,
  locked,
  provider,
  model,
}: {
  id: string;
  locked: boolean;
  provider?: string;
  model?: string;
}) {
  const [open, setOpen] = useState(false);
  const { text } = useTranslation();
  const chat = useChatModel(provider, model, open);
  const { label, detail, mark, markProvider } = chat;

  // A `topbar-close-menus` event (fired by another top-bar dropdown)
  // closes this menu, so only one is ever open.
  useEffect(() => {
    const close = () => setOpen(false);
    window.addEventListener("topbar-close-menus", close);
    return () => window.removeEventListener("topbar-close-menus", close);
  }, []);

  function onOpenChange(next: boolean) {
    if (locked) return;
    if (next) {
      window.dispatchEvent(new Event("topbar-close-menus"));
    }
    setOpen(next);
  }

  const fullLabel = detail ? `${label} ${detail}` : label;
  // Tooltip carries the "what is this chip" intro, so the chip itself
  // shows only the provider's logo — plus the model name when one is set.
  const tipBody = (
    <TipBody
      title={text(`Model: ${fullLabel || "none"}`, `模型：${fullLabel || "未选择"}`)}
      detail={mark
        ? `${chat.providerLabel} · ${mark.detail}`
        : isAuto(chat.provider) ? autoDetail(text)
        : text("Talks with you and plans the work. Click to change model.", "和你对话并规划工作。点击更换模型。")}
    />
  );
  return (
    <DropdownMenu open={open} onOpenChange={onOpenChange} modal={false}>
      <HoverTip label={tipBody}>
        <DropdownMenuTrigger asChild>
          <button
            type="button"
            id={id}
            data-control="model"
            className={cn(buttonVariants({ variant: "elevated", size: "sm" })) + " runtime-badge agent-badge" + (locked ? " locked" : "")}
          >
            {mark ? (
              <span className="relative inline-flex">
                <ModelMark provider={markProvider} />
                <TriggerMark tone={mark.tone} />
                {/* The dot is drawn only; its meaning is read out here. */}
                <span className="sr-only">{mark.detail}</span>
              </span>
            ) : (
              <ModelMark provider={markProvider} />
            )}
            {label ? (
              <span className="badge-details">
                {label}
                {detail ? <span className="ml-1.5 text-text-muted">{detail}</span> : null}
              </span>
            ) : null}
          </button>
        </DropdownMenuTrigger>
      </HoverTip>
      <DropdownMenuContent
        side="top"
        align="end"
        /* 9 = 10px band gap − 1px 输入框外扩 ring：底部一排弹层底缘
           与输入框可见边缘完全贴合。 */
        sideOffset={9}
        onCloseAutoFocus={(e) => e.preventDefault()}
        className={cn(MENU_PANEL, PICKER_PANEL, "text-text-primary")}
      >
        <ChatModelMenuBody chat={chat} onClose={() => setOpen(false)} />
      </DropdownMenuContent>
    </DropdownMenu>
  );
}
