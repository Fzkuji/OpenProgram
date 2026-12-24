import assert from "node:assert/strict";
import test, { mock } from "node:test";
import { installLoader } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";

installLoader({ stubs: {
  "@/lib/net/ws/ws-request": "export const wsRequest = (action, payload) => new Promise(resolve => globalThis.__asked.push({ action, payload, resolve }));",
} });
installDom();

const { createElement } = await import("react");
const { useProjectFileSearch } = await import("../../lib/files/use-project-file-search.ts");

let last;
function Probe({ project = "p", query }) {
  last = useProjectFileSearch(project, query, true, { folders: true });
  return null;
}

test("the pickers tell a search that runs, one without a result and one that failed apart", async () => {
  mock.timers.enable({ apis: ["setTimeout"] });
  globalThis.__asked = [];
  const view = await render(createElement(Probe, { query: "" }));
  const type = async (query, project) => { await view.rerender(createElement(Probe, { query, project })); await view.act(() => mock.timers.tick(150)); };
  const answer = (reply) => view.act(async () => { const asked = globalThis.__asked.at(-1); asked.resolve(reply && { ...asked.payload, ...reply }); });
  const shown = () => [last.searching, last.empty, last.problem?.code ?? null, last.results];
  try {
    assert.deepEqual(shown(), [false, false, null, []], "nothing is typed: neither searching nor empty");
    await type("ma");
    assert.deepEqual(shown(), [true, false, null, []]);
    await answer({ results: [{ path: "src/main.py", name: "main.py", type: "file" }, { path: "src/ma", name: "ma", type: "dir" }] });
    assert.deepEqual(shown(), [false, false, null, ["src/main.py", "src/ma/"]]);
    await type("maz");
    // The rows stay, and ``searching`` tells that Enter would take one of another query.
    assert.deepEqual(shown(), [true, false, null, ["src/main.py", "src/ma/"]]);
    await answer({ results: [] });
    assert.deepEqual(shown(), [false, true, null, []]);
    await type("maz.py");
    await answer({ error_code: "LIMIT_EXCEEDED", error: "x" });
    assert.deepEqual(shown(), [false, false, "LIMIT_EXCEEDED", []]);
    assert.equal(last.offerPath, "maz.py");
    await type("b");
    await answer(null);
    assert.equal(last.problem.code, "NO_REPLY");
    await type("b", "other");
    assert.deepEqual(shown(), [true, false, null, []], "another project's answer is not this one's");
    const scopes = new Set(globalThis.__asked.map(({ payload }) => payload.search_scope));
    assert.equal(scopes.size, 1, "a newer query ends the one before");
  } finally {
    mock.timers.reset();
    await view.unmount();
  }
});
