"use client";

/** Safe, allowlisted ONLYOFFICE live AI command bridge.
 *
 *  Validates every incoming `office.live_command` WebSocket frame against an
 *  explicit operation allowlist, dispatches it through the mounted ONLYOFFICE
 *  system plugin (`selection.js`), flushes durable persistence when requested,
 *  and replies over the same authenticated WebSocket. Never evaluates code. */
import { editorKind, type EditorKind, type EditorSelection } from "./editor-selection";
import { officeCapability } from "./file-formats";
import { fileName } from "@/lib/files/prose-file-paths";
import { documentControllers } from "@/lib/files/document/document-controller-registry";
import { subscribeRichEditors, type DocumentController } from "@/lib/files/document/document-controller";
import { documentIdentityKey, type DocumentIdentity, type RichDocumentEditor } from "@/lib/files/document/document-types";
import { getSocket } from "@/lib/net/ws/socket";

export const OFFICE_LIVE_PLUGIN_GUID = "asc.{7C1D0E52-3B6A-4E0B-9C55-2D5D1F6B8A31}";
export const ACTIVE_OFFICE_EDITORS_SYMBOL = Symbol.for("openprogram.office.activeEditors");

const DEFAULT_COMMAND_TIMEOUT_MS = 12_000;
const MAX_TEXT = 100_000;
const MAX_SHORT_TEXT = 4_096;
const MAX_CELL_TEXT = 32_767;
const MAX_AUTHOR = 128;
const MAX_SHEET_NAME = 256;
const MAX_NUMBER_FORMAT = 128;
const MAX_GRID_ROWS = 500;
const MAX_GRID_COLS = 100;
const MAX_GRID_CELLS = 10_000;
const MAX_SNAPSHOT_PARAGRAPHS = 500;
const A1_CELL_RE = /^[A-Za-z]{1,3}[1-9]\d{0,6}$/;
const A1_RANGE_RE = /^[A-Za-z]{1,3}[1-9]\d{0,6}(?::[A-Za-z]{1,3}[1-9]\d{0,6})?$/;

export type OfficeCellScalar = string | number | boolean | null;

export type WordLiveCommand =
  | { op: "read_snapshot"; params?: { max_paragraphs?: number } }
  | { op: "replace_selection"; params: { text: string } }
  | { op: "insert_text"; params: { text: string; position?: "cursor" | "end" } }
  | { op: "insert_paragraph"; params: { text: string; position?: "before" | "after" | "end"; bold?: boolean; italic?: boolean } }
  | { op: "search_replace"; params: { search: string; replace: string; match_case?: boolean } }
  | { op: "add_comment"; params: { text: string; author?: string; match?: string } }
  | { op: "set_track_changes"; params: { enabled: boolean } };

export type CellLiveCommand =
  | { op: "read_range"; params: { range: string; sheet?: string } }
  | { op: "set_range_values"; params: { range: string; values: OfficeCellScalar[][]; sheet?: string } }
  | { op: "set_formula"; params: { cell: string; formula: string; sheet?: string } }
  | { op: "add_comment"; params: { cell: string; text: string; author?: string; sheet?: string } }
  | { op: "format_range"; params: { range: string; bold?: boolean; italic?: boolean; number_format?: string; sheet?: string } };

export type SlideLiveCommand =
  | { op: "read_slides"; params?: { slide?: number } }
  | { op: "replace_selected_text"; params: { text: string } }
  | { op: "add_slide"; params?: { index?: number; title?: string; body?: string } }
  | { op: "add_text_box"; params: { text: string; slide?: number; x?: number; y?: number; width?: number; height?: number } }
  | { op: "update_slide_text"; params: { text: string; slide?: number; shape_index?: number } };

export type OfficeLiveCommand = WordLiveCommand | CellLiveCommand | SlideLiveCommand;

export interface OfficeLiveCommandResult {
  applied: boolean;
  op?: string;
  reason?: string;
  error?: string;
  busy?: boolean;
  [key: string]: unknown;
}

