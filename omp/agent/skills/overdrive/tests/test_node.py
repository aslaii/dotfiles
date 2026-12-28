import atexit, contextlib, io, itertools, json, os, plistlib, queue, shlex, shutil, signal, subprocess, sys, tempfile, threading, time, unittest, uuid
from unittest import mock

if "OVERDRIVE_HOME" not in os.environ:
    os.environ["OVERDRIVE_HOME"] = tempfile.mkdtemp(prefix="od-test-home-")
    atexit.register(shutil.rmtree, os.environ["OVERDRIVE_HOME"], ignore_errors=True)
TESTS = os.path.dirname(os.path.realpath(__file__))
LIB = os.path.join(os.path.dirname(TESTS), "lib")
sys.path.insert(0, LIB)
import common as C
import node as N

SLEEP = "import time; time.sleep(120)"
STUBBORN = "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(120)"
PARENT_OF_A_DETACHED_CHILD = ("import subprocess, sys, time; "
                              f"child = subprocess.Popen([sys.executable, '-c', '{SLEEP}'], start_new_session=True); "
                              "open(sys.argv[-1], 'w').write(str(child.pid) + '\\n'); time.sleep(120)")
A_START_LONG_AGO = "Mon Jan 1 00:00:00 2024"
OWNERS_BLOCK = 10

run_numbers = itertools.count(1)


def fake_tern():
    state_file, args = os.path.join(os.path.dirname(sys.argv[0]), "tern.json"), sys.argv[1:]
    owners_tab = {"shown": True, "blocks": [{"id": OWNERS_BLOCK, "args": ["-l"], "focused": True}]}
    state = {"next": OWNERS_BLOCK + 1, "log": [], "sessions": [{"name": "Main", "shown": True, "tabs": [owners_tab]}]}
    if os.path.exists(state_file):
        state = read_json(state_file)
    state["log"].append(args[:3])
    if args[0] == "ls":
        print(json.dumps(state))
    elif args[0] == "new":
        print(json.dumps({"block": fake_tern_opens(state, args)}))
    elif args[0] == "focus":
        fake_tern_shows(state, int(args[1]))
    elif args[0] == "close":
        for tab in (t for s in state["sessions"] for t in s["tabs"]):
            tab["blocks"] = [b for b in tab["blocks"] if str(b["id"]) != args[1]]
    with open(state_file, "w") as f:
        json.dump(state, f)


def fake_tern_shows(state, block):
    for session in state["sessions"]:
        for tab in session["tabs"]:
            tab["shown"] = any(b["id"] == block for b in tab["blocks"])
        session["shown"] = any(t["shown"] for t in session["tabs"])


def fake_tern_opens(state, args):
    place, name, command = args[1], args[2], args[args.index("--") + 1:]
    if place == "session":
        state["sessions"].append({"name": name, "shown": False, "tabs": []})
    session = next(s for s in state["sessions"] if s["name"] == name)
    block = state["next"]
    state["next"] += 1
    session["tabs"].append({"shown": False, "blocks": [{"id": block, "args": ["-c", shlex.join(command)], "focused": True}]})
    fake_tern_shows(state, block)
    subprocess.Popen(command, cwd=args[args.index("--cwd") + 1], start_new_session=True,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return block


def fake_omp():
    worker, end = os.environ["OD_WORKER"], time.time() + 120
    inbox, sends = (os.path.join(os.environ["OD_DIR"], folder, f"{worker}.jsonl") for folder in ("inbox", "sends"))
    N.append_line(inbox, {"t": time.time() * 1000, "kind": "start", "pid": os.getpid()})
    while time.time() < end:
        time.sleep(0.1)
        if os.path.exists(sends):
            with open(sends, "rb") as f:
                if any(x["type"] == "stop" for x in N.json_objects(f.read())):
                    N.append_line(inbox, {"t": time.time() * 1000, "kind": "shutdown", "asked": True})
                    return


def make_program(path, function):
    with open(path, "w") as f:
        f.write(f"#!{sys.executable}\nimport sys\nsys.path.insert(0, {TESTS!r})\nimport test_node\ntest_node.{function}()\n")
    os.chmod(path, 0o755)


def read_json(path):
    with open(path) as f:
        return json.load(f)


def write_draft(folder):
    path = os.path.join(folder, "draft")
    with open(path, "w") as f:
        f.write("draft")
    return path


def wait_until(look, seconds=20):
    end = time.time() + seconds
    while time.time() < end:
        found = look()
        if found:
            return found
        time.sleep(0.05)
    raise AssertionError("it did not happen in time")


def wait_for_pid(path):
    def look():
        if os.path.exists(path):
            with open(path) as f:
                text = f.read()
            return int(text) if text.endswith("\n") else None
        return None
    return wait_until(look)


def git(folder, *args):
    command = ["git", "-C", folder, "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false", *args]
    return subprocess.run(command, check=True, capture_output=True, text=True).stdout.strip()


def commit_file(folder, name):
    with open(os.path.join(folder, name), "w") as f:
        f.write(name)
    git(folder, "add", name)
    git(folder, "commit", "-m", name)


def alive(pid):
    return N.proc_start(pid) is not None


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="od-test-"))
        self.run_id = f"test-{os.getpid()}-{next(run_numbers)}"
        self.dir = C.run_dir(self.run_id)
        self.scratch = os.path.join(N.SCRATCH_ROOT, self.run_id)
        os.makedirs(self.dir)
        for folder in (self.tmp, self.dir, self.scratch):
            self.addCleanup(shutil.rmtree, folder, ignore_errors=True)

    def kill_later(self, pid):
        start = N.proc_start(pid)

        def kill():
            if start and N.proc_start(pid) == start:
                with contextlib.suppress(ProcessLookupError):
                    os.kill(pid, signal.SIGKILL)
        self.addCleanup(kill)

    def start_process(self, command, tag=None):
        env = {k: v for k, v in os.environ.items() if not k.startswith("OD_")}
        if tag:
            env.update(OD_RUN=tag[0], OD_WORKER=tag[1])
        child = subprocess.Popen(command, env=env, start_new_session=True)
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        wait_until(lambda: command[-1] in N.processes([child.pid])[child.pid].command)
        return child

    def spawn(self, code, *args, tag=None):
        return self.start_process([sys.executable, "-c", code, *args], tag)

    def make_repo(self, name="repo"):
        repo = os.path.join(self.tmp, name)
        subprocess.run(["git", "init", "--quiet", repo], check=True)
        commit_file(repo, "first")
        return repo


