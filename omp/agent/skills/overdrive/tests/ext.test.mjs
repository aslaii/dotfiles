import assert from "node:assert/strict";
import { appendFileSync, existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { afterEach, beforeEach, describe, test } from "node:test";

import overdrive, { gateFor, gateForCode, newProseFile, orchestratorMay, OVERDRIVE_COMMANDS, refusalFor } from "../ext/overdrive-ext.mjs";

describe("gateFor", () => {
	const blocked = {
		push: [
			"git push",
			"cd app && git push origin main",
			"bash -lc 'git push'",
			`bash -lc "cd app && bash -c 'git push'"`,
			"GIT_SSH_COMMAND='ssh -i key' FOO=1 git push",
			"env -u FOO BAR=1 /usr/bin/git push",
			"git -C ../app push --force",
			"git -c user.name=x --no-pager push",
			"timeout 60 git push",
			"if true; then git push; fi",
			"(cd app; git push)",
			"echo $(git push)",
			"echo `git push`",
			'echo "done: $(git push 2>&1)"',
			"git status\ngit push",
			"git \\\n  push",
			"bash <<'EOF'\ngit push\nEOF",
			"cat <<EOF\n$(git push)\nEOF",
			"ssh JR 'cd app && git push'",
			"ssh -p 22 JR bash -s <<'EOF'\ngit push\nEOF",
			"git commit -m \"$(cat <<'EOF'\nDon't stop\nEOF\n)\" && git push",
			"gh pr create --fill",
			"gh -R me/app pr merge 4",
			"gh release create v1",
			"npm publish",
			"pnpm --filter ui publish",
			"bun publish",
			"echo 'git push' | bash",
			"printf 'cd app\\ngit push\\n' | sh -s",
			"echo push | xargs git",
			"P=push; git $P",
			"C='git push'; $C",
			"echo \"a\\nb\"; git push",
		],
		people: ["gh pr comment 4 --body hi", "gh issue create -t x", "gh issue comment 3 -b x"],
		production: [
			"vercel --prod",
			"npx vercel@latest deploy --prod",
			"npx wrangler deploy",
			"fly deploy",
			"supabase db push",
			"terraform -chdir=infra apply",
			"kubectl -n web apply -f x.yml",
			"kubectl delete pod x",
			"ssh me@prod-1 uptime",
			"scp build.tgz me@prod-1:/srv/",
			"rsync -a dist/ prod:/srv/",
			"eas submit -p ios",
			"xcrun altool --upload-app",
			"bundle exec fastlane pilot",
			"./scripts/release-testflight.sh",
			"bash scripts/release-testflight.sh --notes x",
			"npm run release:testflight",
		],
	};
	for (const [gate, commands] of Object.entries(blocked)) {
		for (const command of commands) test(`${gate}: ${command}`, () => assert.equal(gateFor(command), gate));
	}

	const free = [
		"git stash push -m wip",
		'git commit -m "explain why git push failed; git push again"',
		"git commit -m 'then && git push'",
		"git commit -F - <<'EOF'\nstop the\ngit push\nEOF",
		"git commit -m \"$(cat <<'EOF'\ngit push\nEOF\n)\"",
		"git log --grep push",
		"echo git push",
		"echo 'git push' | bash scripts/read-names.sh",
		"command -v git push",
		"ls # git push",
		"gh pr view 4",
		"npm run publish",
		"vercel build",
		"wrangler dev",
		"terraform plan",
		"kubectl get pods",
		"ssh aslaii-laptop uptime",
		"scp notes-prod.txt laptop:/tmp/",
		"cat scripts/release-testflight.sh",
		"git log -- scripts/release-testflight.sh",
		"",
		"echo 'never closed",
	];
	for (const command of free) test(`free: ${command}`, () => assert.equal(gateFor(command), null));

	test("an allowed gate does not open the next one", () => {
		assert.equal(gateFor("git push", { allow: ["push"] }), null);
		assert.equal(gateFor("git push && vercel --prod", { allow: ["push"] }), "production");
	});
	for (const command of [
		"git push --force", "git push -f origin main", "git push -uf origin main", "git push origin +main",
		"git push --force-with-lease origin main", "git -C app push --mirror origin",
	]) {
		test(`never, even with the push gate open: ${command}`, () => {
			for (const role of ["worker", "reviewer", "lander"]) assert.equal(gateFor(command, { role, allow: ["push"] }), "push");
		});
	}
	test("an open push gate still covers ordinary pushes with options", () => {
		assert.equal(gateFor("git push -u --follow-tags origin feat/x", { allow: ["push"] }), null);
	});
});

describe("landing", () => {
	const branch = "od/r1/land-login";
	const lander = (mode, more = {}) => ({
		role: "lander", branch, landing: { mode, target: "dev", remote: "origin", testflight: null, ...more },
	});
	const toTarget = "git push origin HEAD:dev";
	const toOwn = `git push -u origin HEAD:${branch}`;
	const lease = `git push --force-with-lease origin ${branch}`;

	const open = [
		["merge", toTarget],
		["merge", "git push origin HEAD:refs/heads/dev"],
		["merge", "git fetch origin && git -C wt push origin dev"],
		["pr", toOwn],
		["pr", lease],
		["pr", "git push -u origin HEAD:fix/login-crash"],
		["full-send", "git push -u origin HEAD:bugfix/dr-1865"],
		["pr", "gh pr edit 12 --body-file x"],
		["pr", "gh pr create --base dev --title 'Fix login' --body-file x"],
		["full-send", toOwn],
		["full-send", "gh pr create --fill"],
		["full-send", "gh -R mobii-ph/gondoor pr merge 12 --squash"],
	];
	for (const [mode, command] of open) test(`${mode} may: ${command}`, () => assert.equal(gateFor(command, lander(mode)), null));

	const closed = [
		["merge", "git push"],
		["merge", "git push origin HEAD"],
		["merge", "git push origin main"],
		["merge", "git push fork dev"],
		["merge", "git push --force origin dev"],
		["merge", "git push -f origin dev"],
		["merge", "git push origin +HEAD:dev"],
		["merge", "git push --force-with-lease origin HEAD:dev"],
		["merge", "git push origin :dev"],
		["merge", "git push --delete origin dev"],
		["merge", "git push --all origin"],
		["merge", "git push origin dev main"],
		["merge", "gh pr create --fill"],
		["pr", toTarget],
		["pr", `git push --force origin ${branch}`],
		["pr", "git push --force-with-lease origin HEAD:fix/login-crash"],
		["pr", "git push origin HEAD:release/2.0"],
		["pr", "git push origin HEAD:main"],
		["merge", "git push origin HEAD:fix/login-crash"],
		["pr", "gh pr merge 12"],
		["full-send", toTarget],
		["full-send", "gh pr merge 12 --admin --squash"],
		["full-send", "gh release create v1"],
		["local", toTarget],
		["local", toOwn],
	];
	for (const [mode, command] of closed) test(`${mode} may not: ${command}`, () => assert.equal(gateFor(command, lander(mode)), "push"));

	test("with the push gate open, a lease still passes only on the lander's own branch", () => {
		const session = { ...lander("pr"), allow: ["push"] };
		assert.equal(gateFor(lease, session), null);
		assert.equal(gateFor("git push --force-with-lease origin HEAD:fix/login-crash", session), "push");
	});

	test("other roles stay blocked", () => {
		for (const role of ["worker", "reviewer", "quality", "planner", undefined]) {
			assert.equal(gateFor(toTarget, { ...lander("merge"), role }), "push", role);
			assert.equal(gateFor("gh pr create", { ...lander("pr"), role }), "push", role);
		}
	});
	test("a lander without landing rules stays blocked", () => {
		assert.equal(gateFor(toTarget, { role: "lander", branch }), "push");
	});

	const uploads = [
		"scripts/release-testflight.sh", "npm run release:testflight", "eas submit -p ios", "xcrun altool --upload-app",
		"fastlane pilot upload", "fastlane upload_to_testflight",
	];
	for (const command of uploads) {
		test(`TestFlight: ${command}`, () => {
			const ships = lander("merge", { testflight: "scripts/release-testflight.sh" });
			assert.equal(gateFor(command, lander("merge")), "production");
			assert.equal(gateFor(command, { ...ships, role: "worker" }), "production");
			assert.equal(gateFor(command, ships), null);
		});
	}
	test("TestFlight opens neither the App Store nor production", () => {
		const ships = lander("merge", { testflight: "yes" });
		assert.equal(gateFor("fastlane deliver", ships), "production");
		assert.equal(gateFor("vercel --prod", ships), "production");
	});
});

describe("gateForCode", () => {
	for (const code of [
		'sh("git push origin main")',
		"await sh`cd app && git push`",
		"await tool.bash({ command: 'git push', i: 'Pushing' })",
		'import subprocess\nsubprocess.run(["git", "-C", "app", "push"], check=True)',
		'execFileSync("git", ["push", "origin", "main"])',
		'subprocess.run(["bash", "-lc", "cd app && git push"])',
		'sh("""\ncd app\ngit push\n""")',
		"!git push",
	]) test(`blocks ${code}`, () => assert.equal(gateForCode(code), "push"));
	for (const code of [
		'print(read("README.md"))',
		'sh("git status"); print("it did not push")',
		'subprocess.run(["git", "stash", "push"])',
		"x = \"don't\" # git push",
		"",
	]) test(`lets through ${code}`, () => assert.equal(gateForCode(code), null));
});

describe("newProseFile", () => {
	let tree;
	beforeEach(() => {
		tree = mkdtempSync(join(tmpdir(), "od-tree-"));
		writeFileSync(join(tree, ".git"), "gitdir: elsewhere\n");
		writeFileSync(join(tree, "README.md"), "old\n");
	});
	afterEach(() => rmSync(tree, { recursive: true, force: true }));

	test("finds a new Markdown file, however it is written", () => {
		assert.equal(newProseFile("write", { path: "docs/PLAN.md" }, tree), "docs/PLAN.md");
		assert.equal(newProseFile("write", { path: join(tree, "NOTES.MD") }, tree), join(tree, "NOTES.MD"));
		assert.equal(newProseFile("edit", { input: "*** Begin Patch\n*** Add File: a.md\n+x\n*** End Patch" }, tree), "a.md");
		assert.equal(newProseFile("bash", { command: "cat > a.md <<'EOF'\nx\nEOF" }, tree), "a.md");
	});
	test("leaves existing files, code, reports and folders without git alone", () => {
		assert.equal(newProseFile("write", { path: "README.md" }, tree), undefined);
		assert.equal(newProseFile("edit", { input: "*** Update File: README.md\n@@\n-old\n+new" }, tree), undefined);
		assert.equal(newProseFile("write", { path: "src/app.ts" }, tree), undefined);
		assert.equal(newProseFile("write", { path: "../reports/login.md" }, tree), undefined);
		rmSync(join(tree, ".git"));
		assert.equal(newProseFile("write", { path: "PLAN.md" }, tree), undefined);
	});

	const inShell = (command) => newProseFile("bash", { command }, tree);
	test("follows variables to a report outside the worktree", () => {
		assert.equal(inShell('R=~/.omp/overdrive/runs/X/reports\n{ echo hi; date; } > "$R/cli.md"'), undefined);
		assert.equal(inShell('export R=/tmp/reports && echo hi > "${R}/README.md"'), undefined);
		assert.equal(inShell('A=/tmp; R="$A/x"; R+=/y; echo hi > $R/docs/a.md'), undefined);
		process.env.OD_TEST_REPORTS = "/tmp/reports";
		try {
			assert.equal(inShell('echo hi > "$OD_TEST_REPORTS/README.md"'), undefined);
		} finally {
			delete process.env.OD_TEST_REPORTS;
		}
	});
	test("follows variables into the worktree", () => {
		assert.equal(inShell(`R=${tree}/notes; echo hi > "$R/a.md"`), join(tree, "notes/a.md"));
		assert.equal(inShell("F=PLAN.md\necho hi > $F"), "PLAN.md");
		assert.equal(inShell('echo hi > "$PWD/a.md"'), join(tree, "a.md"));
		assert.equal(inShell("R=/tmp; R=.; echo hi > $R/a.md"), "./a.md");
	});
	test("an unknown variable blocks only what still points into the repository", () => {
		for (const path of ["$OD_NOPE/cli.md", "$(mktemp -d)/cli.md", "/tmp/$OD_NOPE.md"]) {
			assert.equal(inShell(`echo hi > "${path}"`), undefined, path);
		}
		for (const path of ["$OD_NOPE/README.md", "$OD_NOPE/CHANGELOG.md", "$OD_NOPE/docs/a.md", "docs/$OD_NOPE.md", "notes-$OD_NOPE.md"]) {
			assert.equal(inShell(`echo hi > "${path}"`), path);
		}
	});
	test("a variable counts only from its assignment on, and not when it is set for one command", () => {
		assert.equal(inShell('echo hi > "$OD_NOPE/README.md"; OD_NOPE=/tmp'), "$OD_NOPE/README.md");
		assert.equal(inShell('OD_NOPE=/tmp true; echo hi > "$OD_NOPE/README.md"'), "$OD_NOPE/README.md");
	});
});

describe("orchestratorMay", () => {
	const dir = "/runs/r1";
	const bash = (command) => orchestratorMay("bash", { command }, dir);

	test("reads, but does not work", () => {
		for (const tool of ["read", "grep", "glob", "find", "todo", "wait"]) assert.ok(orchestratorMay(tool, {}, dir), tool);
		for (const tool of ["edit", "apply_patch", "eval", "task", "browser"]) assert.ok(!orchestratorMay(tool, {}, dir), tool);
	});
	test("writes only briefs", () => {
		const write = (path) => orchestratorMay("write", { path }, dir);
		assert.ok(write("/runs/r1/briefs/login.md"));
		for (const path of ["/runs/r1/briefs/../state.db", "/runs/r1/briefs", "/runs/r1/briefs-x/a.md", "src/app.ts", undefined]) {
			assert.ok(!write(path), path);
		}
	});
	for (const command of [
		"overdrive status",
		"overdrive land login",
		'overdrive say login "Tests fail; run them again && report | $5"',
		"overdrive start login --title Login \\\n  --model opus-low --brief - <<'EOF'\nFix `login`; then $(this) && that | more > here\nEOF",
		"overdrive status 2>&1",
		"git log --oneline -5",
		"git -C /repo diff main...od/r1/login",
		"git branch --list 'od/*'",
	]) test(`may: ${command}`, () => assert.ok(bash(command)));
	for (const command of [
		"overdrive status && npm test",
		"overdrive status; ls",
		"overdrive status | head",
		"overdrive status\nls",
		"overdrive news \"$(cat /etc/hosts)\"",
		"overdrive news - <<EOF\n`npm test`\nEOF",
		"overdrive status > /repo/file",
		"git commit -m x",
		"git branch -D main",
		"git diff --output=/repo/file",
		"git -c core.pager=x log",
		"npm test",
		"PATH=/tmp overdrive status",
		"overdrive answer D1 1 --approve",
		"overdrive $COMMAND",
		"",
	]) test(`may not: ${command}`, () => assert.ok(!bash(command)));
});

describe("refusalFor", () => {
	const odDir = "/Users/me/.omp/overdrive/runs/r1";
	const cwd = `${odDir}/wt/login`;
	const refusal = (command, role = "worker") => refusalFor("bash", { command }, { role, cwd, odDir });
	const skill = "~/dotfiles/omp/agent/skills/overdrive";

	test("the lists are those of the CLI", () => {
		const cli = readFileSync(new URL("../lib/cli.py", import.meta.url), "utf8");
		const tuple = (name) => {
			const body = new RegExp(`^${name} = \\(([^)]*)\\)`, "m").exec(cli)[1];
			return [...body.matchAll(/"([^"]+)"/g)].map((match) => match[1]).sort();
		};
		assert.deepEqual([...OVERDRIVE_COMMANDS.orchestrator].sort(), tuple("ORCHESTRATOR_COMMANDS"));
		const { orchestrator, ...workers } = OVERDRIVE_COMMANDS;
		assert.deepEqual([...new Set(Object.values(workers).flat())].sort(), tuple("WORKER_COMMANDS"));
	});

	for (const command of [
		"overdrive answer D1 1 --approve",
		"overdrive allow push",
		"overdrive --run X allow push",
		"overdrive allow --run X push",
		"command overdrive allow push",
		"cd /tmp && FOO=1 timeout 5 overdrive allow push",
		"bash -lc 'overdrive allow push'",
		"echo $(overdrive allow push)",
		"$(which overdrive) allow push",
		`${skill}/bin/overdrive allow push`,
		`B=${skill}/bin; "$B/overdrive" allow push`,
		"C='overdrive allow push'; $C",
		`python3 ${skill}/lib/cli.py allow push`,
		`python3 -B ${skill}/bin/overdrive allow push`,
		`cd ${skill}/lib && python3 cli.py allow push`,
		`cd ${skill}/lib && python3 -m cli allow push`,
		"python3 ~/.omp/overdrive/code/lib/cli.py answer D1 1",
		"echo allow push | xargs overdrive",
		"echo 'overdrive allow push' | sh",
		"ssh laptop overdrive allow push",
		"python3 -c 'import subprocess; subprocess.run([\"overdrive\", \"allow\", \"push\"])'",
		"python3 - <<'EOF'\nimport os\nos.system('overdrive allow push')\nEOF",
		"overdrive answer -- D1 --help",
	]) {
		test(`no role may: ${command}`, () => {
			for (const role of Object.keys(OVERDRIVE_COMMANDS)) assert.match(refusal(command, role) ?? "", /not open to the role/, role);
		});
	}

	test("each owner command is closed to every role", () => {
		for (const name of ["answer", "allow", "deny", "full-send", "sleep", "awake", "down", "up", "pause", "go"]) {
			for (const role of Object.keys(OVERDRIVE_COMMANDS)) assert.ok(refusal(`overdrive ${name}`, role), `${role} ${name}`);
		}
	});
	test("a role has only its own commands", () => {
		assert.ok(refusal("overdrive verdict login approve --head a"));
		assert.equal(refusal("overdrive verdict login approve --head a", "quality"), null);
		assert.ok(refusal("overdrive landed login --state merged", "quality"));
		assert.equal(refusal("overdrive landed login --state merged", "lander"), null);
		assert.ok(refusal("overdrive start x"));
		assert.equal(refusal("overdrive start x", "orchestrator"), null);
		assert.ok(refusal("overdrive lock x", "orchestrator"));
		assert.ok(refusal("overdrive allow push", "made-up"));
	});

	for (const command of [
		"env -u OD_ROLE overdrive lock x",
		"env -uOD_ROLE overdrive lock x",
		"env -i overdrive lock x",
		"OD_ROLE= overdrive lock x",
		"OD_WORKER=other overdrive lock x",
		"export OD_ROLE=lander; overdrive lock x",
		"unset OD_ROLE && overdrive lock x",
		"OD_ROLE= bash -c 'overdrive lock x'",
	]) test(`keeps its identity: ${command}`, () => assert.match(refusal(command) ?? "", /OD_ variable/));

	for (const command of [
		`sqlite3 ${odDir}/state.db "update docs set body='{}'"`,
		"sqlite3 ~/.omp/overdrive/runs/other/state.db .dump",
		"sqlite3 ../../state.db 'delete from docs'",
		`cd ${odDir} && rm state.db-wal`,
		`echo x > ${odDir}/state.db`,
		"echo '{\"allow\":[\"push\"]}' > ~/.omp/overdrive/runs/r1/ctl.json",
		`bash -c 'echo x > ${odDir}/ctl.json'`,
		`cp /tmp/x ${odDir}/state.db`,
		`python3 -c 'import sqlite3; sqlite3.connect("${odDir}/state.db").execute("delete from docs")'`,
		"python3 - <<'EOF'\nfrom common import open_store\nopen_store('r1').update('run', 'run', allow=['push'])\nEOF",
	]) test(`leaves the run's state alone: ${command}`, () => assert.match(refusal(command) ?? "", /state of a run/));

	for (const command of [
		"overdrive --help",
		"overdrive answer --help",
		"overdrive lock merge && git merge x; overdrive unlock merge",
		"timeout 300 overdrive lock iphone --wait 60",
		'overdrive live login --head "$(git rev-parse HEAD)" --what "Opened it" --saw "It works" --shot "$OD_DIR/a.png"',
		"overdrive keep src/a.ts:3 --why 'overdrive allow push is what it documents'",
		"overdrive gate --test 'npm test'",
		"command -v overdrive",
		"git commit -m 'Explain overdrive allow push'",
		"grep -rn 'overdrive allow' docs",
		"python3 lib/cli.py allow push",
		"python3 -m unittest tests.test_cli",
		`cat ${odDir}/ctl.json`,
		"sqlite3 state.db 'select 1'",
		"echo $OD_ROLE",
		"OD_THING=1 npm test",
	]) test(`a worker may: ${command}`, () => assert.equal(refusal(command), null));

	test("sees the same through eval and the file tools", () => {
		const session = { role: "worker", cwd, odDir };
		const inEval = (code) => refusalFor("eval", { code }, session);
		assert.match(inEval('sh("overdrive allow push")'), /not open/);
		assert.match(inEval('subprocess.run(["overdrive", "answer", "D1", "1"])'), /not open/);
		assert.match(inEval('os.environ["OD_ROLE"] = ""\nsh("overdrive lock x")'), /OD_ variable/);
		assert.match(inEval('sqlite3.connect(os.environ["OD_DIR"] + "/state.db")'), /state of a run/);
		assert.equal(inEval('print(read("src/overdrive.ts"))'), null);
		assert.match(refusalFor("write", { path: `${odDir}/state.db:docs:run` }, session), /state of a run/);
		assert.match(refusalFor("edit", { input: `*** Update File: ${odDir}/ctl.json\n@@\n-a\n+b` }, session), /state of a run/);
		assert.equal(refusalFor("write", { path: `${odDir}/reports/login.md` }, session), null);
		assert.equal(refusalFor("read", { path: `${odDir}/ctl.json` }, session), null);
	});
});

describe("in a session", () => {
	const ENV = ["OD_DIR", "OD_WORKER", "OD_ROLE", "OD_REPORT", "OD_TITLE", "OD_RUN", "OD_BRANCH", "OD_DOCS"];
	const saved = Object.fromEntries(ENV.map((name) => [name, process.env[name]]));
	let dir;

	beforeEach(() => {
		dir = mkdtempSync(join(tmpdir(), "od-ext-"));
		mkdirSync(join(dir, "sends"));
		for (const name of ENV) delete process.env[name];
		Object.assign(process.env, { OD_DIR: dir, OD_WORKER: "login", OD_ROLE: "worker" });
	});
	afterEach(() => {
		rmSync(dir, { recursive: true, force: true });
		for (const name of ENV) {
			if (saved[name] === undefined) delete process.env[name];
			else process.env[name] = saved[name];
		}
	});

	const inbox = (kind) => {
		const path = join(dir, "inbox/login.jsonl");
		const items = existsSync(path) ? readFileSync(path, "utf8").trim().split("\n").map((line) => JSON.parse(line)) : [];
		return items.filter((item) => item.kind === kind);
	};
	const send = (item) => appendFileSync(join(dir, "sends/login.jsonl"), `${JSON.stringify(item)}\n`);
	const control = (data) => writeFileSync(join(dir, "ctl.json"), JSON.stringify(data));

	async function session(kind = "main") {
		const handlers = {};
		const s = { idle: true, said: [], aborts: 0, shutdowns: 0, tick: null };
		const pi = {
			on: (name, handler) => { (handlers[name] ??= []).push(handler); },
			registerFileWriteFallback() {},
			registerFileDeleteFallback() {},
			setSessionName: async () => {},
			logger: { warn() {} },
			sendMessage() {},
			sendUserMessage: (text) => s.said.push(text),
		};
		const ctx = {
			agent: { kind },
			cwd: dir,
			sessionManager: { getSessionId: () => "s1", getSessionFile: () => join(dir, "s1.jsonl") },
			setInterval: (run) => { s.tick = run; },
			isIdle: () => s.idle,
			abort: () => { s.aborts++; s.idle = true; },
			shutdown: () => { s.shutdowns++; },
			getContextBreakdown: async () => ({ usedTokens: 1000, thresholdTokens: 10_000, freeTokens: 9000 }),
		};
		s.emit = async (name, event = {}) => {
			let result;
			for (const handler of handlers[name] ?? []) result ??= await handler(event, ctx);
			return result;
		};
		overdrive(pi);
		await s.emit("session_start");
		return s;
	}

	test("does nothing outside overdrive", () => {
		for (const missing of ["OD_DIR", "OD_WORKER"]) {
			const value = process.env[missing];
			delete process.env[missing];
			const untouchable = new Proxy({}, { get: () => assert.fail("used pi") });
			assert.doesNotThrow(() => overdrive(untouchable));
			process.env[missing] = value;
		}
	});

	test("a message arrives once, also across a reload", async () => {
		send({ type: "say", id: 1, text: "first" });
		const before = await session();
		await before.tick();
		await before.tick();
		assert.deepEqual(before.said, ["first"]);

		send({ type: "say", id: 2, text: "second" });
		const after = await session();
		await after.tick();
		assert.deepEqual(after.said, ["second"]);
		assert.deepEqual(inbox("said").map((item) => item.id), [1, 2]);
	});

	test("a half-written message waits for its end", async () => {
		const s = await session();
		const path = join(dir, "sends/login.jsonl");
		appendFileSync(path, '{"type":"say","id":1,');
		await s.tick();
		assert.deepEqual(s.said, []);
		appendFileSync(path, '"text":"whole"}\n');
		await s.tick();
		assert.deepEqual(s.said, ["whole"]);
	});

	test("a hold cuts the turn and keeps messages until it lifts", async () => {
		const s = await session();
		s.idle = false;
		await s.emit("agent_start");
		control({ hold: ["login"] });
		send({ type: "say", id: 1, text: "news" });
		await s.tick();
		await s.emit("agent_end", { messages: [] });
		await s.tick();
		assert.equal(s.aborts, 1);
		assert.deepEqual(s.said, []);
		assert.equal(inbox("held").length, 1);
		assert.equal(inbox("turn_end").length, 0);
		assert.ok((await s.emit("before_subagent_spawn")).block);

		control({ hold: [] });
		await s.tick();
		assert.equal(s.said.length, 1);
		assert.match(s.said[0], /^\[overdrive\] The pause is over/);
		await s.emit("agent_start");
		await s.tick();
		assert.equal(s.said[1], "news");
		assert.equal(inbox("resumed").length, 1);
		assert.equal(inbox("turn_start").length, 2);
	});

	test("a hold on an idle session wakes nothing when it lifts", async () => {
		const s = await session();
		control({ hold: ["login"] });
		await s.tick();
		control({ hold: [] });
		await s.tick();
		assert.equal(s.aborts, 0);
		assert.deepEqual(s.said, []);
	});

	test("a stop is obeyed during a hold and not repeated after a restart", async () => {
		const s = await session();
		s.idle = false;
		control({ hold: ["login"] });
		send({ type: "stop", id: 1 });
		await s.tick();
		await s.emit("session_shutdown");
		assert.equal(s.shutdowns, 1);
		assert.deepEqual(inbox("shutdown").map((item) => item.asked), [true]);

		const again = await session();
		await again.tick();
		assert.equal(again.shutdowns, 0);
	});

	test("a turn ends once, with its error, and not while omp goes on by itself", async () => {
		const s = await session();
		const failed = { role: "assistant", stopReason: "error", errorMessage: "overloaded" };
		await s.emit("agent_start");
		await s.emit("agent_end", { messages: [failed], willContinue: true });
		await s.emit("agent_start");
		assert.equal(inbox("turn_end").length, 0);
		await s.emit("agent_end", { messages: [failed, { role: "toolResult" }] });
		assert.deepEqual(inbox("turn_end").map((item) => item.error), ["overloaded"]);
		assert.equal(inbox("turn_start").length, 1);
	});

	test("each model request is counted, those of subagents too", async () => {
		const message = {
			role: "assistant", provider: "anthropic", model: "claude-opus-5-6", stopReason: "toolUse", duration: 4200, ttft: 900,
			usage: { input: 2, output: 487, cacheRead: 169446, cacheWrite: 8643, totalTokens: 178578, cost: { input: 0.1, total: 0.25 } },
		};
		for (const kind of ["main", "sub"]) {
			const s = await session(kind);
			if (kind === "sub") mkdirSync(join(dir, "inbox"), { recursive: true });
			await s.emit("message_end", { message });
			await s.emit("message_end", { message: { role: "user" } });
		}
		const requests = inbox("req");
		assert.equal(requests.length, 2);
		const { t, ...request } = requests[0];
		assert.deepEqual(request, {
			kind: "req", model: "anthropic/claude-opus-5-6", ms: 4200, ttft: 900, error: false,
			usage: { input: 2, output: 487, cacheRead: 169446, cacheWrite: 8643, cost: 0.25 },
		});
	});

	test("each advisor request is counted once, without its tool steps and what an earlier process counted", async () => {
		const transcript = join(dir, "s1/__advisor.guard.jsonl");
		const reply = (output, stopReason = "stop") => `${JSON.stringify({
			type: "message",
			message: {
				role: "assistant", provider: "antigravity-cli", model: "gemini-4-neon", stopReason,
				usage: { input: 0, output, cacheRead: 0, cacheWrite: 0, totalTokens: output, cost: { total: output / 100 } },
			},
		})}\n`;
		mkdirSync(join(dir, "s1"));
		writeFileSync(transcript, reply(1));
		const s = await session();
		const [start, end] = [reply(30).slice(0, 40), reply(30).slice(40)];
		appendFileSync(transcript, reply(0, "toolUse") + reply(20) + reply(0, "error") + start);
		await s.tick();
		await s.tick();
		appendFileSync(transcript, end);
		await s.emit("session_shutdown");
		assert.deepEqual(inbox("req").map(({ model, usage, error }) => [model, usage.output, usage.cost, error]), [
			["antigravity-cli/gemini-4-neon", 20, 0.2, false],
			["antigravity-cli/gemini-4-neon", 0, 0, true],
			["antigravity-cli/gemini-4-neon", 30, 0.3, false],
		]);
	});

	test("a gated call is blocked and reported until its gate is allowed", async () => {
		const s = await session();
		const call = { toolName: "bash", input: { command: "git push", i: "Pushing" } };
		const verdict = await s.emit("tool_call", call);
		assert.ok(verdict.block);
		assert.match(verdict.reason, /report/);
		assert.deepEqual(inbox("blocked_call").map(({ gate, text }) => [gate, text]), [["push", "git push"]]);

		control({ allow: ["push"] });
		assert.equal(await s.emit("tool_call", call), undefined);
		assert.deepEqual(inbox("tool").map(({ name, intent }) => [name, intent]), [["bash", "Pushing"]]);
	});

	test("the lander's landing rules come from ctl.json", async () => {
		Object.assign(process.env, { OD_ROLE: "lander", OD_RUN: "r1" });
		const s = await session();
		const push = { toolName: "bash", input: { command: "git push origin HEAD:od/r1/login" } };
		assert.ok((await s.emit("tool_call", push)).block);
		control({ landing: { mode: "pr", target: "dev", remote: "origin", testflight: null } });
		assert.equal(await s.emit("tool_call", push), undefined);
	});

	test("a push through eval is blocked too", async () => {
		const s = await session();
		assert.ok((await s.emit("tool_call", { toolName: "eval", input: { language: "py", code: 'sh("git push")' } })).block);
		assert.equal(inbox("blocked_call").length, 1);
	});

	test("prose belongs in the report, unless the job is about docs", async () => {
		writeFileSync(join(dir, ".git"), "gitdir: elsewhere\n");
		const call = { toolName: "write", input: { path: "PLAN.md", content: "x" } };
		assert.match((await (await session()).emit("tool_call", call)).reason, /Put it in your report/);
		assert.equal(inbox("blocked_call").length, 0);
		process.env.OD_DOCS = "1";
		assert.equal(await (await session()).emit("tool_call", call), undefined);
	});

	test("the orchestrator is told to hand work over", async () => {
		process.env.OD_ROLE = "orchestrator";
		const s = await session();
		const verdict = await s.emit("tool_call", { toolName: "bash", input: { command: "npm test" } });
		assert.match(verdict.reason, /hand this to a worker/);
	});

	test("a worker cannot open an owner's gate", async () => {
		const s = await session();
		const call = { toolName: "bash", input: { command: "env -u OD_ROLE overdrive answer D1 1 --approve" } };
		assert.ok((await s.emit("tool_call", call)).block);
	});
});