export interface ActiveOfficeEditorHandle {
  identity: DocumentIdentity;
  identityKey: string;
  fileName: string;
  kind: EditorKind;
  pluginGuid: string | null;
  isEditable(): boolean;
  invokePlugin(payload: unknown, timeoutMs?: number): Promise<unknown>;
  flush(): Promise<void>;
  readSelection?(): Promise<EditorSelection | null>;
}

interface ExternalActiveOfficeRegistry {
  get?(identityKey: string): ActiveOfficeEditorHandle | null | undefined;
  list?(): ActiveOfficeEditorHandle[];
  subscribe?(listener: () => void): () => void;
}

const READ_ONLY_OPS: Record<EditorKind, ReadonlySet<string>> = {
  word: new Set(["read_snapshot"]),
  cell: new Set(["read_range"]),
  slide: new Set(["read_slides"]),
};

const ALLOWED_OPS: Record<EditorKind, ReadonlySet<string>> = {
  word: new Set([
    "read_snapshot",
    "replace_selection",
    "insert_text",
    "insert_paragraph",
    "search_replace",
    "add_comment",
    "set_track_changes",
  ]),
  cell: new Set([
    "read_range",
    "set_range_values",
    "set_formula",
    "add_comment",
    "format_range",
  ]),
  slide: new Set([
    "read_slides",
    "replace_selected_text",
    "add_slide",
    "add_text_box",
    "update_slide_text",
  ]),
};

const manualEditors = new Map<string, ActiveOfficeEditorHandle>();
const localRegistryListeners = new Set<() => void>();

function notifyLocalRegistry(): void {
  for (const listener of localRegistryListeners) {
    try { listener(); } catch { /* Listener isolation. */ }
  }
}

export function registerLiveOfficeEditor(handle: ActiveOfficeEditorHandle): () => void {
  manualEditors.set(handle.identityKey, handle);
  notifyLocalRegistry();
  return () => {
    if (manualEditors.get(handle.identityKey) === handle) {
      manualEditors.delete(handle.identityKey);
      notifyLocalRegistry();
    }
  };
}

function externalRegistry(): ExternalActiveOfficeRegistry | null {
  const candidate = (globalThis as Record<symbol, unknown>)[ACTIVE_OFFICE_EDITORS_SYMBOL];
  if (candidate && typeof candidate === "object") {
    return candidate as ExternalActiveOfficeRegistry;
  }
  return null;
}

function handleFromController(controller: DocumentController): ActiveOfficeEditorHandle | null {
  const editor: RichDocumentEditor | null = controller.getRichEditor();
  if (!editor || typeof editor.invokePlugin !== "function") return null;
  if (!officeCapability(controller.identity.path)) return null;
  const state = editor.getState?.();
  if (state?.destroyed) return null;
  const key = documentIdentityKey(controller.identity);
  const name = fileName(controller.identity.path);
  const kind = editorKind(controller.identity.path);
  return {
    identity: controller.identity,
    identityKey: key,
    fileName: name,
    kind,
    pluginGuid: OFFICE_LIVE_PLUGIN_GUID,
    isEditable: () => {
      const current = editor.getState?.();
      return !current?.destroyed && current?.readonly === false;
    },
    invokePlugin: async (payload: unknown, timeoutMs = DEFAULT_COMMAND_TIMEOUT_MS) => {
      let timer: ReturnType<typeof setTimeout> | undefined;
      try {
        const timeout = new Promise<never>((_, reject) => {
          timer = setTimeout(() => reject(new Error("The Office editor did not answer the live command in time.")), timeoutMs);
        });
        return await Promise.race([editor.invokePlugin!(OFFICE_LIVE_PLUGIN_GUID, payload), timeout]);
      } finally {
        if (timer !== undefined) clearTimeout(timer);
      }
    },
    flush: () => controller.flush(),
  };
}

export function listLiveOfficeEditors(): ActiveOfficeEditorHandle[] {
  const merged = new Map<string, ActiveOfficeEditorHandle>();
  for (const controller of documentControllers.values()) {
    const handle = handleFromController(controller);
    if (handle) merged.set(handle.identityKey, handle);
  }
  const external = externalRegistry()?.list?.() ?? [];
  for (const handle of external) {
    if (handle?.identityKey) merged.set(handle.identityKey, handle);
  }
  for (const [key, handle] of manualEditors) {
    merged.set(key, handle);
  }
  return [...merged.values()];
}

