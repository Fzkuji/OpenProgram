/**
 * Coalesces the file tree's decoration redraws (folder sizes, search marks).
 *
 * Any number of requests in one frame cause one redraw. While the tree is
 * hidden (a `display: none` ancestor, or detached) nothing is drawn; the
 * request is kept and drawn once by `resume()` when the tree shows again.
 */
export interface DecorationRedraw {
  /** Ask for a redraw on the next frame. */
  request(): void;
  /** The tree may have become visible: draw now if a redraw is owed. */
  resume(): void;
  /** Drop a pending frame (unmount); later requests schedule again. */
  cancel(): void;
}

export interface DecorationRedrawOptions {
  redraw(): void;
  visible(): boolean;
  requestFrame?(callback: () => void): number;
  cancelFrame?(handle: number): void;
}

export function createDecorationRedraw(options: DecorationRedrawOptions): DecorationRedraw {
  const requestFrame = options.requestFrame ?? (callback => requestAnimationFrame(callback));
  const cancelFrame = options.cancelFrame ?? (handle => cancelAnimationFrame(handle));
  let owed = false;
  let frame: number | null = null;
  const flush = () => {
    if (!owed || !options.visible()) return;
    owed = false;
    options.redraw();
  };
  return {
    request() {
      owed = true;
      if (frame !== null) return;
      frame = requestFrame(() => { frame = null; flush(); });
    },
    resume() {
      if (frame !== null) { cancelFrame(frame); frame = null; }
      flush();
    },
    cancel() {
      if (frame !== null) cancelFrame(frame);
      frame = null;
      owed = false;
    },
  };
}

/** Whether the box an observer reports is drawn: under a `display: none`
 *  ancestor, or detached, it is reported empty. Read where the observer
 *  reports, it lays nothing out; asking the element would. */
export function showsBox(box: { width: number; height: number } | undefined): boolean {
  return Boolean(box && (box.width > 0 || box.height > 0));
}
