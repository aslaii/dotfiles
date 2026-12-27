import { appendFileSync, existsSync, mkdirSync, readdirSync, readFileSync, renameSync, statSync, writeFileSync } from "node:fs";
import { homedir } from "node:os";
import { basename, dirname, isAbsolute, join, relative, resolve } from "node:path";

const TICK_MS = 1000;
const BUDGET_MS = 15_000;
const BUDGET_NOTICE_SHARES = [0, 0.5, 0.75, 0.9];
const ADVISOR_FILE = /^__advisor.*\.jsonl$/;

const HEREDOC = /<<(-?)[ \t]*(['"\\]?)([^\s'"\\;&|<>()]+)['"]?/y;
const REDIRECT = /<<<|<>|<&|<|>>|>\||>&|>/y;
const ANSI_QUOTE = /\$'((?:\\.|[^'\\])*)'/sy;

function parse(src) {
	const commands = [];
	const writes = [];
	const heredocsOpenedOnThisLine = [];
	let substitutes = false;
	let i = 0;

	const take = (regex) => {
		regex.lastIndex = i;
		const match = regex.exec(src);
		if (match) i = regex.lastIndex;
		return match;
	};
	const indexOf = (char, from) => {
		const at = src.indexOf(char, from);
		return at < 0 ? src.length : at;
	};
	const atSubstitution = () => src[i] === "`" || src.startsWith("$(", i);

	function substitution() {
		substitutes = true;
		const start = i;
		if (src[i] === "`") {
			let inner = "";
			for (i++; i < src.length && src[i] !== "`"; i++) {
				if (src[i] === "\\") i++;
				inner += src[i] ?? "";
			}
			i++;
			commands.push(...parse(inner).commands);
		} else {
			i += 2;
			list(true);
		}
		return src.slice(start, i);
	}

	function doubleQuoted() {
		let text = "";
		i++;
		while (i < src.length && src[i] !== '"') {
			if (src[i] === "\\") {
				const next = src[i + 1] ?? "";
				text += '$"\\\n`'.includes(next) ? next : `\\${next}`;
				i += 2;
			} else if (atSubstitution()) text += substitution();
			else text += src[i++];
		}
		i++;
		return text;
	}

	function readHeredocs() {
		for (const doc of heredocsOpenedOnThisLine.splice(0)) {
			let end = i;
			let lineEnd = indexOf("\n", end);
			const isLast = () => {
				const line = src.slice(end, lineEnd);
				return (doc.stripTabs ? line.replace(/^\t+/, "") : line) === doc.delimiter;
			};
			while (end < src.length && !isLast()) {
				end = lineEnd + 1;
				lineEnd = indexOf("\n", end);
			}
			const isNeverClosed = end >= src.length;
			if (isNeverClosed) continue;
			doc.command.stdin += src.slice(i, end);
			while (!doc.literal && i < end) {
				if (src[i] === "\\") i += 2;
				else if (atSubstitution()) substitution();
				else i++;
			}
			i = lineEnd;
		}
	}

	function list(nested) {
		let command = { words: [], stdin: "" };
		let word = null;
		let redirect = "";
		const add = (text) => { word = (word ?? "") + text; };
		const endWord = () => {
			if (word === null) return;
			if (redirect === "") command.words.push(word);
			else if (redirect === ">") writes.push({ target: word, after: commands.length });
			else if (redirect === "<<<") command.stdin += word;
			word = null;
			redirect = "";
		};
		const endCommand = () => {
			endWord();
			if (command.words.length || command.stdin) commands.push(command);
			command = { words: [], stdin: "" };
		};

		while (i < src.length) {
			const c = src[i];
			if (c === "\\") {
				if (src[i + 1] !== "\n") add(src[i + 1] ?? "");
				i += 2;
			} else if (c === "'") {
				const close = indexOf("'", i + 1);
				add(src.slice(i + 1, close));
				i = close + 1;
			} else if (c === '"') {
				add(doubleQuoted());
			} else if (src.startsWith("$'", i)) {
				const quote = take(ANSI_QUOTE);
				if (quote) add(quote[1]);
				else i++;
			} else if (atSubstitution()) {
				add(substitution());
			} else if (src.startsWith("<(", i) || src.startsWith(">(", i)) {
				add(substitution());
			} else if (c === " " || c === "\t") {
				endWord();
				i++;
			} else if (c === "#" && word === null) {
				i = indexOf("\n", i);
			} else if (c === "&" && src[i + 1] === ">") {
				endWord();
				i++;
			} else if (c === "<" || c === ">") {
				const isFileDescriptor = /^\d+$/.test(word ?? "");
				if (isFileDescriptor) word = null;
				endWord();
				const doc = take(HEREDOC);
				if (doc) {
					heredocsOpenedOnThisLine.push({ command, stripTabs: doc[1] === "-", literal: doc[2] !== "", delimiter: doc[3] });
				} else {
					const operator = take(REDIRECT)[0];
					redirect = operator === "<<<" ? operator : operator[0];
					if (operator === ">&") add("&");
				}
			} else if (c === "\n" || c === ";" || c === "&" || c === "|") {
				endCommand();
				i++;
				if (c === "\n") readHeredocs();
			} else if (c === "(") {
				endCommand();
				i++;
				list(true);
			} else if (c === ")") {
				endCommand();
				i++;
				if (nested) return;
			} else {
				add(c);
				i++;
			}
		}
		endCommand();
	}

	list(false);
	return { commands, writes, substitutes };
}

