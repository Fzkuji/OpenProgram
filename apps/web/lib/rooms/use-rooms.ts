"use client";

/**
 * Active-gated Multi-Agent Rooms controller for the Right Sidebar Activity view.
 *
 * Performance & hygiene invariants:
 * - Zero network calls, zero `window` listeners, and zero timers while `!active`.
 * - Passes an `AbortSignal` to every `GET /api/rooms` read, aborts in-flight
 *   reads on unmount or deactivation, and never overlaps polls for `/api/rooms`.
 * - Degrades silently to `available = false` on 404 / non-rooms responses without
 *   triggering extra React commits when `rooms` is already empty.
 * - Listens to `op:ws-message` for `room_message_posted` and `room_updated`
 *   with a 120ms coalescing timer and `document.hidden` guard.
 */
import { useCallback, useEffect, useRef, useState } from "react";
import type { WsEnvelopeDetail } from "@/lib/net/ws/ws-events";
import {
  addRoomMember,
  createRoom,
  createRoomWorkItem,
  fetchRoomDetail,
  listRooms,
  postRoomMessage,
  removeRoomMember,
  updateRoomWorkItem,
  type AddRoomMemberInput,
  type CreateRoomInput,
  type CreateRoomWorkItemInput,
  type PostRoomMessageInput,
  type RoomDetail,
  type RoomSummary,
  type UpdateRoomWorkItemInput,
} from "./rooms-client";

const EMPTY_ROOMS: RoomSummary[] = [];
const WS_COALESCE_MS = 120;

export interface UseMultiAgentRoomsOptions {
  active: boolean;
  sessionId: string | null;
  projectId?: string | null;
}

