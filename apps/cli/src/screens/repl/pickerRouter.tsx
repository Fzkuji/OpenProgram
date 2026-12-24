/**
 * Renders whichever legacy picker is active in REPL.
 *
 * The /channel, /resume, /model, /agent, /theme and channel-binding
 * flows all gate the bottom-row UI through a single `pickerKind`
 * discriminator on REPL state. Each branch wires a Picker (or
 * LineInput, or QR-wait card) and its onSelect to the same set of
 * REPL setters and the WS client. Bundling them into one router
 * keeps REPL.tsx focused on top-level state and effects.
 *
 * `buildPickerNode` is a plain function, NOT a React component:
 *   - It runs once per REPL render — same as the original inline
 *     if/else chain it replaced — so we don't introduce a new mount
 *     boundary or rules-of-hooks frame.
 *   - REPL passes a single `ctx` object so the call site stays a
 *     one-liner; no churn when picker logic adds another setter.
 *
 * Returns null when no picker is active so REPL renders PromptInput
 * in its slot.
 */
import React from 'react';
import { LineInput } from '../../components/LineInput.js';
import { Picker, PickerItem } from '../../components/Picker.js';
import { ThemePicker } from '../../components/ThemePicker.js';
import { SettingsPanel, SettingRow } from '../../components/SettingsPanel.js';
import { allSlashCommands } from '../../commands/registry.js';
import { ModelPanel, type ModelChoice } from './panels/ModelPanel.js';
import {
  BackendClient,
  type JobResourceView,
  type JobRow,
} from '../../ws/client.js';
import { randomLocalId, tsToDate } from './helpers.js';
import { conversationItems, type ConversationList } from './conversationList.js';
import { cancelExecution } from './cancelExecution.js';
import { applySessionChoice, signInState, type SessionPickerContext } from '../../commands/domainCommands.js';
import { askMeaning } from '../../commands/harnessPermissions.js';
import { buildChannelPicker } from './pickers/channel.js';
import { buildRegisterPicker } from './pickers/register.js';
import { buildQuestionPicker } from './pickers/question.js';
import { sendAnswer, type AnswerCommand } from './questionDecision.js';
import { buildProviderAccountsPicker, type AccountKind } from './pickers/providerAccounts.js';
import type { CredentialList, AddStarted } from '../../utils/providerAccounts.js';
import type { ColorTheme } from '../../theme/themes.js';
import { defaultBindings, helpRows, type ResolvedBindings } from '../../keybindings/resolve.js';
import { KeyRecorder } from '../../components/KeyRecorder.js';
import type {
  AgentInfo,
  BranchRow,
  ChannelAccountRow,
  HarnessRow,
  PendingAttach,
  PendingDecision,
  PickerKind,
  PermissionMode,
  ProjectRow,
  RegisterForm,
  SearchResultRow,
  SessionAliasRow,
  ThinkingEffort,
} from './types.js';
import { PERMISSION_MODES, PERMISSION_LABELS } from './types.js';
import { LANGUAGES, languageName, languageSetting, setLanguage, tr, type LanguageSetting } from '../../i18n.js';

const THINKING_EFFORTS: ThinkingEffort[] = ['off', 'minimal', 'low', 'medium', 'high', 'xhigh'];

export interface PickerCtx {
  client: BackendClient;
  controls: SessionPickerContext;
  colors: ColorTheme;
  pushSystem: (text: string) => void;

  pickerKind: PickerKind;
  pendingAttach: PendingAttach | null;
  /** FIFO queue of runtime.ask / confirm / approval requests; the head
   *  occupies the input slot when pickerKind === 'question'. */
  pendingDecisions: PendingDecision[];

