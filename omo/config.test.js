import { expect, test } from "bun:test";
import { readFile } from "node:fs/promises";

const configFile = new URL("./omo.jsonc", import.meta.url);
const settingsFile = new URL("./agent/settings.json", import.meta.url);
const config = async () => Bun.JSONC.parse(await readFile(configFile, "utf8"));
const settings = async () => JSON.parse(await readFile(settingsFile, "utf8"));

test("portable Native routing uses Geeky Normal and Luna Fast workers", async () => {
  const native = await config();
  const engine = await settings();
  expect(native.model_profile).toBe("geeky-normal");
  expect(native.categories["deep-low"].models[0]).toEqual({
    model: "chatgpt-subscription/gpt-6.1-sol",
    reasoning: "medium",
  });
  expect(native.categories.quick.models[0]).toEqual({
    model: "chatgpt-subscription/gpt-6-luna-fast",
    reasoning: "low",
  });
  expect(native.categories["visual-engineering"].models[0].model).toBe(
    "anthropic-subscription/claude-opus-5-5",
  );
  expect(engine.retry.fallbackChains["anthropic-subscription/claude-sonnet-5-5"]).toEqual([
    "chatgpt-subscription/gpt-6-luna-fast:medium",
    "opencode-go/glm-5.3-flash:low",
  ]);
});

test("premium models stay on high-impact categories and plan agents", async () => {
  const native = await config();
  const primary = (route) => route.models[0].model;
  expect(Object.keys(native.categories).sort()).toEqual([
    "architect", "artistry", "deep-high", "deep-low", "quick",
    "ultrabrain", "unspecified-high", "unspecified-low", "visual-engineering", "writing",
  ]);
  expect(Object.keys(native.agents).sort()).toEqual([
    "explore", "librarian", "omo-native-qa-executor", "plan-consultant", "plan-reviewer",
  ]);
  for (const name of ["architect", "visual-engineering", "unspecified-high", "artistry"]) {
    expect(primary(native.categories[name])).toBe("anthropic-subscription/claude-opus-5-5");
  }
  expect(primary(native.categories["deep-high"])).toBe("chatgpt-subscription/gpt-6.1-sol");
  expect(primary(native.categories.ultrabrain)).toBe("chatgpt-subscription/gpt-6-astra");
  expect(primary(native.categories.writing)).toBe("anthropic-subscription/claude-sonnet-5-5");
  expect(primary(native.agents["plan-consultant"])).toBe("anthropic-subscription/claude-opus-5-5");
  expect(primary(native.agents["plan-reviewer"])).toBe("chatgpt-subscription/gpt-6-astra");
  for (const name of ["explore", "librarian"]) {
    expect(primary(native.agents[name])).toBe("chatgpt-subscription/gpt-6-luna-fast");
  }
});

test("native QA explicitly uses Sol 6.1 and routing has no old Sol selectors", async () => {
  const native = await config();
  expect(native.agents["omo-native-qa-executor"].models).toEqual([
    { model: "chatgpt-subscription/gpt-6.1-sol", reasoning: "medium" },
    { model: "opencode-go/deepseek-v4.1-flash", reasoning: "high" },
  ]);
  for (const value of [native, await settings()]) {
    expect(JSON.stringify(value)).not.toContain("gpt-6-sol");
  }
});

test("JR routes quick tasks to Luna and preserves the explicit Opus profile", async () => {
  const native = await config();
  expect(native.categories.ultrabrain.models[1].model).toBe("opencode-go/deepseek-v4.1-flash");
  expect(native.categories.quick.models[0].model).toBe(
    "chatgpt-subscription/gpt-6-luna-fast",
  );
  expect(native.categories.quick.models[1].model).toBe("opencode-go/glm-5.3-flash");
  expect(native.categories.quick.models.at(-1).model).toBe("opencode-go/glm-5.3-flash");
  expect(native.profiles["opus-main"].model_profile).toBe(
    "anthropic-subscription/claude-opus-5-5:medium",
  );
});

