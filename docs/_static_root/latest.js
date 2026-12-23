// Opens the newest release's file for a fixed name such as
// latest.html?OpenProgram-mac-arm64.dmg. A release uploads each file once,
// under its versioned name (OpenProgram-1.3.0-mac-arm64.dmg, or with
// -unsigned), so the name is found in the newest release's file list. Anything
// else, or no answer, opens the newest release's page instead. The published
// site's own links name the file directly (scripts/docs_site/resolve_downloads.py);
// this serves the READMEs, links kept from elsewhere, the App's copy of the
// documentation and files the release did not have when the site was published.
// Kept external so it runs under a script-src 'self' policy.
(() => {
  const repository = "Fzkuji/OpenProgram";
  const releasePage = `https://github.com/${repository}/releases/latest`;
  const names = [
    "OpenProgram-mac-arm64.dmg",
    "OpenProgram-mac-x64.dmg",
    "OpenProgram-win-x64.exe",
    "OpenProgram-win-arm64.exe",
    "OpenProgram-linux-amd64.deb",
    "OpenProgram-linux-x86_64.AppImage",
    "OpenProgram-linux-arm64.deb",
    "OpenProgram-linux-arm64.AppImage",
  ];
  const fallback = () => location.replace(releasePage);
  // The browser stays on this page while the file downloads.
  const start = (url) => {
    const page = globalThis.document;
    if (page) {
      page.documentElement.dataset.started = "";
      for (const link of page.querySelectorAll("a[data-file]")) link.href = url;
    }
    location.replace(url);
  };
  if (globalThis.document && navigator.language.toLowerCase().startsWith("zh")) document.documentElement.lang = "zh";
  let wanted = "";
  try {
    wanted = decodeURIComponent((location.search || location.hash).slice(1));
  } catch (_error) {
    // A malformed name is just not one of ours.
  }
  if (!names.includes(wanted)) {
    fallback();
    return;
  }
  const rest = wanted.slice("OpenProgram-".length);
  const dot = rest.lastIndexOf(".");
  const stem = rest.slice(0, dot);
  const extension = rest.slice(dot + 1);
  const signed = new RegExp(`^OpenProgram-\\d+\\.\\d+\\.\\d+-${stem}\\.${extension}$`);
  const unsigned = new RegExp(`^OpenProgram-\\d+\\.\\d+\\.\\d+-${stem}-unsigned\\.${extension}$`);
  const prefix = `https://github.com/${repository}/releases/download/`;
  const find = (release) => {
    const assets = Array.isArray(release.assets) ? release.assets : [];
    const asset = assets.find((item) => signed.test(item.name)) || assets.find((item) => unsigned.test(item.name));
    const url = asset && String(asset.browser_download_url || "");
    return url && url.startsWith(prefix) ? url : "";
  };
  const ask = (source) =>
    fetch(source, { headers: { Accept: "application/vnd.github+json" } })
      .then((response) => (response.ok ? response.json() : Promise.reject(new Error(String(response.status)))))
      .then(find);
  // GitHub's list is never behind, but an address may ask for it only 60 times
  // an hour; then the list the site was published with answers.
  ask(`https://api.github.com/repos/${repository}/releases/latest`)
    .catch(() => ask("newest-release.json"))
    .then((url) => (url ? start(url) : fallback()))
    .catch(fallback);
})();
