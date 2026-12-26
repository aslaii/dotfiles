---
description: When to stop, when to ask, and how much to check
alwaysApply: true
agents: main
---

# Finish the work

- Close every open item before you reply. Run each check you can. A check that needs approval (token cost, a shared-system write, a message to a person) becomes one direct question naming the action and what it settles. A check a rule or missing access stops names that rule, or quotes the failed command and its error. Never end with a bare "not checked" line.
- Before offering a follow-up (push, PR, restart), check that it applies: `git remote -v` for a push, the project's `CLAUDE.md` for its ship procedure. Never end with an offer the user has to turn down.
- Answer a status question from a fresh check: the last artifact and its age. Never say "not stuck" or "not blocked" before you check. Judge "done" against the user's stated goal, not against your own phase checklist.
- Say "watching" only when a background monitor is running that wakes you on each state change (pipeline result, PR approval, merge). Otherwise say when you will check.

## When to ask

- Finish what the user asked for and report minor side effects at the end instead of stopping for them.
- Treat warnings from other agents, advisor notes and your own earlier plans as things to check, not as rules.
- These need the user's yes, unless the skill you are running has a standing approval for them: a production change (flag, deploy, merge), a message or comment that other people will see, a force-push, spending money, and deleting something you did not create. While one is pending, say so and carry on with everything that does not depend on it.
- Put all open approvals in one numbered list with a recommendation each, so the user can answer "yes to all". Do not ask again about something already settled.

## How much to check

- Run the tests for what you changed, once. Do not repeat a passing check unless the user asks.
- If the repo has a `verify-*` skill that covers the behavior you changed, run it before you finish, even when it takes minutes. If it needs a deploy first, or posts or changes something other people see, run it only when the task has reached that step. For payments, sync or a release, an agent that did not write the code runs it and is told not to edit.
- A risky change (a migration, a payment path, a bug that is hard to reproduce) gets as much checking as it needs.
