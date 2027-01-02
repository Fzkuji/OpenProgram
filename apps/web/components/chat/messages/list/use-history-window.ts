'use client';
import { useEffect, useRef, type RefObject } from 'react';
import { holdsHistoryWindow, useSessionHistory } from '@/lib/chat/history/session-history';
import { startHistoryAutoload } from '@/lib/chat/history/history-autoload';
import { captureHistoryAnchor, restoreHistoryAnchor, type HistoryAnchor } from '@/lib/chat/history/history-viewport';
import { afterNextPaint } from '@/lib/nav/after-paint';
import { isHiddenBox } from '@/lib/runtime-bridge/dom/scrollbar';
import { loadSessionHistoryWindow, registerHistoryViewport } from '@/lib/runtime-bridge/session/session-history-loader';
import { useSessionStore } from '@/lib/session-store';
import { onViewportMotionSettle, viewportMoving } from '@/lib/tabs/canvas/rail-motion';

/** Owns the visible pane's history lifecycle, not message rendering: the
 *  pane is registered as a viewport of its session and pages load as the
 *  reader nears an edge.
 *
 *  Opening a conversation lands on the latest (the stick hook). The row a
 *  reader in history is on is remembered only while this pane shows that
 *  conversation, so a fresh read of it (a reconnect, a renewed snapshot)
 *  puts them back on that row. It is not stored and does not outlive the
 *  view. */
export function useHistoryWindow(sessionId: string | null, enabled: boolean, areaRef?: RefObject<HTMLElement | null>, chatKey?: string | null): void {
  const generation=useSessionHistory(s=>sessionId?s.pages[sessionId]?.generation:undefined);
  const reading=useRef<{sessionId:string;anchor:HistoryAnchor}|null>(null);
  useEffect(()=>{
    if (!sessionId || !enabled) { reading.current=null; return; }
    const area=areaRef?.current ?? document.getElementById('chatArea');
    if (!area) return;
    const release=registerHistoryViewport(sessionId,area,chatKey??sessionId);
    let stopped=false, interacted=false, dirtyWhileMoving=false;
    let dispose: (()=>void) | undefined;
    let cancelStart: (()=>void) | null = null;
    let cancelNote: (()=>void) | null = null;
    if (reading.current?.sessionId!==sessionId) reading.current=null;
    const saved=reading.current?.anchor ?? null;
    const onInteract=()=>{interacted=true;};
    const note=()=>{
      cancelNote=null;
      if (stopped) return;
      if (viewportMoving()) { dirtyWhileMoving=true; return; }
      if (isHiddenBox(area)) return;
      const clientH=area.clientHeight;
      if (clientH<=0) return;
      const page=useSessionHistory.getState().pages[sessionId];
      const anchor=!page?.after && area.scrollHeight-area.scrollTop-clientH<100 ? null : captureHistoryAnchor(area);
      reading.current=anchor ? {sessionId,anchor} : null;
    };
    // `reading.current` is only consumed on a future reconnect/generation bump,
    // never pre-paint; scheduling via `afterNextPaint` guarantees clean
    // post-layout geometry (0 forced layouts after `data-width-settling` clears).
    const queueNote=()=>{ if(!cancelNote) cancelNote=afterNextPaint(note); };
    const onScroll=()=>{
      if (viewportMoving()) { dirtyWhileMoving=true; return; }
      if (!isHiddenBox(area)) queueNote();
    };
    const onMotionEnd=()=>{
      if (stopped || viewportMoving() || !dirtyWhileMoving) return;
      dirtyWhileMoving=false;
      // onViewportMotionSettle already fires via afterNextPaint (clean post-layout
      // geometry), so note() runs cleanly without a second frame hop or forced layout.
      note();
    };
    const offSettle=onViewportMotionSettle(onMotionEnd);
    const interactEvents=['wheel','pointerdown','keydown'] as const;
    for (const ev of interactEvents) area.addEventListener(ev,onInteract,ev==='keydown'?undefined:{passive:true});
    const attach=()=>{
      if (stopped) return;
      dispose=startHistoryAutoload(area,{
        read:()=>useSessionHistory.getState().pages[sessionId],
        subscribe:useSessionHistory.subscribe,
        load:direction=>loadSessionHistoryWindow(sessionId,direction),
      });
      area.addEventListener('scroll',onScroll,{passive:true});
    };
    const page=useSessionHistory.getState().pages[sessionId];
    if (saved && holdsHistoryWindow(page)) {
      void (async()=>{
        const found=useSessionStore.getState().messageOrder[sessionId]?.includes(saved.id);
        if (!found && !await loadSessionHistoryWindow(sessionId,'around',saved.id,{isCurrent:()=>!stopped&&!interacted})) {
          if (reading.current?.anchor===saved) reading.current=null;
        }
        if (!stopped && !interacted) restoreHistoryAnchor(area,saved);
        attach();
      })();
    } else {
      cancelStart=afterNextPaint(()=>{ cancelStart=null; attach(); });
    }
    return ()=>{
      offSettle();
      if(cancelStart){cancelStart();cancelStart=null;}
      if(cancelNote){cancelNote();cancelNote=null;}
      stopped=true;
      dispose?.();
      release();
      area.removeEventListener('scroll',onScroll);
      for (const ev of interactEvents) area.removeEventListener(ev,onInteract);
    };
  },[sessionId,enabled,generation,areaRef,chatKey]);
}
