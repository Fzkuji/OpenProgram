"use client";

/**
 * Model selector — the content of the chat model `<AgentBadge />`
 * popover.
 *
 * Lists every model the user enabled in Settings, grouped by provider.
 * With more than one provider the panel lists providers and each opens
 * its models in a DropdownMenuSub, the same submenu the sidebar's
 * conversation menu uses (hover, click or →, Radix's pointer grace);
 * the provider of the current model shows that model's name where the
 * others show a count.
 * Chat picks always pin the current conversation (`/api/model`), using
 * the draft `local_*` id when the backend has not acked yet, on the branch
 * the pane shows (`pickBranchModel`), selected or not.
 *
 * Provider state lives here, not beside the composer
 * (docs/reference/design/providers/provider-management.html#chat): a
 * provider that needs action shows its state word and its row leads to the
 * fix; a window or key limit half used shows a ring of % left; the submenu
 * header carries the provider's quota rows; the menu ends with Manage
 * providers. A provider with two or more credentials ends its models with
 * "Key: <name> · Auto ›", whose submenu pins this conversation to one
 * (provider-keys.tsx). With no provider connected the menu says so and opens Add
 * provider. The state comes with the models (`providers`) and follows each
 * `provider_quota` frame; opening the menu reads the status route, which
 * also reads quota endpoints older than ten minutes in the background.
 *
 * Auto comes first where OpenProgram's own loop runs the conversation: each
 * message then goes to a model chosen for it (lib/models/auto-model.ts).
 *
 * A conversation a harness (Codex) runs lists that harness's own models
 * first, then the providers above under "Through OpenProgram": their models
 * run in the harness through OpenProgram (`openprogram:<provider>/<model>`).
 *
 * Positioning / click-outside / portal are handled by the shadcn
 * <DropdownMenu> in `index.tsx`; this file renders its rows.
 */