class InProcess(Base):
    def setUp(self):
        super().setUp()
        self.out = io.StringIO()
        self.node = N.Node(self.run_id, self.out)
        self.node.load()
        patch = mock.patch.object(N, "TERM_WAIT_S", 2)
        patch.start()
        self.addCleanup(patch.stop)

    def pushes(self, event):
        return [x for x in map(json.loads, self.out.getvalue().splitlines()) if x.get("ev") == event]

    def running_worker(self, name, child):
        self.node.entry(name).update(pid=child.pid, start=N.proc_start(child.pid))
        self.node.scan()

    def own(self, worker, what, ref, **more):
        self.node.note(worker, {"t": time.time() * 1000, "kind": "own", "what": what, "ref": str(ref), **more})

    def clean(self, worker="w", **more):
        return self.node.op_clean({"worker": worker, **more})

    def make_worktree(self, repo, name="w", base=None):
        folder = os.path.join(self.dir, "wt", name)
        self.node.make_worktree(folder, repo, base, f"od/{self.run_id}/{name}", self.node.entry(name))
        return folder

    def assert_kept(self, result, path, why):
        self.assertTrue(any(path in x and why in x for x in result["kept"]), result)
        self.assertFalse(any(path in x for x in result["removed"]), result)


class ProcessTest(InProcess):
    def test_clean_ends_tracked_and_tagged_processes_and_nothing_else(self):
        pid_file = os.path.join(self.tmp, "child")
        omp = self.spawn(PARENT_OF_A_DETACHED_CHILD, pid_file)
        detached_child = wait_for_pid(pid_file)
        self.kill_later(detached_child)
        self.running_worker("w", omp)
        omp.kill()
        omp.wait()
        self.node.scan()
        self.assertTrue(alive(detached_child))

        stubborn = self.spawn(STUBBORN, tag=(self.run_id, "w"))
        tagged = self.spawn(SLEEP, tag=(self.run_id, "w"))
        lookalike = self.spawn(SLEEP, f"OD_RUN={self.run_id}", "OD_WORKER=w")
        other_worker = self.spawn(SLEEP, tag=(self.run_id, "w2"))
        other_run = self.spawn(SLEEP, tag=(self.run_id + "0", "w"))
        reused_pid = self.spawn(SLEEP)
        self.node.entry("w")["procs"][reused_pid.pid] = A_START_LONG_AGO

        result = self.clean()

        self.assertEqual([alive(p) for p in (detached_child, tagged.pid, stubborn.pid)], [False] * 3)
        self.assertEqual([alive(p.pid) for p in (lookalike, other_worker, other_run, reused_pid)], [True] * 4)
        self.assertEqual(result["removed"], ["processes of w: 3"])
        self.assertEqual(result["kept"], [])

    def test_the_daemon_its_children_and_shared_omp_helpers_survive_even_with_the_tag(self):
        script, pid_file = os.path.join(self.tmp, "daemon.py"), os.path.join(self.tmp, "child")
        with open(script, "w") as f:
            f.write(PARENT_OF_A_DETACHED_CHILD)
        daemon = self.start_process([sys.executable, script, self.run_id, pid_file], tag=(self.run_id, "orchestrator"))
        daemon_child = wait_for_pid(pid_file)
        self.kill_later(daemon_child)
        shared = self.spawn(SLEEP, "__omp_worker_daemon", tag=(self.run_id, "orchestrator"))

        self.assertEqual(self.clean("orchestrator")["removed"], [])
        self.node.op_finish({})

        self.assertEqual([alive(p) for p in (daemon.pid, daemon_child, shared.pid)], [True] * 3)

    def test_finish_ends_only_the_omp_helper_of_this_run_on_a_remote_machine(self):
        setting, value = self.node.omp_state_setting().split("=", 1)
        with mock.patch.dict(os.environ, {setting: value}):
            own = self.spawn(SLEEP, "__omp_worker_daemon", tag=(self.run_id, "w"))
        with mock.patch.dict(os.environ, {setting: value + "0"}):
            another_runs = self.spawn(SLEEP, "__omp_worker_daemon", tag=(self.run_id + "0", "w"))
        shared = self.spawn(SLEEP, "__omp_worker_daemon", tag=(self.run_id, "w"))

        self.clean()
        self.assertTrue(alive(own.pid))
        self.node.op_finish({})

        self.assertEqual([alive(p.pid) for p in (own, another_runs, shared)], [False, True, True])

    @unittest.skipUnless(N.MAC, "Linux finds these through the systemd scope and /proc")
    def test_a_system_program_that_detached_before_any_scan_is_found_by_its_folder(self):
        workspace = os.path.join(self.dir, "wt", "w")
        os.makedirs(workspace)
        pid_file = os.path.join(self.tmp, "sleep.pid")
        for folder in (workspace, self.tmp):
            subprocess.run(["/bin/sh", "-c", 'nohup /bin/sleep 60 >/dev/null 2>&1 & echo $! >> "$0"', pid_file], cwd=folder,
                           start_new_session=True, check=True)
        with open(pid_file) as f:
            in_workspace, elsewhere = (int(x) for x in f.read().split())
        self.kill_later(in_workspace)
        self.kill_later(elsewhere)
        self.clean()
        self.assertEqual([alive(in_workspace), alive(elsewhere)], [False, True])

    def test_a_registered_process_ends_only_while_it_is_the_same_one(self):
        mine, reused = self.spawn(SLEEP), self.spawn(SLEEP)
        self.own("w", "pid", mine.pid, start=N.proc_start(mine.pid))
        self.own("w", "pid", reused.pid, start=A_START_LONG_AGO)
        self.assertEqual([x["state"] for x in self.pushes("owned")], ["open", "removed"])
        self.node.owned.append({"worker": "w", "kind": "pid", "ref": str(reused.pid), "pid": reused.pid, "start": A_START_LONG_AGO})
        self.clean()
        self.assertFalse(alive(mine.pid))
        self.assertTrue(alive(reused.pid))

    def test_an_empty_process_list_is_not_read_as_dead_workers(self):
        self.running_worker("w", self.spawn(SLEEP))
        with mock.patch.object(N, "mac_processes", return_value={}), mock.patch.object(N, "linux_processes", return_value={}):
            with self.assertRaises(OSError):
                self.node.scan()
        self.node.scan()
        self.assertEqual(self.pushes("exit"), [])

    def test_exit_tells_a_crash_from_a_wanted_end(self):
        cases = (("crashed", {}, False), ("stopped", {"stopRequested": True}, True),
                 ("restarted", {"shutdown": True, "boot": "an earlier start of the machine"}, False))
        for name, seen, asked in cases:
            with self.subTest(name):
                child = self.spawn(SLEEP)
                self.running_worker(name, child)
                self.node.entry(name).update(seen)
                child.kill()
                child.wait()
                self.node.scan()
                self.node.scan()
                self.assertEqual([x["asked"] for x in self.pushes("exit") if x["worker"] == name], [asked])

    def end_in_order(self, *names):
        children = {name: self.spawn(SLEEP) for name in names}
        for name, child in children.items():
            self.running_worker(name, child)
        for name, child in children.items():
            self.node.note(name, {"t": time.time() * 1000, "kind": "shutdown", "asked": False})
            child.kill()
            child.wait()
            self.node.scan()

    def settled_exits(self, count):
        wait_until(lambda: len(self.pushes("exit")) >= count)
        time.sleep(0.2)
        return {x["worker"]: x["asked"] for x in self.pushes("exit")}

    def test_a_tab_closed_by_hand_counts_as_asked_only_while_tern_answers(self):
        with mock.patch.object(N, "ENDS_TOGETHER_WITHIN_S", 0.5):
            with mock.patch.object(N, "tern_sessions", return_value=[]):
                self.end_in_order("closed")
                self.assertEqual(self.settled_exits(1), {"closed": True})
            time.sleep(0.6)
            with mock.patch.dict(os.environ, OD_TERN="/nonexistent/tern"):
                self.end_in_order("tern-quit")
                self.assertEqual(self.settled_exits(2), {"closed": True, "tern-quit": False})

    def test_workers_that_end_together_were_not_closed_by_hand(self):
        self.node.entry("stopped-before").update(exited=True, stopRequested=True, endedAt=time.time())
        with mock.patch.object(N, "ENDS_TOGETHER_WITHIN_S", 2), mock.patch.object(N, "tern_sessions", return_value=[]):
            self.end_in_order("a", "b")
            self.assertEqual(self.settled_exits(2), {"a": False, "b": False})
            time.sleep(2.1)
            self.end_in_order("later")
            self.node.entry("stopped-before")["endedAt"] = time.time()
            self.assertEqual(self.settled_exits(3), {"a": False, "b": False, "later": True})

    def test_a_new_hello_asks_again_instead_of_telling_an_exit_twice(self):
        with mock.patch.object(N, "ENDS_TOGETHER_WITHIN_S", 0.5), mock.patch.object(N, "tern_sessions", return_value=[]):
            self.end_in_order("w")
            self.node.op_hello({"workers": {"w": None}})
            time.sleep(0.7)
            self.assertEqual(self.pushes("exit"), [])
            self.node.scan()
            self.assertEqual(self.settled_exits(1), {"w": True})


