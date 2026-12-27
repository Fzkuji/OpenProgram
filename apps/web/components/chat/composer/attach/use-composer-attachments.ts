/**
 * Composer attachments — pending images, pending docs, drag-drop.
 *
 * Pulled out of composer/index.tsx so the main file isn't carrying
 * 150 lines of attachment state + window-level drag listeners +
 * processDroppedFiles + wrapper-level drop handlers. The composer
 * still owns ``onPaste`` (it needs to read input + setInput), so the
 * hook exposes ``addImagesForOwner`` / ``setImageError`` for the paste path.
 *
 * The hook also owns ``composerRootRef`` — the ref attached to the
 * wrapper element that doubles as the local drop zone. Without the
 * ref the ``onDragLeave`` check ("did we leave the wrapper, or just
 * cross into a child?") can't be done from inside the hook.
 */
"use client";

import { useCallback, useEffect, useRef, useState } from "react";

import { useSessionStore } from "@/lib/session-store";
import { refillItemIds, takeRefillFiles, takeRetractRefills, useRewindStore } from "@/lib/chat/rewind/rewind-store";
import { desktopBridge } from "@/lib/desktop/desktop-bridge";
import type { FloatingComposerFiles } from "@/lib/desktop/bridge/bridge-api";
import { localSourcePath } from "@/lib/chat/send/attachment-marker";
import {
  type PendingImage,
  imagePreviewDataUrl,
  readDroppedTextFile,
  readFileAsBase64,
  readImageFile,
  planDroppedFiles,
  MAX_DOC_BYTES,
} from "./image/image-attach";
import type { PendingDoc } from "./strip/file-tiles";
import { captureDropEntries, firstDirectoryLevel, type DroppedEntry } from "./folder-drop";
import {
  attachmentOwnerIsClosed,
  loadAttachments,
  onAttachmentOwnerClosed,
  saveAttachments,
} from "./attach-idb";
import {
  addDocsForChat,
  addImagesForChat,
  filesForHandoff,
  handoffItems,
  mergeAttachments,
  nextAttachmentOrder,
  removeDocForChat,
  removeImageForChat,
  setAttachmentsForChat,
  updateDocForChat,
  updateImageForChat,
  type AttachmentMergeChanges,
  type AttachmentsByChat,
  type StoredAttachments,
} from "./attachment-session-cache";
import { translateText } from "@/lib/i18n";

export interface UseComposerAttachmentsResult {
  pendingImages: PendingImage[];
  imageError: string | null;
  pendingDocs: PendingDoc[];
  dragActive: boolean;
  fileInputRef: React.RefObject<HTMLInputElement | null>;
  composerRootRef: React.MutableRefObject<HTMLDivElement | null>;
  addImagesForOwner: (ownerKey: string | null, imgs: PendingImage[]) => void;
  removeImage: (id: string) => void;
  /** Put an edited copy (an annotated screenshot) in place of a staged image. */
  replaceImage: (id: string, file: File) => Promise<void>;
  setImageError: (s: string | null) => void;
  addDocs: (docs: PendingDoc[]) => void;
  removeDoc: (id: string) => void;
  onPickImages: () => void;
  addFiles: (files: File[]) => Promise<void>;
  onFileInputChange: (e: React.ChangeEvent<HTMLInputElement>) => void;
  onDragOver: (e: React.DragEvent<HTMLDivElement>) => void;
  onDragLeave: (e: React.DragEvent<HTMLDivElement>) => void;
  onDrop: (e: React.DragEvent<HTMLDivElement>) => void;
  /** Revoke image preview URLs + reset both attachment lists. Called
   *  by submit() once the WS payload is gone. */
  clearAfterSubmit: (
    ownerKey: string | null,
    captured?: { imageIds: string[]; docIds: string[] },
  ) => void;
  /** Take the submitted items out of the composer as soon as the socket
   *  accepts the frame, without revoking their previews. The backend ACK
   *  can trail the send by seconds; `release` frees the previews on ACK and
   *  `restore` puts the items back when the backend rejects the turn. */
  detachForSubmit: (
    ownerKey: string | null,
    captured: { imageIds: string[]; docIds: string[] },
  ) => SubmittedAttachments;
  /** The items `ownerKey`'s composer holds now, outside a render. Null
   *  while its stored items are still being read. */
  attachmentIds: (ownerKey: string) => string[] | null;
}

export interface SubmittedAttachments {
  release: () => void;
  restore: () => void;
}

function revokeAttachmentPreviews(data: StoredAttachments): void {
  for (const image of data.images) {
    if (!image.previewUrl) continue;
    try { URL.revokeObjectURL(image.previewUrl); } catch { /* ignore */ }
  }
}

function releaseAttachmentPreviews(data: StoredAttachments): StoredAttachments {
  revokeAttachmentPreviews(data);
  return {
    images: data.images.map((image) =>
      image.previewUrl ? { ...image, previewUrl: null } : image,
    ),
    docs: data.docs,
  };
}

/** Files of sends waiting for their ACK, by chat. The stored copy keeps them
 *  until the send is settled: a page that closes first could not write them
 *  back in time. A composer that reads the copy meanwhile leaves them out. */