  chosenChannel: string | undefined;
  chosenAccount: string | undefined;
  conversationId: string | undefined;
  modelChoice: ModelChoice;
  pickModel: (provider: string, model: string) => void;
  settingsRows: SettingRow[];
  jobsList: JobRow[];
  selectedJob: JobRow | null;
  agentsList: AgentInfo[];
  harnessesList?: HarnessRow[];
  projectsList?: ProjectRow[];
  channelAccounts: ChannelAccountRow[];
  branchesList: BranchRow[];
  registerForm: RegisterForm;
  qrAscii: string | undefined;
  qrStatus: string | undefined;
  conversations: ConversationList;
  contextSearchQuery: string;
  searchResults: SearchResultRow[];
  searchBaseDraft: string;
  thinkingEffort: ThinkingEffort;
  permissionMode: PermissionMode;

  /** Per-provider account panel state (the in-TUI account manager). The
   *  provider it currently manages, the fetched list, the account picked for the
   *  action menu, the in-flight code-paste add, and the in-flight login-mode add
   *  (the new account's name + chosen sign-in method). */
  accountsProviderId: string;
  accountsState: CredentialList;
  accountSelected: string | null;
  accountPendingAdd: AddStarted | null;
  accountLogin: { name: string; method: string } | null;

  setPickerKind: React.Dispatch<React.SetStateAction<PickerKind>>;
  setPendingAttach: React.Dispatch<React.SetStateAction<PendingAttach | null>>;
  setPendingDecisions: React.Dispatch<React.SetStateAction<PendingDecision[]>>;
  setChosenChannel: React.Dispatch<React.SetStateAction<string | undefined>>;
  setChosenAccount: React.Dispatch<React.SetStateAction<string | undefined>>;
  setConversationId: React.Dispatch<React.SetStateAction<string | undefined>>;
  setAgent: React.Dispatch<React.SetStateAction<string | undefined>>;
  setQrAscii: React.Dispatch<React.SetStateAction<string | undefined>>;
  setQrStatus: React.Dispatch<React.SetStateAction<string | undefined>>;
  clearTranscript: () => void;
  setRegisterForm: React.Dispatch<React.SetStateAction<RegisterForm>>;
  setContextSearchQuery: React.Dispatch<React.SetStateAction<string>>;
  setSearchResults: React.Dispatch<React.SetStateAction<SearchResultRow[]>>;
  setPromptDraft: React.Dispatch<React.SetStateAction<string | undefined>>;
  setThinkingEffort: React.Dispatch<React.SetStateAction<ThinkingEffort>>;
  setPermissionMode: React.Dispatch<React.SetStateAction<PermissionMode>>;
  setSelectedJob: React.Dispatch<React.SetStateAction<JobRow | null>>;
  setAccountsProviderId: React.Dispatch<React.SetStateAction<string>>;
  setAccountsState: React.Dispatch<React.SetStateAction<CredentialList>>;
  setAccountSelected: React.Dispatch<React.SetStateAction<string | null>>;
  setAccountPendingAdd: React.Dispatch<React.SetStateAction<AddStarted | null>>;
  setAccountLogin: React.Dispatch<React.SetStateAction<{ name: string; method: string } | null>>;

  /** Run a line as if typed at the prompt (used by the command palette). */
  onSubmit: (text: string) => void;
  sessionAliasesRef: React.MutableRefObject<SessionAliasRow[]>;
  /** The active keys, for the `?` and /keybindings list. */
  keybindings?: ResolvedBindings;
  /** The action whose new key is being recorded. */
  recordingAction?: string | null;
  setRecordingAction?: (id: string | null) => void;
}

const localRemaining = (limit: number | null, ...used: Array<number | null>): number | null | undefined => {
  if (limit == null) return null;
  if (used.some((value) => value == null)) return undefined;
  return Math.max(0, limit - used.reduce<number>((sum, value) => sum + (value ?? 0), 0));
};

const displayRemaining = (value: number | null | undefined): string =>
  value === undefined ? tr('Unknown', '未知') : value === null ? tr('Unlimited', '无限制') : String(value);

const usd = (value: number | null | undefined): string =>
  value === undefined ? tr('Unknown', '未知') : value === null ? tr('Unlimited', '无限制') : `$${value.toFixed(2)}`;

