import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import test from "node:test";
import { fileURLToPath } from "node:url";

// The check's lists name files with "/", and Windows separates with "\\".
test("the design token check exempts the files it lists on every system", () => {
  const script = fileURLToPath(new URL("../../scripts/ui/check-design-tokens.mjs", import.meta.url));
  const { stderr } = spawnSync(process.execPath, ["--no-warnings", script], { encoding: "utf8" });
  assert.doesNotMatch(stderr, /app[\\/]fonts\.ts|app[\\/]globals\.css|code-rain-style\.css|raster-editor\.ts/);
});
