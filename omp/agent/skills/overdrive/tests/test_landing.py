import os, subprocess, sys, tempfile, unittest, uuid

os.environ.setdefault("OVERDRIVE_HOME", tempfile.mkdtemp())
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "lib"))

import landing
from store import Store

OLDER = "b2" * 20


class RepoCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.workspace = os.path.realpath(folder.name)
        self.repo = os.path.join(self.workspace, "shop")
        os.mkdir(self.repo)
        self.git("init", "-q", "-b", "main")
        self.git("-c", "user.name=T", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false",
                 "commit", "-q", "--allow-empty", "-m", "start")

    def git(self, *args):
        return subprocess.run(["git", "-C", self.repo, *args], check=True, capture_output=True, text=True).stdout.strip()

    def remote(self, url, *branches, default=None):
        self.git("remote", "add", "origin", url)
        for branch in branches:
            self.git("update-ref", f"refs/remotes/origin/{branch}", "HEAD")
        if default:
            self.git("symbolic-ref", "refs/remotes/origin/HEAD", f"refs/remotes/origin/{default}")

    def file(self, path, text=""):
        path = os.path.join(self.repo, path)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        return os.path.realpath(path)

    def check(self, mode, target, remote="origin", **options):
        rules = landing.policy(self.repo, **options)
        self.assertEqual((rules["mode"], rules["target"], rules["remote"]), (mode, target, remote), rules["why"])
        return rules


class PolicyTest(RepoCase):
    def test_personal_project_with_dev_merges_into_dev(self):
        self.remote("https://github.com/aslaii/shop.git", "main", "dev", default="main")
        rules = self.check("merge", "dev")
        self.assertEqual(rules["why"], "Personal project: finished work is merged straight to dev and pushed.")
        self.assertIsNone(rules["testflight"])

    def test_personal_project_uses_its_default_branch_without_dev(self):
        self.remote("git@github.com:aslaii/shop.git", "main", "develop", default="develop")
        self.check("merge", "develop")

    def test_personal_project_with_only_main_and_no_known_default(self):
        self.remote("ssh://git@github.com/Aslaii/shop", "main")
        self.check("merge", "main")

    def test_a_dev_branch_that_is_only_local_is_not_the_target_of_a_push(self):
        self.remote("https://github.com/aslaii/shop", "main")
        self.git("branch", "dev")
        self.check("merge", "main")

    def test_project_without_remote_merges_on_this_mac(self):
        rules = self.check("merge", "main", remote=None)
        self.assertIn("because there is no remote", rules["why"])
        self.git("branch", "dev")
        self.check("merge", "dev", remote=None)

    def test_company_project_gets_pull_requests(self):
        self.remote("https://github.com/mobii-ph/Shop.git", "main", "dev", default="main")
        self.assertIn("mobii-ph", self.check("pr", "dev")["why"])
        self.check("full-send", "dev", full_send=True)

    def test_owner_name_inside_another_owners_url_is_not_personal(self):
        self.remote("https://github.com/mobii-ph/aslaii.git", "main")
        self.check("pr", "main")

    def test_bitbucket_with_release_branches_targets_the_checked_out_release(self):
        self.remote("git@bitbucket.org:wemoveph/driver.git", "production", "release/6.26.9", "release/6.26.10")
        self.git("checkout", "-q", "--detach")
        self.check("pr", "release/6.26.10")

    def test_nothing_leaves_when_the_target_is_unknown(self):
        self.remote("git@bitbucket.org:wemoveph/driver.git", "production", "release/1.0")
        self.git("checkout", "-q", "-b", "bugfix/dr-1")
        self.assertIn("unclear", self.check("local", None)["why"])

    def test_owner_can_override_the_detection(self):
        self.remote("https://github.com/aslaii/shop", "main", "dev")
        self.check("pr", "dev", override="pr")
        self.check("full-send", "dev", override="pr", full_send=True)
        self.check("local", "dev", override="local")
        self.check("local", "dev", override="local", full_send=True)

    def test_owner_can_have_company_work_merged(self):
        self.remote("https://github.com/mobii-ph/shop", "main", "dev")
        self.check("merge", "dev", override="merge")

    def test_full_send_keeps_a_personal_project_without_pull_requests(self):
        self.remote("https://github.com/aslaii/shop", "main")
        self.check("merge", "main", full_send=True)

    def test_a_pull_request_needs_a_remote(self):
        self.assertIn("no remote", self.check("local", "main", remote=None, override="pr")["why"])