export function formatJobResource(resource: JobResourceView | undefined): string[] {
  const canonical = resource?.resource;
  const reason = resource?.execution?.reason_code;
  if (!resource || !canonical || canonical.resource_state === 'legacy/unmetered') {
    return [tr('Unmetered', '未计量'), ...(typeof reason === 'string' ? [tr(`Reason: ${reason}`, `原因：${reason}`)] : [])];
  }
  const { usage } = canonical;
  const unknownEvents = Math.max(
    usage.cost_usd?.unknown_events ?? 0,
    usage.shared_remaining?.cost_unknown_events ?? 0,
  );
  const localCost = usage.cost_usd?.limit == null
    ? null
    : usage.cost_usd?.actual == null || usage.cost_usd?.reserved == null
      ? undefined
      : Math.max(0, Number(usage.cost_usd.limit)
        - Number(usage.cost_usd.actual) - Number(usage.cost_usd.reserved));
  const cost = usage.cost_usd?.known !== true || unknownEvents
    ? tr(`Unknown${unknownEvents ? tr(` (${unknownEvents} event${unknownEvents === 1 ? '' : 's'})`, `（${unknownEvents} 个事件）`) : ''}`, `未知${unknownEvents ? tr(` (${unknownEvents} event${unknownEvents === 1 ? '' : 's'})`, `（${unknownEvents} 个事件）`) : ''}`)
    : tr(`local ${usd(localCost)} · shared ${usd(
        usage.shared_remaining?.cost_usd == null
          ? null : Number(usage.shared_remaining.cost_usd),
      )}`, `本地 ${usd(localCost)} · 共享 ${usd(
        usage.shared_remaining?.cost_usd == null
          ? null : Number(usage.shared_remaining.cost_usd),
      )}`);
  const lines = [
    tr(`State: ${canonical.resource_state}`, `状态：${canonical.resource_state}`),
    tr(`Tokens: local ${displayRemaining(localRemaining(
      usage.tokens?.limit ?? null,
      usage.tokens?.actual ?? null,
      usage.tokens?.reserved ?? null,
    ))} · shared ${displayRemaining(usage.shared_remaining?.tokens)}`, `Token：本地 ${displayRemaining(localRemaining(
      usage.tokens?.limit ?? null,
      usage.tokens?.actual ?? null,
      usage.tokens?.reserved ?? null,
    ))} · 共享 ${displayRemaining(usage.shared_remaining?.tokens)}`),
    tr(`Cost: ${cost}`, `费用：${cost}`),
    tr(`Runtime: ${displayRemaining(localRemaining(
      usage.runtime_seconds?.limit ?? null,
      usage.runtime_seconds?.used ?? null,
    ))}${usage.runtime_seconds?.limit == null ? '' : 's'}`, `运行时间：${displayRemaining(localRemaining(
      usage.runtime_seconds?.limit ?? null,
      usage.runtime_seconds?.used ?? null,
    ))}${usage.runtime_seconds?.limit == null ? '' : 's'}`),
    tr(`Idle: ${displayRemaining(localRemaining(
      usage.idle_seconds?.limit ?? null,
      usage.idle_seconds?.used ?? null,
    ))}${usage.idle_seconds?.limit == null ? '' : 's'}`, `空闲：${displayRemaining(localRemaining(
      usage.idle_seconds?.limit ?? null,
      usage.idle_seconds?.used ?? null,
    ))}${usage.idle_seconds?.limit == null ? '' : 's'}`),
  ];
  if (typeof reason === 'string' && reason) lines.push(tr(`Reason: ${reason}`, `原因：${reason}`));
  return lines;
}

