/** Tells OpenProgram what is selected in the ONLYOFFICE editor and executes
 *  strictly allowlisted, JSON-parameterized AscBuilder live commands inside
 *  native ONLYOFFICE undo transactions.
 *
 *  A system plugin without a window: the editor starts it with every document,
 *  and it acts only when asked ("onlyoffice-browser-plugin/v1", src/office-host.ts
 *  of the pinned onlyoffice-browser).
 *
 *  Security invariant: this plugin NEVER calls eval(), new Function(), or
 *  executes arbitrary code strings. Every live command is dispatched through
 *  an explicit per-editor allowlist with strict argument validation. */
(() => {
  "use strict";
  const PROTOCOL = "onlyoffice-browser-plugin/v1";
  const GUID = "asc.{7C1D0E52-3B6A-4E0B-9C55-2D5D1F6B8A31}";
  /** So many paragraphs with words are told on each side of the selection. */
  const AROUND = 3;
  /** One more than are looked up, so that a longer selection is known as one. */
  const MOST_PARAGRAPHS = 2001;
  const SEPARATORS = { Numbering: false, Math: false, ParaSeparator: "\n", NewLineSeparator: " ", TableCellSeparator: "\n", TableRowSeparator: "\n", TabSymbol: " " };

  const MAX_TEXT = 100000;
  const MAX_SHORT_TEXT = 4096;
  const MAX_CELL_TEXT = 32767;
  const MAX_AUTHOR = 128;
  const MAX_GRID_ROWS = 500;
  const MAX_GRID_COLS = 100;
  const MAX_GRID_CELLS = 10000;
  const MAX_SNAPSHOT_PARAGRAPHS = 500;
  const EMU_PER_INCH = 914400;
  const A1_CELL_RE = /^[A-Za-z]{1,3}[1-9]\d{0,6}$/;
  const A1_RANGE_RE = /^[A-Za-z]{1,3}[1-9]\d{0,6}(?::[A-Za-z]{1,3}[1-9]\d{0,6})?$/;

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
  const hasOwn = (object, key) => Boolean(object && Object.prototype.hasOwnProperty.call(object, key));
  const native = () => editor.Asc?.editor ?? editor.editor;
  const text = (value) => typeof value === "string" ? value : "";
  const list = (value) => Array.isArray(value) ? value : [];
  const said = (paragraph) => text(call(paragraph, "GetText", { Numbering: false, Math: false }));
  const selectedText = () => text(call(native(), "pluginMethod_GetSelectedText", SEPARATORS));

  function failCommand(reason, message) {
    return { applied: false, reason, error: message };
  }

  function requireString(value, field, { maxLen = MAX_TEXT, allowEmpty = false } = {}) {
    if (typeof value !== "string") throw new Error(`${field} must be a string.`);
    if (!allowEmpty && value.length === 0) throw new Error(`${field} must be a non-empty string.`);
    if (value.length > maxLen) throw new Error(`${field} exceeds the maximum length (${maxLen}).`);
    return value;
  }

  function optionalString(value, field, { maxLen = MAX_SHORT_TEXT, allowEmpty = false } = {}) {
    if (value === undefined || value === null) return undefined;
    return requireString(value, field, { maxLen, allowEmpty });
  }

  function optionalBoolean(value, field) {
    if (value === undefined || value === null) return undefined;
    if (typeof value !== "boolean") throw new Error(`${field} must be a boolean.`);
    return value;
  }

  function optionalNumber(value, field, { min = -1000, max = 1000, integer = false } = {}) {
    if (value === undefined || value === null) return undefined;
    if (typeof value !== "number" || !Number.isFinite(value)) throw new Error(`${field} must be a finite number.`);
    if (integer && !Number.isInteger(value)) throw new Error(`${field} must be an integer.`);
    if (value < min || value > max) throw new Error(`${field} must be between ${min} and ${max}.`);
    return value;
  }

  function requireA1Cell(value, field) {
    const clean = requireString(value, field, { maxLen: 32 }).trim().toUpperCase();
    if (!A1_CELL_RE.test(clean)) throw new Error(`${field} must be a valid A1 cell reference.`);
    return clean;
  }

  function requireA1Range(value, field) {
    const clean = requireString(value, field, { maxLen: 64 }).trim().toUpperCase();
    if (!A1_RANGE_RE.test(clean)) throw new Error(`${field} must be a valid A1 range reference.`);
    return clean;
  }

  function requireGridValues(value) {
    if (!Array.isArray(value) || value.length === 0) throw new Error("values must be a non-empty 2D array.");
    if (value.length > MAX_GRID_ROWS) throw new Error(`values exceeds maximum row count (${MAX_GRID_ROWS}).`);
    let cols = 0;
    let total = 0;
    const rows = [];
    for (let r = 0; r < value.length; r++) {
      const row = value[r];
      if (!Array.isArray(row) || row.length === 0) throw new Error(`values[${r}] must be a non-empty array.`);
      if (row.length > MAX_GRID_COLS) throw new Error(`values[${r}] exceeds maximum column count (${MAX_GRID_COLS}).`);
      if (cols === 0) cols = row.length;
      else if (row.length !== cols) throw new Error("values must be a rectangular 2D array.");
      total += row.length;
      if (total > MAX_GRID_CELLS) throw new Error(`values exceeds maximum cell count (${MAX_GRID_CELLS}).`);
      const normalizedRow = [];
      for (let c = 0; c < row.length; c++) {
        const cellValue = row[c];
        if (cellValue === null) {
          normalizedRow.push("");
        } else if (typeof cellValue === "string") {
          if (cellValue.length > MAX_CELL_TEXT) throw new Error(`values[${r}][${c}] exceeds maximum cell text length.`);
          normalizedRow.push(cellValue);
        } else if (typeof cellValue === "number") {
          if (!Number.isFinite(cellValue)) throw new Error(`values[${r}][${c}] must be a finite number.`);
          normalizedRow.push(cellValue);
        } else if (typeof cellValue === "boolean") {
          normalizedRow.push(cellValue);
        } else {
          throw new Error(`values[${r}][${c}] must be a string, number, boolean, or null.`);
        }
      }
      rows.push(normalizedRow);
    }
    return { rows, rowCount: rows.length, colCount: cols };
  }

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

  /** Run a mutating AscBuilder callback inside ONLYOFFICE's native builder
   *  transaction (StartAction/FinalizeAction/asc_endPaste + recalculation),
   *  creating one atomic Undo point and dirtying the open editor. */
  function runInTransaction(mutator, postCommit) {
    const api = native();
    if (call(api, "isLongAction") === true) {
      return Promise.resolve(failCommand("busy", "The editor is busy with another operation."));
    }
    const hasBracket = typeof api?.canRunBuilderScript === "function"
      && typeof api?._beforeEvalCommand === "function"
      && typeof api?.onEndBuilderScript === "function";
    if (!hasBracket) {
      return Promise.resolve().then(() => {
        const result = mutator();
        return typeof postCommit === "function" ? postCommit(result) : result;
      });
    }
    if (!api.canRunBuilderScript()) {
      return Promise.resolve(failCommand("busy", "The editor cannot accept a command right now."));
    }
    let output;
    let failure = null;
    let beforeCalled = false;
    try {
      api._beforeEvalCommand();
      beforeCalled = true;
      output = mutator();
    } catch (err) {
      failure = err;
    }
    return new Promise((resolve, reject) => {
      let settled = false;
      const done = () => {
        if (settled) return;
        settled = true;
        if (failure) {
          reject(failure);
          return;
        }
        try {
          resolve(typeof postCommit === "function" ? postCommit(output) : output);
        } catch (postErr) {
          reject(postErr);
        }
      };
      const finishScript = () => {
        try {
          api.evalCommand = false;
          api.onEndBuilderScript(() => done());
        } catch (endErr) {
          if (!failure) failure = endErr;
          done();
        }
      };
      try {
        if (beforeCalled && typeof api._afterEvalCommand === "function") {
          api._afterEvalCommand(finishScript);
        } else {
          finishScript();
        }
      } catch (afterErr) {
        if (!failure) failure = afterErr;
        finishScript();
      }
    });
  }

  function resolveSheet(api, sheetName) {
    if (sheetName !== undefined) {
      const named = call(api, "GetSheet", sheetName);
      if (!named) return null;
      return named;
    }
    return call(api, "GetActiveSheet") ?? null;
  }

  function makeWordParagraph(api, contentText, { bold, italic } = {}) {
    const paragraph = api.CreateParagraph();
    if (!paragraph) throw new Error("Failed to create paragraph.");
    paragraph.AddText(contentText);
    if (bold === true) call(paragraph, "SetBold", true);
    else if (bold === false) call(paragraph, "SetBold", false);
    if (italic === true) call(paragraph, "SetItalic", true);
    else if (italic === false) call(paragraph, "SetItalic", false);
    return paragraph;
  }

  function appendWordParagraph(doc, paragraph) {
    if (typeof doc.Push === "function") {
      doc.Push(paragraph);
      return;
    }
    const all = list(call(doc, "GetAllParagraphs"));
    const last = all[all.length - 1];
    if (last && typeof last.InsertParagraph === "function") {
      last.InsertParagraph(paragraph, "after");
      return;
    }
    if (typeof doc.InsertContent === "function") {
      doc.InsertContent([paragraph], false);
      return;
    }
    throw new Error("The Word editor cannot append paragraphs.");
  }

  function wordDoc() {
    const api = editor.AscBuilder?.Word?.Api;
    const doc = call(api, "GetDocument");
    if (!api || !doc) throw new Error("Word editor API is unavailable.");
    return { api, doc };
  }

  function cellApi() {
    const api = editor.AscBuilder?.Cell?.Api;
    if (!api) throw new Error("Spreadsheet editor API is unavailable.");
    return api;
  }

  function slidePresentation() {
    const api = editor.AscBuilder?.Slide?.Api;
    const pres = call(api, "GetPresentation");
    if (!api || !pres) throw new Error("Presentation editor API is unavailable.");
    return { api, pres };
  }

  function slideTarget(pres, slideNumber) {
    if (slideNumber === undefined) {
      const current = call(pres, "GetCurrentSlide");
      if (current) return { slide: current, index: Number(call(pres, "GetCurSlideIndex")) || 0 };
      const first = call(pres, "GetSlideByIndex", 0);
      return first ? { slide: first, index: 0 } : null;
    }
    const index = slideNumber - 1;
    const target = call(pres, "GetSlideByIndex", index);
    return target ? { slide: target, index } : null;
  }

  function shapeText(shape) {
    const content = call(shape, "GetDocContent") ?? call(shape, "GetContent");
    if (!content) return "";
    return list(call(content, "GetAllParagraphs")).map(said).join("\n");
  }

  function createSlideTextBox(api, targetSlide, boxText, { x = 0.75, y = 1.5, width = 8.5, height = 1.5, bold } = {}) {
    const fill = call(api, "CreateNoFill");
    const stroke = call(api, "CreateStroke", 0, call(api, "CreateNoFill"));
    const shape = api.CreateShape("rect", Math.round(width * EMU_PER_INCH), Math.round(height * EMU_PER_INCH), fill, stroke);
    if (!shape) throw new Error("Failed to create text box shape.");
    call(shape, "SetPosition", Math.round(x * EMU_PER_INCH), Math.round(y * EMU_PER_INCH));
    const content = call(shape, "GetDocContent") ?? call(shape, "GetContent");
    if (!content) throw new Error("Failed to initialize text box content.");
    call(content, "RemoveAllElements");
    const lines = boxText.split("\n");
    for (let i = 0; i < lines.length; i++) {
      const paragraph = api.CreateParagraph();
      paragraph.AddText(lines[i]);
      if (bold === true) call(paragraph, "SetBold", true);
      if (typeof content.Push === "function") content.Push(paragraph);
      else if (typeof content.AddElement === "function") content.AddElement(i, paragraph);
    }
    targetSlide.AddObject(shape);
    return shape;
  }

  const WORD_OPS = {
    read_snapshot: {
      mutates: false,
      run(params) {
        const { doc } = wordDoc();
        const maxParagraphs = optionalNumber(params.max_paragraphs, "max_paragraphs", { min: 1, max: MAX_SNAPSHOT_PARAGRAPHS, integer: true }) ?? 100;
        const all = list(call(doc, "GetAllParagraphs"));
        const paragraphs = all.slice(0, maxParagraphs).map(said);
        return {
          applied: true,
          op: "read_snapshot",
          paragraph_count: all.length,
          truncated: all.length > maxParagraphs,
          paragraphs,
          track_changes: Boolean(call(doc, "IsTrackRevisions")),
          selection: word(),
        };
      },
    },
    replace_selection: {
      mutates: true,
      run(params) {
        const replacement = requireString(params.text, "text", { allowEmpty: true });
        const { api, doc } = wordDoc();
        const range = call(doc, "GetRangeBySelect");
        const beforeText = selectedText() || text(call(range, "GetText", { Numbering: false, Math: false }));
        if (!range && !beforeText) {
          return failCommand("no_selection", "No text is currently selected in the Word document.");
        }
        let replaced = false;
        if (typeof api.ReplaceTextSmart === "function") {
          const lines = replacement.split("\n");
          replaced = api.ReplaceTextSmart(lines) !== false;
        }
        if (!replaced && range) {
          if (replacement.length > 0 && typeof range.AddText === "function") range.AddText(replacement, "after");
          if (typeof range.Delete === "function") range.Delete();
          replaced = true;
        }
        if (!replaced) {
          return failCommand("unsupported_operation", "The Word editor could not replace the active selection.");
        }
        return {
          applied: true,
          op: "replace_selection",
          replaced_length: beforeText.length,
          inserted_length: replacement.length,
        };
      },
    },
    insert_text: {
      mutates: true,
      run(params) {
        const insertText = requireString(params.text, "text");
        const position = optionalString(params.position, "position", { maxLen: 16 }) ?? "cursor";
        if (position !== "cursor" && position !== "end") {
          throw new Error("position must be 'cursor' or 'end'.");
        }
        const { api, doc } = wordDoc();
        if (position === "end") {
          const all = list(call(doc, "GetAllParagraphs"));
          const last = all[all.length - 1];
          if (last && typeof last.AddText === "function") last.AddText(insertText);
          else appendWordParagraph(doc, makeWordParagraph(api, insertText));
        } else {
          const range = call(doc, "GetRangeBySelect");
          if (range && typeof range.AddText === "function") {
            range.AddText(insertText, "after");
          } else {
            const current = call(doc, "GetCurrentParagraph");
            if (current && typeof current.AddText === "function") {
              current.AddText(insertText);
            } else if (typeof doc.InsertContent === "function") {
              doc.InsertContent([makeWordParagraph(api, insertText)], true);
            } else {
              appendWordParagraph(doc, makeWordParagraph(api, insertText));
            }
          }
        }
        return {
          applied: true,
          op: "insert_text",
          position,
          inserted_length: insertText.length,
        };
      },
    },
    insert_paragraph: {
      mutates: true,
      run(params) {
        const contentText = requireString(params.text, "text", { allowEmpty: true });
        const position = optionalString(params.position, "position", { maxLen: 16 }) ?? "after";
        if (position !== "before" && position !== "after" && position !== "end") {
          throw new Error("position must be 'before', 'after', or 'end'.");
        }
        const bold = optionalBoolean(params.bold, "bold");
        const italic = optionalBoolean(params.italic, "italic");
        const { api, doc } = wordDoc();
        const paragraph = makeWordParagraph(api, contentText, { bold, italic });
        if (position === "end") {
          appendWordParagraph(doc, paragraph);
        } else {
          const current = call(doc, "GetCurrentParagraph");
          if (current && typeof current.InsertParagraph === "function") {
            current.InsertParagraph(paragraph, position);
          } else {
            appendWordParagraph(doc, paragraph);
          }
        }
        return {
          applied: true,
          op: "insert_paragraph",
          position,
          paragraph_count: list(call(doc, "GetAllParagraphs")).length,
        };
      },
    },
    search_replace: {
      mutates: true,
      run(params) {
        const search = requireString(params.search, "search", { maxLen: MAX_SHORT_TEXT });
        const replace = requireString(params.replace, "replace", { maxLen: MAX_TEXT, allowEmpty: true });
        const matchCase = optionalBoolean(params.match_case, "match_case") ?? true;
        const { doc } = wordDoc();
        const hits = list(call(doc, "Search", search, matchCase));
        if (typeof doc.SearchAndReplace !== "function") {
          throw new Error("SearchAndReplace is unavailable in this Word editor.");
        }
        doc.SearchAndReplace({ searchString: search, replaceString: replace, matchCase });
        return {
          applied: hits.length > 0,
          op: "search_replace",
          replacements: hits.length,
          match_case: matchCase,
        };
      },
    },
    add_comment: {
      mutates: true,
      run(params) {
        const commentText = requireString(params.text, "text", { maxLen: MAX_SHORT_TEXT });
        const author = optionalString(params.author, "author", { maxLen: MAX_AUTHOR }) ?? "OpenProgram";
        const match = optionalString(params.match, "match", { maxLen: MAX_SHORT_TEXT });
        const { doc } = wordDoc();
        let targetKind = "document";
        let added = null;
        if (match !== undefined) {
          const hits = list(call(doc, "Search", match, true));
          if (!hits.length) {
            return failCommand("match_not_found", `Could not find "${match}" in the document.`);
          }
          added = call(hits[0], "AddComment", commentText, author);
          targetKind = "match";
        } else {
          const range = call(doc, "GetRangeBySelect");
          if (range && typeof range.AddComment === "function") {
            added = call(range, "AddComment", commentText, author);
            targetKind = "selection";
          }
          if (!added) {
            const current = call(doc, "GetCurrentParagraph");
            if (current && typeof current.AddComment === "function") {
              added = call(current, "AddComment", commentText, author);
              targetKind = "paragraph";
            }
          }
          if (!added && typeof doc.AddComment === "function") {
            added = call(doc, "AddComment", commentText, author);
            targetKind = "document";
          }
        }
        if (!added) {
          return failCommand("comment_failed", "The Word editor could not attach the comment.");
        }
        return {
          applied: true,
          op: "add_comment",
          target: targetKind,
          author,
        };
      },
    },
    set_track_changes: {
      mutates: true,
      run(params) {
        const enabled = optionalBoolean(params.enabled, "enabled");
        if (enabled === undefined) throw new Error("enabled must be a boolean.");
        const { doc } = wordDoc();
        if (typeof doc.SetTrackRevisions !== "function") {
          throw new Error("Track revisions is unavailable in this Word editor.");
        }
        doc.SetTrackRevisions(enabled);
        const current = call(doc, "IsTrackRevisions");
        return {
          applied: true,
          op: "set_track_changes",
          enabled: typeof current === "boolean" ? current : enabled,
        };
      },
    },
  };

  const CELL_OPS = {
    read_range: {
      mutates: false,
      run(params) {
        const rangeRef = requireA1Range(params.range, "range");
        const sheetName = optionalString(params.sheet, "sheet", { maxLen: 256 });
        const api = cellApi();
        const ws = resolveSheet(api, sheetName);
        if (!ws) return failCommand("sheet_not_found", `Sheet "${sheetName}" was not found.`);
        const target = ws.GetRange(rangeRef);
        if (!target) return failCommand("invalid_range", `Range "${rangeRef}" could not be resolved.`);
        const single = !rangeRef.includes(":");
        const value = call(target, "GetValue");
        const displayText = call(target, "GetText");
        const formula = single ? call(target, "GetFormula") : undefined;
        return {
          applied: true,
          op: "read_range",
          sheet: text(call(ws, "GetName")),
          range: rangeRef,
          value: value === undefined ? null : value,
          ...(typeof displayText === "string" ? { text: displayText } : {}),
          ...(typeof formula === "string" ? { formula } : {}),
        };
      },
    },
    set_range_values: {
      mutates: true,
      run(params) {
        const rangeRef = requireA1Range(params.range, "range");
        const grid = requireGridValues(params.values);
        const sheetName = optionalString(params.sheet, "sheet", { maxLen: 256 });
        const api = cellApi();
        const ws = resolveSheet(api, sheetName);
        if (!ws) return failCommand("sheet_not_found", `Sheet "${sheetName}" was not found.`);
        const target = ws.GetRange(rangeRef);
        if (!target) return failCommand("invalid_range", `Range "${rangeRef}" could not be resolved.`);
        const written = target.SetValue(grid.rows);
        if (written === false) return failCommand("sheet_protected", "The target range is protected and cannot be edited.");
        call(api, "RecalculateAllFormulas");
        return {
          applied: true,
          op: "set_range_values",
          sheet: text(call(ws, "GetName")),
          range: rangeRef,
          rows: grid.rowCount,
          cols: grid.colCount,
        };
      },
    },
    set_formula: {
      mutates: true,
      run(params) {
        const cellRef = requireA1Cell(params.cell, "cell");
        const rawFormula = requireString(params.formula, "formula", { maxLen: MAX_SHORT_TEXT }).trim();
        const formula = rawFormula.startsWith("=") ? rawFormula : `=${rawFormula}`;
        const sheetName = optionalString(params.sheet, "sheet", { maxLen: 256 });
        const api = cellApi();
        const ws = resolveSheet(api, sheetName);
        if (!ws) return failCommand("sheet_not_found", `Sheet "${sheetName}" was not found.`);
        const target = ws.GetRange(cellRef);
        if (!target) return failCommand("invalid_range", `Cell "${cellRef}" could not be resolved.`);
        const written = target.SetValue(formula);
        if (written === false) return failCommand("sheet_protected", "The target cell is protected and cannot be edited.");
        call(api, "RecalculateAllFormulas");
        return {
          applied: true,
          op: "set_formula",
          sheet: text(call(ws, "GetName")),
          cell: cellRef,
          formula,
        };
      },
      postCommit(result, params) {
        if (!result || result.applied !== true) return result;
        const api = cellApi();
        const ws = resolveSheet(api, optionalString(params.sheet, "sheet", { maxLen: 256 }));
        const target = ws ? call(ws, "GetRange", result.cell) : null;
        if (!target) return result;
        const value = call(target, "GetValue");
        const displayText = call(target, "GetText");
        const storedFormula = call(target, "GetFormula");
        return {
          ...result,
          value: value === undefined ? null : value,
          ...(typeof displayText === "string" ? { text: displayText } : {}),
          ...(typeof storedFormula === "string" ? { stored_formula: storedFormula } : {}),
        };
      },
    },
    add_comment: {
      mutates: true,
      run(params) {
        const cellRef = requireA1Cell(params.cell, "cell");
        const commentText = requireString(params.text, "text", { maxLen: MAX_SHORT_TEXT });
        const author = optionalString(params.author, "author", { maxLen: MAX_AUTHOR }) ?? "OpenProgram";
        const sheetName = optionalString(params.sheet, "sheet", { maxLen: 256 });
        const api = cellApi();
        const ws = resolveSheet(api, sheetName);
        if (!ws) return failCommand("sheet_not_found", `Sheet "${sheetName}" was not found.`);
        const target = ws.GetRange(cellRef);
        if (!target) return failCommand("invalid_range", `Cell "${cellRef}" could not be resolved.`);
        const comment = call(target, "AddComment", commentText, author);
        if (comment === null || comment === false) {
          return failCommand("comment_failed", "The spreadsheet editor could not attach the comment.");
        }
        return {
          applied: true,
          op: "add_comment",
          sheet: text(call(ws, "GetName")),
          cell: cellRef,
          author,
        };
      },
    },
    format_range: {
      mutates: true,
      run(params) {
        const rangeRef = requireA1Range(params.range, "range");
        const bold = optionalBoolean(params.bold, "bold");
        const italic = optionalBoolean(params.italic, "italic");
        const numberFormat = optionalString(params.number_format, "number_format", { maxLen: 128 });
        if (bold === undefined && italic === undefined && numberFormat === undefined) {
          throw new Error("format_range requires at least one of bold, italic, or number_format.");
        }
        const sheetName = optionalString(params.sheet, "sheet", { maxLen: 256 });
        const api = cellApi();
        const ws = resolveSheet(api, sheetName);
        if (!ws) return failCommand("sheet_not_found", `Sheet "${sheetName}" was not found.`);
        const target = ws.GetRange(rangeRef);
        if (!target) return failCommand("invalid_range", `Range "${rangeRef}" could not be resolved.`);
        if (bold !== undefined) target.SetBold(bold);
        if (italic !== undefined) target.SetItalic(italic);
        if (numberFormat !== undefined) target.SetNumberFormat(numberFormat);
        return {
          applied: true,
          op: "format_range",
          sheet: text(call(ws, "GetName")),
          range: rangeRef,
          ...(bold !== undefined ? { bold } : {}),
          ...(italic !== undefined ? { italic } : {}),
          ...(numberFormat !== undefined ? { number_format: numberFormat } : {}),
        };
      },
    },
  };

  const SLIDE_OPS = {
    read_slides: {
      mutates: false,
      run(params) {
        const slideNumber = optionalNumber(params.slide, "slide", { min: 1, max: 1000, integer: true });
        const { pres } = slidePresentation();
        const count = Number(call(pres, "GetSlidesCount")) || 0;
        const currentIndex = Number(call(pres, "GetCurSlideIndex"));
        const slidesOut = [];
        const indices = slideNumber !== undefined
          ? [slideNumber - 1]
          : Array.from({ length: Math.min(count, 100) }, (_, idx) => idx);
        for (const index of indices) {
          const one = call(pres, "GetSlideByIndex", index);
          if (!one) continue;
          const shapes = list(call(one, "GetAllShapes")).map((shape, shapeIndex) => ({
            shape_index: shapeIndex,
            text: shapeText(shape),
          }));
          slidesOut.push({ slide: index + 1, shape_count: shapes.length, shapes });
        }
        return {
          applied: true,
          op: "read_slides",
          slide_count: count,
          current_slide: Number.isInteger(currentIndex) && currentIndex >= 0 ? currentIndex + 1 : 1,
          slides: slidesOut,
        };
      },
    },
    replace_selected_text: {
      mutates: true,
      run(params) {
        const replacement = requireString(params.text, "text", { allowEmpty: true });
        const { api } = slidePresentation();
        const selection = call(api, "GetSelection");
        const shapes = list(call(selection, "GetShapes"));
        const targetShape = shapes[0];
        if (!targetShape) {
          return failCommand("no_selection", "No text shape is currently selected in the presentation.");
        }
        const content = call(targetShape, "GetDocContent") ?? call(targetShape, "GetContent");
        if (!content) {
          return failCommand("no_text_content", "The selected shape does not support text content.");
        }
        const currentParagraph = call(content, "GetCurrentParagraph");
        if (currentParagraph && typeof currentParagraph.RemoveAllElements === "function") {
          currentParagraph.RemoveAllElements();
          currentParagraph.AddText(replacement);
        } else {
          call(content, "RemoveAllElements");
          const paragraph = api.CreateParagraph();
          paragraph.AddText(replacement);
          if (typeof content.Push === "function") content.Push(paragraph);
        }
        return {
          applied: true,
          op: "replace_selected_text",
          inserted_length: replacement.length,
        };
      },
    },
    add_slide: {
      mutates: true,
      run(params) {
        const index = optionalNumber(params.index, "index", { min: 0, max: 1000, integer: true });
        const title = optionalString(params.title, "title", { maxLen: MAX_SHORT_TEXT });
        const body = optionalString(params.body, "body", { maxLen: MAX_TEXT });
        const { api, pres } = slidePresentation();
        const existingCount = Number(call(pres, "GetSlidesCount")) || 0;
        const insertIndex = index === undefined ? existingCount : Math.min(index, existingCount);
        const created = api.CreateSlide();
        if (!created) throw new Error("Failed to create slide.");
        pres.AddSlide(created, insertIndex);
        if (title !== undefined) {
          createSlideTextBox(api, created, title, { x: 0.6, y: 0.5, width: 8.8, height: 1.0, bold: true });
        }
        if (body !== undefined) {
          createSlideTextBox(api, created, body, { x: 0.6, y: title !== undefined ? 1.7 : 0.8, width: 8.8, height: 4.5 });
        }
        return {
          applied: true,
          op: "add_slide",
          slide_number: insertIndex + 1,
          slide_count: Number(call(pres, "GetSlidesCount")) || (existingCount + 1),
        };
      },
    },
    add_text_box: {
      mutates: true,
      run(params) {
        const boxText = requireString(params.text, "text");
        const slideNumber = optionalNumber(params.slide, "slide", { min: 1, max: 1000, integer: true });
        const x = optionalNumber(params.x, "x", { min: 0, max: 20 }) ?? 0.75;
        const y = optionalNumber(params.y, "y", { min: 0, max: 15 }) ?? 1.5;
        const width = optionalNumber(params.width, "width", { min: 0.5, max: 20 }) ?? 8.5;
        const height = optionalNumber(params.height, "height", { min: 0.3, max: 15 }) ?? 1.5;
        const { api, pres } = slidePresentation();
        const resolved = slideTarget(pres, slideNumber);
        if (!resolved) {
          return failCommand("slide_not_found", `Slide ${slideNumber ?? 1} was not found.`);
        }
        createSlideTextBox(api, resolved.slide, boxText, { x, y, width, height });
        const shapes = list(call(resolved.slide, "GetAllShapes"));
        return {
          applied: true,
          op: "add_text_box",
          slide_number: resolved.index + 1,
          shape_count: shapes.length,
        };
      },
    },
    update_slide_text: {
      mutates: true,
      run(params) {
        const newText = requireString(params.text, "text", { allowEmpty: true });
        const slideNumber = optionalNumber(params.slide, "slide", { min: 1, max: 1000, integer: true });
        const shapeIndex = optionalNumber(params.shape_index, "shape_index", { min: 0, max: 500, integer: true }) ?? 0;
        const { api, pres } = slidePresentation();
        const resolved = slideTarget(pres, slideNumber);
        if (!resolved) {
          return failCommand("slide_not_found", `Slide ${slideNumber ?? 1} was not found.`);
        }
        const shapes = list(call(resolved.slide, "GetAllShapes"));
        const targetShape = shapes[shapeIndex];
        if (!targetShape) {
          return failCommand("shape_not_found", `Shape index ${shapeIndex} was not found on slide ${resolved.index + 1}.`);
        }
        const content = call(targetShape, "GetDocContent") ?? call(targetShape, "GetContent");
        if (!content) {
          return failCommand("no_text_content", "The target shape does not support text content.");
        }
        call(content, "RemoveAllElements");
        const lines = newText.split("\n");
        for (let i = 0; i < lines.length; i++) {
          const paragraph = api.CreateParagraph();
          paragraph.AddText(lines[i]);
          if (typeof content.Push === "function") content.Push(paragraph);
          else if (typeof content.AddElement === "function") content.AddElement(i, paragraph);
        }
        return {
          applied: true,
          op: "update_slide_text",
          slide_number: resolved.index + 1,
          shape_index: shapeIndex,
          inserted_length: newText.length,
        };
      },
    },
  };

  const COMMAND_TABLES = {
    word: WORD_OPS,
    cell: CELL_OPS,
    slide: SLIDE_OPS,
  };

  async function executeCommand({ editor: kind, editable, command }) {
    if (!hasOwn(COMMAND_TABLES, kind)) {
      throw new Error(`Unsupported Office editor kind: ${String(kind)}`);
    }
    if (!command || typeof command !== "object" || Array.isArray(command)) {
      throw new Error("command must be a JSON object.");
    }
    const op = command.op;
    if (typeof op !== "string" || !hasOwn(COMMAND_TABLES[kind], op)) {
      throw new Error(`Unsupported live command "${String(op)}" for ${kind}.`);
    }
    const params = command.params === undefined ? {} : command.params;
    if (!params || typeof params !== "object" || Array.isArray(params)) {
      throw new Error("command.params must be a JSON object.");
    }
    const spec = COMMAND_TABLES[kind][op];
    if (spec.mutates && editable !== true) {
      return failCommand("readonly", "The Office document is currently read-only.");
    }
    if (kind === "cell" && spec.mutates) {
      const api = native();
      if (call(api, "asc_getCellEditMode") && call(api, "asc_closeCellEditor", false) === false) {
        return { applied: false, busy: true, reason: "busy", error: "Active cell input could not be committed." };
      }
    }
    if (!spec.mutates) {
      return spec.run(params);
    }
    return runInTransaction(
      () => spec.run(params),
      spec.postCommit ? (result) => spec.postCommit(result, params) : undefined,
    );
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

  async function handlePayload(payload) {
    if (payload && typeof payload === "object" && payload.command !== undefined) {
      return executeCommand(payload);
    }
    return read(payload ?? {});
  }

  const post = (message) => host.postMessage({ protocol: PROTOCOL, pluginGuid: GUID, pluginInstanceId: instance, ...message }, window.location.origin);
  window.addEventListener("message", (event) => {
    const asked = event.data;
    if (event.source !== host || event.origin !== window.location.origin || asked?.protocol !== PROTOCOL || asked.type !== "INVOKE" || asked.pluginInstanceId !== instance) return;
    handlePayload(asked.payload ?? {}).then((result) => post({ type: "RESULT", requestId: asked.requestId, ok: true, result }),
      (failure) => post({ type: "RESULT", requestId: asked.requestId, ok: false, error: String(failure?.message ?? failure) }));
  });
  post({ type: "READY", editorType: "" });
})();