export function getLiveOfficeEditor(identityKey: string): ActiveOfficeEditorHandle | undefined {
  const manual = manualEditors.get(identityKey);
  if (manual) return manual;
  const external = externalRegistry()?.get?.(identityKey);
  if (external) return external;
  const controller = documentControllers.get(identityKey);
  return controller ? handleFromController(controller) ?? undefined : undefined;
}

export function isMutatingOfficeCommand(kind: EditorKind, op: string): boolean {
  return !READ_ONLY_OPS[kind].has(op);
}

function rejectExtraKeys(params: Record<string, unknown>, allowed: ReadonlySet<string>, op: string): void {
  const extra = Object.keys(params).filter((key) => !allowed.has(key)).sort();
  if (extra.length > 0) throw new Error(`Unexpected parameter(s) for ${op}: ${extra.join(", ")}`);
}

function reqStr(params: Record<string, unknown>, field: string, maxLen = MAX_TEXT, allowEmpty = false): string {
  const value = params[field];
  if (typeof value !== "string") throw new Error(`${field} must be a string.`);
  if (!allowEmpty && value.length === 0) throw new Error(`${field} must be a non-empty string.`);
  if (value.length > maxLen) throw new Error(`${field} exceeds maximum length (${maxLen}).`);
  return value;
}

function optStr(params: Record<string, unknown>, field: string, maxLen = MAX_SHORT_TEXT, allowEmpty = false): string | undefined {
  const value = params[field];
  if (value === undefined || value === null) return undefined;
  return reqStr(params, field, maxLen, allowEmpty);
}

function optBool(params: Record<string, unknown>, field: string): boolean | undefined {
  const value = params[field];
  if (value === undefined || value === null) return undefined;
  if (typeof value !== "boolean") throw new Error(`${field} must be a boolean.`);
  return value;
}

function optNum(
  params: Record<string, unknown>,
  field: string,
  min: number,
  max: number,
  integer = false,
): number | undefined {
  const value = params[field];
  if (value === undefined || value === null) return undefined;
  if (typeof value !== "number" || !Number.isFinite(value)) throw new Error(`${field} must be a finite number.`);
  if (integer && !Number.isInteger(value)) throw new Error(`${field} must be an integer.`);
  if (value < min || value > max) throw new Error(`${field} must be between ${min} and ${max}.`);
  return value;
}

function reqA1Cell(params: Record<string, unknown>, field: string): string {
  const clean = reqStr(params, field, 32).trim().toUpperCase();
  if (!A1_CELL_RE.test(clean)) throw new Error(`${field} must be a valid A1 cell reference.`);
  return clean;
}

function reqA1Range(params: Record<string, unknown>, field: string): string {
  const clean = reqStr(params, field, 64).trim().toUpperCase();
  if (!A1_RANGE_RE.test(clean)) throw new Error(`${field} must be a valid A1 range reference.`);
  return clean;
}

