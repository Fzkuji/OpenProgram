/** The owner's rules per website, read from the global permission rules: a
 *  website is one `domain:` rule for each tool that opens pages, the
 *  browsers of `computer_use` and `web_fetch`
 *  (openprogram/runtime/permissions/site_rules.py). */

export type SiteBehavior = "allow" | "ask" | "deny";
export type RuleLists = Partial<Record<SiteBehavior, string[]>>;

export interface SiteRow {
  host: string;
  /** What holds in the built-in browser and the user's own, or null when no rule names the site there. */
  browser: SiteBehavior | null;
  /** What holds for pages fetched as text without a browser. */
  fetch: SiteBehavior | null;
}

const RULE = /^(computer_use|web_fetch)\(domain:([^()]+)\)$/i;
// A site in several lists is decided by the first of these, as the Worker decides.
const ORDER: SiteBehavior[] = ["deny", "ask", "allow"];

/** One row per website the rules name, by name. */
export function siteRows(rules: RuleLists): SiteRow[] {
  const rows = new Map<string, SiteRow>();
  for (const behavior of ORDER) {
    for (const rule of rules[behavior] ?? []) {
      const match = RULE.exec(rule.trim());
      const host = match?.[2].trim().toLowerCase();
      if (!match || !host) continue;
      const row = rows.get(host) ?? { host, browser: null, fetch: null };
      const part = match[1].toLowerCase() === "web_fetch" ? "fetch" : "browser";
      row[part] ??= behavior;
      rows.set(host, row);
    }
  }
  return [...rows.values()].sort((a, b) => a.host.localeCompare(b.host));
}