export function buildPickerNode(ctx: PickerCtx): React.ReactElement | null {
  const {
    client, colors, pushSystem,
    pickerKind, pendingAttach,
    chosenChannel, chosenAccount, conversationId,
    modelChoice, pickModel, settingsRows, jobsList, selectedJob, agentsList,
    harnessesList = [], projectsList = [], channelAccounts,
    registerForm, qrAscii, qrStatus, conversations,
    contextSearchQuery, searchResults, searchBaseDraft, thinkingEffort,
    permissionMode,
    setPickerKind, setPendingAttach,
    setChosenChannel, setChosenAccount, setConversationId, setAgent,
    setQrAscii, setQrStatus, clearTranscript, setRegisterForm,
    setContextSearchQuery, setSearchResults, setPromptDraft, setThinkingEffort,
    setPermissionMode,
    setSelectedJob,
    onSubmit,
    sessionAliasesRef,
  } = ctx;

  if (pickerKind === 'harness') {
    const items: PickerItem<string>[] = [
      { label: tr('openprogram (built-in)', 'openprogram（内置）'), description: tr('Native OpenProgram harness', 'OpenProgram 自带的 harness'), value: 'openprogram' },
      ...harnessesList.map((h) => ({
        label: h.label || h.id,
        description: h.installed || h.error
          ? `${h.installed ? tr('installed · ', '已安装 · ') : ''}${signInState(h)}${h.permissionPreset ? ` · ${h.permissionPreset}` : ''}`
          : tr(`not installed${h.setup ? tr('; choose it to see how to install it', '；选择它可查看安装方法') : ''}`, `未安装${h.setup ? tr('; choose it to see how to install it', '；选择它可查看安装方法') : ''}`),
        value: h.id,
      })),
    ];
    return (
      <Picker
        title={tr("Execution Harness", '执行 harness')}
        items={items}
        onSelect={(item) => {
          setPickerKind(null);
          applySessionChoice(ctx.controls, 'harness', item.value);
        }}
        onCancel={() => setPickerKind(null)}
      />
    );
  }

  if (pickerKind === 'project') {
    const visible = projectsList.filter((p) => !p.hidden);
    return (
      <Picker
        title={tr("Move Session to Project", '将会话移至项目')}
        items={visible.map((p) => ({
          label: p.name + (p.is_default ? ' *' : ''),
          description: p.path || p.id,
          value: p.id,
        }))}
        onSelect={(item) => {
          setPickerKind(null);
          applySessionChoice(ctx.controls, 'project', item.value);
        }}
        onCancel={() => setPickerKind(null)}
      />
    );
  }

  if (pickerKind === 'jobs') {
    return (
      <Picker
        title={tr("Jobs", '任务')}
        items={jobsList.map((job) => ({
          label: job.subject || job.id,
          description: formatJobResource(job.resource)[0],
          value: job.id,
        }))}
        onSelect={(item) => client.send({ action: 'get_job', job_id: item.value })}
        onCancel={() => setPickerKind(null)}
      />
    );
  }

  if (pickerKind === 'job_detail') {
    if (!selectedJob) return null;
    const rows: PickerItem<string>[] = [
      { label: tr('Status', '状态'), description: selectedJob.status, value: 'info' },
      ...(selectedJob.resource?.event_cursor
        ? [{ label: tr('Cursor', '游标'), description: String(selectedJob.resource.event_cursor.next_sequence), value: 'info' }]
        : []),
      ...formatJobResource(selectedJob.resource).map((line) => {
        const split = line.search(/[:：]/);
        return split < 0
          ? { label: line, value: 'info' }
          : { label: line.slice(0, split), description: line.slice(split + 1).trim(), value: 'info' };
      }),
      ...(['completed', 'cancelled', 'errored'].includes(selectedJob.status)
        ? []
        : [{ label: tr('Stop job', '停止任务'), description: 'cancel.user', value: 'stop' }]),
      { label: tr('Back', '返回'), value: 'back' },
    ];
    return (
      <Picker
        title={tr(`Job ${selectedJob.id}`, `任务 ${selectedJob.id}`)}
        items={rows}
        onSelect={(item) => {
          if (item.value === 'stop') {
            const executionId = selectedJob.execution_id
              ?? selectedJob.resource?.execution_id
              ?? selectedJob.id;
            cancelExecution(
              client,
              executionId,
              selectedJob.status_version ?? selectedJob.resource?.status_version ?? 0,
              `tui-${randomLocalId()}`,
            );
          } else if (item.value === 'back') {
            setSelectedJob(null);
            setPickerKind('jobs');
          }
        }}
        onCancel={() => setPickerKind('jobs')}
      />
    );
  }

  if (pickerKind === 'question') {
    // runtime.ask / confirm / approval — render the queue head. On
    // resolve, pop it; if the queue empties, release the slot back to
    // PromptInput, else the next decision surfaces. Mirrors the
    // question.replied/rejected handling in useWsEvents.
    const decision = ctx.pendingDecisions[0];
    const answering = {
      send: (command: AnswerCommand) => sendAnswer(client, decision!, conversationId, command, (open) => {
        ctx.setPendingDecisions((arr) => [open, ...arr.filter((p) => p.id !== open.id)]);
        setPickerKind('question');
      }, pushSystem),
      say: pushSystem,
    };
    return buildQuestionPicker(answering, decision, (id) => {
      ctx.setPendingDecisions((arr) => {
        const next = arr.filter((p) => p.id !== id);
        setPickerKind((pk) => (pk === 'question' && next.length === 0 ? null : pk));
        return next;
      });
    });
  }

  if (pickerKind === 'settings') {
    return (
      <SettingsPanel
        rows={settingsRows}
        actions={[
          { label: tr('Model', '模型'), command: '/model', hint: tr('switch model', '切换模型') },
          { label: tr('Thinking effort', '思考强度'), command: '/effort', hint: 'off … xhigh' },
          { label: tr('Permission mode', '权限模式'), command: '/permissions', hint: 'bypass … plan' },
          { label: tr('Theme', '主题'), command: '/theme', hint: tr('live preview', '实时预览') },
          { label: tr('Language', '语言'), command: '/language', hint: languageName(languageSetting()) },
          { label: tr('Claude accounts', 'Claude 账号'), command: '/login', hint: tr('add · switch · rename · remove', '添加 · 切换 · 重命名 · 移除') },
        ]}
        onSet={(key, value) => client.send({ action: 'set_setting', key, value })}
        onRun={(cmd) => onSubmit(cmd)}
        onClose={() => setPickerKind(null)}
      />
    );
  }

  if (pickerKind === 'commands') {
    const items: PickerItem<string>[] = allSlashCommands().map((c) => ({
      label: `/${c.name}`,
      description: c.source ? `${c.description} [${c.source}]` : c.description,
      value: c.name,
    }));
    return (
      <Picker
        title={tr("Commands", '命令')}
        items={items}
        onSelect={(it) => {
          setPickerKind(null);
          onSubmit(`/${it.value}`);
        }}
        onCancel={() => setPickerKind(null)}
      />
    );
  }

  if (pickerKind === 'shortcuts') {
    // The action table with the keys now in force (defaults plus
    // keybindings.json), so the list is what the keys actually do.
    // Enter on an action records a new key for it.
    const rows = helpRows(ctx.keybindings ?? defaultBindings());
    const changeable = new Set(rows.filter((row) => !row.reserved).map((row) => row.id));
    const shortcuts: PickerItem<string>[] = [
      { label: '/', description: tr('commands and completion', '命令和补全'), value: 'slash' },
      { label: '@', description: tr('attach a workspace file · an image or PDF path attaches the file', '附加工作区文件 · 图片或 PDF 路径会附加该文件'), value: 'file' },
      ...rows.map((row) => ({
        label: row.keys,
        description: `${row.description}${row.changed ? tr(' · changed', ' · 已更改') : ''}${row.reserved ? tr(' · fixed', ' · 固定') : ''}`,
        value: row.id,
      })),
    ];
    return (
      <Picker
        title={tr("Keyboard shortcuts · enter to change", '键盘快捷键 · enter 更改')}
        items={shortcuts}
        onSelect={(item) => {
          if (!changeable.has(item.value) || !ctx.setRecordingAction) { setPickerKind(null); return; }
          ctx.setRecordingAction(item.value);
          setPickerKind('shortcut_record');
        }}
        onCancel={() => setPickerKind(null)}
      />
    );
  }

  if (pickerKind === 'shortcut_record' && ctx.recordingAction && ctx.keybindings) {
    return (
      <KeyRecorder
        actionId={ctx.recordingAction}
        bindings={ctx.keybindings}
        onDone={(message) => {
          pushSystem(message);
          ctx.setRecordingAction?.(null);
          setPickerKind('shortcuts');
        }}
        onCancel={() => {
          ctx.setRecordingAction?.(null);
          setPickerKind('shortcuts');
        }}
      />
    );
  }

  if (pickerKind === 'model') {
    return <ModelPanel now={modelChoice} sessionId={conversationId} choose={pickModel} close={() => setPickerKind(null)} />;
  }

  if (pickerKind === 'branch') {
    const items: PickerItem<string>[] = ctx.branchesList.map((b) => ({
      label: b.name + (b.active ? '  (HEAD)' : ''),
      description: b.is_named ? tr('named', '已命名') : undefined,
      value: b.head_msg_id,
    }));
    return (
      <Picker
        title={tr("Switch branch — Enter to checkout", '切换分支 — enter 检出')}
        items={items}
        onSelect={(item) => {
          setPickerKind(null);
          applySessionChoice(ctx.controls, 'branch', item.value);
        }}
        onCancel={() => setPickerKind(null)}
      />
    );
  }

  if (pickerKind === 'agent') {
    const items: PickerItem<string>[] = agentsList.map((a) => ({
      label: a.name || a.id,
      description: a.default ? tr(`${a.id} · default`, `${a.id} · 默认`) : a.id,
      value: a.id,
    }));
    return (
      <Picker
        title={tr("Switch agent", '切换 Agent')}
        items={items}
        onSelect={(it) => {
          client.send({ action: 'set_default_agent', id: it.value });
          setAgent(it.value);
          setPickerKind(null);
        }}
        onCancel={() => setPickerKind(null)}
      />
    );
  }

  if (pickerKind === 'effort') {
    const items: PickerItem<ThinkingEffort>[] = THINKING_EFFORTS.map((effort) => ({
      label: effort,
      description: effort === thinkingEffort ? tr('current', '当前') : undefined,
      value: effort,
    }));
    return (
      <Picker
        title={tr("Set thinking effort", '设置思考强度')}
        items={items}
        onSelect={(it) => {
          setThinkingEffort(it.value);
          pushSystem(tr(`Thinking effort set to ${it.value}.`, `思考强度已设为 ${it.value}。`));
          setPickerKind(null);
        }}
        onCancel={() => setPickerKind(null)}
      />
    );
  }

  if (pickerKind === 'permission') {
    // The permission tiers, numbered like the web Mode menu.
    const shown: PermissionMode[] = permissionMode === 'acceptEdits'
      ? [...PERMISSION_MODES, 'acceptEdits'] : PERMISSION_MODES;
    const items: PickerItem<PermissionMode>[] = shown.map((m, i) => ({
      label: `${i + 1}. ${PERMISSION_LABELS[m]}`,
      description: [m === permissionMode ? 'current' : '', m === 'ask' ? askMeaning(modelChoice.harness) ?? '' : '']
        .filter(Boolean).join(' · ') || undefined,
      value: m,
    }));
    return (
      <Picker
        title={tr("Set permission mode", '设置权限模式')}
        items={items}
        onSelect={(it) => {
          setPermissionMode(it.value);
          pushSystem(tr(`Permission mode change requested: ${it.value}.`, `已请求更改权限模式：${it.value}。`));
          setPickerKind(null);
        }}
        onCancel={() => setPickerKind(null)}
      />
    );
  }

  if (
    pickerKind === 'channel' ||
    pickerKind === 'channel_account' ||
    pickerKind === 'channel_action' ||
    pickerKind === 'channel_peer_input' ||
    pickerKind === 'channel_overwrite_confirm' ||
    pickerKind === 'channel_qr_wait'
  ) {
    return buildChannelPicker(ctx, pickerKind);
  }

  if (
    pickerKind === 'register_account_id' ||
    pickerKind === 'register_token'
  ) {
    return buildRegisterPicker(ctx, pickerKind);
  }

  if (
    pickerKind === 'acct_list' ||
    pickerKind === 'acct_action' ||
    pickerKind === 'acct_rename' ||
    pickerKind === 'acct_add_code' ||
    pickerKind === 'acct_login_name' ||
    pickerKind === 'acct_login_method' ||
    pickerKind === 'acct_login'
  ) {
    return buildProviderAccountsPicker(ctx, pickerKind as AccountKind);
  }

  if (pickerKind === 'context_search') {
    return (
      <LineInput
        label={tr("Search past context", '搜索以往上下文')}
        hint={tr("Search saved session messages. Pick a result to paste it into the prompt.", '搜索已保存的会话消息。选择一条结果，将其粘贴到输入框。')}
        initial={contextSearchQuery}
        onSubmit={(value) => {
          const query = value.trim();
          if (!query) {
            pushSystem(tr('Search query required.', '请输入搜索内容。'));
            return;
          }
          setContextSearchQuery(query);
          setSearchResults([]);
          if (searchBaseDraft) setPromptDraft(searchBaseDraft);
          setPickerKind(null);
          client.send({ action: 'search_messages', query, limit: 50 });
        }}
        onCancel={() => {
          if (searchBaseDraft) setPromptDraft(searchBaseDraft);
          setPickerKind(null);
        }}
      />
    );
  }

  if (pickerKind === 'context_search_results') {
    const items: PickerItem<SearchResultRow>[] = searchResults.map((r) => {
      const source = r.session_source ? `[${r.session_source}] ` : '';
      const title = r.session_title || r.session_id || tr('session', '会话');
      const role = r.role ? `[${r.role}]` : tr('[message]', '[消息]');
      return {
        label: `${role} ${source}${title}`.slice(0, 60),
        description: r.preview,
        value: r,
      };
    });
    return (
      <Picker
        title={tr(`Search "${contextSearchQuery}"`, `搜索“${contextSearchQuery}”`)}
        items={items}
        onSelect={(it) => {
          const text = (it.value.content || it.value.preview || '').trim();
          if (text) {
            setPromptDraft(searchBaseDraft.trim()
              ? `${searchBaseDraft.trimEnd()}\n\n${text}`
              : text);
          } else if (searchBaseDraft) {
            setPromptDraft(searchBaseDraft);
          }
          setPickerKind(null);
        }}
        onCancel={() => {
          if (searchBaseDraft) setPromptDraft(searchBaseDraft);
          setPickerKind(null);
        }}
      />
    );
  }

  if (pickerKind === 'language') {
    return (
      <Picker
        title={tr('Language of this terminal interface', '此终端界面的语言')}
        items={LANGUAGES.map((value): PickerItem<LanguageSetting> => ({
          value, label: languageName(value), description: value === languageSetting() ? tr('current', '当前') : undefined,
        }))}
        onSelect={(it) => {
          setPickerKind(null);
          setLanguage(it.value);
          pushSystem(tr(`Language of this terminal interface: ${languageName(it.value)}.`, `此终端界面的语言：${languageName(it.value)}。`));
        }}
        onCancel={() => setPickerKind(null)}
      />
    );
  }

  if (pickerKind === 'theme') {
    return (
      <ThemePicker
        onDone={(setting) => {
          setPickerKind(null);
          pushSystem(tr(`Theme set to ${setting}.`, `主题已设为 ${setting}。`));
        }}
        onCancel={() => setPickerKind(null)}
      />
    );
  }

  if (pickerKind === 'resume') {
    const items = conversationItems(conversations, Date.now() / 1000);
    return (
      <Picker
        title={tr("Resume a session", '恢复会话')}
        items={items}
        maxVisible={40}
        labelShare={0.6}
        onSelect={(it) => {
          // The selected view owns its read, retries and timeout.
          setConversationId(it.value);
          if (conversationId !== it.value) clearTranscript();
          setPickerKind(null);
        }}
        onCancel={() => setPickerKind(null)}
      />
    );
  }

  return null;
}