function reqGrid(params: Record<string, unknown>): OfficeCellScalar[][] {
  const values = params.values;
  if (!Array.isArray(values) || values.length === 0) throw new Error("values must be a non-empty 2D array.");
  if (values.length > MAX_GRID_ROWS) throw new Error(`values exceeds maximum row count (${MAX_GRID_ROWS}).`);
  let cols = 0;
  let total = 0;
  const rows: OfficeCellScalar[][] = [];
  for (let r = 0; r < values.length; r++) {
    const row = values[r];
    if (!Array.isArray(row) || row.length === 0) throw new Error(`values[${r}] must be a non-empty array.`);
    if (row.length > MAX_GRID_COLS) throw new Error(`values[${r}] exceeds maximum column count (${MAX_GRID_COLS}).`);
    if (cols === 0) cols = row.length;
    else if (row.length !== cols) throw new Error("values must be a rectangular 2D array.");
    total += row.length;
    if (total > MAX_GRID_CELLS) throw new Error(`values exceeds maximum cell count (${MAX_GRID_CELLS}).`);
    const normRow: OfficeCellScalar[] = [];
    for (let c = 0; c < row.length; c++) {
      const cell = row[c];
      if (cell === null || typeof cell === "boolean") {
        normRow.push(cell);
      } else if (typeof cell === "string") {
        if (cell.length > MAX_CELL_TEXT) throw new Error(`values[${r}][${c}] exceeds maximum cell text length.`);
        normRow.push(cell);
      } else if (typeof cell === "number") {
        if (!Number.isFinite(cell)) throw new Error(`values[${r}][${c}] must be a finite number.`);
        normRow.push(cell);
      } else {
        throw new Error(`values[${r}][${c}] must be a string, number, boolean, or null.`);
      }
    }
    rows.push(normRow);
  }
  return rows;
}

