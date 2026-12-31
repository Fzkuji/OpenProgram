import assert from "node:assert/strict";
import test from "node:test";

const { codeSpanPath, imageSrcPath, linkHrefPath, localPathHref, isAppRoute, relativeTo, fileName, locationLine, mediaKindForPath } = await import("../../../lib/files/prose-file-paths.ts");

test("a code span that names a file becomes a path to ask about", () => {
  assert.equal(codeSpanPath("exports/plan.pptx"), "exports/plan.pptx");
  assert.equal(codeSpanPath("/Users/me/Q3 Deck/plan.pptx"), "/Users/me/Q3 Deck/plan.pptx");
  assert.equal(codeSpanPath("~/Desktop/report.docx"), "~/Desktop/report.docx");
  assert.equal(codeSpanPath("report.pdf"), "report.pdf");
  assert.equal(codeSpanPath("src/app.py:12"), "src/app.py", "an editor location is not part of the name");
  assert.equal(codeSpanPath("src/app.py:12:4"), "src/app.py");
  assert.equal(codeSpanPath("file:///tmp/out.xlsx"), "/tmp/out.xlsx");
});

test("code that only looks like a word stays code, while folder paths with trailing slashes are candidates", () => {
  for (const value of ["npm run build", "useState", "x = 1", "a|b", "$HOME/x", "/", "./", "../", "..", "C:\\", "C:/", "https://example.com/a.pdf", "foo()", "*.pptx", "line one\nline two", "a.b c"]) {
    assert.equal(codeSpanPath(value), null, value);
  }
  assert.equal(codeSpanPath("src/"), "src/");
  assert.equal(codeSpanPath("/Users/me/2026-12-30_RAP_Appointment/"), "/Users/me/2026-12-30_RAP_Appointment/");
  assert.equal(linkHrefPath("/Users/me/My%20Folder/"), "/Users/me/My Folder/");
  assert.equal(localPathHref("/Users/me/My%20Folder/"), "/Users/me/My Folder/");
  assert.equal(linkHrefPath("/settings/"), null);
  assert.equal(imageSrcPath("/Users/me/My%20Folder/"), null);
});

test("a markdown link to a local path is a file; web addresses and app pages are not", () => {
  assert.equal(linkHrefPath("/Users/me/out/plan.pptx"), "/Users/me/out/plan.pptx");
  assert.equal(linkHrefPath("/Users/me/out/Q3%20plan.pptx:3"), "/Users/me/out/Q3 plan.pptx");
  assert.equal(linkHrefPath("exports/plan.pptx"), "exports/plan.pptx");
  assert.equal(linkHrefPath("file:///tmp/a.pdf"), "/tmp/a.pdf");
  for (const href of ["https://example.com/a.pdf", "mailto:a@b.c", "#note", "//cdn/x.js", "/s/s-37d993#m-6c0a98", "/settings/providers", "/chat"]) {
    assert.equal(linkHrefPath(href), null, href);
  }
});

test("only an href that can name nothing but a local file is held back on click", () => {
  assert.equal(localPathHref("/Users/me/out/plan.pptx"), "/Users/me/out/plan.pptx");
  assert.equal(localPathHref("~/Desktop/report.docx"), "~/Desktop/report.docx");
  assert.equal(localPathHref("./notes/plan.md"), "./notes/plan.md");
  assert.equal(localPathHref("../plan.md"), "../plan.md");
  assert.equal(localPathHref("file:///tmp/a.pdf"), "/tmp/a.pdf");
  assert.equal(localPathHref("C:\\Users\\me\\plan.pptx"), "C:\\Users\\me\\plan.pptx");
  assert.equal(localPathHref("C:/Users/me/plan.pptx"), "C:/Users/me/plan.pptx");
  // A web address without its scheme, or a bare relative name, may be a
  // file only once the worker says so; until then it stays a link.
  for (const href of ["docs.example.ai", "example.com/path", "www.example.com", "notes/plan.md", "plan.pptx",
    "https://example.com/a.pdf", "//cdn/x.js", "/settings", "/s/s-1#m-2", "#note", "mailto:a@b.c"]) {
    assert.equal(localPathHref(href), null, href);
  }
});

