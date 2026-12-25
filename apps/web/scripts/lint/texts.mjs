/**
 * Finds the texts that are written in one language only. The web's lint rule
 * words/one-language, the terminal's tests/rendering/translation.test.ts and
 * the desktop App's tests/check-texts.js ask it
 * (docs/reference/design/ui/reader-language.html).
 *
 * A text has its Chinese beside it: as the next argument or the next element
 * of a list, as `zh`, `titleZh` or `title_zh` of the same object, or in the
 * other branch of a condition. One that is the same in every language has a
 * comment with the reason on its line or the line above:
 * `// one language: a product's name`, or once for a whole file:
 * `// one language in this file: names of browsers`.
 */
import ts from "typescript";

/** Attributes and properties whose text a person reads. */
const SHOWN_NAMES = new Set([
  "aria-label", "ariaLabel", "aria-description", "aria-roledescription", "aria-valuetext", "data-tip", "title", "label",
  "placeholder", "description", "alt", "hint", "subtitle", "footer", "empty", "message", "note", "detail", "error", "warning",
  "toolTip", "buttons",
]);
/** Calls that show what they are given. */
const SHOWN_CALLS = /(?:^|\.)(?:showToast|toast|pushSystem|askToDelete|confirm|alert|setNotice|setControlNotice|setError|setReason|errorDetailText|showErrorBox|setToolTip)$/;
/** Calls that choose between their arguments by the reader's language. */
const CHOOSES = /(?:^|\.)(?:text|tr|say|translateText)$/;

