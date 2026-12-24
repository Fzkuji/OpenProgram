/**
 * A request of the agent asked and answered by voice: the words that are read
 * out, and what an utterance means as its answer.
 *
 * A question takes an option by its number or its name, and the user's own
 * words where the request allows them. An approval runs something, so it
 * takes only a phrase that is said for this purpose ("allow once"): "yes" or
 * "okay" is asked again, since it can be meant for somebody else in the room.
 * What cannot be judged by ear stays on the screen: a critical operation, one
 * whose content is too long to be read out, a form, a protected form (what is
 * said becomes text of the conversation), and an answer whose
 * delivery is not confirmed. An approval that stays there can still be denied
 * by voice. Pure, so tests load it as it is.
 */
import type { PendingDecision } from "../session-store/types";
import { spokenKey } from "./spoken-commands.ts";

export type Text = (en: string, zh: string) => string;

/** One question of a request; a request of kind `ask_many` has several. */
interface Question {
  prompt: string;
  options: string[];
  descriptions: Record<string, string>;
  multi: boolean;
  custom: boolean;
}

export interface RequestInfo {
  decision: PendingDecision;
  /** An approval: its heading and what would run, in the reader's language. "" when that cannot be named. */
  title?: string;
  subject?: string;
  /** An answer was sent and its delivery is not confirmed: only the card can repeat it. */
  unconfirmed?: boolean;
}

/** What an utterance led to. */
export type Heard =
  /** The request is answered or declined with this. */
  | { kind: "answer"; value: unknown }
  | { kind: "decline"; reason?: string }
  /** Something is to be read out: the next question, or that the words were not an answer. */
  | { kind: "say"; words: string }
  /** Not an answer, and it was said often enough. */
  | { kind: "nothing" };

/** The answer of one question: chosen options and the user's own words, as the card keeps them. */
export interface SpokenPick { picked: string[]; custom: string }

/** An operation described in more characters than this is read on the screen. */
const SUBJECT_CHARS = 280;
/** How often in a row the request says that it did not understand. */
const MAX_UNCLEAR = 2;

const keys = (phrases: string[]) => new Set(phrases.map(spokenKey));

const ALLOW = keys([
  "allow once", "allow it once", "allow this once", "yes, allow once", "yes, allow it once", "approve once", "approve it once",
  "允许一次", "允许这一次", "允许执行一次", "同意一次", "批准一次", "是的，允许一次", "好的，允许一次",
]);
const CONFIRM = keys(["confirm", "yes, confirm", "I confirm", "确认", "是的，确认", "我确认"]);
const DENY = keys([
  "deny", "deny it", "no", "no, deny it", "refuse", "reject", "reject it", "don't", "do not", "don't do it", "don't allow it",
  "cancel", "cancel it",
  "拒绝", "不允许", "不同意", "不批准", "不行", "不可以", "不要", "不要执行", "否", "不", "取消",
]);
const SKIP = keys(["skip", "skip it", "skip this", "skip this question", "跳过", "跳过这个", "跳过这个问题", "跳过吧"]);
const REPEAT = keys([
  "repeat", "repeat that", "say that again", "say it again", "again", "pardon", "what",
  "再说一遍", "重复", "重复一遍", "再说一次", "什么",
]);

const DIGITS = "一二三四五六七八九";
const NUMBER_WORDS = ["one", "two", "three", "four", "five", "six", "seven", "eight", "nine"];
const ORDINAL_WORDS = ["first", "second", "third", "fourth", "fifth", "sixth", "seventh", "eighth", "ninth"];
const ENGLISH_NUMBER = new RegExp(
  `^(?:i(?:choose|pick|take))?(?:number|option|choice|answer|the)?(${[...NUMBER_WORDS, ...ORDINAL_WORDS].join("|")}`
  + "|[1-9](?:st|nd|rd|th)?)(?:one|option|choice)?$");

