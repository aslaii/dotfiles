---
alwaysApply: true
---

# Git commits

Commit your own work without being asked, after each verified, self-contained
change, with a message that matches the repository's existing style.

- When the eval `commit` tool is missing or refuses (during a merge, rebase or
  cherry-pick), stage only the files you changed (`git add <paths>`, never `-A` or `.`).
- Make one commit per logical change. Do not bundle unrelated changes into one
  large commit, and do not split a small feature into many commits.
- Never commit secrets: `.env*` files, keys, credentials or tokens.
- Never use `--no-verify`, amend pushed commits, or force push unless asked.
- Never push unless the user asks. When pushing, use a branch and a pull request,
  never the protected base branch directly. Bring the branch up to date with its base
  first: rebase before the first push, merge after it.
- Leave unrelated pre-existing changes unstaged.