const inFlightFiles = new Map<string, Set<StoredAttachments>>();

function inFlightOf(chatKey: string): StoredAttachments {
  const held = [...inFlightFiles.get(chatKey) ?? []];
  return { images: held.flatMap((data) => data.images), docs: held.flatMap((data) => data.docs) };
}

function endInFlight(chatKey: string, held: StoredAttachments): void {
  const chat = inFlightFiles.get(chatKey);
  chat?.delete(held);
  if (!chat?.size) inFlightFiles.delete(chatKey);
}

function withoutItems(data: StoredAttachments, gone: StoredAttachments): StoredAttachments {
  const ids = new Set([...gone.images, ...gone.docs].map(({ id }) => id));
  if (!ids.size) return data;
  revokeAttachmentPreviews({ images: data.images.filter((image) => ids.has(image.id)), docs: [] });
  return { images: data.images.filter((image) => !ids.has(image.id)), docs: data.docs.filter((doc) => !ids.has(doc.id)) };
}

function withInFlight(chatKey: string, data: StoredAttachments): StoredAttachments {
  const held = inFlightOf(chatKey);
  const add = <T extends { id: string }>(items: T[], more: T[]) =>
    [...items, ...more.filter(({ id }) => !items.some((item) => item.id === id))];
  return { images: add(data.images, held.images), docs: add(data.docs, held.docs) };
}

/** A split-view pane: a file dragged over one goes to that pane's composer. */
export const DROP_PANE = ".peer-session-pane";
/** An editor that takes the files dropped on it itself. */
export const OWN_DROP = "[data-file-drop]";

/**
 * @param boundChatKey  Bind attachments to THIS chat instead of the focused
 *   one (split-view pane).
 * @param ownsPane  This is a pane's composer: a file dragged anywhere over its
 *   pane is its to take. An editor inside a message takes only what lands on it.
 */
