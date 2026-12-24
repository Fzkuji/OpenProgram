import assert from "node:assert/strict";
import { test } from "node:test";

import { projectGroups } from "../../lib/projects/project-groups.ts";

const projects = [
  { id: "default", name: "Home", path: "/home/tester", is_default: true },
  { id: "zeta", name: "Zeta", path: "/tmp/zeta", is_default: false },
  { id: "alpha", name: "Alpha", path: "/tmp/alpha", is_default: false },
  { id: "empty", name: "Empty", path: "/tmp/empty", is_default: false },
];
const sessions = [
  { id: "unnamed", title: "Names no project" },
  { id: "alpha-chat", title: "Alpha chat", project_id: "alpha" },
  { id: "zeta-chat", title: "Zeta chat", project_id: "zeta" },
  { id: "left", title: "Its project is gone", project_id: "deleted" },
];
const shape = (groups) => groups.map((group) => [group.key, group.items.map((item) => item.id)]);

test("a chat stands in the project its row names, in the default one when that is none or gone, and empty groups stay hidden", () => {
  assert.deepEqual(shape(projectGroups(projects, sessions)), [
    ["default", ["unnamed", "left"]],
    ["alpha", ["alpha-chat"]],
    ["zeta", ["zeta-chat"]],
  ]);
});

test("a filtered list keeps only the groups that still have chats", () => {
  assert.deepEqual(projectGroups(projects, [sessions[1]]).map((group) => group.key), ["alpha"]);
  assert.deepEqual(projectGroups(projects, []), []);
});

test("grouping does not reorder the registry it was given", () => {
  projectGroups(projects, sessions);
  assert.deepEqual(projects.map((project) => project.id), ["default", "zeta", "alpha", "empty"]);
});
