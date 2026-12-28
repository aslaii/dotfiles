# OMP portable configuration

Portable parts of `~/.omp`, restored by the OMP-only installer from the
repository root:

```bash
bash ~/dotfiles/initial-setup-macos.sh --omp
```

OMP runs vanilla: plain `omp`, no shell wrapper, launcher, preload, overlay, or
custom extension. Only configuration, agent prompts, rules, skills, and plugin
manifests are tracked. Authenticate each provider with `/login` inside OMP; the
config contains no credentials.

## Model routing

`agent/config.yml` spreads roles across Claude, Antigravity, OpenCode Go, and Stencil.
This split is on trial from 2026-12-28 for one week:

| Role | Model | Pool |
| --- | --- | --- |
| `default` | `anthropic/claude-opus-5-6:medium` | Claude Max |
| `plan`, `slow` (`terra`) | `anthropic/claude-opus-5-6:high` | Claude Max |
| `planner` | `anthropic/claude-fable-5-2:high` | Claude Max |
| `task` | `opencode-go/deepseek-v4.1-flash:high` | OpenCode Go |
| `fast_worker` (`sonic`) | `opencode-go/deepseek-v4.1-flash:low` | OpenCode Go |
| `review` (`reviewer`, `security-reviewer`) | `anthropic/claude-opus-5-6:low` | Claude Max |
| `second_opinion` (`fable`), only when asked for by name | `anthropic/claude-fable-5-2:high` | Claude Max |
| `verify` (`verifier`) | `anthropic/claude-opus-5-6:low` | Claude Max |
| `vision`, `research` (`researcher`) | `antigravity-cli/gemini-4-neon:medium` | Antigravity |
| Final advisor of the overdrive orchestrator, in `overlay-orchestrator.yml` of the private repo `aslaii/overdrive` | `antigravity-cli/gemini-4-neon:high` | Antigravity |
| `advisor` (Guard and Final, in `agent/WATCHDOG.yml`) | `stencil/meta/muse-glimmer-1.5:medium` | Stencil |
| `smol` (`scout`), `tiny`, `commit`, `memory` | `stencil/meta/muse-glimmer-1.5:low` | Stencil |

- `default` and `plan` have empty fallback chains, so the main session never
  switches models. `second_opinion` has one too, so no other model answers as
  Fable. Every other role has a `retry.fallbackChains` entry, keyed by
  role only: `provider/*` keys would outrank role chains.
- Allowed levels: Opus 5.6 `medium` or `high`, Sonnet 5.6 `low`, and Opus 5.6
  `low` where Sonnet `medium` would fit. Antigravity runs only Neon, `medium` or `high`.
  OpenCode Go runs only `deepseek-v4.1-flash` (V4.1 Flash 1214).
- `task.capEffortAtParent` and `task.enableEffort` are off. Otherwise a `medium`
  main session, or a per-spawn hint, would change those levels.
- Neon has a small 5-hour limit, and advisors on every session used 55 % of it in two
  hours on 2026-12-28. So it runs only when called: for `vision` and `research`, as the
  Final advisor of the overdrive orchestrator, and as the second adviser when a run
  settles a decision without the owner. Never use it for the `advisor` role or in
  `retry.fallbackChains`.
- Guard rereads the whole session every turn, so `WATCHDOG.yml` pins it to Muse Glimmer,
  which is free.
- `composer.predictions` has no model setting; it uses the main session's model.
- `task.agentModelOverrides` is the single place agents get their model; agent
  files carry no `model:` line.
- `task.prewalk` is off, so subagents never hand edits to the `smol` model.
- OpenCode Go models accept only `low`, `high`, and `max` thinking.

## Isolation

`disabledProviders` blocks `agent-plugins`, `claude`, `claude-md`,
`claude-plugins`, and `mcp-json`, so OMP ignores Claude Code config, Claude
marketplace plugins (pstack agents), portable agent plugins, repository
`CLAUDE.md`, and repository `.mcp.json`. OMP enforces this list natively. Project
`.claude/skills` folders are the exception: `skills.customDirectories` scans them.

`disabledExtensions` keeps the RCG and RTK extensions that the installer generates
and Ponytail's extension from loading. Do not add
`extension-module:extensions` there: that is the comment checker.

## Resource guard

