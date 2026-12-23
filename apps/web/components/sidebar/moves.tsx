"use client";

import { Component } from "react";
import { Moves, type Pace } from "@/lib/motion/moves";

/** The sidebar's one set of moving things: its links, computers, projects,
 *  chats and controls, whichever component draws them. */
const moves = new Moves({
  root: () => document.getElementById("sidebar"),
  view: ".rail-scroll",
  list: "#convList",
  // Closed, its open-only parts are still laid out, unseen; open, so is the closed rail's summary.
  skip: (root) => root.classList.contains("collapsed")
    ? ".rail-open-only, .sidebar-nav-label, .sidebar-nav-text" : "[data-rail-summary]",
  context: "data-wide-list",
});

interface MovesOnProps {
  /** What the sidebar looks like, as far as this part decides it: a change of it moves things. */
  form: string;
  /** Only these move with it. */
  only?: string;
  pace?: Pace;
}

/** Draws nothing. A class: only getSnapshotBeforeUpdate runs when the change
 *  is decided and the page still shows what was before. A change before this
 *  part's first frame moves nothing: no place it came from has been seen. */
export class MovesOn extends Component<MovesOnProps> {
  private drawn = false;
  componentDidMount(): void {
    requestAnimationFrame(() => { this.drawn = true; });
  }
  getSnapshotBeforeUpdate(before: MovesOnProps): null {
    if (this.drawn && before.form !== this.props.form) moves.capture(this.props.only);
    return null;
  }
  componentDidUpdate(before: MovesOnProps): void {
    if (this.drawn && before.form !== this.props.form) moves.play(this.props.pace);
  }
  render(): null { return null; }
}
