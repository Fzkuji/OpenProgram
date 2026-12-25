import { describe, it, expect } from 'vitest';
import { findAtToken, mentionText } from '../../src/utils/fileCompletions.js';

describe('findAtToken', () => {
  it('returns null when there is no @ before cursor', () => {
    expect(findAtToken('hello world', 5)).toBeNull();
  });

  it('extracts the partial after the @ at cursor', () => {
    const v = 'open @src/scre';
    const r = findAtToken(v, v.length);
    expect(r).toEqual({ start: 5, partial: 'src/scre' });
  });

  it('rejects @ embedded in a word (email-like)', () => {
    const v = 'mail me at foo@bar.com';
    const r = findAtToken(v, v.length);
    expect(r).toBeNull();
  });

  it('handles @ as the cursor position itself', () => {
    const v = 'check @';
    const r = findAtToken(v, v.length);
    expect(r).toEqual({ start: 6, partial: '' });
  });

  it('keeps a quoted path with a space open until its closing quote', () => {
    const open = (v: string) => findAtToken(v, v.length);
    expect(open('see @"My No')).toEqual({ start: 4, partial: 'My No' });
    expect(open('see @"My Notes/a')).toEqual({ start: 4, partial: 'My Notes/a' });
    expect(open('see @"My Notes.md"')).toBeNull();
    expect(open('see @"My Notes.md" and')).toBeNull();
    expect(open('mail"@"x y')).toBeNull();
  });

  it('writes a pick so that it is read whole, and leaves a folder open', () => {
    expect(mentionText({ path: 'src/a.ts', isDir: false })).toBe('@src/a.ts ');
    expect(mentionText({ path: 'src', isDir: true })).toBe('@src/');
    expect(mentionText({ path: 'My Notes.md', isDir: false })).toBe('@"My Notes.md" ');
    expect(mentionText({ path: 'My Notes', isDir: true })).toBe('@"My Notes/');
  });

  it('terminates at whitespace before cursor', () => {
    const v = 'pre @aa bb';
    // Cursor after "bb" — there's whitespace between @aa and bb so we are
    // no longer inside the @-token.
    const r = findAtToken(v, v.length);
    expect(r).toBeNull();
  });
});
