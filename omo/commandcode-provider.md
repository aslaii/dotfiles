# Command Code provider setup

OMO Native uses the official `@commandcode/pi-commandcode-provider` plugin.
OMP uses a separate custom provider because it cannot load pi extensions.
The OMP API key stays in the macOS Keychain.

Model IDs differ between clients:

```text
OMO: command-code/deepseek/deepseek-v4.1-flash
OMP: commandcode/deepseek/deepseek-v4.1-flash
```

## 1. Store the API key

Run this once on each machine:

```bash
security add-generic-password -U -a "$USER" -s commandcode-api-key -w
```

`-w` with no value makes `security` prompt for the key, so the key does not land in
the shell history. `-U` updates the entry when it already exists.

OMP reads the key at request time with this command:

```bash
security find-generic-password -w -s commandcode-api-key
```

OMO Native authenticates with `/login command-code` and stores the API key in
`~/.omo/agent/auth.json`. A Command Code CLI login is not shared with OMO.
The plugin also accepts `CMD_API_KEY` or `COMMAND_CODE_API_KEY` from the
environment. API access requires a GOAT-or-higher plan; the Go plan only
authorizes the Command Code CLI. The Keychain entry above is only for OMP.

Linux has no `security` command. Replace the read command in the OMP provider block with
the local secret tool, or start the client with the key in the environment.

## 2. Install the official provider in OMO Native

The tracked `agent/settings.json` includes `npm:@commandcode/pi-commandcode-provider`.
Restore installs it and the plugin discovers models and API routes live.
No hand-maintained DeepSeek override is required. Restart OMO after installation.

## 3. Add the provider to OMP

File: `~/.omp/agent/models.yml`

```yaml
providers:
  commandcode:
    baseUrl: https://api.commandcode.ai/provider/v1
    api: openai-completions
    apiKey: "!security find-generic-password -w -s commandcode-api-key"
    authHeader: true
    compat:
      supportsDeveloperRole: false
      supportsReasoningEffort: true
      thinkingFormat: openai
      disableReasoningOnToolChoice: true
    discovery:
      type: openai-models-list
      injectV1: false
    modelOverrides:
      deepseek/deepseek-v4.1-flash:
        reasoning: true
        input: [text, image]
        contextWindow: 1000000
        maxTokens: 65536
        thinking:
          mode: effort
          efforts: [low, medium, high, xhigh, max]
```

OMP discovers the full Command Code plan catalog live via `discovery` (an
`openai-models-list` call against the provider's `/models` endpoint) instead
of a static `models:` list. `modelOverrides` only patches the entries OMP
needs richer metadata for (thinking efforts, context window, image input);
every other discovered model, including `meta/muse-spark-1.3-contributor`,
is used with its discovered defaults.

OMP accepts only `openai` for `thinkingFormat` and rejects `deepseek`. Start OMP
once and it creates `models.yml` when the file is absent.

ZDR is allowed but not enforced. The official plugin sends `x-cmd-zdr: 1`
only when `CMD_ZDR=1`; leaving it unset lets the gateway select any
upstream, including ZDR routes, at its available price. OMP likewise
does not force the ZDR header.

## 4. Verify

```bash
omo --list-models command-code
omp models find commandcode
```

Both should list the model under their respective provider IDs:

```text
command-code  deepseek/deepseek-v4.1-flash
commandcode   deepseek/deepseek-v4.1-flash
```

If OMO requests fail with 403, use `/login command-code` with a GOAT-or-higher
plan API key from Studio. A missing OMP Keychain entry needs step 1.

## 5. Route models through it

Registration alone adds no routing. The fallback order lives in three places:

| Client | File | Keys |
| --- | --- | --- |
| OMO Native | `~/.omo/omo.jsonc` | `categories`, `agents`, and the `opus-main` profile |
| OMO session | `~/.omo/agent/settings.json` | `favoriteModels`, `enabledModels`, `recommendedModels`, `retry.fallbackChains` |
| OMP | `~/.omp/agent/config.yml` | `modelRoles`, `retry.fallbackChains` |
| OMP budget overlay | `omp/budget.yml` (tracked; `--config` overlay for `omp-budget`) | `modelRoles`, `retry.fallbackChains` |

`~/.omo/agent/models-store.json` is a provider catalog cache. Do not edit it.

OMO uses `command-code/...` through the official plugin; OMP still uses
`commandcode/...` through its custom OpenAI-compatible provider.

The default order used in `~/.omp/agent/config.yml`:

1. Claude first, because company policy says to use it.
2. `commandcode/deepseek/deepseek-v4.1-flash` next. Heavy lanes (`deep`,
   `ultrabrain`, `plan-reviewer`, `oracle`) run it at `max`.
3. Free Muse Spark as the zero-cost backstop.
4. GPT last, and only while the Codex account is up.

`omp/budget.yml` replaces that order entirely with a plan-only stack: the
Command Code DeepSeek tier for reasoning roles, the plan-hosted Muse Spark
1.3 Contributor (`commandcode/meta/muse-spark-1.3-contributor`, the plan's
cheapest capable model) for grunt lanes, and the free, rate-limited
OpenCode Zen Muse Contributor endpoint only as a last-resort backstop. No
role or fallback edge in that overlay reaches Claude, GPT, or a paid Zen
model.

The tracked copies of the routing files are `omo/omo.jsonc`, `omo/agent/settings.json`,
`omp/agent/config.yml`, and `omp/agent/models.yml`. They restore on a new machine. The
OMO package is tracked in `omo/agent/settings.json`. The OMP provider block (step 3) is tracked in `omp/agent/models.yml`
and restores with the other OMP files.
