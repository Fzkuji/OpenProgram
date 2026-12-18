"use client";
import { Component, type RefObject } from "react";

import { captureHistoryAnchor, placeAnchor, type HistoryAnchor } from "@/lib/chat/history/history-viewport";

interface Props {
  /** The rows drawn (useRowWindow); the view is held when they change. */
  drawn: ReadonlySet<string> | null;
  areaRef?: RefObject<HTMLElement | null>;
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
    return next.drawn !== this.props.drawn;
  }

  private area(): HTMLElement | null {
    return this.props.areaRef?.current ?? document.getElementById("chatArea");
  }

  getSnapshotBeforeUpdate(): HistoryAnchor | null {
    const area = this.area();
    if (!area || area.scrollHeight - area.scrollTop - area.clientHeight < 2) return null;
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
