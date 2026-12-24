// What a refusal of GitHub, of the GitHub CLI (`gh`) or of a push means to
// the person, by the code the worker gives it
// (openprogram/state/worktree/github_problems.py). Plain TypeScript so tests
// load it.

export interface Refusal {
  /** In the words of the program that refused. */
  error: string;
  code?: string;
  detail?: string;
  /** What allows it, where git itself names the command. */
  command?: string;
  /** The name of the other machine whose program refused, where the command belongs. */
  machine?: string;
}

export interface GitHubProblem {
  title: string;
  /** What to do about it. */
  hint?: string;
  /** A command that does it, to be typed in a terminal. */
  command?: string;
  link?: { label: string; url: string };
  /** The program's own words, where the title does not repeat them. */
  said?: string;
}

type Text = (en: string, zh: string) => string;

function known(code: string, text: Text): Omit<GitHubProblem, "said"> | null {
  switch (code) {
    case "gh_missing":
      return {
        title: text("The GitHub CLI (gh) is not installed", "没有安装 GitHub CLI（gh）"),
        hint: text("Pull requests are read and changed with it. Install it, then sign in with the command below.",
          "读取和更改 PR 都通过它进行。请先安装，再用下面的命令登录。"),
        command: "gh auth login",
        link: { label: text("Install gh", "安装 gh"), url: "https://cli.github.com" },
      };
    case "gh_signed_out":
      return {
        title: text("The GitHub CLI is not signed in", "GitHub CLI 没有登录"),
        hint: text("Sign in once in a terminal, then try again.", "在终端中登录一次，然后重试。"),
        command: "gh auth login",
      };
    case "git_signed_out":
      return {
        title: text("Git may not push to this repository", "Git 没有推送到此仓库的登录信息"),
        hint: text("Let Git use the sign-in of the GitHub CLI, then try again.", "让 Git 使用 GitHub CLI 的登录信息，然后重试。"),
        command: "gh auth setup-git",
      };
    case "gh_sso":
      return {
        title: text("The organization requires single sign-on", "该组织要求单点登录（SSO）"),
        hint: text("Authorize the GitHub CLI for the organization, then try again.", "为该组织授权 GitHub CLI，然后重试。"),
        command: "gh auth refresh",
      };
    case "gh_offline":
      return {
        title: text("GitHub did not answer", "GitHub 没有响应"),
        hint: text("Check the network connection, then try again.", "请检查网络连接，然后重试。"),
      };
    case "gh_rate_limited":
      return {
        title: text("GitHub's limit of requests is reached", "已达到 GitHub 的请求次数上限"),
        hint: text("It is lifted within the hour. Try again later.", "一小时内会解除，请稍后重试。"),
      };
    case "gh_no_default":
      return {
        title: text("More than one GitHub repository is possible here", "此文件夹对应多个 GitHub 仓库"),
        hint: text("Choose the one whose pull requests are shown, in a terminal in this folder.", "请在此文件夹的终端中选择要显示哪个仓库的 PR。"),
        command: "gh repo set-default",
      };
    case "gh_no_repository":
      return {
        title: text("No GitHub repository was found for this folder", "没有找到此文件夹对应的 GitHub 仓库"),
        hint: text("Its remote is not on GitHub, or your account may not open the repository.", "它的远端不在 GitHub 上，或你的账号无权访问该仓库。"),
      };
    case "gh_forbidden":
      return {
        title: text("Your GitHub account may not do this", "你的 GitHub 账号没有执行此操作的权限"),
        hint: text("Ask someone who maintains the repository, or sign in with an account that may.", "请联系仓库维护者，或换用有权限的账号登录。"),
      };
    case "pull_not_found":
      return { title: text("This pull request does not exist in the repository", "仓库中没有这个 PR") };
    case "head_moved":
      return {
        title: text("There is a new commit", "有新的提交"),
        hint: text("Nothing was changed. Look at the refreshed pull request, then try again.", "没有做任何更改。请查看刷新后的 PR，然后重试。"),
      };
    case "conflicts":
      return { title: text("The branch conflicts with the base branch", "此分支与基础分支有冲突") };
    case "behind":
      return { title: text("The branch must be updated from the base branch first", "需要先用基础分支更新此分支") };
    case "rules_unmet":
      return {
        title: text("The rules of the base branch are not met", "还不满足基础分支的规则"),
        hint: text("A review or a required check is missing.", "缺少审阅或必需的检查。"),
      };
    case "auto_merge_off":
      return { title: text("This repository does not allow automatic merging", "此仓库不允许自动合并") };
    case "push_rejected":
      return {
        title: text("The branch on GitHub has commits that are not here", "GitHub 上的分支有本地没有的提交"),
        hint: text("Pull them first, or ask the agent to. Nothing was overwritten.", "请先拉取这些提交，或让 agent 处理。没有覆盖任何内容。"),
      };
    case "push_protected":
      return {
        title: text("The rules of the repository refuse a push to this branch", "仓库规则拒绝推送到此分支"),
        hint: text("Move the commits to a new branch and try again.", "请把提交移到新分支后重试。"),
      };
    case "git_timeout":
      return {
        title: text("Git did not answer in time", "Git 没有及时响应"),
        hint: text("The computer may be busy, or the one that has the folder out of reach. Try again.", "电脑可能正忙，或无法连接到文件夹所在的机器。请重试。"),
      };
    case "dubious_ownership":
      return {
        title: text("Git does not open this repository: it belongs to another user", "Git 拒绝打开此仓库：它属于另一个用户"),
        hint: text("This is usual for a folder on a network share. If you trust it, allow it once with the command below. OpenProgram does not change Git's settings.",
          "网络共享上的文件夹常有这种情况。如果你信任它，请用下面的命令允许一次。OpenProgram 不会更改 Git 的设置。"),
      };
    case "folder_missing":
      return { title: text("The folder does not exist any more", "此文件夹已不存在") };
    case "not_a_repository":
      return { title: text("This folder is not in a Git repository", "此文件夹不在 Git 仓库中") };
    case "no_branch":
      return { title: text("This folder is on a single commit; check out a branch first", "此文件夹停在单个提交上，请先切换到一个分支") };
    case "no_remote":
      return { title: text("This repository has no origin remote", "此仓库没有 origin 远端") };
    case "no_commits":
      return { title: text("The branch has no commits that the base branch does not have", "此分支没有基础分支之外的提交") };
    case "conversation_missing":
      return {
        title: text("The automatic repair needs a conversation", "自动修复需要一个对话"),
        hint: text("Send a message first, then switch it on.", "请先发送一条消息，再开启它。"),
      };
    case "pull_not_open":
      return { title: text("The pull request is not open any more", "这个 PR 已不是打开状态") };
    case "text_moved":
      return {
        title: text("The title or the text was changed on GitHub meanwhile", "标题或说明已在 GitHub 上被改动"),
        hint: text("Nothing was overwritten. Your text is still here.", "没有覆盖任何内容，你写的文字仍在这里。"),
      };
    case "verification_failed":
      return { title: text("The checks before a pull request did not pass", "创建 PR 之前的检查未通过") };
    default:
      return null;
  }
}

/** The state to show for a refusal. */
export function describeProblem(refusal: Refusal, text: Text): GitHubProblem {
  const problem = refusal.code ? known(refusal.code, text) : null;
  return problem ? { ...problem, ...(refusal.command ? { command: refusal.command } : {}), said: refusal.detail || refusal.error } : { title: refusal.error, said: refusal.detail };
}
