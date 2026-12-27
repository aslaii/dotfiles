import datetime, json, os, subprocess, sys, tempfile, unittest
from unittest import mock

os.environ.setdefault("OVERDRIVE_HOME", tempfile.mkdtemp())
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "lib"))

import catchup
from store import Store

NOW = datetime.datetime.now().astimezone()
PR = "https://github.com/mobii-ph/shop/pull/7"
GREEN = {"state": "OPEN", "mergeable": "MERGEABLE", "reviewDecision": "",
         "statusCheckRollup": [{"name": "tests", "status": "COMPLETED", "conclusion": "SUCCESS"}]}


def ago(hours):
    return (NOW - datetime.timedelta(hours=hours)).isoformat(timespec="seconds")


class CatchupCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = os.path.realpath(folder.name)
        self.store = Store(os.path.join(self.folder, "state.db"))
        self.addCleanup(self.store.db.close)
        self.run_doc = {"run": "shop-1", "project": "Shop redesign", "cwd": self.folder, "repo": None, "mode": "you", "state": "active",
                        "startedAt": ago(20), "landing": None}
        self.set_github(None)

    def set_github(self, answer):
        path = os.path.join(self.folder, "gh")
        body = f"cat <<'EOF'\n{json.dumps(answer)}\nEOF\n" if answer else "exit 1\n"
        with open(path, "w", encoding="utf-8") as f:
            f.write("#!/bin/sh\n" + body)
        os.chmod(path, 0o755)
        fake = mock.patch.dict(os.environ, OD_GH=path)
        fake.start()
        self.addCleanup(fake.stop)

    def make_repo(self):
        self.repo = os.path.join(self.folder, "repo")
        os.mkdir(self.repo)
        self.git("init", "-q", "-b", "main")
        for key, value in (("user.name", "T"), ("user.email", "t@example.com"), ("commit.gpgsign", "false")):
            self.git("config", key, value)
        self.commit("start", "one\n")
        self.git("checkout", "-q", "-b", "od/shop-1/cart")
        self.head = self.commit("cart", "two\n")
        self.git("checkout", "-q", "main")
        self.run_doc.update(repo=self.repo, landing={"mode": "merge", "target": "main", "remote": None, "why": "Merged into main."})

    def git(self, *args):
        return subprocess.run(["git", "-C", self.repo, *args], check=True, capture_output=True, text=True).stdout.strip()

    def commit(self, message, content, name="cart.txt"):
        with open(os.path.join(self.repo, name), "w", encoding="utf-8") as f:
            f.write(content)
        self.git("add", ".")
        self.git("commit", "-q", "-m", message)
        return self.git("rev-parse", "HEAD")

    def request(self, id="R1", text="Fix the empty cart", **fields):
        self.store.put("request", id, {"id": id, "text": text, "state": "working", "at": ago(19), **fields})

    def worker(self, name="cart", title="Fix the cart", **fields):
        self.store.put("worker", name, {"name": name, "title": title, "role": "worker", "requests": ["R1"], "state": "idle",
                                        "branch": f"od/shop-1/{name}", **fields})

    def decision(self, id="D1", **fields):
        self.store.put("decision", id, {
            "id": id, "question": "Which date format?", "options": ["31 Dec 2026", "2026-12-31"], "pick": 1, "why": "The app uses it",
            "easiest": 2, "gate": None, "state": "open", "at": ago(5), "advice": {}, **fields})

    def landed(self, state, **fields):
        self.store.put("landed", "cart", {"worker": "cart", "requests": ["R1"], "mode": "pr", "target": "main", "state": state,
                                          "at": ago(1), **fields})

    def event(self, type, hours, who=None, text=""):
        with mock.patch("store.now_iso", lambda: ago(hours)):
            self.store.event(type, who, text)

    def facts(self, since=None):
        self.store.put("run", "run", self.run_doc)
        return catchup.facts(self.store, self.run_doc, since)

    def text(self, since=None):
        return catchup.text(self.facts(since))