const SHELLS = new Set(["sh", "bash", "zsh", "dash", "ksh", "fish"]);
const KEYWORDS = new Set(["if", "then", "elif", "else", "while", "until", "do", "!", "{"]);
const ASSIGNMENT = /^[A-Za-z_]\w*\+?=/;
const DECLARES = new Set(["export", "declare", "typeset", "local", "readonly"]);
const WRAPPER_OPTIONS_WITH_VALUE = {
	env: ["-u", "-C", "--unset", "--chdir"],
	sudo: ["-u", "-g", "-h", "-p"],
	command: [],
	builtin: [],
	exec: ["-a"],
	nohup: [],
	setsid: [],
	time: [],
	nice: ["-n"],
	timeout: ["-s", "-k"],
	stdbuf: ["-i", "-o", "-e"],
	xargs: ["-n", "-P", "-I", "-L", "-d", "-s", "-E", "-a"],
	caffeinate: ["-t", "-w"],
	npx: ["-p", "--package"],
	pnpx: [],
	bunx: ["-p", "--package"],
};
const RUNNERS = { npm: ["exec", "x"], pnpm: ["exec", "dlx"], yarn: ["exec", "dlx"], bun: ["x"], bundle: ["exec"], uv: ["run"] };

const inHome = (path) => String(path ?? "").replace(/^~(?=\/)/, homedir());

function assignmentsIn(words) {
	const rest = words.slice(words.findIndex((word) => !KEYWORDS.has(word)));
	if (DECLARES.has(rest[0])) return rest.filter((word) => ASSIGNMENT.test(word));
	const setsNothingElse = rest.every((word) => ASSIGNMENT.test(word));
	return setsNothingElse ? rest : []; // `R=x cmd` sets R for cmd alone
}

const newScope = (cwd = process.cwd()) => ({ cwd, vars: new Map() });

function expand(text, scope) {
	return text.replace(/\$(?:\{(\w+)\}|([A-Za-z_]\w*))/g, (raw, braced, bare) => {
		const name = braced ?? bare;
		if (name === "PWD") return scope.cwd;
		return scope.vars.get(name) ?? process.env[name] ?? raw;
	});
}

function assign(word, scope) {
	const [, name, appends, value] = /^(\w+)(\+?)=(.*)$/s.exec(word);
	const before = appends ? expand(`\${${name}}`, scope) : "";
	scope.vars.set(name, before + inHome(expand(value, scope)));
}

