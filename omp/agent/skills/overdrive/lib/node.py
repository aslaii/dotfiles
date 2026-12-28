import calendar, collections, concurrent.futures, contextlib, fcntl, glob, hashlib, json, os, pwd, re, shutil, signal, subprocess, sys, tempfile
import plistlib, threading, time, traceback, uuid

import common as C

MAC = sys.platform == "darwin"
SCRATCH_ROOT = "/tmp/od"
DERIVED_DATA = "~/Library/Developer/Xcode/DerivedData"
# What a worker on another machine shares with that machine's own omp: logins, settings and programs, but no records.
SHARED_OMP_FILES = ("install-id", "credential-key.lock", "natives", "plugins", "puppeteer", "antigravity-cli",
                    *(f"agent/{name}" for name in ("agent.db", "config.yml", "models.yml", "mcp.json", "lsp.json", "WATCHDOG.yml",
                                                   "AGENTS.md", "agents", "commands", "extensions", "hooks", "rules", "skills", "tools")))
TERM_WAIT_S, KILL_WAIT_S = 8, 8
SESSION_MUST_APPEAR_WITHIN_S = 60
JOBS_MAY_FINISH_FOR_S = 12
ENDS_TOGETHER_WITHIN_S = 5
TIMESTAMP_SLACK_S = 2
COMMIT_CHECK_EVERY_S = 60
WATCH_EVERY_S, SCAN_EVERY_S, HOST_EVERY_S = 0.25, 1, 2
FIRST_PROMPT = "Read {brief} in full and follow it exactly."
ORCHESTRATOR_TOOLS = "read,grep,glob,find,bash,write,todo,wait"
OP_NAMES_ANSWERED_AT_ONCE = ("hello", "say", "ctl")
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,80}")
UDID = re.compile(r"[0-9A-Fa-f]{8}(-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12}")
TERN_COMMAND = re.compile(r"(\S*/)?tern(\s|$)")
HELPER_OF_ALL_OMP_SESSIONS = re.compile(r"\s__omp_worker_daemon(\s|$)|/\.omp/ssh-control/")
PID_KINDS, FOLDER_KINDS = ("pid", "emulator"), ("path", "worktree")
UNSURE_PROCESS = "it was registered too long ago to be sure that it is still the same process"


class OpError(Exception):
    pass


def run(*cmd, timeout=60, env=None):
    return subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace",
                          timeout=timeout, env=env)


def git(folder, *args, timeout=120):
    r = run("git", "--no-optional-locks", "-C", folder, *args, timeout=timeout)
    return r.stdout.strip() if r.returncode == 0 else None


def must_git(folder, *args, timeout=600):
    r = run("git", "-C", folder, *args, timeout=timeout)
    if r.returncode != 0:
        raise OpError(f"git {args[0]} failed: {(r.stderr or r.stdout).strip()[-300:]}")
    return r.stdout.strip()


