/** Which research each tab shows. A tab keeps the path of its page and not
 *  the query (lib/tabs), so two report tabs share the address `/research`:
 *  the query counts when it changes, the tab's own choice otherwise. */
export interface Shown { session: string; id: string }

const KEY = "openprogram.research.tabs";
let lastQuery = "";

function read(): Record<string, Shown> {
  try { return JSON.parse(sessionStorage.getItem(KEY) ?? "{}") as Record<string, Shown>; } catch { return {}; }
}

export function shownResearch(tab: string | null, pathname: string | null, named: Shown): Shown | null {
  const key = tab ?? "";
  const kept = read();
  if (pathname !== "/research") {
    lastQuery = "";
    return kept[key] ?? null;
  }
  const query = named.session && named.id ? `${named.session}/${named.id}` : "";
  if (!query || (query === lastQuery && kept[key])) return kept[key] ?? null;
  lastQuery = query;
  try { sessionStorage.setItem(KEY, JSON.stringify({ ...kept, [key]: named })); } catch { /* found by its address only */ }
  return named;
}