export function useMultiAgentRooms({ active, sessionId, projectId }: UseMultiAgentRoomsOptions) {
  const [available, setAvailable] = useState(false);
  const [rooms, setRooms] = useState<RoomSummary[]>(EMPTY_ROOMS);
  const [selectedRoomId, setSelectedRoomId] = useState<string>("");
  const [activeRoom, setActiveRoom] = useState<RoomDetail | null>(null);
  const [busyAction, setBusyAction] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const selectedIdRef = useRef(selectedRoomId);
  const mountedRef = useRef(true);
  const abortRef = useRef<AbortController | null>(null);
  const readingRef = useRef(false);
  const dirtyRef = useRef(false);

  useEffect(() => {
    selectedIdRef.current = selectedRoomId;
  }, [selectedRoomId]);
  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      abortRef.current?.abort();
    };
  }, []);

  const refresh = useCallback(async (preferredRoomId?: string) => {
    if (typeof fetch !== "function") return;
    if (readingRef.current) {
      dirtyRef.current = true;
      return;
    }
    const signal = abortRef.current?.signal;
    if (signal?.aborted) return;

    readingRef.current = true;
    let targetRoomId = preferredRoomId;
    try {
      do {
        dirtyRef.current = false;
        const { available: isAvailable, rooms: nextRooms } = await listRooms({
          projectId: projectId || undefined,
          includeClosed: false,
          signal,
        });
        if (!mountedRef.current || signal?.aborted) return;
        if (!isAvailable) {
          setAvailable((prev) => (prev ? false : prev));
          return;
        }
        setAvailable((prev) => (prev ? prev : true));
        setRooms((prev) => (prev.length === 0 && nextRooms.length === 0 ? prev : nextRooms));

        const wanted = targetRoomId
          || (nextRooms.some((r) => r.room_id === selectedIdRef.current) ? selectedIdRef.current : "")
          || (sessionId ? nextRooms.find((r) => r.lead_session_id === sessionId)?.room_id : undefined)
          || nextRooms[0]?.room_id
          || "";
        targetRoomId = undefined;

        if (wanted !== selectedIdRef.current) {
          selectedIdRef.current = wanted;
          setSelectedRoomId(wanted);
        }
        if (!wanted) {
          setActiveRoom((prev) => (prev === null ? prev : null));
        } else {
          const detail = await fetchRoomDetail(wanted, 50, signal);
          if (!mountedRef.current || signal?.aborted) return;
          if (selectedIdRef.current === wanted) {
            setActiveRoom(detail);
          }
        }
      } while (dirtyRef.current && mountedRef.current && !signal?.aborted);
    } catch {
      // Degrade silently when `/api/rooms` is unavailable (404 / aborted / offline).
      if (mountedRef.current && !signal?.aborted) {
        setAvailable((prev) => (prev ? false : prev));
      }
    } finally {
      readingRef.current = false;
    }
  }, [projectId, sessionId]);

  // Initial load + active lifecycle AbortController & WS/visibility listeners.
  useEffect(() => {
    if (!active) return;
    const abort = new AbortController();
    abortRef.current = abort;
    readingRef.current = false;
    dirtyRef.current = false;

    const runInitial = async () => {
      await Promise.resolve();
      if (!abort.signal.aborted) {
        await refresh();
      }
    };
    void runInitial();

    let timer = 0;
    const scheduleRefresh = () => {
      if (typeof document !== "undefined" && document.hidden) return;
      if (timer || abort.signal.aborted) return;
      timer = window.setTimeout(() => {
        timer = 0;
        if (!abort.signal.aborted) void refresh();
      }, WS_COALESCE_MS);
    };
    const onWsMessage = (event: Event) => {
      const detail = (event as CustomEvent<WsEnvelopeDetail>).detail;
      if (detail?.type === "room_message_posted" || detail?.type === "room_updated") {
        scheduleRefresh();
      }
    };
    const onVisibility = () => {
      if (typeof document !== "undefined" && !document.hidden && !abort.signal.aborted) {
        void refresh();
      }
    };
    if (typeof window !== "undefined") {
      window.addEventListener("op:ws-message", onWsMessage);
      document.addEventListener("visibilitychange", onVisibility);
    }

    return () => {
      abort.abort();
      if (abortRef.current === abort) abortRef.current = null;
      if (timer) window.clearTimeout(timer);
      if (typeof window !== "undefined") {
        window.removeEventListener("op:ws-message", onWsMessage);
        document.removeEventListener("visibilitychange", onVisibility);
      }
    };
  }, [active, refresh]);

  // Fetch room detail immediately when the user switches the room selector.
  useEffect(() => {
    if (!active || !selectedRoomId || typeof fetch !== "function") return;
    const abort = new AbortController();
    void fetchRoomDetail(selectedRoomId, 50, abort.signal)
      .then((detail) => {
        if (!abort.signal.aborted && mountedRef.current && detail) setActiveRoom(detail);
      })
      .catch(() => { /* quiet fallback */ });
    return () => {
      abort.abort();
    };
  }, [active, selectedRoomId]);

  const runMutation = useCallback(async <T,>(key: string, fn: () => Promise<T>): Promise<T | null> => {
    setBusyAction(key);
    setError(null);
    try {
      return await fn();
    } catch (err) {
      if (mountedRef.current) {
        setError(err instanceof Error ? err.message : String(err));
      }
      return null;
    } finally {
      if (mountedRef.current) setBusyAction(null);
    }
  }, []);

  const handleCreateRoom = useCallback(async (input: CreateRoomInput): Promise<boolean> => {
    const created = await runMutation("create-room", () => createRoom(input));
    if (!created) return false;
    selectedIdRef.current = created.room_id;
    setSelectedRoomId(created.room_id);
    await refresh(created.room_id);
    return true;
  }, [refresh, runMutation]);

  const handleAddMember = useCallback(async (roomId: string, input: AddRoomMemberInput): Promise<boolean> => {
    const res = await runMutation("add-member", () => addRoomMember(roomId, input));
    if (res === null) return false;
    await refresh(roomId);
    return true;
  }, [refresh, runMutation]);

  const handleRemoveMember = useCallback(async (roomId: string, role: string, stopSession = false): Promise<boolean> => {
    const res = await runMutation(`remove:${role}`, () => removeRoomMember(roomId, role, stopSession));
    if (res === null) return false;
    await refresh(roomId);
    return true;
  }, [refresh, runMutation]);

  const handlePostMessage = useCallback(async (roomId: string, input: PostRoomMessageInput): Promise<boolean> => {
    const res = await runMutation("post-message", () => postRoomMessage(roomId, input));
    if (res === null) return false;
    await refresh(roomId);
    return true;
  }, [refresh, runMutation]);

  const handleCreateItem = useCallback(async (roomId: string, input: CreateRoomWorkItemInput): Promise<boolean> => {
    const res = await runMutation("create-item", () => createRoomWorkItem(roomId, input));
    if (res === null) return false;
    await refresh(roomId);
    return true;
  }, [refresh, runMutation]);

  const handleUpdateItem = useCallback(async (
    roomId: string,
    itemId: string,
    input: UpdateRoomWorkItemInput,
  ): Promise<boolean> => {
    const res = await runMutation(`item:${itemId}`, () => updateRoomWorkItem(roomId, itemId, input));
    if (res === null) return false;
    await refresh(roomId);
    return true;
  }, [refresh, runMutation]);

  return {
    available,
    rooms,
    selectedRoomId,
    setSelectedRoomId,
    activeRoom,
    busyAction,
    error,
    clearError: () => setError(null),
    refresh,
    createRoom: handleCreateRoom,
    addMember: handleAddMember,
    removeMember: handleRemoveMember,
    postMessage: handlePostMessage,
    createWorkItem: handleCreateItem,
    updateWorkItem: handleUpdateItem,
  };
}