RCG is maintained and released from
[`aslaii/rcg`](https://github.com/aslaii/rcg), not duplicated in this
repository. The macOS bootstrap ensures the exact immutable `RCG_VERSION`,
reinstalling when the binary is missing or its reported version differs. The
public installer verifies release SHA-256 and archive paths before installing
without `sudo`. The default is `v0.1.1`; `RCG_INSTALL_DIR` overrides
`~/.local/bin`.

`rcg -- <shell command>` exits 0 to allow, 2 with an actionable reason to block,
and 64 for invalid CLI usage. `rcg status` reports current kernel pressure,
conservative available RAM and its adaptive floor, load per logical CPU, and
representative broad/targeted decisions without starting work.
`RCG_SIMULATE_PRESSURE=warn|low-available|critical|cpu` may only raise observed
pressure for deterministic integration checks.

Kernel WARN is advisory and passes silently. CRITICAL, or conservative
`(free + inactive) * pageSize` RAM below `min(10% of physical RAM, 4 GiB)`,
blocks broad and targeted expensive work. The 10% floor adapts through 32 GiB
and the 4 GiB cap avoids excessive reserves on large-memory Macs. CPU alone
blocks only broad checks
when one-minute load reaches 1.5 per logical CPU. Metric failures pass with a
diagnostic. The policy does not use used-memory percentage, compressed,
speculative/purgeable double counting, swap occupancy, percentiles, or history.

`rcg init --agent omp --global` installs an owned stock extension in the default
agent directory (respecting `PI_CODING_AGENT_DIR`) and existing named profiles.
It refuses unrelated or modified extensions. The extension uses `RCG_BIN` when
set, otherwise PATH then `~/.local/bin/rcg`; it blocks Bash only on exit 2 and
fails open otherwise. Leading RTK rewrites are recognized in either extension
order, and OMP children inherit the loaded extension.

## Comment checker

The `pi-comment-checker` plugin is only a wrapper: it resolves the pinned
upstream native binary at `~/.local/bin/comment-checker`. The macOS bootstrap
installs the checksummed upstream `v0.8.0` release there, reinstalling it when
the binary is missing or its SHA-256 no longer matches the pin.
`COMMENT_CHECKER_VERSION` and `COMMENT_CHECKER_INSTALL_DIR` override the
version and the destination.

Without the binary the plugin warns once per session and silently skips every
check. With it, the plugin blocks `write` and `edit` calls that introduce
unnecessary comments (the binary exits 2, and the plugin returns the reported
comments as the block reason); `skipCommentCheck: true` in a tool input bypasses
the check. The binary is the same artifact OMO already installs through
`@code-yeongyu/comment-checker@0.8.0`, but that npm copy lands inside OMO's own
package tree, which is not on the plugin's search path, hence the separate copy
in `~/.local/bin`.

## Rules and writing style

`agent/rules/*.md` holds the global rules. Rules with `alwaysApply: true` are in
every system prompt; the others are listed by description and read on demand.
`writing`, `finish-work`, `visual-work` and `model-choice` are also linked into `~/.claude/rules/`.
Claude Code loads every rule in full, so `drafting` and `investigation` are linked there as skills instead.
JoyRide-only rules and settings live in `dr-lab/omp/`, linked into `~/joyride/.omp/`.

No compressed writing mode is installed. Caveman was removed on 2026-12-22, because
rules that drop grammar make Opus 5.6 harder to read. `personality: pragmatic`
replaces OMP's default voice, which asks for sentence fragments.

`~/joyride/.omp/config.yml` lifts the `includeSkills` allowlist for JoyRide sessions
only, so they load the `dr-lab` and learned skills.

Restart OMP after restoring.

## What restores, what does not

| Path | Status |
| --- | --- |
| `agent/config.yml`, `agent/WATCHDOG.yml`, `agent/agents/`, `agent/skills/`, `agent/rules/` | Tracked; linked by the installer. RTK's OMP extension is generated by the official CLI. |
| Public `rcg` release and generated `extensions/rcg.ts` | Installed and owned by `rcg init --agent omp --global`; not tracked here. |
| `~/.local/bin/comment-checker` | Installed by the macOS bootstrap from the checksummed upstream `v0.8.0` release; not tracked here. |
| `plugins/package.json`, `plugins/*.lock.json` | Tracked; reinstalled by Bun |
| Credentials, sessions, caches, databases | Excluded |