class TestFlightTest(RepoCase):
    def way(self, **options):
        return landing.policy(self.repo, **options)["testflight"]

    def test_release_script(self):
        self.file("scripts/release-testflight.sh", "xcodebuild archive")
        self.assertIn("scripts/release-testflight.sh", self.way())

    def test_release_script_is_found_by_its_content_and_its_checks_are_not_run(self):
        self.file("scripts/release-shop.check.ts", "// TestFlight")
        self.file("scripts/release-shop.ts", "// Ships to internal TestFlight")
        self.assertIn("scripts/release-shop.ts", self.way())

    def test_release_script_for_something_else_does_not_count(self):
        self.file("scripts/release.ts", "// uploads a tarball")
        self.file(".github/workflows/release.yml", "run: bun scripts/release.ts")
        self.file("codemagic.yaml", "workflows:\n  android: {}")
        self.assertIsNone(self.way())

    def test_skill_of_the_project_wins(self):
        self.file("scripts/release-testflight.sh")
        skill = self.file(".claude/skills/release-shop/SKILL.md", "Ship to TestFlight")
        self.assertIn(skill, self.way())

    def test_skill_in_the_workspace_counts_only_for_the_project_it_names(self):
        skill = self.file("../.agents/skills/release-app/SKILL.md", "Ship other-app to TestFlight")
        self.assertIsNone(self.way())
        self.file("../.agents/skills/release-app/SKILL.md", "Ship shop to TestFlight")
        self.assertIn(skill, self.way())

    def test_other_ways(self):
        for path, text in (("eas.json", "{}"), ("codemagic.yaml", "submit_to_testflight: true"),
                           ("ios/fastlane/Fastfile", "upload_to_testflight"), (".github/workflows/ios.yml", "name: TestFlight")):
            with self.subTest(path):
                made = self.file(path, text)
                self.assertIn(path, self.way())
                os.remove(made)

    def test_builds_ship_only_after_a_merge_of_a_personal_project(self):
        self.file("eas.json", "{}")
        self.assertIsNone(self.way(override="local"))
        self.remote("https://github.com/mobii-ph/shop", "dev")
        self.assertIsNone(self.way(full_send=True))


