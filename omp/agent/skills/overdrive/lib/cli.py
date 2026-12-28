import argparse, concurrent.futures, contextlib, datetime, fcntl, itertools, json, os, re, shutil, subprocess, sys, tempfile
import threading, time, uuid

import catchup, common, landing
from common import (CLAUDE_HOLD, FABLE, FABLE_ROLES, GATES, LIVE, MODELS, ORCHESTRATOR, SKILL, active_runs, age, die, find_run, load_hosts,
                    model_label, open_store, run_dir, slug, span)
from store import now_iso

TERN = common.tern_path()
THIS_MAC = "air"
NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,30}")
UDID = re.compile(r"[0-9A-Fa-f]{8}(-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12}")
OWN_KINDS = ("pid", "simulator", "emulator", "path", "worktree")
SHA = re.compile(r"[0-9a-f]{40}")
PLACE_IN_FILE = re.compile(r"(.+):([1-9]\d*)")
LANDER = "lander"
START_ROLES = ("worker", "reviewer", "planner", "quality")
WORKER_ROLES = (*START_ROLES, LANDER)
WORKER_COMMANDS = ("lock", "unlock", "own", "gate", "keep", "live", "flag", "verdict", "landed")
ROLES_FOR = {"verdict": ("quality",), "landed": (LANDER,)}
LANDED_STATES = ("merged", "pr open", "on branch", "failed")
ORCHESTRATOR_COMMANDS = ("start", "say", "stop", "done", "drop", "decide", "news", "status", "hosts", "readreport", "decision", "report",
                         "land", "abandon", "flag")
BRIEFS = {"quality": "quality.md", LANDER: "lander.md"}
QUALITY_MODEL, QUALITY_MODEL_WITHOUT_FABLE = "fable-high", "opus-high"
ENV_THAT_WOULD_TIE_DAEMON_TO_A_SESSION = ("OMP_BASH_SESSION", "OD_RUN", "OD_DIR", "OD_WORKER", "OD_ROLE", "OD_MODEL", "OD_REPORT",
                                          "OD_TITLE", "OD_REPO", "OD_BASE", "OD_PSTACK")
