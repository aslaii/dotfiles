import atexit, contextlib, io, json, os, queue, shutil, subprocess, sys, tempfile, time, unittest, uuid
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "lib"))
if "common" not in sys.modules:
    os.environ["OVERDRIVE_HOME"] = tempfile.mkdtemp(prefix="overdrive-test-")
    atexit.register(shutil.rmtree, os.environ["OVERDRIVE_HOME"], True)
import advise, common, daemon as D, place, store

DEEPSEEK, OPUS, BOSS = common.MODELS["deepseek-low"], common.MODELS["opus-medium"], common.ORCHESTRATOR
CONFIG = {
    "air": {"name": "This Mac", "ssh": None, "max": 3, "maxRam": 0.88, "maxCpu": 0.9, "extra": 0.0,
            "can": ["local", "mac", "ios", "android", "browser"]},
    "laptop": {"name": "aslaii-laptop", "ssh": "aslaii-laptop", "max": 3, "maxRam": 0.75, "maxCpu": 0.9, "extra": 0.0,
               "can": ["linux", "android", "browser"]},
    "pro": {"name": "macbook-pro", "ssh": "JR", "max": 2, "maxRam": 0.75, "maxCpu": 0.6, "extra": 0.4,
            "can": ["mac", "ios", "android", "browser"]},
}


def worker(name, **fields):
    return {"name": name, "title": f"Job {name}", "role": "worker", "model": DEEPSEEK, "needs": [], "heavy": False, "wantHost": None,
            "requests": [], "base": None, "useRepo": False, "state": "queued", "host": None, "branch": None,
            "sessionId": str(uuid.uuid4()), "queuedAt": store.now_iso(), "revived": 0, **fields}


class Placement(unittest.TestCase):
    def setUp(self):
        self.hosts = {key: {"online": True, "cpu": 0.2, "ram": 0.4} for key in CONFIG}

    def choose(self, live=(), used=0.1, back_s=None, **fields):
        others = {f"w{n}": worker(f"w{n}", **{"state": "running", **doc}) for n, doc in enumerate(live)}
        return place.choose(worker("new", **fields), self.hosts, others, CONFIG, used, back_s)

    def test_least_busy_machine_wins(self):
        self.assertEqual(self.choose(), ("air", None))
        self.assertEqual(self.choose(live=[{"host": "air"}]), ("laptop", None))
        self.hosts["laptop"].update(cpu=0.85, ram=0.7)
        self.assertEqual(self.choose(live=[{"host": "air"}]), ("air", None))

    def test_full_machine(self):
        self.assertEqual(self.choose(live=[{"host": "laptop"}] * 3, wantHost="laptop"), (None, "waits for room on aslaii-laptop"))
        self.assertEqual(self.choose(live=[{"host": "laptop"}] * 2, wantHost="laptop"), ("laptop", None))

    def test_code_is_not_written_where_commits_need_a_passphrase(self):
        self.hosts["laptop"]["canCommit"] = False
        busy = [{"host": "air"}]
        self.assertEqual(self.choose(live=busy, role="worker", useRepo=True), ("air", None))
        self.assertEqual(self.choose(live=busy, role="quality"), ("laptop", None))
        self.assertEqual(self.choose(live=busy, role="worker", useRepo=False), ("laptop", None))
        self.assertIn("passphrase", self.choose(role="worker", useRepo=True, wantHost="laptop")[1])

    def test_offline_machine(self):
        self.hosts["pro"]["online"] = False
        self.assertEqual(self.choose(wantHost="pro"), (None, "waits for macbook-pro"))
        self.assertEqual(self.choose(needs=["ios"]), ("air", None))

    def test_busy_machine(self):
        self.hosts["air"]["ram"] = 0.88
        self.assertEqual(self.choose(needs=["local"]), (None, "waits for room on This Mac"))
        self.hosts["air"].update(ram=0.4, cpu=0.95)
        self.assertEqual(self.choose(needs=["local"]), (None, "waits for room on This Mac"))

    def test_needs(self):
        self.assertEqual(self.choose(needs=["linux", "browser"]), ("laptop", None))
        self.assertEqual(self.choose(needs=["linux", "ios"]), (None, "cannot start: no machine can do ios and linux"))
        self.assertEqual(self.choose(needs=["linux"], wantHost="pro"), (None, "cannot start: macbook-pro cannot do linux"))

    def test_one_heavy_job_per_machine(self):
        big = {"host": "air", "heavy": True}
        self.assertEqual(self.choose(live=[big], needs=["local"], heavy=True), (None, "waits for the other big job on This Mac"))
        self.assertEqual(self.choose(live=[big], needs=["local"]), ("air", None))

    def test_heavy_lander_waits_for_its_heavy_author_only_while_it_runs(self):
        def land(author_state):
            author = {"host": "air", "heavy": True, "state": author_state}
            return self.choose(live=[author], role="lander", needs=["local"], heavy=True, lands="w0")
        self.assertEqual(land("running"), (None, "waits for the other big job on This Mac"))
        for state in ("idle", "starting", "blocked", "held", "stopping", "reviving"):
            with self.subTest(author=state):
                self.assertEqual(land(state), ("air", None))

    def test_lander_does_not_wait_for_the_place_of_its_author(self):
        author, other = {"host": "air", "state": "running"}, {"host": "air"}
        lander = {"role": "lander", "needs": ["local"], "lands": "w0"}
        self.assertEqual(self.choose(live=[author, other, other], **lander), ("air", None))
        self.assertEqual(self.choose(live=[author, other, other, other], **lander), (None, "waits for room on This Mac"))

    def test_lander_waits_for_a_big_job_that_is_not_its_author(self):
        author, other = {"host": "air", "heavy": True, "state": "idle"}, {"host": "air", "heavy": True}
        lander = {"role": "lander", "needs": ["local"], "heavy": True}
        waits = (None, "waits for the other big job on This Mac")
        self.assertEqual(self.choose(live=[other], lands="gone", **lander), waits)
        self.assertEqual(self.choose(live=[author, {**other, "state": "idle"}], lands="w0", **lander), waits)

    def test_macbook_pro_takes_two_workers(self):
        self.assertEqual(self.choose(live=[{"host": "pro"}], wantHost="pro"), ("pro", None))
        self.assertEqual(self.choose(live=[{"host": "pro"}] * 2, wantHost="pro"), (None, "waits for room on macbook-pro"))

    def test_claude_limit(self):
        self.assertEqual(self.choose(model=OPUS, used=0.84), ("air", None))
        self.assertEqual(self.choose(model=OPUS, used=0.85, back_s=7800), (None, "waits for the Claude limit, back in 2h 10m"))
        self.assertEqual(self.choose(model=OPUS, used=None), (None, "waits for a fresh reading of the Claude limit"))
        self.assertEqual(self.choose(used=0.99), ("air", None))

    def test_orchestrator_ignores_room_and_limit(self):
        boss = worker(BOSS, model=OPUS)
        full = {f"w{n}": worker(f"w{n}", state="running", host="air") for n in range(3)}
        self.assertEqual(place.choose(boss, self.hosts, full, CONFIG, 0.99), ("air", None))
        three_with_boss = {BOSS: worker(BOSS, state="running", host="air"), **{k: full[k] for k in ("w0", "w1")}}
        self.assertEqual(place.choose(worker("new", needs=["local"]), self.hosts, three_with_boss, CONFIG, 0), ("air", None))


class Settling(unittest.TestCase):
    def settle(self, fable, neon):
        choice, _ = advise.settle({"options": ["a", "b", "c"], "pick": 1, "easiest": 3, "advice": {"fable": fable, "neon": neon}})
        return choice

    def test_settle(self):
        def says(choice, undo):
            return {"choice": choice, "why": "because", "undo": undo}
        failed = {"error": "timeout"}
        self.assertEqual(self.settle(says(2, 1), says(2, 3)), 2)
        self.assertEqual(self.settle(says(1, 1), failed), 1)
        self.assertEqual(self.settle(failed, says(2, 1)), 2)
        self.assertEqual(self.settle(says(1, 1), says(2, 2)), 3)
        self.assertEqual(self.settle(says(1, 2), says(2, 2)), 2)
        self.assertEqual(self.settle(failed, failed), 3)


class FakeNode:
    def __init__(self, case, key):
        self.case, self.key, self.ready = case, key, False

    def start(self):
        if self.key in self.case.down:
            raise D.NodeGone("no route to host")

    def close(self):
        self.ready = False

    def request(self, op, timeout=60, id=None, **fields):
        self.case.calls.append((self.key, op, {**fields, "id": id}))
        answer = self.case.answers.get(op, {})
        if isinstance(answer, Exception):
            raise answer
        return answer


