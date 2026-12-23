/** Per-case JUnit records for the offline Harness gate.
 *
 * Node's built-in JUnit report turns an empty describe() into a passing
 * testcase. Count actual test events and drop the synthetic success for
 * a file without tests. A failure carries its error's first line: a file that
 * does not load reports no case, so its last printed error stands in for one.
 */
import { resolve } from "node:path";

function attribute(value) {
  return value.replaceAll("&", "&amp;").replaceAll('"', "&quot;").replaceAll("<", "&lt;")
    // XML 1.0 does not allow the other control characters at all.
    .replace(/[\u0000-\u001f\u007f\ufffe\uffff]+/g, " ");
}

function reason(error, printed) {
  const cause = error?.cause;
  const text = cause instanceof Error || cause?.message
    ? `${cause.name ?? "Error"}: ${cause.message}` : printed ?? String(cause ?? error ?? "");
  return text.split("\n", 1)[0];
}

export default async function* report(source) {
  const printed = new Map();
  yield "<testsuites>\n";
  for await (const { type, data } of source) {
    if (type === "test:stderr") {
      if (/^(?:Uncaught )?\w*Error\b.*: /.test(data.message)) printed.set(resolve(data.file), data.message);
      continue;
    }
    if (type !== "test:pass" && type !== "test:fail") continue;
    const { details, name, file, skip, todo } = data;
    let result = "";
    // A reason may be the empty string.
    if (skip !== undefined || todo !== undefined) result = "<skipped/>";
    else if (type === "test:fail") {
      result = `<failure message="${attribute(reason(details.error, file && printed.get(resolve(file))))}"/>`;
    }
    else if (details.type === "suite" || (file && resolve(name) === resolve(file))) continue;
    else if (details.type !== "test") throw new Error("Unknown Node test event");
    yield `<testcase file="${attribute(file ?? "")}" name="${attribute(name)}">${result}</testcase>\n`;
  }
  yield "</testsuites>\n";
}
