// Runs in every web tab, in its own isolated world, and does nothing until
// the shell says that a demonstration is recorded in the App's browser
// (webtab-recorder.js). Then it reports what the person does on the page:
// which control was pressed, what a field was set to, which key submitted it.
//
// A control is reported by its role and accessible name, the way the agent
// finds it again (get_by_role), never by its position. What is typed into a
// password field, a one-time code or a card number never leaves the page.
// Only the person's own input counts (event.isTrusted), not the page's.
"use strict";
const { ipcRenderer } = require("electron");

function createPageRecorder(win, send) {
  const doc = win.document;
  const TEXT_TYPES = new Set(["", "text", "search", "email", "url", "tel", "number", "password", "date", "time",
    "datetime-local", "month", "week", "color", "range"]);
  const SECRET_AUTOFILL = /(^|\s)(current-password|new-password|one-time-code|cc-number|cc-csc|cc-exp\S*)(\s|$)/i;
  // The same words as in workflow_recording/page_events.py.
  const SECRET_NAME = new RegExp("pass(word|code|phrase)|secret|\\bpin\\b|one.?time|\\botp\\b|verification code|security code|"
    + "\\bcv[cv]\\b|card number|api.?key|access.?token|passwor[dt]|kennwort|mot de passe|contrase[nñ]a|\\bsenha\\b|парол|"
    + "パスワード|暗証|認証コード|비밀번호|인증번호|密码|密碼|口令|验证码|驗證碼|安全码|安全碼|卡号|卡號|密钥|密鑰", "i");
  const FROM_CONTENT = new Set(["button", "link", "menuitem", "menuitemcheckbox", "menuitemradio", "option", "tab",
    "checkbox", "radio", "switch", "treeitem", "heading", "cell", "gridcell", "columnheader", "rowheader", "row", "tooltip"]);
  const PRESSED = "a[href],button,summary,input,select,textarea,label,[contenteditable],[role=button],[role=link],"
    + "[role=menuitem],[role=menuitemcheckbox],[role=menuitemradio],[role=option],[role=tab],[role=checkbox],[role=radio],"
    + "[role=switch],[role=treeitem],[role=combobox],[role=gridcell],[role=slider],[role=spinbutton],[role=textbox]";
  const INPUT_ROLES = { button: "button", submit: "button", reset: "button", image: "button", file: "button",
    checkbox: "checkbox", radio: "radio", range: "slider", number: "spinbutton", search: "searchbox" };
  // The selectors a role's elements have, to count the ones that share a name.
  const ALIKE = { button: "button,input", link: "a[href]", checkbox: "input", radio: "input", textbox: "input,textarea",
    searchbox: "input", combobox: "select,input", listbox: "select", slider: "input", spinbutton: "input" };

  // Fields that were a password field at some time: "show password" turns one into text.
  const secrets = new Set();
  // Pages inside the page that were worked in: what they hold cannot be seen from here, a card number among it.
  const embedded = new Set();
  let edited = null;          // the text field being typed into
  let last = null;            // { field, value } of the last report of a field
  let clicked = null;         // the last click, still open to become a double click
  let on = false;

  const line = (text, limit = 200) => String(text ?? "").replace(/\s+/g, " ").trim().slice(0, limit);
  const attribute = (el, name) => line(el.getAttribute?.(name));
  const isInput = (el) => el?.tagName === "INPUT";
  const editable = (el) => {
    const root = el?.closest?.("[contenteditable]");
    return root && root.getAttribute("contenteditable") !== "false" ? root : null;
  };
  const textField = (el) => (el?.tagName === "TEXTAREA" || (isInput(el) && TEXT_TYPES.has((el.getAttribute("type") || "").toLowerCase()))
    ? el : editable(el));

  function hidden(el) {
    if (el.getAttribute?.("aria-hidden") === "true") return true;
    const style = win.getComputedStyle(el);
    return style.display === "none" || style.visibility === "hidden";
  }

  function pseudo(el, which) {
    let content = "";
    try { content = win.getComputedStyle(el, which)?.content ?? ""; } catch { return ""; }
    const match = /^"((?:[^"\\]|\\.)*)"/.exec(content);
    return match ? match[1] : "";
  }

  /** The text an element names itself by: its visible content, with what images and labelled parts are called. */
  function contentOf(el, depth = 0) {
    if (depth > 12) return "";
    let text = pseudo(el, "::before");
    for (const child of (el.shadowRoot ?? el).childNodes) {
      if (child.nodeType === 3) text += child.nodeValue;
      else if (child.nodeType === 1 && !hidden(child) && !/^(SCRIPT|STYLE|NOSCRIPT|TEMPLATE)$/.test(child.tagName)) {
        const own = attribute(child, "aria-label") || (child.tagName === "IMG" ? attribute(child, "alt") : "")
          || (child.tagName === "svg" ? line(child.querySelector("title")?.textContent) : "") || contentOf(child, depth + 1);
        text += win.getComputedStyle(child).display === "inline" ? own : ` ${own} `;
      }
      if (text.length > 1000) break;
    }
    return text + pseudo(el, "::after");
  }

  /** The role get_by_role finds the element by. A <summary> and a bare contenteditable have none there. */
  function roleOf(el) {
    const said = attribute(el, "role").split(" ")[0];
    if (said && said !== "none" && said !== "presentation") return said;
    const tag = el.tagName;
    if (tag === "A") return el.hasAttribute("href") ? "link" : "";
    if (tag === "BUTTON") return "button";
    if (tag === "SELECT") return el.multiple || el.size > 1 ? "listbox" : "combobox";
    if (tag === "TEXTAREA") return "textbox";
    if (isInput(el)) {
      const type = (el.getAttribute("type") || "text").toLowerCase();
      if (["", "text", "search", "email", "tel", "url"].includes(type) && el.hasAttribute("list")) return "combobox";
      return INPUT_ROLES[type] ?? (type === "password" ? "" : "textbox");
    }
    return "";
  }

  function nameOf(el, role) {
    const by = attribute(el, "aria-labelledby");
    if (by) {
      const root = el.getRootNode();
      const text = line(by.split(" ").map((id) => {
        const label = root.getElementById?.(id);
        return label ? attribute(label, "aria-label") || contentOf(label) : "";
      }).join(" "));
      if (text) return text;
    }
    const said = attribute(el, "aria-label");
    if (said) return said;
    if (isInput(el) && ["button", "submit", "reset"].includes(el.type)) {
      return line(el.value) || { submit: "Submit", reset: "Reset" }[el.type] || attribute(el, "title");
    }
    const labels = el.labels ? line(Array.from(el.labels, (label) => attribute(label, "aria-label") || contentOf(label)).join(" ")) : "";
    if (labels) return labels;
    if (isInput(el) && el.type === "image") return attribute(el, "alt") || attribute(el, "title") || "Submit";
    if (FROM_CONTENT.has(role)) {
      const text = line(contentOf(el));
      if (text) return text;
    }
    return attribute(el, "title") || attribute(el, "placeholder") || attribute(el, "aria-placeholder");
  }

  /** What an element is in, by name: a dialog, a table row, a form, a part of the page. */
  function placeOf(el) {
    const names = { DIALOG: "dialog", TR: "row", LI: "list item", FORM: "form", NAV: "navigation", FIELDSET: "group" };
    for (let at = el.parentElement, up = 0; at && up < 25; at = at.parentElement, up += 1) {
      const role = attribute(at, "role");
      const kind = names[at.tagName] ?? (["dialog", "alertdialog", "row", "listitem", "form", "navigation", "region", "menu"].includes(role)
        ? role : at.tagName === "SECTION" || at.tagName === "ARTICLE" || at.tagName === "ASIDE" ? "section" : "");
      if (!kind) continue;
      const own = nameOf(at, "") || line((at.querySelector("legend,h1,h2,h3,h4,[role=heading]") ?? {}).textContent, 80);
      const name = own || (kind === "row" || kind === "list item" || kind === "listitem" ? line(contentOf(at), 80) : "");
      if (name) return `${kind} "${name}"`;
    }
    return "";
  }

  function described(el) {
    const role = roleOf(el);
    const name = nameOf(el, role);
    const kind = isInput(el) && el.type === "password" ? "password field" : editable(el) === el ? "text field" : "text";
    const found = { role: role || kind, name: name || line(contentOf(el), 80), place: placeOf(el) };
    // A name that was cut is not the one it is found by.
    if (!role || !name || name.length >= 200) return found;
    found.named = true;
    let alike = 0;
    const others = el.getRootNode().querySelectorAll?.(`${ALIKE[role] ? `${ALIKE[role]},` : ""}[role=${win.CSS?.escape?.(role) ?? role}]`) ?? [];
    for (let index = 0; index < Math.min(others.length, 2000); index += 1) {
      const other = others[index];
      if (other === el || (roleOf(other) === role && nameOf(other, role) === name && !hidden(other))) alike += 1;
    }
    if (alike > 1) found.alike = alike;
    return found;
  }

  function secret(field) {
    if (!secrets.has(field) && (field.type === "password" || SECRET_AUTOFILL.test(field.getAttribute("autocomplete") || "")
      // One box for each digit of a code, and a text field that the page draws as dots.
      || (isInput(field) && field.maxLength === 1 && field.getRootNode().querySelectorAll("input[maxlength='1']").length >= 4)
      || !["", "none", undefined].includes(win.getComputedStyle(field).webkitTextSecurity)
      || SECRET_NAME.test(nameOf(field, roleOf(field))) || SECRET_NAME.test(`${field.id || ""} ${field.getAttribute("name") || ""}`))) {
      secrets.add(field);
    }
    return secrets.has(field);
  }

  /** Know the password fields of the page and of `el`'s own part of it before a click can turn one into text. */
  function notePasswords(el) {
    for (const root of new Set([doc, el?.getRootNode?.() ?? doc])) {
      root.querySelectorAll?.("input[type=password i]").forEach((field) => secrets.add(field));
    }
    for (const field of secrets) if (!field.isConnected) secrets.delete(field);
  }

  /** Whether a secret can be read on the page now, or may be: then no picture is taken of it. */
  function secretShown() {
    for (const frame of embedded) {
      if (!frame.isConnected) embedded.delete(frame);
      else if (!hidden(frame)) return true;
    }
    const readable = (field) => field.isConnected && field.value && field.type !== "password";
    return Array.from(secrets).some(readable)
      || Array.from(doc.querySelectorAll("input")).some((field) => readable(field) && TEXT_TYPES.has(field.type) && secret(field));
  }

  const report = (event) => { if (on) send(event); };

  function settleClick() {
    if (!clicked) return;
    win.clearTimeout(clicked.timer);
    const { event } = clicked;
    clicked = null;
    // The click itself can have made a password readable.
    report(secretShown() ? { ...event, hide: true } : event);
  }

  /** Report the field that was typed into. `again` is false where the page only says once more what it holds. */
  function settleField(again = true) {
    const field = edited;
    edited = null;
    if (!field) return;
    if (secret(field)) {
      if (!again && last?.field === field && last.value === null) return;
      last = { field, value: null };
      report({ type: "fill", element: described(field), secure: true });
      return;
    }
    const value = String(field.value ?? field.innerText ?? field.textContent ?? "").replace(/\n$/, "").slice(0, 2000);
    if (!again && last?.field === field && last.value === value) return;
    last = { field, value };
    report({ type: "fill", element: described(field), value });
  }

  /** Everything still open is reported: before the next step, and when the page or the recording ends. */
  function settle() {
    settleClick();
    settleField();
  }

  const target = (event) => event.composedPath?.()[0] ?? event.target;

  function onInput(event) {
    if (!event.isTrusted) return;
    const field = textField(target(event));
    if (!field) return;
    if (field.type === "password") secrets.add(field);
    if (edited !== field) settle();
    edited = field;
  }

  function onChange(event) {
    if (!event.isTrusted) return;
    const el = target(event);
    if (el?.tagName === "SELECT") {
      settle();
      report({ type: "fill", element: described(el), value: Array.from(el.selectedOptions, (option) => line(option.label || option.textContent)) });
    } else if (isInput(el) && (el.type === "checkbox" || el.type === "radio")) {
      settle();
      report({ type: "fill", element: described(el), value: el.checked });
    } else if (isInput(el) && el.type === "file") {
      settle();
      report({ type: "file", element: described(el), files: Array.from(el.files ?? [], (file) => file.name) });
    } else if (textField(el)) {
      // The change of what was typed; Enter and a click have reported it already.
      const typed = edited === textField(el);
      if (!typed) settle();
      edited = textField(el);
      settleField(typed);
    }
  }

  function onClick(event) {
    if (!event.isTrusted) return;
    const at = target(event);
    const from = at?.nodeType === 1 ? at : at?.parentElement;
    if (!from) return;
    notePasswords(from);
    const pressed = from.closest?.(PRESSED) ?? from.getRootNode()?.host?.closest?.(PRESSED);
    // Going into a field is no step of its own, and a box or a list reports what it was set to.
    const field = pressed && (pressed.tagName === "LABEL" ? pressed.control : pressed);
    if (event.type === "click" && field && (textField(field) || field.tagName === "SELECT"
      || (isInput(field) && ["checkbox", "radio", "file"].includes(field.type)))) return;
    const right = event.type === "contextmenu";
    if (!right && clicked && clicked.pressed === (pressed ?? from) && event.detail > 1) {
      clicked.event.count = Math.min(event.detail, 3);
      return;
    }
    settle();
    const what = { type: "click", element: described(pressed ?? from), ...(right ? { button: "right" } : {}) };
    // Held for a moment: a second click on the same control makes it a double click.
    clicked = { event: what, pressed: pressed ?? from, timer: win.setTimeout(settleClick, 350) };
  }

  function onKey(event) {
    if (!event.isTrusted || event.isComposing || event.repeat || ["Shift", "Control", "Alt", "Meta"].includes(event.key)) return;
    const el = target(event);
    const field = textField(el);
    const chord = (event.ctrlKey || event.metaKey || event.altKey) && !event.getModifierState?.("AltGraph");
    // Editing keys belong to what the field ends up holding.
    if (chord && (event.altKey && field || /^[acvxzy]$/i.test(event.key) || /^(Arrow|Back|Del|Home|End)/.test(event.key))) return;
    if (!chord && event.key !== "Enter" && event.key !== "Escape") return;
    const keys = [event.ctrlKey && "ctrl", event.metaKey && "cmd", event.altKey && "alt", event.shiftKey && "shift",
      event.key.length === 1 ? event.key.toLowerCase() : event.key].filter(Boolean).join("+");
    const press = () => report({ type: "key", keys, ...(field || (el && el !== doc.body) ? { element: described(field ?? el) } : {}) });
    const lines = field && (field.tagName === "TEXTAREA" || !isInput(field));
    if (event.key === "Enter" && !chord && lines) {
      if (event.shiftKey) return;
      // In a field of several lines Enter is a new line, or it sends: then the field is empty right after.
      const before = field.value ?? field.innerText ?? field.textContent ?? "";
      if (!line(before)) return;
      const element = described(field);
      const kept = secret(field) ? null : String(before).replace(/\n$/, "").slice(0, 2000);
      win.setTimeout(() => {
        if (line(field.value ?? field.innerText ?? field.textContent)) return;
        edited = null;
        last = null;
        settleClick();
        report({ type: "fill", element, ...(kept === null ? { secure: true } : { value: kept }) });
        report({ type: "key", keys, element });
      }, 120);
      return;
    }
    // Enter on a button or a link is the click it makes, which is reported as one.
    if (event.key === "Enter" && !field && el?.closest?.("a[href],button,summary,[role=button],[role=link]")) return;
    settle();
    press();
  }

  /** The keyboard went into a page inside the page, whose own steps are not seen from here. */
  function onBlur() {
    settle();
    win.setTimeout(() => {
      const frame = doc.activeElement;
      if (!on || frame?.tagName !== "IFRAME" || last?.field === frame) return;
      last = { field: frame, value: "" };
      embedded.add(frame);
      report({ type: "embedded", url: frame.src || "", element: { role: "frame", name: attribute(frame, "title") || attribute(frame, "name") } });
    }, 0);
  }

  const LISTENERS = [["input", onInput], ["change", onChange], ["click", onClick], ["contextmenu", onClick], ["keydown", onKey]];

  function set(active) {
    if (active === on) return;
    if (!active) settle();
    on = active;
    const change = active ? "addEventListener" : "removeEventListener";
    for (const [type, listener] of LISTENERS) win[change](type, listener, true);
    win[change]("blur", onBlur);
    win[change]("pagehide", settle);
  }

  return { set, settle };
}

let recorder = null;
ipcRenderer.on("webtab:record", (_event, state) => {
  if (state === "on") {
    recorder ??= createPageRecorder(window, (event) => ipcRenderer.send("webtab:recorded", event));
    recorder.set(true);
  } else if (state === "settle") {
    recorder?.settle();
    ipcRenderer.send("webtab:recorded", { type: "settled" });
  } else {
    recorder?.set(false);
  }
});