class LaunchTest(InProcess):
    def test_only_a_worker_on_another_machine_commits_without_its_signing_key(self):
        repo, home = self.make_repo(), os.path.join(self.tmp, "home")
        os.makedirs(home)
        locked_key = os.path.join(home, "gpg")
        with open(locked_key, "w") as f:
            f.write("#!/bin/sh\nexit 2\n")
        os.chmod(locked_key, 0o755)
        with open(os.path.join(home, ".gitconfig"), "w") as f:
            f.write(f"[commit]\n\tgpgsign = true\n[gpg]\n\tprogram = {locked_key}\n")
        for on_owners_mac in (False, True):
            self.node.on_owners_mac = on_owners_mac
            env = self.node.worker_env({"git": {"name": "A", "email": "a@example.com"}}, {"model": "m"}, "w", self.node.entry("w"), "Login")
            done = subprocess.run(["git", "-C", repo, "commit", "-q", "--allow-empty", "-m", "work"], capture_output=True,
                                  env={**os.environ, **env, "HOME": home})
            self.assertEqual(done.returncode == 0, not on_owners_mac, done.stderr)

    def test_a_worker_gets_the_tools_of_its_machine(self):
        m = {"env": {"ANDROID_HOME": "/sdk"}, "path": ["/sdk/emulator"]}
        env = self.node.worker_env(m, {"model": "m"}, "w", self.node.entry("w"), "Login")
        self.assertEqual(env["ANDROID_HOME"], "/sdk")
        self.assertEqual(env["PATH"].split(":")[:2], [f"{C.SKILL}/bin", "/sdk/emulator"])

    def setUp(self):
        super().setUp()
        self.enter(mock.patch.dict(os.environ, SHELL="/bin/sh", OD_TERN="/nonexistent/tern"))
        self.enter(mock.patch.object(N, "SESSION_MUST_APPEAR_WITHIN_S", 0))

    def enter(self, patch):
        patch.start()
        self.addCleanup(patch.stop)

    def launch(self):
        return self.node.op_launch({"worker": {"name": "w", "model": "m", "sessionId": self.run_id}, "brief": "Do it."})

    def test_a_launch_that_tern_refused_is_not_followed_by_an_exit(self):
        with self.assertRaises(N.OpError):
            self.launch()
        time.sleep(0.01)
        self.node.scan()
        self.assertEqual(self.pushes("exit"), [])

    def test_a_revived_worker_may_still_remove_what_it_made_before_the_crash(self):
        self.enter(mock.patch.object(N, "open_block", return_value=1))
        self.enter(mock.patch.object(N, "TIMESTAMP_SLACK_S", 1))
        self.launch()
        made = os.path.join(self.tmp, "made")
        os.mkdir(made)
        self.own("w", "path", made)
        time.sleep(2.1)
        self.node.scan()
        self.launch()
        self.assertIn(f"path {made}", self.clean()["removed"])