test("a bare href is still asked about, a drive is a path, a scheme is not", () => {
  assert.equal(linkHrefPath("docs.example.ai"), "docs.example.ai", "asked about, never assumed");
  assert.equal(linkHrefPath("C:/Users/me/plan.pptx"), "C:/Users/me/plan.pptx");
  assert.equal(codeSpanPath("C:\\out\\plan.pptx"), "C:\\out\\plan.pptx");
  assert.equal(linkHrefPath("ftp:/x/a.pdf"), null);
});

test("app routes are told apart by their first segment", () => {
  assert.equal(isAppRoute("/s/abc"), true);
  assert.equal(isAppRoute("/projects"), true);
  assert.equal(isAppRoute("/Users/me/projects/a.md"), false);
  assert.equal(isAppRoute("projects/a.md"), false);
});

test("relative path and name of an absolute path", () => {
  assert.equal(relativeTo("/work/repo/docs/a.md", "/work/repo/"), "docs/a.md");
  assert.equal(relativeTo("/work/other/a.md", "/work/repo"), null);
  assert.equal(relativeTo("/work/repo/a.md", null), null);
  assert.equal(fileName("/work/repo/docs/a.md"), "a.md");
});

test("an editor location names its line", () => {
  assert.equal(locationLine("src/app.py:12"), 12);
  assert.equal(locationLine("src/app.py:12:4"), 12);
  assert.equal(locationLine("/work/app.py#L10-L20"), 10);
  assert.equal(locationLine("C:\\work\\app.py"), undefined);
  assert.equal(locationLine("src/app.py"), undefined);
});

test("sandbox: local paths are accepted while remote/unsafe sandbox forms are rejected", () => {
  assert.equal(localPathHref("sandbox:/Users/me/out/ASA-CityU.pptx"), "/Users/me/out/ASA-CityU.pptx");
  assert.equal(localPathHref("sandbox:///Users/me/a.pdf"), "/Users/me/a.pdf");
  assert.equal(localPathHref("sandbox://localhost/Users/me/a.pdf"), "/Users/me/a.pdf");
  assert.equal(localPathHref("sandbox:/C:/Users/me/a.pdf"), "C:/Users/me/a.pdf");
  assert.equal(linkHrefPath("sandbox:/Users/me/My%20File.pptx"), "/Users/me/My File.pptx");
  for (const href of [
    "sandbox://evil.com/a.pdf",
    "sandbox:////evil.com/a.pdf",
    "sandbox://localhost//evil.com/a.pdf",
    "sandbox://localhost/%2Fevil.com/a.pdf",
    "file://localhost//evil.com/a.pdf",
    "file://localhost/%2Fevil.com/a.pdf",
    "sandbox:javascript:alert(1)",
    "sandbox:data:text/html,x",
  ]) {
    assert.equal(localPathHref(href), null, href);
    assert.equal(linkHrefPath(href), null, href);
  }
});

test("mediaKindForPath detects video and audio extensions ignoring query strings and fragments", () => {
  for (const p of ["/a/b.mp4", "x.MOV", "https://e.test/v.webm?k=1#t=2", "clip.m4v", "out.ogv"]) {
    assert.equal(mediaKindForPath(p), "video", p);
  }
  for (const p of ["/a/b.mp3", "x.WAV", "https://e.test/a.m4a?k=1", "voice.ogg", "t.flac", "c.aac"]) {
    assert.equal(mediaKindForPath(p), "audio", p);
  }
  for (const p of ["/a/b.png", "/a/b.pdf", "noext", ".mp4"]) {
    assert.equal(mediaKindForPath(p), null, p);
  }
});