export function validateOfficeLiveCommand(kind: EditorKind, rawCommand: unknown): { op: string; params: Record<string, unknown> } {
  if (!ALLOWED_OPS[kind]) throw new Error(`Unsupported Office editor kind: ${String(kind)}`);
  if (!rawCommand || typeof rawCommand !== "object" || Array.isArray(rawCommand)) {
    throw new Error("command must be a JSON object.");
  }
  const cmd = rawCommand as { op?: unknown; params?: unknown };
  if (typeof cmd.op !== "string" || !ALLOWED_OPS[kind].has(cmd.op)) {
    throw new Error(`Unsupported live command "${String(cmd.op)}" for ${kind}.`);
  }
  const rawParams = cmd.params === undefined ? {} : cmd.params;
  if (!rawParams || typeof rawParams !== "object" || Array.isArray(rawParams)) {
    throw new Error("command.params must be a JSON object.");
  }
  const params = rawParams as Record<string, unknown>;
  const op = cmd.op;
  const norm: Record<string, unknown> = {};

  if (kind === "word") {
    if (op === "read_snapshot") {
      rejectExtraKeys(params, new Set(["max_paragraphs"]), op);
      const maxParagraphs = optNum(params, "max_paragraphs", 1, MAX_SNAPSHOT_PARAGRAPHS, true);
      if (maxParagraphs !== undefined) norm.max_paragraphs = maxParagraphs;
    } else if (op === "replace_selection") {
      rejectExtraKeys(params, new Set(["text"]), op);
      norm.text = reqStr(params, "text", MAX_TEXT, true);
    } else if (op === "insert_text") {
      rejectExtraKeys(params, new Set(["text", "position"]), op);
      norm.text = reqStr(params, "text");
      const pos = optStr(params, "position", 16);
      if (pos !== undefined) {
        if (pos !== "cursor" && pos !== "end") throw new Error("position must be 'cursor' or 'end'.");
        norm.position = pos;
      }
    } else if (op === "insert_paragraph") {
      rejectExtraKeys(params, new Set(["text", "position", "bold", "italic"]), op);
      norm.text = reqStr(params, "text", MAX_TEXT, true);
      const pos = optStr(params, "position", 16);
      if (pos !== undefined) {
        if (pos !== "before" && pos !== "after" && pos !== "end") throw new Error("position must be 'before', 'after', or 'end'.");
        norm.position = pos;
      }
      const bold = optBool(params, "bold");
      const italic = optBool(params, "italic");
      if (bold !== undefined) norm.bold = bold;
      if (italic !== undefined) norm.italic = italic;
    } else if (op === "search_replace") {
      rejectExtraKeys(params, new Set(["search", "replace", "match_case"]), op);
      norm.search = reqStr(params, "search", MAX_SHORT_TEXT);
      norm.replace = reqStr(params, "replace", MAX_TEXT, true);
      const mc = optBool(params, "match_case");
      if (mc !== undefined) norm.match_case = mc;
    } else if (op === "add_comment") {
      rejectExtraKeys(params, new Set(["text", "author", "match"]), op);
      norm.text = reqStr(params, "text", MAX_SHORT_TEXT);
      const author = optStr(params, "author", MAX_AUTHOR);
      const match = optStr(params, "match", MAX_SHORT_TEXT);
      if (author !== undefined) norm.author = author;
      if (match !== undefined) norm.match = match;
    } else if (op === "set_track_changes") {
      rejectExtraKeys(params, new Set(["enabled"]), op);
      const enabled = optBool(params, "enabled");
      if (enabled === undefined) throw new Error("enabled must be a boolean.");
      norm.enabled = enabled;
    }
  } else if (kind === "cell") {
    if (op === "read_range") {
      rejectExtraKeys(params, new Set(["range", "sheet"]), op);
      norm.range = reqA1Range(params, "range");
      const sheet = optStr(params, "sheet", MAX_SHEET_NAME);
      if (sheet !== undefined) norm.sheet = sheet;
    } else if (op === "set_range_values") {
      rejectExtraKeys(params, new Set(["range", "values", "sheet"]), op);
      norm.range = reqA1Range(params, "range");
      norm.values = reqGrid(params);
      const sheet = optStr(params, "sheet", MAX_SHEET_NAME);
      if (sheet !== undefined) norm.sheet = sheet;
    } else if (op === "set_formula") {
      rejectExtraKeys(params, new Set(["cell", "formula", "sheet"]), op);
      norm.cell = reqA1Cell(params, "cell");
      const rawFormula = reqStr(params, "formula", MAX_SHORT_TEXT).trim();
      norm.formula = rawFormula.startsWith("=") ? rawFormula : `=${rawFormula}`;
      const sheet = optStr(params, "sheet", MAX_SHEET_NAME);
      if (sheet !== undefined) norm.sheet = sheet;
    } else if (op === "add_comment") {
      rejectExtraKeys(params, new Set(["cell", "text", "author", "sheet"]), op);
      norm.cell = reqA1Cell(params, "cell");
      norm.text = reqStr(params, "text", MAX_SHORT_TEXT);
      const author = optStr(params, "author", MAX_AUTHOR);
      const sheet = optStr(params, "sheet", MAX_SHEET_NAME);
      if (author !== undefined) norm.author = author;
      if (sheet !== undefined) norm.sheet = sheet;
    } else if (op === "format_range") {
      rejectExtraKeys(params, new Set(["range", "bold", "italic", "number_format", "sheet"]), op);
      norm.range = reqA1Range(params, "range");
      const bold = optBool(params, "bold");
      const italic = optBool(params, "italic");
      const numberFormat = optStr(params, "number_format", MAX_NUMBER_FORMAT);
      if (bold === undefined && italic === undefined && numberFormat === undefined) {
        throw new Error("format_range requires at least one of bold, italic, or number_format.");
      }
      if (bold !== undefined) norm.bold = bold;
      if (italic !== undefined) norm.italic = italic;
      if (numberFormat !== undefined) norm.number_format = numberFormat;
      const sheet = optStr(params, "sheet", MAX_SHEET_NAME);
      if (sheet !== undefined) norm.sheet = sheet;
    }
  } else if (kind === "slide") {
    if (op === "read_slides") {
      rejectExtraKeys(params, new Set(["slide"]), op);
      const slide = optNum(params, "slide", 1, 1000, true);
      if (slide !== undefined) norm.slide = slide;
    } else if (op === "replace_selected_text") {
      rejectExtraKeys(params, new Set(["text"]), op);
      norm.text = reqStr(params, "text", MAX_TEXT, true);
    } else if (op === "add_slide") {
      rejectExtraKeys(params, new Set(["index", "title", "body"]), op);
      const index = optNum(params, "index", 0, 1000, true);
      const title = optStr(params, "title", MAX_SHORT_TEXT);
      const body = optStr(params, "body", MAX_TEXT);
      if (index !== undefined) norm.index = index;
      if (title !== undefined) norm.title = title;
      if (body !== undefined) norm.body = body;
    } else if (op === "add_text_box") {
      rejectExtraKeys(params, new Set(["text", "slide", "x", "y", "width", "height"]), op);
      norm.text = reqStr(params, "text");
      const slide = optNum(params, "slide", 1, 1000, true);
      const x = optNum(params, "x", 0, 20);
      const y = optNum(params, "y", 0, 15);
      const width = optNum(params, "width", 0.5, 20);
      const height = optNum(params, "height", 0.3, 15);
      if (slide !== undefined) norm.slide = slide;
      if (x !== undefined) norm.x = x;
      if (y !== undefined) norm.y = y;
      if (width !== undefined) norm.width = width;
      if (height !== undefined) norm.height = height;
    } else if (op === "update_slide_text") {
      rejectExtraKeys(params, new Set(["text", "slide", "shape_index"]), op);
      norm.text = reqStr(params, "text", MAX_TEXT, true);
      const slide = optNum(params, "slide", 1, 1000, true);
      const shapeIndex = optNum(params, "shape_index", 0, 500, true);
      if (slide !== undefined) norm.slide = slide;
      if (shapeIndex !== undefined) norm.shape_index = shapeIndex;
    }
  }

  return { op, params: norm };
}

