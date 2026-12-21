---
description: Restrict CommandCode and OpenCode to approved budget models
alwaysApply: true
---

Select only DeepSeek V4.1 Flash, GLM 5.3 Flash, or Muse Spark 1.3 Contributor through `commandcode`, `command-code`, `opencode`, or `opencode-go`. This applies to explicit `--model` probes, child tasks, and fallbacks. Never select Sonnet or Space Bunny through these providers.

When a stronger model is needed or the Claude subscription is unavailable, use `chatgpt-subscription/gpt-6-sol`.
