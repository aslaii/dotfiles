import contextlib, datetime, fcntl, glob, io, json, os, queue, re, shlex, shutil, signal, subprocess, sys, tarfile, tempfile
import threading, time, traceback, urllib.error, urllib.request, uuid
from functools import partial

import advise, place
from common import (CLAUDE_HOLD, CLAUDE_REFUSE, FABLE, LIVE, ORCHESTRATOR, SKILL, die, is_claude, load_hosts, model_label,
                    open_store, run_dir, span, tern_path)
from landing import is_part_of, target_ref, tests_words

TICK_S = 0.5
RETRY_S, TRIES = 10, 3
RECONNECT_FIRST_S, RECONNECT_LAST_S = 5, 60
SILENT_S = 60
OFFLINE_S = 600
LOST_LAUNCH_GRACE_S = 75
START_LIMIT_S = 120
GOOD_RUN_S = 600
REVIVALS_IN_A_ROW = 2
ORCHESTRATOR_REVIVALS_PER_HOUR = 5
QUIET_S = 900
CHECK_IN_S = 1800
UNREAD_WAKE_S, UNREAD_ALERT_S = 60, 300
NEWS_WAIT_S = 2
ORCHESTRATOR_ERROR_WAIT_S = 300
STOP_GRACE_S = 20
LANDING_TRIES, LANDING_RETRY_S = 5, 60
FETCH_TARGET_LIMIT_S = 60
STALE_READING_S = 900
USAGE_POLL_S, USAGE_POLL_BUSY_S, USAGE_BUSY = 300, 60, 0.70
HISTORY = 60
MINUTES_OF_CPU_KEPT = 24 * 60

TAKES_MESSAGES = ("running", "idle", "blocked", "held")
OVER = ("done", "failed")
OMP = os.path.expanduser("~/.local/bin/omp")
GH = shutil.which("gh") or "/opt/homebrew/bin/gh"
PULL_REQUEST_FOR_GH = re.compile(r"https://[^/\s]+/[^/\s]+/[^/\s]+/pull/\d+")
SSH = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "-o", "ServerAliveInterval=10", "-o", "ServerAliveCountMax=3"]
REMOTE_HOME = ".omp/overdrive"
CODE_PARTS = ("bin", "lib", "ext", "overlay.yml", "overlay-orchestrator.yml", "hosts.json")
PSTACK_PARTS = ("principle-*", "no-comments", "no-prose", "correct", "blast-radius", "typescript-best-practices")
COLLECTED_FIELDS = ("head", "commits", "dirty")
ROLES_THAT_JUDGE_OR_LAND = ("lander", "reviewer", "quality")
THE_DAEMON_SETS_THESE = ("t", "kind", "at", "by", "role")


CRASH_NOTE = ("[overdrive] This session crashed and was brought back. Check what your last step actually did before you "
              "repeat it, then go on. If your work was already finished, end your turn.")


SHOW_NOTIFICATION = ("on run argv", "display notification (item 1 of argv) with title (item 2 of argv)", "end run")


class NodeRefused(Exception):
    pass


class NodeGone(Exception):
    pass


def run_command(command, timeout=60, **options):
    if "input" not in options:
        options["stdin"] = subprocess.DEVNULL
    options.setdefault("stdout", subprocess.PIPE)
    done = subprocess.run(command, stderr=subprocess.PIPE, timeout=timeout, **options)
    if done.returncode != 0:
        raise RuntimeError(done.stderr.decode("utf-8", "replace").strip()[-300:] or f"{command[0]} ended with {done.returncode}")
    return (done.stdout or b"").decode("utf-8", "replace").strip()


def wake_pane(pane):
    run_command([tern_path(), "keep-awake", str(pane), "on"], timeout=15)
    run_command([tern_path(), "wake", str(pane)], timeout=15)


def notify_owner(title, text):
    script = [part for line in SHOW_NOTIFICATION for part in ("-e", line)]
    run_command(["/usr/bin/osascript", *script, text, title], timeout=15)


def git(repo, *args, timeout=900):
    env = {**os.environ, "GIT_SSH_COMMAND": " ".join(SSH), "GIT_TERMINAL_PROMPT": "0"}
    return run_command(["git", "-C", repo, *args], timeout=timeout, env=env)


def own_repo_url(ssh, path, run):
    if not path.startswith("/") or not path.endswith(f"/runs/{run}/repo.git"):
        raise ValueError(f"{path} is not this run's own repo.git, so git stays away from it")
    return f"ssh://{ssh}{path}"


def push_base(repo, url, sha):
    git(repo, "push", "--no-verify", url, f"+{sha}:refs/heads/od-base")


def fetch_branch(repo, url, branch):
    git(repo, "fetch", "--no-tags", "--no-write-fetch-head", url, f"+refs/heads/{branch}:refs/heads/{branch}")


def fetch_target(repo, remote, target):
    ref = f"refs/heads/{target}"
    if remote:
        ref = f"refs/remotes/{remote}/{target}"
        git(repo, "fetch", "--no-tags", "--no-write-fetch-head", remote, f"+refs/heads/{target}:{ref}", timeout=FETCH_TARGET_LIMIT_S)
    return git(repo, "rev-parse", "--verify", f"{ref}^{{commit}}")


def check_landing(repo, claim):
    item, target = claim["item"], claim["target"]
    if item["state"] == "pr open":
        return check_pull_request(item.get("pr") or "")
    if item["state"] != "merged":
        return {}
    newest = fetch_target(repo, claim["remote"], target)
    if not is_part_of(repo, item.get("commit"), newest):
        return {"state": "failed", "note": f"the commit is not on {target}"}
    if is_part_of(repo, item["commit"], claim["workBeganAt"]):
        return {"state": "failed", "note": "the commit is older than this work"}
    return {"base": newest}


def check_pull_request(url):
    not_checked = {"note": "not checked"}
    if not PULL_REQUEST_FOR_GH.fullmatch(url):
        return not_checked
    try:
        state = json.loads(run_command([GH, "pr", "view", url, "--json", "state"], timeout=30))["state"]
    except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired) as e:
        does_not_exist = "Could not resolve to a PullRequest" in str(e)
        return {"state": "failed", "note": "the pull request does not exist"} if does_not_exist else not_checked
    return {"state": "failed", "note": "the pull request is closed"} if state == "CLOSED" else {}


def sweep_branches(repo, run, workers, landed):
    removed, kept = [], []
    worker_of = {w["branch"]: w for w in workers.values() if w.get("branch")}
    refs = git(repo, "for-each-ref", "--format=%(objectname)%09%(worktreepath)%09%(refname)", f"refs/heads/od/{run['run']}")
    for line in refs.splitlines():
        sha, worktree, ref = line.split("\t")
        branch = ref[len("refs/heads/"):]
        worker = worker_of.get(branch, {})
        landing = landed.get(worker.get("lands") or worker.get("name"))
        why_kept = f"it is checked out in {worktree}" if worktree else None
        if not why_kept and not holds_nothing_new(repo, run, worker, landing, sha):
            why_kept = why_work_stays(worker, landing)
        why_kept = why_kept or remove_branch(repo, branch, sha)
        if why_kept:
            kept.append(f"branch {branch}: {why_kept}")
        else:
            removed.append(f"branch {branch}")
    return {"removed": removed, "kept": kept}


def holds_nothing_new(repo, run, worker, landing, sha):
    target = target_ref(run.get("landing") or {})
    if any(is_part_of(repo, sha, ref) for ref in (target, run.get("startBase"))):
        return True
    if worker.get("role") in ROLES_THAT_JUDGE_OR_LAND and is_part_of(repo, sha, worker.get("baseSha")):
        return True
    is_merged = bool(landing) and landing["state"] == "merged"
    return is_merged and all_patches_are_on(repo, target, sha)


def all_patches_are_on(repo, target, sha):
    commits = int(git(repo, "rev-list", "--count", f"{target}..{sha}"))
    patches = git(repo, "cherry", target, sha).splitlines()
    has_merge_commits = len(patches) != commits
    return not has_merge_commits and all(line.startswith("-") for line in patches)


def why_work_stays(worker, landed):
    if worker.get("abandoned"):
        return f"{called(worker)} was given up: {worker['abandoned']}"
    if not worker or not landed or landed["state"] == "failed":
        return "its work did not land"
    if landed["state"] == "merged":
        return f"{called(worker)} {landed_line(landed)}, but not with exactly these commits"
    return f"{called(worker)} {landed_line(landed)}"


def remove_branch(repo, branch, sha):
    try:
        git(repo, "update-ref", "-d", f"refs/heads/{branch}", sha)
    except RuntimeError as e:
        return f"it could not be removed: {e}"
    with contextlib.suppress(RuntimeError):
        git(repo, "config", "--local", "--remove-section", f"branch.{branch}")
    return None


def on_a_branch(repo, sha):
    try:
        return bool(git(repo, "for-each-ref", "--count=1", "--contains", sha, "refs/heads"))
    except RuntimeError:
        return False


