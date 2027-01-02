/** Goes to one sub-agent from a list of them: the strip above the composer
 *  and the Overview panel. */
import { loadSubAgentTranscript } from "@/lib/chat/transcript/sub-agent-transcripts";
import { checkoutBranch } from "@/lib/runtime-bridge/session/checkout";
import * as conversationsModule from "@/lib/runtime-bridge/session/conversations";

export interface SubAgentPlace {
  /** Its Job, else its branch's head, else its card. */
  key: string;
  /** Transcript row id of its card, and of the reply that holds the card. */
  cardId: string;
  anchorId: string;
  targetSessionId: string;
  headId: string;
  jobId: string;
}

function cssEscape(value: string): string {
  return typeof CSS !== "undefined" && typeof CSS.escape === "function" ? CSS.escape(value) : value;
}

function flashElement(el: HTMLElement): void {
  el.scrollIntoView?.({ behavior: "smooth", block: "center" });
  el.classList.add("dag-flash");
  window.setTimeout(() => el.classList.remove("dag-flash"), 1400);
}

const nextFrame = () => new Promise<void>((r) => (typeof requestAnimationFrame === "function" ? requestAnimationFrame(() => r()) : window.setTimeout(r, 0)));

async function waitForStepElement(headSelector: string, msgSelector: string, maxAttempts = 16): Promise<HTMLElement | null> {
  const started = performance.now();
  const limit = Math.max(maxAttempts, 128);
  for (let i = 0; i < limit; i += 1) {
    await nextFrame();
    const found = (headSelector ? document.querySelector<HTMLElement>(headSelector) : null)
      ?? document.querySelector<HTMLElement>(msgSelector);
    if (found) return found;
    if (i + 1 >= maxAttempts && performance.now() - started >= 256) break;
  }
  return null;
}

/** Show a sub-agent's row in the transcript and open it; with no such row
 *  loaded, open its branch. */
export async function inspectSubAgent(
  agent: SubAgentPlace,
  currentSessionId: string,
  event?: { metaKey?: boolean; ctrlKey?: boolean },
): Promise<void> {
  if (typeof document !== "undefined" && agent.targetSessionId === currentSessionId) {
    const headSelector = agent.headId
      ? `.tl-step[data-head-id="${cssEscape(agent.headId)}"]`
      : "";
    const msgSelector = `.tl-step[data-msg-id="${cssEscape(agent.cardId)}"]`;
    const anchorSelector = `[data-msg-id="${cssEscape(agent.anchorId)}"], [data-msg-ids~="${cssEscape(agent.anchorId)}"]`;

    let stepEl = (headSelector ? document.querySelector<HTMLElement>(headSelector) : null)
      ?? document.querySelector<HTMLElement>(msgSelector);

    if (!stepEl && agent.headId) {
      const strip = document.querySelector<HTMLElement>(`.tl[data-subagent-heads~="${cssEscape(agent.headId)}"]`);
      if (strip?.getAttribute("data-open") === "0") {
        strip.querySelector<HTMLElement>(".tl-toggle")?.click();
        // Collapsed execution strips mount children asynchronously via React + MotionDrawer.
        stepEl = await waitForStepElement(headSelector, msgSelector);
      } else {
        stepEl = (headSelector ? document.querySelector<HTMLElement>(headSelector) : null)
          ?? document.querySelector<HTMLElement>(msgSelector);
      }
    }

    if (stepEl) {
      const headBtn = stepEl.querySelector<HTMLElement>('.tl-step-head[aria-expanded="false"]');
      headBtn?.click();
      flashElement(stepEl);
      return;
    }

    const anchorEl = document.querySelector<HTMLElement>(anchorSelector);
    if (anchorEl) {
      flashElement(anchorEl);
      return;
    }
  }

  // Fallback when the sub-agent's transcript lives in another session or off-window branch.
  if (!agent.targetSessionId) return;
  const target = (await loadSubAgentTranscript(agent.targetSessionId, agent.key, {
    jobId: agent.jobId || undefined,
    headId: agent.headId || undefined,
  })) || agent.headId;
  if (
    agent.targetSessionId !== currentSessionId
    && "openSessionAtBranch" in conversationsModule
    && typeof conversationsModule.openSessionAtBranch === "function"
  ) {
    await conversationsModule.openSessionAtBranch(agent.targetSessionId, target || undefined, {
      currentSessionId,
      split: Boolean(event?.metaKey || event?.ctrlKey),
    });
    return;
  }
  if (target) {
    await checkoutBranch(agent.targetSessionId, target);
  }
}