export function useComposerAttachments(
  boundChatKey?: string | null,
  transientInitial?: StoredAttachments,
  ownsPane = false,
): UseComposerAttachmentsResult {
  const [pendingImages, setPendingImages] = useState<PendingImage[]>([]);
  const [imageError, setImageError] = useState<string | null>(null);
  const [pendingDocs, setPendingDocs] = useState<PendingDoc[]>([]);
  const [dragActive, setDragActive] = useState(false);
  const setPendingImagesNext = useCallback((next: PendingImage[]) => {
    setPendingImages((prev) => (prev.length === 0 && next.length === 0 ? prev : next));
  }, []);
  const setPendingDocsNext = useCallback((next: PendingDoc[]) => {
    setPendingDocs((prev) => (prev.length === 0 && next.length === 0 ? prev : next));
  }, []);
  // Latest unowned lists for submit callbacks that run outside a render.
  const pendingImagesRef = useRef(pendingImages);
  const pendingDocsRef = useRef(pendingDocs);
  pendingImagesRef.current = pendingImages;
  pendingDocsRef.current = pendingDocs;
  const fileInputRef = useRef<HTMLInputElement>(null);
  const composerRootRef = useRef<HTMLDivElement | null>(null);

  // Per-chat persistence (IndexedDB). Provisional local_* draft ids are
  // stable too, so multiple unsent chats keep independent attachments.
  const focusedChatKey = useSessionStore((s) => s.activeChatKey);
  const activeChatKey = boundChatKey ?? focusedChatKey;
  const mountedRef = useRef(true);
  const lifecycleEpochRef = useRef(0);
  const activeChatKeyRef = useRef<string | null>(activeChatKey);
  const attachmentsByChatRef = useRef<AttachmentsByChat>(new Map(boundChatKey && transientInitial ? [[boundChatKey, transientInitial]] : []));
  const loadedAttachmentKeysRef = useRef(new Set<string>(boundChatKey && transientInitial ? [boundChatKey] : []));
  const loadingAttachmentKeysRef = useRef(new Set<string>());
  const dirtyAttachmentKeysRef = useRef(new Set<string>());
  const attachmentMergeChangesRef = useRef(
    new Map<string, AttachmentMergeChanges>(),
  );
  const attachmentWriteChainsRef = useRef(new Map<string, Promise<void>>());
  activeChatKeyRef.current = activeChatKey;

  useEffect(() => {
    mountedRef.current = true;
    const epoch = ++lifecycleEpochRef.current;
    // The release pass checks the epoch after setup may have run again, so
    // it reads the counter and the cache as they are by then.
    const lifecycle = lifecycleEpochRef;
    const cache = attachmentsByChatRef;
    return () => {
      mountedRef.current = false;
      // React Strict Mode immediately runs setup again after its development
      // cleanup. Delay resource release by one microtask so that setup can
      // cancel this pass; an actual unmount has no matching setup.
      queueMicrotask(() => {
        if (mountedRef.current || lifecycle.current !== epoch) return;
        for (const [chatKey, data] of cache.current) {
          setAttachmentsForChat(
            cache.current,
            chatKey,
            releaseAttachmentPreviews(data),
          );
        }
      });
    };
  }, []);

  const persistAttachments = useCallback((chatKey: string, data: StoredAttachments) => {
    if (transientInitial || attachmentOwnerIsClosed(chatKey)) return;
    const previous = attachmentWriteChainsRef.current.get(chatKey) ?? Promise.resolve();
    const next = previous
      .catch(() => undefined)
      .then(() => {
        if (attachmentOwnerIsClosed(chatKey)) return;
        return saveAttachments(chatKey, withInFlight(chatKey, data));
      });
    attachmentWriteChainsRef.current.set(chatKey, next);
    void next.finally(() => {
      if (attachmentWriteChainsRef.current.get(chatKey) === next) {
        attachmentWriteChainsRef.current.delete(chatKey);
      }
    });
  }, [transientInitial]);

  const publishAttachments = useCallback((chatKey: string, data: StoredAttachments) => {
    if (attachmentOwnerIsClosed(chatKey)) {
      revokeAttachmentPreviews(data);
      attachmentsByChatRef.current.delete(chatKey);
      loadingAttachmentKeysRef.current.delete(chatKey);
      dirtyAttachmentKeysRef.current.delete(chatKey);
      attachmentMergeChangesRef.current.delete(chatKey);
      return;
    }
    let publishData = data;
    if (!mountedRef.current) {
      publishData = releaseAttachmentPreviews(data);
    }
    attachmentsByChatRef.current.set(chatKey, publishData);
    const bridge = ownsPane ? desktopBridge() : null;
    if (bridge?.windowId === "live-control-bar") {
      const files = filesForHandoff(publishData.images, publishData.docs);
      bridge.liveControl?.syncDraft?.({ draftKey: chatKey, files });
    }
    if (mountedRef.current && activeChatKeyRef.current === chatKey) {
      setPendingImages(publishData.images);
      setPendingDocs(publishData.docs);
    }
    if (loadedAttachmentKeysRef.current.has(chatKey)) {
      persistAttachments(chatKey, publishData);
    } else {
      dirtyAttachmentKeysRef.current.add(chatKey);
    }
  }, [ownsPane, persistAttachments]);

  // A floating composer shares the draft, including files not saved to disk.
  // Apply a replacement (including an empty one) without re-publishing it.
  useEffect(() => {
    const bridge = ownsPane && activeChatKey ? desktopBridge() : null;
    const live = bridge?.liveControl;
    if (!live?.onHandoffFiles) return;
    const inBar = bridge?.windowId === "live-control-bar";
    let cancelled = false;
    let readsInBar = false;
    const receive = ({ draftKey, files, pendingOnly = false }: FloatingComposerFiles) => {
      if (cancelled || draftKey !== activeChatKey || attachmentOwnerIsClosed(draftKey)) return;
      const previous = attachmentsByChatRef.current.get(draftKey);
      if (!inBar) {
        // Home survives the transition. Keep its own reads, but only adopt
        // files added in the bar once their bytes can outlive that window.
        const known = new Set([...(previous?.images ?? []), ...(previous?.docs ?? [])].map((item) => item.id));
        const keep = (item: { id: string; loading?: boolean }) => !item.loading || known.has(item.id);
        const images = files.images.filter(keep);
        const docs = files.docs.filter(keep);
        readsInBar = images.length !== files.images.length || docs.length !== files.docs.length;
        files = { images, docs };
      }
      if (previous) revokeAttachmentPreviews(previous);
      const images = handoffItems(previous?.images ?? [], files.images, pendingOnly)
        .map((item) => ({ ...item, previewUrl: imagePreviewDataUrl(item.attachment) }));
      const docs = handoffItems(previous?.docs ?? [], files.docs, pendingOnly);
      // A pending IndexedDB read must not restore files removed in the other window.
      if (!loadedAttachmentKeysRef.current.has(draftKey)) {
        attachmentMergeChangesRef.current.set(draftKey, { cleared: true });
      }
      setAttachmentsForChat(attachmentsByChatRef.current, draftKey, { images, docs });
      setPendingImagesNext(images);
      setPendingDocsNext(docs);
    };
    const off = live.onHandoffFiles(receive);
    const offExit = inBar ? undefined : live.onFloatingExited?.(() => {
      if (!readsInBar) return;
      readsInBar = false;
      setImageError(translateText(
        "Live Control closed before a file finished loading. Attach it again.",
        "实时控制关闭时文件尚未读完，请重新添加。",
      ));
    });
    if (inBar) {
      void live.takeHandoffFiles?.().then((payload) => {
        if (payload) receive(payload);
      }).catch(() => { /* The window closed during startup. */ });
    }
    return () => { cancelled = true; off(); offExit?.(); };
  }, [activeChatKey, ownsPane, setPendingDocsNext, setPendingImagesNext]);

  const noteAttachmentRemoval = useCallback((
    chatKey: string,
    kind: "image" | "doc",
    id: string,
  ) => {
    if (loadedAttachmentKeysRef.current.has(chatKey)) return;
    const current = attachmentMergeChangesRef.current.get(chatKey) ?? {};
    if (current.cleared) return;
    const field = kind === "image" ? "removedImageIds" : "removedDocIds";
    const ids = current[field] ?? [];
    if (ids.includes(id)) return;
    attachmentMergeChangesRef.current.set(chatKey, {
      ...current,
      [field]: [...ids, id],
    });
  }, []);

  useEffect(() => onAttachmentOwnerClosed((chatKey) => {
    const closedAttachments = attachmentsByChatRef.current.get(chatKey);
    if (closedAttachments) revokeAttachmentPreviews(closedAttachments);
    attachmentsByChatRef.current.delete(chatKey);
    loadedAttachmentKeysRef.current.delete(chatKey);
    loadingAttachmentKeysRef.current.delete(chatKey);
    dirtyAttachmentKeysRef.current.delete(chatKey);
    attachmentMergeChangesRef.current.delete(chatKey);
    attachmentWriteChainsRef.current.delete(chatKey);
    if (activeChatKeyRef.current === chatKey) {
      setPendingImagesNext([]);
      setPendingDocsNext([]);
      setImageError(null);
    }
  }), [setPendingDocsNext, setPendingImagesNext]);

  // Keep every chat's in-flight placeholders in an owner-keyed cache. A
  // FileReader callback may finish after another chat becomes visible; it
  // must update and persist its owner rather than the current React arrays.
  useEffect(() => {
    const sid = activeChatKey;
    if (!sid) {
      setImageError(null);
      setPendingImagesNext([]);
      setPendingDocsNext([]);
      return;
    }
    setImageError(null);
    const cached = attachmentsByChatRef.current.get(sid);
    setPendingImagesNext(cached?.images ?? []);
    setPendingDocsNext(cached?.docs ?? []);
    if (cached && loadedAttachmentKeysRef.current.has(sid)) return;
    if (loadingAttachmentKeysRef.current.has(sid)) return;
    loadingAttachmentKeysRef.current.add(sid);
    const sending = inFlightOf(sid);
    void loadAttachments(sid)
      .then((stored) => {
        // Sent before the read or during it, settled or not by now.
        const data = withoutItems(withoutItems(stored, sending), inFlightOf(sid));
        if (attachmentOwnerIsClosed(sid)) {
          revokeAttachmentPreviews(data);
          const cachedForClosedOwner = attachmentsByChatRef.current.get(sid);
          if (cachedForClosedOwner) {
            revokeAttachmentPreviews(cachedForClosedOwner);
          }
          attachmentsByChatRef.current.delete(sid);
          dirtyAttachmentKeysRef.current.delete(sid);
          attachmentMergeChangesRef.current.delete(sid);
          return;
        }
        let merged = mergeAttachments(
          data,
          attachmentsByChatRef.current.get(sid),
          attachmentMergeChangesRef.current.get(sid),
        );
        const retainedPreviewUrls = new Set(
          merged.images
            .map((image) => image.previewUrl)
            .filter((url): url is string => Boolean(url)),
        );
        for (const image of data.images) {
          if (image.previewUrl && !retainedPreviewUrls.has(image.previewUrl)) {
            try { URL.revokeObjectURL(image.previewUrl); } catch { /* ignore */ }
          }
        }
        if (!mountedRef.current) {
          merged = releaseAttachmentPreviews(merged);
        }
        attachmentMergeChangesRef.current.delete(sid);
        setAttachmentsForChat(attachmentsByChatRef.current, sid, merged);
        loadedAttachmentKeysRef.current.add(sid);
        if (dirtyAttachmentKeysRef.current.delete(sid)) {
          persistAttachments(sid, merged);
        }
        if (mountedRef.current && activeChatKeyRef.current === sid) {
          setPendingImagesNext(merged.images);
          setPendingDocsNext(merged.docs);
        }
      })
      .finally(() => {
        loadingAttachmentKeysRef.current.delete(sid);
      });
  }, [activeChatKey, persistAttachments, setPendingDocsNext, setPendingImagesNext]);

  const addImagesForOwner = useCallback((ownerKey: string | null, imgs: PendingImage[]) => {
    if (imgs.length === 0) return;
    if (!ownerKey) {
      setPendingImages((prev) => [...prev, ...imgs]);
      setImageError(null);
      return;
    }
    publishAttachments(
      ownerKey,
      addImagesForChat(attachmentsByChatRef.current, ownerKey, imgs),
    );
    if (activeChatKeyRef.current === ownerKey) setImageError(null);
  }, [publishAttachments]);

  const removeImage = useCallback((id: string) => {
    setImageError(null);
    const ownerKey = activeChatKeyRef.current;
    if (!ownerKey) {
      setPendingImages((prev) => {
        const removed = prev.find((image) => image.id === id);
        if (removed?.previewUrl) {
          try { URL.revokeObjectURL(removed.previewUrl); } catch { /* ignore */ }
        }
        return prev.filter((image) => image.id !== id);
      });
      return;
    }
    const current = attachmentsByChatRef.current.get(ownerKey);
    const removed = current?.images.find((image) => image.id === id);
    if (removed?.previewUrl) {
      try { URL.revokeObjectURL(removed.previewUrl); } catch { /* ignore */ }
    }
    noteAttachmentRemoval(ownerKey, "image", id);
    publishAttachments(
      ownerKey,
      removeImageForChat(attachmentsByChatRef.current, ownerKey, id),
    );
  }, [noteAttachmentRemoval, publishAttachments]);

  /** Replace a placeholder image entry (loading: true) with the
   *  finalised PendingImage once decode + thumbnail finish. Keeps
   *  the same id so the chip doesn't unmount / remount. */
  const updateImageForOwner = useCallback(
    (ownerKey: string | null, id: string, patch: Partial<PendingImage>) => {
      if (!ownerKey) {
        setPendingImages((prev) => prev.map((image) =>
          image.id === id ? { ...image, ...patch } : image,
        ));
        return;
      }
      const current = attachmentsByChatRef.current.get(ownerKey);
      if (!current?.images.some((image) => image.id === id)) {
        if (patch.previewUrl) {
          try { URL.revokeObjectURL(patch.previewUrl); } catch { /* ignore */ }
        }
        if (attachmentOwnerIsClosed(ownerKey) && current) {
          publishAttachments(ownerKey, current);
        }
        return;
      }
      publishAttachments(
        ownerKey,
        updateImageForChat(attachmentsByChatRef.current, ownerKey, id, patch),
      );
    },
    [publishAttachments],
  );

  /** Put an edited copy (an annotated screenshot) in place of a staged image. */
  const replaceImage = useCallback(async (id: string, file: File) => {
    const ownerKey = activeChatKeyRef.current;
    const real = await readImageFile(file, file.name);
    const previous = (ownerKey ? attachmentsByChatRef.current.get(ownerKey)?.images : pendingImagesRef.current)
      ?.find((image) => image.id === id)?.previewUrl;
    if (previous?.startsWith("blob:")) {
      try { URL.revokeObjectURL(previous); } catch { /* already released */ }
    }
    updateImageForOwner(ownerKey, id, {
      previewUrl: real.previewUrl,
      attachment: real.attachment,
      sizeBytes: file.size,
      sourcePath: undefined,
      loading: false,
      error: undefined,
    });
  }, [updateImageForOwner]);

  const addDocsForOwner = useCallback((ownerKey: string | null, docs: PendingDoc[]) => {
    if (docs.length === 0) return;
    if (!ownerKey) {
      setPendingDocs((prev) => [...prev, ...docs]);
      return;
    }
    publishAttachments(
      ownerKey,
      addDocsForChat(attachmentsByChatRef.current, ownerKey, docs),
    );
  }, [publishAttachments]);

  const addDocs = useCallback(
    (docs: PendingDoc[]) => addDocsForOwner(activeChatKeyRef.current, docs),
    [addDocsForOwner],
  );

  const updateDocForOwner = useCallback(
    (ownerKey: string | null, id: string, patch: Partial<PendingDoc>) => {
      if (!ownerKey) {
        setPendingDocs((prev) => prev.map((doc) =>
          doc.id === id ? { ...doc, ...patch } : doc,
        ));
        return;
      }
      publishAttachments(
        ownerKey,
        updateDocForChat(attachmentsByChatRef.current, ownerKey, id, patch),
      );
    },
    [publishAttachments],
  );

  const removeDoc = useCallback((id: string) => {
    const ownerKey = activeChatKeyRef.current;
    if (!ownerKey) {
      setPendingDocs((prev) => prev.filter((doc) => doc.id !== id));
      return;
    }
    noteAttachmentRemoval(ownerKey, "doc", id);
    publishAttachments(
      ownerKey,
      removeDocForChat(attachmentsByChatRef.current, ownerKey, id),
    );
  }, [noteAttachmentRemoval, publishAttachments]);

  const onPickImages = useCallback(() => {
    fileInputRef.current?.click();
  }, []);

  // Ref hop so ``onFileInputChange`` (defined above
  // ``processDroppedFiles``) can call the processor without React
  // ordering complaints. Updated below once ``processDroppedFiles``
  // exists.
  const processDroppedFilesRef = useRef<
    ((files: File[]) => Promise<void>) | null
  >(null);

  const onFileInputChange = useCallback(
    async (e: React.ChangeEvent<HTMLInputElement>) => {
      const files = e.target.files;
      if (!files || files.length === 0) return;
      // Route through the same processor as drag-drop so images,
      // text files, and binaries all land in the right state slice
      // and get the loading-placeholder treatment. The plus-menu
      // "Attach file" entry no longer has to be image-specific.
      await processDroppedFilesRef.current?.(Array.from(files));
      // Reset so picking the same file twice re-fires onChange.
      e.target.value = "";
    },
    [],
  );

  // Shared file-drop processor — invoked from both the window-level
  // routeDrop (full-page drop zone) and the wrapper-level onDrop.
  // Images go to the image strip, text files to inline tiles, binary
  // to placeholder tiles. Nothing is rejected — everything dropped
  // shows up so the user always sees feedback.
  const processDroppedFiles = useCallback(async (files: File[], entries = new Map<File, DroppedEntry>(), refillId?: number) => {
    if (files.length === 0) return;
    const ownerKey = activeChatKeyRef.current;
    const current = (ownerKey
      ? attachmentsByChatRef.current.get(ownerKey)
      : undefined) ?? { images: [], docs: [] };
    const planned = planDroppedFiles(files, nextAttachmentOrder(current));
    // STAGE 1 — immediately push placeholder chips for every file so
    // the user sees something the very next frame after dropping.
    // ``loading: true`` makes the chip render a skeleton in place of
    // the thumbnail / badge until stage 2 fills in the real data.
    // Insertion ``order`` is assigned from the original drop list so a
    // later image decode cannot reshuffle documents ahead of images.
    const imagePlaceholders: PendingImage[] = planned.images.map(({ file: f, order }) => ({
      id: `img-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`,
      previewUrl: null,
      sizeBytes: f.size,
      attachment: {
        type: "image" as const,
        data: "",
        media_type: f.type || "image/png",
        ...(f.name ? { filename: f.name } : {}),
      },
      sourcePath: localSourcePath(f, desktopBridge()),
      loading: true,
      order,
      ...(refillId === undefined ? {} : { refillId }),
    }));
    const docPlaceholders: PendingDoc[] = planned.docs.map(({ file: f, order }) => ({
      id: `doc-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`,
      filename: f.name,
      sourcePath: localSourcePath(f, desktopBridge()),
      ext: entries.has(f) ? "folder" : f.name.includes(".")
        ? f.name.split(".").pop()!.toLowerCase()
        : "",
      content: null,
      dataB64: null,
      mediaType: f.type || undefined,
      sizeBytes: f.size,
      loading: true,
      order,
      ...(refillId === undefined ? {} : { refillId }),
    }));
    addImagesForOwner(ownerKey, imagePlaceholders);
    addDocsForOwner(ownerKey, docPlaceholders);

    // STAGE 2 — kick off the actual reads in parallel; each one
    // patches its placeholder in place when done so the chip never
    // unmounts. Errors stay on that item and block send.
    imagePlaceholders.forEach((placeholder, i) => {
      const f = planned.images[i].file;
      readImageFile(f, f.name || undefined)
        .then((real) => {
          updateImageForOwner(ownerKey, placeholder.id, {
            previewUrl: real.previewUrl,
            attachment: real.attachment,
            loading: false,
            error: undefined,
          });
        })
        .catch((err) => {
          updateImageForOwner(ownerKey, placeholder.id, {
            loading: false,
            error: String(err),
          });
          if (activeChatKeyRef.current === ownerKey) setImageError(String(err));
        });
    });
    docPlaceholders.forEach((placeholder, i) => {
      const f = planned.docs[i].file;
      if (placeholder.ext === "folder") {
        if (!placeholder.sourcePath) {
          updateDocForOwner(ownerKey, placeholder.id, { loading: false, error: translateText("Add folders from the desktop app", "请在桌面 App 中添加文件夹") });
          return;
        }
        void firstDirectoryLevel(entries.get(f)!).then((listing) => {
          updateDocForOwner(ownerKey, placeholder.id, { loading: false, content: listing, directoryListing: listing });
        }).catch(() => {
          updateDocForOwner(ownerKey, placeholder.id, { loading: false, error: translateText("Cannot read folder", "无法读取文件夹") });
        });
        return;
      }
      if (placeholder.sourcePath) {
        // Native documents are references. The optional local preview is never sent.
        const isPdf = placeholder.ext === "pdf" || f.type === "application/pdf";
        void Promise.all([readDroppedTextFile(f), isPdf ? readFileAsBase64(f) : null])
          .then(([preview, dataB64]) => {
            updateDocForOwner(ownerKey, placeholder.id, {
              content: preview?.content ?? null, dataB64, loading: false,
            });
          }).catch(() => {
            // Preview failure does not invalidate a native path reference.
            updateDocForOwner(ownerKey, placeholder.id, { loading: false });
          });
        return;
      }
      Promise.all([readFileAsBase64(f), readDroppedTextFile(f)])
        .then(([b64, textRead]) => {
          const error = f.size > MAX_DOC_BYTES
            ? translateText("File too large", "文件过大")
            : b64 == null
              ? translateText("Read failed", "读取失败")
              : undefined;
          updateDocForOwner(ownerKey, placeholder.id, {
            dataB64: b64,
            content: textRead ? textRead.content : null,
            loading: false,
            error,
          });
        })
        .catch(() => {
          updateDocForOwner(ownerKey, placeholder.id, {
            loading: false,
            error: translateText("Read failed", "读取失败"),
          });
        });
    });
  }, [
    addDocsForOwner,
    addImagesForOwner,
    updateDocForOwner,
    updateImageForOwner,
  ]);

  // Keep the ref pointing at the latest processor so the file-input
  // change handler (declared earlier) routes through the same code
  // path as drag-drop.
  processDroppedFilesRef.current = processDroppedFiles;

  // Window-level guard — without this Chrome treats a file drop on
  // any unhandled element (page background, sidebar, status bar,
  // etc.) as a navigation request and opens the file in a new tab.
  // ``preventDefault`` on dragover + drop at the window level makes the
  // drop zone the whole page.
  //
  // Every mounted composer listens, and exactly one takes a given drag:
  // the one whose pane the pointer is over. Outside every split pane it is
  // the focused pane's composer, or the single composer when not split.
  useEffect(() => {
    function hasFiles(e: DragEvent): boolean {
      return !!e.dataTransfer && e.dataTransfer.types.includes("Files");
    }
    function mine(e: DragEvent): boolean {
      const root = composerRootRef.current;
      if (!root || root.getClientRects().length === 0) return false;
      if (!(e.target instanceof Element) || e.target.closest(OWN_DROP)) return false;
      const over = e.target.closest(DROP_PANE);
      const own = root.closest(DROP_PANE);
      if (over) return over === own;
      return !own || own.getAttribute("data-pane-focused") === "true";
    }
    function onOver(e: DragEvent) {
      if (!hasFiles(e)) return;
      e.preventDefault();
      setDragActive(mine(e));
    }
    function onLeave(e: DragEvent) {
      // Leaving the window itself: nothing is being entered.
      if (hasFiles(e) && !e.relatedTarget) setDragActive(false);
    }
    async function routeDrop(e: DragEvent) {
      if (!hasFiles(e)) return;
      e.preventDefault();
      setDragActive(false);
      const dt = e.dataTransfer;
      if (!dt || !mine(e)) return;
      const dropped: File[] = [];
      for (let i = 0; i < dt.files.length; i++) {
        dropped.push(dt.files[i]);
      }
      await processDroppedFiles(dropped, captureDropEntries(dt));
    }
    // Captured, so an editor that stops its own drop still ends this drag here.
    if (!ownsPane) return;
    window.addEventListener("dragover", onOver, true);
    window.addEventListener("dragleave", onLeave, true);
    window.addEventListener("drop", routeDrop, true);
    return () => {
      window.removeEventListener("dragover", onOver, true);
      window.removeEventListener("dragleave", onLeave, true);
      window.removeEventListener("drop", routeDrop, true);
    };
  }, [processDroppedFiles, ownsPane]);

  const onDragOver = useCallback((e: React.DragEvent<HTMLDivElement>) => {
    if (e.dataTransfer.types.includes("Files")) {
      e.preventDefault();
      setDragActive(true);
    }
  }, []);

  const onDragLeave = useCallback((e: React.DragEvent<HTMLDivElement>) => {
    // Only fire when leaving the composer wrapper entirely, not just
    // crossing between children — relatedTarget points outside.
    if (!composerRootRef.current?.contains(e.relatedTarget as Node | null)) {
      setDragActive(false);
    }
  }, []);

  const onDrop = useCallback(
    async (e: React.DragEvent<HTMLDivElement>) => {
      if (!e.dataTransfer.types.includes("Files")) return;
      e.preventDefault();
      e.stopPropagation();
      setDragActive(false);
      const dropped: File[] = [];
      for (let i = 0; i < e.dataTransfer.files.length; i++) {
        dropped.push(e.dataTransfer.files[i]);
      }
      await processDroppedFiles(dropped, captureDropEntries(e.dataTransfer));
    },
    [processDroppedFiles],
  );

  const clearAfterSubmit = useCallback((
    ownerKey: string | null,
    captured?: { imageIds: string[]; docIds: string[] },
  ) => {
    const imageIds = new Set(captured?.imageIds ?? []);
    const docIds = new Set(captured?.docIds ?? []);
    if (!ownerKey) {
      if (activeChatKeyRef.current !== null) return;
      setPendingImages((current) => {
        const removed = current.filter((image) => imageIds.has(image.id));
        revokeAttachmentPreviews({ images: removed, docs: [] });
        return current.filter((image) => !imageIds.has(image.id));
      });
      setPendingDocs((current) => {
        const removed = current.filter((doc) => docIds.has(doc.id));
        revokeAttachmentPreviews({ images: [], docs: removed });
        return current.filter((doc) => !docIds.has(doc.id));
      });
      return;
    }
    const attachments = attachmentsByChatRef.current.get(ownerKey)
      ?? { images: [], docs: [] };
    const removedImages = attachments.images.filter((image) => imageIds.has(image.id));
    const removedDocs = attachments.docs.filter((doc) => docIds.has(doc.id));
    if (removedImages.length === 0 && removedDocs.length === 0) return;
    for (const image of removedImages) noteAttachmentRemoval(ownerKey, "image", image.id);
    for (const doc of removedDocs) noteAttachmentRemoval(ownerKey, "doc", doc.id);
    revokeAttachmentPreviews({ images: removedImages, docs: removedDocs });
    publishAttachments(ownerKey, {
      images: attachments.images.filter((image) => !imageIds.has(image.id)),
      docs: attachments.docs.filter((doc) => !docIds.has(doc.id)),
    });
  }, [noteAttachmentRemoval, publishAttachments]);

  const attachmentIds = useCallback((ownerKey: string): string[] | null => {
    if (!loadedAttachmentKeysRef.current.has(ownerKey)) return null;
    const held = attachmentsByChatRef.current.get(ownerKey);
    return [...held?.images ?? [], ...held?.docs ?? []].map(({ id }) => id);
  }, []);

  const detachForSubmit = useCallback((
    ownerKey: string | null,
    captured: { imageIds: string[]; docIds: string[] },
  ): SubmittedAttachments => {
    const imageIds = new Set(captured.imageIds);
    const docIds = new Set(captured.docIds);
    let held: StoredAttachments = { images: [], docs: [] };
    let settled = false;
    if (!ownerKey) {
      if (activeChatKeyRef.current === null) {
        held = {
          images: pendingImagesRef.current.filter((image) => imageIds.has(image.id)),
          docs: pendingDocsRef.current.filter((doc) => docIds.has(doc.id)),
        };
        setPendingImages((current) => current.filter((image) => !imageIds.has(image.id)));
        setPendingDocs((current) => current.filter((doc) => !docIds.has(doc.id)));
      }
    } else {
      const attachments = attachmentsByChatRef.current.get(ownerKey)
        ?? { images: [], docs: [] };
      held = {
        images: attachments.images.filter((image) => imageIds.has(image.id)),
        docs: attachments.docs.filter((doc) => docIds.has(doc.id)),
      };
      if (held.images.length > 0 || held.docs.length > 0) {
        inFlightFiles.set(ownerKey, (inFlightFiles.get(ownerKey) ?? new Set()).add(held));
        for (const image of held.images) noteAttachmentRemoval(ownerKey, "image", image.id);
        for (const doc of held.docs) noteAttachmentRemoval(ownerKey, "doc", doc.id);
        publishAttachments(ownerKey, {
          images: attachments.images.filter((image) => !imageIds.has(image.id)),
          docs: attachments.docs.filter((doc) => !docIds.has(doc.id)),
        });
      }
    }
    return {
      release: () => {
        if (settled) return;
        settled = true;
        revokeAttachmentPreviews(held);
        if (!ownerKey || (held.images.length === 0 && held.docs.length === 0)) return;
        endInFlight(ownerKey, held);
        if (mountedRef.current && loadedAttachmentKeysRef.current.has(ownerKey)) {
          persistAttachments(ownerKey, attachmentsByChatRef.current.get(ownerKey) ?? { images: [], docs: [] });
          return;
        }
        // Another composer may have stored newer files of this chat.
        void loadAttachments(ownerKey).then((stored) => saveAttachments(ownerKey, withInFlight(ownerKey, withoutItems(stored, held))));
      },
      restore: () => {
        if (settled) return;
        settled = true;
        if (held.images.length === 0 && held.docs.length === 0) return;
        if (ownerKey) endInFlight(ownerKey, held);
        // Put the items back beside anything added since; their original
        // order values keep them where they were in the strip.
        if (!ownerKey) {
          if (activeChatKeyRef.current !== null) {
            revokeAttachmentPreviews(held);
            return;
          }
          setPendingImages((current) => [
            ...current,
            ...held.images.filter((image) => !current.some((item) => item.id === image.id)),
          ]);
          setPendingDocs((current) => [
            ...current,
            ...held.docs.filter((doc) => !current.some((item) => item.id === doc.id)),
          ]);
          return;
        }
        if (attachmentOwnerIsClosed(ownerKey)) {
          revokeAttachmentPreviews(held);
          return;
        }
        const current = attachmentsByChatRef.current.get(ownerKey)
          ?? { images: [], docs: [] };
        publishAttachments(ownerKey, {
          images: [
            ...current.images,
            ...held.images.filter((image) => !current.images.some((item) => item.id === image.id)),
          ],
          docs: [
            ...current.docs,
            ...held.docs.filter((doc) => !current.docs.some((item) => item.id === doc.id)),
          ],
        });
      },
    };
  }, [noteAttachmentRemoval, publishAttachments, persistAttachments]);

  // A rewind hands its message's attachments to this conversation's composer,
  // and its Undo or the next rewind takes those same items back out. The
  // session's own record is read because items added in this commit are not
  // in the rendered lists yet.
  const refillFiles = useRewindStore((state) => (activeChatKey ? state.refillFiles[activeChatKey] : undefined));
  const retractRefills = useRewindStore((state) => (activeChatKey ? state.retractRefills[activeChatKey] : undefined));
  useEffect(() => {
    if (!activeChatKey || !refillFiles) return;
    for (const group of takeRefillFiles(activeChatKey) ?? []) {
      void processDroppedFiles(group.files, new Map(), group.refillId);
    }
  }, [activeChatKey, refillFiles, processDroppedFiles]);
  useEffect(() => {
    if (!activeChatKey || !retractRefills) return;
    const refills = takeRetractRefills(activeChatKey) ?? [];
    const held = attachmentsByChatRef.current.get(activeChatKey);
    refillItemIds(held?.images ?? pendingImagesRef.current, refills).forEach(removeImage);
    refillItemIds(held?.docs ?? pendingDocsRef.current, refills).forEach(removeDoc);
  }, [activeChatKey, retractRefills, removeImage, removeDoc]);

  return {
    pendingImages,
    imageError,
    pendingDocs,
    dragActive,
    fileInputRef,
    composerRootRef,
    addImagesForOwner,
    removeImage,
    replaceImage,
    setImageError,
    addDocs,
    removeDoc,
    onPickImages,
    addFiles: processDroppedFiles,
    onFileInputChange,
    onDragOver,
    onDragLeave,
    onDrop,
    clearAfterSubmit,
    detachForSubmit,
    attachmentIds,
  };
}
