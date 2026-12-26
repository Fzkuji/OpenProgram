/**
 * The questions and approvals open in the shown conversation, oldest first;
 * the first one takes the input slot (the `question` picker).
 *
 * The Worker decides which are open. It sends `question.asked` for one that
 * opens and, once, `question.replied` or `question.rejected` for one that
 * ends, however it ends. What was sent while no connection was open, or
 * before the conversation was selected, is read: then the list the Worker
 * gives is what is shown.
 */
import { useEffect, useRef, useState } from 'react';
import type { BackendClient } from '../../ws/client.js';
import type { QuestionAsked } from '../../ws/wire.generated.js';
import { workerJson } from '../../utils/workerApi.js';
import { decisionFromFrame, enqueueDecision } from './questionDecision.js';
import type { PendingDecision, PickerKind } from './types.js';

export interface OpenQuestions {
  first: PendingDecision | undefined;
  /** An answer is on its way: the next one is shown. */
  answered: (id: string) => void;
  /** The Worker refused the answer, and the request is still open. */
  reopen: (decision: PendingDecision) => void;
}

export function useOpenQuestions(
  client: BackendClient, sessionId: string | undefined,
  setPickerKind: React.Dispatch<React.SetStateAction<PickerKind>>,
): OpenQuestions {
  const [open, setOpen] = useState<PendingDecision[]>([]);
  const held = useRef(open);
  held.current = open;
  // A frame or a list that comes late shows neither one that ended nor one just answered here.
  const ended = useRef(new Set<string>()).current;
  const sent = useRef(new Set<string>()).current;
  const drop = (id: string) => setOpen((all) => all.filter((one) => one.id !== id));

  useEffect(() => {
    setOpen([]);
    let reading = new AbortController();
    const show = (asked: QuestionAsked | undefined) => {
      const decision = decisionFromFrame(asked);
      if (decision && !ended.has(decision.id) && !sent.has(decision.id)) setOpen((all) => enqueueDecision(all, decision));
    };
    const read = async () => {
      if (!sessionId) return;
      reading.abort();
      reading = new AbortController();
      const { signal } = reading;
      const before = new Set(held.current.map((one) => one.id));
      try {
        const { questions } = await workerJson<{ questions?: QuestionAsked[] }>(
          `/api/questions?session_id=${encodeURIComponent(sessionId)}`, { signal });
        if (signal.aborted || !Array.isArray(questions)) return;
        const still = new Set(questions.map((one) => String(one.id)));
        setOpen((all) => all.filter((one) => still.has(one.id) || !before.has(one.id)));
        questions.forEach(show);
      } catch { /* the frames, the next connection and the next selection still tell */ }
    };
    const off = client.on((frame) => {
      if (frame.type === 'question.asked') {
        // Every client gets it: another conversation's is asked there.
        if (!frame.data?.session_id || frame.data.session_id === sessionId) show(frame.data);
      } else if ((frame.type === 'question.replied' || frame.type === 'question.rejected') && frame.data?.id) {
        ended.add(frame.data.id);
        drop(frame.data.id);
      }
    });
    // Called at once with the present state.
    const offState = client.onState((state) => {
      if (state !== 'connected') return;
      // An answer lost with the connection leaves its request open.
      sent.clear();
      void read();
    });
    return () => { reading.abort(); off(); offState(); };
  }, [client, sessionId]);

  const first = open[0];
  useEffect(() => {
    setPickerKind((kind) => (first ? 'question' : kind === 'question' ? null : kind));
  }, [first?.id]);

  return {
    first,
    answered: (id) => { sent.add(id); drop(id); },
    reopen: (decision) => {
      sent.delete(decision.id);
      if (!ended.has(decision.id)) setOpen((all) => [decision, ...all.filter((one) => one.id !== decision.id)]);
    },
  };
}