/** The number a phrase names as a choice ("2", "option two", "the second one", "第二个", "选二"), or 0. */
export function spokenNumber(phrase: string): number {
  const key = spokenKey(phrase);
  const chinese = /^(?:我?选(?:择)?)?(?:选项|第)?([一二两三四五六七八九1-9])(?:个|项|号|种|条)?(?:选项|吧)?$/.exec(key);
  if (chinese) {
    const digit = chinese[1]!;
    return digit === "两" ? 2 : DIGITS.includes(digit) ? DIGITS.indexOf(digit) + 1 : Number(digit);
  }
  const word = ENGLISH_NUMBER.exec(key)?.[1];
  if (!word) return 0;
  return Number.parseInt(word, 10) || Math.max(NUMBER_WORDS.indexOf(word), ORDINAL_WORDS.indexOf(word)) + 1;
}

/** What may stand before and after the name of an option without changing what is chosen. */
const LEAD = new RegExp("^(?:(?:"
  + "um|uh|hmm|well|so|then|okay|ok|yes|yeah|yep|sure|please|just|i think|i would|id|i will|ill|i|we will|we|lets|let us"
  + "|choose|pick|take|select|want|use|prefer|like|go with|go for|going with|to|the|option|my answer is|its|it is"
  + ")(?![\\p{Script=Latin}\\p{N}])"
  + "|那就是|就是|那就|那|就|请|嗯|好的|好|是的|我想要|我想用|我想选|我|还是|选择|选项|选|采用|使用|用|要)\\s*", "u");
const TAIL = new RegExp("\\s*(?:(?<![\\p{Script=Latin}\\p{N}])(?:please|then|thanks|thank you|option|one|is fine|is good|sounds good)"
  + "|吧|了|啦|就行|就好|就可以|可以|这个|那个|选项|谢谢)$", "u");
/** Words that turn an option into its opposite: "deploy" does not name "Do not deploy". */
const NEGATIONS = new Set([
  "not", "no", "never", "dont", "doesnt", "wont", "cant", "cannot", "without", "except", "avoid", "skip", ..."不别勿无没非免除",
]);
/** Part of an option's name counts from this length. */
const PART_CHARS = 4;

