// The caches of closed Office documents are removed, those of open ones and of other sites never.
const assert = require("node:assert/strict");
const { EventEmitter } = require("node:events");
const { keepOfficeCachesSmall } = require("../../main/web-views/office-caches");

const office = (name) => `http://host-${name}.office.localhost:18100/office-host.html`;

(async () => {
  const app = new EventEmitter();
  const cleared = [];
  let refuses = false;
  const session = {
    clearStorageData: async (options) => { cleared.push(options); },
    clearData: async (options) => {
      cleared.push(options);
      if (refuses) throw new Error("not now");
    },
  };
  const pages = [];
  const page = (owner) => {
    const contents = Object.assign(new EventEmitter(), {
      session: owner, mainFrame: { framesInSubtree: [{ url: "http://127.0.0.1:18100/chat" }] }, isDestroyed: () => false,
    });
    pages.push(contents);
    app.emit("web-contents-created", {}, contents);
    return contents;
  };
  const open = async (contents, url) => {
    const frame = { url };
    contents.mainFrame.framesInSubtree.push(frame);
    contents.emit("did-frame-navigate", {}, url);
    await new Promise(setImmediate);
    return () => { contents.mainFrame.framesInSubtree = contents.mainFrame.framesInSubtree.filter((one) => one !== frame); };
  };

  await keepOfficeCachesSmall({ app, session, webContents: { getAllWebContents: () => pages } });
  assert.deepEqual(cleared, [{ storages: ["cachestorage"] }], "what earlier runs left goes at start, also after a crash");
  cleared.length = 0;

  const window = page(session);
  const other = page(session);
  const website = page({});
  const closeFirst = await open(window, office("a"));
  await open(other, office("b"));
  await open(website, office("c"));
  await open(window, "https://host-x.office.localhost.example.org/");
  assert.deepEqual(cleared, [], "open documents keep theirs");
  closeFirst();
  // The editor is framed: only this matching mode reaches storage partitioned by the page around it.
  const ofFirst = {
    origins: ["http://host-a.office.localhost:18100"],
    originMatchingMode: "origin-in-all-contexts",
    dataTypes: ["cache", "serviceWorkers"],
  };
  refuses = true;
  const closeFourth = await open(window, office("d"));
  refuses = false;
  await open(window, office("e"));
  assert.deepEqual(cleared, [ofFirst, ofFirst], "what could not be removed is tried again");
  closeFourth();
  await open(window, office("f"));
  assert.deepEqual(cleared[2].origins, ["http://host-d.office.localhost:18100"], "and what was removed is not");
  console.log("office caches: ok");
})().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