function changeFolder(words, scope) {
	const [program, folder] = words.filter((word) => !KEYWORDS.has(word));
	if (program === "cd" && folder && !/^-|[$`]/.test(folder)) scope.cwd = resolve(scope.cwd, inHome(folder));
}

const REDIRECTION = ">";

function expandedCommands(src, scope) {
	const { commands, writes } = parse(src);
	const found = [];
	const addWritesBefore = (index) => {
		while (writes[0]?.after === index) {
			found.push({ words: [REDIRECTION, expand(writes.shift().target, scope)], stdin: "", cwd: scope.cwd });
		}
	};
	commands.forEach((command, index) => {
		addWritesBefore(index);
		const words = command.words.map((word) => expand(word, scope));
		found.push({ words, stdin: command.stdin, cwd: scope.cwd });
		for (const word of assignmentsIn(command.words)) assign(word, scope);
		changeFolder(words, scope);
	});
	addWritesBefore(commands.length);
	return found;
}

function wordsOfProgram(word) {
	const looksUpOverdrive = /^(\$\(|`).*\boverdrive\b/s.test(word);
	return looksUpOverdrive ? ["overdrive"] : word.trim().split(/\s+/);
}

function unwrap(commandWords) {
	const words = [...commandWords];
	let i = 0;
	while (i < words.length) {
		if (ASSIGNMENT.test(words[i]) || KEYWORDS.has(words[i])) {
			i++;
			continue;
		}
		words.splice(i, 1, ...wordsOfProgram(words[i]));
		const path = words[i];
		const name = basename(path).replace(/@.*$/, "");
		const isRunner = Object.hasOwn(RUNNERS, name) && RUNNERS[name].includes(words[i + 1]);
		const onlyLooksUp = name === "command" && /^-[vV]/.test(words[i + 1]);
		const isWrapper = Object.hasOwn(WRAPPER_OPTIONS_WITH_VALUE, name) && !onlyLooksUp;
		if (!isRunner && !isWrapper) return { name, path, args: words.slice(i + 1), prefix: words.slice(0, i) };
		const valued = isWrapper ? WRAPPER_OPTIONS_WITH_VALUE[name] : [];
		i += isRunner ? 2 : 1;
		while (words[i]?.startsWith("-")) i += valued.includes(words[i]) ? 2 : 1;
		const isDuration = name === "timeout";
		if (isDuration) i++;
	}
	return { name: "", path: "", args: [], prefix: words };
}

function positional(args, valued = []) {
	return args.filter((arg, i) => !arg.startsWith("-") && !valued.includes(args[i - 1]));
}

function printedBy(commands) {
	const printing = commands.filter(({ words }) => words[0] === "echo" || words[0] === "printf");
	return printing.map(({ words }) => words.slice(1).join(" ").replace(/^(-[neE]+ )+/, "").replaceAll("\\n", "\n")).join("\n");
}

function shellScript({ args, fed }, printed) {
	const flag = args.findIndex((arg) => /^-[a-z]*c$/.test(arg));
	if (flag >= 0) return args[flag + 1] ?? "";
	const readsFile = positional(args).length > 0 && !args.includes("-s");
	return fed || (readsFile ? "" : printed);
}

const SSH_VALUED = ["-B", "-b", "-c", "-D", "-E", "-e", "-F", "-I", "-i", "-J", "-L", "-l", "-m", "-O", "-o", "-p", "-Q", "-R", "-S", "-W", "-w"];

function programs(src, scope, input = "") {
	const commands = expandedCommands(src, scope);
	const printed = printedBy(commands);
	return commands.flatMap(({ words, stdin, cwd }) => {
		const program = { ...unwrap(words), cwd, fed: stdin || input };
		const { name, args, prefix, fed } = program;
		if (SHELLS.has(name)) {
			const script = shellScript(program, printed);
			return [{ ...program, args: args.includes(script) ? [] : args }, ...programs(script, scope)];
		}
		if (name === "eval") return programs(args.join(" "), scope);
		if (name === "ssh") {
			const host = args.indexOf(positional(args, SSH_VALUED)[0]);
			const remote = host < 0 ? "" : args.slice(host + 1).join(" ");
			return [program, ...programs(remote || fed, scope, fed)];
		}
		const isFedArguments = prefix.some((word) => basename(word) === "xargs");
		if (isFedArguments) return [{ ...program, args: [...args, ...printed.split(/\s+/).filter(Boolean)] }];
		return [program];
	});
}

const TESTFLIGHT = "testflight";
const PACKAGE_VALUED = ["--filter", "-F", "-C", "--dir", "--cwd", "--prefix", "-w", "--workspace"];
const publishes = { valued: PACKAGE_VALUED, gate: ([sub]) => sub === "publish" && "push" };
const deploys = { gate: ([sub]) => sub === "deploy" && "production" };
const applies = { gate: ([sub]) => sub === "apply" && "production" };
const submits = { gate: ([sub]) => sub === "submit" && TESTFLIGHT };
const isProdHost = (host = "") => /prod/i.test(host);
const copies = { gate: (_subs, args) => args.some((arg) => isProdHost(/^(?:\w+:\/\/)?([^/:]+):?/.exec(arg)?.[1]) && arg.includes(":")) && "production" };

const GATED = {
	git: {
		valued: ["-C", "-c", "--git-dir", "--work-tree", "--namespace"],
		gate: ([sub, next]) => (sub === "push" || (["subtree", "lfs"].includes(sub) && next === "push")) && "push",
	},
	gh: {
		valued: ["-R", "--repo"],
		gate: ([area, action]) => {
			if (area === "release") return "push";
			if (area === "pr" && ["create", "merge"].includes(action)) return "push";
			if (area === "pr" && ["comment", "review"].includes(action)) return "people";
			return area === "issue" && ["create", "comment"].includes(action) && "people";
		},
	},
	npm: publishes,
	bun: publishes,
	pnpm: publishes,
	yarn: publishes,
	vercel: { gate: (_subs, args) => /(^| )--prod( |$)|--target[= ]production/.test(args.join(" ")) && "production" },
	wrangler: { gate: ([sub, next]) => (sub === "deploy" || (sub === "pages" && next === "deploy")) && "production" },
	fly: deploys,
	flyctl: deploys,
	supabase: { gate: ([sub, next]) => sub === "db" && next === "push" && "production" },
	terraform: applies,
	kubectl: {
		valued: ["-n", "--namespace", "--context", "--kubeconfig", "--cluster", "--user", "-s", "--server"],
		gate: ([sub]) => ["apply", "delete"].includes(sub) && "production",
	},
	ssh: { valued: SSH_VALUED, gate: ([host]) => isProdHost(host) && "production" },
	scp: copies,
	rsync: copies,
	eas: submits,
	"eas-cli": submits,
	xcrun: { valued: ["--sdk", "--toolchain"], gate: ([tool]) => tool === "altool" && TESTFLIGHT },
	altool: { gate: () => TESTFLIGHT },
	fastlane: {
		gate: (subs) => {
			if (subs.some((sub) => /^(pilot|testflight|upload_to_testflight)/.test(sub))) return TESTFLIGHT;
			return subs.some((sub) => /^(deliver|upload)/.test(sub)) && "production";
		},
	},
};

const SCRIPT_RUNNERS = new Set([...SHELLS, "source", ".", "npm", "pnpm", "yarn", "bun", "node", "tsx", "python", "python3", "ruby", "make", "just"]);

function isTestFlightScript(name, args) {
	const started = SCRIPT_RUNNERS.has(name) ? positional(args, PACKAGE_VALUED).slice(0, 2) : [name];
	return started.some((script) => /testflight/i.test(basename(script)));
}

const HARMLESS_PUSH_OPTIONS = new Set(["-u", "--set-upstream", "-q", "--quiet", "-v", "--verbose", "--progress", "--porcelain"]);
const READABLE_PR_BRANCH = /^(feat|feature|fix|bugfix|chore|docs|refactor|perf|test|ci|build|style)\/[A-Za-z0-9._-]+$/;

function isLandingPush(args, landing, branch) {
	if (positional(args, GATED.git.valued)[0] !== "push" || landing.mode === "local") return false;
	const rest = args.slice(args.indexOf("push") + 1);
	const options = rest.filter((arg) => arg.startsWith("-") && !HARMLESS_PUSH_OPTIONS.has(arg));
	const isLease = options.length > 0 && options.every((option) => /^--force-with-lease(=|$)/.test(option));
	if (options.length && !isLease) return false;
	const [remote, ...refs] = positional(rest);
	if (!landing.remote || remote !== landing.remote || !refs.length) return false;
	return refs.every((ref) => {
		const [source, destination = source] = ref.split(":");
		const deletesOrForces = !source || source.startsWith("+");
		if (deletesOrForces) return false;
		const pushed = destination.replace(/^refs\/heads\//, "");
		if (pushed === branch) return true;
		if (isLease) return false;
		if (pushed === landing.target) return landing.mode === "merge";
		return ["pr", "full-send"].includes(landing.mode) && READABLE_PR_BRANCH.test(pushed);
	});
}

function isLandingStep(name, args, landing, branch) {
	if (name === "git") return isLandingPush(args, landing, branch);
	if (name !== "gh") return false;
	const [area, action] = positional(args, GATED.gh.valued);
	if (area !== "pr") return false;
	if (action === "create") return ["pr", "full-send"].includes(landing.mode);
	return action === "merge" && landing.mode === "full-send" && !args.some((arg) => arg.startsWith("--admin"));
}

function isForcePush(name, args) {
	if (name !== "git" || positional(args, GATED.git.valued)[0] !== "push") return false;
	return args.slice(args.indexOf("push") + 1).some((arg) => /^(--force|--mirror$|-[a-zA-Z]*f|\+)/.test(arg));
}

function closedGate({ name, args }, { allow = [], role, landing, branch }) {
	const rule = Object.hasOwn(GATED, name) && GATED[name];
	const needs = (rule && rule.gate(positional(args, rule.valued), args)) || (isTestFlightScript(name, args) && TESTFLIGHT);
	if (!needs) return null;
	if (role === "lander" && landing) {
		if (needs === TESTFLIGHT && landing.testflight) return null;
		if (needs === "push" && isLandingStep(name, args, landing, branch)) return null;
	}
	if (isForcePush(name, args)) return "push";
	const gate = needs === TESTFLIGHT ? "production" : needs;
	return allow.includes(gate) ? null : gate;
}

export function gateFor(command, session = {}) {
	for (const program of programs(String(command ?? ""), newScope(session.cwd))) {
		const gate = closedGate(program, session);
		if (gate) return gate;
	}
	return null;
}

const STRING_LITERAL = /("""|'''|`)((?:\\[\s\S]|(?!\1)[^\\])*)\1|(["'])((?:\\.|(?!\3)[^\\\n])*)\3/g;

function commandsInCode(code) {
	const source = String(code ?? "");
	const commands = [...source.matchAll(/^\s*!(.+)$/gm)].map((match) => match[1]);
	const argumentLists = [];
	let listEnd = 0;
	for (const match of source.matchAll(STRING_LITERAL)) {
		const text = (match[2] ?? match[4]).replace(/\\n/g, "\n").replace(/\\(.)/g, "$1");
		const continuesList = argumentLists.length > 0 && /^[\s,[\]]*$/.test(source.slice(listEnd, match.index));
		if (!continuesList) argumentLists.push([]);
		listEnd = match.index + match[0].length;
		argumentLists.at(-1).push(`'${text.replaceAll("'", "'\\''")}'`);
		commands.push(text);
	}
	return [...commands, ...argumentLists.map((list) => list.join(" "))];
}

export function gateForCode(code, session = {}) {
	for (const command of commandsInCode(code)) {
		const gate = gateFor(command, session);
		if (gate) return gate;
	}
	return null;
}

const EVERY_WORKER_MAY = ["lock", "unlock", "own", "gate", "keep", "live", "flag"];
export const OVERDRIVE_COMMANDS = {
	worker: EVERY_WORKER_MAY,
	planner: EVERY_WORKER_MAY,
	reviewer: EVERY_WORKER_MAY,
	quality: [...EVERY_WORKER_MAY, "verdict"],
	lander: [...EVERY_WORKER_MAY, "landed"],
	orchestrator: [
		"start", "say", "stop", "done", "drop", "decide", "news", "status", "hosts", "readreport", "decision", "report", "land", "flag",
		"abandon",
	],
};
const OVERDRIVE_PROGRAM = /\/overdrive\/(code\/)?(bin\/overdrive|lib\/cli\.py)$/;
const PYTHON = /^python[\d.]*$/;

const overdriveCommand = (args) => positional(args, ["--run"])[0];

function mayCallOverdrive(role, args) {
	const isHelp = (arg) => arg === "--help" || arg === "-h";
	if (isHelp(args[0]) || (isHelp(args[1]) && !args[0].startsWith("-"))) return true;
	return (OVERDRIVE_COMMANDS[role] ?? EVERY_WORKER_MAY).includes(overdriveCommand(args));
}

function overdriveArgs({ name, path, args, cwd }) {
	const isOverdrive = (file) => OVERDRIVE_PROGRAM.test(resolve(cwd, inHome(file)));
	if (name === "overdrive" || isOverdrive(path)) return args;
	if (!PYTHON.test(name)) return null;
	const script = positional(args, ["-W", "-X"])[0];
	if (!script) return null;
	const at = args.indexOf(script);
	const file = args[at - 1] === "-m" ? `${script}.py` : script;
	return isOverdrive(file) ? args.slice(at + 1) : null;
}

function changesIdentity({ name, args, prefix }) {
	const clearsEnvironment = prefix.some((word) => basename(word) === "env") && prefix.some((word) => /^(-|-[a-zA-Z]*i.*|--ignore-environment)$/.test(word));
	const words = name === "overdrive" ? prefix : [...prefix, ...args];
	return clearsEnvironment || words.some((word) => /^(-u|--unset=)?OD_\w+(\+?=|$)/.test(word));
}

const RUN_STATE_FILE = /^(state\.db(-\w+)?|ctl\.json)$/;
const RUN_FOLDER = /\/\.omp\/overdrive\/runs\/[^/]+$/;
const READERS = new Set(["ls", "stat", "file", "cat", "head", "tail", "wc", "du", "jq", "grep", "rg", "shasum", "md5", "test", "[", "echo", "printf"]);

function isRunState(word, { cwd, odDir }) {
	const path = word.replace(/^(file:|\w+=)/, "").replace(/\?.*$/, "").replace(/(state\.db[^:/]*):.*$/, "$1");
	const full = resolve(cwd, inHome(path));
	const folder = dirname(full);
	return RUN_STATE_FILE.test(basename(full)) && (RUN_FOLDER.test(folder) || (Boolean(odDir) && folder === resolve(odDir)));
}

function changesRunState({ name, args, cwd }, odDir) {
	const onlyReads = READERS.has(name) || (name === "sqlite3" && args.includes("-readonly"));
	return !onlyReads && args.some((arg) => isRunState(arg, { cwd, odDir }));
}

const STATE_REFUSAL = "overdrive: the state of a run is changed only by overdrive itself. Put what you need in your report.";
const IDENTITY_REFUSAL = "overdrive: call overdrive as the session you are, without changing any OD_ variable.";

function roleRefusal(role, args) {
	const command = overdriveCommand(args) ?? "a call without a command";
	const instead = role === "orchestrator" ? "Ask the owner with `overdrive decide`." : "Put what you need in your report.";
	return `overdrive: ${command} is not open to the role ${role}. Do not try another way. ${instead}`;
}

const INTERPRETER = /^(python[\d.]*|node|bun|deno|ruby|perl)$/;

function inlineCode({ name, args, fed }) {
	if (!INTERPRETER.test(name)) return "";
	const flag = args.findIndex((arg) => arg === "-c" || arg === "-e");
	return flag < 0 ? fed : args[flag + 1] ?? "";
}

function refusalInShell(command, session) {
	const started = programs(command, newScope(session.cwd));
	if (started.some((program) => changesRunState(program, session.odDir))) return STATE_REFUSAL;
	for (const program of started) {
		const refusal = refusalInCode(inlineCode(program), session);
		if (refusal) return refusal;
	}
	const calls = started.map(overdriveArgs).filter(Boolean);
	if (calls.length && started.some(changesIdentity)) return IDENTITY_REFUSAL;
	const refused = calls.find((args) => !mayCallOverdrive(session.role, args));
	return refused ? roleRefusal(session.role, refused) : null;
}

function refusalInCode(code, session) {
	const source = String(code ?? "");
	const namesRunState = /state\.db|ctl\.json/.test(source) && /overdrive|\bOD_/.test(source);
	if (namesRunState || /\bopen_store\s*\(/.test(source)) return STATE_REFUSAL;
	const commands = commandsInCode(source).filter((text) => /\s/.test(text.trim()));
	for (const command of commands) {
		const refusal = refusalInShell(command, session);
		if (refusal) return refusal;
	}
	const setsIdentity = /\bOD_\w+["'`\]]*\s*(=(?!=)|:)|(pop|unsetenv|delete|del)\b.*\bOD_/.test(source);
	const callsOverdrive = setsIdentity && commands.some((command) => programs(command, newScope(session.cwd)).some(overdriveArgs));
	return callsOverdrive ? IDENTITY_REFUSAL : null;
}

export function refusalFor(toolName, input, session) {
	if (toolName === "bash") return refusalInShell(String(input.command ?? ""), session);
	if (toolName === "eval") return refusalInCode(input.code, session);
	const cwd = session.cwd ?? process.cwd();
	const changesState = changedPaths(toolName, input).some((path) => isRunState(path, { cwd, odDir: session.odDir }));
	return changesState ? STATE_REFUSAL : null;
}

function patchedPaths(input, actions) {
	const header = new RegExp(`^\\*\\*\\* (?:${actions}): (.+)$`, "gm");
	return [...String(input.input ?? "").matchAll(header)].map((match) => match[1].trim());
}

function changedPaths(toolName, input) {
	if (toolName === "write") return [String(input.path ?? "")];
	const isPatch = toolName === "edit" || toolName === "apply_patch";
	return isPatch ? patchedPaths(input, "Add File|Update File|Delete File|Move to") : [];
}

function isInside(folder, path) {
	const inside = relative(folder, path);
	return inside !== "" && inside.split("/")[0] !== ".." && !isAbsolute(inside);
}

function addedPaths(toolName, input) {
	if (toolName === "write") return [input.path];
	const isPatch = toolName === "edit" || toolName === "apply_patch";
	return isPatch ? patchedPaths(input, "Add File|Move to") : [];
}

function redirectedPaths(command, cwd) {
	const redirections = expandedCommands(command, newScope(cwd)).filter(({ words }) => words[0] === REDIRECTION);
	return redirections.map(({ words }) => words[1]);
}

const REPO_DOCS = /(^|\/)((README|CHANGELOG|CONTRIBUTING|AGENTS|CLAUDE)\.md$|docs\/)/i;

function unresolvedPathLooksInside(cwd, path, unresolvedAt) {
	const known = path.slice(0, unresolvedAt);
	return known ? isInside(cwd, resolve(cwd, `${inHome(known)}x`)) : REPO_DOCS.test(path);
}

export function newProseFile(toolName, input, cwd) {
	if (!existsSync(join(cwd, ".git"))) return undefined;
	const isNewProse = (path) => {
		const full = resolve(cwd, inHome(path));
		return /\.md$/i.test(full) && isInside(cwd, full) && !existsSync(full);
	};
	if (toolName !== "bash") return addedPaths(toolName, input).find(isNewProse);
	return redirectedPaths(String(input.command ?? ""), cwd).find((path) => {
		const unresolvedAt = path.search(/\$[\w{(]|`/);
		if (unresolvedAt < 0) return isNewProse(path);
		return /\.md$/i.test(path) && unresolvedPathLooksInside(cwd, path, unresolvedAt);
	});
}

const LOOKING = new Set(["read", "grep", "glob", "find", "todo", "wait"]);
const GIT_READS = new Set(["status", "log", "diff", "show", "ls-files"]);

function isGitRead(words) {
	const args = words.slice(1);
	while (args[0] === "-C" || args[0] === "--no-pager") args.splice(0, args[0] === "-C" ? 2 : 1);
	const writesOutputFile = args.some((arg) => arg.startsWith("--ou"));
	if (writesOutputFile) return false;
	return GIT_READS.has(args[0]) || (args[0] === "branch" && args.includes("--list"));
}

export function orchestratorMay(toolName, input, odDir) {
	if (LOOKING.has(toolName)) return true;
	if (toolName === "write") return isInside(join(odDir, "briefs"), resolve(inHome(input?.path)));
	if (toolName !== "bash") return false;
	const { commands, writes, substitutes } = parse(String(input?.command ?? ""));
	const writesFile = writes.some(({ target }) => target !== "/dev/null" && !/^&[\d-]$/.test(target));
	if (commands.length !== 1 || substitutes || writesFile) return false;
	const { words } = commands[0];
	if (words[0] === "overdrive") return mayCallOverdrive("orchestrator", words.slice(1));
	return words[0] === "git" && isGitRead(words);
}

const HAND_OVER =
	"overdrive: hand this to a worker. You may read, write briefs in the run's briefs folder, and run one `overdrive ...` command " +
	"or one read-only git command per call, without &&, ;, |, > or $(...). Give long text as a heredoc that starts with <<'EOF', quotes included.";

function fmtK(tokens) {
	if (tokens == null) return "?";
	const k = tokens / 1000;
	return k >= 100 ? `${Math.round(k)}k` : `${k.toFixed(1)}k`;
}

const firstLine = (text, limit) => String(text ?? "").trim().split("\n")[0].slice(0, limit);

// omp calls this factory again for every subagent, so no state may live outside it.
export default function (pi) {
	const { OD_DIR, OD_WORKER, OD_ROLE, OD_REPORT, OD_TITLE, OD_RUN, OD_BRANCH, OD_DOCS } = process.env;
	const isOverdriveSession = Boolean(OD_DIR && OD_WORKER);
	if (!isOverdriveSession) return;

	const isOrchestrator = OD_ROLE === "orchestrator";
	const notes = isOrchestrator ? `${OD_DIR}/briefs/orchestrator-notes.md` : OD_REPORT || "your report file";
	const branch = OD_BRANCH || `od/${OD_RUN}/${OD_WORKER}`;
	const inbox = `${OD_DIR}/inbox/${OD_WORKER}.jsonl`;
	const sends = `${OD_DIR}/sends/${OD_WORKER}.jsonl`;
	const offsetFile = `${OD_DIR}/sends/${OD_WORKER}.offset`;
	let mainAgent = false;
	let turnReported = false;
	let held = false;
	let cutByHold = false;
	let stopped = false;
	let sendOffset = 0;
	let budgetAt = 0;
	let lastNotice = -1;
	let lastUsed = 0;
	const advisorOffsets = new Map();

	const out = (kind, extra = {}) => {
		try {
			appendFileSync(inbox, JSON.stringify({ t: Date.now(), kind, ...extra }) + "\n");
		} catch (error) {
			pi.logger.warn("overdrive: could not write to the inbox", { error: String(error) });
		}
	};
	const ctl = () => {
		try {
			return JSON.parse(readFileSync(`${OD_DIR}/ctl.json`, "utf8"));
		} catch {
			return {};
		}
	};

	// Registering these makes omp load the extension before the first prompt instead of after it.
	pi.registerFileWriteFallback(async () => false);
	pi.registerFileDeleteFallback(async () => false);

	pi.on("session_start", async (_e, ctx) => {
		mainAgent = ctx.agent?.kind === "main";
		if (!mainAgent) return;
		mkdirSync(`${OD_DIR}/inbox`, { recursive: true });
		if (existsSync(offsetFile)) sendOffset = Number(readFileSync(offsetFile, "utf8")) || 0;
		if (OD_TITLE) await pi.setSessionName(OD_TITLE);
		const sm = ctx.sessionManager;
		out("start", { pid: process.pid, sessionId: sm?.getSessionId?.(), sessionFile: sm?.getSessionFile?.() });
		// shortcut: what an advisor wrote in the last tick before a crash is not counted after the restart.
		for (const path of advisorFiles(ctx)) advisorOffsets.set(path, statSync(path).size);
		ctx.setInterval(() => tick(ctx), TICK_MS);
	});
	pi.on("session_shutdown", async (_e, ctx) => {
		if (!mainAgent) return;
		countAdvisors(ctx);
		out("shutdown", { asked: stopped });
	});

	// omp's turn_start and turn_end mark single model steps; agent_start and agent_end mark a whole turn.
	pi.on("agent_start", async () => {
		if (!mainAgent || turnReported || held) return;
		turnReported = true;
		out("turn_start");
	});
	pi.on("agent_end", async (e) => {
		if (!mainAgent || !turnReported || e?.willContinue) return;
		turnReported = false;
		const last = e?.messages?.findLast((message) => message.role === "assistant");
		out("turn_end", last?.stopReason === "error" ? { error: last.errorMessage || "the model request failed" } : {});
	});

	function closedGateOf(toolName, input, cwd) {
		if (toolName !== "bash" && toolName !== "eval") return null;
		const { allow, landing } = ctl();
		const session = { role: OD_ROLE, branch, allow, landing, cwd };
		return toolName === "bash" ? gateFor(input.command, session) : gateForCode(input.code, session);
	}

	function countRequest(message) {
		const { input = 0, output = 0, cacheRead = 0, cacheWrite = 0, cost } = message.usage ?? {};
		out("req", {
			model: message.provider ? `${message.provider}/${message.model}` : message.model,
			usage: { input, output, cacheRead, cacheWrite, cost: cost?.total ?? 0 },
			ms: message.duration,
			ttft: message.ttft,
			error: message.stopReason === "error",
		});
	}

	pi.on("message_end", async (e) => {
		if (e?.message?.role === "assistant") countRequest(e.message);
	});

	function advisorFiles(ctx) {
		const folder = ctx.sessionManager?.getSessionFile?.()?.replace(/\.jsonl$/, "");
		if (!folder || !existsSync(folder)) return [];
		return readdirSync(folder).filter((name) => ADVISOR_FILE.test(name)).map((name) => join(folder, name));
	}

	// omp sends no message_end for its advisors; their transcripts are the only record of what they used.
	function countAdvisors(ctx) {
		for (const path of advisorFiles(ctx)) {
			const { items, offset } = readNewItems(path, advisorOffsets.get(path) ?? 0);
			advisorOffsets.set(path, offset);
			for (const { message } of items) {
				if (message?.role !== "assistant") continue;
				// The Gemini CLI writes each tool step as a message without usage and bills them all in the last one.
				if (message.usage?.totalTokens > 0 || message.stopReason === "error") countRequest(message);
			}
		}
	}

	pi.on("tool_call", async (e, ctx) => {
		const input = e.input ?? {};
		const cwd = ctx.cwd ?? process.cwd();
		const refusal = refusalFor(e.toolName, input, { role: OD_ROLE || "worker", cwd, odDir: OD_DIR });
		if (refusal) return { block: true, reason: refusal };
		if (isOrchestrator && !orchestratorMay(e.toolName, input, OD_DIR)) return { block: true, reason: HAND_OVER };
		const prose = !isOrchestrator && OD_DOCS !== "1" && newProseFile(e.toolName, input, cwd);
		if (prose) {
			return {
				block: true,
				reason: `overdrive: ${prose} would add prose to the codebase, which every later agent has to read. Put it in your report.`,
			};
		}
		const gate = isOrchestrator ? null : closedGateOf(e.toolName, input, cwd);
		if (gate) {
			out("blocked_call", { gate, text: String(input.command ?? input.code).slice(0, 500) });
			const why = ctl().allow?.includes(gate) ? "a force push is never allowed, even with the push gate open" : `this needs the owner (gate: ${gate})`;
			return {
				block: true,
				reason: `overdrive: ${why}. Do not try another way. ` +
					"Put it in your report with the exact command, and go on with the rest.",
			};
		}
		if (ctx.agent?.kind === "main") {
			out("tool", { name: e.toolName, intent: firstLine(input.i || input.command || input.path, 80) });
		}
	});

	pi.on("before_subagent_spawn", async () => {
		if (ctl().hold?.includes(OD_WORKER)) {
			return { block: true, reason: "overdrive: this session is paused; no new subagents until it goes on." };
		}
	});

	pi.on("tool_approval_requested", async (e) => {
		out("approval", { open: true, tool: e?.toolName, prompt: String(e?.prompt?.compact ?? "").slice(0, 200) });
	});
	pi.on("tool_approval_resolved", async (e) => { out("approval", { open: false, tool: e?.toolName, prompt: "" }); });

	function stop(ctx) {
		stopped = true;
		if (!ctx.isIdle()) ctx.abort(); // omp's shutdown alone waits for the turn to end
		ctx.shutdown();
	}

	function rememberDelivered(offset) {
		writeFileSync(`${offsetFile}.new`, String(offset));
		renameSync(`${offsetFile}.new`, offsetFile);
		sendOffset = offset;
	}

	function readNewItems(path, offset) {
		const size = statSync(path, { throwIfNoEntry: false })?.size ?? 0;
		if (size <= offset) return { items: [], offset };
		const fresh = readFileSync(path).subarray(offset);
		const endOfFullLines = fresh.lastIndexOf("\n") + 1;
		const items = fresh.subarray(0, endOfFullLines).toString("utf8").split("\n").flatMap((line) => {
			try { return [JSON.parse(line)]; } catch { return []; }
		});
		return { items, offset: offset + endOfFullLines };
	}

	function deliver(ctx) {
		const { items: messages, offset } = readNewItems(sends, sendOffset);
		const stopAsked = messages.some((message) => message.type === "stop");
		if (offset === sendOffset || (held && !stopAsked)) return;
		rememberDelivered(offset);
		if (stopAsked) return stop(ctx);
		const says = messages.filter((message) => message.type === "say" && message.text);
		if (!says.length) return;
		pi.sendUserMessage(says.map((message) => message.text).join("\n\n"));
		for (const { id } of says) out("said", { id });
	}

	async function tellBudget(ctx) {
		const snap = await ctx.getContextBreakdown();
		const used = snap?.usedTokens, limit = snap?.thresholdTokens;
		if (used == null || !(limit > 0)) return;
		if (used !== lastUsed) out("ctx", { used, limit });
		const wasCompacted = used < lastUsed * 0.6;
		if (wasCompacted) lastNotice = -1;
		lastUsed = used;
		const now = BUDGET_NOTICE_SHARES.findLastIndex((share) => used / limit >= share);
		if (now <= lastNotice) return;
		lastNotice = now;
		const line = `[overdrive] Context: ${fmtK(used)} used, compacts at ${fmtK(limit)}, ${fmtK(snap.freeTokens)} left.`;
		const content = BUDGET_NOTICE_SHARES[now] >= 0.9
			? `${line} You are close to compaction: write your current state, findings and exact next step to ${notes} NOW, then continue.`
			: line;
		pi.sendMessage({ content, customType: "overdrive-budget", attribution: "agent", display: true }, { deliverAs: "aside" });
	}

	async function tick(ctx) {
		if (stopped) return;
		countAdvisors(ctx);
		const hold = Boolean(ctl().hold?.includes(OD_WORKER));
		if (hold && !held) {
			held = true;
			turnReported = false;
			out("held");
		}
		// omp wakes a held session when one of its background jobs ends.
		if (hold && !ctx.isIdle()) {
			cutByHold = true;
			ctx.abort();
		}
		if (!hold && held && ctx.isIdle()) {
			held = false;
			out("resumed");
			if (cutByHold) {
				cutByHold = false;
				pi.sendUserMessage(
					"[overdrive] The pause is over. Go on with your task where you left off; do not start again from the beginning.",
					{ deliverAs: "followUp" },
				);
				return; // omp cannot start two prompts in one tick
			}
		}
		deliver(ctx);
		if (stopped || held || ctx.isIdle() || Date.now() - budgetAt < BUDGET_MS) return;
		budgetAt = Date.now();
		await tellBudget(ctx);
	}
}