class FolderTest(InProcess):
    def test_an_emulator_and_a_path_older_than_the_worker_are_kept(self):
        cache, emulator = os.path.join(self.tmp, "cache"), self.spawn(SLEEP)
        os.mkdir(cache)
        self.node.entry("late")["firstOpenedAt"] = time.time() + 60
        for worker in ("late", "maker"):
            self.own(worker, "emulator", emulator.pid)
            self.own(worker, "path", cache)

        kept = self.clean("late")
        self.assert_kept(kept, f"emulator {emulator.pid}", "existed before this worker")
        self.assert_kept(kept, cache, "existed before this worker")
        self.assertEqual([os.path.exists(cache), alive(emulator.pid)], [True, True])

        self.assertEqual(self.clean("maker")["kept"], [])
        self.assertEqual([os.path.exists(cache), alive(emulator.pid)], [False, False])

    def test_a_simulator_older_than_the_worker_is_kept(self):
        udid, home, programs = "0A1B2C3D-0000-4000-8000-00000000000A", os.path.join(self.tmp, "home"), os.path.join(self.tmp, "programs")
        xcrun, log = os.path.join(programs, "xcrun"), os.path.join(self.tmp, "xcrun.log")
        os.makedirs(os.path.join(home, "Library/Developer/CoreSimulator/Devices", udid))
        os.makedirs(programs)
        with open(xcrun, "w") as f:
            f.write(f'#!/bin/sh\necho "$@" >> {log}\n')
        os.chmod(xcrun, 0o755)
        self.node.entry("late")["firstOpenedAt"] = time.time() + 60
        for worker in ("late", "maker"):
            self.own(worker, "simulator", udid)
        with mock.patch.dict(os.environ, HOME=home, PATH=f"{programs}:{os.environ['PATH']}"):
            self.assert_kept(self.clean("late"), udid, "existed before this worker")
            self.assertFalse(os.path.exists(log))
            self.assertIn(f"simulator {udid}", self.clean("maker")["removed"])
        with open(log) as f:
            self.assertIn(f"simctl delete {udid}", f.read())

    def test_a_path_whose_age_is_unknown_is_kept(self):
        path = os.path.join(self.tmp, "cache")
        os.mkdir(path)
        self.own("w", "path", path)
        with mock.patch.object(N, "created_at", return_value=None):
            self.assert_kept(self.clean(), path, "cannot tell")

    def test_only_own_folders_in_temp_places_are_removed(self):
        mine, link = os.path.join(self.tmp, "mine"), os.path.join(self.tmp, "link")
        checkout = self.make_repo("checkout")
        in_checkout = os.path.join(checkout, "build")
        others_scratch = os.path.join(self.scratch, "other", "cache")
        for folder in (mine, in_checkout, others_scratch):
            os.makedirs(folder)
        os.symlink("/usr/share", link)
        for path in (mine, checkout, in_checkout, others_scratch, link, self.dir, "/tmp"):
            self.own("w", "path", path)

        result = self.clean()

        self.assertFalse(os.path.exists(mine))
        self.assertIn(f"path {mine}", result["removed"])
        self.assert_kept(result, checkout + ":", "git checkout")
        self.assert_kept(result, in_checkout, "git checkout")
        self.assert_kept(result, os.path.realpath(others_scratch), "keeps files there")
        self.assert_kept(result, os.path.realpath("/usr/share"), "outside")
        self.assert_kept(result, self.dir, "keeps files there")
        self.assert_kept(result, os.path.realpath("/tmp") + ":", "outside")
        for path in (checkout, in_checkout, others_scratch, "/usr/share", self.dir):
            self.assertTrue(os.path.exists(path), path)

    def test_the_workers_worktree_goes_only_when_nothing_can_be_lost(self):
        repo, branch = self.make_repo(), f"od/{self.run_id}/w"
        folder = self.make_worktree(repo)
        commit_file(folder, "work")
        head = git(folder, "rev-parse", "HEAD")
        self.assertEqual(self.node.op_collect({"worker": "w"}), {"head": head, "ahead": 1, "dirty": False})
        self.assert_kept(self.clean(), folder, "not collected")

        draft = write_draft(folder)
        self.assertTrue(self.node.op_collect({"worker": "w"})["dirty"])
        self.assert_kept(self.clean(collected=True), folder, "uncommitted changes")
        os.remove(draft)

        git(folder, "checkout", "--detach")
        commit_file(folder, "off-the-branch")
        self.assert_kept(self.clean(), folder, "not on its own branch")
        git(folder, "checkout", branch)

        self.assertIn(f"folder {folder}", self.clean()["removed"])
        self.assertFalse(os.path.exists(folder))
        self.assertEqual(git(repo, "rev-parse", branch), head)

    def test_twig_makes_the_worktree_and_git_steps_in_when_it_fails(self):
        repo, tools = self.make_repo(), os.path.join(self.tmp, "tools")
        os.makedirs(tools)
        twig, used = os.path.join(tools, "git-twig"), os.path.join(tools, "used")
        for name, ending in (("shared", f'shift; [ -d "$(dirname "$3")" ] && git worktree add "$@" && echo made >> {used}'), ("copied", 'git branch "$3"; exit 1')):
            with open(twig, "w") as f:
                f.write(f"#!/bin/sh\necho {name} >> {used}\n{ending}\n")
            os.chmod(twig, 0o755)
            with mock.patch.object(N, "login_path", return_value=f"{tools}:{os.environ['PATH']}"):
                folder = self.make_worktree(repo, name)
            self.assertEqual(git(folder, "branch", "--show-current"), f"od/{self.run_id}/{name}")
            self.assertEqual(git(folder, "status", "--porcelain"), "")
        with open(used) as f:
            self.assertEqual(f.read().split(), ["shared", "made", "copied"])

    def test_twig_starts_from_another_worktree_when_the_repo_is_bare(self):
        bare, tools = os.path.join(self.tmp, "bare.git"), os.path.join(self.tmp, "tools")
        git(self.make_repo(), "clone", "--quiet", "--bare", ".", bare)
        os.makedirs(tools)
        twig = os.path.join(tools, "git-twig")
        with open(twig, "w") as f:
            f.write('#!/bin/sh\ngit rev-parse --show-toplevel >> "$0.used" || exit 1\nshift\nexec git worktree add "$@"\n')
        os.chmod(twig, 0o755)
        with mock.patch.object(N, "login_path", return_value=f"{tools}:{os.environ['PATH']}"):
            first = self.make_worktree(bare, "first")
            self.make_worktree(bare, "second")
        with open(f"{twig}.used") as f:
            self.assertEqual(f.read().split(), [first])

    def test_a_worktree_without_new_commits_is_removed_uncollected(self):
        folder = self.make_worktree(self.make_repo())
        self.assertIn(f"folder {folder}", self.clean()["removed"])

    def test_registered_worktrees(self):
        repo = self.make_repo()
        paths = {name: os.path.join(self.tmp, name) for name in ("clean", "dirty", "unpushed", "older")}
        for name, path in paths.items():
            git(repo, "worktree", "add", "-b", name, path)
        self.node.entry("w")["base"] = git(repo, "rev-parse", "HEAD")
        write_draft(paths["dirty"])
        commit_file(paths["unpushed"], "work")
        before_the_run = self.node.since - 3600
        os.utime(os.path.join(repo, ".git", "worktrees", "older", "commondir"), (before_the_run, before_the_run))
        for path in (repo, *paths.values()):
            self.own("w", "worktree", path)

        result = self.clean()

        self.assertIn(f"worktree {paths['clean']}", result["removed"])
        self.assertFalse(os.path.exists(paths["clean"]))
        self.assert_kept(result, repo + ":", "main checkout")
        self.assert_kept(result, paths["dirty"], "uncommitted changes")
        self.assert_kept(result, paths["unpushed"], "not collected or pushed")
        self.assert_kept(result, paths["older"], "before this run")

    def test_a_scratch_folder_stays_while_kept_work_lies_in_it(self):
        repo, scratch = self.make_repo(), os.path.join(self.scratch, "w")
        inner = os.path.join(scratch, "tree")
        os.makedirs(scratch)
        git(repo, "worktree", "add", "-b", "inner", inner)
        self.node.entry("w")["base"] = git(repo, "rev-parse", "HEAD")
        draft = write_draft(inner)
        self.own("w", "worktree", inner)
        self.assert_kept(self.clean(), scratch + ":", "had to stay")
        self.node.op_finish({})
        self.assertTrue(os.path.exists(draft))
        os.remove(draft)
        self.clean()
        self.assertFalse(os.path.exists(scratch))

    def test_finish_on_a_remote_machine_keeps_only_unsaved_work(self):
        source, bare = self.make_repo(), self.node.op_repo({})["path"]
        git(source, "push", bare, "HEAD:refs/heads/od-base")
        self.make_worktree(bare, "finished", "od-base")
        dirty = self.make_worktree(bare, "dirty", "od-base")
        write_draft(dirty)
        os.makedirs(os.path.join(self.dir, "sessions", "finished"))
        forgotten = self.spawn(SLEEP, tag=(self.run_id, "never-heard-of"))

        result = self.node.op_finish({})

        self.assertFalse(alive(forgotten.pid))
        self.assert_kept(result, dirty, "uncommitted changes")
        self.assertEqual(sorted(os.listdir(self.dir)), ["repo.git", "wt"])
        self.assertEqual(os.listdir(os.path.join(self.dir, "wt")), ["dirty"])
        self.assertEqual(git(dirty, "status", "--porcelain"), "?? draft")

    def test_finish_removes_the_run_folder_on_a_remote_machine_but_not_on_the_owners_mac(self):
        self.node.op_finish({})
        self.assertFalse(os.path.exists(self.dir))
        state = os.path.join(self.dir, "state.db")
        os.makedirs(self.dir)
        with open(state, "w"):
            pass
        N.Node(self.run_id, self.out).op_finish({})
        self.assertTrue(os.path.exists(state))

    def test_finish_removes_omps_records_but_not_the_shared_logins(self):
        home = os.path.join(self.tmp, "home")
        login = os.path.join(home, ".omp", "agent", "agent.db")
        rule = os.path.join(home, ".omp", "agent", "rules", "a.md")
        os.makedirs(os.path.dirname(rule))
        for path in (login, rule):
            with open(path, "w") as f:
                f.write("shared")
        with mock.patch.dict(os.environ, HOME=home):
            self.node.make_omp_state()
            self.node.make_omp_state()
            state = self.node.omp_state
            with open(os.path.join(state, "agent", "agent.db")) as f:
                self.assertEqual(f.read(), "shared")
            with open(os.path.join(state, "agent", "history.db"), "w") as f:
                f.write("a prompt")
            result = self.node.op_finish({})
        self.assertFalse(os.path.exists(state))
        self.assertTrue(any(state in x for x in result["removed"]))
        self.assertTrue(os.path.exists(login) and os.path.exists(rule))

    def test_finish_removes_only_xcode_build_folders_of_its_own_worktrees(self):
        built = {"mine": os.path.join(self.dir, "wt", "w", "App.xcodeproj"), "other": os.path.join(self.tmp, "App.xcodeproj")}
        derived = os.path.join(self.tmp, "DerivedData")
        for name, workspace in built.items():
            os.makedirs(os.path.join(derived, name))
            with open(os.path.join(derived, name, "info.plist"), "wb") as f:
                plistlib.dump({"WorkspacePath": workspace}, f)
        with mock.patch.object(N, "DERIVED_DATA", derived):
            self.node.op_finish({})
        self.assertEqual(os.listdir(derived), ["other"])

    def test_finish_on_a_remote_machine_keeps_the_repo_a_kept_worktree_elsewhere_needs(self):
        source, bare = self.make_repo(), self.node.op_repo({})["path"]
        git(source, "push", bare, "HEAD:refs/heads/od-base")
        self.make_worktree(bare, "w", "od-base")
        second = os.path.join(self.tmp, "second")
        git(bare, "worktree", "add", "-b", "second", second, "od-base")
        commit_file(second, "work")
        head = git(second, "rev-parse", "HEAD")
        self.own("w", "worktree", second)

        result = self.node.op_finish({})

        self.assert_kept(result, second, "not collected or pushed")
        self.assertEqual(os.listdir(self.dir), ["repo.git"])
        self.assertEqual(git(second, "log", "-1", "--format=%H %s"), f"{head} work")

    def test_finish_on_a_remote_machine_keeps_the_worktree_whose_worker_stashed_work(self):
        source, bare = self.make_repo(), self.node.op_repo({})["path"]
        git(source, "push", bare, "HEAD:refs/heads/od-base")
        clean = self.make_worktree(bare, "clean", "od-base")
        stashed = self.make_worktree(bare, "stashed", "od-base")
        write_draft(stashed)
        git(stashed, "stash", "push", "--include-untracked")

        result = self.node.op_finish({})

        self.assertFalse(os.path.exists(clean))
        self.assert_kept(result, stashed, "git stash")
        git(stashed, "stash", "pop")
        self.assertTrue(os.path.exists(os.path.join(stashed, "draft")))

    def test_a_stash_in_the_owners_repo_keeps_no_worktree(self):
        repo = self.make_repo()
        write_draft(repo)
        git(repo, "stash", "push", "--include-untracked")
        folder = self.make_worktree(repo)
        self.assertIn(f"folder {folder}", self.clean()["removed"])
        self.assertTrue(git(repo, "stash", "list"))


