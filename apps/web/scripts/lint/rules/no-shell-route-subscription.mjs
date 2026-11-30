/**
 * Shell components (sidebar, tab strip, right sidebar, the shell itself)
 * stay mounted across routes. A route hook there renders the whole part on
 * every navigation, so a handler reads `window.location` when it runs
 * instead. Where what the part draws really follows the route, a
 * `// shell-route: <reason>` comment on the line or the one above allows it.
 */
import { hasReasonComment } from "./shared.mjs";

const ROUTE_HOOKS = new Set([
  "usePathname", "useSearchParams", "useParams",
  "useSelectedLayoutSegment", "useSelectedLayoutSegments",
]);

export default {
  meta: {
    type: "problem",
    docs: { description: "No route subscription in components that persist across routes" },
    schema: [],
    messages: {
      route: "{{name}}() renders this shell part on every navigation. Read window.location (or "
        + "store.getState()) inside the handler that needs it; if what this part draws follows the "
        + "route, isolate it in a small leaf and mark the call `// shell-route: <reason>`.",
    },
  },
  create(context) {
    const local = new Map(); // local name -> imported hook
    return {
      ImportDeclaration(node) {
        if (node.source.value !== "next/navigation") return;
        for (const specifier of node.specifiers) {
          if (specifier.type === "ImportSpecifier" && ROUTE_HOOKS.has(specifier.imported.name)) {
            local.set(specifier.local.name, specifier.imported.name);
          }
        }
      },
      CallExpression(node) {
        if (node.callee.type !== "Identifier" || !local.has(node.callee.name)) return;
        if (hasReasonComment(context.sourceCode, node, "shell-route")) return;
        context.report({ node, messageId: "route", data: { name: local.get(node.callee.name) } });
      },
    };
  },
};
