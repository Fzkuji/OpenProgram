/** What answers in the conversation shown: provider and model, Auto, or another agent's own.
 *  `openprogram/interfaces/server/routes/execution/runtime.py` `build_agent_settings_payload`. */
import { useEffect, useState } from 'react';
import type { BackendClient } from '../../ws/client.js';
import { workerJson } from '../../utils/workerApi.js';
import type { ModelChoice } from './panels/ModelPanel.js';
import { isThinkingEffort, type FastCapability, type ThinkingEffort } from './types.js';

interface ThinkingConfigPayload {
  options?: Array<{ value?: string; desc?: string }>;
  default?: string | null;
  pending?: boolean;
}

interface AgentSettings {
  settings?: {
    service_tier?: string | null;
    thinking_effort?: string | null;
  };
  chat?: {
    provider?: string | null;
    model?: string | null;
    harness?: string | null;
    thinking?: ThinkingConfigPayload | null;
    thinking_levels?: string[] | null;
    fast?: boolean;
    fast_capability?: FastCapability | null;
  };
}

const UNKNOWN: ModelChoice = {};

const extractThinking = (
  chat: AgentSettings['chat'],
): Pick<ModelChoice, 'thinkingLevels' | 'thinkingDescriptions' | 'defaultThinkingEffort'> => {
  const thinking = chat?.thinking;
  if (thinking && thinking.pending) return {};
  if (Array.isArray(thinking?.options)) {
    const levels: ThinkingEffort[] = [];
    const descriptions: Partial<Record<ThinkingEffort, string>> = {};
    for (const option of thinking.options) {
      if (isThinkingEffort(option?.value)) {
        if (!levels.includes(option.value)) levels.push(option.value);
        if (typeof option.desc === 'string' && option.desc) descriptions[option.value] = option.desc;
      }
    }
    const defaultThinkingEffort = isThinkingEffort(thinking.default) ? thinking.default : undefined;
    return {
      thinkingLevels: levels,
      ...(Object.keys(descriptions).length ? { thinkingDescriptions: descriptions } : {}),
      ...(defaultThinkingEffort ? { defaultThinkingEffort } : {}),
    };
  }
  if (Array.isArray(chat?.thinking_levels)) {
    const levels: ThinkingEffort[] = [];
    if (chat.thinking_levels.length > 0) levels.push('off');
    for (const raw of chat.thinking_levels) {
      if (isThinkingEffort(raw) && !levels.includes(raw)) levels.push(raw);
    }
    return { thinkingLevels: levels };
  }
  return {};
};

const extractFast = (
  chat: AgentSettings['chat'],
): Pick<ModelChoice, 'fastCapability' | 'fastSupported'> => {
  if (chat?.fast_capability && typeof chat.fast_capability.status === 'string') {
    return {
      fastCapability: chat.fast_capability,
      fastSupported: chat.fast_capability.status === 'supported',
    };
  }
  if (typeof chat?.fast === 'boolean') {
    return {
      fastSupported: chat.fast,
      fastCapability: { status: chat.fast ? 'supported' : 'unsupported', source: 'agent-settings' },
    };
  }
  return {};
};

export const choiceOf = ({ chat, settings }: AgentSettings): ModelChoice => ({
  provider: chat?.provider ?? undefined,
  model: chat?.model ?? undefined,
  harness: chat?.harness ?? undefined,
  ...extractThinking(chat),
  ...extractFast(chat),
  ...(settings && 'service_tier' in settings ? { serviceTier: settings.service_tier ?? '' } : {}),
});

export function useModelChoice(client: BackendClient, sessionId: string | undefined): ModelChoice {
  const [choice, setChoice] = useState<ModelChoice>(UNKNOWN);
  useEffect(() => {
    setChoice(UNKNOWN);
    const controller = new AbortController();
    // A new conversation has no settings of its own before the Worker has it, and asking would make it.
    let isStored = !sessionId;
    const read = () => {
      if (!isStored || client.getState() !== 'connected') return;
      workerJson<AgentSettings>(`/api/agent_settings${sessionId ? `?session_id=${encodeURIComponent(sessionId)}` : ''}`, { signal: controller.signal })
        .then((settings) => { if (!controller.signal.aborted) setChoice(choiceOf(settings)); })
        .catch(() => { /* the next change reads again */ });
    };
    read();
    const off = client.on((frame) => {
      const { type, data } = frame as { type: string; data?: { id?: string; session_id?: string; agent_settings?: AgentSettings } };
      if (type === 'session_loaded' && sessionId && data?.id === sessionId) {
        isStored = true;
        if (data.agent_settings) setChoice(choiceOf(data.agent_settings));
      } else if (type === 'chat_ack' && sessionId && data?.session_id === sessionId) {
        if (!isStored) { isStored = true; read(); }
      } else if (['provider_changed', 'agent_settings_changed', 'model_switched', 'branch_checked_out'].includes(type)) read();
    });
    let connected = client.getState() === 'connected';
    const offState = client.onState((state) => {
      if (state === 'connected' && !connected) read();
      connected = state === 'connected';
    });
    return () => { controller.abort(); off(); offState(); };
  }, [client, sessionId]);
  return choice;
}
