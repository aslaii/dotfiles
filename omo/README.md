# OMO on JR

Portable native OMO configuration, plugins, hooks, rules, and isolated skill
loading. This `jr-omo` branch uses Claude first for JR's company policy;
`develop` keeps the separate GPT-first personal profile. OMO is separate
from Claude Code/OMC and OMP.

## Restore on another computer

Use macOS or Linux with Node.js 24+, Bun 1.4+, npm, and Git. Install
`rtk` on `PATH` for the configured Bash hook. The source machine used
RTK 0.42.4. Its platform-specific binary is not copied.

```bash
git clone https://github.com/aslaii/dotfiles.git ~/dotfiles
cd ~/dotfiles && git switch --track origin/jr-omo
npm install -g omo-ai@5.0.0-0.beta.86
bun ~/dotfiles/omo/restore.mjs
bash ~/dotfiles/omo/launch.sh
```

In OMO, authenticate OpenCode Go, OpenAI Codex, and Claude with `/login`, then review and
enable the imported hooks with `/hooks`. Hook trust is deliberately local to
each computer. Restart OMO after restoring; resumed sessions may retain an
older model selection and do not reload the new startup rules.
OpenCode Go provides the three configured routine models with the existing
`opencode-go` login. Restart OMO to load changed model routes.

The required version is recorded in `restore.json`. Update that pin with the
configuration when upgrading OMO; restore checks the exact installed version.

The restore command copies resources rather than linking the checkout. It
merges settings, replaces the managed skill-path list, preserves unrelated
configuration and credentials, and backs up conflicting originals under
`~/.omo/backups/`. An unchanged rerun does not create more backups. It installs
the four pinned packages, the owned comment-checker and Herdr presence
extensions, and the four built-in extension loaders using the destination OMO
installation. Existing
directory symlinks are left in place when their files already match. The
command refuses changed writes through those links rather than modifying
another checkout or moving unrelated application state.

Restore retires the managed native `metis`/`momus` keys, unused role catalog
aliases, and old `fast`/`gpt`/`claude`/`mixed`/`gpt-5.6` configuration overlays. Unrelated
custom agents, catalog entries, profiles, and other harness settings are preserved.

A restore archives obsolete OMO-local `skill-library/codex` and
`skill-library/shared` directories through the same backup mechanism. It never
modifies external `~/.codex`, `~/.agents`, or `~/.claude` skill sources.

Use `launch.sh` for isolated skill discovery. Updated Zsh functions route `omo`
through it automatically in new shells. The launcher always runs the globally
npm-installed `omo-ai` package from `npm root -g`, not `omo` from `PATH`.
Use Node LTS with `nvm use --lts`. Bundled skills come from the
selected npm package; without a complete install it exits 127 telling you to
run `npm i -g omo-ai@beta`.
`OMO_BUNDLED_SKILLS_DIR` still overrides only the bundled-skill directory.
It retains OMO's own package extensions and loads only individual OMO-native,
bundled OMO, and active-package skills. The exact `caveman` skill name is
allowed. Imported snapshots, `caveman-*`, and `cavecrew` remain excluded at
both settings and launcher boundaries. The launcher refuses global or project
settings that enable Claude MCP imports. Project context files and native rule
discovery remain enabled.

To skip plugin installation, or restore into a separate home directory:

```bash
bun ~/dotfiles/omo/restore.mjs --skip-packages
bun ~/dotfiles/omo/restore.mjs --home "/tmp/omo test home" --skip-packages
```

## Included configuration

| Source | Restored location and purpose |
|---|---|
| `omo.jsonc` | `~/.omo/omo.jsonc`: native model routes, profiles, and task/team limits |
| `agent/settings.json` | `~/.omo/agent/settings.json`: models, fallbacks, package sources, skill exclusions, permission settings, and UI preferences |
| OpenCode Go models | Built into OMO; no additional provider package is required |
| `agent/hooks.json` | `~/.omo/agent/hooks.json`: `rtk hook claude`, before Bash calls, with 10-second timeout |
| Native and bundled skills | Loaded from `~/.omo/agent/skills` and the pinned OMO installation, excluding imported snapshots and auxiliary Caveman names |
| Ponytail package skills | Six skills loaded from `@dietrichgebert/ponytail@4.9.0`, with package-local Caveman exclusions |
| Caveman package skill | Only `caveman`, loaded from `git:github.com/JuliusBrussee/caveman@v2.6.0` |
| `agent/extensions/comment-checker.js` | `~/.omo/agent/extensions/comment-checker.js`: owned checker integration |
| `agent/extensions/herdr-presence.js` | `~/.omo/agent/extensions/herdr-presence.js`: OMO presence in Herdr |
| `agent/extensions/mode-status.js` | `~/.omo/agent/extensions/mode-status.js`: Caveman, Ponytail, and cumulative token TUI status |
| `rules/` | Restored to `~/.omo/rules`: OMO-owned workflow rules, including persistent response modes |
| `restore.json` | OMO version, resource destinations, and `tps`, `prompt-url-widget`, `files`, `diff` extension selection |