def write_atomic(path, text):
    temp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    with open(temp, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(temp, path)


def append_line(path, item):
    with open(path, "ab+") as f:
        size = f.seek(0, os.SEEK_END)
        if size:
            f.seek(size - 1)
        last_line_was_cut_short = size and f.read(1) != b"\n"
        f.write((b"\n" if last_line_was_cut_short else b"") + json.dumps(item).encode() + b"\n")


def json_objects(data):
    items = []
    for line in data.splitlines():
        with contextlib.suppress(ValueError):
            item = json.loads(line)
            if isinstance(item, dict):
                items.append(item)
    return items


def inside(path, folder):
    return path.startswith(folder.rstrip("/") + "/")


def real(path):
    return os.path.realpath(os.path.expanduser(path))


def disk_bytes(path):
    if not os.path.isdir(path):
        return os.path.getsize(path)
    total = 0
    for folder, _, files in os.walk(path):
        for name in files:
            with contextlib.suppress(OSError):
                total += os.lstat(os.path.join(folder, name)).st_blocks * 512
    return total


def remove_tree(path):
    shutil.rmtree(path, ignore_errors=True)
    if os.path.exists(path):
        make_folders_writable(path)
        shutil.rmtree(path, ignore_errors=True)
    return not os.path.exists(path)


def make_folders_writable(path):
    for folder, _, _ in os.walk(path):
        with contextlib.suppress(OSError):
            os.chmod(folder, 0o700)


def remove_path(path):
    if os.path.isdir(path):
        remove_tree(path)
    else:
        os.remove(path)


_shell_path, _shell_path_lock = [], threading.Lock()


def login_path():
    with _shell_path_lock:
        if not _shell_path:
            _shell_path.append(read_login_path())
        return _shell_path[0]


def read_login_path():
    shell = os.environ.get("SHELL") or pwd.getpwuid(os.getuid()).pw_shell or "/bin/sh"
    with contextlib.suppress(OSError, subprocess.TimeoutExpired):
        lines = [x for x in run(shell, "-lc", "/usr/bin/env", timeout=20).stdout.splitlines() if x.startswith("PATH=")]
        if lines:
            return lines[-1][len("PATH="):]
    return f"{os.path.expanduser('~/.local/bin')}:/opt/homebrew/bin:{os.environ.get('PATH', '/usr/bin:/bin')}"


def omp_path():
    return os.environ.get("OD_OMP") or os.path.expanduser("~/.local/bin/omp")


def run_omp(*args, timeout=60):
    return run(omp_path(), *args, timeout=timeout, env={**os.environ, "PATH": login_path()})


Proc = collections.namedtuple("Proc", "ppid pgid sid start command")


def ps(*args):
    return run("/bin/ps", *args, env={"LC_ALL": "C", "TZ": "UTC"}).stdout


def boot_id():
    if MAC:
        return run("/usr/sbin/sysctl", "-n", "kern.bootsessionuuid").stdout.strip()
    with open("/proc/sys/kernel/random/boot_id", encoding="ascii") as f:
        return f.read().strip()


BOOT = boot_id()


def mac_processes(pids):
    which = ["-ax"] if pids is None else ["-p", ",".join(map(str, pids))]
    table = {}
    for line in ps(*which, "-ww", "-o", "pid=,ppid=,pgid=,stat=,lstart=,command=").splitlines():
        f = line.split(None, 9)
        is_zombie = len(f) > 3 and f[3].startswith("Z")
        if len(f) < 9 or not f[0].isdigit() or is_zombie:
            continue
        with contextlib.suppress(OSError):
            sid = os.getsid(int(f[0]))
            table[int(f[0])] = Proc(int(f[1]), int(f[2]), sid, " ".join(f[4:9]), f[9] if len(f) > 9 else "")
    return table


def linux_processes(pids):
    table = {}
    for pid in pids if pids is not None else [int(n) for n in os.listdir("/proc") if n.isdigit()]:
        try:
            with open(f"/proc/{pid}/stat", "rb") as f:
                stat = f.read().decode("utf-8", "replace")
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                command = f.read().replace(b"\0", b" ").decode("utf-8", "replace").strip()
        except OSError:
            continue
        fields_after_name = stat.rpartition(")")[2].split()
        state, ppid, pgid, sid = fields_after_name[:4]
        start_ticks = fields_after_name[19]
        if state not in "ZX":
            table[pid] = Proc(int(ppid), int(pgid), int(sid), f"{start_ticks}@{BOOT[:8]}", command)
    return table


def processes(pids=None):
    me = os.getpid()
    table = (mac_processes if MAC else linux_processes)(None if pids is None else [*pids, me])
    if me not in table:
        raise OSError("the list of processes could not be read")
    return table


def proc_start(pid):
    try:
        found = processes([int(pid)]).get(int(pid))
    except (TypeError, ValueError):
        return None
    return found.start if found else None


def still_alive(procs):
    if not procs:
        return {}
    now = processes(list(procs))
    return {p: x for p, x in procs.items() if p in now and now[p].start == x.start}


def read_tags(table):
    return mac_tags(table) if MAC else linux_tags(table)


def linux_tags(table):
    tags = {}
    for pid in table:
        with contextlib.suppress(OSError), open(f"/proc/{pid}/environ", "rb") as f:
            pairs = (x.partition("=") for x in f.read().decode("utf-8", "replace").split("\0"))
            env = {key: value for key, _, value in pairs}
            if env.get("OD_RUN"):
                tags[pid] = (env["OD_RUN"], env.get("OD_WORKER", ""))
    return tags


def mac_tags(table):
    tags = {}
    for line in ps("-axEww", "-o", "pid=,command=").splitlines():
        pid, _, command_and_env = line.strip().partition(" ")
        command_and_env = command_and_env.lstrip()
        proc = table.get(int(pid)) if pid.isdigit() else None
        if proc is None or not command_and_env.startswith(proc.command):
            continue
        env = command_and_env[len(proc.command):]
        run_id = re.search(r"(?:^|\s)OD_RUN=(\S+)", env)
        worker = re.search(r"(?:^|\s)OD_WORKER=(\S+)", env)
        if run_id:
            tags[int(pid)] = (run_id.group(1), worker.group(1) if worker else "")
    return tags


def started_with(table, setting):
    if MAC:
        lines = (line.split() for line in ps("-axEww", "-o", "pid=,command=").splitlines())
        return {int(words[0]) for words in lines if setting in words[1:] and int(words[0]) in table}
    found = set()
    for pid in table:
        with contextlib.suppress(OSError), open(f"/proc/{pid}/environ", "rb") as f:
            if setting.encode() in f.read().split(b"\0"):
                found.add(pid)
    return found


def build_folders_of(folder):
    found = []
    for info in glob.glob(os.path.join(real(DERIVED_DATA), "*", "info.plist")):
        with contextlib.suppress(OSError, ValueError, plistlib.InvalidFileException), open(info, "rb") as f:
            if inside(real(plistlib.load(f).get("WorkspacePath", "")), real(folder)):
                found.append(os.path.dirname(info))
    return found


def orphans_working_in(table, *folders):
    if not MAC:
        return set()
    folders, found, pid = [real(f) for f in folders], set(), None
    listing = subprocess.run(["/usr/sbin/lsof", "-a", "-u", str(os.getuid()), "-d", "cwd", "-Fpn"], capture_output=True,
                             text=True, errors="replace", timeout=60).stdout
    for line in listing.splitlines():
        if line.startswith("p"):
            pid = int(line[1:])
        elif line.startswith("n") and pid in table and table[pid].ppid == 1 and any(inside(line[1:] + "/", f) for f in folders):
            found.add(pid)
    return found


def descendants(table, roots, stop=()):
    children = collections.defaultdict(list)
    for pid, proc in table.items():
        children[proc.ppid].append(pid)
    found, todo = set(), list(roots)
    while todo:
        pid = todo.pop()
        if pid in table and pid not in found and pid not in stop:
            found.add(pid)
            todo += children[pid]
    return found


def find_session(table, guard, session_id):
    if not session_id:
        return None
    option = re.compile(rf"\s--(?:session-id|restore|resume|session)[ =]{re.escape(session_id)}(\s|$)")
    found = {p for p, x in table.items() if session_id in x.command and p not in guard and option.search(x.command)}
    shells_that_started_omp = {table[p].ppid for p in found}
    return min(found - shells_that_started_omp, default=None)


def scope_members(table, unit):
    if MAC:
        return set()
    pattern, found = re.compile(rf"/{re.escape(unit)}(\.r\d+)?\.scope"), set()
    for pid in table:
        with contextlib.suppress(OSError), open(f"/proc/{pid}/cgroup", encoding="utf-8", errors="replace") as f:
            if pattern.search(f.read()):
                found.add(pid)
    return found


def signal_and_wake(pid, sig):
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.kill(pid, sig)
        os.kill(pid, signal.SIGCONT)


def end_processes(find):
    asked = {}
    for sig, wait_s in ((signal.SIGTERM, TERM_WAIT_S), (signal.SIGKILL, KILL_WAIT_S), (signal.SIGKILL, 2)):
        targets = find()
        if not targets:
            break
        asked.update(targets)
        for pid in targets:
            signal_and_wake(pid, sig)
        end = time.time() + wait_s
        while still_alive(targets) and time.time() < end:
            time.sleep(0.2)
    return asked, still_alive(asked)


def tern(*args):
    try:
        r = run(C.tern_path(), *map(str, args), timeout=20)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise OpError(f"Tern does not answer on this machine. Open the Tern app there. ({e})")
    if r.returncode != 0:
        raise OpError(f"Tern refused `{args[0]}`. Check that the Tern app is open on this machine. "
                      f"({(r.stderr or r.stdout).strip()[:300]})")
    if "--json" not in args:
        return r.stdout
    try:
        return json.loads(r.stdout)
    except ValueError:
        raise OpError(f"Tern gave an answer that cannot be read: {r.stdout.strip()[:200]!r}")


def tern_sessions():
    return tern("ls", "--json")["sessions"]


def tern_blocks():
    return [b for s in tern_sessions() for t in s["tabs"] for b in t["blocks"]]


def tern_answers():
    try:
        tern_sessions()
    except OpError:
        return False
    return True


def focused_block():
    shown_tabs = (t for s in tern_sessions() if s.get("shown") for t in s["tabs"] if t.get("shown"))
    return next((b["id"] for t in shown_tabs for b in t["blocks"] if b.get("focused")), None)


def blocks_of(session_id):
    return [b for b in tern_blocks() if session_id and session_id in " ".join(b.get("args") or [])
            and "overdrive-ext.mjs" in " ".join(b["args"])]


def open_block(session, cwd, command, title):
    owner_looks_at = focused_block()
    place = "tab" if any(s["name"] == session for s in tern_sessions()) else "session"
    block = tern("new", place, session, "--json", "--cwd", cwd, "--", *command)["block"]
    with contextlib.suppress(OpError):
        tern("rename", block, title)
        if owner_looks_at and focused_block() == block:
            tern("focus", owner_looks_at)
    with contextlib.suppress(OpError):
        tern("keep-awake", block, "on")
    return block


def close_blocks(session_id, keep=None):
    closed = False
    with contextlib.suppress(OpError):
        for block in blocks_of(session_id):
            if block["id"] != keep:
                tern("close", block["id"])
                closed = True
    return closed


def new_entry():
    return {"sessionId": None, "pid": None, "start": None, "pgid": None, "sid": None, "boot": None, "procs": {},
            "pane": None, "cwd": None, "repo": None, "branch": None, "base": None, "firstOpenedAt": None, "openedAt": None,
            "endedAt": None, "started": False, "shutdown": False, "stopRequested": False, "exited": False, "collected": False}


def is_alive(entry, table):
    return entry["pid"] in table and table[entry["pid"]].start == entry["start"]


def adopt(entry, pid, table, guard):
    proc = table[pid]
    guarded = [table[p] for p in guard if p in table]
    entry.update(pid=pid, start=proc.start, boot=BOOT,
                 pgid=proc.pgid if proc.pgid not in {x.pgid for x in guarded} else None,
                 sid=proc.sid if proc.sid not in {x.sid for x in guarded} else None)
    entry["procs"][pid] = proc.start


def track(entry, table, guard):
    known = {p for p, start in entry["procs"].items() if p in table and table[p].start == start and p not in guard}
    found = set(known)
    same_group = {p for p, x in table.items() if x.pgid == entry["pgid"]}
    same_session = {p for p, x in table.items() if x.sid == entry["sid"]}
    for members in (same_group, same_session):
        number_was_not_reused = bool(members & known)
        if number_was_not_reused:
            found |= members
    entry["procs"] = {p: table[p].start for p in descendants(table, found, guard)}


def is_half_made_worktree(folder):
    if not os.path.exists(os.path.join(folder, ".git")):
        return False
    git_dir = git(folder, "rev-parse", "--absolute-git-dir")
    try:
        with open(os.path.join(git_dir or folder, "locked"), encoding="utf-8") as f:
            return f.read().strip() == "initializing"
    except OSError:
        return False


def any_worktree(repo):
    lines = (git(repo, "worktree", "list", "--porcelain") or "").splitlines()
    folders = [line[len("worktree "):] for line in lines if line.startswith("worktree ")]
    return next((x for x in folders if os.path.exists(os.path.join(x, ".git"))), None)


def add_worktree(repo, folder, branch, base):
    def branch_exists():
        return git(repo, "rev-parse", "--quiet", "--verify", f"refs/heads/{branch}")

    if not branch_exists():
        # twig shares unchanged files with another worktree, but not with --force and not from a bare repository.
        # Without twig or another worktree, git makes a full copy.
        os.makedirs(os.path.dirname(folder), exist_ok=True)
        shared = run("git", "-C", any_worktree(repo) or repo, "twig", "new", "-b", branch, folder, base, timeout=600, env={**os.environ, "PATH": login_path()})
        if shared.returncode == 0:
            return
    must_git(repo, "worktree", "add", "--force", *([folder, branch] if branch_exists() else ["-b", branch, folder, base]))


def emulator_pid(ref):
    port = ref[len("emulator-"):]
    with contextlib.suppress(OSError, subprocess.TimeoutExpired):
        found = run("lsof", "-nP", "-t", f"-iTCP:{port}", "-sTCP:LISTEN", timeout=15).stdout.split()
        return found[0] if found else None
    return None


def created_at(path):
    if MAC:
        return os.stat(path).st_birthtime
    born = run("stat", "-c", "%W", path).stdout.strip()
    file_system_knows = born.isdigit() and born != "0"
    return int(born) if file_system_knows else None


def started_at(start):
    if MAC:
        return calendar.timegm(time.strptime(start, "%a %b %d %H:%M:%S %Y"))
    ticks_since_boot = int(start.partition("@")[0])
    with open("/proc/stat", encoding="ascii") as f:
        booted_at = next(int(line.split()[1]) for line in f if line.startswith("btime "))
    return booted_at + ticks_since_boot / os.sysconf("SC_CLK_TCK")


def age_refusal(made_at, worker_began_at):
    if made_at is None:
        return "this machine cannot tell whether it is older than this worker"
    if made_at < worker_began_at - TIMESTAMP_SLACK_S:
        return "it existed before this worker started"
    return None


def simulator_refusal(ref, worker_began_at):
    if not UDID.fullmatch(ref):
        return "a simulator must be given by its UDID"
    folder = os.path.expanduser(f"~/Library/Developer/CoreSimulator/Devices/{ref.upper()}")
    return age_refusal(created_at(folder), worker_began_at) if os.path.isdir(folder) else None


def remove_simulator(ref):
    run("xcrun", "simctl", "shutdown", ref, timeout=120)
    r = run("xcrun", "simctl", "delete", ref, timeout=120)
    output = (r.stdout + r.stderr).strip()
    already_gone = "invalid device" in output.lower()
    if r.returncode == 0 or already_gone:
        return None
    return f"simctl could not delete it ({output[:120]})"


def temp_roots():
    darwin_user_temp_dir = 65537
    user_temp = os.confstr(darwin_user_temp_dir) if MAC else os.environ.get("TMPDIR", "/tmp")
    roots = [real(p) for p in ("/tmp", user_temp, DERIVED_DATA)]
    return [root for root in roots if not inside(real("~"), root)]


class Node:
    def __init__(self, run_id, out):
        if not NAME.fullmatch(run_id):
            raise SystemExit(f"node: {run_id!r} is not a run name")
        self.run, self.dir, self.out = run_id, C.run_dir(run_id), out
        self.scratch = os.path.join(SCRATCH_ROOT, run_id)
        self.on_owners_mac = os.path.exists(os.path.join(self.dir, "state.db"))
        # The name is short because omp puts sockets in this folder, and macOS allows them about 100 characters.
        self.omp_state = os.path.join(C.HOME, "omp", hashlib.sha256(run_id.encode()).hexdigest()[:8])
        self.workers, self.owned, self.since, self.saved = {}, [], time.time(), None
        self.launching, self.announced, self.offsets, self.reports = set(), {}, {}, {}
        self.exits_in_doubt = {}
        self.cpu, self.ram, self.scope_works, self.commits_work = None, None, None, True
        self.halt, self.jobs, self.begun, self.finished = threading.Event(), set(), False, False
        self.busy = collections.defaultdict(threading.RLock)
        self.out_lock, self.tern_lock = threading.Lock(), threading.Lock()
        self.pump_lock, self.table_lock, self.lock = threading.RLock(), threading.RLock(), threading.RLock()
        os.makedirs(self.dir, exist_ok=True)

    def path(self, *parts):
        return os.path.join(self.dir, *parts)

    def load(self):
        try:
            with open(self.path("node.json"), encoding="utf-8") as f:
                state = json.load(f)
        except (OSError, ValueError):
            self.save()
            return
        self.since, self.owned = state["since"], state["owned"]
        for name, saved in state["workers"].items():
            self.workers[name] = {**new_entry(), **saved, "procs": {int(p): s for p, s in saved["procs"].items()}}

    def save(self):
        with self.lock:
            text = json.dumps({"since": self.since, "workers": self.workers, "owned": self.owned})
            if text != self.saved and not self.finished:
                write_atomic(self.path("node.json"), text)
                self.saved = text

    def entry(self, name):
        if not isinstance(name, str) or not NAME.fullmatch(name):
            raise OpError(f"{name!r} is not a worker name")
        with self.lock:
            return self.workers.setdefault(name, new_entry())

    def take_over_from_older_node(self):
        lock = open(self.path("node.lock"), "a+", encoding="utf-8")
        for sig, wait_s in ((signal.SIGTERM, JOBS_MAY_FINISH_FOR_S + 5), (signal.SIGKILL, 10)):
            if self.try_lock(lock, 0.5):
                break
            self.signal_lock_holder(lock, sig)
            if self.try_lock(lock, wait_s):
                break
        else:
            raise SystemExit("node: another node of this run does not go away")
        lock.truncate(0)
        lock.write(f"{os.getpid()} {proc_start(os.getpid())}")
        lock.flush()
        self.lock_held_while_open = lock

    @staticmethod
    def signal_lock_holder(lock, sig):
        lock.seek(0)
        pid, _, start = lock.read().strip().partition(" ")
        if start and proc_start(pid) == start:
            with contextlib.suppress(ProcessLookupError):
                os.kill(int(pid), sig)

    @staticmethod
    def try_lock(file, wait_s):
        end = time.time() + wait_s
        while True:
            try:
                fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return True
            except BlockingIOError:
                if time.time() >= end:
                    return False
                time.sleep(0.1)

    def send(self, message):
        with self.out_lock, contextlib.suppress(OSError, ValueError):
            self.out.write(json.dumps(message) + "\n")
            self.out.flush()

    def push(self, event, **fields):
        self.send({"ev": event, **fields})

    def refuse(self, number, error):
        self.send({"re": number, "ok": False, "error": error})

    def serve(self, lines):
        for line in lines:
            if line.strip():
                self.handle(line)

    def handle(self, line):
        try:
            request = json.loads(line)
        except ValueError:
            request = None
        if not isinstance(request, dict):
            self.refuse(None, "this line is not a JSON request")
            return
        number, op = request.get("id"), getattr(self, f"op_{request.get('op')}", None)
        if op is None:
            self.refuse(number, f"unknown operation {request.get('op')!r}")
        elif request["op"] in OP_NAMES_ANSWERED_AT_ONCE:
            self.answer(number, op, request)
        else:
            job = threading.Thread(target=self.answer, args=(number, op, request), daemon=True)
            self.jobs.add(job)
            job.start()

    def answer(self, number, op, request):
        try:
            self.send({"re": number, "ok": True, **op(request)})
        except OpError as e:
            self.refuse(number, str(e))
        except Exception as e:
            traceback.print_exc()
            self.refuse(number, f"{type(e).__name__}: {e}")
        if request["op"] == "hello":
            self.begin_watching()
        self.jobs.discard(threading.current_thread())

    def begin_watching(self):
        if self.begun:
            return
        self.begun = True
        for loop in (self.watch_loop, self.host_loop, *([self.mac_cpu_loop] if MAC else [])):
            threading.Thread(target=loop, daemon=True).start()

    def close(self):
        end = time.time() + JOBS_MAY_FINISH_FOR_S
        for job in list(self.jobs):
            job.join(max(0, end - time.time()))
        self.halt.set()
        os._exit(0)

    def watch_loop(self):
        next_scan = 0
        while not self.halt.wait(WATCH_EVERY_S):
            try:
                self.pump_all()
                if time.time() >= next_scan:
                    next_scan = time.time() + SCAN_EVERY_S
                    self.scan()
            except Exception:
                traceback.print_exc()

    def pump_all(self):
        for folder, ending, pump in (("inbox", ".jsonl", self.pump_inbox), ("reports", ".md", self.pump_report)):
            with contextlib.suppress(FileNotFoundError):
                for file in sorted(os.listdir(self.path(folder))):
                    name = file[:-len(ending)]
                    if file.endswith(ending) and NAME.fullmatch(name):
                        pump(name)

    def pump_inbox(self, name):
        with self.pump_lock:
            data, offset = self.complete_new_lines(self.path("inbox", f"{name}.jsonl"), self.offsets.get(name, 0))
            if not data:
                return
            items = json_objects(data)
            for item in items:
                self.note(name, item)
            self.save()
            self.offsets[name] = offset + len(data)
            self.push("inbox", worker=name, items=items, offset=self.offsets[name])

    @staticmethod
    def complete_new_lines(path, offset):
        try:
            size = os.path.getsize(path)
            file_was_replaced = size < offset
            offset = 0 if file_was_replaced else offset
            if size == offset:
                return b"", offset
            with open(path, "rb") as f:
                f.seek(offset)
                data = f.read()
        except FileNotFoundError:
            return b"", offset
        return data[:data.rfind(b"\n") + 1], offset

    def note(self, name, item):
        entry, kind = self.entry(name), item.get("kind")
        if kind == "start":
            entry.update(shutdown=False, endedAt=None)
            belongs_to_this_launch = entry["openedAt"] and (item.get("t") or 0) >= entry["openedAt"] * 1000
            entry["started"] = entry["started"] or bool(belongs_to_this_launch)
        elif kind == "shutdown":
            entry.update(shutdown=True, endedAt=item["t"] / 1000 if item.get("t") else time.time())
        elif kind == "own":
            self.register(name, item)

    def pump_report(self, name, worker_has_ended=False):
        path = self.path("reports", f"{name}.md")
        with self.pump_lock, contextlib.suppress(FileNotFoundError):
            stat = os.stat(path)
            seen, pushed = self.reports.get(name, (None, None))
            now = (stat.st_mtime_ns, stat.st_size)
            is_fully_written = worker_has_ended or now == seen
            if now != pushed and is_fully_written:
                with open(path, encoding="utf-8", errors="replace") as f:
                    self.push("report", worker=name, text=f.read())
                pushed = now
            self.reports[name] = (now, pushed)

    def omp_state_setting(self):
        return f"PI_CONFIG_DIR={os.path.relpath(self.omp_state, real('~'))}"

    def own_omp_helpers(self, table):
        if self.on_owners_mac:
            return set()
        return {p for p in started_with(table, self.omp_state_setting()) if HELPER_OF_ALL_OMP_SESSIONS.search(table[p].command)}

    def guard(self, table, may_end=()):
        tern_pids = {p for p, x in table.items() if TERN_COMMAND.match(x.command)}
        daemon = re.compile(rf"(^|[\s/])daemon\.py\s+{re.escape(self.run)}(\s|$)")
        shared = [p for p, x in table.items()
                  if p not in may_end and (HELPER_OF_ALL_OMP_SESSIONS.search(x.command) or daemon.search(x.command))]
        return {1} | tern_pids | descendants(table, shared, tern_pids) | self.own_ancestry(table)

    @staticmethod
    def own_ancestry(table):
        found, pid = set(), os.getpid()
        while pid in table and pid > 1:
            found.add(pid)
            pid = table[pid].ppid
        return found

    def scan(self):
        came, went = [], []
        with self.table_lock:
            table = processes()
            guard = self.guard(table)
            with self.lock:
                for name, entry in self.workers.items():
                    change = self.look_at(name, entry, table, guard)
                    if change == "came":
                        came.append((name, entry["pid"], entry["start"]))
                    elif change == "went":
                        went.append(name)
            self.save()
        for name, pid, start in came:
            self.push("alive", worker=name, pid=pid, start=start)
        for name in went:
            self.tell_exit(name)

    def look_at(self, name, entry, table, guard):
        if entry["exited"] and not entry["procs"]:
            return None
        is_watched = not entry["exited"] and name not in self.launching
        running = is_alive(entry, table)
        if is_watched and not running:
            pid = find_session(table, guard, entry["sessionId"])
            if pid:
                adopt(entry, pid, table, guard)
                running = True
        if running and entry["pid"] not in entry["procs"]:
            adopt(entry, entry["pid"], table, guard)
        track(entry, table, guard)
        if not is_watched:
            return None
        if running:
            return self.announce_once(name, entry)
        never_came = entry["openedAt"] and time.time() - entry["openedAt"] > SESSION_MUST_APPEAR_WITHIN_S
        if entry["pid"] or entry["started"] or never_came:
            entry.update(exited=True, endedAt=entry["endedAt"] or time.time())
            return "went"
        return None

    def announce_once(self, name, entry):
        identity = (entry["pid"], entry["start"])
        if self.announced.get(name) == identity:
            return None
        self.announced[name] = identity
        return "came"

    def tell_exit(self, name):
        self.pump_inbox(name)
        self.pump_report(name, worker_has_ended=True)
        entry = self.workers[name]
        machine_restarted = entry["boot"] not in (None, BOOT)
        ended_in_order = entry["shutdown"] and not machine_restarted
        if entry["stopRequested"] or not ended_in_order:
            self.push("exit", worker=name, asked=entry["stopRequested"])
            return
        doubt = self.exits_in_doubt[name] = object()
        threading.Thread(target=self.settle_exit, args=(name, doubt), daemon=True).start()

    def settle_exit(self, name, doubt):
        self.halt.wait(ENDS_TOGETHER_WITHIN_S)
        closed_by_hand = not self.others_ended_with(name) and tern_answers()
        with self.lock:
            is_still_open_question = self.exits_in_doubt.get(name) is doubt
            if is_still_open_question:
                del self.exits_in_doubt[name]
                asked = self.workers[name]["stopRequested"] or closed_by_hand
        if is_still_open_question:
            self.push("exit", worker=name, asked=asked)

    def others_ended_with(self, name):
        with self.lock:
            ended_at = self.workers[name]["endedAt"]
            others = [e["endedAt"] for other, e in self.workers.items() if other != name and e["endedAt"] and not e["stopRequested"]]
        return any(abs(at - ended_at) <= ENDS_TOGETHER_WITHIN_S for at in others)

    def mac_cpu_loop(self):
        while not self.halt.is_set():
            try:
                self.follow_iostat()
            except OSError:
                traceback.print_exc()
            self.cpu = min(1, os.getloadavg()[0] / os.cpu_count())
            self.halt.wait(HOST_EVERY_S)

    def follow_iostat(self):
        command = ["/usr/sbin/iostat", "-n", "0", "-w", str(HOST_EVERY_S)]
        with subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True) as child:
            average_since_boot_was_read = False
            for line in child.stdout:
                numbers = line.split()
                if len(numbers) == 6 and numbers[2].isdigit():
                    if average_since_boot_was_read:
                        self.cpu = 1 - int(numbers[2]) / 100
                    average_since_boot_was_read = True
                if self.halt.is_set():
                    child.kill()

    def host_loop(self):
        ticks, look_again_at = None, 0
        while not self.halt.is_set():
            try:
                if time.time() >= look_again_at:
                    signs_nothing_here = not self.on_owners_mac
                    self.commits_work, look_again_at = signs_nothing_here or can_commit(), time.time() + COMMIT_CHECK_EVERY_S
                if not MAC:
                    ticks = self.read_linux_cpu(ticks)
                self.read_ram()
                if self.cpu is not None and self.ram is not None:
                    self.push("host", **self.host_numbers())
            except Exception:
                traceback.print_exc()
            self.halt.wait(HOST_EVERY_S)

    def read_linux_cpu(self, before):
        with open("/proc/stat", encoding="ascii") as f:
            user, nice, system, idle, iowait, irq, softirq, steal = (int(x) for x in f.readline().split()[1:9])
        unused = idle + iowait
        total = unused + user + nice + system + irq + softirq + steal
        if before and total > before[0]:
            self.cpu = 1 - (unused - before[1]) / (total - before[0])
        return total, unused

    def read_ram(self):
        if MAC:
            free = re.search(r"free percentage:\s*(\d+)%", run("/usr/bin/memory_pressure", "-Q", timeout=5).stdout)
            self.ram = 1 - int(free.group(1)) / 100 if free else self.ram
            return
        with open("/proc/meminfo", encoding="ascii") as f:
            info = {line.split(":")[0]: int(line.split()[1]) for line in f}
        self.ram = 1 - info["MemAvailable"] / info["MemTotal"]

    def host_numbers(self):
        disk = shutil.disk_usage(C.HOME)
        with self.lock:
            workers = sum(1 for name, e in self.workers.items() if name in self.announced and not e["exited"])
        return {"cpu": round(self.cpu, 3), "ram": round(self.ram, 3), "disk": round(1 - disk.free / disk.total, 3),
                "cores": os.cpu_count(), "load": round(os.getloadavg()[0], 2),
                "ramGB": round(os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / 2**30, 1),
                "freeGB": round(disk.free / 1e9, 1), "workers": workers, "canCommit": self.commits_work}

    def op_hello(self, m):
        with self.pump_lock, self.lock:
            self.offsets = {name: int(offset or 0) for name, offset in (m.get("offsets") or {}).items()}
            self.reports.clear()
            self.announced.clear()
            self.exits_in_doubt.clear()
            for name, seen in (m.get("workers") or {}).items():
                entry = self.entry(name)
                entry["exited"] = False
                if seen and not entry["pid"]:
                    entry.update(pid=int(seen["pid"]), start=seen["start"])
            self.save()
        return {"home": C.HOME, "code": C.SKILL, "user": pwd.getpwuid(os.getuid()).pw_name, "os": sys.platform}

    def op_say(self, m):
        self.entry(m["worker"])
        os.makedirs(self.path("sends"), exist_ok=True)
        path = self.path("sends", f"{m['worker']}.jsonl")
        with contextlib.suppress(FileNotFoundError), open(path, "rb") as f:
            already_sent = any(x.get("id") == m["id"] for x in json_objects(f.read()))
            if already_sent:
                return {}
        append_line(path, {"type": "say", "id": m["id"], "text": m["text"]})
        return {}

    def op_ctl(self, m):
        write_atomic(self.path("ctl.json"), json.dumps(m["data"]))
        return {}

    def op_stop(self, m):
        name = m["worker"]
        entry = self.entry(name)
        with self.busy[name]:
            entry["stopRequested"] = True
            self.save()
            os.makedirs(self.path("sends"), exist_ok=True)
            append_line(self.path("sends", f"{name}.jsonl"), {"type": "stop", "id": uuid.uuid4().hex, "text": ""})
            end = time.time() + float(m.get("grace") or 0)
            while self.may_still_run(entry) and time.time() < end:
                time.sleep(0.5)
            if self.may_still_run(entry):
                end_processes(lambda: self.worker_processes(name))
                self.scan()
        return {}

    def may_still_run(self, entry):
        self.scan()
        return not entry["exited"] and bool(entry["pid"] or entry["openedAt"])

    def op_repo(self, m):
        path = self.path("repo.git")
        with self.busy["repo.git"]:
            if not os.path.exists(os.path.join(path, "HEAD")):
                must_git(self.dir, "init", "--quiet", "--bare", path)
        return {"path": path}

    def op_launch(self, m):
        doc = m["worker"]
        name, session_id = doc["name"], doc["sessionId"]
        entry = self.entry(name)
        with self.busy[name]:
            if self.find_live(entry, session_id):
                entry["pane"] = entry["pane"] or next((b["id"] for b in blocks_of(session_id) if b.get("exited") is None), None)
                self.save()
                return {"pane": entry["pane"], "cwd": entry["cwd"] or doc.get("cwd"), "baseSha": entry["base"]}
            self.launching.add(name)
            try:
                return self.launch(m, doc, name, entry)
            except BaseException:
                entry["exited"] = True
                self.save()
                raise
            finally:
                self.launching.discard(name)

    def find_live(self, entry, session_id):
        while True:
            if self.adopt_session(entry, session_id):
                return True
            has_come_and_gone = entry["started"] or entry["pid"] or entry["exited"]
            opened_a_moment_ago = entry["openedAt"] and 0 <= time.time() - entry["openedAt"] < 15
            if has_come_and_gone or not opened_a_moment_ago:
                return False
            time.sleep(0.5)

    def adopt_session(self, entry, session_id):
        with self.table_lock:
            table = processes()
            guard = self.guard(table)
            pid = find_session(table, guard, session_id)
            if pid:
                with self.lock:
                    entry.update(sessionId=session_id, exited=False)
                    adopt(entry, pid, table, guard)
            return bool(pid)

    def launch(self, m, doc, name, entry):
        for folder in ("inbox", "sends", "reports", "briefs", os.path.join("sessions", name)):
            os.makedirs(self.path(folder), exist_ok=True)
        os.makedirs(os.path.join(self.scratch, name), mode=0o700, exist_ok=True)
        if not self.on_owners_mac:
            self.make_omp_state()
        cwd = self.make_workspace(m, doc, name, entry)
        if m.get("brief"):
            write_atomic(self.path("briefs", f"{name}.md"), m["brief"])
        title = m.get("title") or doc.get("title") or name
        command = self.command(m, doc, name, entry, cwd, title)
        old_session = entry["sessionId"]
        with self.lock:
            now = time.time()
            self.exits_in_doubt.pop(name, None)
            entry.update(sessionId=doc["sessionId"], pid=None, start=None, pgid=None, sid=None, boot=BOOT, cwd=cwd, pane=None,
                         firstOpenedAt=entry["firstOpenedAt"] or now, openedAt=now, endedAt=None, started=False, shutdown=False,
                         stopRequested=False, exited=False, collected=False)
            self.save()
        with self.tern_lock:
            entry["pane"] = open_block(m.get("session") or self.run, cwd, command, title)
        self.save()
        close_blocks(old_session, keep=entry["pane"])
        return {"pane": entry["pane"], "cwd": cwd, "baseSha": entry["base"]}

    def make_omp_state(self):
        os.makedirs(os.path.join(self.omp_state, "agent"), mode=0o700, exist_ok=True)
        for name in SHARED_OMP_FILES:
            source = os.path.join(real("~/.omp"), name)
            if os.path.exists(source):
                with contextlib.suppress(FileExistsError):
                    os.symlink(source, os.path.join(self.omp_state, name))

    def make_workspace(self, m, doc, name, entry):
        folder, repo = self.path("wt", name), m.get("repo")
        if repo and doc.get("useRepo") is not False:
            return self.make_worktree(folder, repo, m.get("baseSha"), doc.get("branch") or f"od/{self.run}/{name}", entry)
        owners_folder = doc.get("cwd")
        if self.on_owners_mac and owners_folder and os.path.isdir(owners_folder):
            return owners_folder
        os.makedirs(folder, exist_ok=True)
        return folder

    @staticmethod
    def make_worktree(folder, repo, base_sha, branch, entry):
        base = must_git(repo, "rev-parse", "--verify", f"{base_sha or 'HEAD'}^{{commit}}")
        entry.update(repo=repo, branch=branch, base=entry["base"] or base)
        if is_half_made_worktree(folder):
            must_git(repo, "worktree", "remove", "--force", "--force", folder)
        if not os.path.exists(os.path.join(folder, ".git")):
            add_worktree(repo, folder, branch, base)
        return folder

    def command(self, m, doc, name, entry, cwd, title):
        sessions, session_id = self.path("sessions", name), doc["sessionId"]
        saved = glob.glob(os.path.join(glob.escape(sessions), "**", f"*{session_id}.jsonl"), recursive=True)
        go_on = bool(m.get("resume") and saved)
        is_orchestrator = doc.get("role") == C.ORCHESTRATOR
        tools = ["--tools", ORCHESTRATOR_TOOLS] if is_orchestrator else []
        own_overlay = ["--config", f"{C.SKILL}/overlay-orchestrator.yml"] if is_orchestrator else []
        first_prompt = [] if go_on else ["--", FIRST_PROMPT.format(brief=self.path("briefs", f"{name}.md"))]
        env = self.worker_env(m, doc, name, entry, title)
        return [*self.scope_prefix(name), "/usr/bin/env", *(f"{key}={value}" for key, value in env.items()),
                omp_path(), "--cwd", cwd, "--model", doc["model"], "--session-dir", sessions,
                "--restore" if go_on else "--session-id", session_id,
                "--auto-approve", "--config", f"{C.SKILL}/overlay.yml", *own_overlay,
                "-e", f"{C.SKILL}/ext/overdrive-ext.mjs", *tools, *first_prompt]

    def worker_env(self, m, doc, name, entry, title):
        pstack = os.path.join(C.SKILL, "pstack")
        if self.on_owners_mac:
            pstack = os.path.join(os.path.dirname(C.SKILL), "pstack")
        path = ":".join([f"{C.SKILL}/bin", *(m.get("path") or []), login_path()])
        env = {**(m.get("env") or {}), "PATH": path, "OD_RUN": self.run, "OD_DIR": self.dir, "OD_WORKER": name,
               "OD_ROLE": doc.get("role") or "worker", "OD_MODEL": doc["model"], "OD_REPORT": self.path("reports", f"{name}.md"),
               "OD_TITLE": title, "OD_PSTACK": pstack, "TMPDIR": os.path.join(self.scratch, name)}
        who = m.get("git") or {}
        for key, value in (("NAME", who.get("name")), ("EMAIL", who.get("email"))):
            if value:
                env[f"GIT_AUTHOR_{key}"] = env[f"GIT_COMMITTER_{key}"] = value
        if self.on_owners_mac and m.get("repo"):
            env["OD_REPO"] = m["repo"]
        if not self.on_owners_mac:
            # The commits carry the owner's name, so the signing key of another machine must not sign them.
            env.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="commit.gpgsign", GIT_CONFIG_VALUE_0="false")
            env.update([self.omp_state_setting().split("=", 1)])
        if entry["branch"]:
            env.update(OD_BRANCH=entry["branch"], OD_BASE=entry["base"])
        if doc.get("docs") is True:
            env["OD_DOCS"] = "1"
        if doc.get("bug") is True:
            env["OD_BUG"] = "1"
        return env

    def scope_prefix(self, name):
        if not self.can_use_scopes():
            return []
        unit = f"od-{self.run}-{name}"
        crashed_session_left_something = scope_members(processes(), unit)
        if crashed_session_left_something:
            unit += f".r{int(time.time())}"
        return ["systemd-run", "--user", "--scope", "--collect", "--quiet", f"--unit={unit}"]

    def can_use_scopes(self):
        if self.scope_works is None:
            self.scope_works = False
            with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                probe = ("systemd-run", "--user", "--scope", "--collect", "--quiet", "true")
                self.scope_works = not MAC and run(*probe, timeout=15).returncode == 0
        return self.scope_works

    def op_collect(self, m):
        entry, folder = self.entry(m["worker"]), self.path("wt", m["worker"])
        if not os.path.exists(os.path.join(folder, ".git")):
            return {"head": None, "ahead": 0, "dirty": False}
        if not entry["base"]:
            raise OpError(f"the commit {m['worker']} started from is not known on this machine")
        return {"head": must_git(folder, "rev-parse", "HEAD"),
                "ahead": int(must_git(folder, "rev-list", "--count", f"{entry['base']}..HEAD")),
                "dirty": bool(must_git(folder, "status", "--porcelain"))}

    def register(self, name, item):
        kind, ref = item.get("what"), str(item.get("ref"))
        if kind in PID_KINDS:
            record = self.process_record(kind, ref, item)
            if not record:
                self.push("owned", worker=name, kind=kind, ref=ref, state="removed", note="it had already ended")
                return
        else:
            ref = real(ref) if kind in FOLDER_KINDS else ref
            if ref == real(self.path("wt", name)):
                return
            record = {"kind": kind, "ref": ref}
        record["worker"] = name
        with self.lock:
            if record not in self.owned:
                self.owned.append(record)
        self.push("owned", worker=name, kind=kind, ref=ref, state="open", note="")

    @staticmethod
    def process_record(kind, ref, item):
        pid, given = emulator_pid(ref) if ref.startswith("emulator-") else ref, item.get("start")
        start = proc_start(pid)
        if not start or (given and given != start):
            return None
        read_late = time.time() * 1000 - (item.get("t") or 0) > 30000
        return {"kind": kind, "ref": ref, "pid": int(pid), "start": None if read_late and not given else start}

    def reach(self, seeds, worker=None):
        with self.table_lock:
            table = processes()
            helpers_that_end = set() if worker else self.own_omp_helpers(table)
            guard, tags = self.guard(table, helpers_that_end), read_tags(table)
            foreign = {p for p, (run_id, name) in tags.items() if run_id != self.run or (worker and name not in ("", worker))}
            return {p: table[p] for p in descendants(table, seeds(table, tags, guard), guard | foreign)}

    def worker_processes(self, name):
        def seeds(table, tags, guard):
            entry = self.entry(name)
            with self.lock:
                track(entry, table, guard)
                tracked = set(entry["procs"])
            tagged = {p for p, tag in tags.items() if tag == (self.run, name)}
            session = find_session(table, guard, entry["sessionId"])
            detached = orphans_working_in(table, self.path("wt", name), os.path.join(self.scratch, name))
            return tracked | tagged | detached | scope_members(table, f"od-{self.run}-{name}") | ({session} if session else set())
        return self.reach(seeds, name)

    def run_leftovers(self):
        def seeds(table, tags, guard):
            tagged = {p for p, (run_id, worker) in tags.items() if run_id == self.run and worker}
            return tagged | self.own_omp_helpers(table) | orphans_working_in(table, self.path("wt"), self.scratch)
        return self.reach(seeds)

    def op_clean(self, m):
        name = m["worker"]
        entry = self.entry(name)
        with self.busy[name]:
            with self.lock:
                entry["stopRequested"] = True
                entry["collected"] = entry["collected"] or bool(m.get("collected"))
            return self.clean(name, entry)

    def clean(self, name, entry):
        removed, kept, freed = [], [], 0
        self.end_and_tell(lambda: self.worker_processes(name), f"processes of {name}", removed, kept)
        self.scan()
        steps = [(f"{x['kind']} {x['ref']}", lambda x=x: self.clean_owned(x, entry)) for x in self.owned if x["worker"] == name]
        scratch, workspace = os.path.join(self.scratch, name), self.path("wt", name)
        if close_blocks(entry["sessionId"]):
            removed.append(f"the Tern tab of {name}")
        if os.path.isdir(scratch):
            steps.append((f"scratch folder {scratch}", lambda: self.remove_scratch(scratch)))
        if os.path.isdir(workspace):
            steps.append((f"folder {workspace}", lambda: self.remove_workspace(workspace, entry)))
        for text, step in steps:
            size, why_kept = step()
            freed += size
            if why_kept:
                kept.append(f"{text}: {why_kept}")
            else:
                removed.append(text)
        self.save()
        return {"removed": removed, "kept": kept, "freedMB": round(freed / 1e6)}

    @staticmethod
    def end_and_tell(find, title, removed, kept):
        asked, stuck = end_processes(find)
        ended = len(asked) - len(stuck)
        if ended:
            removed.append(f"{title}: {ended}")
        kept += [f"process {pid}: it did not end ({proc.command[:80]})" for pid, proc in stuck.items()]

    def clean_owned(self, record, entry):
        try:
            size, why_kept = self.remove_owned(record, entry)
        except Exception as e:
            size, why_kept = 0, f"it could not be removed ({e})"
        if not why_kept:
            with self.lock:
                self.owned.remove(record)
        self.push("owned", worker=record["worker"], kind=record["kind"], ref=record["ref"],
                  state="kept" if why_kept else "removed", note=why_kept or "")
        return size, why_kept

    def remove_scratch(self, scratch):
        if self.holds_kept_things(scratch):
            return 0, "something in it had to stay"
        size = disk_bytes(scratch)
        return (size, None) if remove_tree(scratch) else (0, "it could not be removed completely")

    def holds_kept_things(self, folder):
        refs = [x["ref"] for x in self.owned if x["kind"] in FOLDER_KINDS]
        return any(inside(ref, real(folder)) and os.path.exists(ref) for ref in refs)

    def remove_workspace(self, folder, entry):
        if not os.path.exists(os.path.join(folder, ".git")):
            if os.listdir(folder):
                return 0, "it holds files that are in no repository"
            os.rmdir(folder)
            return 0, None
        repo = git(folder, "rev-parse", "--git-common-dir")
        if repo is None:
            return 0, "git cannot read it"
        repo = real(os.path.join(folder, repo))
        repo_goes_at_finish = repo == real(self.path("repo.git"))
        why_kept = self.unsaved_work(folder, entry)
        if not why_kept and repo_goes_at_finish and self.has_stash(folder, entry["branch"]):
            why_kept = "it has a git stash"
        if why_kept:
            return 0, why_kept
        size = disk_bytes(folder)
        if git(repo, "worktree", "remove", folder) is None:
            return 0, "git refused to remove it"
        if repo_goes_at_finish and entry["branch"]:
            git(repo, "branch", "-D", entry["branch"])
        return size, None

    def has_stash(self, folder, branch):
        for title in must_git(folder, "stash", "list", "--format=%gs").splitlines():
            named = re.match(r"(?:WIP on|On) (\S+): ", title)
            made_on = named.group(1) if named else branch
            is_another_workers = made_on != branch and made_on.startswith(f"od/{self.run}/")
            if not is_another_workers:
                return True
        return False

    @staticmethod
    def unsaved_work(folder, entry):
        changes, head = git(folder, "status", "--porcelain"), git(folder, "rev-parse", "HEAD")
        if changes is None or head is None:
            return "git cannot read it"
        if changes:
            return "it has uncommitted changes"
        has_no_commits = entry["base"] and git(folder, "rev-list", "--count", f"{entry['base']}..HEAD") == "0"
        if has_no_commits:
            return None
        if not entry["collected"]:
            return "its commits were not collected yet"
        if head != git(folder, "rev-parse", f"refs/heads/{entry['branch']}"):
            return "it has commits that are not on its own branch"
        return None

    def remove_owned(self, record, entry):
        kind, ref, worker_began_at = record["kind"], record["ref"], entry["firstOpenedAt"] or self.since
        if kind == "simulator":
            return 0, simulator_refusal(ref, worker_began_at) or remove_simulator(ref)
        if kind in PID_KINDS:
            return 0, self.end_owned_process(record, worker_began_at)
        if kind not in FOLDER_KINDS:
            return 0, "this kind of thing is not known"
        if not os.path.lexists(ref):
            return 0, None
        if kind == "worktree":
            return self.remove_owned_worktree(ref, record["worker"], entry)
        why_kept = self.path_refusal(ref, record["worker"]) or age_refusal(created_at(ref), worker_began_at)
        if why_kept:
            return 0, why_kept
        size = disk_bytes(ref)
        remove_path(ref)
        return (size, None) if not os.path.exists(ref) else (0, "it could not be removed completely")

    def end_owned_process(self, record, worker_began_at):
        pid, start = record["pid"], record["start"]
        if not start:
            return UNSURE_PROCESS
        if proc_start(pid) != start:
            return None
        too_old = age_refusal(started_at(start), worker_began_at)
        if too_old:
            return too_old

        def seeds(table, tags, guard):
            return {pid} if pid in table and table[pid].start == start else set()

        end_processes(lambda: self.reach(seeds, record["worker"]))
        return "it is protected, belongs to someone else or did not end" if proc_start(pid) == start else None

    def path_refusal(self, path, worker):
        path = real(path)
        if not any(inside(path, root) for root in temp_roots()):
            return "it is outside /tmp, $TMPDIR and Xcode's DerivedData"
        in_own_scratch = inside(path, real(os.path.join(self.scratch, worker)))
        for ours in (C.HOME, C.SKILL, real(SCRATCH_ROOT)):
            overlaps = path == ours or inside(path, ours) or inside(ours, path)
            if overlaps and not in_own_scratch:
                return "overdrive or another worker keeps files there"
        if git(path if os.path.isdir(path) else os.path.dirname(path), "rev-parse", "--git-dir") is not None:
            return "it is a git checkout, or part of one"
        return None

    def remove_owned_worktree(self, path, worker, entry):
        why_kept = self.worktree_refusal(path, worker) or self.unpushed_work(path, entry["base"])
        if why_kept:
            return 0, why_kept
        repo = os.path.join(path, must_git(path, "rev-parse", "--git-common-dir"))
        size = disk_bytes(path)
        if git(repo, "worktree", "remove", path) is None:
            return 0, "git refused to remove it"
        return size, None

    def worktree_refusal(self, path, worker):
        for ours in (C.HOME, C.SKILL):
            if (path == ours or inside(path, ours)) and not inside(path, real(self.path("wt", worker))):
                return "overdrive or another worker keeps files there"
        if not os.path.isdir(path):
            return "it is not a folder"
        top, git_dir, common = (git(path, "rev-parse", option) for option in ("--show-toplevel", "--absolute-git-dir", "--git-common-dir"))
        if not (top and git_dir and common):
            return "git cannot read it"
        if real(top) != path:
            return "it is not the top folder of a worktree"
        if real(git_dir) == real(os.path.join(path, common)):
            return "it is a main checkout"
        made_at = os.stat(os.path.join(git_dir, "commondir")).st_mtime
        if made_at < self.since - 1:
            return "it existed before this run"
        return None

    @staticmethod
    def unpushed_work(path, base):
        base_is_known_there = base and git(path, "cat-file", "-e", base) is not None
        saved_elsewhere = ["--remotes", *([base] if base_is_known_there else [])]
        for text, args in (("it has uncommitted changes", ("status", "--porcelain")),
                           ("it has commits that were not collected or pushed",
                            ("log", "HEAD", "--not", *saved_elsewhere, "--oneline", "-1"))):
            output = git(path, *args)
            if output is None:
                return f"git {args[0]} failed there"
            if output:
                return text
        return None

    def op_finish(self, m):
        names = set(self.workers)
        for folder in (self.path("wt"), self.scratch):
            if os.path.isdir(folder):
                names |= {n for n in os.listdir(folder) if NAME.fullmatch(n)}
        removed, kept = [], []
        for name in sorted(names):
            result = self.op_clean({"worker": name})
            removed += result["removed"]
            kept += result["kept"]
        self.end_and_tell(self.run_leftovers, "other processes of this run", removed, kept)
        if os.path.isdir(self.scratch) and not self.holds_kept_things(self.scratch):
            remove_tree(self.scratch)
        for folder in build_folders_of(self.path("wt")):
            (removed if remove_tree(folder) else kept).append(f"Xcode build folder {folder}")
        if not self.on_owners_mac and os.path.isdir(self.omp_state):
            text = f"omp's records of this run in {self.omp_state}"
            if remove_tree(self.omp_state):
                removed.append(text)
            else:
                kept.append(f"{text}: they could not be removed completely")
        if not self.on_owners_mac and inside(real(self.dir), real(C.RUNS)):
            worktrees = self.worktrees_of_own_repo()
            self.remove_run_folder(keep_repo=bool(worktrees))
            removed.append(f"the run's files in {self.dir}")
            if worktrees:
                kept.append(f"repository {self.path('repo.git')}: these worktrees need it: {', '.join(worktrees)}")
        return {"removed": removed, "kept": kept}

    def worktrees_of_own_repo(self):
        repo = self.path("repo.git")
        if not os.path.exists(os.path.join(repo, "HEAD")):
            return []
        listed = git(repo, "worktree", "list", "--porcelain")
        if listed is None:
            return ["git could not list them"]
        folders = [line[len("worktree "):] for line in listed.splitlines() if line.startswith("worktree ")]
        return [folder for folder in folders if real(folder) != real(repo)]

    def remove_run_folder(self, keep_repo):
        with self.pump_lock, self.lock:
            self.finished = True
            worktrees = self.path("wt")
            some_worktree_stays = os.path.isdir(worktrees) and os.listdir(worktrees)
            needed = [item for item, stays in (("wt", some_worktree_stays), ("repo.git", keep_repo)) if stays]
            for item in os.listdir(self.dir):
                if item not in needed:
                    remove_path(self.path(item))
            if not needed:
                remove_tree(self.dir)

    def op_check(self, m):
        checks = [("Disk space", self.check_disk), ("Memory", self.check_ram), ("omp", self.check_omp),
                  ("Tern", self.check_tern), ("Model logins", self.check_logins), ("Power", self.check_power)]
        if not m.get("remote"):
            checks.append(("Commits", self.check_commits))
        if MAC:
            checks += [("Keychain", self.check_keychain), ("Stays awake", self.check_awake)]
        if m.get("ios"):
            checks.append(("iPhone", self.check_iphone))
        with concurrent.futures.ThreadPoolExecutor(len(checks)) as pool:
            return {"items": list(pool.map(self.check_item, checks))}

    @staticmethod
    def check_item(check):
        name, look = check
        try:
            ok, text = look()
        except Exception as e:
            ok, text = False, f"This could not be checked: {e}"
        return {"name": name, "ok": ok, "text": text}

    @staticmethod
    def check_disk():
        free = shutil.disk_usage(C.HOME).free / 1e9
        if free > 20:
            return True, f"{free:.0f} GB free."
        return False, f"Only {free:.0f} GB free. Make room until more than 20 GB are free."

    def check_ram(self):
        if self.ram is None:
            self.read_ram()
        used = f"{self.ram * 100:.0f}% of the memory is in use."
        if self.ram < 0.85:
            return True, used
        return False, f"{used} Close large apps, or this machine gets few workers."

    @staticmethod
    def check_omp():
        if not os.path.exists(omp_path()):
            return False, f"omp is not installed at {omp_path()}. Install it there."
        r = run_omp("--version")
        if r.returncode != 0:
            return False, f"omp does not start: {r.stderr.strip()[:200]}. Run `omp` there and fix what it says."
        return True, f"{r.stdout.strip()[:60]} works."

    @staticmethod
    def check_tern():
        if not os.path.exists(C.tern_path()):
            return False, f"Tern is not installed at {C.tern_path()}. Install the Tern app there."
        try:
            tern_sessions()
        except OpError as e:
            return False, str(e)
        return True, "Tern answers."

    @staticmethod
    def check_logins():
        try:
            reports = json.loads(run_omp("usage", "--json", timeout=90).stdout)["reports"]
            providers = sorted({x["provider"] for x in reports})
        except (ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
            providers = []
        if providers:
            return True, f"Logged in to {', '.join(providers)}."
        if run_omp("models").returncode == 0:
            return True, "omp lists its models, but could not read their limits."
        return False, "omp cannot use any model. Run `omp` there and log in with /login."

    @staticmethod
    def check_power():
        if MAC:
            plugged_in = "'AC Power'" in run("/usr/bin/pmset", "-g", "batt").stdout
        else:
            chargers = []
            for path in glob.glob("/sys/class/power_supply/*/online"):
                with open(path, encoding="ascii") as f:
                    chargers.append(f.read().strip())
            plugged_in = not chargers or "1" in chargers
        return plugged_in, "On mains power." if plugged_in else "It runs on battery. Plug in the charger."

    @staticmethod
    def check_commits():
        if can_commit():
            return True, "Git can commit without asking."
        return False, ("Git signs every commit with a GPG key that asks for its passphrase, so code is written on the other machines. "
                       "To use this one too, sign something once there: `echo ok | gpg --clearsign`.")

    @staticmethod
    def check_keychain():
        path = os.path.expanduser("~/Library/Keychains/login.keychain-db")
        if run("/usr/bin/security", "show-keychain-info", path, timeout=15).returncode == 0:
            return True, "The login keychain is unlocked."
        return False, "The login keychain is locked, so logins and signing fail. Run `security unlock-keychain` on that Mac."

    @staticmethod
    def check_awake():
        sleep_is_off = re.search(r"SleepDisabled\s+1", run("/usr/bin/pmset", "-g").stdout)
        lets_go_by_itself = re.compile(r"\(powerd\)|omp agent session")
        holders = [x for x in run("/usr/bin/pmset", "-g", "assertions").stdout.splitlines()
                   if re.search(r"pid \d+\(.*(PreventUserIdleSystemSleep|PreventSystemSleep) named", x)
                   and not lets_go_by_itself.search(x)]
        if not sleep_is_off and not holders:
            return False, "Nothing keeps this Mac awake. Run `caffeinate -is` in a Tern tab there, and leave the lid open."
        lid = run("/usr/sbin/ioreg", "-r", "-k", "AppleClamshellState", "-d", "1").stdout
        closing_the_lid_sleeps = '"AppleClamshellCausesSleep" = Yes' in lid
        return True, "It stays awake while the lid is open. Leave it open." if closing_the_lid_sleeps else "It stays awake."

    @staticmethod
    def check_iphone():
        phones = [x for x in devicectl("list", "devices").get("devices", []) if is_paired_iphone(x)]
        if not phones:
            return False, "No iPhone is paired with this Mac. Connect it by cable and tap Trust on the phone."
        reachable = [x for x in phones if x["connectionProperties"].get("tunnelState") != "unavailable"]
        if not reachable:
            return False, "The iPhone cannot be reached. Connect it by cable, or put it on the same Wi-Fi, and unlock it."
        for phone in reachable:
            state = devicectl("device", "info", "lockState", "--device", phone["identifier"])
            if state.get("passcodeRequired") is False:
                return True, f"{phone['deviceProperties'].get('name', 'The iPhone')} is reachable and unlocked."
        return False, "The iPhone is locked. Unlock it and set Auto-Lock to Never for the night."


def can_commit():
    def setting(name, *more):
        return git(os.path.expanduser("~"), "config", *more, "--get", name) or ""
    signs_with_gpg = setting("commit.gpgsign", "--type=bool") == "true" and setting("gpg.format") in ("", "openpgp")
    if not signs_with_gpg:
        return True
    key = setting("user.signingkey")
    probe = [setting("gpg.program") or "gpg", "--batch", "--no-tty", "--pinentry-mode", "error", *(["-u", key] if key else []),
             "--output", os.devnull, "--yes", "--sign", os.devnull]
    try:
        return run(*probe, timeout=15).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def devicectl(*args):
    with tempfile.TemporaryDirectory() as folder:
        path = os.path.join(folder, "answer.json")
        run("xcrun", "devicectl", *args, "--json-output", path)
        with open(path, encoding="utf-8") as f:
            return json.load(f).get("result") or {}


def is_paired_iphone(device):
    hardware, link = device.get("hardwareProperties", {}), device.get("connectionProperties", {})
    is_simulator = hardware.get("reality") == "simulated" or link.get("transportType") == "sameMachine"
    return hardware.get("deviceType") == "iPhone" and link.get("pairingState") == "paired" and not is_simulator


def forget_tags_of_the_session_that_started_us():
    for key in list(os.environ):
        if key.startswith("OD_") and key not in ("OD_TERN", "OD_OMP"):
            del os.environ[key]


def take_stdout_for_the_protocol():
    out = os.fdopen(os.dup(1), "w", encoding="utf-8")
    os.dup2(2, 1)
    return out


def main():
    if len(sys.argv) != 2:
        raise SystemExit("usage: node.py <run>")
    forget_tags_of_the_session_that_started_us()
    node = Node(sys.argv[1], take_stdout_for_the_protocol())
    node.take_over_from_older_node()
    node.load()
    signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=node.close).start())
    node.serve(sys.stdin.buffer)
    node.close()


if __name__ == "__main__":
    main()