class DaemonCase(unittest.TestCase):
    def setUp(self):
        self.run_id = f"run-{uuid.uuid4().hex[:8]}"
        os.makedirs(os.path.join(common.run_dir(self.run_id), "briefs"))
        self.store = common.open_store(self.run_id)
        self.addCleanup(self.store.db.close)
        self.store.put("run", "run", {
            "run": self.run_id, "project": "Shop", "cwd": "/shop", "repo": None, "base": None, "mode": "you", "state": "active",
            "startedAt": store.now_iso(), "wakeAt": None, "mainSession": "s", "mainPane": 1, "allow": [], "gitName": "n", "gitEmail": "e"})
        self.time = float(int(time.time()))
        self.used, self.resets_at, self.usage_fails = 0.1, self.time + 3600, False
        self.down, self.calls, self.git_calls, self.offsets = set(), [], [], {}
        self.hold_jobs, self.held_jobs = False, []
        self.answers = {
            "repo": {"path": f"/home/a/.omp/overdrive/runs/{self.run_id}/repo.git"}, "launch": {"pane": 7, "cwd": "/w"},
            "collect": {"head": "h" * 40, "ahead": 2, "dirty": False}, "clean": {"removed": ["worktree"], "kept": []},
            "finish": {"removed": ["folder"], "kept": []}}
        self.advice, self.woken, self.notifications = {}, [], []
        self.on_target, self.before_the_work, self.no_network = {"d" * 40}, set(), False
        self.work_is_on_a_branch, self.usage_fetches = True, 0
        for target, name, fake in ((D, "fetch_usage", self.usage), (D, "git", self.git), (D, "sync_code", lambda ssh: None),
                                   (D, "is_part_of", self.is_part_of),
                                   (D, "copy_records_home", lambda ssh, run: None),
                                   (D, "wake_pane", self.woken.append),
                                   (D, "notify_owner", lambda title, text: self.notifications.append(text)),
                                   (advise, "ask", lambda decision, cwd=None: self.advice[decision["id"]])):
            patch = mock.patch.object(target, name, fake)
            patch.start()
            self.addCleanup(patch.stop)
        self.start_daemon()

    def usage(self):
        self.usage_fetches += 1
        if self.usage_fails:
            raise RuntimeError("no network")
        limit = {"id": "anthropic:5h", "label": "Claude 5 Hour", "amount": {"usedFraction": self.used},
                 "window": {"resetsAt": self.resets_at * 1000, "durationMs": 18000000}}
        return {"reports": [{"provider": "anthropic", "fetchedAt": self.time * 1000, "limits": [limit]}]}

    def git(self, repo, *args, timeout=None):
        self.git_calls.append(args)
        if self.no_network and args[0] == "fetch":
            raise RuntimeError("could not read from remote repository")
        if args[0] == "for-each-ref":
            return "refs/heads/x" if self.work_is_on_a_branch else ""
        return "a" * 40

    def is_part_of(self, repo, older, newer):
        return bool(newer) and older in (self.before_the_work if newer == "b" * 40 else self.on_target)

    def spawn(self, work):
        if self.hold_jobs:
            self.held_jobs.append(work)
        else:
            work()

    def release_jobs(self):
        self.hold_jobs, jobs, self.held_jobs = False, self.held_jobs, []
        for work in jobs:
            work()

    def make_node(self, key, conf):
        self.nodes[key] = FakeNode(self, key)
        return self.nodes[key]

    def start_daemon(self):
        self.nodes = {}
        self.daemon = D.Daemon(self.run_id, self.store, CONFIG, make_node=self.make_node, spawn=self.spawn, clock=lambda: self.time)
        self.addCleanup(self.daemon.log_file.close)
        self.daemon.keep_awake = lambda: None

    def step(self, times=1, after=0.0):
        self.time += after
        for _ in range(times):
            for node in self.nodes.values():
                self.push(node, "host", cpu=0.2, ram=0.4, disk=0.5, cores=8, load=1.0, ramGB=16, freeGB=100, workers=0)
            self.daemon.tick()
            self.daemon.drain()

    def push(self, node, ev, **fields):
        self.daemon.on_push(node, {"ev": ev, **fields})

    def add(self, name, **fields):
        with open(os.path.join(common.run_dir(self.run_id), "briefs", f"{name}.md"), "w") as f:
            f.write("do it")
        self.store.put("worker", name, worker(name, **fields))

    def add_boss(self):
        self.add(BOSS, title="Orchestrator", role=BOSS, model=common.MODELS["opus-high"])

    def worker(self, name):
        return self.store.get("worker", name)

    def node_of(self, name):
        return self.nodes[self.worker(name)["host"]]

    def inbox(self, name, *items):
        self.offsets[name] = self.offsets.get(name, 0) + 10 * len(items)
        self.push(self.node_of(name), "inbox", worker=name, items=[{"t": 1, **i} for i in items], offset=self.offsets[name])

    def comes_up(self, *names):
        for name in names:
            self.push(self.node_of(name), "alive", worker=name, pid=100, start="Mon")
            self.inbox(name, {"kind": "start", "pid": 100, "sessionId": self.worker(name)["sessionId"], "sessionFile": "/s.jsonl"},
                       {"kind": "turn_start"})

    def running(self, *names, **fields):
        for name in names:
            self.add_boss() if name == BOSS else self.add(name, **fields)
        self.step(4)
        self.comes_up(*names)

    def crash(self, name, asked=False):
        self.push(self.node_of(name), "exit", worker=name, asked=asked)
        self.step(2)

    def asked(self, op, name=None):
        def about(fields):
            subject = fields.get("worker")
            return subject["name"] if isinstance(subject, dict) else subject
        return [f for _, o, f in self.calls if o == op and name in (None, about(f))]

    def boss_hears(self):
        return [f["text"] for f in self.asked("say", BOSS)]

    def events(self, type):
        return [e for e in self.store.events() if e["type"] == type]

    def feed(self):
        return [e["text"] for e in self.store.events(feed=True)]


