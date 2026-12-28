import assert from "node:assert/strict";
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { after, beforeEach, describe, mock, test } from "node:test";

const home = mkdtempSync(join(tmpdir(), "od-main-"));
process.env.OVERDRIVE_HOME = home;
delete process.env.OD_WORKER;
const { default: main } = await import("../ext/overdrive-main.js");

describe("the news in MAIN", () => {
	let unread, seen, now;
	mock.method(Date, "now", () => now);
	after(() => rmSync(home, { recursive: true }));
	beforeEach(() => {
		[unread, seen, now] = [[{ seq: 4, text: "It works" }], [], 1_000_000];
		mkdirSync(join(home, "mains"), { recursive: true });
		writeFileSync(join(home, "mains", "s1"), "shop-1");
	});

	async function session({ id = "s1", kind = "main" } = {}) {
		const handlers = {};
		const s = { sent: [], calls: 0 };
		const pi = {
			on: (name, handler) => { handlers[name] = handler; },
			exec: async (_program, args) => {
				s.calls++;
				if (args.includes("--seen")) seen.push(args.slice(1));
				return { code: 0, stderr: "", stdout: JSON.stringify({ events: unread, problem: null }) };
			},
			sendUserMessage: (content) => s.sent.push(content),
		};
		const ctx = {
			agent: { kind },
			sessionManager: { getSessionId: () => id },
			setInterval: (run) => { s.poll = run; },
			isIdle: () => true,
		};
		main(pi);
		s.emit = (name, event = {}) => handlers[name](event, ctx);
		s.answer = async (stopReason) => {
			await s.emit("message_start", { message: { role: "user", content: [{ type: "text", text: s.sent.at(-1) }] } });
			await s.emit("agent_end", { messages: [{ role: "assistant", stopReason }] });
		};
		await s.emit("session_start");
		return s;
	}

	test("news wakes MAIN, and counts as told only after its answer", async () => {
		const s = await session();
		await s.poll();
		await s.poll();
		assert.equal(s.sent.length, 1);
		assert.match(s.sent[0], /#4 It works/);
		await s.emit("message_start", { message: { role: "user", content: "How is it going?" } });
		await s.emit("agent_end", { messages: [{ role: "assistant", stopReason: "stop" }] });
		assert.deepEqual(seen, [], "that turn ended before the news arrived");
		await s.answer("stop");
		assert.deepEqual(seen, [["--run", "shop-1", "--seen", "4"]]);
	});

	test("news of a failed answer comes again after five minutes, not at once", async () => {
		for (const stopReason of ["error", "aborted"]) {
			const s = await session();
			await s.poll();
			await s.answer(stopReason);
			now += 290_000;
			await s.poll();
			assert.equal(s.sent.length, 1);
			now += 10_000;
			await s.poll();
			assert.equal(s.sent.length, 2);
		}
		assert.deepEqual(seen, []);
	});

	test("a restarted MAIN gets untold news at once", async () => {
		await (await session()).poll();
		const restarted = await session();
		await restarted.poll();
		assert.equal(restarted.sent.length, 1);
	});

	test("other sessions and subagents ask for nothing", async () => {
		const other = await session({ id: "s2" });
		await other.poll();
		assert.equal(other.calls, 0);
		assert.equal((await session({ kind: "sub" })).poll, undefined);
	});
});
