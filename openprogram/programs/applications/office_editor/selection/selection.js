/** Tells OpenProgram what is selected in the ONLYOFFICE editor. A system plugin without a window: the editor starts it
 *  with every document, and it reads only when it is asked ("onlyoffice-browser-plugin/v1", src/office-host.ts of the
 *  pinned onlyoffice-browser).
 *
 *  The frame has the origin of the editor, so it calls the functions the editor publishes for plugins and macros
 *  (AscBuilder.*.Api, pluginMethod_*) directly. Each is asked for by name: one that a version lacks leaves its field out,
 *  and the place is then offered instead of taken (openprogram/programs/tools/files/_office_lookup.py). */
(() => {
  "use strict";
  const PROTOCOL = "onlyoffice-browser-plugin/v1";
  const GUID = "asc.{7C1D0E52-3B6A-4E0B-9C55-2D5D1F6B8A31}";
  /** So many paragraphs with words are told on each side of the selection. */
  const AROUND = 3;
  /** One more than are looked up, so that a longer selection is known as one. */
  const MOST_PARAGRAPHS = 2001;
  const SEPARATORS = { Numbering: false, Math: false, ParaSeparator: "\n", NewLineSeparator: " ", TableCellSeparator: "\n", TableRowSeparator: "\n", TabSymbol: " " };

  const editor = window.parent;
  const instance = `${Date.now()}-${Math.random().toString(36).slice(2)}`;

  /** The page that holds the editor's frame: the outermost one of this origin. */
  function hostWindow() {
    let found = editor;
    try {
      while (found.parent !== found && found.parent.location.origin === window.location.origin) found = found.parent;
    } catch { /* The next one is OpenProgram's page, of another origin. */ }
    return found;
  }
  const host = hostWindow();

  /** Whether the user did anything in the document: before that its cursor points at nothing the user means. */
  let touched = false;
  for (const type of ["pointerdown", "keydown"]) editor.document.addEventListener(type, (event) => { if (event.isTrusted) touched = true; }, true);

  function call(object, name, ...given) {
    try { return typeof object?.[name] === "function" ? object[name](...given) : undefined; } catch { return undefined; }
  }
  const native = () => editor.Asc?.editor ?? editor.editor;
  const text = (value) => typeof value === "string" ? value : "";
  const list = (value) => Array.isArray(value) ? value : [];
  const said = (paragraph) => text(call(paragraph, "GetText", { Numbering: false, Math: false }));
  const selectedText = () => text(call(native(), "pluginMethod_GetSelectedText", SEPARATORS));

  /** The nearest paragraphs with words, from `at` in steps of `step`. */
  function around(all, at, step) {
    const found = [];
    for (let index = at + step; index >= 0 && index < all.length && found.length < AROUND; index += step) {
      const words = said(all[index]);
      if (words.trim()) found.push(words);
    }
    return found;
  }

  function word() {
    const content = call(editor.AscBuilder?.Word?.Api, "GetDocument");
    const range = call(content, "GetRangeBySelect");
    const chosen = range ? list(call(range, "GetAllParagraphs")) : touched ? [call(content, "GetCurrentParagraph")].filter(Boolean) : [];
    const answer = { kind: text(call(native(), "pluginMethod_GetSelectionType")), text: range ? selectedText() : "", paragraphs: chosen.slice(0, MOST_PARAGRAPHS).map(said) };
    if (!chosen.length) return answer;
    const all = list(call(content, "GetAllParagraphs"));
    const id = (paragraph) => call(paragraph, "GetInternalId");
    const [first, last] = [id(chosen[0]), id(chosen[chosen.length - 1])];
    const [from, to] = [all.findIndex((one) => id(one) === first), all.findIndex((one) => id(one) === last)];
    // A paragraph of a page header or a note is not in the list, so nothing is known about what stands around it.
    if (first !== undefined && from >= 0 && to >= from) Object.assign(answer, { before: around(all, from, -1), after: around(all, to, 1) });
    return answer;
  }

  /** The ranges of the selected cells: `B2:D5`, or several. The address of the selection itself names only one of them. */
  function addresses(selection) {
    const areas = call(selection, "GetAreas");
    return Array.from({ length: Number(call(areas, "GetCount")) || 0 },
      (_, index) => text(call(call(areas, "GetItem", index + 1), "GetAddress", false, false, "xlA1", false)));
  }

  function cell() {
    const api = editor.AscBuilder?.Cell?.Api;
    const sheet = call(api, "GetActiveSheet");
    const areas = addresses(call(api, "GetSelection"));
    const first = call(call(sheet, "GetRange", areas[0]?.split(":")[0] ?? ""), "GetText");
    return { kind: text(call(native(), "pluginMethod_GetSelectionType")), sheet: text(call(sheet, "GetName")), areas, ...(typeof first === "string" ? { first } : {}) };
  }

  function slide() {
    const api = editor.AscBuilder?.Slide?.Api;
    const selection = call(api, "GetSelection");
    const kind = text(call(selection, "GetType"));
    const current = call(call(api, "GetPresentation"), "GetCurSlideIndex");
    const chosen = kind === "slides" ? list(call(selection, "GetSlides")).map((one) => call(one, "GetSlideIndex")) : [];
    const answer = { kind, slides: (chosen.length ? chosen : [current]).filter((index) => Number.isInteger(index) && index >= 0).map((index) => index + 1), text: kind === "slides" ? "" : selectedText() };
    if (kind === "shapes" && !answer.text.trim()) answer.text = text(call(native(), "pluginMethod_GetSelectedContent", { type: "text" }));
    if (kind !== "text") return answer;
    // Only for a text that is being edited: GetContent gives a shape without a text an empty one.
    const content = call(list(call(selection, "GetShapes"))[0], "GetContent");
    const paragraph = call(content, "GetCurrentParagraph");
    if (paragraph) Object.assign(answer, { paragraph: said(paragraph), within: list(call(content, "GetAllParagraphs")).slice(0, MOST_PARAGRAPHS).map(said) });
    return answer;
  }

  // A spreadsheet undo can return to the original file after an edited copy
  // was already saved. The same index can also hold a new edit after undo.
  const points = new WeakMap();
  let serial = 0;
  function sheetPoint(commit) {
    const api = native();
    if (commit && api.asc_getCellEditMode() && api.asc_closeCellEditor(false) !== true) return { busy: true };
    const history = editor.AscCommon.History;
    if (history.Index === -1) return { point: "start" };
    const current = history.Points[history.Index];
    if (!points.has(current)) points.set(current, ++serial);
    return { point: instance + ":" + points.get(current) };
  }

  async function read({ editor: kind, editable, checkpoint }) {
    if (kind === "cell" && checkpoint) return sheetPoint(editable);
    if (kind === "cell" && editable) {
      // What is typed in a cell becomes part of the document only when its field is closed; false: the program refuses it.
      if (call(native(), "asc_closeCellEditor", false) === false) return { touched, busy: true };
      // The notice that the document has a change goes out before this answer.
      await new Promise((resolve) => setTimeout(resolve, 60));
    }
    const found = { word, cell, slide }[kind]?.() ?? {};
    return { touched: touched || Boolean(text(found.text).trim()), ...found };
  }

  const post = (message) => host.postMessage({ protocol: PROTOCOL, pluginGuid: GUID, pluginInstanceId: instance, ...message }, window.location.origin);
  window.addEventListener("message", (event) => {
    const asked = event.data;
    if (event.source !== host || event.origin !== window.location.origin || asked?.protocol !== PROTOCOL || asked.type !== "INVOKE" || asked.pluginInstanceId !== instance) return;
    read(asked.payload ?? {}).then((result) => post({ type: "RESULT", requestId: asked.requestId, ok: true, result }),
      (failure) => post({ type: "RESULT", requestId: asked.requestId, ok: false, error: String(failure?.message ?? failure) }));
  });
  post({ type: "READY", editorType: "" });
})();
