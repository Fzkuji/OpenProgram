"use client";

import type { DocumentController } from "@/lib/files/document/document-controller";
import type { Place } from "@/lib/files/file-place";
import { OfficeFallbackPreview } from "../preview/office-fallback-preview";
import type { DocumentRequests } from "../preview/place-request";

/** What the file holds, read by the Worker; it works without ONLYOFFICE.
 *  Imported statically inside the already-lazy DocumentWindow chunk so the
 *  first Office open never suffers a nested React.lazy chunk waterfall against
 *  ONLYOFFICE's WASM/SDK boot. */
export function OfficeContent({ controller, bytes, path, earlier, place, pick, requests, asking, before, silentError }: {
  controller: DocumentController; bytes?: Blob; path: string;
  /** `bytes` are an earlier version, not what the path holds now. */
  earlier?: boolean;
  /** The slide, or the sheet and row, to show first. */
  place?: Place;
  /** The paragraph to show first, as the file's places are written. */
  pick?: string;
  /** What is picked in it can be asked to change. */
  requests?: DocumentRequests;
  /** The user wants to ask for a change, so how a place is picked is said. */
  asking?: boolean;
  /** The document before a change: what differs is marked. */
  before?: Blob;
  /** Suppress loading skeletons and error alerts when shown underneath an opening editor. */
  silentError?: boolean;
}) {
  const shown = { place, pick, asking, before, silentError, requests: earlier ? undefined : requests };
  // Edits that wait to be saved are in the bytes and not on disk.
  if (earlier || !controller.identity || controller.hasLocalChanges?.()) {
    return bytes ? <OfficeFallbackPreview bytes={bytes} name={path} {...shown} /> : null;
  }
  return <OfficeFallbackPreview identity={controller.identity} {...shown} />;
}
