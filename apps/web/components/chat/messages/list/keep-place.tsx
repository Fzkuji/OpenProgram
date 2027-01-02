"use client";
import { Component, type RefObject } from "react";

import { captureHistoryAnchor, placeAnchor, type HistoryAnchor } from "@/lib/chat/history/history-viewport";
import { viewportMoving } from "@/lib/tabs/canvas/rail-motion";
import { WIDTH_SETTLING_ATTR } from "./use-message-viewport";

interface Props {
  /** The rows drawn (useRowWindow); the view is held when they change. */
  drawn: ReadonlySet<string> | null;
  areaRef?: RefObject<HTMLElement | null>;
}

function sameDrawnSet(a: ReadonlySet<string> | null, b: ReadonlySet<string> | null): boolean {
  if (a === b) return true;
  if (!a || !b || a.size !== b.size) return false;
  for (const id of a) if (!b.has(id)) return false;
  return true;
}

/**
 * Keeps the reader's line where it is while rows are drawn or let go.
 *
 * A row drawn for the first time has another height than the estimate its
 * place was held at, and the chat area has no native scroll anchoring. The
 * first row in view is noted before such a commit changes the page and put
 * back after it, once for all rows. It is a class because only
 * getSnapshotBeforeUpdate reads the page before the commit: afterwards the
 * browser has already clamped a view near the end. A view at the end needs
 * nothing: it stays there, or follows (use-chat-area-stick.ts).
 */
export class KeepPlace extends Component<Props> {
  shouldComponentUpdate(next: Props): boolean {
    return !sameDrawnSet(next.drawn, this.props.drawn);
  }

  private area(): HTMLElement | null {
    return this.props.areaRef?.current ?? document.getElementById("chatArea");
  }

  getSnapshotBeforeUpdate(): HistoryAnchor | null {
    if (viewportMoving()) return null;
    const area = this.area();
    if (!area || area.hasAttribute(WIDTH_SETTLING_ATTR)) return null;
    const clientHeight = area.clientHeight;
    if (clientHeight <= 0 || area.scrollHeight - area.scrollTop - clientHeight < 2) return null;
    return captureHistoryAnchor(area);
  }

  componentDidUpdate(_props: Props, _state: unknown, anchor: HistoryAnchor | null): void {
    const area = this.area();
    if (area && anchor) placeAnchor(area, anchor);
  }

  render() {
    return null;
  }
}
