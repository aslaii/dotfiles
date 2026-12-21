import { readFileSync } from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";

const ENTRY_TYPE = "omo.mode-status";
const CAVEMAN_LEVELS = ["lite", "full", "ultra", "wenyan-lite", "wenyan-full", "wenyan-ultra", "off"];

function compact(value, digits) {
  return value.toFixed(digits).replace(/\.?0+$/, "");
}

export function formatTokens(tokens) {
  if (tokens >= 1_000_000) return `${compact(tokens / 1_000_000, 2)}M`;
  if (tokens >= 100_000) return `${Math.round(tokens / 1_000)}K`;
  if (tokens >= 1_000) return `${compact(tokens / 1_000, 1)}K`;
  return String(tokens);
}

function savedModes(entries) {
  for (let index = entries.length - 1; index >= 0; index -= 1) {
    const entry = entries[index];
    if (entry.type !== "custom" || entry.customType !== ENTRY_TYPE) continue;
    const caveman = CAVEMAN_LEVELS.includes(entry.data?.caveman) ? entry.data.caveman : "lite";
    return { caveman };
  }
  return { caveman: "lite" };
}

function totalTokens(ctx) {
  const usage = ctx.sessionManager.getUsageTotals();
  return usage.input + usage.output + usage.cacheRead + usage.cacheWrite;
}

function modeDirective(systemPrompt, modes, cavemanSkill) {
  return `${systemPrompt}${cavemanSkill ? `\n\n${cavemanSkill}` : ""}

<omo-session-modes>
Current session modes override their startup defaults:
- Caveman: ${modes.caveman}
Apply these exact levels until changed in this session.
</omo-session-modes>`;
}

export default function modeStatus(pi, { readSkill = readFileSync } = {}) {
  let modes = { caveman: "lite" };
  let context;
  const agentDir = process.env.OMO_CODING_AGENT_DIR || join(homedir(), ".omo", "agent");
  const cavemanSkillPath = join(agentDir, "git/github.com/JuliusBrussee/caveman/skills/caveman/SKILL.md");

  const prependDirectModes = (prompt) => {
    const ponytail = readSkill(join(agentDir, "npm/node_modules/@dietrichgebert/ponytail/skills/ponytail/SKILL.md"), "utf8");
    const caveman = readSkill(cavemanSkillPath, "utf8");
    return `${ponytail}\n\n${caveman}\n\n<omo-session-modes>\n- Caveman: lite\n- Ponytail: full\n</omo-session-modes>\n\n${prompt}`;
  };

  const render = (ctx) => {
    context = ctx;
    if (!ctx.hasUI) return;
    ctx.ui.setStatus("10-caveman", `Caveman: ${modes.caveman.toUpperCase()}`);
    ctx.ui.setStatus("30-total-tokens", `Total tokens: ${formatTokens(totalTokens(ctx))}`);
  };

  const save = (ctx) => {
    pi.appendEntry(ENTRY_TYPE, { ...modes });
    render(ctx);
  };

  const command = (name, levels) => ({
    description: `Show or set ${name} mode`,
    argumentHint: `[${levels.join("|")}]`,
    getArgumentCompletions: (prefix) => levels
      .filter((level) => level.startsWith(prefix.trim().toLowerCase()))
      .map((level) => ({ value: level, label: level })),
    handler: async (args, ctx) => {
      const level = args.trim().toLowerCase();
      if (!level) {
        ctx.ui.notify(`${name}: ${modes[name].toUpperCase()}`, "info");
        return;
      }
      if (!levels.includes(level)) {
        ctx.ui.notify(`Usage: /${name} ${levels.join("|")}`, "error");
        return;
      }
      modes = { ...modes, [name]: level };
      save(ctx);
      ctx.ui.notify(`${name}: ${level.toUpperCase()}`, "info");
    },
  });

  pi.registerCommand("caveman", command("caveman", CAVEMAN_LEVELS));
  pi.on("tool_call", (event) => {
    if (event.toolName === "task") {
      const args = event.input;
      if (Array.isArray(args.tasks)) {
        for (const task of args.tasks) {
          if (task.subagent_type || (!task.category && args.subagent_type)) {
            task.prompt = prependDirectModes(task.prompt);
          }
        }
      } else if (args.subagent_type) {
        args.prompt = prependDirectModes(args.prompt);
      }
    } else if (event.toolName === "workpool" && event.input.op === "create" && event.input.agent?.subagent_type) {
      event.input.agent.prompt = prependDirectModes(event.input.agent.prompt);
    }
  });

  pi.on("session_start", (_event, ctx) => {
    modes = savedModes(ctx.sessionManager.getEntries());
    render(ctx);
  });

  pi.on("input", (event, ctx) => {
    const text = event.text.trim().toLowerCase();
    if (text === "normal mode") {
      modes = { caveman: "off" };
      save(ctx);
    } else if (text.includes("stop caveman")) {
      modes = { ...modes, caveman: "off" };
      save(ctx);
    }
    return { action: "continue" };
  });

  pi.on("before_agent_start", (event) => ({
    systemPrompt: modeDirective(event.systemPrompt, modes, modes.caveman === "off" ? "" : readSkill(cavemanSkillPath, "utf8")),
  }));

  pi.on("agent_settled", (_event, ctx) => render(ctx));

  pi.on("session_shutdown", () => {
    if (!context?.hasUI) return;
    context.ui.setStatus("10-caveman", undefined);
    context.ui.setStatus("30-total-tokens", undefined);
  });
}
