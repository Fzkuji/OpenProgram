// What a refusal of GitHub, of the GitHub CLI (`gh`), of a GitLab server or
// of a push means to the person, by the code the worker gives it
// (openprogram/state/worktree/github_problems.py, gitlab_api.py). Plain
// TypeScript so tests load it.
import { hostWords, type GitHost } from "./hosts.ts";

export interface Refusal {
  /** In the words of the program that refused. */
  error: string;
  code?: string;
  detail?: string;
  /** What allows it, where git itself names the command. */
  command?: string;
  /** The name of the other machine whose program refused, where the command belongs. */
  machine?: string;
  /** The service that refused, where it is not GitHub. */
  host?: GitHost;
}

export interface GitHubProblem {
  title: string;
  /** What to do about it. */
  hint?: string;
  /** A command that does it, to be typed in a terminal. */
  command?: string;
  link?: { label: string; url: string };
  /** What a person can do about it in the window: enter a token, name the
   *  server, or give the certificate it is signed with. */
  fix?: "sign-in" | "add-server" | "certificate";
  /** The program's own words, where the title does not repeat them. */
  said?: string;
}

type Text = (en: string, zh: string) => string;

/** The refusals a GitLab server, or a push to it, gives. */
function ofGitLab(code: string, host: GitHost, text: Text): Omit<GitHubProblem, "said"> | null {
  const at = host.host;
  switch (code) {
    case "gl_signed_out":
      return {
        title: text(`Sign in to ${at}`, `登录 ${at}`),
        hint: text("Without a sign-in only public projects can be read. Enter an access token, or sign in with the GitLab CLI (glab).",
          "不登录只能读取公开项目。请输入访问令牌，或用 GitLab CLI（glab）登录。"),
        fix: "sign-in",
      };
    case "gl_token_refused":
      return {
        title: text(`${at} does not accept the sign-in any more`, `${at} 不再接受当前的登录信息`),
        hint: text("The token has expired or was revoked. Enter a new one.", "令牌已过期或被撤销。请输入新的令牌。"),
        fix: "sign-in",
      };
    case "gl_scope":
      return {
        title: text("The access token may not do this", "访问令牌没有执行此操作的权限"),
        hint: text("Changing merge requests needs a token with the scope api. Enter one that has it.", "更改合并请求需要带有 api 范围的令牌。请输入一个这样的令牌。"),
        fix: "sign-in",
      };
    case "git_signed_out":
      return {
        title: text("Git may not push to this repository", "Git 没有推送到此仓库的登录信息"),
        hint: host.sign_in === "token"
          ? text("The remote uses SSH, and the server does not know this computer's SSH key. Add the key to your GitLab account, or give the remote its https address: the token entered here is then used.",
            "远端使用 SSH，而服务器不认识这台电脑的 SSH 密钥。请把密钥添加到你的 GitLab 账号，或把远端改为 https 地址，这样会使用在此输入的令牌。")
          : text("Enter an access token, which also serves pushes over https, or add this computer's SSH key to your GitLab account.",
            "请输入访问令牌（也用于通过 https 推送），或把这台电脑的 SSH 密钥添加到你的 GitLab 账号。"),
        ...(host.sign_in === "token" ? {} : { fix: "sign-in" as const }),
      };
    case "gl_forbidden":
      return {
        title: text("Your GitLab account may not do this", "你的 GitLab 账号没有执行此操作的权限"),
        hint: text("Ask a maintainer of the project, or sign in with an account that may.", "请联系项目维护者，或换用有权限的账号登录。"),
      };
    case "gl_may_not_approve":
      return {
        title: text("Your GitLab account may not approve this merge request", "你的 GitLab 账号不能批准此合并请求"),
        hint: text("The project may leave out authors and people who added commits, or name who approves.", "项目可能不允许作者或提交者批准，或指定了批准人。"),
      };
    case "gl_no_repository":
      return {
        title: text("The project was not found on this server", "在此服务器上没有找到该项目"),
        hint: text("It was moved or deleted, or your account may not open it.", "它已被移动或删除，或你的账号无权访问。"),
      };
    case "gl_offline":
      return {
        title: text(`${at} did not answer`, `${at} 没有响应`),
        hint: text("Check the network connection or the VPN, then try again. OpenProgram asks the server over https.", "请检查网络连接或 VPN，然后重试。OpenProgram 通过 https 访问服务器。"),
      };
    case "gl_untrusted":
      return {
        title: text(`The certificate of ${at} is not trusted on this computer`, `这台电脑不信任 ${at} 的证书`),
        hint: text("Many companies sign their servers themselves. Paste the certificate of that authority, which whoever runs the server can give you.",
          "许多公司自行为服务器签发证书。请粘贴签发机构的证书，可向服务器管理员索取。"),
        fix: "certificate",
      };
    case "gl_no_server":
      return {
        title: text(`No GitLab was found at ${host.address ?? at}`, `在 ${host.address ?? at} 没有找到 GitLab`),
        hint: text("When GitLab is in a folder of the server, or its web address is another than the remote's, enter the address the browser shows.",
          "如果 GitLab 位于服务器的子路径下，或网页地址与远端地址不同，请输入浏览器显示的地址。"),
        fix: "add-server",
      };
    case "gl_rate_limited":
      return {
        title: text(`${at}'s limit of requests is reached`, `已达到 ${at} 的请求次数上限`),
        hint: text("Try again in a few minutes.", "请过几分钟重试。"),
      };
    case "gl_rebasing":
      return { title: text("The branch is being rebased already", "此分支已在变基中") };
    case "gl_no_change_requests":
      return {
        title: text("This GitLab server does not take requests for changes", "此 GitLab 服务器不支持“要求修改”"),
        hint: text("Write what has to change as a comment instead.", "请改为在评论中写明需要修改什么。"),
      };
    case "pull_exists":
      return { title: text("The branch already has another open merge request", "此分支已有另一个打开的合并请求") };
    case "head_moved":
      return {
        title: text("There is a new commit", "有新的提交"),
        hint: text("Nothing was changed. Look at the refreshed merge request, then try again.", "没有做任何更改。请查看刷新后的合并请求，然后重试。"),
      };
    case "auto_merge_off":
      return {
        title: text("GitLab does not merge it by itself now", "GitLab 目前不能自动合并它"),
        hint: text("Servers before GitLab 17 do so only while a pipeline runs.", "GitLab 17 之前的服务器只在流水线运行时支持自动合并。"),
      };
    default:
      return null;
  }
}

