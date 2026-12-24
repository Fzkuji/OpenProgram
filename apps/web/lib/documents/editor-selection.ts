/** What is selected in the ONLYOFFICE editor, and where that stands in the file.
 *  The editor says what the selection reads (office_editor/selection/selection.js), and the Worker looks that up in the
 *  file (programs/tools/files/_office_lookup.py): the editor's own numbers of paragraphs are not those of the file. */
import type { DocumentIdentity, DocumentSnapshot } from "@/lib/files/document/document-types";
import type { Place } from "@/lib/files/file-place";
import { cellsLabel, placeName, sheetName, type PickedPlace } from "./document-places.ts";

export type EditorKind = "word" | "cell" | "slide";

/** The plugin's answer; the rest of it goes to the Worker as it is. */
export interface EditorSelection {
  /** false: the user did nothing in the document yet, so nothing is meant. */
  touched: boolean;
  /** The cell that is being typed in holds something the program refuses. */
  busy?: boolean;
  kind?: string;
  sheet?: string;
  areas?: string[];
  slides?: number[];
  [told: string]: unknown;
}

export interface FoundPlace extends PickedPlace {
  /** What stands before and after it, to tell places apart that say the same. */
  before?: string;
  after?: string;
}

export interface FoundPlaces {
  places: FoundPlace[];
  /** The only one, and nothing else fits. */
  certain: boolean;
  /** Whether a file of this format can be changed at all. */
  changeable: boolean;
  /** Where the content without its layout opens when the place has to be picked there. */
  near: { place?: Place; pick?: string };
  /** The digest of the file that was looked at. */
  revision: string;
}

interface Answer {
  revision: string; certain: boolean; changeable: boolean; near: string;
  places: { place?: string; sheet?: string; range?: string; words: string; selection?: string; before?: string; after?: string }[];
}

export function editorKind(path: string): EditorKind {
  return /\.xl\w+$|\.ods$/i.test(path) ? "cell" : /\.pp\w+$|\.pot\w+$|\.odp$/i.test(path) ? "slide" : "word";
}

function nearOf(selection: EditorSelection, near: string): FoundPlaces["near"] {
  const row = /^[A-Z]*(\d+)/i.exec(selection.areas?.[0] ?? "")?.[1];
  if (selection.sheet) return { place: { sheet: selection.sheet, row: Number(row ?? 1) } };
  const slide = /^(?:slide|notes)(\d+)/.exec(near)?.[1] ?? selection.slides?.[0];
  return slide ? { place: { slide: Number(slide) }, pick: near.includes(":") ? near : undefined } : { pick: near || undefined };
}

/** The places of the file that the selection may be. */
export async function findPlaces(identity: DocumentIdentity, selection: EditorSelection): Promise<FoundPlaces> {
  const query = new URLSearchParams(identity.kind === "project" ? { project_id: identity.projectId, path: identity.path }
    : { path: identity.path, ...(identity.sessionId ? { session_id: identity.sessionId } : {}) });
  const response = await fetch(`/api/documents/office-place?${query}`, {
    method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(selection), signal: AbortSignal.timeout(30000),
  });
  if (!response.ok) throw new Error(`The selected place could not be looked up (${response.status}).`);
  const answer = await response.json() as Answer;
  const places = answer.places.map(({ place, sheet, range, ...told }): FoundPlace => sheet !== undefined && range
    ? { ...told, place: `${sheetName(sheet)}!${range}`, label: cellsLabel(sheet, range) }
    : { ...told, place: place!, label: placeName(place!) });
  return { places, certain: answer.certain, changeable: answer.changeable, near: nearOf(selection, answer.near), revision: answer.revision };
}

/** The digest of what the editor shows; an attachment's snapshot has none of its own. */
export async function snapshotRevision(snapshot: DocumentSnapshot): Promise<string> {
  if (snapshot.revision) return snapshot.revision;
  const digest = await crypto.subtle.digest("SHA-256", await snapshot.bytes.arrayBuffer());
  return Array.from(new Uint8Array(digest), (byte) => byte.toString(16).padStart(2, "0")).join("");
}
