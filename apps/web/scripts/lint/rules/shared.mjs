/** Helpers the performance lint rules share. */

const COMPONENT = /^[A-Z]/;
const HOOK = /^use[A-Z0-9]/;
const WRAPPERS = new Set(["memo", "forwardRef"]);

function isFunction(node) {
  return node.type === "FunctionDeclaration" || node.type === "FunctionExpression"
    || node.type === "ArrowFunctionExpression";
}

function calleeName(callee) {
  if (callee.type === "Identifier") return callee.name;
  if (callee.type === "MemberExpression" && !callee.computed && callee.property.type === "Identifier") {
    return callee.property.name;
  }
  return null;
}

/** The name a function is known by: its own, the variable it is assigned to,
 *  or that of a `memo(...)` / `forwardRef(...)` it is wrapped in. */
export function functionName(node) {
  if (node.id?.name) return node.id.name;
  let current = node;
  let parent = node.parent;
  while (parent?.type === "CallExpression" && WRAPPERS.has(calleeName(parent.callee) ?? "")) {
    current = parent;
    parent = parent.parent;
  }
  if (parent?.type === "VariableDeclarator" && parent.init === current && parent.id.type === "Identifier") {
    return parent.id.name;
  }
  return null;
}

/** Whether `node` runs while a component or hook renders (or inside a
 *  function created there): some enclosing function is named like a
 *  component (`Foo`) or a hook (`useFoo`). */
export function insideComponentOrHook(node) {
  for (let current = node.parent; current; current = current.parent) {
    if (!isFunction(current)) continue;
    const name = functionName(current);
    if (name && (COMPONENT.test(name) || HOOK.test(name))) return true;
  }
  return false;
}

/** Whether a `<tag>: <reason>` comment sits on a line from `fromLine - 1`
 *  through `node`'s own line. The reason must say something. */
export function hasReasonComment(sourceCode, node, tag, fromLine = node.loc.start.line) {
  const pattern = new RegExp(`\\b${tag}:\\s*\\S`);
  const last = node.loc.start.line;
  return sourceCode.getAllComments().some((comment) =>
    comment.loc.end.line >= fromLine - 1 && comment.loc.start.line <= last && pattern.test(comment.value));
}

export { calleeName };
