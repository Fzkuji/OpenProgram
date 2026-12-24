/** What answers in the conversation shown: provider and model, Auto, or another agent's own.
 *  `openprogram/interfaces/server/routes/execution/runtime.py` `build_agent_settings_payload`. */
import { useEffect, useState } from 'react';
import type { BackendClient } from '../../ws/client.js';
import { workerJson } from '../../utils/workerApi.js';
import type { ModelChoice } from './panels/ModelPanel.js';

interface AgentSettings { chat?: { provider?: string | null; model?: string | null; harness?: string | null } }

const UNKNOWN: ModelChoice = {};

const choiceOf = ({ chat }: AgentSettings): ModelChoice => ({
  provider: chat?.provider ?? undefined, model: chat?.model ?? undefined, harness: chat?.harness ?? undefined,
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