class EmptyRunTest(CatchupCase):
    def test_says_plainly_that_nothing_happened(self):
        text = self.text()
        self.assertIn("Nothing waits for you.", text)
        self.assertIn("Nothing happened in this time.", text)
        self.assertIn("$0.00", text)


class NightTest(CatchupCase):
    def test_open_decision_can_be_answered_from_the_text_alone(self):
        self.decision(gate="money", advice={"fable": {"choice": 2, "why": "It sorts well", "undo": 2}, "neon": {"error": "no answer"}})
        text = self.text(since=ago(1))
        self.assertIn("Waiting for you: 1 decision.", text)
        for part in ("Which date format?", "1. 31 Dec 2026 (recommended)", "2. 2026-12-31 (easiest to undo)", "The app uses it.",
                     "it spends money", "Fable would take option 2: It sorts well."):
            self.assertIn(part, text)
        self.assertNotIn("Neon", text)

    def test_decisions_made_for_him_come_with_the_reason_and_the_way_back(self):
        self.decision(state="answered", answeredBy="overdrive", answer="2026-12-31", reason="Both advisers chose this", answeredAt=ago(3))
        self.decision("D2", question="Which color?", state="answered", answeredBy="you", answer="31 Dec 2026", answeredAt=ago(3))
        text = self.text()
        self.assertIn("Decided: 2026-12-31.", text)
        self.assertIn("Why: Both advisers chose this.", text)
        self.assertIn("say that you want “31 Dec 2026” instead", text)
        self.assertIn("easiest to undo", text)
        self.assertNotIn("Which color?", text)

    def test_since_leaves_out_what_he_already_knows(self):
        self.request("R1", "Old request", state="done", proof="Tests pass", doneAt=ago(10))
        self.request("R2", "New request", state="done", proof="Tests pass", doneAt=ago(2))
        self.request("R3", "Open request")
        self.decision("D1", question="Old question?", state="answered", answeredBy="overdrive", answer="2026-12-31", answeredAt=ago(9))
        self.store.put("pattern", "P1", {"name": "Old habit", "where": "a.ts:1", "why": "w", "fix": "f", "at": ago(9), "state": "open"})
        self.store.put("pattern", "P2", {"name": "New habit", "where": "b.ts:2", "why": "w", "fix": "f", "at": ago(2), "state": "open"})
        self.worker(role="reviewer")
        self.event("worker_back", 9, "cart")
        text = self.text(since=ago(8))
        for part in ("New request", "Open request", "New habit, in b.ts:2"):
            self.assertIn(part, text)
        for part in ("Old request", "Old question?", "Old habit", "crashed"):
            self.assertNotIn(part, text)
        self.assertIn("Old request", self.text(since=ago(12)))

    def test_since_works_across_time_zones(self):
        self.request(state="done", proof="Tests pass", doneAt=ago(2))
        utc = datetime.timezone.utc
        self.assertTrue(self.facts((NOW - datetime.timedelta(hours=3)).astimezone(utc).isoformat())["requests"])
        self.assertFalse(self.facts((NOW - datetime.timedelta(hours=1)).astimezone(utc).isoformat())["requests"])

    def test_crashes_pauses_cleanup_and_cost(self):
        self.worker()
        for hours in (6, 5):
            self.event("worker_back", hours, "cart")
        self.event("limit_paused", 4)
        self.event("limit_resumed", 3)
        self.store.put("owned", "1", {"kind": "simulator", "ref": "X", "worker": "cart", "state": "removed"})
        self.store.put("owned", "2", {"kind": "path", "ref": "/tmp/photos", "worker": "cart", "state": "kept", "note": "not empty"})
        self.store.put("model", "opus", {"cost": 12.5})
        self.store.put("model", "deepseek", {"cost": 0.25})
        text = self.text()
        for part in ("“Fix the cart” crashed and was brought back 2 times.", "paused 1 time because of the usage limit, 1h 00m in total",
                     "1 leftover of the work cleaned up", "Kept: path /tmp/photos (not empty).", "$12.75"):
            self.assertIn(part, text)

    def test_a_worker_that_failed_and_one_that_waits(self):
        self.request()
        self.request("R2", "Add a dark theme")
        self.request("R3", "Write the help page")
        self.worker(state="failed", note="crashed 3 times in a row", endedAt=ago(2))
        self.worker("theme", "Add the dark theme", state="queued", waitReason="waits for macbook-pro", requests=["R2"])
        text = self.text()
        self.assertIn("“Fix the cart” failed: it crashed 3 times in a row.", text)
        self.assertIn("“Add the dark theme” waits to start (waits for macbook-pro).", text)
        self.assertIn("Nobody works on it right now.", text)


