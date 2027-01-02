/**
 * HTTP client and shared types for:
 *  1. Standalone Unified Agent Bus MCP wiring (`/api/harnesses/bus-mcp`)
 *  2. Multi-Agent Rooms, Shared Message Board, and Work Items (`/api/rooms/*`)
 */
import { jsonFetch } from "@/lib/net/fetch-client";
import { OPENPROGRAM_HARNESS } from "@/lib/models/harnesses";

export const BUS_MCP_URL = "/api/harnesses/bus-mcp";
export const BUS_MCP_QUERY_KEY = ["harness-bus-mcp"] as const;

export interface BusMcpTarget {
  agent_id: string;
  label: string;
  config_path: string;
  installed: boolean;
  enabled: boolean;
  error?: string | null;
}

export interface BusMcpStatusResponse {
  base_url: string;
  server: string;
  targets: BusMcpTarget[];
}

export interface RoomSummary {
  room_id: string;
  name: string;
  goal?: string | null;
  project_id?: string | null;
  lead_session_id?: string | null;
  status?: string;
  member_count?: number;
  last_seq?: number;
  open_items?: number;
  created_at?: number | string | null;
  updated_at?: number | string | null;
}

export interface RoomMember {
  role: string;
  member_id?: string;
  session_id: string;
  branch_id?: string | null;
  machine_id?: string | null;
  harness?: string | null;
  model?: string | null;
  workdir?: string | null;
  last_read_seq?: number;
  unread_count?: number;
  status?: string;
  busy?: boolean;
  title?: string | null;
}

export interface RoomMessage {
  seq: number;
  sender_role: string;
  sender_session_id?: string | null;
  kind?: string;
  text: string;
  item_id?: string | null;
  mentions?: string[];
  created_at?: number | string | null;
}

export interface RoomWorkItem {
  item_id?: string;
  id?: string;
  title: string;
  description?: string | null;
  owner_role?: string | null;
  status?: string;
  depends_on?: string[];
  result?: string | null;
  error?: string | null;
}

export interface RoomDetail extends RoomSummary {
  members: RoomMember[];
  messages: RoomMessage[];
  items: RoomWorkItem[];
}

export interface CreateRoomInput {
  name: string;
  goal?: string;
  project_id?: string;
  role?: string;
  session_id?: string;
}

export interface AddRoomMemberInput {
  action: "spawn" | "attach";
  role: string;
  session_id?: string;
  branch_id?: string;
  machine_id?: string;
  harness?: string;
  model?: string;
  working_dir?: string;
  isolation?: string;
  brief?: string;
  permission_mode?: string;
}

export interface PostRoomMessageInput {
  text: string;
  kind?: string;
  item_id?: string;
  sender_role?: string;
}

export interface CreateRoomWorkItemInput {
  title: string;
  description?: string;
  owner_role?: string;
  depends_on?: string[];
  skills?: string[];
}

export interface UpdateRoomWorkItemInput {
  action: "claim" | "handoff" | "complete" | "fail" | "heartbeat";
  to_role?: string;
  result?: string;
  error?: string;
  status?: string;
}

/** Map backend harness / bus-wiring target IDs to `AgentMark` canonical IDs. */
export function normalizeHarnessId(raw: string | null | undefined): string {
  const value = (raw ?? "").trim().toLowerCase();
  if (!value || value === "openprogram" || value === "native") return OPENPROGRAM_HARNESS;
  if (value === "claude_code" || value === "claude_desktop" || value === "claude") return "claude-code";
  if (value === "codex_cli") return "codex";
  if (value === "gemini_cli" || value === "gemini") return "gemini-cli";
  if (value === "deepseek_harness" || value === "deepseek") return "deepseek-harness";
  if (value === "agy" || value === "antigravity-app") return "antigravity";
  if (value === "cursor_agent" || value === "cursor-agent") return "cursor";
  return value;
}

export function workItemId(item: RoomWorkItem): string {
  return item.item_id || item.id || item.title;
}

export async function fetchBusMcpStatus(): Promise<BusMcpStatusResponse> {
  return jsonFetch<BusMcpStatusResponse>(BUS_MCP_URL);
}

export async function setBusMcpTargetEnabled(agentId: string, enabled: boolean): Promise<BusMcpTarget> {
  return jsonFetch<BusMcpTarget>(`/api/harnesses/${encodeURIComponent(agentId)}/bus-mcp`, {
    method: "PUT",
    body: JSON.stringify({ enabled }),
  });
}

function unwrapRoomSummary(payload: unknown): RoomSummary | null {
  if (!payload || typeof payload !== "object") return null;
  const record = payload as Record<string, unknown>;
  const candidate = (record.room ?? record.result ?? record) as Record<string, unknown>;
  if (!candidate || typeof candidate !== "object") return null;
  const inner = (candidate.room && typeof candidate.room === "object" ? candidate.room : candidate) as Record<string, unknown>;
  return typeof inner.room_id === "string" ? (inner as unknown as RoomSummary) : null;
}

