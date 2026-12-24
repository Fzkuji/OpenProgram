"use client";

import { lazy, Suspense, useEffect, useRef, useState, type ReactNode, type RefObject } from "react";
import { useTranslation } from "@/lib/i18n";
import { findPlaces, snapshotRevision, type FoundPlace, type FoundPlaces } from "@/lib/documents/editor-selection";
import type { DocumentController, DocumentControllerState } from "@/lib/files/document/document-controller";
import type { DocumentRequests } from "../preview/place-request";
import type { ReadSelection } from "./office-surface";

const PointedPlace = lazy(() => import("./pointed-place").then((module) => ({ default: module.PointedPlace })));

/** What was found for the selection; it holds only for the file as it was then. */
interface Pointed { document: string; bytes: Blob; places: FoundPlace[]; at: FoundPlace | null; near: FoundPlaces["near"] }

/** Asks for a change at what is selected in the ONLYOFFICE editor. The document is saved first, and the selection is
 *  looked up in the saved file. One place that alone fits gets the request; of several the user chooses; without any the
 *  content that is picked from opens where the selection is. */
export function useEditorPlace({ controller, state, documentKey, readOnly, readSelection, requests, report, showContent }: {
  controller: DocumentController; state: DocumentControllerState; documentKey: string; readOnly: boolean;
  /** Null while no editor is open. */
  readSelection: RefObject<ReadSelection | null>;
  requests: DocumentRequests | undefined;
  /** Shows a failure in the window; "" takes it away. */
  report: (problem: string) => void;
  /** Opens the content to pick from; `note` says why the selection was not enough. */
  showContent: (note: string, near?: FoundPlaces["near"]) => void;
}) {
  const { text } = useTranslation();
  const [looking, setLooking] = useState<string | null>(null);
  const [kept, setPointed] = useState<Pointed | null>(null);
  // A file that was read again may have the place elsewhere.
  const pointed = kept?.document === documentKey && kept.bytes === state.snapshot?.bytes ? kept : null;
  const turns = useRef(0);
  useEffect(() => { const counted = turns; return () => { counted.current++; }; }, [documentKey]);
  const changed = () => text("The file has changed and was read again. Select the place once more.", "文件已改变，并已重新读取。请再次选中位置。");

  function cancel() {
    turns.current++;
    setLooking(null);
    setPointed(null);
  }
  async function start() {
    const turn = ++turns.current;
    const current = () => turns.current === turn;
    setPointed(null);
    setLooking(documentKey);
    try {
      let note = "";
      const selection = await Promise.resolve(readSelection.current?.() ?? null).catch((failure: unknown) => {
        console.warn("the selection in the editor was not read", failure);
        note = text("The editor did not tell what is selected. Pick the place here.", "编辑器没有返回选中的内容。请在这里选择位置。");
        return null;
      });
      if (!current()) return;
      if (selection?.busy) return report(text("Finish the cell you are typing in, then ask again.", "请先完成正在输入的单元格，然后再次请求修改。"));
      if (!readOnly) await controller.flush();
      if (!current()) return;
      const { snapshot } = controller.getState();
      if (!selection?.touched || !snapshot) { report(""); return showContent(note); }
      const found = await findPlaces(controller.identity, selection).catch((failure: unknown) => {
        console.warn("the selected place was not looked up", failure);
        return null;
      });
      if (!current()) return;
      report("");
      if (!found) return showContent(text("The selected place could not be looked up. Pick it here.", "无法查找选中的位置。请在这里选择。"));
      if (found.revision !== await snapshotRevision(snapshot)) {
        if (!current()) return;
        await controller.refresh();
        return report(changed());
      }
      if (!current()) return;
      if (!found.places.length) return showContent(found.changeable ? text("What is selected could not be found in the file for certain. Pick the place here.", "无法在文件中确定选中的内容。请在这里选择位置。") : "", found.near);
      setPointed({ document: documentKey, bytes: snapshot.bytes, places: found.places, at: found.certain ? found.places[0]! : null, near: found.near });
    } catch (failure) {
      if (current()) report(failure instanceof Error ? failure.message : String(failure));
    } finally { if (current()) setLooking(null); }
  }

  let panel: ReactNode = null;
  if (pointed && requests) {
    const guarded: DocumentRequests = {
      ...requests,
      async ask(place, request, how) {
        // The Worker's notice of a change may still be on its way.
        await controller.checkForUpdates();
        const now = controller.getState();
        if (now.externalChanged || now.snapshot?.bytes !== pointed.bytes) {
          await controller.refresh();
          report(changed());
          return changed();
        }
        return requests.ask(place, request, how);
      },
    };
    panel = <Suspense fallback={null}><PointedPlace places={pointed.places} at={pointed.at} requests={guarded} onClose={() => setPointed(null)}
      onChoose={(at) => setPointed({ ...pointed, at })} onContent={() => { setPointed(null); showContent("", pointed.near); }} /></Suspense>;
  }
  return { looking: looking === documentKey, open: pointed !== null, start, cancel, panel };
}
