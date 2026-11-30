/**
 * Render counts of the shell parts, for the interaction scenarios
 * (scripts/testing/perf, docs/reference/design/ui/performance-architecture.html).
 *
 * Only the profiling build (`OPENPROGRAM_WEB_PROFILING=1 next build`, see
 * next.config.mjs) sets NEXT_PUBLIC_OPENPROGRAM_PROFILING. There `profiled`
 * wraps a part in a React <Profiler> whose onRender counts commits per id
 * on `window.__opPerf.renders`, and the router push is published for the
 * route scenarios. In every other build the constant folds away and
 * `profiled(id, element)` is the element itself: no extra fiber, no work.
 */
import { Profiler, type ProfilerOnRenderCallback, type ReactNode } from "react";
import { navigate } from "@/lib/nav/navigate";

const PROFILING = process.env.NEXT_PUBLIC_OPENPROGRAM_PROFILING === "1";

type PerfRenders = Record<string, { mount: number; update: number }>;
type PerfGlobal = { renders: PerfRenders; navigate?: (path: string) => void };

function perfGlobal(): PerfGlobal {
  const holder = window as unknown as { __opPerf?: Partial<PerfGlobal> };
  const perf = (holder.__opPerf ??= {});
  perf.renders ??= {};
  return perf as PerfGlobal;
}

const onRender: ProfilerOnRenderCallback = (id, phase) => {
  const renders = perfGlobal().renders;
  const entry = (renders[id] ??= { mount: 0, update: 0 });
  if (phase === "mount") entry.mount += 1;
  else entry.update += 1;
};

if (PROFILING && typeof window !== "undefined") perfGlobal().navigate = navigate;

export const profiled: (id: string, element: ReactNode) => ReactNode = PROFILING
  ? (id, element) => <Profiler id={id} onRender={onRender}>{element}</Profiler>
  : (_id, element) => element;
