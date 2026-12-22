---
description: Which Claude model and effort level to pick
alwaysApply: true
agents: main
---

# Model choice

- Never run Sonnet 5.6 above medium effort. When medium is not enough, use Opus 5.6 on low instead. It scores higher and costs less: 59 points at about 2.4 cents a task, against 54 points at 3.3 cents for Sonnet 5.6 on high (Artificial Analysis Index v5.1, plan cost estimated).
- This holds wherever a level is set: `--thinking`, a `model:level` selector, `/effort` in Claude Code, a model table in a skill, and `effort: "hi"` on a `task` for an agent that runs on Sonnet, such as `verifier`. For a harder check, use `reviewer`, which runs on Opus 5.6.