export async function executeOfficeLiveCommand(
  handle: ActiveOfficeEditorHandle,
  rawCommand: OfficeLiveCommand | { op: string; params?: Record<string, unknown> },
  options: { save?: boolean; timeoutMs?: number } = {},
): Promise<{ ok: true; result: OfficeLiveCommandResult; saved?: boolean } | { ok: false; reason_code: string; error: string }> {
  let validated: { op: string; params: Record<string, unknown> };
  try {
    validated = validateOfficeLiveCommand(handle.kind, rawCommand);
  } catch (error) {
    return {
      ok: false,
      reason_code: "invalid_command",
      error: error instanceof Error ? error.message : String(error),
    };
  }
  const editable = handle.isEditable();
  const mutates = isMutatingOfficeCommand(handle.kind, validated.op);
  if (mutates && !editable) {
    return {
      ok: false,
      reason_code: "document_readonly",
      // one language: Worker RPC protocol error consumed by the Agent tool
      error: "The Office document is currently read-only.",
    };
  }
  let rawResult: unknown;
  try {
    rawResult = await handle.invokePlugin(
      { editor: handle.kind, editable, command: validated },
      options.timeoutMs ?? DEFAULT_COMMAND_TIMEOUT_MS,
    );
  } catch (error) {
    return {
      ok: false,
      reason_code: "plugin_error",
      error: error instanceof Error ? error.message : String(error),
    };
  }
  if (!rawResult || typeof rawResult !== "object" || Array.isArray(rawResult)) {
    return {
      ok: false,
      reason_code: "invalid_plugin_reply",
      // one language: Worker RPC protocol error consumed by the Agent tool
      error: "The Office editor returned an unexpected live command reply.",
    };
  }
  const result = rawResult as OfficeLiveCommandResult;
  let saved: boolean | undefined;
  if (options.save && mutates && result.applied !== false) {
    try {
      await handle.flush();
      saved = true;
    } catch {
      saved = false;
    }
  }
  return saved === undefined ? { ok: true, result } : { ok: true, result, saved };
}

interface WsLiveCommandFrame {
  req_id?: unknown;
  identity_key?: unknown;
  kind?: unknown;
  command?: unknown;
  save?: unknown;
}

export function serializeLiveEditorsForWorker(): Array<Record<string, unknown>> {
  return listLiveOfficeEditors().map((handle) => ({
    identity_key: handle.identityKey,
    identity_kind: handle.identity.kind,
    project_id: handle.identity.kind === "project" ? handle.identity.projectId : "",
    path: handle.identity.path,
    file_name: handle.fileName,
    kind: handle.kind,
    editable: handle.isEditable(),
  }));
}

let lastSentInventory = "";
let lastRegisteredSocket: WebSocket | null = null;
let lastRegisteredCount = 0;