const HAN = /\p{Script=Han}/u;
const isWord = (text) => /[A-Za-z]{2,}/.test(text);
/** Two words in a row: a sentence, not an identifier, a path or a list of flags. */
const isSentence = (text) => /[A-Za-z]{2,}[,.:;!?]? +[A-Za-z]{2,}/.test(text);
/** A command to type, which is the same in every language. */
const isCommand = (text) => /^(?:\/[a-z]|openprogram |git )/.test(text);
/** The same in every language: an identifier, a path, a key, a unit, a status, markup. */
const isCode = (text) => /[<>{}=]|\(--/.test(text) || !/[a-z]/.test(text) || /^(?:Esc|Enter|Tab|… ms)$/.test(text)
  || (/^[\w.\-/:@*|+#~$&;…%()]+$/.test(text) && !/^[A-Z][a-z]+(?:…|\.\.\.|[.!?])?$/.test(text));

/** The text of a literal; `…` stands for each value put into it. */
function textOf(node) {
  if (ts.isStringLiteral(node) || ts.isNoSubstitutionTemplateLiteral(node) || ts.isJsxText(node)) return node.text.trim();
  if (ts.isTemplateExpression(node)) return (node.head.text + node.templateSpans.map((span) => `…${span.literal.text}`).join("")).trim();
  return undefined;
}

/** Whether the value of `node` goes on through `parent`: a condition, a join, a cast, a list. */
const passes = (parent) => ts.isConditionalExpression(parent) || ts.isBinaryExpression(parent) || ts.isParenthesizedExpression(parent)
  || ts.isTemplateSpan(parent) || ts.isTemplateExpression(parent) || ts.isJsxExpression(parent) || ts.isAsExpression(parent)
  || ts.isArrayLiteralExpression(parent);

/** The property, attribute, element or call the value of `node` goes to. */
function destination(node) {
  let at = node.parent;
  while (passes(at)) at = at.parent;
  return at;
}

const isCompared = (node) => {
  const { parent } = node;
  return ts.isCaseClause(parent) || ts.isElementAccessExpression(parent)
    || (ts.isBinaryExpression(parent) && /^[!=]==?$/.test(parent.operatorToken.getText()))
    || (ts.isConditionalExpression(parent) && parent.condition === node);
};

/** Whether `node` writes Chinese. A call does when its first argument does, so a pair in both languages is none. */
function isChinese(node) {
  if (!node) return false;
  if (ts.isCallExpression(node)) return isChinese(node.arguments[0]) || isChinese(node.expression);
  const text = ts.isTemplateHead(node) || ts.isTemplateMiddle(node) || ts.isTemplateTail(node) ? node.text : textOf(node);
  return HAN.test(text ?? "") || Boolean(ts.forEachChild(node, isChinese));
}

const nameOf = (property) => property.name?.getText().replace(/["']/g, "") ?? "";

/** Whether the Chinese of `node` stands beside it, or beside what holds it. */
function hasChinese(node) {
  for (let low = node, at = node.parent; at && !ts.isStatement(at) && !ts.isFunctionLike(at) && !ts.isJsxElement(at); low = at, at = at.parent) {
    if (ts.isConditionalExpression(at) && at.condition !== low) {
      if (isChinese(at.whenTrue === low ? at.whenFalse : at.whenTrue)) return true;
    } else if (ts.isArrayLiteralExpression(at)) {
      if (isChinese(at.elements[at.elements.indexOf(low) + 1])) return true;
    } else if (ts.isObjectLiteralExpression(at)) {
      const own = nameOf(low);
      if (at.properties.some((each) => ["zh", `${own}Zh`, `${own}_zh`].includes(nameOf(each)))) return true;
    } else if (ts.isCallExpression(at) && at.arguments.includes(low)) {
      const callee = at.expression.getText();
      const next = at.arguments[at.arguments.indexOf(low) + 1];
      if (CHOOSES.test(callee) && at.arguments[0] !== low) return true;
      if (CHOOSES.test(callee) && next) return isChinese(next) || !isSentence(textOf(node)) || textOf(next) === undefined;
      if (!SHOWN_CALLS.test(callee) && isChinese(next)) return true;
    }
  }
  return false;
}

/** Whether the text goes to a place a person reads. */
function isShown(node) {
  if (ts.isJsxText(node)) return true;
  const to = destination(node);
  if (ts.isJsxElement(to) || ts.isJsxFragment(to)) return true;
  if (ts.isPropertyAssignment(to) || ts.isJsxAttribute(to)) return SHOWN_NAMES.has(nameOf(to));
  return ts.isCallExpression(to) && SHOWN_CALLS.test(to.expression.getText());
}

/**
 * Every text of `source` without its Chinese: a sentence anywhere, a word
 * where a person reads it. `shown` marks those that certainly reach a person.
 * `line` counts from 1.
 */
export function untranslated(source, file) {
  if (/one language in this file: \S/.test(source)) return [];
  const tree = ts.createSourceFile(file, source, ts.ScriptTarget.Latest, true,
    /\.[jt]sx$/.test(file) ? ts.ScriptKind.TSX : /\.tsx?$/.test(file) ? ts.ScriptKind.TS : ts.ScriptKind.JS);
  const lines = source.split("\n");
  const found = [];
  const visit = (node) => {
    if (ts.isImportDeclaration(node) || ts.isExportDeclaration(node) || ts.isTypeNode(node) || ts.isTaggedTemplateExpression(node)) return;
    if (ts.isCallExpression(node) && node.expression.getText().startsWith("console.")) return;
    const text = textOf(node);
    const isName = ts.isPropertyAssignment(node.parent ?? node) && node.parent.name === node;
    if (text !== undefined && isWord(text) && !HAN.test(text) && !isName && !isCompared(node) && !isCommand(text)) {
      const shown = isShown(node);
      if ((shown || isSentence(text)) && !hasChinese(node)) {
        const { line, character } = tree.getLineAndCharacterOfPosition(node.getStart());
        if (![line, line - 1].some((at) => /one language: \S/.test(lines[at] ?? ""))) {
          found.push({ file, line: line + 1, column: character, text: text.replace(/\s+/g, " "), shown: shown && !isCode(text) });
        }
      }
    }
    ts.forEachChild(node, visit);
  };
  visit(tree);
  return found;
}