class LandedTest(CatchupCase):
    def setUp(self):
        super().setUp()
        self.make_repo()
        self.request()
        self.worker(head=self.head, commits=1, baseSha=self.git("rev-parse", "main"))

    def change(self):
        change, = self.facts()["changes"]
        return change

    def test_merged_request_names_the_build_the_proof_and_the_screenshot(self):
        shot = os.path.join(self.folder, "cart.png")
        open(shot, "w").close()
        self.request(state="done", proof="14 tests pass", doneAt=ago(1))
        self.landed("merged", mode="merge", commit=self.head, testflight="2.7 (118), available to testers")
        self.store.put("live", "cart", {"what": "Opened an empty cart", "saw": "It says so", "head": self.head, "shots": [shot, "/gone.png"]})
        text = self.text()
        for part in ("It is finished. “Fix the cart” is merged into main. TestFlight build: 2.7 (118), available to testers.",
                     "Proof: 14 tests pass.", "Opened an empty cart. Result: It says so.", f"Screenshot: {shot}\n",
                     "/gone.png (not found on this Mac)"):
            self.assertIn(part, text)
        self.assertNotIn(self.head[:7], text)
        self.assertNotIn("What is left", text)
        self.assertIn("Nothing waits for you.", text)

    def test_open_pull_request_waits_for_his_merge(self):
        self.landed("pr open", pr=PR)
        self.set_github(GREEN)
        text = self.text()
        self.assertIn("Waiting for you: 1 pull request to merge.", text)
        for part in (PR, "You asked: Fix the empty cart", "all checks pass", "Recommended: merge it.", "Next step: Merge the pull request."):
            self.assertIn(part, text)

    def test_pull_request_with_problems_should_wait(self):
        self.landed("pr open", pr=PR)
        self.set_github({"state": "OPEN", "mergeable": "CONFLICTING", "reviewDecision": "CHANGES_REQUESTED", "statusCheckRollup": [
            {"name": "tests", "conclusion": "FAILURE"}, {"name": "lint", "status": "IN_PROGRESS", "conclusion": ""},
            {"context": "deploy", "state": "SUCCESS"}]})
        self.assertEqual(self.change()["blockers"], ["these checks fail: tests", "some checks are still running",
                                                     "it conflicts with the target branch", "a reviewer asks for changes"])
        self.assertIn("Recommended: wait, because these checks fail: tests", self.text())

    def test_pull_request_that_was_merged_or_closed_meanwhile_does_not_wait(self):
        self.landed("pr open", pr=PR)
        for state, words in (("MERGED", "was merged"), ("CLOSED", "was closed without a merge")):
            with self.subTest(state):
                self.set_github({**GREEN, "state": state})
                text = self.text()
                self.assertIn(words, text)
                self.assertIn("Nothing waits for you.", text)
                self.assertIs(self.change()["needed"], False)

    def test_says_so_when_a_pull_request_cannot_be_checked(self):
        for url, why in ((PR, "GitHub gave an error"), ("https://bitbucket.org/wemoveph/driver/pull-requests/5", "it is not on GitHub")):
            with self.subTest(url):
                self.landed("pr open", pr=url)
                text = self.text()
                self.assertIn(f"could not check the pull request, because {why}", text)
                self.assertIn("1 pull request to merge", text)
                self.assertNotIn("Recommended: merge it", text)
                self.assertIsNone(self.change()["needed"])

    def test_full_send_pull_request_waits_for_him_only_when_the_run_stopped_working_on_it(self):
        self.landed("pr open", pr=PR, mode="full-send")
        self.set_github(GREEN)
        self.worker("land-cart", "Land the cart", role="lander", base=self.head, lands="cart", state="running")
        self.assertIn("Nothing waits for you.", self.text())
        self.store.update("worker", "land-cart", state="done")
        self.assertIn("1 pull request to merge", self.text())

    def test_branch_left_on_this_mac_waits_for_him(self):
        self.landed("on branch", mode="local")
        text = self.text()
        self.assertIn("1 branch to merge", text)
        self.assertIn("od/shop-1/cart", text)

    def test_failed_landing(self):
        self.landed("failed")
        text = self.text()
        self.assertIn("“Fix the cart” is written, but landing it failed.", text)
        self.assertNotIn("is merged into", text)

    def test_a_landing_that_turned_out_false_says_why(self):
        self.landed("failed", head=self.head, note="the commit is not on main")
        self.assertIn("landing it failed: the commit is not on main.", self.text())

    def test_a_fix_after_the_landing_still_has_to_land(self):
        self.landed("merged", head=self.head)
        self.assertIn("“Fix the cart” is merged into main.", self.text())
        self.git("checkout", "-q", "od/shop-1/cart")
        self.store.update("worker", "cart", head=self.commit("fix", "three\n"), commits=2)
        text = self.text()
        self.assertIn("An earlier version of “Fix the cart” is merged into main, but it was changed after that.", text)
        self.assertIn("the quality gate has not run on this work", text)

    def test_given_up_work_is_left_out(self):
        self.store.update("worker", "cart", state="failed", endedAt=ago(2), abandoned="Too slow")
        text = self.text()
        self.assertNotIn("Fix the cart”", text)
        self.assertEqual(self.facts()["changes"], [])

    def test_unlanded_work_names_what_is_missing(self):
        left = self.facts()["requests"][0]["left"]
        self.assertIn("the quality gate has not run on this work", left)
        self.assertEqual(len(left), 3)
        self.assertIs(self.change()["needed"], True)

    def test_work_that_reached_the_target_another_way_is_not_needed(self):
        self.commit("same change, squashed", "two\n")
        self.commit("something else", "x\n", "other.txt")
        self.assertIs(self.change()["needed"], False)
        self.assertIn("Not needed any more: its changes are already on main.", self.text())

    def test_conflict_with_the_target_and_a_target_that_moved_a_lot(self):
        self.commit("another change", "three\n")
        with mock.patch.object(catchup, "MANY_NEWER_COMMITS", 1):
            notes = " ".join(self.change()["notes"])
        self.assertIn("no longer merges into main without conflicts", notes)
        self.assertIn("main has moved a lot", notes)

    def test_says_so_when_the_target_cannot_be_fetched_or_compared(self):
        self.git("remote", "add", "origin", os.path.join(self.folder, "missing.git"))
        self.git("update-ref", "refs/remotes/origin/main", "main")
        self.run_doc["landing"]["remote"] = "origin"
        self.assertIn("could not fetch the newest main", " ".join(self.change()["notes"]))
        self.run_doc["landing"]["target"] = "gone"
        self.assertIsNone(self.change()["needed"])
        self.assertIn("could not compare it with gone", self.text())

    def test_finished_run_points_to_a_new_one(self):
        self.run_doc["state"] = "done"
        self.assertIn("ask for it again in a new run", self.text())


if __name__ == "__main__":
    unittest.main()