/** `text` in lower case, with one space in place of any punctuation. */
const spokenWords = (text: string) =>
  text.normalize("NFKC").toLowerCase().replace(/['’]/g, "").replace(/[\s\p{P}\p{S}\p{C}]+/gu, " ").trim();

/** The utterance, then what is left of it as the words around a choice go
 *  ("I'd like Postgres, please"); `bare` is the shortest, "" when there were
 *  only such words. Every other word stays, so "not Postgres" is not taken
 *  for "Postgres". */
function withoutFraming(said: string): { phrases: string[]; bare: string } {
  const phrases: string[] = [];
  for (let rest = spokenWords(said); ;) {
    let bare = rest;
    while (bare) {
      phrases.push(bare);
      const shorter = bare.replace(TAIL, "");
      if (shorter === bare) break;
      bare = shorter;
    }
    const next = rest.replace(LEAD, "");
    if (next === rest) return { phrases, bare };
    rest = next;
  }
}

/** Whether whole words of `option` are `phrase`, and the others do not negate it. */
function isPartOf(phrase: string, option: string): boolean {
  const wanted = spokenKey(phrase);
  if (wanted.length < PART_CHARS) return false;
  const words = spokenWords(option).match(/\p{Script=Han}|[^\s\p{Script=Han}]+/gu) ?? [];
  return words.some((_, from) => words.some((__, last) => last >= from
    && words.slice(from, last + 1).join("") === wanted
    && ![...words.slice(0, from), ...words.slice(last + 1)].some((word) => NEGATIONS.has(word))));
}

/** The option an utterance names, by its number or its text; null when none or several fit. */
function optionOf(said: string, options: string[]): string | null {
  const named = said ? options.filter((option) => spokenKey(option) === spokenKey(said)) : [];
  if (named.length === 1) return named[0]!;
  const number = spokenNumber(said);
  if (number) return options[number - 1] ?? null;
  const { phrases, bare } = withoutFraming(said);
  for (const phrase of phrases) {
    const same = options.filter((option) => spokenKey(option) === spokenKey(phrase));
    if (same.length) return same.length === 1 ? same[0]! : null;
  }
  for (const phrase of bare ? phrases : []) {
    const near = options.filter((option) => isPartOf(phrase, option));
    if (near.length) return near.length === 1 ? near[0]! : null;
  }
  return null;
}

/** The options an utterance names together: "one and three", "第一个和第三个". */
function optionsOf(said: string, options: string[]): string[] | null {
  const whole = optionOf(said, options);
  const parts = said.split(/[,，、;；]|\band\b|和|跟|以及|还有/i).map((part) => part.trim()).filter((part) => spokenKey(part));
  if (parts.length < 2) return whole ? [whole] : null;
  const found = parts.map((part) => optionOf(part, options));
  if (found.every((option): option is string => option !== null)) return [...new Set(found)];
  return whole ? [whole] : null;
}

function questionsOf(decision: PendingDecision): Question[] {
  if (decision.kind === "ask_many") {
    return (decision.questions ?? []).map((one) => ({
      prompt: one.question_title ?? one.prompt, options: one.options, descriptions: one.option_descriptions ?? {},
      multi: one.multi, custom: one.allow_custom,
    }));
  }
  return [{
    prompt: decision.prompt, options: decision.options ?? [], descriptions: {},
    multi: decision.multi, custom: decision.allow_custom,
  }];
}

export class SpokenRequest {
  readonly decision: PendingDecision;
  /** Whether it is decided on the screen; an approval can be denied by voice even then. */
  readonly onScreen: boolean;
  /** The answers so far, by question. */
  readonly picks: SpokenPick[] = [];

  private readonly info: RequestInfo;
  private readonly questions: Question[];
  private unclear = 0;

  constructor(info: RequestInfo) {
    this.info = info;
    this.decision = info.decision;
    this.questions = questionsOf(info.decision);
    this.onScreen = Boolean(info.unconfirmed) || info.decision.kind === "form" || info.decision.kind === "secure_input"
      || (info.decision.kind === "approval" && !this.canBeHeard())
      || (info.decision.kind === "ask_many" && !this.questions.length);
  }

  /** An answer was sent before and may have arrived. */
  get unconfirmed(): boolean {
    return Boolean(this.info.unconfirmed);
  }

  /** An approval that is not critical and whose operation can be said in full. */
  private canBeHeard(): boolean {
    const { decision, subject = "" } = this.info;
    return decision.risk_level !== "high"
      && !decision.args?._sandbox_escalation
      && decision.tool !== "permissions"
      && Boolean(subject.trim()) && subject.length <= SUBJECT_CHARS;
  }

  private get question(): Question {
    return this.questions[this.picks.length]!;
  }

  /** What is read out when the request appears, or when the user asks for it again. */
  words(text: Text): string {
    const { decision, title = "", subject = "", unconfirmed } = this.info;
    if (unconfirmed) {
      return text("It is not confirmed that your answer arrived. Check the request on the screen.",
        "还不能确认你的回答是否送达，请在屏幕上查看这个请求。");
    }
    if (decision.kind === "form") {
      return `${decision.prompt}\n${text("This form is filled in on the screen. Say “skip” to leave it out.",
        "这个表单需要在屏幕上填写。说“跳过”可以略过。")}`;
    }
    if (decision.kind === "secure_input") {
      return `${decision.prompt}\n${text(
        "Type it into the protected form on the screen. Do not say it aloud. Say “skip” to leave it out.",
        "请在屏幕上的受保护表单中输入，不要说出来。说“跳过”可以略过。")}`;
    }
    if (decision.kind === "approval") {
      const heading = title || decision.prompt;
      return this.onScreen
        ? `${heading}\n${text("Look at this one on the screen before you allow it. Say “deny” to refuse it.",
          "这项操作请先在屏幕上看清楚再允许。说“拒绝”可以直接拒绝。")}`
        : `${heading}\n${subject}\n${text("Say “allow once” or “deny”.", "请说“允许一次”或“拒绝”。")}`;
    }
    if (decision.kind === "confirm") {
      return `${decision.prompt}\n${text("Say “confirm” or “cancel”.", "请说“确认”或“取消”。")}`;
    }
    const lead = decision.kind === "ask_many" && !this.picks.length && decision.prompt ? `${decision.prompt}\n` : "";
    return lead + this.questionWords(text);
  }

  private questionWords(text: Text): string {
    const { prompt, options, descriptions, multi, custom } = this.question;
    const count = this.questions.length;
    const place = count > 1
      ? text(`Question ${this.picks.length + 1} of ${count}. `, `第 ${this.picks.length + 1} 题，共 ${count} 题。`) : "";
    const listed = options.map((option, at) => {
      const more = Object.hasOwn(descriptions, option) ? descriptions[option] : "";
      return text(`${at + 1}: ${option}${more ? `, ${more}` : ""}.`, `${at + 1}：${option}${more ? `，${more}` : ""}。`);
    });
    const how = !options.length ? ""
      : multi ? text("Say the numbers you want.", "请说出要选的编号，可以多选。")
      : custom ? text("Say a number, or answer in your own words.", "请说编号，或直接说你的回答。")
      : text("Say a number.", "请说编号。");
    return [place + prompt, ...listed, how].filter(Boolean).join("\n");
  }

  hear(said: string, text: Text): Heard {
    const key = spokenKey(said);
    if (!key) return { kind: "nothing" };
    if (REPEAT.has(key)) return { kind: "say", words: this.words(text) };
    if (this.info.unconfirmed) return this.notUnderstood(this.words(text));
    const { decision } = this;
    if (decision.kind === "form" || decision.kind === "secure_input") {
      return SKIP.has(key) ? { kind: "decline" } : this.notUnderstood(this.words(text));
    }
    if (decision.kind === "approval") {
      if (DENY.has(key)) return { kind: "decline" };
      if (this.onScreen) return this.notUnderstood(this.words(text));
      if (ALLOW.has(key)) return { kind: "answer", value: { answer: "approve", scope: "once" } };
      return this.notUnderstood(text(
        `I heard: ${said}. Say “allow once” to run it, or “deny”.`, `我听到的是：${said}。要执行请说“允许一次”，否则说“拒绝”。`));
    }
    if (decision.kind === "confirm") {
      if (DENY.has(key)) return { kind: "decline" };
      if (CONFIRM.has(key)) return { kind: "answer", value: decision.options?.[0] ?? "yes" };
      return this.notUnderstood(text(
        `I heard: ${said}. Say “confirm” or “cancel”.`, `我听到的是：${said}。请说“确认”或“取消”。`));
    }
    if (SKIP.has(key)) return { kind: "decline" };
    const pick = this.pickOf(said);
    if (!pick) {
      return this.notUnderstood(text(`I heard: ${said}. That is none of the options.`, `我听到的是：${said}，不在选项里。`)
        + `\n${this.questionWords(text)}`);
    }
    this.unclear = 0;
    this.picks.push(pick);
    if (this.picks.length < this.questions.length) return { kind: "say", words: this.questionWords(text) };
    const values = this.picks.map(({ picked, custom }, at) => {
      const all = custom ? [...picked, custom] : picked;
      return this.questions[at]!.multi ? all : all[0] ?? "";
    });
    return { kind: "answer", value: decision.kind === "ask_many" ? values : values[0] };
  }

  private pickOf(said: string): SpokenPick | null {
    const { options, multi, custom } = this.question;
    const found = multi ? optionsOf(said, options) : optionOf(said, options);
    if (found) return { picked: Array.isArray(found) ? found : [found], custom: "" };
    // A number that no option has is no answer in the user's own words.
    if (!custom || (options.length > 0 && spokenNumber(said))) return null;
    return { picked: [], custom: said.trim() };
  }

  /** `words`, but not again and again: a room with other voices would never be quiet. */
  private notUnderstood(words: string): Heard {
    this.unclear += 1;
    return this.unclear > MAX_UNCLEAR ? { kind: "nothing" } : { kind: "say", words };
  }
}
