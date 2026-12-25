/** What a search of files says when it did not cover everything, or failed.
 *  The codes are those of `/api/file-search` (`incomplete`) and of the
 *  `project_file_search` and `project_text_search` replies (`error_code`). */

/** A folder of 200,000 files takes the Worker several seconds. */
export const FILE_SEARCH_WAIT_MS = 60_000;

export interface SearchProblem {
  code: string;
  /** The Worker's own words: why a machine cannot be reached, what is wrong with a pattern. */
  detail?: string | null;
}

export function searchProblemText(text: (en: string, zh: string) => string, { code, detail }: SearchProblem): string {
  switch (code) {
    case "LIMIT_EXCEEDED":
      return text("This folder has more than 200,000 files, so not all were searched. Type the path, or search in a subfolder.",
        "此文件夹超过 200,000 个文件，未全部搜索。可以直接输入路径，或在子文件夹中搜索。");
    case "TIMEOUT":
      return text("This folder takes too long to read, so not all files were searched. Type the path, or search in a subfolder.",
        "读取此文件夹耗时过长，未搜索全部文件。可以直接输入路径，或在子文件夹中搜索。");
    case "UNREACHABLE":
      return `${text("The machine with this folder cannot be reached.", "无法连接此文件夹所在的机器。")}${detail ? ` ${detail}` : ""}`;
    case "NOT_FOUND":
      return text("This folder is no longer there.", "此文件夹已不存在。");
    case "PERMISSION":
      return text("OpenProgram may not read this folder.", "OpenProgram 没有读取此文件夹的权限。");
    case "INVALID_PATTERN":
      return `${text("This is not a valid regular expression.", "正则表达式无效。")}${detail ? ` ${detail}` : ""}`;
    case "NO_REPLY":
      return text("OpenProgram did not answer in time. Change the search to try again.", "OpenProgram 未及时响应。修改搜索内容即可重试。");
    default:
      return `${text("Search failed.", "搜索失败。")}${detail ? ` ${detail}` : ""}`;
  }
}