import { useCallback, useEffect, useRef, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { ChevronRight, ExternalLink } from "lucide-react";
import { SearchInput } from "@/components/ui/search-input";

import { useBoundChat } from "../bound-chat";
import { pickBranchModel } from "@/lib/agents/model-pick";
import { api } from "@/lib/net/api";
import { updatePendingAgentModel } from "@/lib/agents/start-conversation";
import { useTranslation } from "@/lib/i18n";
import {
  CHECK_SLOT_PAD,
  GROUP_LABEL,
  MENU_ITEM_STATES,
  MENU_NOTE,
  MENU_PANEL,
  MENU_SEPARATOR,
  MENU_TAG,
  itemCls,
} from "@/components/ui/menu/menu-styles";
import { MenuCheck } from "@/components/ui/menu/menu-check";
import { SolarIcon } from "@/components/solar-icons";
import { ModelMark } from "../chips/model-mark";
import {
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuSub,
  DropdownMenuSubContent,
  DropdownMenuSubTrigger,
} from "@/components/ui/dropdown-menu";
import { cn } from "@/lib/utils";
import { showToast } from "@/lib/format-utils/toast";
import type { PickerProvider, ProviderStatusPayload } from "@/lib/settings/provider-status.generated";
import {
  PICKER_LIMITS_QUERY_KEY,
  PICKER_QUERY_KEY,
  PROVIDERS_PAGE,
  addProviderPage,
  fixLink,
  headerRows,
  needsAction,
  providerPage,
  quotaSummary,
  stateWord,
  type Text,
} from "@/lib/models/provider-state";
import { MenuRow } from "@/components/ui/menu/menu-parts";
import { AUTO, autoDetail, autoLabel, isAuto, matchesAuto } from "@/lib/models/auto-model";
import {
  groupUnifiedModels,
  modelNeedsThirdLevel,
  remotePinKey,
  totalModelRoutes,
  type UnifiedModelRow,
  type UnifiedProviderGroup,
} from "@/lib/models/unified-picker";
import { ModelSourcesMenu, useProviderCredentials, useSessionCredentials } from "./provider-keys";
import { credentialName } from "@/components/settings/providers/detail/credential-model";
import { QuotaRing, QuotaRows, StateWord } from "./provider-quota";
import {
  activeHarnessEffort,
  agentName,
  antigravityEffortLabel,
  gatewayRef,
  listedModel,
  listedModelVariant,
  type Harness,
  type HarnessModel,
} from "@/lib/models/harnesses";
import { useSessionStore } from "@/lib/session-store";
import { useProjectMachine } from "../use-project-machine";
import { cachedFetch } from "@/lib/prefs/settings-cache";
import { PROVIDER_STATUS_URL } from "@/lib/settings/settings-urls";
import { HarnessUpdateRows } from "./harness-update";

type EnabledModel = Awaited<ReturnType<typeof api.listEnabledModels>>[number];

const fetchStatus = () => cachedFetch<ProviderStatusPayload>(PROVIDER_STATUS_URL);

/** The model list and the pick, for whichever menu shows them: the
 *  dropdown below, or the phone's settings popup (phone-composer-bar.tsx). */
export function useModelPicker({
  currentProvider,
  currentModel,
  onClose,
  onPick,
  harness,
  probe = true,
}: {
  currentProvider?: string;
  currentModel?: string;
  onClose: () => void;
  onPick?: (provider: string, model: string) => void;
  harness?: { id: string; provider: string; entry?: Harness };
  /** Ask local servers again on mount: when the list is opened. */
  probe?: boolean;
}) {
  const { sessionId: currentSessionId, chatKey } = useBoundChat();
  const { t, text } = useTranslation();
  // The top bar reads the same key on mount, so the menu opens on cached
  // models. A failed read is asked again quietly with the app's default
  // (TanStack's backoff; a 4xx answer is final).
  const { data } = useQuery({
    queryKey: PICKER_QUERY_KEY,
    queryFn: api.listPickerModels,
  });
  // Opening is when a local server's state can have changed unannounced:
  // the menu draws the kept answer at once and asks local servers again;
  // an unchanged answer keeps the same data, so nothing redraws.
  const queryClient = useQueryClient();
  useEffect(() => {
    if (!probe) return;
    void queryClient.fetchQuery({
      queryKey: PICKER_QUERY_KEY,
      queryFn: api.listPickerModelsProbingLocal,
      staleTime: 0,
    }).catch(() => {});
  }, [queryClient, probe]);
  const models = data?.models;
  const states = data?.providers ?? {};
  // Quota rows for the submenu headers, and whether any provider is
  // connected at all. Reading it also reads stale quota endpoints.
  const { data: status, isError: statusFailed } = useQuery({
    queryKey: PICKER_LIMITS_QUERY_KEY,
    queryFn: fetchStatus,
  });
  const limitsOf = (id: string) => status?.providers.find((p) => p.id === id)?.quota?.limits ?? [];
  // Group headings name the provider as Settings does: the enabled list
  // carries the label, so the rows never show an id that a later fetch
  // renames; one way of a company reached several ways reads "OpenAI · ChatGPT".
  const providerName = (id: string) => {
    const named = states[id];
    if (named?.name) return text(named.name, named.name_zh || named.name);
    return models?.find((m) => m.provider === id)?.providerLabel
      || status?.providers.find((p) => p.id === id)?.label || id;
  };

  // In a harness, an OpenProgram model is that harness's gateway model. Codex
  // and Claude Code reach OpenProgram's models through the gateway; DeepSeek
  // Harness runs only its own. An SSH host does not reach the gateway.
  const gateway = !harness || (harness.id === "codex" || harness.id === "claude-code") && harness.entry?.gateway !== false;
  const pick = (provider: string, model: string) => harness
    ? pickModel(harness.provider, gatewayRef(provider, model))
    : pickModel(provider, model);

  async function pickModel(provider: string, model: string, thinkingEffort?: string) {
    onClose();
    if (onPick) {
      onPick(provider, model);
      return;
    }
    try {
      let sid: string | undefined =
        currentSessionId ||
        (chatKey && chatKey !== "__new__" ? chatKey : undefined);
      if (!sid) {
        const { useCenterTabs } = await import("@/lib/tabs/center-tabs-store");
        const { newSession } = await import("@/lib/runtime-bridge/session/conversations");
        const tabs = useCenterTabs.getState();
        const existing = tabs.tabs.find(
          (tab: { kind: string; draft?: boolean; sessionId?: string }) =>
            tab.kind === "session" && tab.draft && tab.sessionId,
        );
        sid = existing?.sessionId ?? tabs.openDraftSessionTab();
        if (!sid) return;
        newSession(sid);
      }
      if (await updatePendingAgentModel(sid, { provider, id: model }, thinkingEffort)) return;
      await pickBranchModel(sid, provider, model, thinkingEffort);
    } catch (e) {
      showToast(t("agent.switch_failed") + String(e), { tone: "error" });
    }
  }

  // Group enabled models by provider, preserving first-seen order.
  const byProvider: { provider: string; models: EnabledModel[] }[] = [];
  for (const m of models ?? []) {
    let group = byProvider.find((g) => g.provider === m.provider);
    if (!group) {
      group = { provider: m.provider, models: [] };
      byProvider.push(group);
    }
    group.models.push(m);
  }

  const isActive = (m: EnabledModel) => harness
    ? currentProvider === harness.provider && currentModel === gatewayRef(m.provider, m.id)
    : currentProvider === m.provider &&
      (currentModel === m.id || currentModel === `${m.provider}:${m.id}`);
  return { data, models, states, status, statusFailed, limitsOf, providerName, gateway, pick, pickModel, byProvider, isActive, currentSessionId };
}

export function AgentSelector({
  currentProvider,
  currentModel,
  onClose,
  onPick,
  harness,
}: {
  currentProvider?: string;
  currentModel?: string;
  onClose: () => void;
  /** The harness the conversation runs in: its models come first, and a
   *  provider's model runs in it through OpenProgram. */
  harness?: { id: string; provider: string; entry?: Harness };
  /** Use the chosen model for something else than this chat's composer
   *  (the spent-quota card re-sends with it). */
  onPick?: (provider: string, model: string) => void;
}) {
  const { t, text } = useTranslation();
  const {
    models, states, status, statusFailed, limitsOf, providerName, gateway, pick, pickModel, byProvider, isActive, currentSessionId,
  } = useModelPicker({ currentProvider, currentModel, onClose, onPick, harness });
  const { chatKey } = useBoundChat();
  const thinkingKey = currentSessionId || (chatKey && chatKey !== "__new__" ? chatKey : "");
  const currentThinking = useSessionStore((s) => (thinkingKey ? s.composerSettingsBySession?.[thinkingKey]?.thinking : "") || "");
  const antigravityAppThread = useSessionStore((s) => {
    const own = thinkingKey ? s.agentSettingsBySession?.[thinkingKey] : undefined;
    return Boolean((own ?? s.agentSettings)?.chat?.antigravity_app_thread);
  });
  const [search, setSearch] = useState("");
  const scrollRef = useRef<HTMLDivElement | null>(null);
  const [hasMoreBelow, setHasMoreBelow] = useState(false);

  const harnessModels = harness?.entry?.models ?? [];
  const machine = useProjectMachine();
  const totalModelCount = (gateway ? (models?.length ?? 0) : 0) + harnessModels.length;
  const showSearch = totalModelCount > 8;
  const trimmedSearch = search.trim().toLowerCase();

  const updateScrollFade = useCallback(() => {
    const el = scrollRef.current;
    if (!el) return;
    setHasMoreBelow(el.scrollTop + el.clientHeight < el.scrollHeight - 2);
  }, []);

  useEffect(() => {
    updateScrollFade();
    const el = scrollRef.current;
    if (!el || typeof ResizeObserver === "undefined") return;
    const ro = new ResizeObserver(updateScrollFade);
    ro.observe(el);
    return () => ro.disconnect();
  }, [updateScrollFade, models?.length, harnessModels.length, trimmedSearch]);

  const unifiedGroups = groupUnifiedModels(models ?? [], providerName);
  const { data: sessionCreds } = useSessionCredentials(currentSessionId || null);

  // The submenu header: the provider's state, quota rows and balance.
  const header = (id: string, withName: boolean) => (
    <ProviderHeader name={withName ? providerName(id) : null} id={id} state={states[id]} limits={limitsOf(id)} text={text} />
  );

  // A harness runs the model it is given, so it has no choice per message.
  const autoRow = !harness && models?.length && (!trimmedSearch || matchesAuto(trimmedSearch)) ? (
    <DropdownMenuItem
      onSelect={() => void pickModel(AUTO.provider, AUTO.model)}
      className={cn(itemCls(false), MENU_ITEM_STATES)}
      data-tip={autoDetail(text)}
      data-picker-auto
    >
      <MenuRow icon={<ModelMark provider={AUTO.provider} />} label={autoLabel(text)} checked={isAuto(currentProvider)} />
    </DropdownMenuItem>
  ) : null;

  const noProvider = !!status && status.providers.length === 0;

  const filteredHarnessModels = trimmedSearch
    ? harnessModels.filter((m) =>
        m.label.toLowerCase().includes(trimmedSearch)
        || m.id.toLowerCase().includes(trimmedSearch)
        || (m.variants?.some((v) => v.label.toLowerCase().includes(trimmedSearch) || v.id.toLowerCase().includes(trimmedSearch)) ?? false)
        || (harness?.entry?.label ?? "").toLowerCase().includes(trimmedSearch),
      )
    : harnessModels;

  const filteredProviderModels = trimmedSearch && gateway
    ? (models ?? []).filter((m) =>
        (m.name || "").toLowerCase().includes(trimmedSearch)
        || m.id.toLowerCase().includes(trimmedSearch)
        || providerName(m.provider).toLowerCase().includes(trimmedSearch)
        || (m.remoteMachine || "").toLowerCase().includes(trimmedSearch)
        || (m.remoteProviderLabel || "").toLowerCase().includes(trimmedSearch),
      )
    : [];

  // No models read yet (or the read is being asked again): no rows and no
  // "nothing enabled" note, which would be untrue.
  const body = !models ? null : models.length === 0 ? (
    noProvider ? (
      // Nothing connected: say so, and open Add provider (the Providers
      // page's empty state offers the common providers and any env keys).
      <>
        <div className={MENU_NOTE}>{text("No model provider connected.", "还没有接入模型服务商。")}</div>
        <DropdownMenuItem asChild className={cn(itemCls(false), MENU_ITEM_STATES, "no-underline")}>
          <a href={addProviderPage()} onClick={onClose} data-picker-add-provider>
            <MenuRow glyph="add-circle" label={text("Add provider", "添加服务商")} />
          </a>
        </DropdownMenuItem>
      </>
    ) : status || statusFailed ? (
      <div className={MENU_NOTE}>
        {t("agent.no_enabled_models")}{" "}
        <a href={PROVIDERS_PAGE} onClick={onClose} className="text-accent-blue no-underline">
          {t("agent.enable_models")} →
        </a>
      </div>
    ) : null
  ) : unifiedGroups.length === 1 ? (
    // One canonical provider has nothing to choose between: its models directly.
    <SingleProvider
      id={unifiedGroups[0].provider}
      name={unifiedGroups[0].label}
      state={unifiedGroups[0].localProviderId ? states[unifiedGroups[0].localProviderId] : undefined}
      header={unifiedGroups[0].localProviderId ? header(unifiedGroups[0].localProviderId, false) : null}
      text={text}
      onClose={onClose}
    >
      <UnifiedProviderModels
        group={unifiedGroups[0]}
        sessionId={currentSessionId || null}
        session={sessionCreds}
        isActive={isActive}
        onPick={pick}
        onClose={onClose}
      />
    </SingleProvider>
  ) : (
    // One grid for every provider row: the model names start after the
    // longest provider name, so the columns never overlap row to row. The
    // trailing column is as wide as its widest entry, and a state word
    // never gives way: when the panel is at its widest, the provider name
    // is what shortens.
    <div className="grid grid-cols-[minmax(0,max-content)_auto_auto]">
      {unifiedGroups.map((group) => {
        const activeRow = group.models.find((r) => (r.localModel && isActive(r.localModel)) || r.remoteModels.some(isActive));
        const localId = group.localProviderId;
        return (
          <ProviderRow
            key={group.provider}
            id={group.provider}
            name={group.label}
            state={localId ? states[localId] : undefined}
            current={activeRow?.name}
            count={group.models.length}
            header={localId ? header(localId, true) : null}
            text={text}
            onClose={onClose}
          >
            <UnifiedProviderModels
              group={group}
              sessionId={currentSessionId || null}
              session={sessionCreds}
              isActive={isActive}
              onPick={pick}
              onClose={onClose}
            />
          </ProviderRow>
        );
      })}
    </div>
  );

  const listContent = trimmedSearch ? (
    filteredHarnessModels.length === 0 && filteredProviderModels.length === 0 && !autoRow ? (
      <div className={cn(MENU_NOTE, "pt-1")}>{text("No matching models.", "没有匹配的模型。")}</div>
    ) : (
      <>
        {autoRow}
        {harness && filteredHarnessModels.length > 0 ? (
          <>
            <div className={GROUP_LABEL}>{harness.entry?.label ?? agentName(harness.id) ?? harness.id}</div>
            {filteredHarnessModels.map((m) => (
              <HarnessModelRow
                key={m.id}
                harness={harness}
                model={m}
                currentProvider={currentProvider}
                currentModel={currentModel}
                currentThinking={currentThinking}
                pickModel={pickModel}
                text={text}
              />
            ))}
          </>
        ) : null}
        {filteredProviderModels.length > 0 ? (
          <>
            {harness && filteredHarnessModels.length > 0 ? <DropdownMenuSeparator className={MENU_SEPARATOR} /> : null}
            <div className={GROUP_LABEL}>{harness ? text("Through OpenProgram", "通过 OpenProgram") : text("Models", "模型")}</div>
            {filteredProviderModels.map((m) => (
              <DropdownMenuItem
                key={`${m.provider}:${m.id}`}
                onSelect={() => void pick(m.provider, m.id)}
                className={cn(itemCls(false), MENU_ITEM_STATES)}
              >
                <ModelMark provider={m.remoteOpenProgram ? (m.remoteProvider || m.provider) : m.provider} className="shrink-0" />
                <span className="flex min-w-0 flex-1 items-center gap-[6px]">
                  <span className="truncate">{m.name}</span>
                  <span className="shrink-0 truncate text-fs-2xs text-text-muted">
                    {m.remoteOpenProgram ? (m.remoteMachine || providerName(m.provider)) : providerName(m.provider)}
                  </span>
                </span>
                {isActive(m) ? <MenuCheck /> : <span className={CHECK_SLOT_PAD} />}
              </DropdownMenuItem>
            ))}
          </>
        ) : null}
      </>
    )
  ) : (
    <>
      {harness ? (
        <>
          {/* The harness's own models, then OpenProgram's run through it. */}
          <div className={GROUP_LABEL}>{harness.entry?.label ?? agentName(harness.id) ?? harness.id}</div>
          {harnessModels.map((m) => (
            <HarnessModelRow
              key={m.id}
              harness={harness}
              model={m}
              currentProvider={currentProvider}
              currentModel={currentModel}
              currentThinking={currentThinking}
              pickModel={pickModel}
              text={text}
            />
          ))}
          {harness.entry ? <HarnessUpdateRows harness={harness.entry} /> : null}
          {harness.id === "antigravity" && antigravityAppThread ? (
            <>
              <DropdownMenuSeparator className={MENU_SEPARATOR} />
              <div className={MENU_NOTE} data-antigravity-app-sync-note="">
                {text(
                  "Active Antigravity App chats switch models inside Antigravity and sync back here automatically.",
                  "已连接的 Antigravity App 对话需在 Antigravity 中切换模型，切换后会自动同步到这里。",
                )}
              </div>
            </>
          ) : null}
          {gateway ? (
            <>
              <DropdownMenuSeparator className={MENU_SEPARATOR} />
              <div className={GROUP_LABEL}>{text("Through OpenProgram", "通过 OpenProgram")}</div>
            </>
          ) : null}
        </>
      ) : (
        /* Grammar-A header naming the dimension. */
        <>
          <div className={GROUP_LABEL}>{text("Models", "模型")}</div>
          {autoRow}
        </>
      )}
      {/* Nothing until the list arrives, or the empty-state note flashes. */}
      {gateway ? body : null}
      {harness?.entry?.gateway === false && machine ? (
        <div className={MENU_NOTE}>
          {text(
            `${harness.entry.label} on ${machine.name} runs its own models: OpenProgram's are not reached from there.`,
            `${machine.name} 上的 ${harness.entry.label} 运行它自己的模型：从那里无法访问 OpenProgram 的模型。`,
          )}
        </div>
      ) : null}
    </>
  );

  return (
    <>
      {showSearch ? (
        <div className="px-1 pt-0.5 pb-1" data-model-search="">
          <SearchInput
            value={search}
            onChange={setSearch}
            onKeyDown={(e) => {
              if (e.key !== "Escape" && e.key !== "ArrowDown" && e.key !== "ArrowUp") {
                e.stopPropagation();
              }
            }}
            placeholder={text("Search models…", "搜索模型…")}
            aria-label={text("Search models", "搜索模型")}
            className="h-[var(--ui-button-h-sm)] w-full"
          />
        </div>
      ) : null}
      <div className="relative min-h-0 flex-1">
        <div
          ref={scrollRef}
          onScroll={updateScrollFade}
          className="max-h-[min(42vh,340px)] overflow-y-auto"
        >
          {listContent}
        </div>
        {hasMoreBelow ? (
          <div
            aria-hidden="true"
            className="pointer-events-none absolute inset-x-0 bottom-0 h-6 bg-gradient-to-t from-popover to-transparent"
          />
        ) : null}
      </div>
      {gateway && models && !noProvider ? (
        <>
          <DropdownMenuSeparator className={MENU_SEPARATOR} />
          {isAuto(currentProvider) && !harness ? (
            <DropdownMenuItem asChild className={cn(itemCls(false), MENU_ITEM_STATES, "no-underline")}>
              <a href={`${PROVIDERS_PAGE}?show=behavior`} onClick={onClose} data-picker-auto-models>
                <MenuRow glyph="stars" label={text("Models Auto uses", "自动使用的模型")} />
              </a>
            </DropdownMenuItem>
          ) : null}
          <DropdownMenuItem asChild className={cn(itemCls(false), MENU_ITEM_STATES, "no-underline")}>
            <a href={PROVIDERS_PAGE} onClick={onClose} data-picker-manage>
              {/* A plain link to Settings, not a submenu: no chevron. */}
              <MenuRow glyph="settings-minimalistic" label={text("Manage providers", "管理服务商")} />
            </a>
          </DropdownMenuItem>
        </>
      ) : null}
    </>
  );
}

/** One harness model row: opens a DropdownMenuSub for models with submenu
 *  variants (such as Antigravity's Orchestrator) or Antigravity thinking-effort
 *  levels, and renders a direct row otherwise. */
function HarnessModelRow({
  harness,
  model: m,
  currentProvider,
  currentModel,
  currentThinking,
  pickModel,
  text,
}: {
  harness: { id: string; provider: string; entry?: Harness };
  model: HarnessModel;
  currentProvider?: string;
  currentModel?: string;
  currentThinking: string;
  pickModel: (provider: string, model: string, thinkingEffort?: string) => Promise<void>;
  text: Text;
}) {
  const active = currentProvider === harness.provider && listedModel(harness.entry, currentModel)?.id === m.id;
  const mark = m.provider ?? harness.provider;

  if (m.variants && m.variants.length > 0) {
    const activeVariant = active ? listedModelVariant(m, currentModel) : undefined;
    const defaultVariant = m.variants.find((v) => !v.default) ?? m.variants[0];
    const variantLabel = (v: NonNullable<HarnessModel["variants"]>[number]) =>
      v.default && v.id === "gemini-pro-orchestrator" ? text("App default", "沿用 App 设置") : v.label;
    const shownVariant = activeVariant ?? defaultVariant;
    const trail = shownVariant ? variantLabel(shownVariant) : undefined;
    const isAntigravityOrchestrator = harness.id === "antigravity" && m.id === "gemini-pro-orchestrator";
    return (
      <DropdownMenuSub>
        <DropdownMenuSubTrigger className={cn(itemCls(false), MENU_ITEM_STATES)} data-harness-model={m.id}>
          <MenuRow
            icon={<ModelMark provider={activeVariant?.provider ?? mark} />}
            label={m.label}
            trail={trail}
            checked={active}
            submenu
          />
        </DropdownMenuSubTrigger>
        <DropdownMenuSubContent className={cn(MENU_PANEL, "max-w-[260px] text-text-primary")}>
          {m.variants.map((variant) => {
            const picked = active && (currentModel === variant.id || (Boolean(variant.default) && currentModel === m.id));
            return (
              <DropdownMenuItem
                key={variant.id}
                onSelect={() => void pickModel(harness.provider, variant.id)}
                className={cn(itemCls(false), MENU_ITEM_STATES)}
                data-harness-variant={variant.id}
              >
                <MenuRow
                  icon={variant.provider ? <ModelMark provider={variant.provider} /> : undefined}
                  label={variantLabel(variant)}
                  checked={picked}
                />
              </DropdownMenuItem>
            );
          })}
          {isAntigravityOrchestrator ? (
            <>
              <DropdownMenuSeparator className={MENU_SEPARATOR} />
              <div className={MENU_NOTE}>
                {text(
                  "Other planners (Carbon, Claude Opus 5.5) and planner effort follow Antigravity → Settings → Models.",
                  "Carbon、Claude Opus 5.5 及规划力度沿用 Antigravity「设置 → 模型」中的配置。",
                )}
              </div>
            </>
          ) : null}
        </DropdownMenuSubContent>
      </DropdownMenuSub>
    );
  }

  const efforts = (m.efforts ?? []).filter((lv) => lv && lv !== "off" && lv !== "none");
  if (harness.id === "antigravity" && efforts.length > 1) {
    const activeEffort = activeHarnessEffort(m, currentModel, currentThinking, active);
    return (
      <DropdownMenuSub>
        <DropdownMenuSubTrigger className={cn(itemCls(false), MENU_ITEM_STATES)} data-harness-model={m.id}>
          <MenuRow
            icon={<ModelMark provider={mark} />}
            label={m.label}
            trail={antigravityEffortLabel(activeEffort)}
            checked={active}
            submenu
          />
        </DropdownMenuSubTrigger>
        <DropdownMenuSubContent className={cn(MENU_PANEL, "text-text-primary")}>
          {efforts.map((level) => (
            <DropdownMenuItem
              key={level}
              onSelect={() => void pickModel(harness.provider, m.id, level)}
              className={cn(itemCls(false), MENU_ITEM_STATES)}
              data-harness-effort={level}
            >
              <MenuRow
                label={antigravityEffortLabel(level)}
                checked={active && activeEffort === level}
              />
            </DropdownMenuItem>
          ))}
        </DropdownMenuSubContent>
      </DropdownMenuSub>
    );
  }

  return (
    <DropdownMenuItem
      onSelect={() => void pickModel(harness.provider, m.id)}
      className={cn(itemCls(false), MENU_ITEM_STATES)}
      data-harness-model={m.id}
    >
      <MenuRow icon={<ModelMark provider={mark} />} label={m.label} checked={active} />
    </DropdownMenuItem>
  );
}

/** The hint a row that needs action carries on its control. */
function fixTip(state: PickerProvider, text: Text): string {
  switch (state.state) {
    case "not_configured": return text("Add a key or sign in", "添加 key 或登录");
    case "signed_out": return text("Sign in again", "重新登录");
    case "no_credit": return text("Top up, then try again", "充值后再试");
    case "invalid_key": return text("Replace the key", "更换 key");
    case "not_running": return text("Start the local server", "启动本地服务");
    default: return "";
  }
}

/** The panel a provider list opens in: wide enough for the longest provider
 *  name beside the longest state word ("Rate limited · Thu 02:22"). */
export const PICKER_PANEL = "max-w-[360px]";

/** What a provider row shows right of its name: the ring when half a
 *  window is used, then the state word, or the current model / count.
 *  Centred on the row like the icon and the chevron, so the smaller text
 *  sits at the middle of the name's height and not on its baseline, where
 *  it reads as dropped; a long model name truncates, a state word is whole. */
function RowTrail({ state, current, count, text }: {
  state?: PickerProvider; current?: string; count: number; text: Text;
}) {
  const word = stateWord(state, text);
  const ring = state?.quota?.ring && !word ? state.quota : null;
  return (
    <span
      className={cn(
        "truncate justify-self-end pl-6 text-fs-xs",
        word ? "min-w-max" : ring ? "max-w-[186px]" : "max-w-[164px]",
        current ? "text-text-secondary" : "text-text-muted",
      )}
    >
      {ring ? <QuotaRing quota={ring} stale={state?.stale} tip={quotaSummary(ring, text)} className="mr-1.5 align-[-4px]" /> : null}
      {word ? <StateWord label={word.label} tone={word.tone} /> : current ?? (
        <>
          {count}
          {/* On a phone's own line, under the name, the bare number needs
              its noun (app/styles/base/phone.css). */}
          <span className="picker-count-unit hidden">{text(count === 1 ? " model" : " models", " 个模型")}</span>
        </>
      )}
    </span>
  );
}

function ProviderRow({ id, name, state, current, count, header, text, onClose, children }: {
  id: string;
  name: string;
  state?: PickerProvider;
  current?: string;
  count: number;
  header: React.ReactNode;
  text: Text;
  onClose: () => void;
  children: React.ReactNode;
}) {
  // picker-provider-row: on a touch phone the state goes under the name
  // (app/styles/base/phone.css).
  const rowCls = cn(itemCls(false), MENU_ITEM_STATES, "picker-provider-row col-span-3 grid grid-cols-subgrid items-center gap-0");
  const label = (
    <span className="truncate">
      {/* Inline in the label's line, at the middle of the text. */}
      <ModelMark provider={id} className="mr-2 align-[-3px]" />
      {name}
    </span>
  );
  const trail = <RowTrail state={state} current={current} count={count} text={text} />;
  // A provider that needs action leads straight to its fix. A spent
  // balance with a billing page offers that page and the provider's own.
  if (state && needsAction(state)) {
    const fix = fixLink(state);
    if (!fix.external) {
      return (
        <DropdownMenuItem asChild className={cn(rowCls, "no-underline")}>
          <a href={fix.href} onClick={onClose} data-tip={fixTip(state, text)} data-picker-fix={state.state}>
            {label}
            {trail}
            {/* The chevron's slot, so a row without a submenu ends where
                the others do. */}
            <span className="ml-1.5 size-4 self-center" aria-hidden="true" />
          </a>
        </DropdownMenuItem>
      );
    }
    return (
      <DropdownMenuSub>
        <DropdownMenuSubTrigger className={rowCls} data-picker-fix={state.state}>
          {label}
          {trail}
          <ChevronRight className="menu-row-chevron ml-1.5 size-4 self-center text-text-muted" aria-hidden="true" />
        </DropdownMenuSubTrigger>
        <DropdownMenuSubContent className={cn(MENU_PANEL, "text-text-primary")}>
          {header}
          <FixRows id={id} href={fix.href} text={text} onClose={onClose} />
        </DropdownMenuSubContent>
      </DropdownMenuSub>
    );
  }
  return (
    <DropdownMenuSub>
      <DropdownMenuSubTrigger className={rowCls}>
        {label}
        {trail}
        <ChevronRight className="menu-row-chevron ml-1.5 size-4 self-center text-text-muted" aria-hidden="true" />
      </DropdownMenuSubTrigger>
      <DropdownMenuSubContent className={cn(MENU_PANEL, "text-text-primary")}>
        {header}
        {children}
      </DropdownMenuSubContent>
    </DropdownMenuSub>
  );
}

/** Top up (the provider's billing page, outside the app) and the
 *  provider's page in Settings. */
function FixRows({ id, href, text, onClose }: { id: string; href: string; text: Text; onClose: () => void }) {
  return (
    <>
      <DropdownMenuItem asChild className={cn(itemCls(false), MENU_ITEM_STATES, "no-underline")}>
        <a href={href} target="_blank" rel="noreferrer" onClick={onClose} data-picker-top-up>
          <span className="flex-1 truncate">{text("Top up", "充值")}</span>
          <ExternalLink className="size-3.5 shrink-0 text-text-muted" aria-hidden="true" />
        </a>
      </DropdownMenuItem>
      <DropdownMenuItem asChild className={cn(itemCls(false), MENU_ITEM_STATES, "no-underline")}>
        <a href={providerPage(id)} onClick={onClose}>
          <span className="flex-1 truncate">{text("Open provider", "打开服务商")}</span>
        </a>
      </DropdownMenuItem>
    </>
  );
}

/** One provider: its name (with its state), quota rows, the fix when it
 *  needs one, then its models. */
function SingleProvider({ id, name, state, header, text, onClose, children }: {
  id: string;
  name: string;
  state?: PickerProvider;
  header: React.ReactNode;
  text: Text;
  onClose: () => void;
  children: React.ReactNode;
}) {
  const word = stateWord(state, text);
  const ring = state?.quota?.ring && !word ? state.quota : null;
  const fix = state && needsAction(state) ? fixLink(state) : null;
  return (
    <>
      <div className={GROUP_LABEL}>
        <span className="flex-1 truncate">{name}</span>
        {ring ? <QuotaRing quota={ring} stale={state?.stale} tip={quotaSummary(ring, text)} /> : null}
        {word ? <StateWord label={word.label} tone={word.tone} /> : null}
      </div>
      {header}
      {fix && state ? (
        fix.external ? (
          <FixRows id={id} href={fix.href} text={text} onClose={onClose} />
        ) : (
          <DropdownMenuItem asChild className={cn(itemCls(false), MENU_ITEM_STATES, "no-underline")}>
            <a href={fix.href} onClick={onClose} data-picker-fix={state.state}>
              <span className="flex-1 truncate">{fixTip(state, text)}</span>
              <ChevronRight className="menu-row-chevron size-4 shrink-0 text-text-muted" aria-hidden="true" />
            </a>
          </DropdownMenuItem>
        )
      ) : null}
      {fix ? <DropdownMenuSeparator className={MENU_SEPARATOR} /> : null}
      {children}
    </>
  );
}

/** The submenu header: name, then the quota rows (each limit's label,
 *  reset and % left over a full-width bar) and amounts; nothing when the
 *  provider reports none. */
function ProviderHeader({ name, id, state, limits, text }: {
  name: string | null;
  id: string;
  state?: PickerProvider;
  limits: Parameters<typeof headerRows>[0];
  text: Text;
}) {
  // Every limit of the status read, plus the ring's limit and the balance
  // the picker state already carries (it arrives seconds before the
  // status read), so the header never lists less than the row shows.
  const rows = headerRows(limits, state, text);
  const word = stateWord(state, text);
  if (!rows.length && !word) return null;
  return (
    <>
      {name ? (
        <div className={GROUP_LABEL}>
          <ModelMark provider={id} />
          <span className="flex-1 truncate">{name}</span>
          {word ? <StateWord label={word.label} tone={word.tone} /> : null}
        </div>
      ) : null}
      <QuotaRows rows={rows} />
      <DropdownMenuSeparator className={MENU_SEPARATOR} />
    </>
  );
}

/** Level-2 model list for one canonical provider: direct 1-click rows for
 *  single-source/single-key models, and nested Level-3 DropdownMenuSub for
 *  models with multiple local keys or remote computer routes. */
function UnifiedProviderModels({
  group,
  sessionId,
  session,
  isActive,
  onPick,
  onClose,
}: {
  group: UnifiedProviderGroup;
  sessionId: string | null;
  session?: ReturnType<typeof useSessionCredentials>["data"];
  isActive: (m: EnabledModel) => boolean;
  onPick: (provider: string, modelId: string) => void | Promise<void>;
  onClose: () => void;
}) {
  const { text } = useTranslation();
  const { data: localCredList } = useProviderCredentials(
    group.localProviderId,
    Boolean(group.localProviderId && sessionId),
  );
  const localCreds = localCredList?.credentials ?? [];
  const canPin = Boolean(sessionId);

  return (
    <>
      {group.models.map((row) => {
        const hasL3 = modelNeedsThirdLevel(row, localCreds.length, canPin);
        const localActive = Boolean(row.localModel && isActive(row.localModel));
        const activeRemote = row.remoteModels.find(isActive);
        const active = localActive || Boolean(activeRemote);

        if (!hasL3) {
          const single = row.localModel ?? row.remoteModels[0];
          if (!single) return null;
          const remoteTag = !row.localModel ? (single.remoteMachine || single.providerLabel) : undefined;
          return (
            <ModelRow
              key={row.canonicalId}
              model={single}
              active={active}
              remoteTag={remoteTag}
              onPick={() => void onPick(single.provider, single.id)}
            />
          );
        }

        // Compute concise current source/key trail on Level 2
        let trail = "";
        if (localActive && group.localProviderId && localCreds.length >= 2) {
          const pin = session?.pin[group.localProviderId] ?? null;
          const using = pin ?? session?.binding[group.localProviderId] ?? localCredList?.active;
          const cur = localCreds.find((c) => c.id === using);
          trail = cur ? credentialName(cur, text) : text("This computer", "本机");
        } else if (localActive) {
          trail = text("This computer", "本机");
        } else if (activeRemote) {
          const origProv = activeRemote.remoteProvider || activeRemote.id.split("/")[0] || "";
          const rPin = origProv ? (session?.pin[remotePinKey(activeRemote.provider, origProv)] ?? null) : null;
          const rCred = rPin ? activeRemote.remoteCredentials?.find((c) => c.id === rPin) : undefined;
          const machine = activeRemote.remoteMachine || activeRemote.providerLabel || activeRemote.provider;
          trail = rCred && (activeRemote.remoteCredentials?.length ?? 0) >= 2 ? `${machine} · ${rCred.label}` : machine;
        } else {
          const n = totalModelRoutes(row, localCreds.length, canPin);
          trail = text(`${n} routes`, `${n} 路线`);
        }

        const defaultTarget = row.localModel ?? row.remoteModels[0];

        return (
          <DropdownMenuSub key={row.canonicalId}>
            <DropdownMenuSubTrigger
              className={cn(itemCls(false), MENU_ITEM_STATES)}
              data-unified-model={row.canonicalId}
              onClick={() => {
                if (defaultTarget) void onPick(defaultTarget.provider, defaultTarget.id);
              }}
            >
              <span className="flex min-w-0 flex-1 items-center gap-[6px]">
                <span className="truncate">{row.name}</span>
                <CapIcons caps={row.capabilities} />
                {row.context ? (
                  <span className="shrink-0 text-fs-2xs text-text-muted">
                    {fmtCtx(row.context)}
                  </span>
                ) : null}
              </span>
              {trail ? (
                <span className={cn("ms-3 shrink-0 truncate max-w-[140px] text-fs-xs", active ? "text-text-secondary" : "text-text-muted")}>
                  {trail}
                </span>
              ) : null}
              {active ? <MenuCheck /> : <span className={CHECK_SLOT_PAD} />}
              <ChevronRight className="menu-row-chevron ml-1 size-4 shrink-0 text-text-muted" aria-hidden="true" />
            </DropdownMenuSubTrigger>
            <DropdownMenuSubContent className={cn(MENU_PANEL, "max-w-[300px] text-text-primary")}>
              <ModelSourcesMenu
                row={row}
                localCredList={localCredList}
                session={session}
                sessionId={sessionId}
                isActive={isActive}
                onPickModel={onPick}
                onClose={onClose}
              />
            </DropdownMenuSubContent>
          </DropdownMenuSub>
        );
      })}
    </>
  );
}

function ModelRow({ model: m, active, remoteTag, onPick }: {
  model: EnabledModel;
  active: boolean;
  remoteTag?: string;
  onPick: () => void;
}) {
  return (
    <DropdownMenuItem
      onSelect={onPick}
      // 选中不铺底色（hover 是唯一底色），选中态只靠右侧勾。
      className={cn(itemCls(false), MENU_ITEM_STATES)}
    >
      {/* Claude 实测：元数据（badge/能力/上下文窗）紧贴名字
          左侧成簇，不推到右缘——右缘只留勾位。 */}
      <span className="flex min-w-0 flex-1 items-center gap-[6px]">
        <span className="truncate">{m.name}</span>
        <CapIcons caps={m.capabilities} />
        {m.context ? (
          <span className="shrink-0 text-fs-2xs text-text-muted">
            {fmtCtx(m.context)}
          </span>
        ) : null}
      </span>
      {remoteTag ? <span className={cn(MENU_TAG, "ms-2")}>{remoteTag}</span> : null}
      {active ? <MenuCheck /> : <span className={CHECK_SLOT_PAD} />}
    </DropdownMenuItem>
  );
}

/** Capability icons — vision / video / tools / reasoning. `ctx` is
 *  dropped here (the context window already shows as a number). Solar
 *  glyphs, same roles the legacy `_CAP_ICONS` used in providers.js. */
function CapIcons({ caps }: { caps: string[] }) {
  const shown = caps.filter((c) => c !== "ctx");
  if (shown.length === 0) return null;
  return (
    <span className="flex shrink-0 items-center gap-[5px] text-text-muted">
      {shown.map((c) => {
        const icon = CAP_ICON[c];
        return icon ? (
          <span key={c} className="flex" data-tip={c[0].toUpperCase() + c.slice(1)}>
            {icon}
          </span>
        ) : null;
      })}
    </span>
  );
}

const CAP_ICON: Record<string, React.ReactNode> = {
  vision: <SolarIcon motionPreset="none" name="eye" size={14} />,
  video: <SolarIcon motionPreset="none" name="videocamera" size={14} />,
  // The briefcase fills its 24-unit box (y 2–21) while eye and camera
  // span 4–20, so at 14px it looked bigger and higher than its
  // neighbours; 12px gives it the same visual height and the same edges.
  tools: <SolarIcon motionPreset="none" name="case-minimalistic" size={12} />,
  reasoning: <SolarIcon motionPreset="none" name="lightbulb-bolt" size={14} />,
};

/** Compact context-window label: 200000 → "200k", 1048576 → "1M". */
function fmtCtx(n: number): string {
  if (n >= 1_000_000) return `${Math.round(n / 1_000_000)}M`;
  if (n >= 1000) return `${Math.round(n / 1000)}k`;
  return String(n);
}
