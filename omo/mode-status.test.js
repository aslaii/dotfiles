import { expect, test } from "bun:test";
import { readFile } from "node:fs/promises";
import modeStatus, { formatTokens } from "./agent/extensions/mode-status.js";

function fixture({ totals = {}, entries = [] } = {}) {
  const handlers = new Map();
  const commands = new Map();
  const statuses = new Map();
  const notices = [];
  const appended = [];
  const api = {
    on: (event, handler) => handlers.set(event, handler),
    registerCommand: (name, command) => commands.set(name, command),
    appendEntry: (customType, data) => appended.push({ customType, data }),
  };
  const ctx = {
    hasUI: true,
    ui: {
      setStatus: (key, text) => statuses.set(key, text),
      notify: (...notice) => notices.push(notice),
    },
    sessionManager: {
      getEntries: () => entries,
      getUsageTotals: () => ({
        input: 0,
        output: 0,
        cacheRead: 0,
        cacheWrite: 0,
        cost: 0,
        latestCacheHitRate: undefined,
        ...totals,
      }),
    },
  };
  modeStatus(api, { readSkill: (path) => path.includes("/ponytail/") ? "PONYTAIL SKILL" : "CAVEMAN SKILL" });
  return { handlers, commands, statuses, notices, appended, ctx };
}

test("session start shows Caveman mode and cumulative tokens", async () => {
  const f = fixture({
    totals: { input: 40_000, output: 4_000, cacheRead: 70_000, cacheWrite: 0 },
  });

  await f.handlers.get("session_start")({ reason: "startup" }, f.ctx);

  expect([...f.statuses.values()]).toEqual([
    "Caveman: LITE",
    "Total tokens: 114K",
  ]);
});

test("Caveman command persists its level without claiming Ponytail", async () => {
  const f = fixture();
  await f.handlers.get("session_start")({ reason: "startup" }, f.ctx);

  await f.commands.get("caveman").handler("ultra", f.ctx);
  const result = await f.handlers.get("before_agent_start")({
    prompt: "continue",
    systemPrompt: "base",
  }, f.ctx);

  expect([...f.commands.keys()]).toEqual(["caveman"]);
  expect(f.statuses.get("10-caveman")).toBe("Caveman: ULTRA");
  expect(f.appended.at(-1)).toEqual({
    customType: "omo.mode-status",
    data: { caveman: "ultra" },
  });
  expect(result.systemPrompt).toContain("<omo-session-modes>");
  expect(result.systemPrompt).toContain("CAVEMAN SKILL");
  expect(result.systemPrompt).not.toContain("Ponytail:");
});

test("resumed sessions restore Caveman from older entries", async () => {
  const f = fixture({
    entries: [
      { type: "custom", customType: "omo.mode-status", data: { caveman: "full", ponytail: "lite" } },
    ],
  });

  await f.handlers.get("session_start")({ reason: "resume" }, f.ctx);

  expect(f.statuses.get("10-caveman")).toBe("Caveman: FULL");
});

test("direct task receives both skills and default modes", async () => {
  const f = fixture();
  const event = { toolName: "task", input: { subagent_type: "explore", prompt: "Find files" } };

  await f.handlers.get("tool_call")(event);

  expect(event.input.prompt).toStartWith("PONYTAIL SKILL\n\nCAVEMAN SKILL");
  expect(event.input.prompt).toContain("<omo-session-modes>");
  expect(event.input.prompt).toEndWith("Find files");
});

test("mixed task batch leaves category prompts alone", async () => {
  const f = fixture();
  const event = {
    toolName: "task",
    input: { tasks: [
      { category: "deep-low", prompt: "Category task" },
      { subagent_type: "explore", prompt: "Direct task" },
    ] },
  };

  await f.handlers.get("tool_call")(event);

  expect(event.input.tasks[0].prompt).toBe("Category task");
  expect(event.input.tasks[1].prompt).toContain("PONYTAIL SKILL\n\nCAVEMAN SKILL");
});

test("direct workpool worker receives both skills", async () => {
  const f = fixture();
  const event = {
    toolName: "workpool",
    input: { op: "create", agent: { subagent_type: "explore", prompt: "Process item" } },
  };

  await f.handlers.get("tool_call")(event);

  expect(event.input.agent.prompt).toContain("PONYTAIL SKILL\n\nCAVEMAN SKILL");
  expect(event.input.agent.prompt).toEndWith("Process item");
});

test("natural stop phrases update only the requested mode", async () => {
  const f = fixture();
  await f.handlers.get("session_start")({ reason: "startup" }, f.ctx);

  const result = await f.handlers.get("input")({
    text: "stop caveman",
    source: "interactive",
  }, f.ctx);

  expect(result).toEqual({ action: "continue" });
  expect(f.statuses.get("10-caveman")).toBe("Caveman: OFF");
  const next = await f.handlers.get("before_agent_start")({ systemPrompt: "base" }, f.ctx);
  expect(next.systemPrompt).not.toContain("CAVEMAN SKILL");
});

test("settled turn refreshes cumulative token status after usage is committed", async () => {
  const totals = { input: 900, output: 100, cacheRead: 0, cacheWrite: 0 };
  const f = fixture({ totals });
  await f.handlers.get("session_start")({ reason: "startup" }, f.ctx);
  totals.cacheRead = 1_500;

  await f.handlers.get("agent_settled")({}, f.ctx);

  expect(f.statuses.get("30-total-tokens")).toBe("Total tokens: 2.5K");
});

test("token formatter stays compact and readable", () => {
  expect(formatTokens(0)).toBe("0");
  expect(formatTokens(999)).toBe("999");
  expect(formatTokens(1_000)).toBe("1K");
  expect(formatTokens(2_500)).toBe("2.5K");
  expect(formatTokens(1_250_000)).toBe("1.25M");
});

test("longest mode labels and total fit a compact status budget", async () => {
  const f = fixture({
    totals: { input: 1_250_000 },
    entries: [
      { type: "custom", customType: "omo.mode-status", data: { caveman: "wenyan-ultra", ponytail: "ultra" } },
    ],
  });
  await f.handlers.get("session_start")({ reason: "resume" }, f.ctx);

  expect(Bun.stringWidth([...f.statuses.values()].join(" "))).toBeLessThanOrEqual(70);
});

test("portable restore installs the mode status extension", async () => {
  const manifest = JSON.parse(await readFile(new URL("./restore.json", import.meta.url), "utf8"));

  expect(manifest.resources).toContainEqual({
    source: "agent/extensions/mode-status.js",
    target: ".omo/agent/extensions/mode-status.js",
  });
});