class MessageTest(InProcess):
    def test_a_half_written_line_waits_until_it_is_complete(self):
        os.makedirs(os.path.join(self.dir, "inbox"))
        path = os.path.join(self.dir, "inbox", "w.jsonl")
        first, second = '{"kind": "turn_start"}\n', '{"kind": "turn_end", "error": "é"}\n'
        with open(path, "w", encoding="utf-8") as f:
            f.write(first + "broken but complete\n" + second[:12])
        self.node.pump_all()
        self.node.pump_all()
        with open(path, "a", encoding="utf-8") as f:
            f.write(second[12:])
        self.node.pump_all()
        pushed = self.pushes("inbox")
        self.assertEqual([x["items"] for x in pushed], [[{"kind": "turn_start"}], [{"kind": "turn_end", "error": "é"}]])
        self.assertEqual(pushed[-1]["offset"], os.path.getsize(path))

    def test_a_repeated_message_is_written_once_and_a_cut_line_does_not_swallow_the_next(self):
        os.makedirs(os.path.join(self.dir, "sends"))
        path = os.path.join(self.dir, "sends", "w.jsonl")
        with open(path, "w") as f:
            f.write('{"type": "sa')
        for message in ("m1", "m1", "m2"):
            self.node.op_say({"id": message, "worker": "w", "text": "hello"})
        with open(path, "rb") as f:
            self.assertEqual([x["id"] for x in N.json_objects(f.read())], ["m1", "m2"])

    def test_a_worker_name_cannot_leave_the_run_folder(self):
        self.node.handle('{"id": 1, "op": "say", "worker": "../../x", "text": "t"}')
        self.assertFalse(json.loads(self.out.getvalue())["ok"])

    def test_check_says_what_to_do_when_tern_or_omp_is_missing(self):
        with mock.patch.dict(os.environ, OD_TERN="/nonexistent/tern", OD_OMP="/nonexistent/omp"):
            for name, look in (("Tern", self.node.check_tern), ("omp", self.node.check_omp)):
                item = self.node.check_item((name, look))
                self.assertFalse(item["ok"])
                self.assertIn("Install", item["text"])


