/**
 * localStorage writes are synchronous and block the main thread for the
 * whole payload. One module (lib/storage/local-storage.ts) owns them, so
 * size limits and "unchanged, not written again" hold everywhere. Reading
 * (`getItem`, `key`, `length`, `typeof localStorage`) stays free; writing,
 * clearing, or handing the store to something else goes through the module.
 */

export const STORAGE_MODULE = "lib/storage/local-storage.ts";
const READS = new Set(["getItem", "key", "length"]);
const WRITES = new Set(["setItem", "removeItem", "clear"]);
const GLOBAL_OBJECTS = new Set(["window", "globalThis", "self"]);

function shadowed(sourceCode, node) {
  for (let scope = sourceCode.getScope(node); scope; scope = scope.upper) {
    const variable = scope.set.get("localStorage");
    if (variable && variable.defs.length > 0) return true;
  }
  return false;
}

function propertyName(member) {
  if (!member.computed && member.property.type === "Identifier") return member.property.name;
  if (member.computed && member.property.type === "Literal") return String(member.property.value);
  return null;
}

export default {
  meta: {
    type: "problem",
    docs: { description: "localStorage writes go through the storage module" },
    schema: [],
    messages: {
      write: `localStorage.{{name}}() outside ${STORAGE_MODULE}. Use writeLocal / removeLocal from `
        + "@/lib/storage/local-storage: they skip unchanged values and survive a full quota.",
      alias: `localStorage handed on outside ${STORAGE_MODULE}. Pass localStorageAdapter from `
        + "@/lib/storage/local-storage instead, so every write goes through one module.",
    },
  },
  create(context) {
    const sourceCode = context.sourceCode;
    function inspect(node) {
      let ref = node;
      while (["TSAsExpression", "TSNonNullExpression", "ParenthesizedExpression"].includes(ref.parent.type)) {
        ref = ref.parent;
      }
      const parent = ref.parent;
      if (parent.type === "UnaryExpression" && parent.operator === "typeof") return;
      if (parent.type === "TSTypeQuery") return;
      if (parent.type === "MemberExpression" && parent.object === ref) {
        const name = propertyName(parent);
        if (name !== null && READS.has(name)) return;
        if (name !== null && WRITES.has(name)) {
          context.report({ node: parent, messageId: "write", data: { name } });
          return;
        }
      }
      if (parent.type === "BinaryExpression" && ["===", "!==", "==", "!="].includes(parent.operator)) return;
      context.report({ node: ref, messageId: "alias" });
    }
    return {
      Identifier(node) {
        if (node.name !== "localStorage") return;
        const parent = node.parent;
        if (parent.type === "MemberExpression" && parent.property === node && !parent.computed) return;
        if ((parent.type === "Property" || parent.type === "MethodDefinition"
          || parent.type === "PropertyDefinition") && parent.key === node && !parent.computed) return;
        if (parent.type === "VariableDeclarator" && parent.id === node) return;
        if (parent.type.startsWith("TS") && parent.type !== "TSNonNullExpression" && parent.type !== "TSAsExpression") return;
        if (parent.type.startsWith("Import") || parent.type.startsWith("Export")) return;
        if (shadowed(sourceCode, node)) return;
        inspect(node);
      },
      MemberExpression(node) {
        if (node.computed || node.property.type !== "Identifier" || node.property.name !== "localStorage") return;
        if (node.object.type !== "Identifier" || !GLOBAL_OBJECTS.has(node.object.name)) return;
        inspect(node);
      },
    };
  },
};
