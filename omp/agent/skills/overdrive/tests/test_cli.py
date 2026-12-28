import datetime, json, os, shutil, subprocess, sys, tempfile, time, unittest

SKILL = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
sys.path.insert(0, os.path.join(SKILL, "lib"))
from store import Store, now_iso

CLI = os.path.join(SKILL, "bin", "overdrive")
MAIN_PANE, BOARD_PANE = 41, 99

FAKE_TERN = "\n".join([
    "#!/usr/bin/env python3",
    "import json, os, sys",
    "folder = os.path.dirname(os.path.realpath(__file__))",
    "with open(os.path.join(folder, 'tern-calls.jsonl'), 'a') as f:",
    "    print(json.dumps(sys.argv[1:]), file=f)",
    "if sys.argv[1] == 'ls':",
    "    print(open(os.path.join(folder, 'tern-ls.json')).read())",
    "elif sys.argv[1] in ('split', 'new'):",
    f"    print(json.dumps({{'block': {BOARD_PANE}}}))",
])

FAKE_SSH = "\n".join([
    "#!/usr/bin/env python3",
    "import json, os, sys",
    "with open(os.path.join(os.path.dirname(os.path.realpath(__file__)), 'ssh-command'), 'w') as f:",
    "    f.write(sys.argv[-1])",
    "print(json.dumps({'ev': 'host', 'cpu': 0.1}), flush=True)",
    "request = json.loads(sys.stdin.readline())",
    "items = [{'name': 'omp', 'ok': True, 'text': 'is installed'},",
    "         {'name': 'login', 'ok': False, 'text': 'Claude is signed out; run omp and log in'}]",
    "print(json.dumps({'re': request['id'], 'ok': True, 'items': items}), flush=True)",
    "sys.stdin.read()",
])


def write(path, text, executable=False):
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    if executable:
        os.chmod(path, 0o755)


def read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def wait_for(condition, seconds=15):
    deadline = time.time() + seconds
    while time.time() < deadline:
        if condition():
            return
        time.sleep(0.05)
    raise AssertionError("waited too long")


