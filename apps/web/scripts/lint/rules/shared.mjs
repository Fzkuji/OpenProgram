/** The helper the performance lint rules share. */

/** Whether a `<tag>: <reason>` comment sits on a line from `fromLine - 1`
 *  through `node`'s own line. The reason must say something. */
export function hasReasonComment(sourceCode, node, tag, fromLine = node.loc.start.line) {
  const pattern = new RegExp(`\\b${tag}:\\s*\\S`);
  const last = node.loc.start.line;
  return sourceCode.getAllComments().some((comment) =>
    comment.loc.end.line >= fromLine - 1 && comment.loc.start.line <= last && pattern.test(comment.value));
}