SSH = ("ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "-o", "ServerAliveInterval=10", "-o", "ServerAliveCountMax=3")
TASK_STARTS_HERE = "<!-- overdrive: the task starts here -->"
CHECK_TIMEOUT = 120
CHECK_RUN_SO_THE_DAEMONS_NODE_LIVES_ON = "check"
BOARD_SESSION = "Overdrive"
LISTED_COMMITS = 5


def read_text(value, what):
    text = (sys.stdin.read() if value == "-" else value).strip("\n")
    if not text.strip():
        die(f"{what} is empty; write it out, or pass - and send it on stdin")
    return text


def read_file(path, what):
    if path == "-":
        return read_text("-", what)
    try:
        with open(os.path.expanduser(path), encoding="utf-8") as f:
            text = f.read()
    except (OSError, UnicodeDecodeError):
        die(f"cannot read {what} at {path}; check the path")
    if not text.strip():
        die(f"{what} at {path} is empty; write it first")
    return text


def write_file(path, text):
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def fill_template(name, **values):
    with open(os.path.join(SKILL, "briefs", name), encoding="utf-8") as f:
        text = f.read()
    return re.sub(r"\{(\w+)\}", lambda m: str(values.get(m[1], m[0])), text)


def one_line(text):
    return " ".join((text or "").split())


def short(text, limit=100):
    line = one_line(text)
    return line if len(line) <= limit else line[:limit - 1].rstrip() + "…"


def capped(lines, limit, see_all=""):
    if len(lines) <= limit:
        return lines
    return lines[:limit - 1] + [f"  … and {len(lines) - limit + 1} more{see_all}"]


def clock(iso):
    return datetime.datetime.fromisoformat(iso).astimezone().strftime("%H:%M")


def git_output_or_none(cwd, *args):
    r = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else None


def is_commit(repo, ref):
    return bool(git_output_or_none(repo, "rev-parse", "--verify", "--quiet", ref + "^{commit}"))


def caller():
    return ORCHESTRATOR if os.environ.get("OD_ROLE") == ORCHESTRATOR else "you"


def queue_message(store, worker, text, log):
    store.add("outbox", "", {"worker": worker, "text": text})
    store.event("message", caller(), log)


def existing(store, kind, id, what):
    id = id.strip().upper()
    doc = store.get(kind, id)
    if not doc:
        die(f"there is no {what} {id}; known: {', '.join(store.all(kind)) or 'none yet'}")
    return doc


def existing_worker(store, name):
    worker = store.get("worker", name)
    if not worker:
        die(f"there is no worker {name}; known: {', '.join(store.all('worker'))}")
    return worker


def need_open_run(run):
    if run["state"] in ("stopping", "done"):
        die(f"run {run['run']} is over; start a new one with `overdrive up`")


def daemon_runs(run):
    with open(os.path.join(run_dir(run), "daemon.lock"), "a") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
    return False


def start_daemon_outside_this_session(run):
    env = {k: v for k, v in os.environ.items() if k not in ENV_THAT_WOULD_TIE_DAEMON_TO_A_SESSION}
    tmpdir_goes_away_with_the_worker = bool(os.environ.get("OD_WORKER"))
    if tmpdir_goes_away_with_the_worker:
        env.pop("TMPDIR", None)
    log = os.path.join(run_dir(run), "daemon.log")
    shell_that_ends_at_once = ["/bin/sh", "-c", '"$@" </dev/null >>"$0" 2>&1 &', log]
    subprocess.run([*shell_that_ends_at_once, sys.executable, os.path.join(SKILL, "lib", "daemon.py"), run],
                   env=env, cwd=common.HOME, start_new_session=True)


def ensure_daemon(run):
    if os.environ.get("OD_NO_DAEMON"):
        return True
    for _ in range(3):
        if daemon_runs(run):
            return True
        start_daemon_outside_this_session(run)
        for _ in range(25):
            time.sleep(0.2)
            if daemon_runs(run):
                return True
    return False


def daemon_problem(run):
    return f"The daemon of {run} does not start, so nothing moves; see {os.path.join(run_dir(run), 'daemon.log')}"


class TernError(Exception):
    pass


def tern(*args):
    try:
        r = subprocess.run([TERN, *map(str, args)], capture_output=True, text=True, timeout=15)
        if r.returncode != 0:
            raise TernError(short(r.stderr or r.stdout, 200))
        return json.loads(r.stdout) if "--json" in args else r.stdout
    except (OSError, subprocess.TimeoutExpired, ValueError) as e:
        raise TernError(short(str(e), 200))


def tern_blocks():
    return [(s, t, b) for s in tern("ls", "--json")["sessions"] for t in s["tabs"] for b in t["blocks"]]


def focused_block(blocks):
    return next((b["id"] for s, t, b in blocks if s["shown"] and t["shown"] and b["focused"]), None)


def shared_board(blocks):
    """The pane with the board of all runs; a board with --run shows only one run."""
    def is_it(block):
        words = " ".join(block.get("args") or [])
        return "overdrive/lib/board.py" in words and "--run" not in words and block.get("exited") is None
    return next((b["id"] for _, _, b in blocks if is_it(b)), None)


def new_tab(session, blocks, *launch):
    place = "tab" if any(s["name"] == session for s, _, _ in blocks) else "session"
    return tern("new", place, session, "--json", *launch)["block"]


def open_board():
    blocks = tern_blocks()
    board = shared_board(blocks)
    if not board:
        board = new_tab(BOARD_SESSION, blocks, "--cwd", SKILL, "--", sys.executable, os.path.join(SKILL, "lib", "board.py"))
        with contextlib.suppress(TernError):
            tern("rename", board, "Board")
    return board


def move_main(run):
    """Gives the run a Tern session with its name and moves MAIN there. The other sessions of the run join it later."""
    pane, name = run["mainPane"], run["project"]
    blocks = tern_blocks()
    home = next((s["name"] for s, _, b in blocks if b["id"] == pane), None)
    if not home:
        raise TernError("your Tern pane was not found")
    if home == name:
        return
    view = [] if focused_block(blocks) == pane else ["--no-focus"]
    makes_the_session = None if any(s["name"] == name for s, _, _ in blocks) else new_tab(name, blocks, "--", "sleep", "60")
    tern("park", pane)
    try:
        tern("unpark", pane, name, *view)
    except TernError:
        with contextlib.suppress(TernError):
            tern("unpark", pane, *view)
        raise
    finally:
        if makes_the_session:
            with contextlib.suppress(TernError):
                tern("close", makes_the_session)


def parse_tasks(text):
    tasks = []
    for line in text.splitlines():
        continues_the_task_above = bool(tasks) and bool(line.strip()) and line[0] in " \t"
        if line.startswith("- ") and line[2:].strip():
            tasks.append(line[2:].strip())
        elif continues_the_task_above:
            tasks[-1] += "\n" + line.rstrip()
    if not tasks:
        die("the task list has no tasks; start each one on its own line with `- `")
    return tasks


def git_identity(folder):
    return [git_output_or_none(folder, "config", key) or "" for key in ("user.name", "user.email")]


def resolve_repo(cwd, base):
    repo = git_output_or_none(cwd, "rev-parse", "--show-toplevel")
    if not repo:
        die(f"{cwd} is not in a git repository; pass --cwd with one, or --no-repo")
    if base and not is_commit(repo, base):
        die(f"there is no branch or commit called {base} in {repo}; pass one that exists with --base")
    base = base or git_output_or_none(repo, "rev-parse", "--verify", "--quiet", "HEAD")
    if not base:
        die(f"{repo} has no commit yet; make one first")
    if not all(git_identity(repo)):
        die(f"git has no user.name or user.email for {repo}; set both with `git config`")
    return repo, base


def new_worker(name, **fields):
    return {"name": name, "needs": [], "heavy": False, "wantHost": None, "requests": [], "base": None, "useRepo": False,
            "state": "queued", "host": None, "branch": None, "sessionId": str(uuid.uuid4()), "queuedAt": now_iso(),
            "revived": 0, **fields}


def new_request(store, text):
    return store.add("request", "R", {"text": text, "state": "open", "at": now_iso()})


def landing_policy(repo, override=None, full_send=False):
    if not repo:
        return {"mode": "local", "target": None, "remote": None, "why": "No repository: nothing gets merged or pushed.", "testflight": None}
    return landing.policy(repo, override=override, full_send=full_send)


def commits_the_target_lacks(repo, rules, base):
    catchup.fetched_target({"repo": repo, "landing": rules})
    return landing.commits_not_on_target(repo, rules, base)


def refuse_to_merge_along(commits, rules, way_out):
    number = catchup.count(len(commits), "commit")
    listed = "\n".join(capped([f"  {c}" for c in commits], LISTED_COMMITS))
    die(f"the run starts with {number} not on {rules['target']}, which would be merged along with the work:\n{listed}\n{way_out}")


def cmd_up(args):
    session, pane = os.environ.get("PI_SESSION_ID"), os.environ.get("TERN_PANE", "")
    if not session:
        die("this is not an omp session; run `overdrive up` from the omp session you talk to")
    if not pane.isdigit():
        die("this omp session is not in Tern; open it there and run `overdrive up` again")
    for name in active_runs():
        if open_store(name).get("run", "run")["mainSession"] == session:
            die(f"this session already has the run {name}; end it first with `overdrive down --run {name}`")
    project = read_text(args.project, "the project title")
    cwd = os.path.realpath(os.path.expanduser(args.cwd or os.getcwd()))
    if not os.path.isdir(cwd):
        die(f"{cwd} is not a folder; pass one that exists with --cwd")
    if args.no_repo and args.base:
        die("--base needs a repository; leave out --base or --no-repo")
    if args.no_repo and (args.landing or args.full_send):
        die("without a repository nothing is merged; leave out --landing and --full-send, or --no-repo")
    repo, base = (None, None) if args.no_repo else resolve_repo(cwd, args.base)
    rules = landing_policy(repo, args.landing, args.full_send)
    extra_commits = commits_the_target_lacks(repo, rules, base) if repo else []
    if extra_commits and rules["mode"] in ("merge", "full-send"):
        target = f"{rules['remote']}/{rules['target']}" if rules["remote"] else rules["target"]
        refuse_to_merge_along(extra_commits, rules, f"Pass --base {target} to leave them out, or --landing local or pr to keep them.")
    git_name, git_email = git_identity(repo or cwd)
    tasks = parse_tasks(read_file(args.tasks, "the task list")) if args.tasks else []

    run_id = f"{slug(project)}-{datetime.datetime.now():%m%d-%H%M}"
    brief = fill_template("orchestrator.md", project=project, run=run_id, cwd=cwd, repo=repo or "none", base=base or "none")
    try:
        os.makedirs(run_dir(run_id))
    except FileExistsError:
        die(f"a run called {run_id} exists already; wait a minute and try again")
    for folder in ("inbox", "sends", "briefs", "reports", "sessions", "wt"):
        os.mkdir(os.path.join(run_dir(run_id), folder))
    write_file(os.path.join(run_dir(run_id), "briefs", f"{ORCHESTRATOR}.md"), brief)

    store = open_store(run_id)
    store.event("up", "you", f"The run {project} started")
    requests = [new_request(store, t) for t in tasks]
    if requests:
        listed = "\n".join(f"{r['id']}: {r['text']}" for r in requests)
        queue_message(store, ORCHESTRATOR, f"[overdrive] New requests from the owner, in the owner's words:\n{listed}",
                      f"You gave the run its first requests: {', '.join(r['id'] for r in requests)}")
    store.put("worker", ORCHESTRATOR, new_worker(ORCHESTRATOR, title="Orchestrator", role=ORCHESTRATOR, model=MODELS["opus-high"],
                                                 wantHost=THIS_MAC, cwd=cwd))
    run = {"run": run_id, "project": project, "cwd": cwd, "repo": repo, "base": base, "mode": "you", "state": "active",
           "startedAt": now_iso(), "wakeAt": None, "mainSession": session, "mainPane": int(pane), "allow": [],
           "gitName": git_name, "gitEmail": git_email, "landing": rules}
    if repo:
        run["startBase"] = git_output_or_none(repo, "rev-parse", base + "^{commit}")
    store.put("run", "run", run)
    os.makedirs(os.path.dirname(common.main_file(session)), exist_ok=True)
    write_file(common.main_file(session), run_id)

    print(f"The run {run_id} is on.")
    for r in requests:
        print(f"  {r['id']}: {short(r['text'])}")
    print(rules["why"])
    if extra_commits and rules["mode"] == "pr":
        print(f"Note: the run starts with {catchup.count(len(extra_commits), 'commit')} not on {rules['target']}; pull requests will contain them too.")
    changed = git_output_or_none(repo, "status", "--porcelain") if repo else None
    if changed:
        print(f"Note: {repo} has uncommitted changes in {len(changed.splitlines())} files; workers do not see them.")
    try:
        move_main(run)
        print(f"This conversation is now in its own Tern session, {project}.")
    except TernError as e:
        print(f"This conversation stays where it is, because Tern did not move it ({e}).")
    try:
        open_board()
        print(f"The board of all runs is in the Tern session {BOARD_SESSION}.")
    except TernError as e:
        print(f"The board did not open ({e}); try `overdrive board`.")
    try:
        tern("rename", pane, f"MAIN: {project}")
        tern("keep-awake", pane, "on")
    except TernError as e:
        print(f"Tern may put this conversation to sleep, and then news comes later ({e}).")
    if not ensure_daemon(run_id):
        print(daemon_problem(run_id))
    print("News of the run arrives in this conversation by itself.")


def cmd_ask(args, store, run):
    need_open_run(run)
    r = new_request(store, read_text(args.text, "the request"))
    queue_message(store, ORCHESTRATOR, f"[overdrive] New request {r['id']} from the owner, in the owner's words:\n{r['text']}",
                  f"You asked for {r['id']}: {short(r['text'])}")
    print(f"{r['id']} is queued for the orchestrator.")


def cmd_tell(args, store, run):
    need_open_run(run)
    text = read_text(args.text, "the message")
    queue_message(store, ORCHESTRATOR, f"[overdrive] The owner says:\n{text}", f"You told the orchestrator: {short(text)}")
    print("Queued for the orchestrator.")


def decision_lines(d):
    lines = [f"{d['id']} ({d['state']}): {d['question']}"]
    for n, option in enumerate(d["options"], 1):
        marks = [mark for mark, number in (("suggested", d["pick"]), ("easiest to undo", d["easiest"])) if number == n]
        lines.append(f"  {n}. {option}" + (f"  ({', '.join(marks)})" if marks else ""))
    lines.append(f"Why {d['pick']}: {d['why']}")
    if d.get("gate"):
        lines.append(f"It {GATES[d['gate']]}, so only the owner can decide.")
    for key, label in (("fable", "Fable"), ("neon", "Neon")):
        advice = (d.get("advice") or {}).get(key)
        if advice and advice.get("error"):
            lines.append(f"{label} gave no advice: {short(advice['error'])}")
        elif advice:
            lines.append(f"{label} says {advice['choice']}: {advice['why']}")
    if d["state"] == "answered":
        reason = f" ({d['reason']})" if d.get("reason") else ""
        lines.append(f"Answered by {d['answeredBy']}: {d['answer']}{reason}")
    return lines


def cmd_decision(args, store, run):
    print("\n".join(decision_lines(existing(store, "decision", args.id, "decision"))))


def cmd_answer(args, store, run):
    need_open_run(run)
    d = existing(store, "decision", args.id, "decision")
    gate = d.get("gate")
    if args.approve and not gate:
        die(f"{d['id']} has no gate to open; leave out --approve")
    text = read_text(args.text, "the answer")
    number = text.strip()
    is_option_number = number.isdecimal() and 1 <= int(number) <= len(d["options"])
    answer = d["options"][int(number) - 1] if is_option_number else text
    store.update("decision", d["id"], state="answered", answer=answer, answeredBy="you", reason=None, answeredAt=now_iso())
    store.event("answer", "you", f"You answered {d['id']}: {short(answer)}")
    print(f"{d['id']} is answered: {short(answer)}. The orchestrator hears it next.")
    if args.approve:
        open_gate(store, gate)
    elif gate and gate not in run["allow"]:
        print(f"The gate {gate} is still closed; if this answer needs it, open it with `overdrive allow {gate}`.")


def next_time(text):
    try:
        at = datetime.datetime.strptime(text, "%H:%M")
    except ValueError:
        die(f"{text} is not a time; use one like --until 07:00")
    now = datetime.datetime.now()
    wake = now.replace(hour=at.hour, minute=at.minute, second=0, microsecond=0)
    if wake <= now:
        wake += datetime.timedelta(days=1)
    return wake.astimezone().isoformat(timespec="seconds")


def cmd_sleep(args, store, run):
    need_open_run(run)
    wake = next_time(args.until) if args.until else None
    store.update("run", "run", mode="sleep", wakeAt=wake)
    until = f"until {clock(wake)}" if wake else "until you run `overdrive awake`"
    store.event("sleep", "you", f"Sleep mode is on {until}")
    print(f"Sleep mode is on {until}. Decisions without a gate are made for you; gated ones wait.")
    if run["state"] == "paused":
        print("The run is still paused, so nothing moves tonight; run `overdrive go` to change that.")


def cmd_awake(args, store, run):
    if run["state"] != "done":
        run = store.update("run", "run", mode="you", wakeAt=None)
        store.event("awake", "you", "You are back; decisions wait for you again")
    print_catchup(store, run, resolve_since("sleep", store, run))


def cmd_catchup(args, store, run):
    since = resolve_since(args.since, store, run)
    print_catchup(store, run, since)
    others = [name for name in known_runs() if name != run["run"]] if args.all else []
    for other in map(open_store, others):
        if touched_since(other, since):
            print()
            print_catchup(other, other.get("run", "run"), since)


def print_catchup(store, run, since):
    read_up_to = now_iso()
    print(catchup.text(catchup.facts(store, run, since)))
    store.put("cursor", "catchup", {"at": read_up_to})


def resolve_since(since, store, run):
    ago = re.fullmatch(r"(\d+)([mhd])", since)
    if since == "sleep":
        return max((e["ts"] for e in store.events() if e["type"] == "sleep"), default=run["startedAt"], key=datetime.datetime.fromisoformat)
    if since == "last":
        return store.get("cursor", "catchup", {"at": run["startedAt"]})["at"]
    if ago:
        unit = {"m": "minutes", "h": "hours", "d": "days"}[ago[2]]
        moment = datetime.datetime.now() - datetime.timedelta(**{unit: int(ago[1])})
        return moment.astimezone().isoformat(timespec="seconds")
    try:
        return datetime.datetime.fromisoformat(since).astimezone().isoformat(timespec="seconds")
    except ValueError:
        die(f"{since} is not a time; use sleep, last, a span such as 8h, or a date such as 2026-12-27T22:00")


def touched_since(store, since):
    newest = store.events(limit=1)
    return bool(newest) and datetime.datetime.fromisoformat(newest[-1]["ts"]) >= datetime.datetime.fromisoformat(since)


def known_runs():
    names = sorted(os.listdir(common.RUNS)) if os.path.isdir(common.RUNS) else []
    with_state = [n for n in names if os.path.exists(os.path.join(run_dir(n), "state.db"))]
    return [n for n in with_state if open_store(n).get("run", "run")]


def newest_run():
    runs = {name: open_store(name).get("run", "run") for name in known_runs()}
    mine = {n: r for n, r in runs.items() if r["mainSession"] == os.environ.get("PI_SESSION_ID")}
    candidates = mine or runs
    if not candidates:
        die("there is no run yet; start one with `overdrive up`")
    return max(candidates, key=lambda n: datetime.datetime.fromisoformat(candidates[n]["startedAt"]))


def cmd_full_send(args, store, run):
    need_open_run(run)
    if not run["repo"]:
        die("this run has no repository, so there is nothing to merge; start one with a repository for that")
    uses_pull_requests = run["landing"]["mode"] in ("pr", "full-send")
    rules = landing_policy(run["repo"], "pr" if uses_pull_requests else None, full_send=True)
    extra_commits = commits_the_target_lacks(run["repo"], rules, run["base"]) if rules["mode"] != "local" else []
    if extra_commits:
        refuse_to_merge_along(extra_commits, rules, f"Bring them to {rules['target']} first, or leave the run as it is.")
    store.update("run", "run", landing=rules)
    store.event("full_send", "you", "You turned on full-send: finished work is merged without waiting for you")
    print(rules["why"])


def cmd_pause(args, store, run):
    need_open_run(run)
    store.update("run", "run", state="paused")
    store.event("pause", "you", "You paused the run")
    print("Paused. Workers stop where they are; `overdrive go` lets them go on.")


def cmd_go(args, store, run):
    need_open_run(run)
    store.update("run", "run", state="active")
    store.event("go", "you", "You let the run go on")
    print("The run goes on.")


def open_gate(store, gate):
    store.mutate("run", "run", lambda doc: {**doc, "allow": sorted({*doc["allow"], gate})})
    store.event("allow", "you", f"You opened the gate {gate}")
    print(f"The gate {gate} is open: work that {GATES[gate]} may go on. `overdrive deny {gate}` closes it.")


def cmd_allow(args, store, run):
    need_open_run(run)
    open_gate(store, args.gate)


def cmd_deny(args, store, run):
    need_open_run(run)
    store.mutate("run", "run", lambda doc: {**doc, "allow": [g for g in doc["allow"] if g != args.gate]})
    store.event("deny", "you", f"You closed the gate {args.gate}")
    print(f"The gate {args.gate} is closed: work that {GATES[args.gate]} waits for you.")


def cmd_board(args):
    run = open_store(find_run(args.run)).get("run", "run") if args.run else None
    for name in active_runs():
        if not ensure_daemon(name):
            print(f"overdrive: {daemon_problem(name)}", file=sys.stderr)
    try:
        if run and run["state"] == "done":
            blocks = tern_blocks()
            board = new_tab(BOARD_SESSION, blocks, "--cwd", run["cwd"], "--", sys.executable, os.path.join(SKILL, "lib", "board.py"), "--run", run["run"])
            tern("rename", board, f"Board: {run['project']}")
        else:
            board = open_board()
        tern("focus", board)
    except TernError as e:
        die(f"Tern did not open the board ({e}); check that Tern runs and try again")
    print(f"The board is in the Tern session {BOARD_SESSION}.")


def cmd_feed(args, store, run):
    if args.seen is not None:
        store.put("cursor", "feed", {"seq": args.seen})
        return
    over = run["state"] == "done"
    problem = None if over or ensure_daemon(run["run"]) else daemon_problem(run["run"])
    events = [{"seq": e["seq"], "text": e["text"]} for e in store.unread_feed()]
    if over and not events:
        with contextlib.suppress(FileNotFoundError):
            os.remove(common.main_file(run["mainSession"]))
    print(json.dumps({"events": events, "problem": problem}))


def wait_until_done(store, run_id):
    started, shown, next_check, next_line = time.time(), None, 0, 0
    while store.get("run", "run")["state"] != "done":
        now = time.time()
        if now >= next_check:
            if not ensure_daemon(run_id):
                print(daemon_problem(run_id), flush=True)
            next_check = time.time() + 10
        live = [n for n, w in store.all("worker").items() if w["state"] in LIVE]
        line = f"Waiting for {', '.join(live)} to stop" if live else "Cleaning up and bringing the work home"
        if line != shown or now >= next_line:
            print(f"{line} ({span(now - started)})", flush=True)
            shown, next_line = line, now + 30
        time.sleep(0.5)


def cmd_down(args, store, run):
    if run["state"] != "done":
        if run["state"] != "stopping":
            store.update("run", "run", state="stopping")
            store.event("down", "you", "You ended the run")
        wait_until_done(store, run["run"])
        with contextlib.suppress(TernError):
            tern("keep-awake", run["mainPane"], "off")
            tern("rename", run["mainPane"], "")
    print(f"The run {run['run']} is over.")
    print("\n".join(cleanup_lines(store) or ["Nothing was left to remove, and nothing was kept."]))
    print(f"The whole report: overdrive report --run {run['run']}")


def owned_text(item):
    note = f" ({item['note']})" if item.get("note") else ""
    return f"{item['kind']} {item['ref']} of {item['worker']}{note}"


def cleanup_lines(store):
    owned = store.all("owned").values()
    ended = [e for e in store.events() if e["type"] == "run_ended"]
    removed = ended[-1].get("removed") if ended else [owned_text(o) for o in owned if o["state"] == "removed"]
    kept = store.get("run", "run").get("leftovers")
    if kept is None:
        kept = [owned_text(o) for o in owned if o["state"] == "kept"]
    return capped([f"Removed: {r}" for r in removed or []], 20) + [f"Kept: {k}" for k in kept]


def landed_text(doc):
    where = doc.get("pr") or doc.get("commit") or ""
    shipped = f"; TestFlight: {doc['testflight']}" if doc.get("testflight") else ""
    note = f"; {doc['note']}" if doc.get("note") else ""
    return f"{doc['worker']}: {doc['state']} {where}".rstrip() + shipped + note


def cmd_report(args, store, run):
    def section(title, lines):
        return [f"{title}:", *[f"  {line}" for line in lines], ""] if lines else []

    requests, decisions, workers = store.all("request").values(), store.all("decision").values(), store.all("worker")
    done = [f"{r['id']}: {short(r['text'])}. Proof: {r['proof']}" for r in requests if r["state"] == "done"]
    dropped = [f"{r['id']}: {short(r['text'])}. Why: {r['proof']}" for r in requests if r["state"] == "dropped"]
    unfinished = [f"{r['id']} ({r['state']}): {one_line(r['text'])}" for r in requests if r["state"] in ("open", "working")]
    landed = [landed_text(x) for x in store.all("landed").values()]
    decided = [f"{d['id']}: {short(d['question'])} -> {d['answer']}. Why: {d.get('reason') or 'no reason given'}"
               for d in decisions if d["state"] == "answered" and d.get("answeredBy") == "overdrive"]
    waiting = [f"{d['id']}: {short(d['question'])}" + (f" (it {GATES[d['gate']]})" if d.get("gate") else "")
               for d in decisions if d["state"] != "answered"]
    revived = [f"{w['title']} ({n}): {w['revived']} times" for n, w in workers.items() if w.get("revived")]
    failed = [f"{w['title']} ({n})" for n, w in workers.items() if w["state"] == "failed"]
    given_up = [f"{w['title']} ({n}): {w['abandoned']}" for n, w in workers.items() if w.get("abandoned")]
    cost = sum(m.get("cost") or 0 for m in store.all("model").values())
    lines = [f"{run['project']} ({run['run']}), started {clock(run['startedAt'])}", "",
             *(section("Finished", done) or ["Nothing was finished.", ""]),
             *section("Not finished", unfinished),
             *section("Dropped", dropped),
             *section("Landed", landed),
             *section("Decided by overdrive", decided),
             *section("Waiting for your decision", waiting),
             *section("Crashed and brought back", revived),
             *section("Failed for good", failed),
             *section("Given up", given_up),
             *section("Cleanup", cleanup_lines(store)),
             f"Cost so far, at API prices: ${cost:,.2f}"]
    print("\n".join(lines))


def check_command(host):
    run_id = CHECK_RUN_SO_THE_DAEMONS_NODE_LIVES_ON
    if host["ssh"]:
        return [*SSH, host["ssh"], f"python3 ~/.omp/overdrive/code/lib/node.py {run_id}; rm -rf ~/.omp/overdrive/runs/{run_id}"]
    return [sys.executable, os.path.join(SKILL, "lib", "node.py"), run_id]


def ask_node(node, request):
    with contextlib.suppress(OSError, ValueError):
        node.stdin.write(json.dumps(request) + "\n")
        node.stdin.flush()
        for line in node.stdout:
            message = json.loads(line)
            if message.get("re") == request["id"]:
                return message
    return None


def end_node(node):
    with contextlib.suppress(OSError):
        node.stdin.close()
    try:
        node.wait(5)
    except subprocess.TimeoutExpired:
        node.kill()
        node.wait()
    node.stdout.close()


def check_host(host):
    with tempfile.TemporaryFile("w+") as errors:
        node = subprocess.Popen(check_command(host), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errors, text=True)
        limit = threading.Timer(CHECK_TIMEOUT, node.kill)
        limit.start()
        reply = ask_node(node, {"id": 1, "op": "check", "ios": "ios" in host["can"], "remote": bool(host["ssh"])})
        limit.cancel()
        end_node(node)
        if reply and reply["ok"]:
            return reply["items"]
        errors.seek(0)
        last_error_line = (errors.read().strip().splitlines() or ["no reply"])[-1]
    reason = reply["error"] if reply else last_error_line
    return [{"name": "helper", "ok": False, "text": f"cannot check this machine ({short(reason, 160)}); wake it and check its network"}]


@contextlib.contextmanager
def one_check_at_a_time():
    home = os.open(common.HOME, os.O_RDONLY)
    try:
        fcntl.flock(home, fcntl.LOCK_EX)
        yield
    finally:
        os.close(home)


def cmd_check(args, store, run):
    hosts = load_hosts().values()
    with one_check_at_a_time():
        with concurrent.futures.ThreadPoolExecutor() as pool:
            results = list(pool.map(check_host, hosts))
        shutil.rmtree(run_dir(CHECK_RUN_SO_THE_DAEMONS_NODE_LIVES_ON), ignore_errors=True)
    items = [(i["ok"], f"{h['name']}, {i['name']}: {i['text']}") for h, found in zip(hosts, results) for i in found]
    for ok, text in sorted(items, key=lambda item: item[0]):
        print(f"{'ok    ' if ok else 'NOT OK'} {text}")
    for d in store.all("decision").values():
        if d["state"] == "open":
            print(f"DECIDE {d['id']}: {short(d['question'])}; see `overdrive decision {d['id']}`")
    closed = [g for g in GATES if g not in run["allow"]]
    if closed:
        print(f"Closed gates, work that needs them waits for you: {', '.join(f'{g} ({GATES[g]})' for g in closed)}")


def worker_line(name, w, hosts):
    host = hosts.get(w.get("host"), {}).get("name")
    parts = [f"{w['state']} on {host}" if host else w["state"]]
    if w["state"] == "queued" and w.get("waitReason"):
        parts.append(w["waitReason"])
    parts.append(model_label(w["model"]))
    if w.get("requests"):
        parts.append("for " + ",".join(w["requests"]))
    if w["state"] == "running" and w.get("tool"):
        parts.append(short(w["tool"].get("intent") or w["tool"]["name"], 50))
    if w["state"] in LIVE and w.get("lastActivity"):
        parts.append(f"active {span(age(w['lastActivity']))} ago")
    context = w.get("context")
    if context and context.get("limit"):
        parts.append(f"context {(context.get('used') or 0) / context['limit']:.0%}")
    if w.get("reportHead"):
        parts.append(f"report: {short(w['reportHead'], 80)}")
    return f"  {name} \"{short(w['title'], 50)}\": {'; '.join(parts)}"


def host_line(key, host, live):
    if not live:
        return f"{key} ({host['name']}): no news yet"
    if not live.get("online"):
        return f"{key} ({host['name']}): offline {short(live.get('error'), 80)}".rstrip()
    return (f"{key} ({host['name']}): {live.get('workers') or 0} of {host['max']} workers, cpu {live.get('cpu') or 0:.0%}, "
            f"ram {live.get('ram') or 0:.0%}, disk {live.get('disk') or 0:.0%}")


STATUS_WORKERS, STATUS_REQUESTS, STATUS_DECISIONS = 13, 6, 5


def cmd_status(args, store, run):
    hosts, live_hosts = load_hosts(), store.all("host")
    mode = "the owner sleeps" if run["mode"] == "sleep" else "the owner is here"
    wake = f" until {clock(run['wakeAt'])}" if run.get("wakeAt") else ""
    gates = f"open gates: {', '.join(run['allow'])}" if run["allow"] else "all gates closed"
    lines = [f"{run['run']} \"{short(run['project'])}\": {run['state']}; {mode}{wake}; {gates}"]

    workers = store.all("worker")
    current = [worker_line(n, w, hosts) for n, w in workers.items() if w["state"] not in ("done", "failed")]
    ended = [f"{n} ({w['state']})" for n, w in workers.items() if w["state"] in ("done", "failed")]
    lines.append(f"Workers: {len(current)} now" + (f"; ended: {short(', '.join(ended), 200)}" if ended else ""))
    lines += capped(current, STATUS_WORKERS)

    requests = store.all("request").values()
    todo = [f"  {r['id']} ({r['state']}): {one_line(r['text'])}" for r in requests if r["state"] in ("open", "working")]
    lines.append(f"Requests: {len(requests) - len(todo)} closed, {len(todo)} to do")
    lines += capped(todo, STATUS_REQUESTS, "; `overdrive report` lists all")

    waiting = [f"  {d['id']} ({d['state']}): {short(d['question'])}" for d in store.all("decision").values() if d["state"] != "answered"]
    lines.append(f"Decisions waiting: {len(waiting)}")
    lines += capped(waiting, STATUS_DECISIONS, "; `overdrive report` lists all")

    lines.append("Machines: " + " | ".join(host_line(k, h, live_hosts.get(k)) for k, h in hosts.items()))
    limits = [f"{i['label']} ({i['provider']}) {i['used']:.0%} used" for i in store.get("limits", "all", {"items": []})["items"]]
    lines.append("Limits: " + (", ".join(limits) or "no reading yet"))
    print("\n".join(lines))


def cmd_hosts(args, store, run):
    live = store.all("host")
    for key, host in load_hosts().items():
        print(f"{host_line(key, host, live.get(key))}; can: {', '.join(host['can'])}")


def fable_is_used_up(store):
    def used_now(item):
        has_reset = item.get("resetsAt") and item["resetsAt"] <= time.time() * 1000
        return 0 if has_reset else item["used"]

    limits = store.get("limits", "all", {"items": []})["items"]
    return any(used_now(i) >= CLAUDE_HOLD for i in limits if i["provider"] == "anthropic" and "fable" in i["id"])


def check_model(store, alias, role):
    if alias not in MODELS:
        die(f"there is no model {alias}; use one of {', '.join(MODELS)}")
    if MODELS[alias].startswith(FABLE) and role not in FABLE_ROLES:
        die(f"Fable is only for the roles {' and '.join(FABLE_ROLES)}; use opus-high, or set --role")
    stands_in_for_fable = alias == QUALITY_MODEL_WITHOUT_FABLE and fable_is_used_up(store)
    if role == "quality" and alias != QUALITY_MODEL and not stands_in_for_fable:
        die(f"a quality review runs on {QUALITY_MODEL}; {QUALITY_MODEL_WITHOUT_FABLE} is allowed only while Fable's weekly limit is used up")
    return MODELS[alias]


def check_place(needs, want):
    hosts = load_hosts()
    if want and want not in hosts:
        die(f"there is no host {want}; use one of {', '.join(hosts)}")
    known = sorted({c for h in hosts.values() for c in h["can"]})
    unknown = [n for n in needs if n not in known]
    if unknown:
        die(f"no host offers {', '.join(unknown)}; --needs knows {', '.join(known)}")
    if want and not set(needs) <= set(hosts[want]["can"]):
        die(f"{want} does not offer all of {', '.join(needs)}; leave out --host or choose another one")
    if not any(set(needs) <= set(h["can"]) for h in hosts.values()):
        die(f"no single host offers all of {', '.join(needs)}; split the work")


def report_path_on_any_host(run_id, name):
    path = os.path.join(run_dir(run_id), "reports", f"{name}.md")
    return path.replace(os.path.expanduser("~") + "/", "~/", 1)


def branch_of(run, name):
    return f"od/{run['run']}/{name}"


def keeps_text(gate):
    return "\n".join(f"- `{k['file']}:{k['line']}`: {one_line(k['why'])}" for k in gate.get("keeps") or []) or "none"


def change_values(store, run, name):
    author = existing_worker(store, name)
    if not author["useRepo"]:
        die(f"{name} works without a repository, so it has no branch; choose a worker that has one")
    branch = author.get("branch") or branch_of(run, name)
    head = git_output_or_none(run["repo"], "rev-parse", "--verify", "--quiet", branch + "^{commit}")
    if not head:
        die(f"{name} has no branch in {run['repo']} yet; wait for its turn to end")
    rules = run["landing"]
    requests = [store.get("request", id) for id in author["requests"]]
    return {"worker": name, "branch": branch, "head": head, "base": author.get("baseSha") or author["base"], "mode": rules["mode"],
            "target": rules.get("target") or "none", "testflight": rules.get("testflight") or "no",
            "kind": "a bug fix" if author.get("bug") else "not marked as a bug fix",
            "keeps": keeps_text(store.get("gate", name, {})),
            "requests": "\n".join(f"{r['id']}: {r['text']}" for r in requests) or "none"}


def queue_worker(store, run, doc, brief):
    name = doc["name"]

    def claim_name_with_brief_in_place(old):
        if old:
            die(f"the name {name} was already used in this run ({old['state']}); choose another one, such as {name[:29]}-2")
        write_file(os.path.join(run_dir(run["run"]), "briefs", f"{name}.md"), brief)
        return doc

    store.mutate("worker", name, claim_name_with_brief_in_place)
    store.event("queued", name, f"{doc['title']} is waiting for a machine")
    print(f"{name} is queued; it starts as soon as a machine has room. You get a message when its turn ends.")


def reviewed_worker(run, base):
    prefix = branch_of(run, "")
    if not (base or "").startswith(prefix):
        die(f"a quality review needs the branch of the worker it reviews; pass --base {prefix}NAME")
    return base[len(prefix):]


def cmd_start(args, store, run):
    need_open_run(run)
    name = args.name
    if not NAME.fullmatch(name):
        die(f"{name} is not a usable name; use up to 31 small letters, digits and dashes, such as login-page")
    title = read_text(args.title, "the title")
    model = check_model(store, args.model, args.role)
    needs = [n.strip() for n in args.needs.split(",") if n.strip()]
    check_place(needs, args.host)
    requests = [existing(store, "request", r, "request")["id"] for r in args.requests.split(",") if r.strip()]
    use_repo = bool(run["repo"]) and not args.no_repo
    if args.base and not use_repo:
        die("--base needs a repository; leave out --base or --no-repo")
    if args.base and not is_commit(run["repo"], args.base):
        die(f"there is no branch or commit called {args.base} in {run['repo']}; pass one that exists with --base")
    task_without_earlier_preamble = read_file(args.brief, "the brief").rpartition(TASK_STARTS_HERE)[2].strip("\n")
    if not task_without_earlier_preamble.strip():
        die("the brief has no task in it; write what the worker must do")
    change = change_values(store, run, reviewed_worker(run, args.base)) if args.role == "quality" else {}
    preamble = fill_template(BRIEFS.get(args.role, "worker.md"), title=title, report=report_path_on_any_host(run["run"], name),
                             role=args.role, **change)
    brief = f"{preamble.rstrip()}\n\n{TASK_STARTS_HERE}\n\n{task_without_earlier_preamble}\n"
    doc = new_worker(name, title=title, role=args.role, model=model, needs=needs, heavy=args.heavy, wantHost=args.host,
                     requests=requests, base=(args.base or run["base"]) if use_repo else None, useRepo=use_repo)
    if args.docs:
        doc["docs"] = True
    if args.bug:
        doc["bug"] = True
    queue_worker(store, run, doc, brief)


def free_lander_name(workers, name):
    base = f"land-{name}"[:28].rstrip("-")
    candidates = [base, *(f"{base}-{n}" for n in range(2, 100))]
    return next(c for c in candidates if c not in workers)


def refuse_while_landing(workers, name):
    for w in workers.values():
        if w.get("lands") == name and w["state"] in ("queued", *LIVE):
            die(f"{w['name']} is already landing {name}; wait for its message")


def cmd_land(args, store, run):
    need_open_run(run)
    change = change_values(store, run, args.name)
    workers = store.all("worker")
    refuse_while_landing(workers, args.name)
    catchup.fetched_target(run)
    missing = landing.ready(store, args.name)
    if not missing and workers[args.name]["head"] != change["head"]:
        missing = ["it has newer commits than the checked one; wait for its turn to end, then have the new commit checked"]
    if missing:
        print(f"{args.name} may not land yet:")
        print("\n".join(f"  {reason}" for reason in missing))
        return 1
    name, title = free_lander_name(workers, args.name), f"Land: {workers[args.name]['title']}"
    brief = fill_template(BRIEFS[LANDER], title=title, report=report_path_on_any_host(run["run"], name), role=LANDER, **change)
    print(f"{args.name} passed the quality gate; {landing.tests_words(store.get('gate', args.name))}.")
    queue_worker(store, run, new_worker(name, title=title, role=LANDER, model=MODELS["opus-medium"], needs=["local"],
                                        heavy=bool(run["landing"].get("testflight")), requests=workers[args.name]["requests"],
                                        base=change["head"], useRepo=True, lands=args.name), brief)


def live_worker(store, name):
    worker = existing_worker(store, name)
    if worker["state"] in ("done", "failed"):
        die(f"{name} has ended ({worker['state']}); start a new worker for more work")
    return worker


def cmd_say(args, store, run):
    need_open_run(run)
    if args.name == ORCHESTRATOR:
        die("the orchestrator gets its messages through `overdrive tell`; use that")
    worker = live_worker(store, args.name)
    text = read_text(args.text, "the message")
    queue_message(store, args.name, text, f"{worker['title']} got a message: {short(text)}")
    print(f"Queued for {args.name}.")


def cmd_stop(args, store, run):
    if args.name == ORCHESTRATOR:
        die("the orchestrator runs as long as the run does; end the run with `overdrive down`")
    worker = live_worker(store, args.name)
    store.update("worker", args.name, stopRequested=True)
    store.event("stop", args.name, f"{worker['title']} was asked to stop")
    print(f"{args.name} stops and gets cleaned up; its branch and report stay.")


def cmd_abandon(args, store, run):
    worker, why = existing_worker(store, args.name), read_text(args.why, "the reason")
    if worker["role"] != "worker" or not worker["useRepo"]:
        die(f"{args.name} has no change of its own to give up; use `overdrive stop` to end it")
    if worker["state"] in ("queued", *LIVE):
        die(f"{args.name} is still {worker['state']}; end it with `overdrive stop {args.name}` first")
    refuse_while_landing(store.all("worker"), args.name)
    if landing.counts_as_landed(store.get("landed", args.name), worker):
        die(f"{args.name} has landed, so it cannot be given up; start a new worker to take the change back")
    store.update("worker", args.name, abandoned=why)
    store.event("abandoned", args.name, f"{worker['title']} was given up: {short(why, 300)}")
    print(f"{args.name} is given up; its branch stays, and its requests can close without it.")


def close_request(store, id, state, proof, verb):
    r = existing(store, "request", id, "request")
    if r["state"] in ("done", "dropped"):
        die(f"{r['id']} is already {r['state']}; nothing is left to do for it")
    store.update("request", r["id"], state=state, proof=proof, doneAt=now_iso())
    store.event(state, caller(), f"{r['id']} {verb}: {short(r['text'])}. {short(proof, 300)}", feed=True)
    print(f"{r['id']} {verb}.")


def not_landed_text(worker, doc):
    name, detail = worker["name"], ""
    if doc and doc["state"] == "failed" and doc.get("note"):
        detail = f" ({doc['note']})"
    elif doc and doc["state"] != "failed":
        detail = " in its newest version"
    return f"{name} is not landed{detail}, run `overdrive land {name}`"


def what_keeps_open(store, run, request_id, no_code):
    def may_have_code(w):
        ended_without_commits = w["state"] in ("done", "failed") and not w.get("commits")
        does_not_count = ended_without_commits or w.get("abandoned")
        return w["role"] == "worker" and w["useRepo"] and request_id in w["requests"] and not does_not_count

    branches = [w for w in store.all("worker").values() if may_have_code(w)]
    if no_code:
        return [f"{w['name']} has {w['commits']} commits, so --no-code is wrong" for w in branches if w.get("commits")]
    if not branches:
        return ["no worker changed code for it; add --no-code if that is right"]
    docs = store.all("landed")
    landed = [w for w in branches if landing.counts_as_landed(docs.get(w["name"]), w)]

    def was_joined_into(w, x):
        head, joined, start = w.get("head"), x.get("head"), x.get("baseSha")
        was_there_at_the_start = landing.is_part_of(run["repo"], head, start)
        return bool(start) and landing.is_part_of(run["repo"], head, joined) and not was_there_at_the_start

    def was_checked_as_part_of_a_landed_change(w):
        return any(was_joined_into(w, x) and not landing.ready(store, x["name"]) for x in landed)

    def came_along_after_its_own_checks(w):
        came_along = any(landing.is_part_of(run["repo"], w.get("head"), x.get("head")) for x in landed)
        return came_along and not landing.ready(store, w["name"])

    def is_covered(w):
        return w in landed or was_checked_as_part_of_a_landed_change(w) or came_along_after_its_own_checks(w)

    return ([not_landed_text(w, docs.get(w["name"])) for w in branches if not is_covered(w)]
            + [f"nobody used the result of {w['name']}, have it checked with `overdrive live`" for w in landed if not store.get("live", w["name"])])


def cmd_done(args, store, run):
    r = existing(store, "request", args.id, "request")
    proof = read_text(args.proof, "the proof")
    reasons = what_keeps_open(store, run, r["id"], args.no_code) if r["state"] in ("open", "working") else []
    if reasons:
        die(f"{r['id']} cannot be closed yet: {'; '.join(reasons)}")
    close_request(store, r["id"], "done", proof, "is done")


def cmd_drop(args, store, run):
    close_request(store, args.id, "dropped", read_text(args.why, "the reason"), "was dropped")


def cmd_decide(args, store, run):
    need_open_run(run)
    count = len(args.options)
    if count < 2:
        die("a decision needs at least two options; repeat --option for each one")
    for flag, number in (("--pick", args.pick), ("--easiest", args.easiest)):
        if not 1 <= number <= count:
            die(f"{flag} must be the number of an option, from 1 to {count}")
    question, why = read_text(args.question, "the question"), read_text(args.why, "the reason")
    advisers_first = args.advise or (run["mode"] == "sleep" and not args.gate)
    d = store.add("decision", "D", {"question": question, "options": args.options, "pick": args.pick, "why": why,
                                    "easiest": args.easiest, "gate": args.gate, "by": caller(),
                                    "state": "advising" if advisers_first else "open", "at": now_iso(), "advice": {}})
    if advisers_first:
        store.event("decision", caller(), f"{d['id']} goes to the advisers first: {short(question)}")
        print(f"{d['id']} goes to the advisers first. Go on with other work; the answer comes as a message.")
    else:
        store.event("decision_open", caller(), f"{d['id']} needs your decision: {short(question, 300)}", feed=True)
        print(f"{d['id']} waits for the owner. Go on with other work; the answer comes as a message.")


def cmd_news(args, store, run):
    store.event("news", caller(), read_text(args.text, "the news"), feed=True)
    print("Sent to the owner.")


def cmd_readreport(args, store, run):
    existing_worker(store, args.name)
    path = os.path.join(run_dir(run["run"]), "reports", f"{args.name}.md")
    if not os.path.exists(path):
        die(f"{args.name} has not written a report yet; wait for its turn to end")
    with open(path, encoding="utf-8", errors="replace") as f:
        print(f.read().rstrip())


def inbox_path():
    return os.path.join(os.environ["OD_DIR"], "inbox", f"{os.environ['OD_WORKER']}.jsonl")


def send(item_kind, **fields):
    line = json.dumps({"t": int(time.time() * 1000), "kind": item_kind, **fields}) + "\n"
    with open(inbox_path(), "a", encoding="utf-8") as f:
        f.write(line)


def lock_holder(name):
    try:
        with open(os.path.join(os.environ["OD_DIR"], "ctl.json"), encoding="utf-8") as f:
            locks = json.load(f).get("locks") or {}
    except FileNotFoundError:
        return None
    return (locks.get(name) or {}).get("holder")


def last_word_was_unlock(name):
    last = None
    with contextlib.suppress(FileNotFoundError), open(inbox_path(), encoding="utf-8", errors="replace") as f:
        for line in f:
            if '"lock"' not in line and '"unlock"' not in line:
                continue
            with contextlib.suppress(ValueError):
                item = json.loads(line)
                if item.get("kind") in ("lock", "unlock") and item.get("name") == name:
                    last = item["kind"]
    return last == "unlock"


def check_lock_name(name):
    if not NAME.fullmatch(name):
        die(f"{name} is not a usable lock name; use small letters, digits and dashes, such as simulator")


def cmd_lock(args):
    check_lock_name(args.name)
    me, deadline, asked = os.environ["OD_WORKER"], time.time() + args.wait, False
    old_grant_may_still_show = last_word_was_unlock(args.name)
    while True:
        holder = lock_holder(args.name)
        if holder != me:
            old_grant_may_still_show = False
            if not asked:
                send("lock", name=args.name)
                asked = True
        elif not old_grant_may_still_show:
            print(f"You hold {args.name}. Release it with `overdrive unlock {args.name}` as soon as you are done.")
            return 0
        if time.time() >= deadline:
            break
        time.sleep(0.3)
    held_by_another = holder and holder != me
    print(f"{args.name} is {f'held by {holder}' if held_by_another else 'not yours yet'}. Your request stays in the queue; run again:")
    print(f"  overdrive lock {args.name} --wait {args.wait}")
    return 3


def cmd_unlock(args):
    check_lock_name(args.name)
    send("unlock", name=args.name)
    print(f"{args.name} is released.")


def cmd_own(args):
    from node import proc_start

    kind, ref, extra = args.kind, args.ref, {}
    is_number = ref.isdecimal()
    if kind == "pid" or (kind == "emulator" and is_number):
        start = proc_start(int(ref)) if is_number and int(ref) > 1 else None
        if not start:
            die(f"{ref} is not the number of a running process; pass the PID while it runs")
        extra["start"] = start
    if kind == "simulator" and not UDID.fullmatch(ref):
        die("a simulator is registered by its UDID; find it with `xcrun simctl list devices`")
    if kind in ("path", "worktree"):
        ref = os.path.realpath(os.path.expanduser(ref))
    send("own", what=kind, ref=ref, **extra)
    print(f"Registered {kind} {ref}; it is removed when you end.")


def keeps_path():
    return os.path.join(os.environ["OD_DIR"], "reports", f"{os.environ['OD_WORKER']}.keeps.json")


def read_keeps():
    try:
        with open(keeps_path(), encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return []


def worktree_root():
    root = git_output_or_none(os.getcwd(), "rev-parse", "--show-toplevel")
    if not root:
        die("this folder is not a git worktree; run it inside the one with the change")
    return root


def split_place(place):
    match = PLACE_IN_FILE.fullmatch(place)
    if not match:
        die(f"{place} has no line number; write it as FILE:LINE, such as src/app.ts:12")
    return match[1], int(match[2])


def cmd_keep(args):
    file, line = split_place(args.place)
    root, path = worktree_root(), os.path.realpath(file)
    if not os.path.isfile(path) or not path.startswith(root + os.sep):
        die(f"there is no file {file} in this worktree; give its path from here")
    keep = {"file": os.path.relpath(path, root), "line": line, "why": read_text(args.why, "the reason")}
    others = [k for k in read_keeps() if (k["file"], k["line"]) != (keep["file"], line)]
    os.makedirs(os.path.dirname(keeps_path()), exist_ok=True)
    write_file(keeps_path(), json.dumps([*others, keep], indent=1))
    print(f"Noted for {keep['file']}:{line}. The quality reviewer must agree. Run `overdrive gate` again.")


def full_sha(ref):
    sha = git_output_or_none(os.getcwd(), "rev-parse", "--verify", "--quiet", ref + "^{commit}")
    if not sha and not SHA.fullmatch(ref):
        die(f"{ref} is not a commit in this folder; pass the full 40 characters of the commit you checked")
    return sha or ref


def tests_lines(tests):
    notes = [f"  {note}" for note in tests.get("notes") or []]
    survivors = [f"  not noticed: {s}" for s in tests.get("survivors") or []]
    words = landing.tests_words({"tests": tests})
    return [words[0].upper() + words[1:], *notes, *survivors]


def cmd_gate(args):
    import quality

    root, base = worktree_root(), args.base or os.environ.get("OD_BASE")
    if not base:
        die("the start of this branch is not known here; pass --base with the branch or commit it started from")
    if not is_commit(root, base):
        die(f"there is no branch or commit called {base} here; pass one that exists with --base")
    try:
        gate = quality.run_gate(root, base)
        tests = quality.prove_tests(root, base, args.test) if args.test else {"verdict": "no test"}
    except quality.QualityError as e:
        die(str(e))
    ok = gate["ok"] and (not args.test or tests["verdict"] == "proves the change")
    send("gate", **{**gate, "worker": os.environ["OD_WORKER"], "ok": ok, "tests": tests, "at": now_iso()})
    for f in sorted(gate["findings"], key=lambda f: f["level"] != "stop"):
        print(f"{f['level'].upper()} {f['file']}:{f['line']} {f['rule']}: {f['text']}")
    print("\n".join(tests_lines(tests)))
    if os.environ.get("OD_BUG") == "1" and not landing.has_bug_proof({"tests": tests}):
        print("  This job fixes a bug, and no test fails on the old code, so it cannot land yet. Add a test that shows the bug. "
              "If no test can, say why in your report; the quality reviewer decides.")
    print(f"The gate is {'open' if ok else 'closed; fix what is named above, commit and run it again'} (commit {gate['head'][:10]}).")
    return 0 if ok else 1


def refuse_own_change(worker):
    if worker == os.environ["OD_WORKER"]:
        die("you cannot judge your own change; leave it to another worker")


def cmd_verdict(args):
    refuse_own_change(args.worker)
    if args.verdict == "changes" and not args.findings:
        die("say what has to change; add --finding once for each problem")
    if args.no_bug_test and args.verdict != "approve":
        die("--no-bug-test goes with approve; ask for the missing test with --finding")
    role, model, by = os.environ["OD_ROLE"], os.environ.get("OD_MODEL", ""), os.environ["OD_WORKER"]
    if role == "quality" and model and not model.startswith(FABLE):
        by += f" ({model_label(model)}, because Fable's weekly limit was used up)"
    send("verdict", worker=args.worker, head=full_sha(args.head), by=by, role=role, verdict=args.verdict,
         findings=args.findings, noBugTest=args.no_bug_test, at=now_iso())
    print(f"Your verdict on {args.worker} is recorded: {args.verdict}.")


def keep_shot(worker, source):
    folder = os.path.join(os.environ["OD_DIR"], "reports", "shots")
    os.makedirs(folder, exist_ok=True)
    taken = {os.path.splitext(name)[0] for name in os.listdir(folder)}
    free = next(f"{worker}-{n}" for n in itertools.count(1) if f"{worker}-{n}" not in taken)
    name = free + os.path.splitext(source)[1].lower()
    shutil.copyfile(source, os.path.join(folder, name))
    return os.path.join("reports", "shots", name)


def cmd_live(args):
    refuse_own_change(args.worker)
    if not NAME.fullmatch(args.worker):
        die(f"{args.worker} is not a worker's name; use the name of the worker whose change you used")
    shots = [os.path.realpath(os.path.expanduser(s)) for s in args.shots]
    missing = [s for s in shots if not os.path.isfile(s)]
    if missing:
        die(f"there is no screenshot at {', '.join(missing)}; check the path")
    head, what, saw = full_sha(args.head), read_text(args.what, "what you did"), read_text(args.saw, "what you saw")
    send("live", worker=args.worker, head=head, by=os.environ["OD_WORKER"], what=what, saw=saw,
         shots=[keep_shot(args.worker, s) for s in shots], at=now_iso())
    print(f"The live check of {args.worker} is recorded.")


def cmd_flag(args):
    split_place(args.where)
    send("flag", name=read_text(args.name, "the name"), where=args.where, why=read_text(args.why, "the reason"),
         fix=read_text(args.fix, "the fix"), by=os.environ["OD_WORKER"], at=now_iso())
    print("The pattern is recorded.")


def cmd_landed(args):
    if args.state == "merged" and not args.commit:
        die("merged work has a commit; add --commit with the one on the target branch")
    if args.state == "pr open" and not args.pr:
        die("an open PR has a link; add --pr with it")
    given = {"commit": args.commit and full_sha(args.commit), "pr": args.pr, "testflight": args.testflight}
    send("landed", worker=args.worker, state=args.state, **{k: v for k, v in given.items() if v}, at=now_iso())
    print(f"{args.worker} is recorded as {args.state}.")


class Parser(argparse.ArgumentParser):
    def error(self, message):
        die(f"{message}; see `{self.prog} --help`", 2)


def build_parser():
    parser = Parser(prog="overdrive", description="Runs one orchestrator and many omp workers on the owner's machines.")
    commands = parser.add_subparsers(dest="command", metavar="COMMAND", required=True)

    def command(name, fn, help):
        p = commands.add_parser(name, help=help, description=help)
        p.set_defaults(fn=fn)
        if name != "up" and name not in WORKER_COMMANDS:
            p.add_argument("--run", metavar="NAME", help="the run (default: this session's, or the only active one)")
        return p

    p = command("up", cmd_up, "start a run from this omp session")
    p.add_argument("--project", required=True, metavar="TITLE", help="the name of the work, in plain words")
    p.add_argument("--cwd", metavar="DIR", help="the project folder (default: this one)")
    p.add_argument("--base", metavar="BRANCH", help="what workers start from (default: the current commit)")
    p.add_argument("--no-repo", action="store_true", help="work without a git repository")
    p.add_argument("--tasks", metavar="FILE", help="a task list, one request per `- ` line; - reads stdin")
    p.add_argument("--landing", choices=("merge", "pr", "local"), help="how finished work leaves this run (default: by who owns the repository)")
    p.add_argument("--full-send", action="store_true", help="merge finished work without waiting for the owner")
    p = command("ask", cmd_ask, "give the orchestrator a new request")
    p.add_argument("text", help="the request in the owner's words; - reads stdin")
    p = command("tell", cmd_tell, "tell the orchestrator something that is not a new request")
    p.add_argument("text", help="the message; - reads stdin")
    p = command("decision", cmd_decision, "show one decision in full")
    p.add_argument("id", metavar="D7")
    p = command("answer", cmd_answer, "answer a decision")
    p.add_argument("id", metavar="D7")
    p.add_argument("text", help="an option's number or any text; - reads stdin")
    p.add_argument("--approve", action="store_true", help="also open the gate of this decision")
    command("status", cmd_status, "show the run in at most 30 lines")
    p = command("feed", cmd_feed, "MAIN's extension: read the news for the owner, and mark it as told")
    which = p.add_mutually_exclusive_group(required=True)
    which.add_argument("--unread", action="store_true", help="print what the owner was not told yet, as JSON")
    which.add_argument("--seen", type=int, metavar="SEQ", help="everything up to this event was told")
    command("check", cmd_check, "check every machine before the night")
    p = command("sleep", cmd_sleep, "let overdrive decide what has no gate while the owner sleeps")
    p.add_argument("--until", metavar="07:00", help="when decisions wait for the owner again (default: until `awake`)")
    command("awake", cmd_awake, "end sleep mode and catch up on the night")
    p = command("catchup", cmd_catchup, "show what waits for the owner and what happened, short")
    p.add_argument("--since", default="last", metavar="WHEN", help="sleep, last (the last catch-up), a span such as 8h, or a date")
    p.add_argument("--all", action="store_true", help="every run that did something since then")
    command("full-send", cmd_full_send, "from now on, merge finished work without waiting for the owner")
    command("report", cmd_report, "show what was done, decided, brought back, cleaned and spent")
    command("pause", cmd_pause, "pause all workers")
    command("go", cmd_go, "let a paused run go on")
    p = command("allow", cmd_allow, "open a gate, such as push")
    p.add_argument("gate", choices=list(GATES))
    p = command("deny", cmd_deny, "close a gate again")
    p.add_argument("gate", choices=list(GATES))
    command("down", cmd_down, "end the run, wait for the cleanup and show what was kept")
    command("board", cmd_board, "show the board of all runs")

    p = command("start", cmd_start, "queue a new worker")
    p.add_argument("name", help="small letters, digits and dashes")
    p.add_argument("--title", required=True, help="the job in plain words")
    p.add_argument("--model", required=True, metavar="ALIAS", help=", ".join(MODELS))
    p.add_argument("--brief", required=True, metavar="FILE", help="what to do; - reads stdin")
    p.add_argument("--role", choices=START_ROLES, default="worker")
    p.add_argument("--needs", default="", metavar="A,B", help="what its machine must offer, such as ios,browser")
    p.add_argument("--heavy", action="store_true", help="builds or other big loads: one per machine")
    p.add_argument("--host", metavar="KEY", help="only on this machine")
    p.add_argument("--for", dest="requests", default="", metavar="R1,R2", help="the requests it works on")
    p.add_argument("--base", metavar="REF", help="start from this branch (a reviewer: the reviewed one)")
    p.add_argument("--no-repo", action="store_true", help="give it an empty folder in place of a worktree")
    p.add_argument("--docs", action="store_true", help="the job may add .md files")
    p.add_argument("--bug", action="store_true", help="the job fixes a bug: it lands only with a test that fails on the old code")
    p = command("say", cmd_say, "send a worker a message")
    p.add_argument("name")
    p.add_argument("text", help="the message; - reads stdin")
    p = command("stop", cmd_stop, "stop a worker and clean up after it")
    p.add_argument("name")
    p = command("done", cmd_done, "close a request as finished")
    p.add_argument("id", metavar="R3")
    p.add_argument("--proof", required=True, help="how you know that it works; - reads stdin")
    p.add_argument("--no-code", action="store_true", help="the request changed no code, so nothing had to land")
    p = command("land", cmd_land, "merge a worker's branch, once its gate, review and live check are in")
    p.add_argument("name", help="the worker whose branch is ready")
    p = command("drop", cmd_drop, "close a request that will not be done")
    p.add_argument("id", metavar="R3")
    p.add_argument("--why", required=True, help="the reason; - reads stdin")
    p = command("abandon", cmd_abandon, "give up the change of an ended worker, so that its requests can close without it")
    p.add_argument("name", help="the worker whose change nobody will land")
    p.add_argument("--why", required=True, help="the reason; - reads stdin")
    p = command("decide", cmd_decide, "put a decision to the owner or the advisers")
    p.add_argument("--question", required=True)
    p.add_argument("--option", dest="options", action="append", required=True, help="repeat for each option")
    p.add_argument("--pick", type=int, required=True, metavar="N", help="the option you suggest")
    p.add_argument("--why", required=True, help="why you suggest it")
    p.add_argument("--easiest", type=int, required=True, metavar="N", help="the option that is easiest to undo")
    p.add_argument("--gate", choices=list(GATES), help="only the owner may decide this")
    p.add_argument("--advise", action="store_true", help="ask the advisers first")
    p = command("news", cmd_news, "tell the owner something worth an interruption")
    p.add_argument("text", help="the news; - reads stdin")
    command("hosts", cmd_hosts, "show the machines, their load and what they offer")
    p = command("readreport", cmd_readreport, "print a worker's report")
    p.add_argument("name")

    p = command("lock", cmd_lock, "workers: wait for something only one may use at a time")
    p.add_argument("name")
    p.add_argument("--wait", type=int, default=240, metavar="SECONDS")
    p = command("unlock", cmd_unlock, "workers: release a lock")
    p.add_argument("name")
    p = command("own", cmd_own, "workers: register something to remove when this worker ends")
    p.add_argument("kind", choices=OWN_KINDS)
    p.add_argument("ref", help="a PID, UDID, path or emulator-5554")
    p = command("gate", cmd_gate, "workers: check the change for things that must not get into the codebase")
    p.add_argument("--base", metavar="REF", help="what the change is compared with (default: where the branch started)")
    p.add_argument("--test", metavar="CMD", help="the tests of the change; proves that they notice it")
    p = command("keep", cmd_keep, "workers: ask to keep a comment or suppression the gate stops")
    p.add_argument("place", metavar="FILE:LINE")
    p.add_argument("--why", required=True)
    p = command("verdict", cmd_verdict, "reviewers: approve a worker's change or ask for changes")
    p.add_argument("worker", help="the worker whose change you reviewed")
    p.add_argument("verdict", choices=("approve", "changes"))
    p.add_argument("--head", required=True, metavar="SHA", help="the commit you reviewed")
    p.add_argument("--finding", dest="findings", action="append", default=[], metavar="TEXT", help="repeat for each problem")
    p.add_argument("--no-bug-test", metavar="WHY", help="with approve: why no automated test can show the bug that was fixed")
    p = command("live", cmd_live, "workers: record that you used the running product with another worker's change")
    p.add_argument("worker", help="the worker whose change you used")
    p.add_argument("--head", required=True, metavar="SHA", help="the commit you used")
    p.add_argument("--what", required=True, help="what you did")
    p.add_argument("--saw", required=True, help="what happened")
    p.add_argument("--shot", dest="shots", action="append", default=[], metavar="FILE", help="repeat for each screenshot")
    p = command("flag", cmd_flag, "record a bad pattern in the codebase that others would copy")
    p.add_argument("name", help="a short name for it")
    p.add_argument("--where", required=True, metavar="FILE:LINE")
    p.add_argument("--why", required=True, help="what is bad about it")
    p.add_argument("--fix", required=True, help="what to do in its place")
    p = command("landed", cmd_landed, "landers: record where a worker's change is now")
    p.add_argument("worker", help="the worker whose change you landed")
    p.add_argument("--state", required=True, choices=LANDED_STATES)
    p.add_argument("--commit", metavar="SHA", help="the commit on the target branch")
    p.add_argument("--pr", metavar="URL")
    p.add_argument("--testflight", metavar="TEXT", help="the build that went to the testers")
    return parser


def refuse_role(command):
    role = os.environ.get("OD_ROLE")
    is_worker = role in WORKER_ROLES
    if is_worker and command not in WORKER_COMMANDS:
        die("a worker may only use lock, unlock, own, gate, keep, live and flag; put everything else in your report")
    if is_worker and role not in ROLES_FOR.get(command, WORKER_ROLES):
        die(f"{command} is only for the roles {' and '.join(ROLES_FOR[command])}; put your view in your report")
    if role == ORCHESTRATOR and command not in ORCHESTRATOR_COMMANDS:
        die(f"the orchestrator may not use {command}; it may use {', '.join(ORCHESTRATOR_COMMANDS)}")
    if not role and command in WORKER_COMMANDS:
        die(f"{command} is only for workers; run it inside a worker's session")


def run_command(args):
    if args.command in ("up", "board") or args.command in WORKER_COMMANDS:
        return args.fn(args)
    run_id = newest_run() if args.command == "catchup" and not args.run else find_run(args.run)
    store = open_store(run_id)
    run = store.get("run", "run")
    if not run:
        die(f"the run {run_id} never started; start a new one with `overdrive up`")
    checks_the_daemon_itself = args.command in ("feed", "down")
    if run["state"] != "done" and not checks_the_daemon_itself and not ensure_daemon(run_id):
        print(f"overdrive: {daemon_problem(run_id)}", file=sys.stderr)
    return args.fn(args, store, run)


def silence_output_nobody_reads():
    os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())


def main():
    argv = sys.argv[1:]
    parser = build_parser()
    if argv and not argv[0].startswith("-"):
        refuse_role(argv[0])
    args = parser.parse_args(argv)
    try:
        return run_command(args)
    except KeyboardInterrupt:
        return 130
    except BrokenPipeError:
        silence_output_nobody_reads()
        return 1


if __name__ == "__main__":
    sys.exit(main())
