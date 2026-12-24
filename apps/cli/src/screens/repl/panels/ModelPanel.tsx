/**
 * /model: Auto and every enabled model, or in a conversation that another
 * agent runs (Codex, Claude Code) that agent's own models. Auto names one of
 * the enabled models for each message (openprogram/models/auto_ref.py); an
 * outside agent is given one model, so it is not offered there.
 */
import React from 'react';
import { AUTO, autoDetail, autoLabel, isAuto } from '../../../../../web/lib/models/auto-model.ts';
import { Picker, type PickerItem } from '../../../components/Picker.js';
import { plainText, useLoaded, workerJson } from '../../../utils/workerApi.js';
import { PanelNote } from './panel.js';

export interface ModelRow { provider: string; id: string; name?: string; provider_label?: string; default?: boolean }
interface Harness { id: string; label?: string; provider?: string; models?: Array<{ id: string; label?: string; default?: boolean }> }
/** What the branch shown is answered by. */
export interface ModelChoice { provider?: string; model?: string; harness?: string }
/** The conversation whose project says on which machine the agent runs. */
const ofConversation = (sessionId?: string) => (sessionId ? `?session_id=${encodeURIComponent(sessionId)}` : '');

const inEnglish = (en: string) => en;

export async function readModels(harness: string | undefined, signal?: AbortSignal, sessionId?: string): Promise<ModelRow[]> {
  if (harness) {
    const { harnesses } = await workerJson<{ harnesses: Harness[] }>(`/api/harnesses${ofConversation(sessionId)}`, { signal, timeoutMs: 60_000 });
    const own = harnesses.find((one) => one.id === harness);
    return (own?.models ?? []).map((model) => ({
      provider: own?.provider ?? `${harness}-harness`, id: model.id, name: model.label, provider_label: own?.label ?? harness, default: model.default,
    }));
  }
  const { models } = await workerJson<{ models: ModelRow[] }>('/api/models/enabled', { signal });
  return Array.isArray(models) ? models : [];
}

const isChosen = (row: ModelRow, now: ModelChoice): boolean =>
  row.provider === now.provider && (row.id === now.model || `${row.provider}:${row.id}` === now.model);

export function modelItems(rows: ModelRow[], now: ModelChoice): PickerItem<{ provider: string; model: string }>[] {
  const current = (on: boolean) => (on ? { mark: { glyph: '●', tone: 'success' as const } } : { mark: { glyph: ' ', tone: 'muted' as const } });
  return [
    ...(rows.length && !now.harness ? [{
      label: autoLabel(inEnglish), description: autoDetail(inEnglish), value: { provider: AUTO.provider, model: AUTO.model }, ...current(isAuto(now.provider)),
    }] : []),
    ...rows.map((row) => ({
      label: plainText(row.name) || row.id,
      description: [isChosen(row, now) ? 'current' : '', `${row.provider}/${row.id}`].filter(Boolean).join(' · '),
      value: { provider: row.provider, model: row.id },
      section: plainText(row.provider_label) || row.provider,
      keywords: `${row.provider}/${row.id}`,
      ...current(isChosen(row, now)),
    })),
  ];
}

/** What `/model TEXT` names: Auto, `provider/model`, `provider:model`, or the id or name of one enabled model.
 *  A text that names none or several is explained. */
export function namedModel(text: string, rows: ModelRow[], now: ModelChoice): { provider: string; model: string } | { error: string } {
  const wanted = text.trim().toLowerCase();
  if (['auto', 'auto/auto'].includes(wanted) && !rows.some((row) => now.harness && row.id.toLowerCase() === 'auto')) {
    if (now.harness) return { error: 'Auto is not offered in a conversation another agent runs. /harness openprogram switches back.' };
    return rows.length ? { provider: AUTO.provider, model: AUTO.model } : { error: 'No model is enabled for Auto to choose from. Enable one in Settings, or /login <provider>.' };
  }
  const full = rows.filter((row) => [`${row.provider}/${row.id}`, `${row.provider}:${row.id}`].some((name) => name.toLowerCase() === wanted));
  const found = full.length ? full : rows.filter((row) => row.id.toLowerCase() === wanted || row.name?.toLowerCase() === wanted);
  // The provider in use goes first when several have a model of this name.
  const one = found.length > 1 ? found.filter((row) => row.provider === now.provider) : found;
  if (one.length === 1) return { provider: one[0]!.provider, model: one[0]!.id };
  if (found.length > 1) return { error: `Several providers have ${text}: ${found.map((row) => `${row.provider}/${row.id}`).join(', ')}` };
  return { error: `${text} is not among the ${now.harness ? 'models of this agent' : 'enabled models'}. /model lists them.` };
}

export function ModelPanel({ now, sessionId, choose, close }: {
  now: ModelChoice; sessionId?: string; choose: (provider: string, model: string) => void; close: () => void;
}) {
  const { data, error, loading } = useLoaded((signal) => readModels(now.harness, signal, sessionId));
  if (!data) {
    return error && !loading
      ? <PanelNote title="Switch model" tone="error" lines={[`Not read: ${error}`]} onClose={close} />
      : <PanelNote title="Switch model" lines={['Loading…']} onClose={close} />;
  }
  if (!data.length) {
    return <PanelNote title="Switch model" lines={['No model is enabled.', 'Sign in to a provider with /login <provider>, or enable models in Settings (/web).']} onClose={close} />;
  }
  return (
    <Picker
      title="Switch model"
      items={modelItems(data, now)}
      labelShare={0.4}
      onSelect={({ value }) => { choose(value.provider, value.model); close(); }}
      onCancel={close}
    />
  );
}
