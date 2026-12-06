"""Propose upstream changes in this fork. Never update the default branch or merge a PR."""
from datetime import datetime
import html
import json
import os
import re
import subprocess
from urllib.parse import urlencode
from zoneinfo import ZoneInfo


def run(*args, check=True, input=None):
    return subprocess.run(args, input=input, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, check=check)


def git(*args):
    return run("git", *args).stdout.decode().strip()


def api(endpoint, payload=None):
    args = ["gh", "api", endpoint]
    if payload is not None:
        args += ["--method", "POST", "--input", "-"]
    result = run(*args, input=None if payload is None else json.dumps(payload).encode())
    return json.loads(result.stdout)


def note(message):
    print(message)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as summary:
            summary.write(message + "\n\n")


def text(value):
    # Repository data is text, never a shell command, HTML tag, or GitHub mention.
    value = re.sub(r"([\\`*_{}\[\]()#+|~])", r"\\\1", value)
    return html.escape(value, quote=False).replace("@", "&#64;")


def paths(raw):
    return [p.decode("utf-8", errors="replace") for p in raw.split(b"\0") if p]


def main():
    repo = os.environ["GITHUB_REPOSITORY"]
    upstream = os.environ["UPSTREAM_REPOSITORY"]
    for name in (repo, upstream):
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", name):
            raise ValueError("Invalid GitHub repository name")
    base_branch = api(f"repos/{repo}")["default_branch"]
    upstream_branch = api(f"repos/{upstream}")["default_branch"]
    git("fetch", "--no-tags", "origin",
        f"+refs/heads/{base_branch}:refs/remotes/origin/upstream-sync-base")
    git("fetch", "--no-tags", f"https://github.com/{upstream}.git",
        f"+refs/heads/{upstream_branch}:refs/remotes/upstream-sync/source")
    base = git("rev-parse", "refs/remotes/origin/upstream-sync-base")
    tip = git("rev-parse", "refs/remotes/upstream-sync/source")
    ancestor = run("git", "merge-base", "--is-ancestor", tip, base, check=False)
    if ancestor.returncode == 0:
        note("上游没有尚未合入的新提交，本次不创建分支或 PR。")
        return
    if ancestor.returncode != 1:
        raise RuntimeError(ancestor.stderr.decode())
    # Refuse unrelated/rewritten histories rather than guessing a synchronization strategy.
    git("merge-base", base, tip)
    branch = f"codex/sync-upstream-{tip}"
    query = urlencode({"state": "all", "head": f'{repo.split("/")[0]}:{branch}',
                       "base": base_branch, "per_page": 100})
    existing = api(f"repos/{repo}/pulls?{query}")
    if existing:
        note(f'该上游版本已有 PR（{existing[0]["state"]}）：{existing[0]["html_url"]}；不重复创建或覆盖人工修改。')
        return

    commits = git("rev-list", "--reverse", f"{base}..{tip}").splitlines()
    files = set()
    commit_lines = []
    for sha in commits:
        title = git("show", "-s", "--format=%s", sha)
        commit_lines.append(f"- [`{sha[:12]}`](https://github.com/{upstream}/commit/{sha}) {text(title)}")
        # Union of touched paths also includes files changed and then reverted/deleted.
        files.update(paths(run("git", "diff-tree", "--root", "--no-commit-id",
                               "--name-only", "-r", "-m", "-z", sha).stdout))

    remote = run("git", "ls-remote", "--exit-code", "--heads", "origin",
                 f"refs/heads/{branch}", check=False)
    if remote.returncode not in (0, 2):
        raise RuntimeError(remote.stderr.decode())
    reuse = remote.returncode == 0
    candidate = tip
    if reuse:
        # Recover after a push succeeded but PR creation failed. Never force-push a review branch.
        git("fetch", "--no-tags", "origin",
            f"+refs/heads/{branch}:refs/remotes/upstream-sync/existing")
        candidate = git("rev-parse", "refs/remotes/upstream-sync/existing")
        git("merge-base", "--is-ancestor", tip, candidate)

    git("config", "user.name", "github-actions[bot]")
    git("config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com")
    git("switch", "--detach", base)
    merged = run("git", "-c", "core.hooksPath=/dev/null", "merge", "--no-ff",
                 "--no-commit", candidate, check=False)
    conflicts = paths(run("git", "diff", "--name-only", "--diff-filter=U", "-z").stdout)
    if merged.returncode != 0:
        git("merge", "--abort")
        if not conflicts:
            raise RuntimeError("试合并失败，但不是文件冲突：\n" + merged.stderr.decode())
        git("switch", "--detach", candidate)
    elif reuse:
        git("merge", "--abort")
        git("switch", "--detach", candidate)
    else:
        git("-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null",
            "commit", "-m", f"Merge {upstream} at {tip}")

    day = datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d")
    conflict_text = ("**发现冲突：此 PR 为草稿，请先逐个解决以下文件的冲突，再复查和合并。**\n\n"
                     + "\n".join(f"- {text(p)}" for p in sorted(conflicts))) if conflicts else (
                         "试合并时未发现文件冲突；合并前仍请检查 Files changed 和测试结果。")
    body = f"""自动检查上游后生成的草稿 PR；不会自动合并，也不会自动部署。

上游：[{upstream}](https://github.com/{upstream})，分支：{text(upstream_branch)}
上游版本：`{tip}`
检查时 fork 基线：`{base}`
日期：{day}（北京时间）

## 上游新增的提交（{len(commits)}）

{chr(10).join(commit_lines)}

## 上游改动的文件（{len(files)}）

以下列出新增提交触及的全部文件，包含删除、改名以及改后又还原的文件；实际合并差异见 Files changed。

{chr(10).join('- ' + text(p) for p in sorted(files)) or '（这些提交没有改动文件。）'}

## 冲突检查

{conflict_text}

## 合并与部署

- 复查完成并解决冲突后，先点 **Ready for review**，再手动选择 **Create a merge commit** 合并，保留上游提交历史；不要用 Squash 或 Rebase 合并。
- 有冲突时，自动化保留原始上游代码，没有替你选取任何一方的改动。冲突清单以创建 PR 时的试合并为准；后续以 GitHub 当前检查结果为准。
- 同一上游版本只创建一次 PR；关闭后不会重新打开。若要采用已关闭的这一版，请在 GitHub 重新打开原 PR。上游再有新提交时会另建 PR。
- 合并不会更新运行中的服务。请按[主仓库部署说明](https://github.com/WaylonHe/anxin-qushuiyin/blob/main/docs/VENDOR-SETUP.md#5-上游更新怎么同步合并后怎么重新部署到云托管)更新锁定版本并重新部署。
"""
    if len(body) > 65000:
        raise RuntimeError("提交/文件清单超过 GitHub PR 描述长度限制；请人工拆分本次同步。未推送新分支。")
    if not reuse:
        # The default branch is never a push destination, and review branches are never rewritten.
        git("push", "origin", f"HEAD:refs/heads/{branch}")
    result = api(f"repos/{repo}/pulls", {"title": f"同步上游 {day}", "body": body,
                                        "head": branch, "base": base_branch,
                                        "draft": True,
                                        "maintainer_can_modify": True})
    note(f'已创建{"冲突草稿 " if conflicts else ""}PR：{result["html_url"]}')


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as error:
        # Do not print environment variables or credentials when a Git/API operation fails.
        raise SystemExit(error.stderr.decode(errors="replace")) from error
