/** Which knowledge collections a conversation searches: all the composer needs of them.
 *  The rest, and the words for a refusal, is in collections.ts. */
import { jsonFetch } from "@/lib/net/fetch-client";
import type { Collection } from "./collections";

export const KNOWLEDGE_KEY = "/api/knowledge";
export const KNOWLEDGE_TOPIC = "knowledge";

export type CollectionChoice = Pick<Collection, "id" | "name" | "description" | "status" | "documents" | "everywhere">;
/** What one conversation uses: its own choice, or null for the collections of its project and Agent (`default`). */
export interface CollectionUse { choice: string[] | null; default: string[]; collections: CollectionChoice[] }
export const readUse = (of: { session: string; branch: string; agent: string; project: string }) =>
  jsonFetch<CollectionUse>(`${KNOWLEDGE_KEY}/use?${new URLSearchParams({ session_id: of.session, branch_id: of.branch, agent_id: of.agent, project_id: of.project })}`);
export const chooseCollections = (session: string, branch: string, choice: string[] | null) =>
  jsonFetch<{ choice: string[] | null }>(`${KNOWLEDGE_KEY}/use`, {
    method: "PUT", body: JSON.stringify({ session_id: session, branch_id: branch, choice }),
  });