function ofHost(code: string, host: GitHost, text: Text): Omit<GitHubProblem, "said"> | null {
  if (code === "host_unsupported") {
    return {
      title: text(`Pull requests on ${host.name} are not supported`, `不支持 ${host.name} 上的拉取请求`),
      hint: text("OpenProgram reads and changes them on GitHub and GitLab. Branches, worktrees and commits work here all the same.",
        "OpenProgram 可以读取和更改 GitHub 与 GitLab 上的拉取请求。分支、worktree 和提交在这里照常可用。"),
      ...(host.url ? { link: { label: text(`Open the branch on ${host.name}`, `在 ${host.name} 上打开此分支`), url: host.url } } : {}),
    };
  }
  if (code === "host_unknown") {
    return {
      title: text(`Which service runs ${host.host}?`, `${host.host} 运行的是什么服务？`),
      hint: text("OpenProgram does not know this server. If it is GitLab, enter its web address. For GitHub Enterprise, sign in to it with gh.",
        "OpenProgram 不认识此服务器。如果它是 GitLab，请输入其网页地址；如果是 GitHub Enterprise，请用 gh 登录。"),
      fix: "add-server", command: `gh auth login --hostname ${host.host}`,
      ...(host.url ? { link: { label: text("Open the repository", "打开仓库"), url: host.url } } : {}),
    };
  }
  return host.kind === "gitlab" ? ofGitLab(code, host, text) : null;
}

function known(code: string, text: Text, host?: GitHost): Omit<GitHubProblem, "said"> | null {
  const { one, zh, gap, service } = hostWords(host);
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
      return { title: text(`This ${one} does not exist in the repository`, `仓库中没有这个${gap}${zh}`) };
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
        title: text(`The branch on ${service} has commits that are not here`, `${service} 上的分支有本地没有的提交`),
        hint: text("Pull them first, or ask the agent to. Nothing was overwritten.", "请先拉取这些提交，或让 Agent 处理。没有覆盖任何内容。"),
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
      return { title: text(`The ${one} is not open any more`, `这个${gap}${zh}${gap}已不是打开状态`) };
    case "text_moved":
      return {
        title: text(`The title or the text was changed on ${service} meanwhile`, `标题或说明已在 ${service} 上被改动`),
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
  const { code, host } = refusal;
  const problem = code ? (host && ofHost(code, host, text)) || known(code, text, host) : null;
  return problem ? { ...problem, ...(refusal.command ? { command: refusal.command } : {}), said: refusal.detail || refusal.error } : { title: refusal.error, said: refusal.detail };
}
