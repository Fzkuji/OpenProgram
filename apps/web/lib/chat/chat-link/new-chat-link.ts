/**
 * Links that prepare a new conversation: `openprogram://new?message=…&project=…&model=…`,
 * and the same query on this page's own address, `/chat?new=1&message=…`.
 *
 * Whoever wrote the link is unknown, so a link only prepares: the text stands in the
 * message box and is sent by the person or not at all, and nothing in it acts by itself
 * once it is sent. A command, a direct function call, an `@file` mention or an
 * attachment marker becomes plain text the person can see, characters nobody sees are
 * left out, and a text over the limit is refused rather than cut.
 *
 * Plain TypeScript, so tests and the command line's documentation use the same rules.
 */
import { MENTION_TOKEN, quietRanges } from "../../../components/chat/composer/attach/mention/at-mention.ts";

/** The longest message a link prepares, in characters. */
export const MAX_LINK_MESSAGE = 10_000;
/** The longest project or model name read from a link. */
const MAX_NAME = 1000;

export interface NewChatLink {
  message: string;
  project: string;
  model: string;
  /** The message was longer than MAX_LINK_MESSAGE and was not taken. */
  tooLong: boolean;
}

const SCHEMES = new Set(["openprogram:", "openprogram-dev:"]);

// Control characters but the line break and the tab, soft hyphen, zero-width and
// direction marks, tag characters, variation selectors beyond emoji's, and the
// private characters the message box marks pasted blocks with. Zero-width joiners
// stay: emoji and several scripts need them.
const UNSEEN = /[\u0000-\u0008\u000b-\u001f\u007f-\u009f\u00ad\u061c\u180e\u200b\u200e\u200f\u2028-\u202e\u2060-\u206f\ufeff\ufff9-\ufffb\ue000-\uf8ff]|[\u{e0000}-\u{e0fff}]/gu;

function clean(value: string): string {
  return value.replace(/\r\n?/g, "\n").replace(UNSEEN, "").trim();
}

/** The link's text with everything that would act on sending written as plain text.
 *  `isFunction` says whether a name is a function the message box would call. */
export function withoutActions(text: string, isFunction: (name: string) => boolean = () => true): string {
  let out = text.replace(/\[(attachment\s*:)/gi, "[ $1");
  // Again until nothing changes: a quoted mention can hold another one, which counts once the outer one is text.
  for (let before = ""; before !== out;) {
    before = out;
    const quiet = quietRanges(out);
    out = out.replace(MENTION_TOKEN, (whole: string, lead: string, _quoted: string | undefined, _bare: string | undefined, at: number) =>
      quiet.some(([from, to]) => at + lead.length >= from && at + lead.length < to)
        ? whole : `${lead}\`${whole.slice(lead.length)}\``);
  }
  // A command or a call is one only at the very start.
  out = out.replace(/^\/[^\s`]*/, (command) => `\`${command}\``);
  return out.replace(/^([A-Za-z_][\w.-]*)(?=\s*\()/, (name) => (isFunction(name) ? `\`${name}\`` : name));
}

/** What a link asks for, or null when it is not such a link. */
export function parseNewChatLink(raw: string): NewChatLink | null {
  let url: URL;
  try {
    url = new URL(raw.trim(), "http://localhost");
  } catch {
    return null;
  }
  const path = [url.hostname, ...url.pathname.split("/")].filter(Boolean);
  const here = (url.protocol === "http:" || url.protocol === "https:")
    && url.pathname.replace(/\/+$/, "") === "/chat" && url.searchParams.has("new");
  if (!here && !(SCHEMES.has(url.protocol) && path.length === 1 && path[0]!.toLowerCase() === "new")) return null;
  const message = clean(url.searchParams.get("message") ?? "");
  const tooLong = Array.from(message).length > MAX_LINK_MESSAGE;
  const name = (key: string) => clean(url.searchParams.get(key) ?? "").replace(/\s+/g, " ").slice(0, MAX_NAME);
  return { message: tooLong ? "" : message, project: name("project"), model: name("model"), tooLong };
}

export interface LinkProject { id: string; name?: string; path?: string; hidden?: boolean }

/** The one existing project a link names, by its id, its folder or its name; null for none or several. */
export function linkedProject<T extends LinkProject>(projects: readonly T[], named: string): T | null {
  const shown = projects.filter((project) => !project.hidden);
  const byId = shown.find((project) => project.id === named);
  if (byId) return byId;
  const folder = (path: string) => {
    const plain = path.replace(/\\/g, "/").replace(/\/+$/, "");
    return /^([A-Za-z]:|\/\/)/.test(plain) ? plain.toLowerCase() : plain;
  };
  const byPath = shown.filter((project) => project.path && folder(project.path) === folder(named));
  if (byPath.length) return byPath.length === 1 ? byPath[0]! : null;
  const byName = shown.filter((project) => project.name?.trim().toLowerCase() === named.toLowerCase());
  return byName.length === 1 ? byName[0]! : null;
}

export interface LinkModel { provider: string; id: string; name?: string }

/** The enabled model a link names, as `provider/model`, a model id or its name; null when none is enabled. */
export function linkedModel<T extends LinkModel>(models: readonly T[], named: string): T | null {
  const want = named.toLowerCase();
  const by = (read: (model: T) => string | undefined) => models.find((model) => read(model)?.toLowerCase() === want);
  return by((model) => `${model.provider}/${model.id}`) ?? by((model) => `${model.provider}:${model.id}`)
    ?? by((model) => model.id) ?? by((model) => model.name) ?? null;
}
