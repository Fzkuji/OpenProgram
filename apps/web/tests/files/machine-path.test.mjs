// A file changed on a WSL distribution or an SSH host is shown with the path its machine names it by.
import assert from "node:assert/strict";
import { test } from "node:test";

import { pathOnItsMachine } from "../../lib/files/machine-path.ts";

test("the machine of a recorded path is left out", () => {
  assert.equal(pathOnItsMachine("machine://box/home/me/a b.txt"), "/home/me/a b.txt");
  assert.equal(pathOnItsMachine("/home/me/a.txt"), "/home/me/a.txt");
  assert.equal(pathOnItsMachine("C:\\work\\a.txt"), "C:\\work\\a.txt");
  assert.equal(pathOnItsMachine("mesh://peer/home/me/a.txt"), "mesh://peer/home/me/a.txt");
});
