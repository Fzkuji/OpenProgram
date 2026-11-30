/**
 * What React 19 relies on that linkedom leaves out, patched once on linkedom's
 * shared classes so every parseHTML() window has it:
 *
 * - React 19 seeds a <textarea> through `defaultValue`; in a browser that is
 *   the element's text, the value it shows until edited.
 * - React 19 writes boolean attributes under their prop name
 *   (`setAttribute("readOnly", "")`); an HTML document lowercases attribute
 *   names, linkedom does not.
 * - `select()` on inputs and textareas is a no-op without a selection model.
 *
 *   import "../_support/linkedom-react19.mjs";   // before rendering
 */
import { HTMLElement, HTMLInputElement, HTMLTextAreaElement } from "linkedom";

const textarea = HTMLTextAreaElement.prototype;
if (!Object.getOwnPropertyDescriptor(textarea, "defaultValue")) {
  Object.defineProperty(textarea, "defaultValue", {
    configurable: true,
    get() { return this.textContent; },
    set(value) { this.textContent = value; },
  });
}

for (const proto of [HTMLInputElement.prototype, textarea]) {
  proto.select ??= function select() {};
}

const html = HTMLElement.prototype;
if (!html.__lowercasesAttributes) {
  // linkedom keeps parsed names as written (`onMouseOver`), so a name that is
  // already there is used as is; otherwise it is the lowercase one.
  const has = html.hasAttribute;
  const named = (element, name) =>
    typeof name !== "string" || has.call(element, name) ? name : name.toLowerCase();
  for (const method of ["setAttribute", "getAttribute", "hasAttribute", "removeAttribute", "toggleAttribute"]) {
    const original = html[method];
    if (typeof original !== "function") continue;
    html[method] = function lowercased(name, ...rest) {
      return original.call(this, named(this, name), ...rest);
    };
  }
  Object.defineProperty(html, "__lowercasesAttributes", { value: true });
}