class Client:
    def __init__(self, run_id, env):
        self.process = subprocess.Popen([sys.executable, os.path.join(LIB, "node.py"), run_id], env=env, text=True, bufsize=1,
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.pushed, self.replies, self.numbers = [], queue.Queue(), itertools.count(1)
        self.reader = threading.Thread(target=self.read, daemon=True)
        self.reader.start()

    def read(self):
        for line in self.process.stdout:
            message = json.loads(line)
            if "ev" in message:
                self.pushed.append(message)
            else:
                self.replies.put(message)

    def write(self, line):
        self.process.stdin.write(line + "\n")
        self.process.stdin.flush()

    def request(self, op, **fields):
        number = next(self.numbers)
        self.write(json.dumps({"id": number, "op": op, **fields}))
        reply = self.replies.get(timeout=60)
        assert reply["re"] == number, reply
        return reply

    def pushes(self, event, worker):
        return [x for x in list(self.pushed) if x["ev"] == event and x.get("worker") == worker]

    def wait_for(self, event, worker, count=1):
        return wait_until(lambda: self.pushes(event, worker)[count - 1:])[0]

    def close(self):
        if not self.process.stdin.closed:
            self.process.stdin.close()
        self.process.wait(timeout=30)
        self.reader.join(timeout=10)
        self.process.stdout.close()


class ProtocolTest(Base):
    def setUp(self):
        super().setUp()
        tern, omp = os.path.join(self.tmp, "tern"), os.path.join(self.tmp, "omp")
        make_program(tern, "fake_tern")
        make_program(omp, "fake_omp")
        self.env = {**os.environ, "OVERDRIVE_HOME": C.HOME, "SHELL": "/bin/sh", "OD_TERN": tern, "OD_OMP": omp}

    def connect(self, **hello):
        client = Client(self.run_id, self.env)
        self.addCleanup(client.close)
        self.assertTrue(client.request("hello", **{"offsets": {}, "workers": {}, **hello})["ok"])
        return client

    def tern_log(self):
        return read_json(os.path.join(self.tmp, "tern.json"))["log"]

    def blocks(self):
        sessions = read_json(os.path.join(self.tmp, "tern.json"))["sessions"]
        return {b["id"]: shlex.split(b["args"][-1]) for s in sessions for t in s["tabs"] for b in t["blocks"]}

    def launch(self, client, session_id, **more):
        worker = {"name": "w", "title": "Login page", "role": "worker", "model": "anthropic/claude-opus-5-6:low", "sessionId": session_id}
        return client.request("launch", worker=worker, brief="Do it.", title="Login page", session="Work",
                              git={"name": "A", "email": "a@example.com"}, **{"resume": False, "repo": None, "baseSha": None, **more})

    def wait_for_process(self, client, count=1):
        told = client.wait_for("alive", "w", count)
        self.kill_later(told["pid"])
        return told

    def test_errors_are_answered_and_the_loop_goes_on(self):
        client = self.connect()
        for line in ('{"id": 5, "op": "sa', "[1]"):
            client.write(line)
            self.assertFalse(client.replies.get(timeout=20)["ok"])
        for op, fields in (("fly", {}), ("say", {}), ("launch", {"worker": {}})):
            reply = client.request(op, **fields)
            self.assertFalse(reply["ok"])
            self.assertTrue(reply["error"])
        self.assertTrue(client.request("ctl", data={"hold": []})["ok"])
        self.assertTrue(os.path.isdir(client.request("repo")["path"]))
        host = wait_until(lambda: [x for x in list(client.pushed) if x["ev"] == "host"])[0]
        self.assertEqual(set(host), {"ev", "cpu", "ram", "disk", "cores", "load", "ramGB", "freeGB", "workers", "canCommit"})

    def test_a_worker_from_launch_over_a_node_restart_to_clean(self):
        repo, session_id = self.make_repo(), str(uuid.uuid4())
        first = self.connect()
        opened = self.launch(first, session_id, repo=repo)
        self.assertTrue(opened["ok"], opened)
        self.assertEqual(opened["baseSha"], git(repo, "rev-parse", "HEAD"))
        self.assertEqual(git(opened["cwd"], "branch", "--show-current"), f"od/{self.run_id}/w")
        told = self.wait_for_process(first)
        offset = first.wait_for("inbox", "w")["offset"]
        again = self.launch(first, session_id, repo=repo)
        self.assertEqual((again["pane"], again["cwd"]), (opened["pane"], opened["cwd"]))
        self.assertEqual(len([x for x in self.tern_log() if x[0] == "new"]), 1)
        self.assertIn(["focus", str(OWNERS_BLOCK)], self.tern_log())
        first.close()
        self.assertTrue(alive(told["pid"]))

        second = self.connect(offsets={"w": offset}, workers={"w": {"pid": told["pid"], "start": told["start"]}})
        self.assertEqual(second.wait_for("alive", "w"), told)
        self.assertEqual(self.launch(second, session_id, repo=repo)["pane"], opened["pane"])
        self.assertTrue(second.request("stop", worker="w", grace=20)["ok"])
        self.assertTrue(second.wait_for("exit", "w")["asked"])
        self.assertEqual([x["kind"] for push in second.pushes("inbox", "w") for x in push["items"]], ["shutdown"])
        cleaned = second.request("clean", worker="w", collected=False)
        self.assertIn("the Tern tab of w", cleaned["removed"])
        self.assertIn(f"folder {opened['cwd']}", cleaned["removed"])
        self.assertEqual(list(self.blocks()), [OWNERS_BLOCK])

    def test_a_node_without_its_file_finds_the_worker_from_hello(self):
        first = self.connect()
        self.launch(first, str(uuid.uuid4()))
        told = self.wait_for_process(first)
        first.close()
        os.remove(os.path.join(self.dir, "node.json"))
        second = self.connect(workers={"w": {"pid": told["pid"], "start": told["start"]}})
        self.assertEqual(second.wait_for("alive", "w"), told)

    def test_an_end_while_no_node_ran_is_told_later(self):
        first = self.connect()
        self.launch(first, str(uuid.uuid4()))
        told = self.wait_for_process(first)
        first.close()
        os.kill(told["pid"], signal.SIGKILL)
        second = self.connect(workers={"w": {"pid": told["pid"], "start": told["start"]}})
        self.assertFalse(second.wait_for("exit", "w")["asked"])

    def test_a_crashed_worker_is_resumed_once_it_has_a_session_file(self):
        client, session_id = self.connect(), str(uuid.uuid4())
        first_pane = self.launch(client, session_id)["pane"]
        os.kill(self.wait_for_process(client)["pid"], signal.SIGKILL)
        self.assertFalse(client.wait_for("exit", "w")["asked"])

        second_pane = self.launch(client, session_id, resume=True)["pane"]
        self.assertNotIn(first_pane, self.blocks())
        self.assertIn("--session-id", self.blocks()[second_pane])
        self.assertIn("Read ", self.blocks()[second_pane][-1])
        os.kill(self.wait_for_process(client, 2)["pid"], signal.SIGKILL)
        client.wait_for("exit", "w", 2)

        with open(os.path.join(self.dir, "sessions", "w", f"2026-12-27T00-00-00-000Z_{session_id}.jsonl"), "w") as f:
            f.write("{}\n")
        third_pane = self.launch(client, session_id, resume=True)["pane"]
        command = self.blocks()[third_pane]
        self.wait_for_process(client, 3)
        self.assertEqual(command[command.index("--restore") + 1], session_id)
        self.assertNotIn("--session-id", command)
        self.assertNotIn("--", command)

    def test_a_signing_key_that_wants_its_passphrase_means_no_commits(self):
        home = os.path.join(self.tmp, "home")
        os.makedirs(home)
        gpg = os.path.join(home, "gpg")
        with mock.patch.dict(os.environ, {"HOME": home}):
            self.assertTrue(N.can_commit())
            for key, value in (("commit.gpgsign", "true"), ("gpg.program", gpg)):
                subprocess.run(["git", "config", "--global", key, value], check=True)
            for exit_code in (0, 2):
                with open(gpg, "w") as f:
                    f.write(f"#!/bin/sh\nexit {exit_code}\n")
                os.chmod(gpg, 0o755)
                self.assertEqual(N.can_commit(), exit_code == 0)

    def test_the_owner_is_not_pulled_back_when_he_moved_while_a_tab_opened(self):
        calls = []
        def tern(*args):
            calls.append(args[0])
            return {"block": 12, "sessions": []}
        with mock.patch.object(N, "tern", tern), mock.patch.object(N, "focused_block", side_effect=[OWNERS_BLOCK, 11]):
            N.open_block("Work", "/tmp", ["true"], "Login page")
        self.assertEqual([c for c in calls if c != "ls"], ["new", "rename", "keep-awake"])

    def test_an_unreachable_tern_is_a_clear_error(self):
        self.env["OD_TERN"] = "/nonexistent/tern"
        client = self.connect()
        reply = self.launch(client, str(uuid.uuid4()))
        self.assertFalse(reply["ok"])
        self.assertIn("Tern does not answer", reply["error"])

    def test_a_new_node_replaces_one_whose_connection_hangs(self):
        hanging = self.connect()
        self.connect()
        self.assertIsNotNone(hanging.process.wait(timeout=10))


if __name__ == "__main__":
    unittest.main()