class KeepingTheOwnerUpToDate(DaemonCase):
    def setUp(self):
        super().setUp()
        self.running(BOSS, "a", requests=["R1"])
        self.store.add("request", "R", {"text": "login", "state": "working"})

    def told(self):
        self.store.put("cursor", "feed", {"seq": self.store.events()[-1]["seq"]})

    def works(self, name="a"):
        self.inbox(name, {"kind": "tool", "name": "bash", "intent": "Running the tests"})

    def busy_for(self, minutes, told=True):
        for _ in range(minutes // 10):
            self.time += 600
            self.works()
            self.step()
            if told:
                self.told()

    def test_a_check_in_comes_every_half_hour_without_other_news(self):
        self.busy_for(20)
        self.assertEqual(self.feed(), [])
        with mock.patch.object(store, "now_iso", lambda: self.daemon.now()):
            self.busy_for(10)
            self.assertEqual(self.feed(), ["Check-in: 0 of 1 requests are closed, R1 open. Now: Job a (R1), running, for 30m, "
                                           "last step: Running the tests"])
            self.busy_for(20)
            self.store.event("news", BOSS, "Half of it works", feed=True)
            self.busy_for(20)
            self.assertEqual(len(self.events("check_in")), 1)
            self.busy_for(10)
            self.assertEqual(len(self.events("check_in")), 2)

    def test_a_check_in_says_that_a_worker_is_quiet(self):
        self.step(after=D.CHECK_IN_S)
        self.assertIn("no activity for 30m", self.feed()[0])

    def test_no_check_in_while_earlier_news_is_unread(self):
        self.store.event("news", BOSS, "Half of it works", feed=True)
        self.busy_for(60, told=False)
        self.assertEqual(self.events("check_in"), [])

    def test_no_check_in_when_the_owner_sleeps_or_only_he_can_go_on(self):
        self.store.update("run", "run", mode="sleep")
        self.busy_for(60)
        self.store.update("run", "run", mode="you")
        self.busy_for(20)
        self.assertEqual(self.events("check_in"), [])
        self.store.put("decision", "D1", {"id": "D1", "state": "open", "question": "Which one?"})
        self.inbox("a", {"kind": "turn_end"})
        self.step(after=D.CHECK_IN_S)
        self.assertEqual(self.events("check_in"), [])

    def test_no_check_in_without_open_requests(self):
        self.store.update("request", "R1", state="done")
        self.busy_for(60)
        self.assertEqual(self.feed(), [])

    def test_unread_news_wakes_main_and_then_reaches_the_owner_once(self):
        self.store.event("news", BOSS, "It works", feed=True)
        self.step(after=30)
        self.assertEqual(self.woken, [])
        self.step(5, after=40)
        self.assertEqual((self.woken, self.notifications), ([1], []))
        self.step(5, after=D.UNREAD_ALERT_S)
        self.step(5, after=D.UNREAD_ALERT_S)
        self.assertEqual((self.woken, self.notifications), ([1, 1, 1], ["It works"]))
        self.told()
        self.step(after=D.UNREAD_ALERT_S)
        self.assertEqual(len(self.woken), 3)

    def test_no_notification_while_the_owner_sleeps(self):
        self.store.update("run", "run", mode="sleep")
        self.store.event("news", BOSS, "It works", feed=True)
        self.step(after=D.UNREAD_ALERT_S)
        self.assertEqual((self.woken, self.notifications), ([1], []))

    def test_a_run_that_stands_still_reminds_the_orchestrator_and_then_tells_the_owner(self):
        self.inbox("a", {"kind": "turn_end"})
        self.inbox(BOSS, {"kind": "turn_end"})
        self.step(3, after=D.QUIET_S)
        self.step(3, after=D.NEWS_WAIT_S)
        reminders = [text for text in self.boss_hears() if "take the next step" in text]
        self.assertEqual((len(reminders), self.events("stalled")), (1, []))
        for _ in range(3):
            self.step(3, after=D.QUIET_S)
        self.assertEqual(len(self.events("stalled")), 1)
        self.assertEqual(len([text for text in self.boss_hears() if "take the next step" in text]), 1)

    def test_a_long_job_is_not_a_run_that_stands_still(self):
        self.inbox(BOSS, {"kind": "turn_end"})
        self.step(3, after=3 * D.QUIET_S)
        self.assertEqual(self.events("stalled"), [])
        self.assertFalse(any("take the next step" in text for text in self.boss_hears()))


class Starting(DaemonCase):
    def test_queued_worker_is_launched_once(self):
        self.store.add("request", "R", {"text": "login", "state": "open"})
        self.add("a", requests=["R1"])
        self.step(5)
        self.assertEqual(len(self.asked("launch", "a")), 1)
        self.assertEqual(self.worker("a")["state"], "starting")
        self.assertEqual(self.store.get("request", "R1")["state"], "working")
        self.comes_up("a")
        self.step(3, after=500)
        self.assertEqual(self.worker("a")["state"], "running")
        self.assertEqual(len(self.asked("launch", "a")), 1)

    def test_restart_while_starting_does_not_start_twice(self):
        self.add("a")
        self.step(4)
        self.start_daemon()
        self.step(4, after=10)
        self.comes_up("a")
        self.step(4, after=300)
        self.assertEqual(len(self.asked("launch", "a")), 1)

    def test_restart_with_a_lost_launch_starts_it_after_the_grace_time(self):
        self.add("a", state="starting", host="air")
        self.step(4)
        self.assertEqual(self.asked("launch"), [])
        self.step(2, after=D.LOST_LAUNCH_GRACE_S + 1)
        self.assertEqual(len(self.asked("launch", "a")), 1)

    def test_restart_hands_the_node_offsets_and_processes(self):
        self.running("a", wantHost="air")
        self.start_daemon()
        self.calls.clear()
        self.step(4)
        hello = next(f for key, op, f in self.calls if key == "air" and op == "hello")
        self.assertEqual(hello["offsets"], {"a": 20})
        self.assertEqual(hello["workers"], {"a": {"pid": 100, "start": "Mon"}})
        self.assertEqual(self.asked("launch"), [])
        self.push(self.nodes["air"], "inbox", worker="a", items=[{"kind": "turn_end"}], offset=20)
        self.assertEqual(self.worker("a")["state"], "running")

    def test_launch_that_keeps_failing_fails_the_worker(self):
        self.answers["launch"] = D.NodeRefused("the disk is full")
        self.add("a")
        self.step(3)
        for _ in range(3):
            self.step(2, after=11)
        self.assertEqual(self.worker("a")["state"], "failed")
        self.assertEqual(len(self.asked("launch", "a")), 3)
        self.assertEqual(len(self.events("worker_failed")), 1)

    def test_worker_waits_for_tern_after_a_machine_restart(self):
        self.running("a")
        self.answers["launch"] = D.NodeRefused("Tern does not answer on this machine. Open the Tern app there.")
        self.crash("a")
        for _ in range(5):
            self.step(2, after=D.RECONNECT_LAST_S + 1)
        self.assertEqual(self.worker("a")["state"], "reviving")
        self.answers["launch"] = {"pane": 8, "cwd": "/w"}
        self.step(2, after=D.RECONNECT_LAST_S + 1)
        self.comes_up("a")
        self.assertEqual((self.worker("a")["state"], self.worker("a")["refusedSince"]), ("running", None))

    def test_worker_fails_when_tern_stays_away(self):
        self.answers["launch"] = D.NodeRefused("Tern refused `new`. Check that the Tern app is open on this machine.")
        self.add("a")
        self.step(4)
        self.step(2, after=D.OFFLINE_S - 1)
        self.assertEqual(self.worker("a")["state"], "starting")
        self.step(2, after=D.RECONNECT_LAST_S + 1)
        self.assertEqual(self.worker("a")["state"], "failed")

    def test_stop_while_queued(self):
        self.down = set(CONFIG)
        self.add("a")
        self.step(2)
        self.store.add("outbox", "", {"worker": "a", "text": "", "stop": True})
        self.step()
        self.assertEqual(self.worker("a")["state"], "done")
        self.assertEqual(self.store.all("outbox"), {})

    def test_stop_while_the_launch_is_under_way(self):
        self.step(3)
        self.add("a")
        self.hold_jobs = True
        self.step()
        self.store.update("worker", "a", stopRequested=True)
        self.step(2)
        self.assertEqual(self.worker("a")["state"], "stopping")
        self.release_jobs()
        self.step(4)
        self.assertEqual(self.worker("a")["state"], "done")
        self.assertEqual([len(self.asked(op, "a")) for op in ("launch", "stop", "clean")], [1, 1, 1])


class Limits(unittest.TestCase):
    def test_gemini_is_read_from_the_table_that_agy_prints(self):
        table = ("Gemini Models\tWeekly Limit Remaining\t16%\t2026-12-27T22:24:14Z\n"
                 "Gemini Models\tFive Hour Limit Remaining\t100%\t\n"
                 "Claude and GPT models\tWeekly Limit Remaining\t85%\t2027-01-01T09:16:43Z")
        items = D.read_usage({"reports": [D.gemini_report(table)]}, None, 0)["items"]
        self.assertEqual([(i["id"], round(i["used"], 2), i["resetsAt"]) for i in items],
                         [("gemini-week", 0.84, 1798410254000), ("gemini-5h", 0, None)])

    def test_unreadable_gemini_table_does_not_lose_the_claude_reading(self):
        answers = ['{"reports": [{"provider": "anthropic"}]}', "Gemini Models\tWeekly Limit Remaining\tsoon\t"]
        with mock.patch.object(D, "run_command", side_effect=answers):
            self.assertEqual(D.fetch_usage(), {"reports": [{"provider": "anthropic"}]})

    def test_claude_limits_come_from_a_reply_when_omp_cannot_read_them(self):
        headers = {"anthropic-ratelimit-unified-5h-utilization": "0.19", "anthropic-ratelimit-unified-5h-reset": "1798427400",
                   "anthropic-ratelimit-unified-7d-utilization": "0.49", "anthropic-ratelimit-unified-7d-reset": "1798524000"}
        with mock.patch.object(D, "run_command", side_effect=['{"reports": []}', "token", ""]), \
                mock.patch.object(D, "claude_reply_headers", return_value=headers):
            limits = D.read_usage(D.fetch_usage(), None, 0)
        used, fullest = D.claude_use(limits, 0)
        self.assertEqual((used, fullest["id"], fullest["resetsAt"]), (0.49, "anthropic:7d", 1798524000000))

    def test_hold_stays_until_the_reset_or_until_there_is_clear_room(self):
        hold = {"limit": "Claude 5 Hour", "until": 2_000_000}

        def next_hold(used, now=1000):
            item = {"provider": "anthropic", "id": "anthropic:5h", "label": "Claude 5 Hour", "used": used, "resetsAt": 2_000_000}
            read_at = D.datetime.datetime.fromtimestamp(now).astimezone().isoformat()
            return D.next_hold(hold, {"at": read_at, "items": [item]}, now)
        self.assertEqual(next_hold(common.CLAUDE_REFUSE + 0.01), hold)
        self.assertIsNone(next_hold(common.CLAUDE_REFUSE - 0.01))
        self.assertIsNone(next_hold(0.99, now=2001))
        self.assertEqual(D.next_hold(hold, None, 1000), hold)
        self.assertIsNone(D.next_hold(hold, None, 2001))


class Owned(DaemonCase):
    def test_a_removed_thing_replaces_its_open_record(self):
        record = {"ev": "owned", "worker": "a", "kind": "pid", "ref": "12", "note": ""}
        for state in ("open", "removed"):
            self.daemon.push_owned("air", {**record, "state": state})
        self.assertEqual([o["state"] for o in self.store.all("owned").values()], ["removed"])


class Crashing(DaemonCase):
    def test_worker_is_revived_twice_then_fails(self):
        self.running("a")
        self.inbox("a", {"kind": "tool", "name": "bash", "intent": "Testing"})
        self.crash("a")
        self.assertEqual(self.worker("a")["state"], "reviving")
        self.assertEqual([f["resume"] for f in self.asked("launch", "a")], [False, True])
        self.comes_up("a")
        self.crash("a")
        self.comes_up("a")
        self.assertEqual(self.worker("a")["state"], "running")
        self.crash("a")
        self.step(3)
        self.assertEqual((self.worker("a")["state"], self.worker("a")["revived"]), ("failed", 2))
        self.assertEqual(len(self.asked("launch", "a")), 3)
        self.assertEqual(len(self.asked("clean", "a")), 1)
        self.assertEqual(self.feed(), ["Job a failed: it crashed 3 times in a row"])

    def test_good_minutes_between_crashes_reset_the_count(self):
        self.running("a")
        for _ in range(5):
            self.step(after=D.GOOD_RUN_S + 1)
            self.crash("a")
            self.comes_up("a")
        self.assertEqual((self.worker("a")["state"], self.worker("a")["revived"]), ("running", 5))

    def test_worker_that_was_closed_in_order_is_cleaned_up_and_not_revived(self):
        self.running(BOSS, "a")
        self.crash("a", asked=True)
        self.step(4, after=3)
        self.assertEqual((self.worker("a")["state"], self.worker("a").get("revived")), ("done", 0))
        self.assertEqual([len(self.asked(op, "a")) for op in ("launch", "clean")], [1, 1])
        self.assertIn("Job a (a) was closed, not by you", " ".join(self.boss_hears()))

    def test_stop_while_reviving(self):
        self.running("a")
        self.answers["launch"] = D.NodeRefused("not now")
        self.crash("a")
        self.store.update("worker", "a", stopRequested=True)
        self.step(4)
        self.assertEqual(self.worker("a")["state"], "done")

    def test_orchestrator_always_comes_back_but_not_more_than_five_times_an_hour(self):
        self.running(BOSS)
        for n in range(5):
            self.crash(BOSS, asked=bool(n % 2))
            self.assertEqual(len(self.asked("launch", BOSS)), n + 2)
            self.comes_up(BOSS)
        self.crash(BOSS)
        self.step(3, after=60)
        self.assertEqual(len(self.asked("launch", BOSS)), 6)
        self.step(3, after=3600)
        self.assertEqual(len(self.asked("launch", BOSS)), 7)
        self.assertEqual(self.worker(BOSS)["state"], "reviving")

    def test_launch_that_never_comes_up_counts_as_a_crash(self):
        self.add("a")
        self.step(4)
        self.step(3, after=D.START_LIMIT_S + 1)
        self.assertEqual((self.worker("a")["state"], self.worker("a")["revived"]), ("reviving", 1))
        self.assertEqual(len(self.asked("launch", "a")), 2)


class Machines(DaemonCase):
    def test_replies_of_other_machines_are_kept_for_the_board(self):
        reply = {"t": 1, "kind": "req", "model": "anthropic/claude-opus-5-6", "usage": {"output": 5}}
        for name, host, kept in (("far", "laptop", True), ("near", "air", False)):
            self.running(name, wantHost=host)
            for offset in (900, 900):
                self.push(self.nodes[host], "inbox", worker=name, items=[reply, {"t": 2, "kind": "turn_end"}], offset=offset)
            path = os.path.join(common.run_dir(self.run_id), "replies", f"{name}.jsonl")
            self.assertEqual(os.path.exists(path), kept)
            if kept:
                with open(path) as f:
                    self.assertEqual([json.loads(line) for line in f], [reply])

    def test_cpu_is_kept_as_one_average_per_minute_for_a_day(self):
        self.time = 60_000_000.0
        self.start_daemon()
        self.step()
        self.daemon.cpu_this_minute.clear()
        for cpu in (0.2, 0.4):
            self.push(self.nodes["laptop"], "host", cpu=cpu)
        self.assertIsNone(self.store.get("cpu", "laptop"))
        self.time += 60
        self.push(self.nodes["laptop"], "host", cpu=0.9)
        self.assertEqual(self.store.get("cpu", "laptop"), {"points": [[1_000_000, 0.3]]})
        self.time += 24 * 3600
        self.push(self.nodes["laptop"], "host", cpu=0.9)
        self.assertEqual(self.store.get("cpu", "laptop"), {"points": [[1_000_001, 0.9]]})

    def test_machine_drops_and_returns(self):
        self.running(BOSS)
        self.running("a", wantHost="laptop")
        self.down.add("laptop")
        self.push(self.nodes["laptop"], "gone")
        self.assertFalse(self.store.get("host", "laptop")["online"])
        for _ in range(14):
            self.step(2, after=60)
        self.assertEqual(len(self.events("host_offline")), 1)
        self.assertEqual(self.worker("a")["state"], "running")
        self.down.clear()
        self.step(3, after=61)
        self.assertTrue(self.store.get("host", "laptop")["online"])
        self.assertEqual(len(self.events("host_online")), 1)
        self.assertEqual(len(self.asked("launch", "a")), 1)

    def test_silent_machine_is_connected_again(self):
        self.step(3)
        silent = self.nodes["laptop"]
        self.time += D.SILENT_S + 1
        self.daemon.tick()
        self.assertFalse(silent.ready)
        self.step(3, after=D.RECONNECT_FIRST_S + 1)
        self.assertIsNot(self.nodes["laptop"], silent)
        self.assertTrue(self.store.get("host", "laptop")["online"])

    def test_restart_tries_a_machine_before_it_gives_up_on_it(self):
        self.running("a", wantHost="laptop")
        self.push(self.nodes["laptop"], "gone")
        self.time += D.OFFLINE_S + 1
        self.store.update("run", "run", state="stopping")
        self.start_daemon()
        self.step(6)
        self.assertEqual(len(self.asked("clean", "a")), 1)
        self.assertEqual(self.events("host_offline"), [])
        self.assertEqual(self.store.get("run", "run")["leftovers"], [])

    def test_slow_machine_does_not_delay_the_others(self):
        self.step(3)
        self.add("slow", wantHost="laptop")
        self.hold_jobs = True
        self.step()
        self.hold_jobs = False
        self.add("fast", wantHost="air")
        self.step(3)
        self.assertEqual((len(self.asked("launch", "slow")), len(self.asked("launch", "fast"))), (0, 1))

    def test_remote_work_goes_only_through_our_own_repo(self):
        self.store.update("run", "run", repo="/repo")
        self.running("a", wantHost="laptop", useRepo=True, base="main")
        url = f"ssh://aslaii-laptop/home/a/.omp/overdrive/runs/{self.run_id}/repo.git"
        pushes = [c for c in self.git_calls if c[0] == "push"]
        self.assertEqual(pushes, [("push", "--no-verify", url, f"+{'a' * 40}:refs/heads/od-base")])
        self.inbox("a", {"kind": "turn_end"})
        self.step(2)
        branch = f"refs/heads/od/{self.run_id}/a"
        fetches = [c for c in self.git_calls if c[0] == "fetch"]
        self.assertEqual([(c[-2], c[-1]) for c in fetches], [(url, f"+{branch}:{branch}")])
        self.assertEqual((self.worker("a")["head"], self.worker("a")["commits"], self.worker("a")["baseSha"]), ("h" * 40, 2, "a" * 40))
        for path in ("/home/a/shop.git", "/home/a/runs/other/repo.git", "relative/runs/r/repo.git"):
            with self.assertRaises(ValueError):
                D.own_repo_url("aslaii-laptop", path, "r")

    def test_run_ends_everywhere(self):
        self.down.add("pro")
        self.running(BOSS, "a")
        self.add("later", wantHost="pro")
        self.answers["clean"] = {"removed": ["worktree"], "kept": ["od/a has uncommitted changes"]}
        self.store.update("run", "run", state="stopping")
        self.step(6)
        run = self.store.get("run", "run")
        self.assertEqual(run["state"], "done")
        self.assertTrue(self.daemon.quit)
        self.assertIn("This Mac: od/a has uncommitted changes", run["leftovers"])
        self.assertEqual({w["state"] for w in self.store.all("worker").values()}, {"done"})
        self.assertEqual(sorted(key for key, op, _ in self.calls if op == "finish"), ["air", "laptop"])
        self.assertEqual(len(self.events("run_ended")), 1)

    def test_run_ends_without_a_machine_that_stays_away(self):
        self.running("a", wantHost="laptop")
        self.down.add("laptop")
        self.push(self.nodes["laptop"], "gone")
        self.store.update("run", "run", state="stopping")
        self.step(6, after=30)
        self.assertEqual(self.store.get("run", "run")["state"], "stopping")
        self.step(6, after=D.OFFLINE_S)
        run = self.store.get("run", "run")
        self.assertEqual((run["state"], self.worker("a")["state"]), ("done", "done"))
        self.assertEqual(run["leftovers"], [
            "aslaii-laptop: Job a could not be cleaned up, because this machine cannot be reached",
            "aslaii-laptop: the run's folder stays, because this machine cannot be reached"])

    def cleaned_after(self, collect, on_a_branch):
        self.answers["collect"], self.work_is_on_a_branch = collect, on_a_branch
        self.store.update("run", "run", repo="/repo", base="dev")
        self.running("a", wantHost="air", useRepo=True)
        self.store.update("worker", "a", stopRequested=True)
        self.step(4)
        clean, = self.asked("clean", "a")
        return clean["collected"]

    def test_worktree_with_work_that_came_home_may_go(self):
        self.assertIs(self.cleaned_after({"head": "h" * 40, "ahead": 2, "dirty": False}, on_a_branch=True), True)
        self.assertEqual(self.worker("a")["head"], "h" * 40)

    def test_worktree_with_work_that_is_nowhere_else_must_stay(self):
        self.assertIs(self.cleaned_after({"head": "h" * 40, "ahead": 2, "dirty": False}, on_a_branch=False), False)
        self.assertIsNone(self.worker("a").get("head"))

    def test_worktree_without_new_work_may_go(self):
        self.assertIs(self.cleaned_after({"head": "h" * 40, "ahead": 0, "dirty": False}, on_a_branch=False), True)

    def test_work_that_cannot_be_read_is_tried_again_before_the_cleanup(self):
        self.store.update("run", "run", repo="/repo", base="dev")
        self.running("a", wantHost="air", useRepo=True)
        self.answers["collect"] = D.NodeRefused("git is busy")
        self.store.update("worker", "a", stopRequested=True)
        self.step(2)
        self.step(2, after=D.RETRY_S + 1)
        self.assertEqual((len(self.asked("collect", "a")), self.asked("clean", "a")), (2, []))
        self.step(2, after=D.RETRY_S + 1)
        self.assertEqual([c["collected"] for c in self.asked("clean", "a")], [False])

    def test_commits_that_did_not_come_home_are_not_claimed(self):
        self.store.update("run", "run", repo="/repo", base="dev")
        self.running(BOSS)
        self.running("a", wantHost="laptop", useRepo=True)
        self.work_is_on_a_branch = False
        self.inbox("a", {"kind": "turn_end"})
        self.step(2)
        self.step(2, after=3)
        self.assertEqual((self.worker("a").get("head"), self.worker("a").get("commits")), (None, None))
        branch, heard = f"od/{self.run_id}/a", " ".join(self.boss_hears())
        self.assertNotIn(f"commits on {branch}", heard)
        self.assertIn(f"2 commits are not on its branch {branch}, so nobody can use them yet. Ask it to put them there", heard)

    def test_branches_are_swept_after_everything_came_home(self):
        self.running("a", wantHost="laptop")
        self.store.update("run", "run", repo="/repo", state="stopping")
        swept_after = []

        def sweep(repo, run, workers, landed):
            swept_after.append(sorted(key for key, op, _ in self.calls if op == "finish"))
            return {"removed": ["branch od/r/b"], "kept": ["branch od/r/a: its work did not land"]}
        with mock.patch.object(D, "sweep_branches", sweep):
            self.step(8)
        self.assertEqual(swept_after, [["air", "laptop", "pro"]])
        ended = self.events("run_ended")[0]
        self.assertEqual(ended["kept"], ["This Mac: branch od/r/a: its work did not land"])
        self.assertIn("branch od/r/b", ended["removed"])

    def test_run_ends_when_the_branches_cannot_be_checked(self):
        self.store.update("run", "run", repo="/repo", state="stopping")
        with mock.patch.object(D, "sweep_branches", side_effect=RuntimeError("not a git repository")):
            self.step(8, after=D.RETRY_S + 1)
            self.step(8, after=D.RETRY_S + 1)
            self.step(8, after=D.RETRY_S + 1)
        self.assertEqual(self.store.get("run", "run")["state"], "done")
        self.assertIn("could not be checked: not a git repository", self.store.get("run", "run")["leftovers"][0])


class Messages(DaemonCase):
    def test_message_waits_until_the_worker_is_up(self):
        self.add("a")
        self.store.add("outbox", "", {"worker": "a", "text": "hello"})
        self.step(4)
        self.assertEqual((self.asked("say"), len(self.store.all("outbox"))), ([], 1))
        self.comes_up("a")
        self.step(2)
        self.assertEqual([f["text"] for f in self.asked("say", "a")], ["hello"])
        self.assertEqual(self.store.all("outbox"), {})

    def test_retry_carries_the_same_id(self):
        self.running("a")
        self.answers["say"] = D.NodeGone("no answer")
        self.store.add("outbox", "", {"worker": "a", "text": "hello"})
        self.step(2)
        self.answers["say"] = {}
        self.step(2, after=11)
        first, second = self.asked("say", "a")
        self.assertEqual(first["id"], second["id"])
        self.store.add("outbox", "", {"worker": "a", "text": "again"})
        self.step(2)
        self.assertNotEqual(self.asked("say", "a")[-1]["id"], first["id"])

    def test_message_for_an_ended_worker_is_dropped_and_told(self):
        self.running(BOSS)
        self.add("a", state="done")
        self.store.add("outbox", "", {"worker": "a", "text": "hello"})
        self.step()
        self.assertEqual(self.store.all("outbox"), {})
        self.step(2, after=3)
        self.assertEqual(self.asked("say", "a"), [])
        self.assertIn("Your message to a was not delivered", self.boss_hears()[0])

    def test_facts_within_two_seconds_become_one_message(self):
        self.running(BOSS, "a", "b")
        self.push(self.node_of("a"), "report", worker="a", text="\n# Login works\nmore")
        self.inbox("a", {"kind": "turn_end"})
        self.step()
        self.inbox("b", {"kind": "turn_end", "error": "overloaded"})
        self.step(after=1)
        self.assertEqual(self.boss_hears(), [])
        self.step(3, after=1)
        message, = self.boss_hears()
        self.assertTrue(message.startswith("[overdrive] News:"))
        self.assertIn(f"Job a (a) ended a turn. Report: Login works ({self.daemon.report_path('a')})", message)
        self.assertIn("Job b (b) ended a turn with an error: overloaded. No report yet.", message)
        self.assertEqual((len(self.events("turn_ended")), len(self.events("turn_failed"))), (1, 1))

    def test_quiet_turn_is_told_once(self):
        self.running(BOSS, "a")
        self.step(2, after=D.QUIET_S + 1)
        self.step(2, after=D.QUIET_S + 1)
        self.assertEqual(len(self.events("quiet")), 1)

    def test_model_numbers_are_summed(self):
        self.running("a")
        usage = {"input": 10, "output": 100, "cacheRead": 50, "cacheWrite": 5, "cost": 0.5}
        good = {"kind": "req", "model": "anthropic/claude-opus-5-6", "usage": usage, "ms": 3000, "ttft": 1000, "error": False}
        self.inbox("a", good, {**good, "error": True, "usage": None})
        self.inbox("a", good)
        self.assertEqual(self.store.get("model", "claude-opus-5-6"), {
            "model": "claude-opus-5-6", "requests": 3, "output": 200, "cost": 1.0, "cached": 100, "input": 30, "genTokens": 200,
            "genMs": 4000, "ttftMs": 2000, "ttftN": 2, "errors": 1})


class Locks(DaemonCase):
    def test_first_come_first_served_and_released_at_the_end(self):
        self.running("a", "b", "c")
        for name in ("a", "b", "a", "c", "b"):
            self.inbox(name, {"kind": "lock", "name": "sim"})
        lock = self.store.get("lock", "sim")
        self.assertEqual((lock["holder"], lock["queue"]), ("a", ["b", "c"]))
        self.step(2)
        self.assertEqual(self.asked("ctl")[-1]["data"]["locks"], {"sim": {"holder": "a", "queue": ["b", "c"]}})
        self.store.update("worker", "a", stopRequested=True)
        self.step(3)
        self.assertEqual(self.worker("a")["state"], "done")
        self.assertEqual(self.store.get("lock", "sim")["holder"], "b")
        self.inbox("b", {"kind": "unlock", "name": "sim"})
        self.assertEqual(self.store.get("lock", "sim")["holder"], "c")
        self.inbox("c", {"kind": "unlock", "name": "sim"})
        self.assertIsNone(self.store.get("lock", "sim")["holder"])

    def lock_on_a_lost_machine(self, *waiting):
        self.running("a", wantHost="laptop")
        self.running("b", wantHost="air")
        for name in ("a", *waiting):
            self.inbox(name, {"kind": "lock", "name": "iphone"})
        self.down.add("laptop")
        self.push(self.nodes["laptop"], "gone")
        self.step(2, after=D.SILENT_S + 1)
        self.assertEqual(self.store.get("lock", "iphone")["holder"], "a")
        self.store.update("worker", "a", stopRequested=True)
        self.step(3)

    def test_stopped_worker_on_a_lost_machine_gives_its_lock_to_the_next(self):
        self.lock_on_a_lost_machine("b")
        self.assertEqual((self.worker("a")["state"], self.store.get("lock", "iphone")["holder"]), ("stopping", "b"))
        warning, = self.asked("say", "b")
        self.assertIn("You now hold iphone. a had it before, on aslaii-laptop", warning["text"])

    def test_a_later_holder_is_warned_once_too(self):
        self.lock_on_a_lost_machine()
        self.assertIsNone(self.store.get("lock", "iphone")["holder"])
        for kind in ("lock", "unlock", "lock"):
            self.inbox("b", {"kind": kind, "name": "iphone"})
        self.step(3)
        self.assertEqual(len(self.asked("say", "b")), 1)

    def test_short_interruption_does_not_take_a_lock_away(self):
        self.running("a", wantHost="laptop")
        self.inbox("a", {"kind": "lock", "name": "iphone"})
        self.down.add("laptop")
        self.push(self.nodes["laptop"], "gone")
        self.store.update("worker", "a", stopRequested=True)
        self.step(3, after=5)
        self.assertEqual(self.store.get("lock", "iphone")["holder"], "a")


class Decisions(DaemonCase):
    def decide(self, state="open", gate=None, fable=None, neon=None):
        doc = self.store.add("decision", "D", {
            "question": "Which one?", "options": ["red", "green", "blue"], "pick": 1, "why": "w", "easiest": 3, "gate": gate, "by": BOSS,
            "state": state, "at": store.now_iso(), "advice": {}})
        self.advice[doc["id"]] = {"fable": fable or {"error": "x"}, "neon": neon or {"error": "x"}}
        return doc["id"]

    def test_sleep_mode_answers_what_has_no_gate(self):
        def says(choice, undo):
            return {"choice": choice, "why": "because", "undo": undo}
        self.store.update("run", "run", mode="sleep")
        cases = {self.decide(fable=says(2, 1), neon=says(2, 1)): "green",
                 self.decide(fable=says(1, 1), neon=says(2, 2)): "blue",
                 self.decide(neon=says(2, 1)): "green",
                 self.decide(): "blue"}
        self.step(4)
        for id, answer in cases.items():
            decision = self.store.get("decision", id)
            self.assertEqual((decision["state"], decision["answeredBy"], decision["answer"]), ("answered", "overdrive", answer))
        self.assertEqual(len(self.events("decision_answered")), 4)
        self.assertEqual(self.feed(), [])

    def test_gated_decisions_stay_open_in_sleep_mode(self):
        self.store.update("run", "run", mode="sleep")
        plain, advised = self.decide(gate="money"), self.decide(state="advising", gate="push")
        self.step(5)
        self.assertEqual([self.store.get("decision", id)["state"] for id in (plain, advised)], ["open", "open"])

    def test_you_mode_opens_with_the_advice(self):
        id = self.decide(state="advising", fable={"choice": 2, "why": "w", "undo": 2})
        self.step(4)
        decision = self.store.get("decision", id)
        self.assertEqual((decision["state"], decision["advice"]["fable"]["choice"]), ("open", 2))
        self.assertEqual(len(self.events("decision_open")), 1)

    def test_the_owners_answer_wins_and_every_change_is_told(self):
        self.running(BOSS)
        self.store.update("run", "run", mode="sleep")
        self.hold_jobs = True
        id = self.decide(state="advising")
        self.step()
        self.store.update("decision", id, state="answered", answer="red", answeredBy="you", reason=None, answeredAt="1")
        self.release_jobs()
        self.step(2)
        self.step(2, after=3)
        self.assertEqual(self.store.get("decision", id)["answer"], "red")
        self.store.update("decision", id, answer="green", answeredAt="2")
        self.step()
        self.step(2, after=3)
        self.assertEqual([m.rsplit(": ", 1)[1] for m in self.boss_hears()], ["red.", "green."])

    def test_wake_time_ends_sleep_mode(self):
        self.store.update("run", "run", mode="sleep", wakeAt=self.daemon.now())
        self.step(2, after=1)
        run = self.store.get("run", "run")
        self.assertEqual((run["mode"], run["wakeAt"], len(self.events("wake"))), ("you", None, 1))


class ClaudeLimit(DaemonCase):
    def held(self):
        return self.asked("ctl")[-1]["data"]["hold"]

    def test_hold_and_release(self):
        self.running(BOSS)
        self.running("smart", model=OPUS)
        self.running("cheap")
        self.assertEqual(self.held(), [])
        self.used = 0.90
        self.step(3, after=301)
        self.assertEqual(self.held(), [BOSS, "smart"])
        self.start_daemon()
        self.step(4)
        self.assertEqual(self.held(), [BOSS, "smart"])
        self.time = self.resets_at
        self.step(4, after=1)
        self.assertEqual(self.held(), [])
        self.assertEqual((len(self.events("limit_paused")), len(self.events("limit_resumed"))), (1, 1))

    def test_orchestrator_held_in_the_middle_of_a_turn_gets_its_news_later(self):
        self.running(BOSS, "a")
        self.used = 0.95
        self.step(3, after=301)
        self.inbox(BOSS, {"kind": "held"})
        self.inbox("a", {"kind": "turn_end"})
        self.step(3, after=5)
        self.assertEqual((self.worker(BOSS)["state"], self.boss_hears()), ("held", []))
        self.inbox(BOSS, {"kind": "resumed"}, {"kind": "turn_start"})
        self.step(2, after=3)
        self.assertEqual((self.worker(BOSS)["state"], len(self.boss_hears())), ("running", 1))

    def test_missing_reading_stops_new_claude_workers_and_holds_nobody(self):
        self.running("smart", model=OPUS)
        self.usage_fails = True
        self.step(3, after=D.STALE_READING_S + 301)
        self.add("next", model=OPUS)
        self.add("cheap")
        self.step(3)
        self.assertEqual((self.worker("next")["state"], self.worker("next")["waitReason"]),
                         ("queued", "waits for a fresh reading of the Claude limit"))
        self.assertEqual(self.worker("cheap")["state"], "starting")
        self.assertEqual(self.held(), [])

    def test_unreadable_answer_is_not_asked_for_on_every_tick(self):
        self.step(2)
        before = self.usage_fetches
        with mock.patch.object(D, "read_usage", side_effect=KeyError("id")):
            self.step(20, after=D.USAGE_POLL_S + 1)
            self.assertEqual(self.usage_fetches, before + 1)
            self.step(2, after=D.USAGE_POLL_BUSY_S + 1)
            self.assertEqual(self.usage_fetches, before + 2)

    def test_pause_holds_everyone(self):
        self.running(BOSS, "a")
        self.store.update("run", "run", state="paused")
        self.add("b")
        self.step(3)
        self.assertEqual(self.held(), [BOSS, "a"])
        self.assertEqual(self.worker("b")["state"], "queued")


class Landing(DaemonCase):
    MERGED = {"kind": "landed", "worker": "login", "state": "merged", "commit": "d" * 40}

    def landing_run(self):
        self.store.update("run", "run", repo="/repo", base="old", landing={"mode": "merge", "target": "dev", "remote": "origin"})
        self.running(BOSS)
        self.running("login", title="Login page", requests=["R1"])
        self.running("land-login", role="lander", lands="login")

    def test_merged_work_moves_the_base_of_later_workers(self):
        self.down.add("pro")
        self.landing_run()
        self.store.update("worker", "login", head="c" * 40)
        self.add("later", wantHost="pro", useRepo=True, base="old")
        self.inbox("land-login", {**self.MERGED, "testflight": "build 42"})
        self.store.update("worker", "login", head="e" * 40)
        self.assertEqual((self.store.get("landed", "login"), self.feed()), (None, []))
        self.step(2)
        self.step(2, after=3)
        landed = self.store.get("landed", "login")
        self.assertEqual((landed["requests"], landed["mode"], landed["target"]), (["R1"], "merge", "dev"))
        self.assertEqual(landed["head"], "c" * 40)
        self.assertEqual(self.feed(), ["Login page is merged into dev and on TestFlight"])
        self.assertIn(("fetch", "--no-tags", "--no-write-fetch-head", "origin", "+refs/heads/dev:refs/remotes/origin/dev"), self.git_calls)
        self.assertEqual((self.store.get("run", "run")["base"], self.worker("later")["base"]), ("a" * 40, "a" * 40))
        self.assertIn("Login page (login) is merged into dev and on TestFlight.", self.boss_hears()[0])

    def test_landing_news_that_arrives_during_the_fetch_is_followed_too(self):
        self.landing_run()
        self.inbox("land-login", self.MERGED)
        self.hold_jobs = True
        self.step()
        self.inbox("land-login", {**self.MERGED, "testflight": "build 42"})
        self.release_jobs()
        self.step(2)
        self.step(2, after=3)
        self.assertEqual(self.store.all("landing_claim"), {})
        self.assertEqual(self.feed(), ["Login page is merged into dev and on TestFlight"])
        self.assertIn("is merged into dev and on TestFlight", " ".join(self.boss_hears()))

    def test_false_merge_claim_fails_and_moves_nothing(self):
        self.landing_run()
        self.on_target = set()
        self.inbox("land-login", self.MERGED)
        self.step(2)
        self.step(2, after=3)
        landed = self.store.get("landed", "login")
        self.assertEqual((landed["state"], landed["note"]), ("failed", "the commit is not on dev"))
        self.assertEqual(self.store.get("run", "run")["base"], "old")
        self.assertEqual(self.feed(), ["Login page does not count as landed: the commit is not on dev"])
        self.assertIn("Login page (login) does not count as landed: the commit is not on dev.", " ".join(self.boss_hears()))

    def test_merge_is_checked_again_when_the_network_is_back(self):
        self.landing_run()
        self.no_network = True
        self.inbox("land-login", self.MERGED)
        self.step(3)
        self.step(3, after=D.LANDING_RETRY_S + 1)
        self.assertEqual((self.store.get("landed", "login"), self.feed()), (None, []))
        self.no_network = False
        self.step(3, after=D.LANDING_RETRY_S + 1)
        self.assertEqual(self.feed(), ["Login page is merged into dev"])

    def test_merge_claim_with_an_older_commit_fails_when_the_author_has_commits(self):
        for commits, state in ((2, "failed"), (0, "merged")):
            with self.subTest(commits=commits):
                self.setUp()
                self.landing_run()
                self.before_the_work = {"d" * 40}
                self.store.update("worker", "login", baseSha="b" * 40, commits=commits)
                self.inbox("land-login", self.MERGED)
                self.step(2)
                self.assertEqual(self.store.get("landed", "login")["state"], state)

    def test_merge_that_cannot_be_checked_does_not_count_and_the_run_still_ends(self):
        self.landing_run()
        self.no_network = True
        self.inbox("land-login", self.MERGED)
        self.store.update("run", "run", state="stopping")
        with mock.patch.object(D, "sweep_branches", lambda *_: {"removed": [], "kept": []}):
            for _ in range(D.LANDING_TRIES - 1):
                self.step(4, after=D.LANDING_RETRY_S + 1)
            self.assertEqual(self.store.get("run", "run")["state"], "stopping")
            self.step(6, after=D.LANDING_RETRY_S + 1)
        landed = self.store.get("landed", "login")
        self.assertEqual((landed["state"], landed["note"]),
                         ("failed", "the merge could not be checked, because dev could not be fetched"))
        self.assertEqual(self.store.get("run", "run")["state"], "done")

    def test_pull_request_is_looked_up(self):
        url = "https://github.com/shop/app/pull/7"
        gone = RuntimeError("GraphQL: Could not resolve to a PullRequest with the number of 7.")
        cases = ((['{"state":"OPEN"}'], {}), (['{"state":"MERGED"}'], {}),
                 (['{"state":"CLOSED"}'], {"state": "failed", "note": "the pull request is closed"}),
                 (gone, {"state": "failed", "note": "the pull request does not exist"}),
                 (RuntimeError("connection refused"), {"note": "not checked"}), (FileNotFoundError("gh"), {"note": "not checked"}))
        for answer, expected in cases:
            with self.subTest(answer=answer), mock.patch.object(D, "run_command", side_effect=answer):
                self.assertEqual(D.check_pull_request(url), expected)
        with mock.patch.object(D, "run_command", side_effect=AssertionError("gh was asked")):
            self.assertEqual(D.check_pull_request("https://bitbucket.org/shop/app/pull-requests/7"), {"note": "not checked"})

    def test_unchecked_pull_request_is_stored_with_a_note(self):
        self.landing_run()
        self.inbox("land-login", {"kind": "landed", "worker": "login", "state": "pr open", "pr": "https://bitbucket.org/s/a/pull-requests/7"})
        self.step(2)
        landed = self.store.get("landed", "login")
        self.assertEqual((landed["state"], landed["note"]), ("pr open", "not checked"))
        self.assertEqual(self.feed(), ["Login page has an open pull request: https://bitbucket.org/s/a/pull-requests/7 (not checked)"])

    def test_gate_line_always_names_the_test_verdict(self):
        gate = {"head": "c" * 40, "ok": True, "tests": {"verdict": "proves the change"}}
        self.assertEqual(D.gate_line(gate), "passed the quality gate at ccccccccc, tests: proves the change")
        failed = {"head": "c" * 40, "ok": False, "findings": [{"level": "stop"}]}
        self.assertEqual(D.gate_line(failed), "did not pass the quality gate at ccccccccc: 1 findings to fix, no tests were run")

    def test_quality_facts_are_stored_under_the_judged_worker_and_told_once(self):
        self.running(BOSS, "login")
        self.running("judge", role="quality", model=common.MODELS["fable-high"])
        gate = {"kind": "gate", "worker": "login", "head": "c" * 40, "base": "b", "ok": False, "findings": [{"level": "stop"}], "keeps": []}
        self.inbox("login", gate)
        self.inbox("login", {**gate, "at": "later"})
        self.inbox("judge", {"kind": "verdict", "worker": "login", "head": "c" * 40, "by": "judge", "role": "quality",
                             "verdict": "approve", "findings": []})
        flag = {"kind": "flag", "name": "copy", "where": "a.py:1", "why": "w", "fix": "f"}
        self.inbox("judge", flag, flag)
        self.assertFalse(self.store.get("gate", "login")["ok"])
        self.assertEqual(self.store.get("verdict", "login")["by"], "judge")
        self.assertEqual(self.store.get("verdict", "login")["role"], "quality")
        self.assertEqual([p["id"] for p in self.store.all("pattern").values()], ["P1"])
        self.assertEqual((len(self.events("gate")), len(self.events("verdict"))), (1, 1))

    def test_writer_and_role_come_from_the_daemon(self):
        self.running("login")
        self.running("judge", role="quality", model=OPUS)
        verdict = {"kind": "verdict", "worker": "login", "head": "c" * 40, "by": "somebody", "role": "owner", "verdict": "approve"}
        live = {"kind": "live", "worker": "login", "head": "c" * 40, "by": "somebody", "what": "w", "saw": "s"}
        self.inbox("judge", verdict, live)
        self.step(2)
        stored = self.store.get("verdict", "login")
        self.assertEqual((stored["by"], stored["role"]), ("judge (Opus medium, because Fable's weekly limit was used up)", "quality"))
        self.assertEqual(self.store.get("live", "login")["by"], "judge")

    def test_facts_from_the_wrong_writer_do_not_count(self):
        self.landing_run()
        self.running("helper", role="reviewer")
        self.running("land-other", role="lander", lands="other", wantHost="laptop")
        self.running("judge", role="quality", wantHost="laptop")
        verdict = {"kind": "verdict", "head": "c" * 40, "by": "judge", "role": "quality", "verdict": "approve"}
        live = {"kind": "live", "head": "c" * 40, "by": "judge", "what": "w", "saw": "s"}
        gate = {"kind": "gate", "worker": "login", "head": "c" * 40, "ok": True}
        for writer, item in (("login", {**verdict, "worker": "login"}), ("helper", {**verdict, "worker": "login"}),
                             ("judge", {**verdict, "worker": "judge"}), ("login", {**live, "worker": "login"}),
                             ("helper", gate), ("login", self.MERGED), ("helper", self.MERGED), ("land-other", self.MERGED)):
            with self.subTest(writer=writer, kind=item["kind"]):
                before = len(self.store.all("news"))
                self.inbox(writer, item)
                self.assertEqual(len(self.store.all("news")), before + 1)
                for kind in ("gate", "verdict", "live_check", "landing_claim"):
                    self.assertEqual(self.store.all(kind), {})
        self.step(2)
        self.step(2, after=3)
        self.assertIn("Login page (login) recorded a verdict on login, which does not count", " ".join(self.boss_hears()))
        with open(os.path.join(common.run_dir(self.run_id), "daemon.log")) as f:
            self.assertEqual(f.read().count("which does not count"), 8)

    def live_check(self, host, shots):
        self.running("login", "judge", wantHost=host)
        self.inbox("judge", {"kind": "live", "worker": "login", "head": "c" * 40, "by": "judge", "what": "logged in", "saw": "it works",
                             "shots": shots})

    def test_screenshots_from_another_machine_are_copied_before_the_live_check_is_stored(self):
        copied = []

        def copy(ssh, run, shots, folder):
            self.assertIsNone(self.store.get("live", "login"))
            copied.append((ssh, run, shots))
            os.makedirs(os.path.join(folder, "reports", "shots"))
            open(os.path.join(folder, shots[0]), "w").close()
        shots = ["reports/shots/login-1.png", "reports/shots/login-2.png"]
        with mock.patch.object(D, "copy_shots_home", copy):
            self.live_check("laptop", shots)
            self.step(2)
        self.assertEqual(copied, [("aslaii-laptop", self.run_id, shots)])
        stored = self.store.get("live", "login")["shots"]
        self.assertEqual([os.path.basename(path) for path in stored], ["login-1.png"])
        self.assertTrue(os.path.isabs(stored[0]) and os.path.isfile(stored[0]))
        self.assertEqual((len(self.events("live")), self.store.all("live_check")), (1, {}))

    def test_failed_copy_still_stores_the_live_check(self):
        with mock.patch.object(D, "copy_shots_home", side_effect=RuntimeError("no route to host")):
            self.live_check("laptop", ["reports/shots/login-1.png"])
            self.step(2)
        live = self.store.get("live", "login")
        self.assertEqual((live["saw"], live["shots"]), ("it works", []))
        with open(os.path.join(common.run_dir(self.run_id), "daemon.log")) as f:
            self.assertEqual(f.read().count("no route to host"), 1)

    def test_screenshots_on_this_mac_are_not_copied(self):
        folder = common.run_dir(self.run_id)
        os.makedirs(os.path.join(folder, "reports", "shots"))
        shot = os.path.join("reports", "shots", "login-1.png")
        open(os.path.join(folder, shot), "w").close()
        with mock.patch.object(D, "copy_shots_home", side_effect=AssertionError("copied")):
            self.live_check("air", [shot])
            self.step(2)
        self.assertEqual(self.store.get("live", "login")["shots"], [os.path.join(folder, shot)])


class RealPieces(unittest.TestCase):
    def temp_git(self):
        folder = os.path.realpath(tempfile.mkdtemp(prefix="overdrive-test-"))
        self.addCleanup(shutil.rmtree, folder, True)

        def run(*args):
            identity = ["-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
            return subprocess.run(["git", "-C", folder, *identity, *args], check=True, capture_output=True, text=True).stdout.strip()
        return folder, run

    def test_shots_that_exist_are_unpacked_and_missing_ones_are_skipped(self):
        folder = tempfile.mkdtemp(prefix="overdrive-test-")
        self.addCleanup(shutil.rmtree, folder, True)
        there, here = os.path.join(folder, "runs", "r", "reports", "shots"), os.path.join(folder, "here")
        os.makedirs(there)
        with open(os.path.join(there, "a-1.png"), "w") as f:
            f.write("picture")
        with mock.patch.object(D, "SSH", ["/bin/sh"]), mock.patch.object(D, "REMOTE_HOME", folder):
            D.copy_shots_home("-c", "r", ["reports/shots/a-1.png", "reports/shots/gone.png"], here)
        self.assertEqual(os.listdir(os.path.join(here, "reports", "shots")), ["a-1.png"])

    def test_node_answers_refuses_pushes_and_ends(self):
        script = ("import json,sys\n"
                  "print('not json', flush=True)\n"
                  "for line in sys.stdin:\n"
                  "    r = json.loads(line)\n"
                  "    if r['op'] == 'die': break\n"
                  "    if r['op'] == 'push': print(json.dumps({'ev': 'host'}), flush=True)\n"
                  "    print(json.dumps({'re': r['id'], 'ok': r['op'] != 'bad', 'error': 'refused', 'id': r['id']}), flush=True)\n")
        pushed = queue.Queue()
        node = D.Node("air", [sys.executable, "-c", script], lambda node, message: pushed.put(message["ev"]))
        node.start()
        self.assertEqual(node.request("say", id="m1", text="x")["id"], "m1")
        with self.assertRaises(D.NodeRefused):
            node.request("bad")
        node.request("push")
        self.assertEqual(pushed.get(timeout=5), "host")
        with self.assertRaises(D.NodeGone):
            node.request("die", timeout=10)
        self.assertEqual(pushed.get(timeout=5), "gone")
        with self.assertRaises(D.NodeGone):
            node.request("say")

    def test_git_brings_work_there_and_back(self):
        folder, run = self.temp_git()
        mine, theirs = os.path.join(folder, "mine"), os.path.join(folder, "repo.git")
        run("init", "-q", mine)
        run("init", "-q", "--bare", theirs)
        run("-C", mine, "commit", "-q", "--allow-empty", "-m", "one")
        first = run("-C", mine, "rev-parse", "HEAD")
        run("-C", mine, "commit", "-q", "--allow-empty", "-m", "two")
        second = run("-C", mine, "rev-parse", "HEAD")
        D.push_base(mine, theirs, second)
        D.push_base(mine, theirs, first)
        work = run("-C", theirs, "commit-tree", f"{first}^{{tree}}", "-p", first, "-m", "work")
        run("-C", theirs, "update-ref", "refs/heads/od/r/a", work)
        self.assertFalse(D.on_a_branch(mine, work))
        D.fetch_branch(mine, theirs, "od/r/a")
        self.assertTrue(D.on_a_branch(mine, work))
        self.assertEqual(run("-C", mine, "rev-parse", "HEAD"), second)

    def test_only_branches_without_unlanded_work_are_removed(self):
        folder, run = self.temp_git()
        repo = os.path.join(folder, "repo")

        def commit(parent, message):
            return run("-C", repo, "commit-tree", f"{parent}^{{tree}}", "-p", parent, "-m", message)
        run("init", "-q", "-b", "dev", repo)
        run("-C", repo, "commit", "-q", "--allow-empty", "-m", "start")
        start = run("-C", repo, "rev-parse", "HEAD")
        merged = commit(start, "merged")
        run("-C", repo, "update-ref", "refs/remotes/origin/dev", merged)
        open_work, extra = commit(start, "open"), commit(start, "extra")
        tips = {"od/r/merged": merged, "od/r/untouched": start, "od/r/open": open_work, "od/r/judge": open_work,
                "od/r/land": extra, "od/r/dropped": extra, "od/r/copy": open_work, "od/r/out": start, "od/r2/other": start, "mine": start}
        for branch, sha in tips.items():
            run("-C", repo, "branch", branch, sha)
        run("-C", repo, "config", "branch.od/r/merged.remote", "origin")
        run("-C", repo, "worktree", "add", "-q", os.path.join(folder, "out"), "od/r/out")
        roles = {"judge": "quality", "land": "lander"}
        workers = {name: worker(name, role=roles.get(name, "worker"), branch=f"od/r/{name}", baseSha=start)
                   for name in ("merged", "untouched", "open", "judge", "land", "dropped", "copy", "out")}
        workers["judge"]["baseSha"] = workers["copy"]["baseSha"] = open_work
        workers["dropped"]["abandoned"] = "the owner chose another way"
        landed = {"open": {"state": "pr open", "pr": "https://x/pull/1", "target": "dev"}}
        rules = {"run": "r", "startBase": start, "landing": {"mode": "merge", "target": "dev", "remote": "origin"}}
        result = D.sweep_branches(repo, rules, workers, landed)
        self.assertEqual(sorted(result["removed"]), ["branch od/r/judge", "branch od/r/merged", "branch od/r/untouched"])
        self.assertEqual(sorted(result["kept"]), [
            "branch od/r/copy: its work did not land", "branch od/r/dropped: Job dropped was given up: the owner chose another way",
            "branch od/r/land: its work did not land", "branch od/r/open: Job open has an open pull request: https://x/pull/1",
            f"branch od/r/out: it is checked out in {folder}/out"])
        left = set(run("-C", repo, "for-each-ref", "--format=%(refname:short)", "refs/heads").splitlines())
        self.assertEqual(left, {"dev", "mine", "od/r/copy", "od/r/dropped", "od/r/land", "od/r/open", "od/r/out", "od/r2/other"})
        self.assertNotIn("od/r/merged", run("-C", repo, "config", "--local", "--list"))
        self.assertIn("could not be removed", D.remove_branch(repo, "od/r/open", start))

    def test_rebased_work_is_removed_only_when_every_patch_is_on_the_target(self):
        folder, run = self.temp_git()

        def add_file(name):
            with open(os.path.join(folder, name), "w") as f:
                f.write(name)
            run("add", name)
            run("commit", "-q", "-m", name)
            return run("rev-parse", "HEAD")
        run("init", "-q", "-b", "dev")
        start = add_file("start")
        run("checkout", "-q", "-b", "od/r/a")
        work = add_file("work")
        run("branch", "od/r/unsaid")
        run("checkout", "-q", "-b", "od/r/more")
        add_file("more")
        run("checkout", "-q", "-b", "side", start)
        add_file("side")
        run("checkout", "-q", "-b", "od/r/joined", work)
        run("merge", "-q", "--no-ff", "-m", "joined", "side")
        run("checkout", "-q", "dev")
        add_file("other")
        run("cherry-pick", work)
        run("cherry-pick", "side")
        workers = {name: worker(name, branch=f"od/r/{name}", baseSha=start) for name in ("a", "unsaid", "more", "joined")}
        landed = {name: {"state": "merged", "target": "dev"} for name in ("a", "more", "joined")}
        rules = {"run": "r", "startBase": start, "landing": {"mode": "merge", "target": "dev", "remote": None}}
        result = D.sweep_branches(folder, rules, workers, landed)
        self.assertEqual(result["removed"], ["branch od/r/a"])
        self.assertEqual(sorted(result["kept"]), [
            "branch od/r/joined: Job joined is merged into dev, but not with exactly these commits",
            "branch od/r/more: Job more is merged into dev, but not with exactly these commits",
            "branch od/r/unsaid: its work did not land"])

    def test_merged_commit_must_be_newer_than_the_work_began(self):
        folder, run = self.temp_git()
        run("init", "-q", "-b", "dev")
        shas = []
        for message in ("old", "began", "landed"):
            run("commit", "-q", "--allow-empty", "-m", message)
            shas.append(run("rev-parse", "HEAD"))
        old, began, landed = shas
        elsewhere = run("commit-tree", f"{old}^{{tree}}", "-p", old, "-m", "elsewhere")

        def check(commit, work_began_at=began):
            item = {"state": "merged", "commit": commit}
            return D.check_landing(folder, {"item": item, "target": "dev", "remote": None, "workBeganAt": work_began_at})
        self.assertEqual(check(landed), {"base": landed})
        for older in (old, began):
            self.assertEqual(check(older), {"state": "failed", "note": "the commit is older than this work"})
        self.assertEqual(check(old, None), {"base": landed})
        self.assertEqual(check(elsewhere), {"state": "failed", "note": "the commit is not on dev"})

    def test_second_daemon_leaves_quietly(self):
        run = f"run-{uuid.uuid4().hex[:8]}"
        folder = common.run_dir(run)
        os.makedirs(folder)
        store = common.open_store(run)
        self.addCleanup(store.db.close)
        store.put("run", "run", {"run": run, "state": "active"})
        lock = D.take_daemon_lock(folder)
        self.addCleanup(lock.close)
        with mock.patch.object(sys, "argv", ["daemon.py", run]), contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertIsNone(D.main())
        self.assertEqual(out.getvalue(), "")
        self.assertFalse(os.path.exists(os.path.join(folder, "daemon.pid")))


if __name__ == "__main__":
    unittest.main()
