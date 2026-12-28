// Brings the news of a run into MAIN, the session the owner talks to. omp loads this in every session.
import { readFileSync } from "node:fs";
import { homedir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const POLL_MS = 10_000;
const RETRY_MS = 300_000;
const OVERDRIVE = join(dirname(fileURLToPath(import.meta.url)), "../bin/overdrive");
const HOME = process.env.OVERDRIVE_HOME || join(homedir(), ".omp/overdrive");

function runOf(ctx) {
	try {
		return readFileSync(join(HOME, "mains", ctx.sessionManager.getSessionId()), "utf8").trim();
	} catch {
		return null;
	}
}

const textOf = ({ content }) => (typeof content === "string" ? content : content.map((part) => part.text ?? "").join(""));

const newsText = (run, lines) =>
	`[overdrive] News from the run ${run}. Tell the owner, as skill://overdrive says under "When news arrives".\n\n${lines.join("\n\n")}`;

// omp calls this factory again for every subagent, so no state may live outside it.
export default function (pi) {
	if (process.env.OD_WORKER) return;
	let underWay = null;
	let polling = false;
	let toldProblem = null;

	async function overdrive(run, ...args) {
		const { code, stdout, stderr } = await pi.exec(OVERDRIVE, ["feed", "--run", run, ...args], { timeout: 60_000 });
		if (code !== 0) throw new Error(`overdrive feed ${args.join(" ")} failed: ${stderr}`);
		return stdout;
	}

	async function poll(ctx) {
		const run = runOf(ctx);
		if (!run || polling) return;
		const failedOrLost = underWay && ctx.isIdle() && Date.now() - underWay.at >= RETRY_MS;
		if (underWay && !failedOrLost) return;
		polling = true;
		try {
			const { events, problem } = JSON.parse(await overdrive(run, "--unread"));
			const lines = events.map(({ seq, text }) => `#${seq} ${text}`);
			if (problem && problem !== toldProblem) lines.push(problem);
			toldProblem = problem;
			if (!lines.length || runOf(ctx) !== run) return;
			const text = newsText(run, lines);
			underWay = { run, text, seq: events.at(-1)?.seq, at: Date.now(), arrived: false };
			// omp shows its advisors only the start of a custom message, and they then call the rest invented.
			pi.sendUserMessage(text, { deliverAs: "followUp", attribution: "agent" });
		} finally {
			polling = false;
		}
	}

	pi.on("session_start", async (_e, ctx) => {
		if (ctx.agent?.kind === "main") ctx.setInterval(() => poll(ctx), POLL_MS);
	});
	pi.on("session_switch", async () => { underWay = null; });

	pi.on("message_start", async (e) => {
		if (underWay && e?.message?.role === "user" && textOf(e.message).includes(underWay.text)) underWay.arrived = true;
	});
	pi.on("agent_end", async (e) => {
		if (!underWay?.arrived || e?.willContinue) return;
		const answer = e.messages?.findLast((message) => message.role === "assistant");
		if (!answer || ["error", "aborted"].includes(answer.stopReason)) return;
		const { run, seq } = underWay;
		if (seq) await overdrive(run, "--seen", String(seq));
		underWay = null;
	});
}
