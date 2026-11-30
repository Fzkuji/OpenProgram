import assert from 'node:assert/strict';
import test from 'node:test';
import { Marked } from 'marked';
import { proseMarkdown } from '../../../lib/markdown/prose.ts';
import { localPathHref } from '../../../lib/files/prose-file-paths.ts';

const md = new Marked(...proseMarkdown);

test('a Codex file citation is a link to the file, named by its file name', () => {
  const path = '/Users/me/Library/Containers/x/temp/drag/Monzo_Proof_Of_Account_Ownership_2026.pdf';
  const out = md.parse(`另外还要上传护照。\n\n:codex-file-citation{path="${path}" purpose="source"}`);
  assert.doesNotMatch(out, /codex-file-citation/);
  const href = /href="([^"]+)"/.exec(out)?.[1];
  assert.equal(localPathHref(href), path);
  assert.match(out, />Monzo_Proof_Of_Account_Ownership_2026\.pdf<\/a>/);
  assert.match(md.parseInline(`see :codex-file-citation{path="/a b/c.md"} here`), /^see <a href="[^"]+">c\.md<\/a> here$/);
});

test('a code comment shows its title, body and a link to the lines', () => {
  const out = md.parse('::code-comment{title="[P2] Off-by-one" body="Loop runs past \\"end\\"." file="/w/foo.ts" start=10 end=11 priority=2}\n');
  assert.match(out, /<strong>\[P2\] Off-by-one<\/strong> Loop runs past &quot;end&quot;\./);
  assert.match(out, />foo\.ts:10-11<\/a>/);
});

test('other line directives show their title or nothing; ordinary text is untouched', () => {
  assert.equal(md.parse('::browser-complete{title="Checked account access"}\n').trim(), '<p>Checked account access</p>');
  assert.equal(md.parse('a\n\n::created-thread{id="t1"}\n\nb').replace(/\s+/g, ''), '<p>a</p><p>b</p>');
  assert.equal(md.parseInline('ratio a:b{c} stays'), 'ratio a:b{c} stays');
  assert.equal(md.parse('`::code-comment{title="x"}`').trim(), '<p><code>::code-comment{title=&quot;x&quot;}</code></p>');
});

test('the lines around a directive stay as they were', () => {
  const out = md.parse('PDF 21 KB。\n:codex-file-citation{path="/a/b c.pdf"}\n::browser-complete{title="Done"}\nnext');
  assert.equal(out.replace(/\n/g, ''), '<p>PDF 21 KB。<a href="/a/b%20c.pdf">b c.pdf</a></p><p>Done</p><p>next</p>');
});