def sync_code(ssh):
    def without_caches(entry):
        return None if "__pycache__" in entry.name else entry
    pstack = os.path.join(os.path.dirname(SKILL), "pstack")
    parts = {part: os.path.join(SKILL, part) for part in CODE_PARTS}
    parts.update((f"pstack/{os.path.basename(folder)}", folder)
                 for pattern in PSTACK_PARTS for folder in glob.glob(os.path.join(pstack, pattern)))
    packed = io.BytesIO()
    with tarfile.open(fileobj=packed, mode="w:gz") as tar:
        for name_there, path in parts.items():
            tar.add(path, name_there, filter=without_caches)
    code = f"{REMOTE_HOME}/code"
    run_command([*SSH, ssh, f"mkdir -p {code} && tar -xzf - -C {code}"], timeout=180, input=packed.getvalue())


def unpack_from(ssh, pack, folder, timeout):
    with tempfile.NamedTemporaryFile(suffix=".tgz") as packed:
        run_command([*SSH, ssh, pack], timeout=timeout, stdout=packed)
        if os.path.getsize(packed.name):
            run_command(["tar", "-xzf", packed.name, "-C", folder], timeout=600)


def copy_records_home(ssh, run):
    folder = shlex.quote(f"{REMOTE_HOME}/runs/{run}")
    pack = f"[ -d {folder} ] || exit 0; cd {folder} && mkdir -p sessions reports && tar -czf - sessions reports"
    unpack_from(ssh, pack, run_dir(run), timeout=1800)


def copy_shots_home(ssh, run, shots, folder):
    os.makedirs(folder, exist_ok=True)
    there = shlex.quote(f"{REMOTE_HOME}/runs/{run}")
    wanted = " ".join(map(shlex.quote, shots))
    list_existing = f"for f in {wanted}; do if [ -f \"$f\" ]; then printf '%s\\n' \"$f\"; fi; done"
    unpack_from(ssh, f"cd {there} || exit 1; {list_existing} | tar -czf - -T -", folder, timeout=120)


