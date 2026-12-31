import { useContext, useEffect } from 'react';
import TerminalFocusContext from '../../runtime/ink/components/TerminalFocusContext.js';
import type { BackendClient } from '../../ws/client.js';

/**
 * Tell the Worker which conversation is in front of the user, as a window
 * does: it notifies them of nothing they are looking at
 * (openprogram/interfaces/server/owner_notices.py). A terminal that does not
 * report its focus counts as not in front, so nothing is missed.
 */
export function useShownConversation(client: BackendClient, sessionId: string | undefined): void {
  const inFront = useContext(TerminalFocusContext).terminalFocusState === 'focused';
  useEffect(() => {
    const tell = () => {
      if (client.getState() !== 'connected') return;
      client.send({ action: 'set_window_hidden', hidden: !inFront });
      client.send({ action: 'mark_session_read', ...(sessionId ? { session_id: sessionId } : {}) });
    };
    tell();
    return client.onState((state) => { if (state === 'connected') tell(); });
  }, [client, sessionId, inFront]);
}
