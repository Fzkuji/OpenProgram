/**
 * lib/i18n/format.ts alone says how a date, a number and "ago" read, in the
 * reader's language: a formatter made anywhere else follows the browser or
 * has steps of its own. `Intl.DateTimeFormat().resolvedOptions()`, which asks
 * for the time zone, stays free.
 */

const LOCALE_METHODS = new Set(["toLocaleString", "toLocaleDateString", "toLocaleTimeString"]);
const FORMATTERS = new Set(["DateTimeFormat", "NumberFormat", "RelativeTimeFormat"]);
const AGO = /(\bago|(秒|分钟|小时|天|周|个月|年)前)$/;

const named = (node) => node.type === "MemberExpression" && !node.computed && node.property.type === "Identifier"
  ? node.property.name : null;

export default {
  meta: {
    type: "problem",
    docs: { description: "Dates, numbers and \"ago\" are worded by lib/i18n/format.ts" },
    schema: [],
    messages: {
      format: "{{name}} outside lib/i18n/format.ts. Use dateText, dayText, untilText or countText from "
        + "@/lib/i18n/format, which take `text` and so follow the language of the page.",
      ago: "A text for \"ago\" outside lib/i18n/format.ts. Use agoText from @/lib/i18n/format.",
    },
  },
  create(context) {
    function formatter(node) {
      const name = named(node.callee);
      if (LOCALE_METHODS.has(name)) context.report({ node, messageId: "format", data: { name: `${name}()` } });
      if (!FORMATTERS.has(name) || node.callee.object.name !== "Intl") return;
      if (named(node.parent) === "resolvedOptions" && !node.arguments.length) return;
      context.report({ node, messageId: "format", data: { name: `Intl.${name}` } });
    }
    const ago = (node, value) => {
      if (AGO.test(value)) context.report({ node, messageId: "ago" });
    };
    return {
      NewExpression: formatter,
      CallExpression: formatter,
      Literal(node) { if (typeof node.value === "string") ago(node, node.value); },
      TemplateElement(node) { if (node.tail) ago(node, node.value.cooked ?? ""); },
      JSXText(node) { ago(node, node.value.trimEnd()); },
    };
  },
};