| Role | Model | Reasoning |
|---|---|---|
| Main session, including native planning | Claude Sonnet 5 | `medium` |
| Quick | OpenCode Go DeepSeek V4.1 Flash | `low` |
| Explore, Librarian, Deep-low, Unspecified-low | OpenCode Go DeepSeek V4.1 Flash | `low`, `medium`, or `high` |
| Architect, Visual-engineering, Unspecified-high, Plan-consultant | Claude Opus 5.5 | `medium` or `high` |
| Deep-high, Ultrabrain, Plan-reviewer, Artistry | Claude Opus 5.5 | `medium` or `high` |
| Writing | Claude Sonnet 5 | `medium` |

The only Go routes are DeepSeek V4.1 Flash, GLM-5.3 Flash, and
Muse Spark 1.3 Contributor. Routine delegated work starts on Go DeepSeek;
high-impact work starts on Claude and can fall back to GPT. No automatic
route uses a GPT Fast tier.
GLM is limited to selected routes with reasoning control off.

The optional `opus-main` overlay sets the main model to Claude Opus 5.5
at `medium`; launch with `OMO_PROFILE=opus-main` when Sonnet is not enough.
It does not change the delegated routes.

The main-session retry chain switches from Sonnet 5 to Opus 5.5 at `medium`
on an eligible failure. Opus has no automatic fallback: exhausting Claude
cannot automatically switch the main session to GPT or Go. GPT
remains a fallback for selected delegated routes. Native retry reacts to
failures; it does not reserve subscription usage in advance. Restore removes
previous managed fallback chains while retaining unrelated user-defined chains.

`model_profile` chooses only the main model in a fresh session. It does not
override explicit `--model` selections or resumed sessions, change subagent
routes, or replace `agent/settings.json` retry chains. Availability is a
registry/auth check, not a guarantee of remaining quota.

The old `models.sisyphus`, `models.planner`, and related entries were unused
catalog aliases, not native role assignments. Planning uses the current
session model; its consultant and reviewer have explicit agent routes.
`omo-fast` keeps the native configuration and adds its priority extension.
The unused `omo-claude` and `omo-mixed` launchers are retired.

Saved manual favorites are separate from these automatic routes.