def fetch_usage():
    usage = json.loads(run_command([OMP, "usage", "--json"], timeout=60))
    if not any(report["provider"] == "anthropic" for report in usage["reports"]):
        with contextlib.suppress(OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
            usage["reports"].append(claude_report(claude_reply_headers(run_command([OMP, "token", "anthropic"], timeout=30))))
    with contextlib.suppress(OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
        usage["reports"].append(gemini_report(run_command(["agy", "--no-server", "-p", "/usage"], timeout=30)))
    return usage


def claude_reply_headers(token):
    """A long-lived Claude token may not ask for its limits, but every reply carries them, so this asks for one word."""
    question = {"model": "claude-haiku-4-5", "max_tokens": 1, "messages": [{"role": "user", "content": "hi"}]}
    request = urllib.request.Request("https://api.anthropic.com/v1/messages", json.dumps(question).encode(), {
        "Authorization": f"Bearer {token}", "anthropic-version": "2023-06-01", "anthropic-beta": "oauth-2025-04-20",
        "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=30) as reply:
            return reply.headers
    except urllib.error.HTTPError as refused:  # a used-up limit refuses the question, and still says so in the headers
        return refused.headers


def claude_report(headers):
    limits = []
    for id, label, hours in (("5h", "Claude 5 Hour", 5), ("7d", "Claude 7 Day", 7 * 24)):
        used, resets_at = (headers.get(f"anthropic-ratelimit-unified-{id}-{what}") for what in ("utilization", "reset"))
        if used is not None:
            limits.append({"id": f"anthropic:{id}", "label": label, "amount": {"usedFraction": float(used)},
                           "window": {"resetsAt": int(resets_at) * 1000 if resets_at else None, "durationMs": hours * 3600 * 1000}})
    return {"provider": "anthropic", "limits": limits}


def gemini_report(table):
    windows = {"Weekly Limit Remaining": ("gemini-week", 7 * 24), "Five Hour Limit Remaining": ("gemini-5h", 5)}
    limits = []
    for group, label, left, resets_at in (line.split("\t") for line in table.splitlines() if line.count("\t") == 3):
        if group == "Gemini Models" and label in windows:
            id, hours = windows[label]
            resets_ms = seconds(resets_at.replace("Z", "+00:00")) * 1000 if resets_at else None
            limits.append({"id": id, "label": label, "amount": {"remainingFraction": float(left.rstrip("%")) / 100},
                           "window": {"resetsAt": resets_ms, "durationMs": hours * 3600 * 1000}})
    return {"provider": "antigravity-cli", "limits": limits}


def write_text(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(path + ".tmp", path)


def seconds(iso):
    return datetime.datetime.fromisoformat(iso).timestamp()


def is_claude_window(item):
    return item["provider"] == "anthropic" and "fable" not in item["id"] and any(w in item["id"] for w in ("5h", "7d"))


def read_usage(raw, previous, now):
    items, claude_read_at = {}, None
    for report in raw["reports"]:
        provider = report.get("provider")
        for limit in report.get("limits") or []:
            amount, window = limit.get("amount") or {}, limit.get("window") or {}
            used = amount.get("usedFraction")
            if used is None and amount.get("remainingFraction") is not None:
                used = 1 - amount["remainingFraction"]
            if used is None:
                continue
            item = {"provider": provider, "id": limit["id"], "label": limit.get("label") or limit["id"], "used": used,
                    "resetsAt": window.get("resetsAt"), "spanMs": window.get("durationMs")}
            known = items.get((provider, item["id"]))
            account_with_more_room = known is None or used < known["used"]
            if account_with_more_room:
                items[provider, item["id"]] = item
        if provider == "anthropic" and report.get("fetchedAt"):
            claude_read_at = max(claude_read_at or 0, report["fetchedAt"] / 1000)
    items, read_at = list(items.values()), claude_read_at or now
    if previous and not any(is_claude_window(i) for i in items):
        items += [i for i in previous["items"] if i["provider"] == "anthropic"]
        read_at = seconds(previous["at"])
    return {"at": datetime.datetime.fromtimestamp(read_at).astimezone().isoformat(timespec="seconds"), "items": items}


def claude_use(limits, now):
    if not limits or now - seconds(limits["at"]) > STALE_READING_S:
        return None, None

    def used_now(item):
        has_reset = item["resetsAt"] and item["resetsAt"] <= now * 1000
        return 0 if has_reset else item["used"]
    windows = [i for i in limits["items"] if is_claude_window(i)]
    if not windows:
        return None, None
    fullest = max(windows, key=used_now)
    return used_now(fullest), fullest


def next_hold(hold, limits, now):
    used, limit = claude_use(limits, now)
    if used is not None and used >= CLAUDE_HOLD:
        return {"limit": limit["label"], "until": limit["resetsAt"]}
    waits_for_reset = hold and hold["until"] and now * 1000 < hold["until"]
    if waits_for_reset and (used is None or used >= CLAUDE_REFUSE):
        return hold
    return None


def sum_requests(items):
    totals = {}
    for item in items:
        usage, model = item.get("usage") or {}, item["model"].split("/", 1)[-1]
        total = totals.setdefault(model, dict.fromkeys(
            ("requests", "output", "cost", "cached", "input", "genTokens", "genMs", "ttftMs", "ttftN", "errors"), 0))
        output, ms, ttft = usage.get("output") or 0, item.get("ms") or 0, item.get("ttft") or 0
        total["requests"] += 1
        total["errors"] += bool(item.get("error"))
        total["output"] += output
        total["cost"] += usage.get("cost") or 0
        total["cached"] += usage.get("cacheRead") or 0
        total["input"] += (usage.get("input") or 0) + (usage.get("cacheWrite") or 0)
        if ttft and not item.get("error"):
            total["ttftMs"] += ttft
            total["ttftN"] += 1
            if ms > ttft:
                total["genTokens"] += output
                total["genMs"] += ms - ttft
    return totals


def add_totals(model, totals, doc):
    doc = doc or {"model": model}
    return {**doc, **{k: doc.get(k, 0) + v for k, v in totals.items()}}


def take_lock(name, worker, at, lock):
    lock = lock or {"name": name, "holder": None, "since": at, "queue": []}
    if not lock["holder"]:
        return {**lock, "holder": worker, "since": at}
    if worker == lock["holder"] or worker in lock["queue"]:
        return None
    return {**lock, "queue": lock["queue"] + [worker]}


def free_lock(worker, at, lock, warning=None):
    if not lock:
        return None
    waiting = [w for w in lock["queue"] if w != worker]
    if lock["holder"] != worker:
        return {**lock, "queue": waiting}
    return {**lock, "holder": waiting[0] if waiting else None, "since": at, "queue": waiting[1:],
            "warning": warning or lock.get("warning")}


def called(worker):
    return worker.get("title") or worker["name"]


def called_with_name(worker):
    return f"{called(worker)} ({worker['name']})"


def judge_name(worker):
    if worker["model"].startswith(FABLE):
        return worker["name"]
    return f"{worker['name']} ({model_label(worker['model'])}, because Fable's weekly limit was used up)"


def gate_line(gate):
    at, tests = gate["head"][:9], tests_words(gate)
    if gate["ok"]:
        return f"passed the quality gate at {at}, {tests}"
    stops = sum(f.get("level") == "stop" for f in gate.get("findings") or [])
    return f"did not pass the quality gate at {at}: {stops} findings to fix, {tests}"


def verdict_line(verdict):
    if verdict["verdict"] == "approve":
        exception = f", without a test that shows the bug: {verdict['noBugTest']}" if verdict.get("noBugTest") else ""
        return f"was approved at {verdict['head'][:9]} by {verdict['by']}{exception}"
    findings = "; ".join(verdict.get("findings") or []) or "no findings given"
    return f"needs changes at {verdict['head'][:9]}, says {verdict['by']}: {findings}"


def live_line(live):
    return f"was used live at {live['head'][:9]} by {live['by']}: {live['what']}. Seen: {live['saw']}"


def landed_line(landed):
    note = landed.get("note")
    if landed["state"] == "merged":
        return f"is merged into {landed['target']}" + (" and on TestFlight" if landed.get("testflight") else "")
    if landed["state"] == "pr open":
        return f"has an open pull request: {landed.get('pr')}" + (f" ({note})" if note else "")
    if landed["state"] == "on branch":
        return "is finished on its own branch"
    return f"does not count as landed: {note}" if note else "could not be landed"


def in_thread(work):
    threading.Thread(target=work, daemon=True).start()


def collected_fields(saved):
    came_home = bool(saved.get("head") and saved.get("collected"))
    return {k: saved[k] for k in COLLECTED_FIELDS} if came_home else {}


def commits_note(branch, saved):
    if not saved["commits"]:
        return ""
    if saved["collected"]:
        return f" {saved['commits']} commits on {branch}."
    return (f" {saved['commits']} commits are not on its branch {branch}, so nobody can use them yet. Ask it to put them there "
            f"(`git log --oneline {branch}..HEAD` shows what is missing) and to end its turn again.")


class Node:
    def __init__(self, key, command, push, log=None):
        self.key, self.command, self.push, self.log = key, command, push, log
        self.ready = self.closed = False
        self.process, self.waiting, self.last_id = None, {}, 0
        self.state_lock, self.write_lock = threading.Lock(), threading.Lock()

    def start(self):
        self.process = subprocess.Popen(self.command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.log,
                                        encoding="utf-8", errors="replace", bufsize=1, start_new_session=True)
        if self.closed:
            self.end_process()
            raise NodeGone("the connection was closed")
        in_thread(self.read)

    def read(self):
        for line in self.process.stdout:
            try:
                message = json.loads(line)
            except ValueError:
                continue
            if "re" not in message:
                self.push(self, message)
                continue
            with self.state_lock:
                reply = self.waiting.pop(message["re"], None)
            if reply:
                reply.put(message)
        self.close()
        self.push(self, {"ev": "gone"})

    def request(self, op, timeout=60, id=None, **fields):
        reply = queue.Queue()
        with self.state_lock:
            if self.closed:
                raise NodeGone(f"{op}: not connected")
            self.last_id += 1
            id = id or self.last_id
            self.waiting[id] = reply
        try:
            with self.write_lock:
                self.process.stdin.write(json.dumps({"id": id, "op": op, **fields}) + "\n")
                self.process.stdin.flush()
            message = reply.get(timeout=timeout)
        except (OSError, ValueError, queue.Empty) as e:
            raise NodeGone(f"{op}: no answer ({type(e).__name__})")
        finally:
            with self.state_lock:
                self.waiting.pop(id, None)
        if message is None:
            raise NodeGone(f"{op}: the connection ended")
        if not message.get("ok"):
            raise NodeRefused(message.get("error") or f"{op} failed")
        return message

    def close(self):
        with self.state_lock:
            if self.closed:
                return
            self.ready, self.closed = False, True
            unanswered = list(self.waiting.values())
        for reply in unanswered:
            reply.put(None)
        if self.process:
            in_thread(self.end_process)

    def end_process(self):
        if self.write_lock.acquire(timeout=1):
            with contextlib.suppress(OSError):
                self.process.stdin.close()
            self.write_lock.release()
        try:
            self.process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()


class Daemon:
    def __init__(self, run, store, config, make_node=None, spawn=in_thread, clock=time.time):
        self.store, self.config, self.spawn, self.clock = store, config, spawn, clock
        self.folder = run_dir(run)
        self.make_node = make_node or self.node_process
        self.queue = queue.Queue()
        self.nodes, self.heard, self.backoff, self.synced = {}, {}, {}, set()
        self.busy, self.later, self.tries = set(), {}, {}
        self.git_locks = {key: threading.Lock() for key in config}
        self.sent_ctl, self.finished_hosts, self.removed = {}, set(), []
        self.branches_are_swept, self.cpu_this_minute = False, {}
        self.caffeinate, self.last_logged, self.quit = None, None, False
        self.check_ins_from, self.alerted_seq, self.stall_told_at, self.stall_reported = 0, 0, None, False
        self.log_file = open(os.path.join(self.folder, "daemon.log"), "a", encoding="utf-8")
        for key, conf in config.items():
            before = store.get("host", key) or {}
            store.update("host", key, key=key, name=conf["name"], online=False, history=before.get("history") or [],
                         workers=before.get("workers") or 0, offlineSince=before.get("offlineSince") or self.now())
        self.refresh()

    def now(self):
        return datetime.datetime.fromtimestamp(self.clock()).astimezone().isoformat(timespec="seconds")

    def since(self, iso):
        return self.clock() - seconds(iso)

    def log(self, text):
        if text != self.last_logged:
            self.last_logged = text
            self.log_file.write(f"{self.now()} {text}\n")
            self.log_file.flush()

    @contextlib.contextmanager
    def guard(self, what):
        try:
            yield
        except Exception:
            self.log(f"{what}: {traceback.format_exc()}")

    def refresh(self):
        self.run = self.store.get("run", "run")
        self.workers = self.store.all("worker")
        self.hosts = self.store.all("host")

    def update(self, worker, **fields):
        worker.update(self.store.update("worker", worker["name"], **fields))

    def update_run(self, **fields):
        self.run = self.store.update("run", "run", **fields)

    def job(self, key, work, done, lane=None):
        lane = lane or key
        if lane in self.busy or self.later.get(key, 0) > self.clock():
            return False
        self.busy.add(lane)

        def run():
            result = error = None
            try:
                result = work()
            except Exception as e:
                error = e
            self.queue.put(partial(self.finish_job, key, lane, done, result, error))
        self.spawn(run)
        return True

    def finish_job(self, key, lane, done, result, error):
        self.busy.discard(lane)
        if error:
            self.log(f"{key}: {type(error).__name__}: {error}")
            self.later[key] = self.clock() + RETRY_S
        done(result, error)

    def count_try(self, key):
        self.tries[key] = self.tries.get(key, 0) + 1
        return self.tries[key]

    def loop(self):
        while not self.quit:
            self.drain(TICK_S)
            if not self.quit:
                self.tick()

    def drain(self, wait_s=0):
        end = time.monotonic() + wait_s
        while True:
            try:
                handle = self.queue.get(timeout=max(0, end - time.monotonic())) if wait_s else self.queue.get_nowait()
            except queue.Empty:
                return
            with self.guard("message"):
                handle()

    def tick(self):
        with self.guard("read state"):
            self.refresh()
        for step in (self.connect_hosts, self.watch_offline, self.watch_limits, self.wake_up, self.take_stops, self.move_workers,
                     self.store_live_checks, self.follow_landings, self.settle_decisions, self.watch_stall, self.check_in, self.watch_main, self.send_news, self.deliver,
                     self.publish_ctl, self.keep_awake, self.shut_down):
            with self.guard(step.__name__):
                step()

    def close(self):
        for node in list(self.nodes.values()):
            node.close()
        if self.caffeinate:
            self.caffeinate.terminate()

    def tell(self, text, worker=None, after_s=0):
        self.store.add("news", "", {"text": text, "worker": worker, "at": self.clock() + after_s})

    def node_process(self, key, conf):
        name = os.path.basename(self.folder)
        command = [sys.executable, os.path.join(SKILL, "lib", "node.py"), name]
        if conf["ssh"]:
            command = [*SSH, conf["ssh"], f"python3 {REMOTE_HOME}/code/lib/node.py {shlex.quote(name)}"]
        return Node(key, command, self.receive, self.log_file)

    def receive(self, node, message):
        self.queue.put(partial(self.on_push, node, message))

    def ready_node(self, key):
        node = self.nodes.get(key)
        return node if node and node.ready else None

    def connect_hosts(self):
        for key, conf in self.config.items():
            job, node = f"node:{key}", self.nodes.get(key)
            if node:
                if node.ready and self.clock() - self.heard[key] > SILENT_S:
                    self.lost(node, "it stopped answering")
                continue
            if job in self.busy or self.later.get(job, 0) > self.clock() or key in self.finished_hosts:
                continue
            here = [w for w in self.workers.values() if w.get("host") == key]
            hello = {"offsets": {w["name"]: w.get("inboxOffset", 0) for w in here},
                     "workers": {w["name"]: self.known_process(w) for w in here if w["state"] in LIVE}}
            self.nodes[key] = node = self.make_node(key, conf)
            self.job(job, partial(self.greet, node, conf, hello), partial(self.connected, node))

    @staticmethod
    def known_process(worker):
        if worker.get("pid") and worker.get("pidStart"):
            return {"pid": worker["pid"], "start": worker["pidStart"]}
        return None

    def greet(self, node, conf, hello):
        if conf["ssh"] and node.key not in self.synced:
            sync_code(conf["ssh"])
            self.synced.add(node.key)
        node.start()
        return node.request("hello", timeout=30, **hello)

    def connected(self, node, _hello, error):
        key = node.key
        if self.nodes.get(key) is not node:
            return
        if error:
            self.lost(node, str(error))
            return
        node.ready, self.heard[key] = True, self.clock()
        self.backoff.pop(key, None)
        self.sent_ctl.pop(key, None)
        was_told = (self.store.get("host", key) or {}).get("offlineTold")
        self.store.update("host", key, online=True, offlineSince=None, offlineTold=False, error=None)
        if was_told:
            text = f"{self.config[key]['name']} is back"
            self.store.event("host_online", key, text)
            self.tell(text + ".")
        for w in self.store.all("worker").values():
            launch_may_be_under_way = w.get("host") == key and w["state"] in ("starting", "reviving") and not w.get("pid")
            if launch_may_be_under_way:
                job = f"launch:{w['name']}"
                self.later[job] = max(self.later.get(job, 0), self.clock() + LOST_LAUNCH_GRACE_S)
                self.store.update("worker", w["name"], refusedSince=None)

    def lost(self, node, why):
        key = node.key
        if self.nodes.get(key) is not node:
            return
        del self.nodes[key]
        node.close()
        wait = self.backoff.get(key, RECONNECT_FIRST_S)
        self.backoff[key] = min(wait * 2, RECONNECT_LAST_S)
        self.later[f"node:{key}"] = self.clock() + wait
        host = self.store.get("host", key)
        self.store.update("host", key, online=False, error=why, offlineSince=host.get("offlineSince") or self.now())

    def unreachable(self, key):
        host = self.hosts[key]
        this_daemon_tried = key in self.backoff
        return this_daemon_tried and not host["online"] and self.since(host["offlineSince"]) >= OFFLINE_S

    def is_lost(self, key):
        host = self.hosts[key]
        return not host["online"] and self.since(host["offlineSince"]) >= SILENT_S

    def watch_offline(self):
        for key, host in self.hosts.items():
            if key not in self.config or host.get("offlineTold") or not self.unreachable(key):
                continue
            self.store.update("host", key, offlineTold=True)
            text = f"{host['name']} has not been reachable for {span(self.since(host['offlineSince']))}"
            self.store.event("host_offline", key, text, feed=True)
            stuck = [called_with_name(w) for w in self.workers.values() if w.get("host") == key and w["state"] in LIVE]
            self.tell(f"{text}. Workers on it: {', '.join(stuck) or 'none'}.")

    def on_push(self, node, message):
        if self.nodes.get(node.key) is not node:
            return
        self.heard[node.key] = self.clock()
        if message["ev"] == "gone":
            self.lost(node, "the connection ended")
        elif message["ev"] == "host":
            self.push_host(node.key, message)
        elif message["ev"] == "owned":
            self.push_owned(node.key, message)
        else:
            worker = self.store.get("worker", message["worker"])
            handle = getattr(self, f"push_{message['ev']}", None)
            if handle and worker and worker.get("host") == node.key:
                handle(worker, message)

    def push_host(self, key, message):
        numbers = {k: message.get(k) for k in ("cpu", "ram", "disk", "cores", "load", "ramGB", "freeGB", "workers", "canCommit")}
        self.store.mutate("host", key, lambda doc: {**doc, **numbers, "at": self.now(),
                                                    "history": (doc["history"] + [message["cpu"]])[-HISTORY:]})
        self.keep_cpu(key, message["cpu"])

    def keep_cpu(self, key, cpu):
        """One average for each minute, stored when the minute is over, so that a day of them costs few writes."""
        minute = int(self.clock() // 60)
        before, readings = self.cpu_this_minute.get(key, (minute, []))
        if minute != before:
            point = [before, round(sum(readings) / len(readings), 3)]
            self.store.mutate("cpu", key, lambda doc: {"points": [p for p in (doc or {}).get("points", []) if minute - p[0] < MINUTES_OF_CPU_KEPT] + [point]})
            readings = []
        self.cpu_this_minute[key] = (minute, [*readings, cpu])

    def push_owned(self, key, message):
        same = ("worker", "kind", "ref")
        fields = {"host": key, **{k: message.get(k) for k in (*same, "state", "note")}}
        for id, doc in self.store.all("owned").items():
            if doc["host"] == key and all(doc[k] == message[k] for k in same):
                self.store.update("owned", id, **fields)
                return
        self.store.add("owned", "", fields)

    def push_report(self, worker, message):
        head = next((line.strip("# ").strip() for line in message["text"].splitlines() if line.strip("# ").strip()), None)
        if self.config[worker["host"]]["ssh"]:
            write_text(self.report_path(worker["name"]), message["text"])
        self.update(worker, reportHead=head[:300] if head else None)

    def push_alive(self, worker, message):
        if worker["state"] in LIVE:
            self.update(worker, pid=message["pid"], pidStart=message["start"])

    def push_exit(self, worker, message):
        name, state = worker["name"], worker["state"]
        if state not in LIVE:
            return
        never_seen_up = state in ("starting", "reviving") and not worker.get("pid")
        if never_seen_up and f"worker:{name}" in self.busy:
            return
        if never_seen_up and not worker.get("launchedAt"):
            self.later.pop(f"launch:{name}", None)
            return
        self.update(worker, pid=None, pidStart=None, turnStartedAt=None, tool=None)
        if state == "stopping" or worker.get("stopRequested"):
            return
        if message["asked"] and name != ORCHESTRATOR:
            self.update(worker, stopRequested=True)
            self.tell(f"{called_with_name(worker)} was closed, not by you. It is being cleaned up.", name)
        else:
            self.crashed(worker)

    def crashed(self, worker):
        name = worker["name"]
        ran_well = worker.get("upSince") and self.since(worker["upSince"]) >= GOOD_RUN_S
        in_a_row = 0 if ran_well else worker.get("crashesInARow", 0)
        self.update(worker, pid=None, pidStart=None, launchedAt=None, upSince=None, turnStartedAt=None, tool=None)
        if name != ORCHESTRATOR and in_a_row >= REVIVALS_IN_A_ROW:
            self.fail(worker, f"crashed {in_a_row + 1} times in a row")
            return
        lately = [t for t in worker.get("revivals") or [] if self.clock() - t < 3600]
        self.update(worker, state="reviving", crashesInARow=in_a_row + 1, revived=worker.get("revived", 0) + 1,
                    revivals=lately + [self.clock()])
        self.later.pop(f"launch:{name}", None)
        self.store.event("worker_crashed", name, f"{called(worker)} stopped unexpectedly and is being brought back")

    def fail(self, worker, why):
        self.update(worker, state="failed", endedAt=self.now(), note=why, waitReason=None)
        self.free_locks(worker["name"])
        self.store.event("worker_failed", worker["name"], f"{called(worker)} failed: it {why}", feed=True)
        self.tell(f"{called_with_name(worker)} failed for good: it {why}.", worker["name"])

    def push_inbox(self, worker, message):
        already_read = message["offset"] <= worker.get("inboxOffset", 0)
        if already_read:
            return
        before = dict(worker)
        for item in message["items"]:
            handle = getattr(self, f"item_{item.get('kind')}", None)
            if handle:
                with self.guard(f"inbox of {worker['name']}"):
                    handle(worker, item)
        replies = [i for i in message["items"] if i.get("kind") == "req"]
        if replies and self.config.get(worker.get("host"), {}).get("ssh"):
            self.keep_replies(worker["name"], replies)
        for model, totals in sum_requests(replies).items():
            self.store.mutate("model", model, partial(add_totals, model, totals))
        changed = {k: v for k, v in worker.items() if k not in before or before[k] != v}
        self.store.update("worker", worker["name"], **{**changed, "inboxOffset": message["offset"]})

    def keep_replies(self, name, replies):
        """The board reads the replies from files, and those of other machines are not on this Mac."""
        folder = os.path.join(self.folder, "replies")
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, f"{name}.jsonl"), "a", encoding="utf-8") as f:
            f.writelines(json.dumps(reply, separators=(",", ":")) + "\n" for reply in replies)

    def item_start(self, worker, item):
        worker.update(pid=item["pid"], sessionId=item.get("sessionId") or worker.get("sessionId"),
                      sessionFile=item.get("sessionFile"), lastActivity=self.now())
        if worker["state"] == "reviving":
            self.store.event("worker_back", worker["name"], f"{called(worker)} stopped unexpectedly and was brought back")
            self.store.add("outbox", "", {"worker": worker["name"], "text": CRASH_NOTE})
        if worker["state"] in ("starting", "reviving"):
            worker.update(state="running", upSince=self.now(), turnStartedAt=self.now())

    def item_turn_start(self, worker, _item):
        worker.update(turnStartedAt=self.now(), lastActivity=self.now())
        if worker["state"] in ("idle", "blocked"):
            worker["state"] = "running"

    def item_turn_end(self, worker, item):
        error, name = item.get("error"), worker["name"]
        worker.update(turnStartedAt=None, tool=None, lastActivity=self.now())
        if worker["state"] not in ("running", "blocked"):
            return
        worker["state"] = "idle"
        if name == ORCHESTRATOR:
            if error:
                self.store.event("turn_failed", name, f"The orchestrator's turn stopped with an error: {error}")
                self.tell(f"Your last turn stopped with an error: {error}. Check what its last step did, then go on.",
                          after_s=ORCHESTRATOR_ERROR_WAIT_S)
            return
        what = f"ended a turn with an error: {error}" if error else "ended a turn"
        self.store.event("turn_failed" if error else "turn_ended", name, f"{called(worker)} {what}")
        worker["turnNews"] = {"text": f"{called_with_name(worker)} {what}.", "at": item.get("t")}

    def item_tool(self, worker, item):
        worker.update(tool={"name": item.get("name"), "intent": item.get("intent"), "at": self.now()},
                      lastActivity=self.now(), hasTranscript=True)

    def item_req(self, worker, _item):
        worker.update(lastActivity=self.now(), hasTranscript=True)

    def item_ctx(self, worker, item):
        worker["context"] = {"used": item.get("used"), "limit": item.get("limit")}

    def item_approval(self, worker, item):
        if item["open"] and worker["state"] in ("running", "idle"):
            worker["state"] = "blocked"
            what = f"waits for an approval: {item.get('tool')}: {item.get('prompt') or ''}".strip(": ")
            self.store.event("approval", worker["name"], f"{called(worker)} {what}")
            if worker["name"] != ORCHESTRATOR:
                self.tell(f"{called_with_name(worker)} {what}.", worker["name"])
        elif not item["open"] and worker["state"] == "blocked":
            worker["state"] = "running" if worker.get("turnStartedAt") else "idle"

    def item_held(self, worker, _item):
        if worker["state"] in TAKES_MESSAGES:
            worker.update(state="held", turnStartedAt=None, tool=None)

    def item_resumed(self, worker, _item):
        if worker["state"] == "held":
            worker["state"] = "idle"

    def item_blocked_call(self, worker, item):
        self.store.event("blocked_call", worker["name"], f"{called(worker)} was stopped before it could run: {item.get('text')}",
                         gate=item.get("gate"))
        if worker["name"] != ORCHESTRATOR:
            self.tell(f"{called_with_name(worker)} may not run this without the owner ({item.get('gate')}): {item.get('text')}.",
                      worker["name"])

    def item_lock(self, worker, item):
        if worker["state"] in LIVE:
            self.store.mutate("lock", item["name"], partial(take_lock, item["name"], worker["name"], self.now()))
            self.warn_new_holder(item["name"])

    def item_unlock(self, worker, item):
        self.store.mutate("lock", item["name"], partial(free_lock, worker["name"], self.now()))
        self.warn_new_holder(item["name"])

    def warn_new_holder(self, name):
        lock = self.store.get("lock", name)
        if lock and lock["holder"] and lock.get("warning"):
            self.store.add("outbox", "", {"worker": lock["holder"], "text": f"[overdrive] You now hold {name}. {lock['warning']}"})
            self.store.update("lock", name, warning=None)

    def refuse(self, writer, what, why):
        text = f"{called_with_name(writer)} recorded {what}, which does not count: {why}."
        self.log(text)
        self.tell(text, writer["name"])

    def record(self, kind, writer, item, **defaults):
        about = item.get("worker") or writer["name"]
        fields = {k: v for k, v in item.items() if k not in THE_DAEMON_SETS_THESE and v is not None}
        doc = {**defaults, **fields, "worker": about}
        known = self.store.get(kind, about) or {}
        already_told = all(known.get(k) == v for k, v in doc.items())
        if already_told:
            return None
        self.store.put(kind, about, {**doc, "at": self.now()})
        return doc

    def titled(self, name):
        return self.store.get("worker", name) or {"name": name}

    def announce(self, kind, doc, line, feed=False):
        about = self.titled(doc["worker"])
        self.store.event(kind, about["name"], f"{called(about)} {line}", feed=feed)
        self.tell(f"{called_with_name(about)} {line}.")

    def item_gate(self, worker, item):
        about = item.get("worker") or worker["name"]
        if about != worker["name"]:
            self.refuse(worker, f"a quality gate for {about}", "each worker records only the gate of its own work")
            return
        doc = self.record("gate", worker, item)
        if doc:
            self.announce("gate", doc, gate_line(doc))

    def item_verdict(self, worker, item):
        about = item.get("worker") or worker["name"]
        if worker["role"] != "quality" or about == worker["name"]:
            self.refuse(worker, f"a verdict on {about}", "only another worker with the role quality can judge it")
            return
        doc = self.record("verdict", worker, item, by=judge_name(worker), role=worker["role"], findings=[])
        if doc:
            self.announce("verdict", doc, verdict_line(doc))

    def item_live(self, worker, item):
        about = item.get("worker") or worker["name"]
        if about == worker["name"]:
            self.refuse(worker, "a live check of its own work", "somebody else has to use the product")
            return
        self.store.add("live_check", "", {"writer": worker["name"], "host": worker["host"], "item": item})

    def store_live_checks(self):
        for number, check in self.store.all("live_check").items():
            about = check["item"].get("worker") or check["writer"]
            self.job(f"live:{number}", partial(self.bring_shots, check), partial(self.live_check_ready, number, check),
                     lane=f"live of {about}")

    def shots_folder(self, host):
        return os.path.join(self.folder, "shots", host) if self.config[host]["ssh"] else self.folder

    def bring_shots(self, check):
        ssh, shots = self.config[check["host"]]["ssh"], check["item"].get("shots")
        if ssh and shots:
            copy_shots_home(ssh, os.path.basename(self.folder), shots, self.shots_folder(check["host"]))

    def live_check_ready(self, number, check, _result, error):
        self.later.pop(f"live:{number}", None)
        writer, item = self.titled(check["writer"]), check["item"]
        paths = [os.path.join(self.shots_folder(check["host"]), shot) for shot in item.get("shots") or []]
        found = [path for path in paths if os.path.isfile(path)]
        if len(found) < len(paths) and not error:
            self.log(f"live check by {writer['name']}: {len(paths) - len(found)} of {len(paths)} screenshots are missing")
        doc = self.record("live", writer, {**item, "shots": found}, by=writer["name"])
        if doc:
            self.announce("live", doc, live_line(doc))
        self.store.delete("live_check", number)

    def item_flag(self, worker, item):
        pattern = {k: item.get(k) for k in ("name", "where", "why", "fix")}
        known = any(all(p.get(k) == v for k, v in pattern.items()) for p in self.store.all("pattern").values())
        if known:
            return
        self.store.add("pattern", "P", {**pattern, "by": worker["name"], "at": self.now(), "state": "open"})
        self.store.event("flag", worker["name"], f"{called(worker)} found a bad pattern: {pattern['name']} at {pattern['where']}")

    def item_landed(self, worker, item):
        if worker.get("lands") != item["worker"]:
            self.refuse(worker, f"a landing of {item['worker']}", "only the lander that was started for that work can do that")
            return
        rules, about = self.run.get("landing") or {}, self.titled(item["worker"])
        self.store.put("landing_claim", about["name"], {
            "writer": worker["name"], "item": item, "requests": about.get("requests") or [], "head": about.get("head"),
            "workBeganAt": about.get("baseSha") if about.get("commits") else None,
            "mode": rules.get("mode"), "target": rules.get("target"), "remote": rules.get("remote")})

    def follow_landings(self):
        for name, claim in self.store.all("landing_claim").items():
            self.job(f"landed:{name}", partial(check_landing, self.run.get("repo"), claim), partial(self.landing_checked, name, claim),
                     lane="landings")

    def landing_checked(self, name, claim, facts, error):
        job, about, target = f"landed:{name}", self.titled(name), claim["target"]
        a_newer_one_arrived = self.store.get("landing_claim", name) != claim
        if a_newer_one_arrived:
            self.tries.pop(job, None)
            self.later.pop(job, None)
            return
        if error and self.count_try(job) < LANDING_TRIES:
            self.later[job] = self.clock() + LANDING_RETRY_S
            if self.tries[job] == 1:
                self.tell(f"{called_with_name(about)} is said to be merged, but {target} could not be fetched to check it. "
                          "I try again for a few minutes. Until then it does not count as merged.")
            return
        self.tries.pop(job, None)
        self.later.pop(job, None)
        if error:
            facts = {"state": "failed", "note": f"the merge could not be checked, because {target} could not be fetched"}
        self.store_landing(about, claim, facts)
        self.store.delete("landing_claim", name)

    def store_landing(self, about, claim, facts):
        base = facts.get("base")
        if base:
            self.start_later_workers_from(base)
        checked = {k: facts[k] for k in ("state", "note") if k in facts}
        captured = {k: claim[k] for k in ("requests", "mode", "target", "head")}
        doc = self.record("landed", self.titled(claim["writer"]), {**claim["item"], **checked}, note=None, **captured)
        if not doc:
            return
        worth_the_feed = doc["state"] != "failed" or bool(doc["note"])
        self.store.event("landed", about["name"], f"{called(about)} {landed_line(doc)}", feed=worth_the_feed)
        next_base = f" New workers start from {doc['target']} at {base[:9]}." if base else ""
        self.tell(f"{called_with_name(about)} {landed_line(doc)}.{next_base}")

    def start_later_workers_from(self, sha):
        old_base = self.run.get("base")
        self.update_run(base=sha)
        for worker in self.store.all("worker").values():
            if worker["state"] == "queued" and worker.get("useRepo") and worker.get("base") == old_base:
                self.update(worker, base=sha)

    def free_locks(self, name, warning=None):
        for id, lock in self.store.all("lock").items():
            if name == lock["holder"] or name in lock["queue"]:
                self.store.mutate("lock", id, partial(free_lock, name, self.now(), warning=warning))
                self.warn_new_holder(id)

    def watch_limits(self):
        self.job("usage", fetch_usage, self.usage_read)
        limits, hold = self.store.get("limits", "all"), self.run.get("hold")
        new = next_hold(hold, limits, self.clock())
        if new == hold:
            return
        self.update_run(hold=new)
        if new and not hold:
            self.store.event("limit_paused", None, f"Claude work is paused: {self.hold_text(new)}", feed=True)
        elif hold and not new:
            self.store.event("limit_resumed", None, "The Claude limit has room again, and the paused work goes on", feed=True)

    def usage_read(self, raw, error):
        self.later["usage"] = self.clock() + USAGE_POLL_BUSY_S
        if not error:
            limits = read_usage(raw, self.store.get("limits", "all"), self.clock())
            self.store.put("limits", "all", limits)
        used, _ = claude_use(self.store.get("limits", "all"), self.clock())
        calm = not error and used is not None and used <= USAGE_BUSY
        if calm:
            self.later["usage"] = self.clock() + USAGE_POLL_S

    @staticmethod
    def hold_text(hold):
        back = f", back at {datetime.datetime.fromtimestamp(hold['until'] / 1000):%a %H:%M}" if hold["until"] else ""
        return f"the {hold['limit']} limit is nearly used up{back}"

    def held_workers(self):
        paused = self.run["state"] == "paused"
        return [w["name"] for w in self.workers.values()
                if w["state"] in LIVE and (paused or (self.run.get("hold") and is_claude(w["model"])))]

    def wake_up(self):
        wake_at = self.run.get("wakeAt")
        if self.run["mode"] == "sleep" and wake_at and self.since(wake_at) >= 0:
            self.update_run(mode="you", wakeAt=None)
            self.store.event("wake", None, f"It is {seconds_to_clock(seconds(wake_at))}: sleep mode has ended", feed=True, wakeAt=wake_at)

    def take_stops(self):
        for id, message in self.store.all("outbox").items():
            if message.get("stop"):
                worker = self.workers.get(message["worker"])
                if worker and worker["state"] not in OVER:
                    self.update(worker, stopRequested=True)
                self.store.delete("outbox", id)

    def move_workers(self):
        for worker in self.workers.values():
            for step in (self.place, self.end_if_due, self.launch_if_due, self.report_turn, self.check_quiet):
                with self.guard(f"{step.__name__} {worker['name']}"):
                    step(worker)

    def place(self, worker):
        if worker["state"] != "queued":
            return
        name = worker["name"]
        if worker.get("stopRequested") or self.run["state"] == "stopping":
            self.update(worker, state="done", endedAt=self.now(), waitReason=None)
            self.store.event("worker_ended", name, f"{called(worker)} was taken off the list before it started")
            return
        if self.run["state"] == "paused":
            host, reason = None, "waits until the run goes on"
        else:
            used, limit = claude_use(self.store.get("limits", "all"), self.clock())
            back_s = limit["resetsAt"] / 1000 - self.clock() if limit and limit["resetsAt"] else None
            host, reason = place.choose(worker, self.hosts, self.workers, self.config, used, back_s)
        if not host:
            if reason != worker.get("waitReason"):
                self.update(worker, waitReason=reason)
                if reason.startswith("cannot start"):
                    self.tell(f"{called_with_name(worker)} {reason}.")
            return
        branch = f"od/{self.run['run']}/{name}" if self.repo_of(worker) else None
        self.update(worker, state="starting", host=host, waitReason=None, startedAt=self.now(), lastActivity=self.now(),
                    branch=branch, sessionId=worker.get("sessionId") or str(uuid.uuid4()))
        for request in worker.get("requests") or []:
            self.store.mutate("request", request, lambda doc: {**doc, "state": "working"} if doc and doc["state"] == "open" else None)
        self.store.event("worker_started", name, f"{called(worker)} starts on {self.config[host]['name']}")

    def repo_of(self, worker):
        return self.run.get("repo") if worker.get("useRepo") else None

    def launch_if_due(self, worker):
        name = worker["name"]
        job, node = f"launch:{name}", self.ready_node(worker.get("host"))
        if worker["state"] not in ("starting", "reviving") or worker.get("pid") or not node:
            return
        if self.later.get(job, 0) > self.clock() or f"worker:{name}" in self.busy:
            return
        if worker.get("launchedAt"):
            self.crashed(worker)
            return
        lately = [t for t in worker.get("revivals") or [] if self.clock() - t < 3600]
        if name == ORCHESTRATOR and len(lately) > ORCHESTRATOR_REVIVALS_PER_HOUR:
            return
        self.job(job, partial(self.launch, node, self.config[node.key], self.run, dict(worker)),
                 partial(self.launched, name, worker.get("revived", 0)), lane=f"worker:{name}")

    def launch(self, node, conf, run, worker):
        name, repo = worker["name"], run.get("repo")
        with open(os.path.join(self.folder, "briefs", f"{name}.md"), encoding="utf-8") as f:
            brief = f.read()
        sha = worker.get("baseSha")
        if repo and worker.get("useRepo") and not sha:
            sha = git(repo, "rev-parse", "--verify", f"{worker.get('base') or run.get('base') or 'HEAD'}^{{commit}}")
        if conf["ssh"]:
            repo = self.fill_remote_repo(node, conf, run, sha) if sha else None
        title = f"{worker['role'].upper()}: {worker['title']} ({model_label(worker['model'])})"
        if name == ORCHESTRATOR:
            title = f"ORCHESTRATOR: {run['project']}"
        reply = node.request("launch", timeout=600, worker=worker, brief=brief, resume=bool(worker.get("hasTranscript")), title=title,
                             session=run["project"], repo=repo, baseSha=sha, git={"name": run["gitName"], "email": run["gitEmail"]},
                             env=conf.get("env") or {}, path=conf.get("path") or [])
        return {"pane": reply["pane"], "cwd": reply["cwd"], "baseSha": sha}

    def fill_remote_repo(self, node, conf, run, sha):
        path = node.request("repo")["path"]
        url = own_repo_url(conf["ssh"], path, run["run"])
        with self.git_locks[node.key]:
            push_base(run["repo"], url, sha)
        return path

    def launched(self, name, revived_at_launch, reply, error):
        worker, job = self.store.get("worker", name), f"launch:{name}"
        a_later_crash_replaced_it = worker.get("revived", 0) != revived_at_launch
        if a_later_crash_replaced_it:
            self.later.pop(job, None)
            return
        if not error:
            self.tries.pop(job, None)
            self.update(worker, launchedAt=self.now(), lastActivity=self.now(), refusedSince=None, **reply)
            self.later[job] = self.clock() + START_LIMIT_S
        elif isinstance(error, NodeGone):
            self.later[job] = self.clock() + LOST_LAUNCH_GRACE_S
        elif not worker.get("stopRequested"):
            self.launch_refused(worker, error)

    def launch_refused(self, worker, error):
        name, job = worker["name"], f"launch:{worker['name']}"
        refused_since = worker.get("refusedSince") or self.now()
        tern_is_down = str(error).startswith("Tern ")
        may_wait_for_tern = tern_is_down and self.since(refused_since) < OFFLINE_S
        if name == ORCHESTRATOR or may_wait_for_tern:
            self.update(worker, refusedSince=refused_since)
            self.later[job] = self.clock() + RECONNECT_LAST_S
        elif tern_is_down or self.count_try(job) >= TRIES:
            self.tries.pop(job, None)
            self.fail(worker, f"could not be started: {error}")

    def save_work(self, node, conf, run, worker):
        repo = run.get("repo")
        seen = node.request("collect", timeout=120, worker=worker["name"])
        if conf["ssh"] and seen["head"] and seen["ahead"]:
            url = own_repo_url(conf["ssh"], node.request("repo")["path"], run["run"])
            with self.git_locks[node.key]:
                fetch_branch(repo, url, worker["branch"])
        nothing_new = seen["head"] and not seen["ahead"]
        collected = bool(nothing_new or (seen["head"] and on_a_branch(repo, seen["head"])))
        return {"head": seen["head"], "commits": seen["ahead"], "dirty": seen["dirty"], "collected": collected}

    def report_turn(self, worker):
        news, name = worker.get("turnNews"), worker["name"]
        if not news or worker["state"] == "stopping":
            return
        node = self.ready_node(worker["host"])
        if not self.repo_of(worker) or worker["state"] in OVER:
            self.turn_reported(worker, news, "")
        elif node:
            self.job(f"save:{name}", partial(self.save_work, node, self.config[node.key], self.run, dict(worker)),
                     partial(self.turn_saved, name, news), lane=f"worker:{name}")

    def turn_saved(self, name, news, saved, error):
        worker, job = self.store.get("worker", name), f"save:{name}"
        if isinstance(error, NodeGone):
            return
        if error:
            if self.count_try(job) >= TRIES:
                self.tries.pop(job)
                self.turn_reported(worker, news, f" Its commits could not be copied yet: {error}.")
            return
        self.tries.pop(job, None)
        self.update(worker, **collected_fields(saved))
        changes_note = " It has uncommitted changes." if saved["dirty"] else ""
        self.turn_reported(worker, news, commits_note(worker["branch"], saved) + changes_note)

    def turn_reported(self, worker, news, note):
        self.tell(news["text"] + note, worker["name"])
        a_newer_turn_ended = worker.get("turnNews") != news
        if not a_newer_turn_ended:
            self.update(worker, turnNews=None)

    def check_quiet(self, worker):
        opening = worker["state"] in ("starting", "reviving")
        turn = worker.get("startedAt") if opening else worker.get("turnStartedAt")
        may_be_quiet = opening or worker["state"] == "running"
        if not may_be_quiet or not turn or worker.get("quietTold") == turn or worker["name"] == ORCHESTRATOR:
            return
        if not self.ready_node(worker["host"]) or self.since(worker.get("lastActivity") or turn) < QUIET_S:
            return
        self.update(worker, quietTold=turn)
        step = (worker.get("tool") or {}).get("intent")
        text = f"has shown no activity for {span(QUIET_S)}" + (f", last step: {step}" if step else "")
        self.store.event("quiet", worker["name"], f"{called(worker)} {text}")
        self.tell(f"{called_with_name(worker)} {text}.", worker["name"])

    def end_if_due(self, worker):
        name = worker["name"]
        if worker.get("stopRequested") and worker["state"] in LIVE and worker["state"] != "stopping":
            self.update(worker, state="stopping")
        node = self.ready_node(worker.get("host"))
        if worker["state"] == "stopping" and not node and self.is_lost(worker["host"]):
            self.free_locks(name, f"{name} had it before, on {self.config[worker['host']]['name']}, and that machine cannot be reached. "
                                  "A process there may still use it, so check that before you start.")
        if worker["state"] not in ("stopping", "failed") or worker.get("cleaned") or not node:
            return
        last_try = self.tries.get(f"end:{name}", 0) >= TRIES - 1
        self.job(f"end:{name}", partial(self.end_work, node, self.config[node.key], self.run, dict(worker), last_try),
                 partial(self.ended, name), lane=f"worker:{name}")

    def end_work(self, node, conf, run, worker, last_try):
        name, saved = worker["name"], {"collected": False}
        node.request("stop", timeout=STOP_GRACE_S + 60, worker=name, grace=STOP_GRACE_S)
        if run.get("repo") and worker.get("useRepo"):
            try:
                saved = self.save_work(node, conf, run, worker)
            except NodeGone:
                raise
            except Exception:
                if not last_try:
                    raise
        cleaned = node.request("clean", timeout=300, worker=name, collected=saved["collected"])
        return {**saved, "removed": cleaned.get("removed") or [], "kept": cleaned.get("kept") or []}

    def ended(self, name, result, error):
        worker, job = self.store.get("worker", name), f"end:{name}"
        if error:
            if isinstance(error, NodeGone) or self.count_try(job) < TRIES:
                return
            result = {"removed": [], "kept": [f"{called(worker)} could not be cleaned up: {error}"]}
        self.tries.pop(job, None)
        self.removed += result["removed"]
        self.close_worker(worker, result["kept"], **collected_fields(result))

    def close_worker(self, worker, kept, **fields):
        name, was_stopped = worker["name"], worker["state"] != "failed"
        self.free_locks(name)
        for text in kept:
            self.leave_over(worker["host"], text)
        if was_stopped:
            fields.update(state="done", endedAt=self.now())
        self.update(worker, cleaned=True, pid=None, pidStart=None, turnStartedAt=None, tool=None, **fields)
        if was_stopped:
            self.store.event("worker_ended", name, f"{called(worker)} was stopped and cleaned up")
        if kept:
            self.store.event("kept", name, f"Kept from {called(worker)}: {'; '.join(kept)}")
            if name != ORCHESTRATOR:
                self.tell(f"{called_with_name(worker)} has ended, but this was kept: {'; '.join(kept)}.", name)

    def leave_over(self, host, text):
        text = f"{self.config[host]['name']}: {text}"

        def add(run):
            known = run.get("leftovers") or []
            return None if text in known else {**run, "leftovers": known + [text]}
        self.run = self.store.mutate("run", "run", add) or self.run

    def settle_decisions(self):
        asleep = self.run["mode"] == "sleep"
        for id, decision in self.store.all("decision").items():
            state, needs_owner = decision["state"], bool(decision.get("gate"))
            if state == "answered" and decision.get("toldAt") != decision["answeredAt"]:
                self.tell_answer(decision)
            elif state == "open" and asleep and not needs_owner:
                self.change_decision(id, "open", state="advising")
            elif state == "advising" and not decision.get("advice"):
                self.job(f"advise:{id}", partial(advise.ask, decision, self.run["cwd"]), partial(self.advised, id))
            elif state == "advising" and asleep and not needs_owner:
                self.answer_for_owner(decision)
            elif state == "advising" and self.change_decision(id, "advising", state="open"):
                self.store.event("decision_open", id, f"{id} needs you: {decision['question']}", feed=True)

    def change_decision(self, id, expected_state, **fields):
        return self.store.mutate("decision", id, lambda doc: {**doc, **fields} if doc["state"] == expected_state else None)

    def advised(self, id, advice, error):
        no_advice = {name: {"error": str(error)} for name in advise.ADVISERS}
        self.change_decision(id, "advising", advice=advice or no_advice)

    def answer_for_owner(self, decision):
        id = decision["id"]
        choice, reason = advise.settle(decision)
        answer = decision["options"][choice - 1]
        if self.change_decision(id, "advising", state="answered", answer=answer, answeredBy="overdrive", reason=reason, answeredAt=self.now()):
            self.store.event("decision_answered", id, f"{id} was decided while you slept: {decision['question']} {answer}. {reason}")

    def tell_answer(self, decision):
        by_owner = decision["answeredBy"] == "you"
        who = "the owner" if by_owner else "overdrive"
        why = "" if by_owner else f" Why: {decision['reason']}"
        self.tell(f"{decision['id']} ({decision['question']}) was answered by {who}: {decision['answer']}.{why}")
        self.store.update("decision", decision["id"], toldAt=decision["answeredAt"])

    def open_requests(self):
        return [r for r in self.store.all("request").values() if r["state"] in ("open", "working")]

    def waits_for_an_answer(self):
        return any(d["state"] != "answered" for d in self.store.all("decision").values())

    def busy_workers(self):
        return [w for name, w in self.workers.items() if name != ORCHESTRATOR and w["state"] in LIVE and w["state"] != "idle"]

    def watch_stall(self):
        """Work is left, but nobody does it: remind the orchestrator once, then tell the owner once."""
        goes_on = self.run["state"] == "active" and not self.run.get("hold")
        if not goes_on or self.busy_workers() or not self.open_requests() or self.waits_for_an_answer():
            self.stall_told_at, self.stall_reported = None, False
            return
        boss = self.workers.get(ORCHESTRATOR) or {}
        if self.stall_reported or self.since(boss.get("lastActivity") or self.run["startedAt"]) < QUIET_S:
            return
        if self.stall_told_at is None:
            self.stall_told_at = self.clock()
            self.tell("Requests are open, but no worker is busy and no decision waits. Run `overdrive status` and take the next step.")
        elif self.clock() - self.stall_told_at >= QUIET_S:
            self.stall_reported = True
            self.store.event("stalled", None, f"{self.run['project']} stands still: requests are open, but nobody has worked on them for "
                             f"{span(2 * QUIET_S)}, and the orchestrator did not react to a reminder", feed=True)

    def check_in(self):
        """Tells the owner where the work is when nothing else has for a while."""
        if self.run["state"] != "active" or self.run.get("hold") or self.run["mode"] == "sleep":
            self.check_ins_from = self.clock()
            return
        newest = self.store.events(feed=True, limit=1)
        last_told = seconds(newest[0]["ts"] if newest else self.run["startedAt"])
        if self.clock() - max(last_told, self.check_ins_from) < CHECK_IN_S or self.store.unread_feed():
            return
        left, busy = self.open_requests(), self.busy_workers()
        only_the_owner_can_go_on = not busy and self.waits_for_an_answer()
        if left and not only_the_owner_can_go_on:
            self.store.event("check_in", None, self.check_in_text(left, busy), feed=True)

    def check_in_text(self, left, busy):
        total = len(self.store.all("request"))
        now = "; ".join(map(self.progress_of, busy)) or "no worker is busy, the orchestrator plans the next step"
        return f"Check-in: {total - len(left)} of {total} requests are closed, {', '.join(r['id'] for r in left)} open. Now: {now}"

    def progress_of(self, worker):
        parts = [f"{worker['title']} ({', '.join(worker.get('requests') or []) or 'no request'}), {worker['state']}"]
        if worker.get("turnStartedAt"):
            parts.append(f"for {span(self.since(worker['turnStartedAt']))}")
        if (worker.get("tool") or {}).get("intent"):
            parts.append(f"last step: {worker['tool']['intent']}")
        quiet_for = self.since(worker["lastActivity"]) if worker.get("lastActivity") else 0
        if quiet_for >= QUIET_S:
            parts.append(f"no activity for {span(quiet_for)}")
        return ", ".join(parts)

    def watch_main(self):
        """MAIN tells the owner the news. When it does not, wake it, and then reach the owner without it."""
        unread = self.store.unread_feed()
        waits = self.since(unread[0]["ts"]) if unread else 0
        if waits < UNREAD_WAKE_S:
            return
        self.job("wake-main", partial(wake_pane, self.run["mainPane"]), self.main_woken)
        newest = unread[-1]
        if waits >= UNREAD_ALERT_S and self.run["mode"] != "sleep" and newest["seq"] != self.alerted_seq:
            self.alerted_seq = newest["seq"]
            self.job("notify", partial(notify_owner, f"Overdrive: {self.run['project']}", newest["text"][:300]), lambda _result, _error: None)

    def main_woken(self, _result, _error):
        self.later["wake-main"] = self.clock() + UNREAD_WAKE_S

    def report_path(self, name):
        return os.path.join(self.folder, "reports", f"{name}.md")

    def news_line(self, news):
        worker = self.workers.get(news.get("worker"))
        if not worker:
            return news["text"]
        head = worker.get("reportHead")
        report = f"Report: {head} ({self.report_path(worker['name'])})" if head else "No report yet."
        return f"{news['text']} {report}"

    def send_news(self):
        news = self.store.all("news")
        due = {id: n for id, n in news.items() if n["at"] <= self.clock()}
        boss = self.workers.get(ORCHESTRATOR) or {}
        listening = boss.get("state") in ("running", "idle", "blocked") and self.run["state"] != "stopping"
        if not due or not listening or self.clock() - min(n["at"] for n in due.values()) < NEWS_WAIT_S:
            return
        lines = list(dict.fromkeys(self.news_line(n) for n in due.values()))
        text = lines[0] if len(lines) == 1 else "News:\n" + "\n".join(f"- {line}" for line in lines)
        self.store.add("outbox", "", {"worker": ORCHESTRATOR, "text": f"[overdrive] {text}"})
        for id in due:
            self.store.delete("news", id)

    def deliver(self):
        first_for = {}
        for id, message in self.store.all("outbox").items():
            if not message.get("stop"):
                first_for.setdefault(message["worker"], (id, message))
        for name, (id, message) in first_for.items():
            worker = self.workers.get(name) or {}
            if not worker and name == ORCHESTRATOR:
                continue
            if not worker or worker["state"] in OVER or worker.get("stopRequested"):
                self.drop_message(id, message)
                continue
            node = self.ready_node(worker.get("host"))
            if worker["state"] not in TAKES_MESSAGES or not node:
                continue
            send_id = message.get("sendId") or self.store.update("outbox", id, sendId=uuid.uuid4().hex)["sendId"]
            self.job(f"say:{name}", partial(node.request, "say", id=send_id, worker=name, text=message["text"]), partial(self.said, id))

    def drop_message(self, id, message):
        self.store.delete("outbox", id)
        name = message["worker"]
        if name != ORCHESTRATOR and self.run["state"] != "stopping":
            self.store.event("delivery_failed", name, f"A message to {name} was not delivered, because that worker is not there any more")
            self.tell(f"Your message to {name} was not delivered, because that worker is not there any more: {message['text'][:200]}")

    def said(self, id, _reply, error):
        if not error:
            self.store.delete("outbox", id)

    def publish_ctl(self):
        reason = None
        if self.run.get("hold"):
            reason = self.hold_text(self.run["hold"])
        if self.run["state"] == "paused":
            reason = "the owner paused the run"
        locks = {id: {"holder": k["holder"], "queue": k["queue"]} for id, k in self.store.all("lock").items() if k["holder"]}
        data = {"hold": self.held_workers(), "holdReason": reason, "allow": self.run.get("allow") or [], "locks": locks,
                "mode": self.run["mode"], "state": self.run["state"], "wakeAt": self.run.get("wakeAt"),
                "landing": self.run.get("landing")}
        for key in self.config:
            node = self.ready_node(key)
            if node and self.sent_ctl.get(key) != data:
                self.job(f"ctl:{key}", partial(node.request, "ctl", data=data), partial(self.ctl_sent, node, data))

    def ctl_sent(self, node, data, _reply, error):
        if not error and self.nodes.get(node.key) is node:
            self.sent_ctl[node.key] = data

    def keep_awake(self):
        wanted = sys.platform == "darwin" and self.run["state"] in ("active", "stopping")
        running = self.caffeinate and self.caffeinate.poll() is None
        if wanted and not running:
            self.caffeinate = subprocess.Popen(["/usr/bin/caffeinate", "-is", "-w", str(os.getpid())], stdin=subprocess.DEVNULL)
        elif running and not wanted:
            self.caffeinate.terminate()
            self.caffeinate.wait()

    def shut_down(self):
        if self.run["state"] == "done":
            self.quit = True
        if self.run["state"] != "stopping":
            return
        waiting = False
        for worker in self.workers.values():
            if worker["state"] in LIVE and not worker.get("stopRequested"):
                self.update(worker, stopRequested=True)
            if worker["state"] in OVER and (worker.get("cleaned") or not worker.get("host")):
                continue
            if worker.get("host") and self.unreachable(worker["host"]):
                self.close_worker(worker, [f"{called(worker)} could not be cleaned up, because this machine cannot be reached"])
                continue
            waiting = True
        if waiting or self.store.all("live_check") or self.store.all("landing_claim"):
            return
        used = {w.get("host") for w in self.workers.values()}
        for key, conf in self.config.items():
            node = self.ready_node(key)
            if key in self.finished_hosts:
                continue
            if node:
                self.job(f"finish:{key}", partial(self.finish_host, node, conf), partial(self.host_finished, key))
            elif key not in used:
                self.finished_hosts.add(key)
            elif self.unreachable(key):
                self.leave_over(key, "the run's folder stays, because this machine cannot be reached")
                self.finished_hosts.add(key)
        if not self.finished_hosts.issuperset(self.config):
            return
        repo = self.run.get("repo")
        if repo and not self.branches_are_swept:
            self.job("branches", partial(sweep_branches, repo, self.run, self.workers, self.store.all("landed")), self.branches_swept)
        else:
            self.end_run()

    def branches_swept(self, result, error):
        if error and self.count_try("branches") < TRIES:
            return
        if error:
            result = {"removed": [], "kept": [f"branches od/{self.run['run']}/*: they could not be checked: {error}"]}
        self.removed += result["removed"]
        this_mac = next(key for key, conf in self.config.items() if not conf["ssh"])
        for text in result["kept"]:
            self.leave_over(this_mac, text)
        self.branches_are_swept = True

    def finish_host(self, node, conf):
        if conf["ssh"]:
            copy_records_home(conf["ssh"], os.path.basename(self.folder))
        return node.request("finish", timeout=900)

    def host_finished(self, key, reply, error):
        if error:
            if isinstance(error, NodeGone) or self.count_try(f"finish:{key}") < TRIES:
                return
            reply = {"kept": [f"the run's folder stays: {error}"]}
        self.removed += reply.get("removed") or []
        for text in reply.get("kept") or []:
            self.leave_over(key, text)
        self.finished_hosts.add(key)

    def end_run(self):
        kept = self.run.get("leftovers") or []
        rest = f"{len(kept)} things were kept: {'; '.join(kept)}" if kept else "nothing was left behind"
        self.store.event("run_ended", None, f"{self.run['project']} has ended, and {rest}", feed=True, removed=self.removed, kept=kept)
        self.update_run(state="done", endedAt=self.now(), leftovers=kept)
        self.quit = True


def seconds_to_clock(at):
    return f"{datetime.datetime.fromtimestamp(at):%H:%M}"


def take_daemon_lock(folder):
    lock = open(os.path.join(folder, "daemon.lock"), "a")
    for _ in range(10):
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return lock
        except BlockingIOError:
            time.sleep(0.1)
    lock.close()
    return None


def main():
    if len(sys.argv) != 2:
        die("usage: daemon.py <run>")
    run = sys.argv[1]
    folder = run_dir(run)
    if not os.path.exists(os.path.join(folder, "state.db")):
        die(f"there is no run called {run}")
    lock = take_daemon_lock(folder)
    if not lock:
        return
    write_text(os.path.join(folder, "daemon.pid"), str(os.getpid()))
    daemon = Daemon(run, open_store(run), load_hosts())

    def stop(*_):
        daemon.quit = True
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    if daemon.run["state"] != "done":
        daemon.loop()
    daemon.close()
    os.remove(os.path.join(folder, "daemon.pid"))


if __name__ == "__main__":
    main()
