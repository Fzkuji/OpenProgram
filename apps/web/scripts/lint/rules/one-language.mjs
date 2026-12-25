/**
 * A text that certainly reaches a person stands beside its Chinese. What
 * counts as one, and how a text that is the same in every language is marked,
 * is said in ../texts.mjs, which the terminal and the desktop App ask too.
 */
import { untranslated } from "../texts.mjs";

export default {
  meta: {
    type: "problem",
    docs: { description: "Every shown text is written in English and Chinese" },
    schema: [],
    messages: {
      half: "\"{{text}}\" has no Chinese beside it. Write text(en, zh), or translateText(en, zh) outside a component. "
        + "A text that is the same in every language gets a comment: // one language: <reason>",
    },
  },
  create: (context) => ({
    Program() {
      for (const { line, column, text, shown } of untranslated(context.sourceCode.text, context.filename)) {
        if (shown) context.report({ loc: { line, column }, messageId: "half", data: { text } });
      }
    },
  }),
};