[OMO's documentation](https://omo.dev/docs) describes custom model overrides.
Restart existing OMO sessions after changing routes; a running session can
retain its previous category model mapping.

The Grok Night dark theme, fullscreen mode, quiet startup, visible thinking
blocks, standard GPT service tier, and existing permission preferences are
included.

## Plugins and always-on instructions

- `@dietrichgebert/ponytail@4.9.0` provides Ponytail `full`, which controls
  implementation in every new session and across all profiles.
- `git:github.com/JuliusBrussee/caveman@v2.6.0` provides only the upstream core
  `caveman` skill. A restored native rule activates `lite` for user-facing chat
  on every response in every new session and across all profiles.
- `@code-yeongyu/comment-checker@0.8.0` provides the checker binary.
- `pi-comment-checker` remains pinned to
  `0a38dd8ff362be1b6020f2baba7b5723cbc5ea76` for its parser and runner, while
  its automatic extension is disabled with `extensions: []`.
- The restored owned `comment-checker.js` extension runs the checker without
  replacing unrelated files such as `herdr-presence.js`.
- The bundled `unslop` skill says to apply it to all writing. This is an agent
  instruction, not a shell hook. Other skills load when their tasks match.

The session modes rule keeps Ponytail at `full`. `/caveman`, `/ponytail`, and the
TUI status extension manage per-session levels; `normal mode` disables both.
Every new session starts with Caveman `lite` and Ponytail `full`. Caveman boundaries preserve normal prose in code, comments,
documentation, commits, and other persisted or third-party text. Restore does
not install SimpleEnglish, ASD-STE100, Cavecrew, a Caveman proxy, MCP shrink,
hooks, or any `caveman-*` skill.

The owned checker handles native `write`, `edit`, `multiedit`, and `apply_patch`
results, including nested `tool.*` calls in `eval`. It checks successful files
in a partially applied patch. Findings appear in both the tool result and
session context, even when an eval cell discards its nested tool result.
Missing dependencies, checker crashes, timeouts, and invalid-input skips are
reported as checker errors rather than clean checks. Necessary comments can
remain after review; the checker does not automatically delete them.

Use those mutation tools for file changes. Direct filesystem helpers, shell
redirection, and external editors do not emit OMO tool events and are outside
this hook's coverage. Restart existing OMO sessions after restoring so they
load the owned extension, restored response-mode rule, and exact-name skill
policy.

OMO's bundled skills and theme come with the pinned OMO installation. Additional
OMO-native skills may be placed in `~/.omo/agent/skills`. Ponytail and the core
Caveman skill come only from their pinned installed packages; restore does not
fetch or materialize a Codex/shared skill snapshot. `--skip-packages` skips
package installation but still restores configuration and owned resources.

`__OMO_HOME__` in source resources is replaced with the destination home.
Project-specific native skills still require their repositories, SSH keys, API
environment variables, and tools described by those skills. Browser dependencies
and browser profiles are not part of this backup.

## Excluded state

Credentials, login tokens, SSH keys, hook/project trust, sessions, memory
databases, logs, caches, browser profiles, installed dependencies, and generated
evidence are excluded. Project-local MCP configuration stays with its project.
Legacy OpenCode-only settings are not applied by this native OMO restore.

The tracked `omo/` directory is configuration. Hidden `.omo/`, `.omc/`, and
`.senpi/` directories are runtime state and are ignored.

## Check the restore code

```bash
bun test omo/isolation.test.js omo/restore.test.js
bun test omo/config.test.js omo/native-config.test.js omo/fast.test.js omo/herdr-presence.test.js omo/comment-checker.test.js omo/mode-status.test.js
bun omo/comment-checker-qa.mjs
gitleaks dir omo --redact --no-banner
```

Scan installed package payloads separately from the portable configuration tree.

## Herdr Agents presence

`agent/extensions/herdr-presence.js` is a native OMO extension. Inside a
Herdr pane it registers the running TUI as an Agents entry, agent `omo`,
state `unknown`, so you can click that row in Herdr and land back on the
right OMO pane. It reports once at session start and again on reload, new
session, resume, or fork; it releases the entry on normal quit or process
exit. A file pane opened with `less`, or any non-TUI OMO invocation such as
`--mode rpc`, never appears. Restore installs the extension with the other
portable resources. The extension itself does not inspect or gate on the OMO
version.

### Prerequisites

You need a Herdr pane: `HERDR_ENV=1` and nonempty `HERDR_BIN_PATH`,
`HERDR_SOCKET_PATH`, and `HERDR_PANE_ID` in the environment OMO starts in.
Herdr sets these for panes it manages. Outside a Herdr pane, or in a non-TUI
OMO mode, the extension loads but does nothing.

### Standalone install

OMO loads `.js`/`.ts` extensions from `<agentDir>/extensions`, where
`agentDir` is the first nonblank value among `OMO_CODING_AGENT_DIR`,
`SENPI_CODING_AGENT_DIR`, and `PI_CODING_AGENT_DIR`, trimmed and resolved
against your working directory if relative, falling back to
`~/.omo/agent` when none are set. Resolve that same directory before
installing, so the file lands where OMO will actually look for it:

```bash
REPO="$HOME/dotfiles" # set to the checkout location
AGENT_DIR="$(node --input-type=module -e '
  import {homedir} from "node:os";
  import {resolve, join} from "node:path";
  const env=process.env;
  const override=["OMO_CODING_AGENT_DIR","SENPI_CODING_AGENT_DIR","PI_CODING_AGENT_DIR"]
    .map(k=>env[k]?.trim()).find(Boolean);
  console.log(override ? resolve(override) : join(env.HOME || env.USERPROFILE || homedir(), ".omo", "agent"));
')" || exit
SRC="$REPO/omo/agent/extensions/herdr-presence.js"
DEST="$AGENT_DIR/extensions/herdr-presence.js"
test -f "$SRC" || exit 1
mkdir -p "$AGENT_DIR/extensions"
if test -e "$DEST" || test -L "$DEST"; then
  printf '%s\n' "Already exists; inspect without overwriting: $DEST" >&2
  exit 1
fi
ln -s "$SRC" "$DEST"
```

If you want a separate agent directory instead of `~/.omo/agent`, export the
override before running the recipe, for example
`export OMO_CODING_AGENT_DIR="$HOME/omo-work/agent"`, and use that same
exported value for the ordinary `omo` launches that follow. This project does
not export that variable for you and does not write it to any shell startup
file. The refusal above is deliberate: if `$DEST` already resolves to `$SRC`,
the extension is already installed and the command exits without touching it.

Some filesystems and editors don't preserve symlinks. Use a copy instead:
run the same recipe above through the `mkdir -p` and the `test -e "$DEST" ||
test -L "$DEST"` refusal, then replace only the final `ln -s "$SRC" "$DEST"`
line with this `COPYFILE_EXCL` copy, which fails closed the same way the
symlink line does if `$DEST` already exists:

```bash
node --input-type=module -e '
  import {copyFileSync, constants} from "node:fs";
  copyFileSync(process.argv[1], process.argv[2], constants.COPYFILE_EXCL);
' "$SRC" "$DEST"
```

Don't run the symlink recipe to completion and then copy on top of it; the
copy would fail because the destination already exists. Swap the last line
before you run it.

### Reload, new session, and normal exit

A native `/reload` or a new session in the same pane keeps reporting the
same `omo` entry; it does not release and re-add it. Quitting OMO normally
releases the entry. The extension also installs a synchronous Node `exit`
handler as a fallback when OMO's quit flow is skipped. `launch.sh` remains
alive until that Node process stops and performs one final matching release
before the Herdr pane can disappear. Its `HUP`, `INT`, and `TERM` traps run
the same cleanup before preserving signal termination. An unavailable Herdr
transport or `SIGKILL` of the launcher can still leave an entry behind,
because neither cleanup path can run successfully.

### Transport failure recovery

Each report or release call is bounded to one second and never retried on a
timer. If a report call fails, OMO shows a warning in the current TUI naming
the failed visibility and telling you to `/reload` once the transport is
available again; the next native session start or `/reload` for that pane
retries once, with no background retry loop in between. A release or
process-exit failure instead goes to stderr, since the TUI may already be
gone by the time exit runs. That recovery instruction only covers a Herdr
socket or binary that comes back; it does not change a process's inherited
`HERDR_BIN_PATH` after the fact. If `HERDR_BIN_PATH` was wrong or missing for
that pane, fix the environment and relaunch OMO in it. If a pane's OMO
already stopped and Herdr still shows a stale `omo` row for it, confirm the
process is gone, then release the entry directly with the same identity the
extension would have used:

```bash
herdr pane release-agent "$PANE_ID" --source custom:omo-presence --agent omo
```

Use the actual Herdr pane ID for that pane, from `herdr pane list` or the
Agents view. Don't release an entry for a pane where OMO is still running;
its next native session start or `/reload` reports it again, not this
cleanup command.

### Uninstall

Resolve `SRC` and `DEST` the same way as install. Confirm `DEST` is the
installed artifact, either `readlink "$DEST"` equals `"$SRC"` for a symlink
or `cmp "$DEST" "$SRC"` for a copy, then remove only that file:

```bash
rm "$DEST"
```

Don't remove the whole `extensions` directory; other extensions may live
there. After removing the file, use OMO's native `/reload` or quit and
relaunch: native extension removal detects the missing installed path and
releases that pane's entry once, with no timer or background report cycle
involved. A pane with the extension still installed is unaffected.

### Tests

```bash
bun test omo/herdr-presence.test.js
```

The tests exercise the default factory through its runtime seam: argv and
addressing, eligibility per OMO mode, listener handoff across reload and
rebuild, matching removal and quit cleanup, pane isolation, and a real Node
child for the process-exit fallback. They don't call the network or Herdr
itself.

### Unsupported

This extension and launcher make no promise around: an identity that ages out
on its own, cleanup after `SIGKILL` of the launcher, delivery that survives a
Herdr server restart, or coverage of other programs that embed and launch OMO.
It reports presence only. It does not report
task status, session metadata, or completion, and it does not read or send
model output.
