/** Finds the texts of the terminal interface that are written in English only. */
import { readFileSync, readdirSync } from 'fs';
import { join, relative } from 'path';
import ts from 'typescript';

export interface Found { file: string; line: number; text: string }

/** Where a single word is something the user reads, and not a name in the program. */
const SHOWN = new Set([
  'title', 'label', 'description', 'hint', 'placeholder', 'footer', 'subtitle', 'empty', 'message', 'note', 'detail',
]);
/** Calls that write into the transcript or raise a sentence for it. */
const SAYS = /(?:^|\.)(?:pushSystem|say|report|toast|fail)$/;

const isWord = (text: string): boolean => /[A-Za-z]{2,}/.test(text);
/** Two words in a row: a sentence, not an identifier, a path or a list of flags. */
const isSentence = (text: string): boolean => /[A-Za-z]{2,}[,.:;!?]? +[A-Za-z]{2,}/.test(text);
/** A command to type, which is the same in every language. */
const isCommand = (text: string): boolean => /^(?:\/[a-z]|openprogram |git )/.test(text);

/** The text of a literal; `…` stands for each value put into it. */
function textOf(node: ts.Node): string | undefined {
  if (ts.isStringLiteral(node) || ts.isNoSubstitutionTemplateLiteral(node) || ts.isJsxText(node)) return node.text.trim();
  if (ts.isTemplateExpression(node)) return (node.head.text + node.templateSpans.map((span) => `…${span.literal.text}`).join('')).trim();
  return undefined;
}

/** The property, attribute or call the value of `node` goes to, through conditions and joined texts. */
function destination(node: ts.Node): ts.Node {
  let at = node.parent;
  while (ts.isConditionalExpression(at) || ts.isBinaryExpression(at) || ts.isParenthesizedExpression(at)
    || ts.isTemplateSpan(at) || ts.isTemplateExpression(at) || ts.isJsxExpression(at)) at = at.parent;
  return at;
}

const isCompared = (node: ts.Node): boolean => {
  const { parent } = node;
  return ts.isCaseClause(parent) || ts.isElementAccessExpression(parent)
    || (ts.isBinaryExpression(parent) && /^[!=]==?$/.test(parent.operatorToken.getText()))
    || (ts.isConditionalExpression(parent) && parent.condition === node);
};

function isRead(node: ts.Node, text: string): boolean {
  if (ts.isJsxText(node)) return isWord(text);
  if (!isWord(text) || isCompared(node) || isCommand(text)) return false;
  if (ts.isPropertyAssignment(node.parent) && node.parent.name === node) return false;
  if (isSentence(text)) return true;
  const to = destination(node);
  if (ts.isJsxElement(to) || ts.isJsxFragment(to)) return true;
  if ((ts.isPropertyAssignment(to) || ts.isJsxAttribute(to)) && SHOWN.has(to.name.getText())) return true;
  return ts.isCallExpression(to) && SAYS.test(to.expression.getText()) && to.arguments[0] !== undefined
    && to.arguments[0].pos <= node.pos && node.end <= to.arguments[0].end;
}

export function untranslated(source: string, file: string): Found[] {
  const tree = ts.createSourceFile(file, source, ts.ScriptTarget.Latest, true, file.endsWith('x') ? ts.ScriptKind.TSX : ts.ScriptKind.TS);
  const found: Found[] = [];
  const visit = (node: ts.Node): void => {
    if (ts.isImportDeclaration(node) || ts.isExportDeclaration(node) || ts.isTypeNode(node)) return;
    if (ts.isCallExpression(node) && (node.expression.getText() === 'tr' || node.expression.getText().startsWith('console.'))) return;
    const text = textOf(node);
    if (text !== undefined && isRead(node, text)) {
      found.push({ file, line: tree.getLineAndCharacterOfPosition(node.getStart()).line + 1, text: text.replace(/\s+/g, ' ') });
    }
    ts.forEachChild(node, visit);
  };
  visit(tree);
  return found;
}

/** `tr` whose second text is missing its Chinese: no Chinese character although the English has a sentence. */
export function halfTranslated(source: string, file: string): Found[] {
  const tree = ts.createSourceFile(file, source, ts.ScriptTarget.Latest, true, file.endsWith('x') ? ts.ScriptKind.TSX : ts.ScriptKind.TS);
  const found: Found[] = [];
  const visit = (node: ts.Node): void => {
    if (ts.isCallExpression(node) && node.expression.getText() === 'tr') {
      const [en, zh] = node.arguments;
      const words = en && textOf(en);
      const own = zh && textOf(zh);
      if (words && isSentence(words) && own !== undefined && !/\p{Script=Han}/u.test(own)) {
        found.push({ file, line: tree.getLineAndCharacterOfPosition(node.getStart()).line + 1, text: words });
      }
    }
    ts.forEachChild(node, visit);
  };
  visit(tree);
  return found;
}

/** The files with texts of the interface: not the renderer, generated code, or tables of names. */
export function interfaceFiles(root: string): Array<{ file: string; source: string }> {
  const skipped = /(?:^|\/)runtime\/|generated|\.d\.ts$|theme\/|utils\/syntax\.ts$|Demo\.tsx$/;
  return readdirSync(root, { recursive: true, withFileTypes: true })
    .filter((entry) => entry.isFile() && /\.tsx?$/.test(entry.name))
    .map((entry) => relative(root, join(entry.parentPath, entry.name)).replaceAll('\\', '/'))
    .filter((file) => !skipped.test(file))
    .sort()
    .map((file) => ({ file, source: readFileSync(join(root, file), 'utf8') }));
}
