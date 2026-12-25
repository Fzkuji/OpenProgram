// The query client follows the Worker's change notices: the notices of one
// moment send one read per query on screen, however many name it.
import assert from "node:assert/strict";
import { test } from "node:test";
import { QueryObserver } from "@tanstack/react-query";

import { installLoader } from "../_support/load.mjs";

installLoader({
  stubs: {
    "@/lib/net/fetch-client": "export const jsonFetch = async () => ({ items: [] });",
    "@/lib/tabs/navigation/open-session": "export const openSession = () => {};",
  },
});

const { createAppQueryClient, followQueryTopics, QUERY_TOPICS } = await import("../../lib/query-client.ts");
const { dispatchChanged, dispatchReconnected } = await import("../../lib/net/ws/change-bus.ts");
const { PENDING_QUERY_KEY } = await import("../../lib/agents/pending-inbox.ts");

// Until every read that was asked for has answered. A read still out when the
// client is cleared schedules its 30-minute removal afterwards, and that timer
// keeps the test process alive.
async function settle(client) {
  do await new Promise((resolve) => setTimeout(resolve, 5)); while (client.isFetching() > 0);
}

function watched(client, queryKey) {
  const counter = { reads: 0, aborted: 0 };
  const observer = new QueryObserver(client, {
    queryKey,
    queryFn: ({ signal }) => {
      counter.reads += 1;
      signal.addEventListener("abort", () => { counter.aborted += 1; });
      return new Promise((resolve) => setTimeout(() => resolve(counter.reads), 1));
    },
  });
  counter.stop = observer.subscribe(() => {});
  return counter;
}

test("the inbox is a topic of the query client, read under the inbox's own key", () => {
  // A question of a task's agent also changes the board of its project.
  assert.deepEqual(QUERY_TOPICS.inbox, [[...PENDING_QUERY_KEY], ["project-board"]]);
  assert.deepEqual(QUERY_TOPICS.project_board, [["project-board"]]);
});

test("the socket coming back reads each query on screen once, with no read cancelled", async () => {
  const client = createAppQueryClient();
  const stop = followQueryTopics(client);
  const inbox = watched(client, [...PENDING_QUERY_KEY]);
  const status = watched(client, ["models-enabled", "provider-status"]);
  const other = watched(client, ["runs"]);
  await settle(client);
  for (const counter of [inbox, status, other]) counter.reads = 0;
  dispatchReconnected();
  await settle(client);
  for (const counter of [inbox, status, other]) {
    assert.equal(counter.reads, 1);
    assert.equal(counter.aborted, 0);
  }
  for (const counter of [inbox, status, other]) counter.stop();
  stop();
  client.clear();
});

test("topics told together read a query they share once; others are left alone", async () => {
  const client = createAppQueryClient();
  const stop = followQueryTopics(client);
  const status = watched(client, ["models-enabled", "provider-status"]);
  const inbox = watched(client, [...PENDING_QUERY_KEY]);
  await settle(client);
  status.reads = 0;
  inbox.reads = 0;
  dispatchChanged("settings", null);
  dispatchChanged("routing", null);
  await settle(client);
  assert.equal(status.reads, 1);
  assert.equal(inbox.reads, 0);
  dispatchChanged("inbox", null);
  await settle(client);
  assert.equal(inbox.reads, 1);
  status.stop();
  inbox.stop();
  stop();
  client.clear();
});