function normalizeRoomDetail(raw: Record<string, unknown>): RoomDetail {
  return {
    room_id: String(raw.room_id ?? ""),
    name: String(raw.name ?? raw.room_id ?? ""),
    goal: typeof raw.goal === "string" ? raw.goal : "",
    project_id: typeof raw.project_id === "string" ? raw.project_id : "",
    lead_session_id: typeof raw.lead_session_id === "string" ? raw.lead_session_id : "",
    status: typeof raw.status === "string" ? raw.status : "open",
    member_count: typeof raw.member_count === "number" ? raw.member_count : Array.isArray(raw.members) ? raw.members.length : 0,
    last_seq: typeof raw.last_seq === "number" ? raw.last_seq : 0,
    open_items: typeof raw.open_items === "number" ? raw.open_items : 0,
    created_at: typeof raw.created_at === "number" || typeof raw.created_at === "string" ? raw.created_at : null,
    updated_at: typeof raw.updated_at === "number" || typeof raw.updated_at === "string" ? raw.updated_at : null,
    members: Array.isArray(raw.members) ? (raw.members as RoomMember[]) : [],
    messages: Array.isArray(raw.messages) ? (raw.messages as RoomMessage[]) : [],
    items: Array.isArray(raw.items) ? (raw.items as RoomWorkItem[]) : [],
  };
}

export async function listRooms(params?: {
  projectId?: string | null;
  sessionId?: string | null;
  includeClosed?: boolean;
  signal?: AbortSignal;
}): Promise<{ available: boolean; rooms: RoomSummary[] }> {
  const qs = new URLSearchParams();
  if (params?.projectId) qs.set("project_id", params.projectId);
  if (params?.sessionId) qs.set("session_id", params.sessionId);
  qs.set("include_closed", params?.includeClosed ? "true" : "false");
  const data = await jsonFetch<{ rooms?: RoomSummary[] }>(
    `/api/rooms?${qs.toString()}`,
    params?.signal ? { signal: params.signal } : undefined,
  );
  if (!Array.isArray(data?.rooms)) return { available: false, rooms: [] };
  return { available: true, rooms: data.rooms };
}

export async function fetchRoomDetail(
  roomId: string,
  messageLimit = 50,
  signal?: AbortSignal,
): Promise<RoomDetail | null> {
  const data = await jsonFetch<{ room?: Record<string, unknown> }>(
    `/api/rooms/${encodeURIComponent(roomId)}?message_limit=${messageLimit}`,
    signal ? { signal } : undefined,
  );
  const raw = (data?.room ?? data) as Record<string, unknown> | undefined;
  if (!raw || typeof raw.room_id !== "string") return null;
  return normalizeRoomDetail(raw);
}

export async function createRoom(input: CreateRoomInput): Promise<RoomSummary | null> {
  const res = await jsonFetch<unknown>("/api/rooms", {
    method: "POST",
    body: JSON.stringify(input),
  });
  return unwrapRoomSummary(res);
}

export async function addRoomMember(roomId: string, input: AddRoomMemberInput): Promise<unknown> {
  return jsonFetch<unknown>(`/api/rooms/${encodeURIComponent(roomId)}/members`, {
    method: "POST",
    body: JSON.stringify(input),
  });
}

export async function removeRoomMember(roomId: string, role: string, stopSession = false): Promise<unknown> {
  const cleanRole = role.replace(/^@+/, "");
  return jsonFetch<unknown>(
    `/api/rooms/${encodeURIComponent(roomId)}/members/${encodeURIComponent(cleanRole)}?stop_session=${stopSession ? "true" : "false"}`,
    { method: "DELETE" },
  );
}

export async function postRoomMessage(roomId: string, input: PostRoomMessageInput): Promise<unknown> {
  return jsonFetch<unknown>(`/api/rooms/${encodeURIComponent(roomId)}/messages`, {
    method: "POST",
    body: JSON.stringify(input),
  });
}

export async function createRoomWorkItem(roomId: string, input: CreateRoomWorkItemInput): Promise<unknown> {
  return jsonFetch<unknown>(`/api/rooms/${encodeURIComponent(roomId)}/items`, {
    method: "POST",
    body: JSON.stringify(input),
  });
}

export async function updateRoomWorkItem(
  roomId: string,
  itemId: string,
  input: UpdateRoomWorkItemInput,
): Promise<unknown> {
  return jsonFetch<unknown>(
    `/api/rooms/${encodeURIComponent(roomId)}/items/${encodeURIComponent(itemId)}`,
    {
      method: "PATCH",
      body: JSON.stringify(input),
    },
  );
}
