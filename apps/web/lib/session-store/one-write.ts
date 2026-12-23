import type { StateCreator, StoreApi } from "zustand";

/**
 * A store several of whose writes can reach its readers as one: inside
 * `asOneWrite` the state changes at once for whoever reads it, and those who
 * subscribe are told when the work is done, from what it was before to what
 * it is after.
 */
export function joinedWrites<State>(): {
  store(create: StateCreator<State>): StateCreator<State>;
  asOneWrite<T>(work: () => T): T;
} {
  const readers = new Set<(state: State, previous: State) => void>();
  let api: StoreApi<State>;
  let joining = 0;
  let before: { state: State } | null = null;

  const tell = (state: State, previous: State) => {
    if (joining) { before ??= { state: previous }; return; }
    for (const reader of readers) reader(state, previous);
  };
  return {
    store: (create) => (set, get, given) => {
      api = given;
      api.subscribe(tell);
      api.subscribe = (reader) => {
        readers.add(reader);
        return () => readers.delete(reader);
      };
      return create(set, get, api);
    },
    asOneWrite(work) {
      joining += 1;
      try {
        return work();
      } finally {
        joining -= 1;
        if (!joining && before) {
          const previous = before.state;
          before = null;
          tell(api.getState(), previous);
        }
      }
    },
  };
}
