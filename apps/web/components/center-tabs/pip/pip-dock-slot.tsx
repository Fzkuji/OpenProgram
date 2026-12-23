"use client";

import { useCallback } from "react";

import { PIP_HEADER_HEIGHT } from "@/lib/browser/web-tab/web-tab-pip-geometry";
import { PIP_DOCK_HEIGHT, PIP_DOCK_WIDTH } from "@/lib/browser/web-tab/web-tab-pip-dock";
import { useWebTabPip } from "@/lib/browser/web-tab/web-tab-pip-store";
import { usePreviewController } from "./preview-controller";

/** The floating preview's place in the graph's side column: an empty box
 *  the preview (web-tab-pip.tsx) sits over, so the panels under it make
 *  room. Shown while this conversation's preview is docked, or while a
 *  drag of it is about to drop in; an expanded preview floats instead. */
export function PipDockSlot({ sessionId }: { sessionId: string | null }) {
  const { visibleOwner, expanded } = usePreviewController();
  const docked = useWebTabPip((s) => s.docked);
  const dockHover = useWebTabPip((s) => s.dockHover);
  const register = useCallback((element: HTMLDivElement | null) => {
    if (!element || !sessionId) return;
    // A change of conversation may reuse the same DOM node and dimensions.
    const dockSlot = { element, sessionId };
    useWebTabPip.setState({ dockSlot });
    return () => {
      if (useWebTabPip.getState().dockSlot === dockSlot) useWebTabPip.setState({ dockSlot: null });
    };
  }, [sessionId]);
  if (!sessionId || visibleOwner !== sessionId || expanded || !(docked || dockHover)) return null;
  return <div
    ref={register}
    className="dag-pip-dock"
    data-pip-dock=""
    data-pip-session={sessionId}
    style={{ paddingTop: PIP_HEADER_HEIGHT, aspectRatio: PIP_DOCK_WIDTH / (PIP_DOCK_HEIGHT - PIP_HEADER_HEIGHT) }}
    aria-hidden="true"
  />;
}