class CliTest(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = os.path.join(self.tmp, "overdrive")
        self.bin = os.path.join(self.tmp, "bin")
        self.repo = os.path.join(self.tmp, "shop")
        for folder in (self.home, self.bin, self.repo):
            os.mkdir(folder)
        write(os.path.join(self.bin, "tern"), FAKE_TERN, executable=True)
        self.set_pane_width(200)
        self.env = {"PATH": f"{self.bin}:{os.environ['PATH']}", "HOME": self.tmp, "OVERDRIVE_HOME": self.home,
                    "OD_TERN": os.path.join(self.bin, "tern"), "OD_NO_DAEMON": "1", "PI_SESSION_ID": "main-1",
                    "TERN_PANE": str(MAIN_PANE), "PYTHONDONTWRITEBYTECODE": "1"}
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Ada")
        self.git("config", "user.email", "ada@example.com")
        self.commit("first")

    def git(self, *args):
        return subprocess.run(["git", "-C", self.repo, *args], check=True, capture_output=True, text=True, env=self.env).stdout.strip()

    def commit(self, message):
        self.git("commit", "-q", "--allow-empty", "-m", message)
        return self.git("rev-parse", "HEAD")

    def set_pane_width(self, cols):
        block = {"id": MAIN_PANE, "cols": cols, "focused": True}
        session = {"name": "shop session", "shown": True, "tabs": [{"shown": True, "blocks": [block]}]}
        self.set_sessions(session)

    def set_sessions(self, *sessions):
        write(os.path.join(self.bin, "tern-ls.json"), json.dumps({"sessions": sessions}))

    def tern_calls(self):
        return [json.loads(line) for line in read(os.path.join(self.bin, "tern-calls.jsonl")).splitlines()]

    def cli(self, *args, code=0, stdin="", **env):
        r = subprocess.run([sys.executable, CLI, *args], input=stdin, capture_output=True, text=True, timeout=30,
                           env={**self.env, **env}, cwd=self.repo)
        self.assertEqual(r.returncode, code, r.stdout + r.stderr)
        return r.stdout if code == 0 else r.stdout + r.stderr

    def refused(self, *args, code=1, **options):
        said = self.cli(*args, code=code, **options)
        self.assertTrue(said.startswith("overdrive: "), said)
        self.assertEqual(len(said.strip().splitlines()), 1, said)
        return said

    def background(self, *args, **env):
        p = subprocess.Popen([sys.executable, CLI, *args], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                             env={**self.env, **env}, cwd=self.repo)
        self.addCleanup(p.stdout.close)
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        return p


class RunTest(CliTest):
    def up(self, *args, **options):
        said = self.cli("up", "--project", "Shop Fixes", *args, **options)
        self.run_id = os.listdir(os.path.join(self.home, "runs"))[0]
        self.dir = os.path.join(self.home, "runs", self.run_id)
        self.store = Store(os.path.join(self.dir, "state.db"))
        self.addCleanup(self.store.db.close)
        return said

    def as_orchestrator(self, *args, **options):
        return self.cli(*args, OD_ROLE="orchestrator", OD_RUN=self.run_id, **options)

    def start(self, name="login", *extra, **options):
        return self.as_orchestrator("start", name, "--title", "Login page", "--model", "opus-medium", "--brief", "-", *extra,
                                    **{"stdin": "Fix the login page.", **options})

    def decide(self, *extra, **options):
        return self.as_orchestrator("decide", "--question", "Which database?", "--option", "Postgres", "--option", "MySQL",
                                    "--pick", "1", "--why", "We know it", "--easiest", "2", *extra, **options)

    def run_doc(self):
        return self.store.get("run", "run")

    def brief_of(self, name):
        return read(os.path.join(self.dir, "briefs", f"{name}.md"))

    def messages(self):
        return [(m["worker"], m["text"]) for m in self.store.all("outbox").values()]

    def feed_texts(self):
        return [e["text"] for e in self.store.events(feed=True)]

    def finish_branch(self, name, base=None):
        self.git("checkout", "-q", "-B", f"od/{self.run_id}/{name}")
        head = self.commit(f"work of {name}")
        self.store.update("worker", name, state="idle", commits=1, head=head, baseSha=base or self.run_doc()["base"])
        return head

    def pass_all_checks(self, name, head):
        base = self.store.get("worker", name)["baseSha"]
        self.store.put("gate", name, {"worker": name, "head": head, "base": base, "ok": True, "findings": [], "tests": {"verdict": "proves the change"}})
        self.store.put("verdict", name, {"worker": name, "head": head, "by": "judge", "verdict": "approve", "findings": []})
        self.store.put("live", name, {"worker": name, "head": head, "by": "tester", "what": "Logged in", "saw": "It works", "shots": []})


class UpTest(RunTest):
    def test_up_with_a_task_list(self):
        write(os.path.join(self.repo, "new.txt"), "not committed")
        tasks = "# Tonight\n- Fix the login page\n  It breaks on *small* phones\n- Add dark mode\n"
        said = self.up("--tasks", "-", stdin=tasks)

        run = self.run_doc()
        self.assertRegex(self.run_id, r"^shop-fixes-\d{4}-\d{4}$")
        self.assertEqual((run["state"], run["mode"], run["mainSession"], run["mainPane"]), ("active", "you", "main-1", MAIN_PANE))
        self.assertEqual((run["repo"], run["base"]), (self.repo, self.git("rev-parse", "HEAD")))
        self.assertEqual((run["gitName"], run["gitEmail"]), ("Ada", "ada@example.com"))

        requests = self.store.all("request")
        self.assertEqual(list(requests), ["R1", "R2"])
        self.assertIn("It breaks on *small* phones", requests["R1"]["text"])
        [(worker, text)] = self.messages()
        self.assertEqual(worker, "orchestrator")
        self.assertTrue(text.startswith("[overdrive]"))
        self.assertIn("R2: Add dark mode", text)

        orchestrator = self.store.get("worker", "orchestrator")
        self.assertEqual((orchestrator["state"], orchestrator["role"], orchestrator["wantHost"]), ("queued", "orchestrator", "air"))
        brief = self.brief_of("orchestrator")
        self.assertIn(self.run_id, brief)
        for placeholder in ("{project}", "{run}", "{cwd}", "{repo}", "{base}"):
            self.assertNotIn(placeholder, brief)

        self.assertIn("uncommitted changes in 1 files", said)
        self.assertIn(run["landing"]["why"], said)
        self.assertIn(["keep-awake", str(MAIN_PANE), "on"], self.tern_calls())

    def test_landing_can_be_chosen(self):
        self.up("--landing", "local")
        self.assertEqual(self.run_doc()["landing"]["mode"], "local")

    def test_unfinished_commits_of_the_owner_are_not_merged_along(self):
        self.git("checkout", "-q", "-b", "wip")
        for number in range(7):
            self.commit(f"unfinished {number}")
        said = self.cli("up", "--project", "X", code=1)
        for part in ("7 commits not on main", "unfinished 6", "--base main", "--landing local"):
            self.assertIn(part, said)
        self.assertNotIn("unfinished 0", said)
        self.assertFalse(os.path.exists(os.path.join(self.home, "runs")))

        self.up("--landing", "local")
        self.assertIn("unfinished 6", self.cli("full-send", code=1))
        self.assertEqual(self.run_doc()["landing"]["mode"], "local")

    def test_the_named_base_leaves_unfinished_commits_out(self):
        self.git("checkout", "-q", "-b", "wip")
        self.commit("unfinished")
        self.up("--base", "main")
        self.assertEqual(self.run_doc()["landing"]["mode"], "merge")

    def test_full_send_keeps_pull_requests(self):
        origin = os.path.join(self.tmp, "aslaii", "shop.git")
        subprocess.run(["git", "clone", "-q", "--bare", self.repo, origin], check=True, env=self.env)
        self.git("remote", "add", "origin", f"file://{origin}")
        self.git("fetch", "-q", "origin")
        self.up("--landing", "pr")
        self.assertEqual(self.run_doc()["landing"]["mode"], "pr")
        for _ in range(2):
            self.cli("full-send")
            self.assertEqual(self.run_doc()["landing"]["mode"], "full-send")

    def test_a_run_gets_its_own_session_and_the_shared_board(self):
        self.up()
        calls = self.tern_calls()
        self.assertEqual([c[2] for c in calls if c[:2] == ["new", "session"]], ["Shop Fixes", "Overdrive"])
        self.assertIn(["unpark", str(MAIN_PANE), "Shop Fixes"], calls)
        self.assertIn(["rename", str(MAIN_PANE), "MAIN: Shop Fixes"], calls)

    def test_a_second_run_uses_the_board_that_is_open(self):
        board = {"id": BOARD_PANE, "focused": False, "exited": None, "args": ["-c", "python3 /x/overdrive/lib/board.py"]}
        main = {"id": MAIN_PANE, "focused": True}
        self.set_sessions({"name": "work", "shown": True, "tabs": [{"shown": True, "blocks": [main]}]},
                          {"name": "Overdrive", "shown": False, "tabs": [{"shown": True, "blocks": [board]}]})
        self.up()
        self.assertEqual([c[2] for c in self.tern_calls() if c[0] == "new"], ["Shop Fixes"])

    def test_main_returns_to_its_old_session_when_the_move_fails(self):
        tern = os.path.join(self.bin, "tern")
        write(tern, FAKE_TERN + "\nif sys.argv[1] == 'unpark' and 'Shop Fixes' in sys.argv: sys.exit('no window')\n", executable=True)
        self.assertIn("This conversation stays where it is", self.up())
        self.assertIn(["unpark", str(MAIN_PANE)], self.tern_calls())

    def test_the_run_starts_when_tern_does_not_answer(self):
        said = self.up(OD_TERN="/does/not/exist")
        self.assertIn("overdrive board", said)
        self.assertEqual(self.run_doc()["state"], "active")

    def test_one_session_has_one_active_run(self):
        self.up()
        self.assertIn("overdrive down", self.refused("up", "--project", "Another"))

    def test_bad_input_leaves_no_run_behind(self):
        self.assertIn("--no-repo", self.refused("up", "--project", "X", "--cwd", self.home))
        self.assertIn("nope", self.refused("up", "--project", "X", "--base", "nope"))
        self.refused("up", "--project", "X", "--tasks", "-", stdin="no list here")
        self.refused("up", "--project", "X", PI_SESSION_ID="")
        self.refused("up", code=2)
        self.assertFalse(os.path.exists(os.path.join(self.home, "runs")))

    def test_it_works_through_a_symlink(self):
        link = os.path.join(self.bin, "overdrive")
        os.symlink(CLI, link)
        r = subprocess.run([link, "--help"], capture_output=True, text=True, env=self.env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("readreport", r.stdout)


class OwnerTest(RunTest):
    def setUp(self):
        super().setUp()
        self.up()

    def test_ask_keeps_the_owners_words(self):
        words = "Make the button \"blue\" & bold;\nnot $GREEN, 100%"
        self.assertIn("R1", self.cli("ask", "-", stdin=words))
        self.assertEqual(self.store.get("request", "R1")["text"], words)
        [(worker, text)] = self.messages()
        self.assertEqual(worker, "orchestrator")
        self.assertTrue(text.startswith("[overdrive]") and text.endswith(words) and "R1" in text, text)
        self.refused("ask", "  ")

    def test_answer_by_number_keeps_the_gate_closed(self):
        self.decide("--gate", "push")
        said = self.cli("answer", "d1", "2")
        d = self.store.get("decision", "D1")
        self.assertEqual((d["state"], d["answer"], d["answeredBy"]), ("answered", "MySQL", "you"))
        self.assertIn("overdrive allow push", said)
        self.assertEqual(self.run_doc()["allow"], [])

    def test_answer_with_approve_opens_only_that_gate(self):
        self.decide("--gate", "push")
        self.decide()
        self.refused("answer", "D2", "1", "--approve")
        self.assertEqual(self.store.get("decision", "D2")["state"], "open")
        self.cli("answer", "D1", "1", "--approve")
        self.assertEqual(self.run_doc()["allow"], ["push"])

    def test_answer_in_free_words(self):
        self.decide()
        self.cli("answer", "D1", "Neither, use files")
        self.assertEqual(self.store.get("decision", "D1")["answer"], "Neither, use files")
        self.assertIn("D1", self.refused("answer", "D9", "1"))

    def test_decide_opens_for_the_owner(self):
        self.decide()
        self.assertEqual(self.store.get("decision", "D1")["state"], "open")
        self.assertTrue(any("D1" in t for t in self.feed_texts()))
        shown = self.cli("decision", "D1")
        for part in ("Which database?", "1. Postgres", "2. MySQL", "We know it"):
            self.assertIn(part, shown)

    def test_decide_while_the_owner_sleeps(self):
        self.cli("sleep")
        self.decide()
        self.decide("--gate", "money")
        self.assertEqual([d["state"] for d in self.store.all("decision").values()], ["advising", "open"])
        self.assertFalse(any("D1" in t for t in self.feed_texts()))

    def test_decide_refuses_numbers_that_are_no_option(self):
        base = ("decide", "--question", "Q", "--why", "W", "--option", "A")
        for rest in (("--pick", "1", "--easiest", "1"), ("--option", "B", "--pick", "3", "--easiest", "1"),
                     ("--option", "B", "--pick", "1", "--easiest", "0")):
            self.refused(*base, *rest)
        self.assertEqual(self.store.all("decision"), {})

    def test_sleep_and_awake(self):
        self.cli("sleep", "--until", "07:00")
        run = self.run_doc()
        wake = datetime.datetime.fromisoformat(run["wakeAt"])
        ahead = wake - datetime.datetime.now().astimezone()
        self.assertEqual((run["mode"], wake.hour, wake.minute), ("sleep", 7, 0))
        self.assertTrue(datetime.timedelta(0) < ahead <= datetime.timedelta(hours=25))

        self.decide("--gate", "money")
        self.assertIn("Which database?", self.cli("awake"))
        run = self.run_doc()
        self.assertEqual((run["mode"], run["wakeAt"]), ("you", None))
        self.assertTrue(self.store.get("cursor", "catchup")["at"])
        self.refused("sleep", "--until", "late")

    def test_catchup_works_on_a_finished_run(self):
        self.decide("--gate", "money")
        self.store.update("run", "run", state="done")
        self.assertIn("Which database?", self.cli("catchup", "--since", "8h", "--all"))
        self.refused("catchup", "--since", "yesterday-ish")

    def test_pause_go_and_gates(self):
        self.cli("pause")
        self.assertEqual(self.run_doc()["state"], "paused")
        self.cli("go")
        self.assertEqual(self.run_doc()["state"], "active")
        self.cli("allow", "push")
        self.cli("allow", "push")
        self.assertEqual(self.run_doc()["allow"], ["push"])
        self.cli("deny", "push")
        self.assertEqual(self.run_doc()["allow"], [])
        self.refused("allow", "everything", code=2)

    def test_the_orchestrator_cannot_speak_for_the_owner(self):
        self.decide("--gate", "push")
        for command in (("allow", "push"), ("answer", "D1", "1", "--approve"), ("full-send",), ("down",), ("awake",)):
            self.refused(*command, OD_ROLE="orchestrator", OD_RUN=self.run_id)
        self.assertEqual(self.store.get("decision", "D1")["state"], "open")
        self.assertEqual(self.run_doc()["state"], "active")

    def unread(self):
        return [e["text"] for e in json.loads(self.cli("feed", "--unread"))["events"]]

    def test_news_stays_unread_until_main_has_told_it(self):
        self.store.event("news", "orchestrator", "First news", feed=True)
        self.store.event("start", "login", "Only for the log")
        self.assertEqual(self.unread(), ["First news"])
        self.assertEqual(self.unread(), ["First news"])
        seen = self.store.events(feed=True)[-1]["seq"]
        self.store.event("news", "orchestrator", "Second news", feed=True)
        self.cli("feed", "--seen", str(seen))
        self.assertEqual(self.unread(), ["Second news"])

    def test_main_stops_asking_only_when_the_end_of_the_run_was_told(self):
        pointer = os.path.join(self.home, "mains", "main-1")
        self.assertEqual(read(pointer), self.run_id)
        self.store.event("run_ended", None, "The run is over", feed=True)
        self.store.update("run", "run", state="done")
        ask = ("feed", "--run", self.run_id)
        self.assertEqual(len(json.loads(self.cli(*ask, "--unread"))["events"]), 1)
        self.assertTrue(os.path.exists(pointer))
        self.cli(*ask, "--seen", str(self.store.events(feed=True)[-1]["seq"]))
        self.cli(*ask, "--unread")
        self.assertFalse(os.path.exists(pointer))

    def test_report(self):
        for text in ("Fix the login page", "Add dark mode", "Paint it green"):
            self.cli("ask", text)
        self.as_orchestrator("done", "R1", "--proof", "14 tests pass", "--no-code")
        self.as_orchestrator("drop", "R3", "--why", "R2 covers it")
        self.decide()
        self.store.update("decision", "D1", state="answered", answer="Postgres", answeredBy="overdrive", reason="both agreed", answeredAt=now_iso())
        self.decide("--gate", "money")
        self.start()
        self.store.update("worker", "login", revived=2)
        self.store.put("owned", "1", {"id": "1", "host": "air", "worker": "login", "kind": "path", "ref": "/tmp/x", "state": "kept", "note": "in use"})
        self.store.put("model", "a", {"model": "a", "cost": 1.25})
        self.store.put("model", "b", {"model": "b", "cost": 2.5})
        said = self.cli("report")
        for part in ("R1: Fix the login page. Proof: 14 tests pass", "R2 (open): Add dark mode", "Why: R2 covers it", "Postgres. Why: both agreed",
                     "D2: Which database? (it spends money)", "Login page (login): 2 times", "/tmp/x", "$3.75"):
            self.assertIn(part, said)
        self.assertTrue(any("R1 is done" in t for t in self.feed_texts()))
        self.refused("done", "R1", "--proof", "again", "--no-code")

    def test_status_stays_within_30_lines(self):
        for n in range(20):
            self.store.put("worker", f"w{n}", {**self.store.get("worker", "orchestrator"), "name": f"w{n}"})
            self.store.add("request", "R", {"text": f"Task {n}", "state": "open", "at": now_iso()})
            self.store.add("decision", "D", {"question": f"Question {n}", "state": "open", "gate": None})
        lines = self.cli("status").splitlines()
        self.assertLessEqual(len(lines), 30)
        self.assertIn(self.run_id, lines[0])

    def test_down_waits_until_the_run_is_done(self):
        self.start()
        self.store.update("worker", "login", state="running")
        down = self.background("down")
        self.assertIn("login", down.stdout.readline())
        self.assertEqual(self.run_doc()["state"], "stopping")
        self.store.update("worker", "login", state="done")
        self.store.event("run_ended", None, "The run is over", feed=True, removed=["simulator iPhone"], kept=["wt/login"])
        self.store.update("run", "run", state="done", leftovers=["wt/login has uncommitted changes"])
        said = down.stdout.read()
        self.assertEqual(down.wait(10), 0)
        self.assertIn("Removed: simulator iPhone", said)
        self.assertIn("Kept: wt/login has uncommitted changes", said)
        self.refused("ask", "One more thing", "--run", self.run_id)
        self.assertIn("Shop Fixes", self.cli("report", "--run", self.run_id))
        self.assertIn(["rename", str(MAIN_PANE), ""], self.tern_calls())

    def test_check_shows_problems_first(self):
        write(os.path.join(self.bin, "ssh"), FAKE_SSH, executable=True)
        host = {"name": "far-mac", "ssh": "far", "max": 1, "can": ["ios"]}
        write(os.path.join(self.home, "hosts.json"), json.dumps({"far": host}))
        self.decide()
        self.cli("allow", "money")
        leftover = os.path.join(self.home, "runs", "check")
        os.mkdir(leftover)
        lines = self.cli("check").splitlines()
        self.assertTrue(lines[0].startswith("NOT OK far-mac, login:"), lines)
        self.assertTrue(lines[1].startswith("ok"), lines)
        self.assertIn("D1", lines[2])
        self.assertIn("push", lines[3])
        self.assertNotIn("money", lines[3])
        self.assertFalse(os.path.exists(leftover))
        self.assertTrue(read(os.path.join(self.bin, "ssh-command")).endswith("; rm -rf ~/.omp/overdrive/runs/check"))


class StartTest(RunTest):
    def setUp(self):
        super().setUp()
        self.up()
        self.cli("ask", "Fix the login page")

    def test_start_queues_a_worker_with_its_brief(self):
        self.start("login", "--for", "R1", "--needs", "ios,browser", "--heavy", "--docs", "--bug")
        w = self.store.get("worker", "login")
        self.assertEqual((w["state"], w["role"], w["model"]), ("queued", "worker", "anthropic/claude-opus-5-6:medium"))
        self.assertEqual((w["needs"], w["heavy"], w["requests"], w["docs"], w["bug"]), (["ios", "browser"], True, ["R1"], True, True))
        self.assertEqual((w["base"], w["useRepo"]), (self.run_doc()["base"], True))
        self.assertEqual(len(w["sessionId"]), 36)
        brief = self.brief_of("login")
        self.assertTrue(brief.rstrip().endswith("Fix the login page."))
        self.assertIn("reports/login.md", brief)
        for placeholder in ("{title}", "{report}", "{role}"):
            self.assertNotIn(placeholder, brief)

    def test_a_second_worker_can_use_the_brief_of_the_first(self):
        self.start("login")
        self.start("login-2", "--brief", os.path.join(self.dir, "briefs", "login.md"))
        brief = self.brief_of("login-2")
        self.assertIn("reports/login-2.md", brief)
        self.assertNotIn("reports/login.md", brief)

    def test_a_reviewer_starts_from_the_reviewed_branch(self):
        self.git("branch", "feature")
        self.start("review", "--role", "reviewer", "--model", "fable-high", "--base", "feature")
        w = self.store.get("worker", "review")
        self.assertEqual((w["base"], w["role"]), ("feature", "reviewer"))

    def test_a_quality_reviewer_is_told_which_commit_to_judge(self):
        self.start("login", "--for", "R1")
        head = self.finish_branch("login")
        self.start("judge", "--role", "quality", "--model", "fable-high", "--base", f"od/{self.run_id}/login")
        self.assertIn(head, self.brief_of("judge"))
        self.start("judge-2", "--role", "quality", "--model", "fable-high", "--base", "main", code=1)

    def test_a_quality_review_runs_on_fable_unless_its_limit_is_used_up(self):
        self.start("login", "--for", "R1")
        self.finish_branch("login")
        judge = ("--role", "quality", "--base", f"od/{self.run_id}/login", "--model")
        self.start("judge", *judge, "opus-high", code=1)
        soon, past = (time.time() + 3600) * 1000, (time.time() - 3600) * 1000

        def set_fable(used, resets_at):
            limit = {"provider": "anthropic", "id": "anthropic:7d:fable", "label": "Claude 7 Day (Fable)", "used": used, "resetsAt": resets_at}
            self.store.put("limits", "all", {"at": now_iso(), "items": [limit]})

        for used, resets_at in ((0.5, soon), (1.0, past)):
            set_fable(used, resets_at)
            self.start("judge", *judge, "opus-high", code=1)
        set_fable(1.0, soon)
        self.start("judge", *judge, "deepseek-low", code=1)
        self.start("judge", *judge, "opus-high")

    def test_bad_input_is_refused(self):
        self.start("taken")
        bad = [("Bad_Name",), ("orchestrator",), ("taken",), ("a", "--model", "gpt"), ("a", "--model", "fable-high"),
               ("a", "--needs", "windows"), ("a", "--needs", "linux,ios"), ("a", "--host", "moon"), ("a", "--host", "laptop", "--needs", "ios"),
               ("a", "--for", "R9"), ("a", "--base", "nope"), ("a", "--brief", "/no/such/file")]
        for args in bad:
            with self.subTest(args=args):
                said = self.start(*args, code=1)
                self.assertEqual(len(said.strip().splitlines()), 1, said)
        self.start("a", code=1, stdin="  \n")
        self.start("a", "--role", "lander", code=2)
        self.assertEqual(list(self.store.all("worker")), ["orchestrator", "taken"])

    def test_say_and_stop(self):
        self.start()
        self.as_orchestrator("say", "login", "Look at the footer too")
        self.assertIn(("login", "Look at the footer too"), self.messages())
        self.as_orchestrator("stop", "login")
        self.assertTrue(self.store.get("worker", "login")["stopRequested"])
        self.store.update("worker", "login", state="done")
        self.as_orchestrator("say", "login", "Hello?", code=1)
        self.as_orchestrator("stop", "orchestrator", code=1)


class LandTest(RunTest):
    def setUp(self):
        super().setUp()
        self.up()
        self.cli("ask", "Fix the login page")
        self.start("login", "--for", "R1")
        self.head = self.finish_branch("login")

    def test_nothing_lands_without_every_check(self):
        said = self.as_orchestrator("land", "login", code=1)
        self.assertGreaterEqual(len(said.strip().splitlines()), 4, said)
        self.assertNotIn("land-login", self.store.all("worker"))

    def test_the_checked_commit_lands_once(self):
        self.pass_all_checks("login", self.head)
        self.assertIn("tests: proves the change", self.as_orchestrator("land", "login"))
        lander = self.store.get("worker", "land-login")
        self.assertEqual((lander["role"], lander["base"], lander["needs"]), ("lander", self.head, ["local"]))
        self.assertIn(self.head, self.brief_of("land-login"))
        self.as_orchestrator("land", "login", code=1)

    def test_landing_says_when_no_tests_were_run(self):
        self.pass_all_checks("login", self.head)
        self.store.update("gate", "login", tests={"verdict": "no test"})
        self.assertIn("no tests were run", self.as_orchestrator("land", "login"))

    def test_a_commit_nobody_checked_does_not_land(self):
        self.pass_all_checks("login", self.head)
        self.commit("one more thing")
        self.as_orchestrator("land", "login", code=1)
        self.assertNotIn("land-login", self.store.all("worker"))

    def close(self, *extra, **options):
        return self.as_orchestrator("done", "R1", "--proof", "Seen", *extra, **options)

    def test_a_request_closes_only_after_its_work_landed_and_was_used(self):
        self.assertIn("overdrive land login", self.close(code=1))
        self.assertIn("--no-code", self.close("--no-code", code=1))
        self.store.put("landed", "login", {"worker": "login", "state": "failed"})
        self.close(code=1)
        self.store.put("landed", "login", {"worker": "login", "state": "merged"})
        self.close(code=1)
        self.pass_all_checks("login", self.head)
        self.close()
        self.assertEqual(self.store.get("request", "R1")["state"], "done")

    def test_landing_a_follow_up_covers_the_work_it_builds_on_once_that_is_checked(self):
        self.start("login-2", "--for", "R1", "--base", f"od/{self.run_id}/login")
        self.pass_all_checks("login-2", self.finish_branch("login-2", base=self.head))
        said = self.as_orchestrator("land", "login-2", code=1)
        self.assertIn("builds on login, which may not land yet", said)
        self.store.put("landed", "login-2", {"worker": "login-2", "state": "merged"})
        self.assertIn("login is not landed", self.close(code=1))

        self.store.delete("landed", "login-2")
        self.pass_all_checks("login", self.head)
        self.as_orchestrator("land", "login-2")
        self.store.put("landed", "login-2", {"worker": "login-2", "state": "merged"})
        self.close()

    def test_parts_joined_into_a_landed_change_need_no_checks_of_their_own(self):
        base_branch = f"od/{self.run_id}/login"
        self.start("part", "--for", "R1", "--base", base_branch)
        self.finish_branch("part", base=self.head)
        self.git("checkout", "-q", base_branch)
        joined = self.commit("join")
        self.store.update("worker", "login", head=joined, commits=2)
        self.pass_all_checks("login", joined)
        self.store.put("landed", "login", {"worker": "login", "state": "merged", "head": joined})
        self.assertIn("part is not landed", self.close(code=1))

        self.git("merge", "-q", "--no-ff", "-m", "bring in the part", f"od/{self.run_id}/part")
        joined = self.git("rev-parse", "HEAD")
        self.store.update("worker", "login", head=joined, commits=4)
        self.store.update("landed", "login", head=joined)
        self.assertIn("part is not landed", self.close(code=1))
        self.pass_all_checks("login", joined)
        self.close()

    def test_a_fix_after_the_landing_has_to_land_too(self):
        self.pass_all_checks("login", self.head)
        self.store.put("landed", "login", {"worker": "login", "state": "merged", "head": self.head})
        self.store.update("worker", "login", head=self.commit("fix what the live check found"), commits=2)
        self.assertIn("overdrive land login", self.close(code=1))
        self.store.update("landed", "login", head=self.git("rev-parse", "HEAD"))
        self.close()

    def test_a_landing_that_turned_out_false_keeps_the_request_open(self):
        self.pass_all_checks("login", self.head)
        self.store.put("landed", "login", {"worker": "login", "state": "failed", "head": self.head, "note": "abc is not on main"})
        self.assertIn("abc is not on main", self.close(code=1))
        self.assertIn("abc is not on main", self.cli("report"))

    def test_a_failed_attempt_can_be_given_up(self):
        self.as_orchestrator("abandon", "login", "--why", "Too slow", code=1)
        self.store.update("worker", "login", state="failed")
        self.start("login-2", "--for", "R1")
        self.git("checkout", "-q", "main")
        head = self.finish_branch("login-2")
        self.pass_all_checks("login-2", head)
        self.store.put("landed", "login-2", {"worker": "login-2", "state": "merged", "head": head})
        self.assertIn("login is not landed", self.close(code=1))
        self.store.update("worker", "login-2", state="done")
        self.as_orchestrator("abandon", "login-2", "--why", "Not wanted", code=1)
        self.as_orchestrator("abandon", "login", "--why", "login-2 solved it another way")
        self.close()
        self.as_orchestrator("land", "login", code=1)
        self.assertIn("login-2 solved it another way", self.cli("report"))


class WorkerTest(CliTest):
    def setUp(self):
        super().setUp()
        self.dir = os.path.join(self.tmp, "remote-run")
        os.makedirs(os.path.join(self.dir, "inbox"))
        self.env.update(OD_ROLE="worker", OD_RUN="r", OD_DIR=self.dir, OD_WORKER="login")

    def set_holder(self, holder):
        path = os.path.join(self.dir, "ctl.json")
        write(path + ".new", json.dumps({"locks": {"phone": {"holder": holder, "queue": []}}}))
        os.replace(path + ".new", path)

    def inbox(self):
        path = os.path.join(self.dir, "inbox", "login.jsonl")
        return [json.loads(line) for line in read(path).splitlines()] if os.path.exists(path) else []

    def lock_words(self):
        return [(i["kind"], i["name"]) for i in self.inbox()]

    def test_lock_is_granted(self):
        lock = self.background("lock", "phone", "--wait", "20")
        wait_for(self.inbox)
        self.set_holder("login")
        self.assertEqual(lock.wait(10), 0)
        self.assertEqual(self.lock_words(), [("lock", "phone")])

    def test_lock_held_by_another_says_what_to_run_again(self):
        self.set_holder("search")
        said = self.cli("lock", "phone", "--wait", "1", code=3)
        self.assertIn("search", said)
        self.assertIn("overdrive lock phone --wait 1", said)

    def test_an_old_grant_does_not_count_after_unlock(self):
        self.set_holder("login")
        self.cli("lock", "phone")
        self.cli("unlock", "phone")
        self.cli("lock", "phone", "--wait", "1", code=3)
        self.assertEqual(self.lock_words(), [("unlock", "phone")])
        again = self.background("lock", "phone", "--wait", "20")
        self.set_holder(None)
        wait_for(lambda: self.lock_words()[-1] == ("lock", "phone"))
        self.set_holder("login")
        self.assertEqual(again.wait(10), 0)

    def test_own(self):
        self.cli("own", "pid", str(os.getpid()))
        self.cli("own", "path", "/tmp/some-build")
        pid, path = self.inbox()
        started = subprocess.run(["ps", "-o", "lstart=", "-p", str(os.getpid())], capture_output=True, text=True,
                                 env={**os.environ, "LC_ALL": "C", "TZ": "UTC"}).stdout.strip()
        self.assertEqual((pid["kind"], pid["what"], pid["ref"], pid["start"]), ("own", "pid", str(os.getpid()), started))
        self.assertEqual((path["what"], path["ref"]), ("path", os.path.realpath("/tmp/some-build")))
        self.refused("own", "pid", "abc")
        self.refused("own", "simulator", "iPhone 17")

    def test_the_gate_stops_a_comment_until_it_is_kept(self):
        base = self.git("rev-parse", "HEAD")
        write(os.path.join(self.repo, "app.py"), "total = 1\n# add one to the total\ntotal = total + 1\n")
        self.git("add", "app.py")
        head = self.commit("count")
        self.assertIn("app.py:2", self.cli("gate", OD_BASE=base, code=1))
        self.cli("keep", "app.py:2", "--why", "The API counts from one")
        self.cli("gate", OD_BASE=base)
        stopped, kept = self.inbox()
        self.assertEqual((stopped["kind"], stopped["worker"], stopped["head"], stopped["ok"]), ("gate", "login", head, False))
        self.assertEqual((kept["ok"], kept["keeps"][0]["file"], kept["keeps"][0]["line"]), (True, "app.py", 2))
        self.refused("gate")

    def test_the_gate_tells_a_bug_fix_without_a_failing_test(self):
        base = self.git("rev-parse", "HEAD")
        self.commit("fix")
        self.assertIn("no test fails on the old code", self.cli("gate", OD_BASE=base, OD_BUG="1"))
        self.assertNotIn("no test fails on the old code", self.cli("gate", OD_BASE=base))

    def test_only_an_approval_can_excuse_the_missing_bug_test(self):
        head = self.git("rev-parse", "HEAD")
        self.cli("verdict", "search", "approve", "--head", head, "--no-bug-test", "Only a phone shows it", OD_ROLE="quality")
        self.assertEqual(self.inbox()[0]["noBugTest"], "Only a phone shows it")
        self.refused("verdict", "search", "changes", "--head", head, "--finding", "x", "--no-bug-test", "y", OD_ROLE="quality")

    def test_a_verdict_by_another_model_than_fable_says_so(self):
        head = self.git("rev-parse", "HEAD")
        for model in ("anthropic/claude-fable-5-2:high", "anthropic/claude-opus-5-6:high"):
            self.cli("verdict", "search", "approve", "--head", head, OD_ROLE="quality", OD_MODEL=model)
        by_fable, by_opus = [item["by"] for item in self.inbox()]
        self.assertEqual(by_fable, "login")
        self.assertIn("Opus high, because Fable's weekly limit was used up", by_opus)

    def test_verdict_and_live_name_the_exact_commit_of_another_worker(self):
        head = self.git("rev-parse", "HEAD")
        self.cli("verdict", "search", "approve", "--head", head[:8], OD_ROLE="quality")
        self.cli("live", "search", "--head", head, "--what", "Searched for shoes", "--saw", "Ten results")
        verdict, live = self.inbox()
        self.assertEqual((verdict["worker"], verdict["head"], verdict["by"], verdict["verdict"]), ("search", head, "login", "approve"))
        self.assertEqual((live["worker"], live["head"], live["saw"]), ("search", head, "Ten results"))
        self.refused("verdict", "search", "approve", "--head", head)
        self.refused("verdict", "login", "approve", "--head", head, OD_ROLE="quality")
        self.refused("verdict", "search", "changes", "--head", head, OD_ROLE="quality")
        self.refused("live", "login", "--head", head, "--what", "x", "--saw", "y")
        self.assertEqual(len(self.inbox()), 2)

    def test_live_keeps_copies_of_the_screenshots(self):
        head = self.git("rev-parse", "HEAD")
        shots = [os.path.join(self.tmp, name) for name in ("cart.PNG", "home.jpg", "later.png")]
        for shot in shots:
            write(shot, f"picture of {os.path.basename(shot)}")

        def live(*files):
            pairs = [part for file in files for part in ("--shot", file)]
            return ("live", "search", "--head", head, "--what", "Searched", "--saw", "Ten results", *pairs)

        self.refused(*live(shots[0], "/no/such/shot.png"))
        self.assertEqual(self.inbox(), [])
        self.cli(*live(*shots[:2]))
        self.cli(*live(shots[2]))
        for shot in shots:
            os.remove(shot)
        first, second = self.inbox()
        self.assertEqual(first["shots"], ["reports/shots/search-1.png", "reports/shots/search-2.jpg"])
        self.assertEqual(second["shots"], ["reports/shots/search-3.png"])
        kept = [read(os.path.join(self.dir, path)) for path in first["shots"] + second["shots"]]
        self.assertEqual(kept, ["picture of cart.PNG", "picture of home.jpg", "picture of later.png"])

    def test_landed_and_flag(self):
        head = self.git("rev-parse", "HEAD")
        self.refused("landed", "search", "--state", "merged", "--commit", head)
        self.refused("landed", "search", "--state", "merged", OD_ROLE="lander")
        self.cli("landed", "search", "--state", "merged", "--commit", head, OD_ROLE="lander")
        self.cli("flag", "Copied date code", "--where", "src/date.ts:4", "--why", "Five copies", "--fix", "Use formatDate")
        landed, flag = self.inbox()
        self.assertEqual((landed["kind"], landed["worker"], landed["state"], landed["commit"]), ("landed", "search", "merged", head))
        self.assertEqual((flag["kind"], flag["name"], flag["where"], flag["by"]), ("flag", "Copied date code", "src/date.ts:4", "login"))

    def test_other_commands_are_refused(self):
        for command in (("status",), ("start", "x"), ("allow", "push"), ("up", "--project", "X"), ("land", "search")):
            self.assertIn("report", self.refused(*command))
        self.assertFalse(os.path.exists(os.path.join(self.dir, "state.db")))
        self.assertFalse(os.path.exists(os.path.join(self.home, "runs")))


if __name__ == "__main__":
    unittest.main()
