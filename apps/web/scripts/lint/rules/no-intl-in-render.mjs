/**
 * `new Intl.DateTimeFormat(...)` and option-taking `toLocale*String(...)`
 * build a formatter on each call; inside a component or hook that is once
 * per row per render. Build the formatter once at module scope (or cache it
 * by locale there) and call its `format`.
 */
import { insideComponentOrHook } from "./shared.mjs";

const LOCALE_METHODS = new Set(["toLocaleString", "toLocaleDateString", "toLocaleTimeString"]);

export default {
  meta: {
    type: "problem",
    docs: { description: "No Intl formatter construction inside components and hooks" },
    schema: [],
    messages: {
      intl: "new Intl.{{name}}() inside a component or hook builds a formatter on every render. "
        + "Create it once at module scope (cache it by locale there) and call its format().",
      locale: "{{name}}() with options builds an Intl formatter on every call. Use a formatter "
        + "created once at module scope instead.",
    },
  },
  create(context) {
    return {
      NewExpression(node) {
        const callee = node.callee;
        if (callee.type !== "MemberExpression" || callee.object.type !== "Identifier"
          || callee.object.name !== "Intl" || callee.computed) return;
        if (!insideComponentOrHook(node)) return;
        context.report({ node, messageId: "intl", data: { name: callee.property.name } });
      },
      CallExpression(node) {
        const callee = node.callee;
        if (callee.type !== "MemberExpression" || callee.computed
          || callee.property.type !== "Identifier" || !LOCALE_METHODS.has(callee.property.name)) return;
        if (node.arguments.length < 2) return;
        if (!insideComponentOrHook(node)) return;
        context.report({ node, messageId: "locale", data: { name: callee.property.name } });
      },
    };
  },
};