test("configured routes use explicit enabled providers without Pixel Canary", async () => {
  const native = await config();
  const engine = await settings();
  for (const group of ["categories", "agents"]) {
    for (const route of Object.values(native[group] ?? {})) {
      for (const { model } of route.models) {
        expect(model).not.toContain("pixel-canary");
        expect(engine.enabledModels).toContain(model);
      }
    }
  }
  expect(engine.modelServiceTiers["chatgpt-subscription/gpt-6.1-sol"]).toBe("priority");
  expect(engine.modelServiceTiers["chatgpt-subscription/gpt-6-luna"]).toBe("priority");
});

test("main fallback preserves Sol Fast primary and switches providers", async () => {
  const native = await config();
  const engine = await settings();
  expect(engine.defaultProvider).toBe("chatgpt-subscription");
  expect(engine.defaultModel).toBe("gpt-6.1-sol-fast");
  expect(engine.defaultThinkingLevel).toBe("medium");
  expect(engine.retry.modelFallback).toBe(true);
  expect(engine.retry.fallbackChains["anthropic-subscription/claude-opus-5-5"]).toEqual([
    "chatgpt-subscription/gpt-6.1-sol:high",
    "opencode-go/deepseek-v4.1-flash:high",
  ]);
  expect(engine.retry.fallbackChains["chatgpt-subscription/gpt-6.1-sol-fast"]).toEqual([
    "anthropic-subscription/claude-opus-5-5:medium",
  ]);
  for (const [primary, chain] of Object.entries(engine.retry.fallbackChains)) {
    const providers = [primary, ...chain].map((model) => model.split("/")[0]);
    expect(new Set(providers).size).toBe(providers.length);
  }
  expect(native.git_master).toEqual({
    commit_footer: false,
    include_co_authored_by: false,
  });
  expect(engine.packages).toHaveLength(4);
  expect(engine.permission).toEqual({ "*": "allow" });
});

test("native task and team concurrency limits remain eight", async () => {
  const { task } = await config();
  expect(task.default_concurrency).toBe(8);
  expect(task.global_concurrency).toBe(8);
  expect(task.residency_max_children).toBe(8);
  expect(task.team.max_parallel_members).toBe(8);
});

test("JR delegated routes use GPT before OpenCode with provider-distinct fallbacks", async () => {
  const native = await config();
  for (const group of ["categories", "agents"]) {
    for (const [name, route] of Object.entries(native[group])) {
      if (name === "omo-native-qa-executor") {
        expect(route.models).toEqual([
          { model: "chatgpt-subscription/gpt-6.1-sol", reasoning: "medium" },
          { model: "opencode-go/deepseek-v4.1-flash", reasoning: "high" },
        ]);
        continue;
      }
      if (route.models[0].model.startsWith("anthropic-subscription/")) {
        expect(route.models).toHaveLength(3);
        expect(route.models[1].model.startsWith("chatgpt-subscription/")).toBe(true);
      } else {
        expect(route.models).toHaveLength(2);
        expect(route.models[0].model.startsWith("chatgpt-subscription/")).toBe(true);
      }
      expect(route.models.at(-1).model.startsWith("opencode-go/")).toBe(true);
      const providers = route.models.map(({ model }) => model.split("/")[0]);
      expect(new Set(providers).size).toBe(providers.length);
    }
  }
});

test("Astra Fast is blocked without disabling standard Astra or Sol Fast", async () => {
  const models = JSON.parse(await readFile(new URL("./agent/models.json", import.meta.url), "utf8"));
  const blacklist = models.providers["chatgpt-subscription"].blacklist;
  expect(blacklist).toContain("gpt-6-astra-fast");
  expect(blacklist).not.toContain("gpt-6-astra");
  expect(blacklist).not.toContain("gpt-6.1-sol-fast");
  expect(blacklist).not.toContain("gpt-6-luna-fast");
});