class ReadyTest(RepoCase):
    def setUp(self):
        super().setUp()
        self.store = Store(os.path.join(self.workspace, "state.db"))
        self.addCleanup(self.store.db.close)
        self.start = self.git("rev-parse", "HEAD")
        self.store.put("run", "run", {"repo": self.repo, "landing": {"mode": "merge", "target": "main", "remote": None}})
        self.head = self.work("cart", self.start)

    def commit_on(self, base):
        self.git("checkout", "-q", "--detach", base)
        self.git("-c", "user.name=T", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false",
                 "commit", "-q", "--allow-empty", "-m", f"work {uuid.uuid4()}")
        return self.git("rev-parse", "HEAD")

    def work(self, name, base):
        head = self.commit_on(base)
        self.store.put("worker", name, {"name": name, "head": head, "baseSha": base})
        return head

    def approve(self, head=None, name="cart"):
        head, base = head or self.head, self.store.get("worker", name)["baseSha"]
        self.store.put("gate", name, {"worker": name, "head": head, "base": base, "ok": True})
        self.store.put("verdict", name, {"worker": name, "head": head, "verdict": "approve"})
        self.store.put("live", name, {"worker": name, "head": head})

    def assert_reasons(self, *words, name="cart"):
        reasons = landing.ready(self.store, name)
        self.assertEqual(len(reasons), len(words), reasons)
        for word, reason in zip(words, reasons):
            self.assertIn(word, reason)

    def test_everything_missing_is_named(self):
        self.assert_reasons("gate has not run", "no quality reviewer", "nobody has used")

    def test_ready_when_all_three_are_for_this_head(self):
        self.approve()
        self.assert_reasons()
        self.approve(self.head[:9])
        self.assert_reasons()

    def test_each_check_of_an_older_head_is_refused(self):
        self.approve(OLDER)
        self.assert_reasons("gate ran on an older version", "review was of an older version", "checked with an older version")
        for kind, word in (("gate", "gate ran"), ("verdict", "review was"), ("live", "product was")):
            with self.subTest(kind):
                self.approve()
                self.store.update(kind, "cart", head=OLDER)
                self.assert_reasons(word)

    def test_a_gate_that_compared_with_another_commit_is_refused(self):
        self.approve()
        self.store.update("gate", "cart", base=self.head)
        self.assert_reasons("did not look at the whole change")

    def test_only_a_quality_reviewer_can_approve(self):
        self.approve()
        self.store.update("verdict", "cart", role="reviewer")
        self.assert_reasons("without the role quality")

    def test_a_bug_fix_needs_a_test_that_fails_on_the_old_code(self):
        self.approve()
        self.store.update("worker", "cart", bug=True)
        self.assert_reasons("fails on the old code")
        self.store.update("gate", "cart", tests={"failsWithoutChange": True})
        self.assert_reasons()
        self.store.update("gate", "cart", tests={"failsWithoutChange": False})
        self.store.update("verdict", "cart", noBugTest="Only a real phone shows it")
        self.assert_reasons()

    def test_work_on_top_of_another_worker_needs_that_one_checked_or_landed(self):
        page = self.work("page", self.head)
        self.approve(page, "page")
        self.assert_reasons("builds on cart, which may not land yet", name="page")
        self.approve()
        self.assert_reasons(name="page")
        self.store.update("verdict", "cart", verdict="changes")
        self.assert_reasons("asked for changes", name="page")
        self.store.put("landed", "cart", {"worker": "cart", "state": "failed", "head": self.head})
        self.assert_reasons("asked for changes", name="page")
        self.store.update("landed", "cart", state="merged")
        self.assert_reasons(name="page")

    def test_a_rejected_change_two_levels_below_is_in_the_way(self):
        page = self.work("page", self.head)
        menu = self.work("menu", page)
        self.approve(page, "page")
        self.approve(menu, "menu")
        self.assert_reasons("builds on cart", name="menu")

    def test_work_on_top_of_an_outdated_version_is_refused(self):
        page = self.work("page", self.head)
        self.approve(page, "page")
        fixed = self.commit_on(self.head)
        self.store.update("worker", "cart", head=fixed)
        self.approve(fixed)
        self.assert_reasons("older version of cart", name="page")

    def test_unfinished_commits_of_the_owner_are_named(self):
        unfinished = self.commit_on(self.start)
        head = self.work("page", unfinished)
        self.approve(head, "page")
        self.assert_reasons(unfinished[:10], name="page")
        for mode, words in (("pr", ()), ("local", ()), ("full-send", (unfinished[:10],))):
            with self.subTest(mode):
                self.store.update("run", "run", startBase=unfinished, landing={"mode": mode, "target": "main", "remote": None})
                self.assert_reasons(*words, name="page")

    def test_the_target_on_the_remote_counts_when_there_is_one(self):
        self.git("update-ref", "refs/remotes/origin/main", self.start)
        self.store.update("run", "run", landing={"mode": "merge", "target": "main", "remote": "origin"})
        not_pushed = self.commit_on("main")
        self.git("update-ref", "refs/heads/main", not_pushed)
        head = self.work("page", not_pushed)
        self.approve(head, "page")
        self.assert_reasons(not_pushed[:10], name="page")

    def test_given_up_work_does_not_land(self):
        self.approve()
        self.store.update("worker", "cart", abandoned="Too slow")
        self.assert_reasons("given up: Too slow")

    def test_a_failed_gate_and_requested_changes_are_refused(self):
        self.approve()
        self.store.update("gate", "cart", ok=False)
        self.store.update("verdict", "cart", verdict="changes")
        self.assert_reasons("found problems", "asked for changes")

    def test_nothing_committed_yet(self):
        self.approve()
        self.store.update("worker", "cart", head=None)
        self.assert_reasons("no committed work")
        self.assertEqual(len(landing.ready(self.store, "unknown")), 1)


if __name__ == "__main__":
    unittest.main()