export function syncLiveOfficeEditors(socket: WebSocket | undefined = getSocket(), force = false): void {
  if (!socket || socket.readyState !== WebSocket.OPEN) return;
  const editors = serializeLiveEditorsForWorker();
  const sameSocket = lastRegisteredSocket === socket;
  // Never emit an empty registration frame on cold startup when no Office tab is open.
  if (editors.length === 0 && (!sameSocket || lastRegisteredCount === 0)) {
    lastRegisteredSocket = socket;
    lastRegisteredCount = 0;
    lastSentInventory = "";
    return;
  }
  const payload = JSON.stringify({ action: "office_live_register", editors });
  if (!force && sameSocket && payload === lastSentInventory) return;
  lastRegisteredSocket = socket;
  lastRegisteredCount = editors.length;
  lastSentInventory = payload;
  socket.send(payload);
}

const MAX_SEEN_REQ_IDS = 256;
const seenReqIds = new Set<string>();

function claimRequestId(reqId: string): boolean {
  if (seenReqIds.has(reqId)) return false;
  seenReqIds.add(reqId);
  if (seenReqIds.size > MAX_SEEN_REQ_IDS) {
    const oldest = seenReqIds.values().next().value;
    if (oldest !== undefined) seenReqIds.delete(oldest);
  }
  return true;
}

export async function handleOfficeLiveCommandFrame(
  data: unknown,
  socket: WebSocket | undefined = getSocket(),
): Promise<void> {
  if (!data || typeof data !== "object" || Array.isArray(data)) return;
  const frame = data as WsLiveCommandFrame;
  if (typeof frame.req_id !== "string" || !frame.req_id) return;
  if (!claimRequestId(frame.req_id)) return;
  const reply = (body: Record<string, unknown>) => {
    if (socket && socket.readyState === WebSocket.OPEN) {
      socket.send(JSON.stringify({ action: "office_live_result", req_id: frame.req_id, ...body }));
    }
  };
  if (typeof frame.identity_key !== "string" || !frame.identity_key) {
    // one language: Worker RPC protocol error consumed by the Agent tool
    reply({ ok: false, reason_code: "invalid_request", error: "identity_key is required." });
    return;
  }
  const handle = getLiveOfficeEditor(frame.identity_key);
  if (!handle) {
    // one language: Worker RPC protocol error consumed by the Agent tool
    reply({ ok: false, reason_code: "document_not_open", error: "The target Office document is no longer open." });
    return;
  }
  if (typeof frame.kind === "string" && frame.kind !== handle.kind) {
    // one language: Worker RPC protocol error consumed by the Agent tool
    reply({ ok: false, reason_code: "editor_kind_mismatch", error: `Open editor kind (${handle.kind}) does not match ${frame.kind}.` });
    return;
  }
  const outcome = await executeOfficeLiveCommand(
    handle,
    frame.command as OfficeLiveCommand,
    { save: frame.save === true },
  );
  reply(outcome);
}

let bridgeInstalled = false;
let externalUnsubscribe: (() => void) | null = null;

function ensureExternalSubscription(): void {
  if (externalUnsubscribe) return;
  const external = externalRegistry();
  if (external?.subscribe) {
    externalUnsubscribe = external.subscribe(() => syncLiveOfficeEditors());
  }
}

export function installOfficeLiveCommandBridge(): boolean {
  if (typeof window === "undefined") return false;
  ensureExternalSubscription();
  if (bridgeInstalled) return false;
  bridgeInstalled = true;
  localRegistryListeners.add(() => syncLiveOfficeEditors());
  subscribeRichEditors(() => {
    ensureExternalSubscription();
    syncLiveOfficeEditors();
  });
  window.addEventListener("op:ws-message", (event: Event) => {
    const detail = (event as CustomEvent<{ type?: string; data?: unknown }>).detail;
    if (detail?.type !== "office.live_command") return;
    void handleOfficeLiveCommandFrame(detail.data, getSocket());
  });
  window.addEventListener("op:browser-connection", (event: Event) => {
    const detail = (event as CustomEvent<{ connected?: boolean }>).detail;
    if (detail?.connected) {
      ensureExternalSubscription();
      syncLiveOfficeEditors(getSocket(), true);
    }
  });
  return true;
}
