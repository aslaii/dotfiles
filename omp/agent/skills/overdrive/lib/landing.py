import glob, os, re, subprocess

OWNER_NAMES = ("aslaii",)
SKILL_FOLDERS = (".agents/skills", ".claude/skills")
SHIPS = re.compile(r"testflight", re.IGNORECASE)
FASTLANE_SHIPS = re.compile(r"testflight|\bpilot\b")
RELEASE_WAYS = (
    ("scripts/release*", SHIPS, "Run {path} the way its first lines describe."),
    ("eas.json", re.compile(""), "Run `eas build --platform ios --auto-submit` with the store profile of {path}."),
    ("codemagic.yaml", re.compile(r"submit_to_testflight:\s*true"), "Start the TestFlight workflow of {path} on Codemagic."),
    ("fastlane/Fastfile", FASTLANE_SHIPS, "Run the TestFlight lane of {path}."),
    ("ios/fastlane/Fastfile", FASTLANE_SHIPS, "Run the TestFlight lane of {path}."),
    (".github/workflows/*.y*ml", SHIPS, "Let the GitHub workflow {path} ship the build, and start it if the merge does not."),
)
OUTCOMES = {
    "merge": "finished work is merged straight to {target} and pushed.",
    "pr": "finished work becomes a pull request into {target}, which waits for you.",
    "full-send": "full send, so each pull request into {target} is merged as soon as its checks pass.",
    "local": "finished work stays on its own branch on this Mac.",
}
SHORTEST_SHA = 7


def git(repo, *args):
    done = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True)
    return done.stdout.strip() if done.returncode == 0 else ""


def remote_owner(url):
    match = re.match(r"(?:\w+://[^/]+/|[^/]+:)([^/]+)/", url)
    return match.group(1) if match else None


def target_branch(repo):
    on_remote = git(repo, "for-each-ref", "--format=%(refname:lstrip=3)", "refs/remotes/origin").splitlines()
    names = on_remote or git(repo, "for-each-ref", "--format=%(refname:lstrip=2)", "refs/heads").splitlines()
    default = git(repo, "symbolic-ref", "refs/remotes/origin/HEAD").replace("refs/remotes/origin/", "", 1)
    for name in ("dev", default, "main", "master"):
        if name in names:
            return name
    current = git(repo, "branch", "--show-current")
    if current:
        return None if on_remote else current
    newest_release_first = "--sort=-version:refname"
    checked_out = git(repo, "for-each-ref", "--points-at=HEAD", newest_release_first, "--format=%(refname:lstrip=3)",
                      "refs/remotes/origin").splitlines()
    return checked_out[0] if checked_out else None


def read(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return ""


def release_skill(repo):
    workspace, project = os.path.split(repo)
    for root in (repo, workspace):
        for folder in SKILL_FOLDERS:
            for path in sorted(glob.glob(os.path.join(glob.escape(root), folder, "release-*", "SKILL.md"))):
                text = read(path)
                is_about_this_project = root == repo or project in text
                if is_about_this_project and SHIPS.search(text):
                    return path
    return None


def testflight_way(repo):
    skill = release_skill(repo)
    if skill:
        return f"Follow the release skill at {skill}."
    for pattern, ships, sentence in RELEASE_WAYS:
        for path in sorted(glob.glob(os.path.join(glob.escape(repo), pattern))):
            name = os.path.relpath(path, repo)
            is_test = re.search(r"\.(check|test|spec)\.", name)
            if os.path.isfile(path) and not is_test and ships.search(f"{name}\n{read(path)}"):
                return sentence.format(path=name)
    return None


def policy(repo_path, override=None, full_send=False):
    repo = os.path.realpath(repo_path)
    url = git(repo, "remote", "get-url", "--push", "origin")
    owner = remote_owner(url)
    personal = not url or (owner or "").lower() in OWNER_NAMES
    target = target_branch(repo)

    mode = override or ("merge" if personal else "pr")
    if mode == "pr" and full_send:
        mode = "full-send"
    outcome = OUTCOMES[mode].format(target=target)
    if mode == "merge" and not url:
        outcome = f"finished work is merged into {target} on this Mac, because there is no remote."
    who = "Personal project" if personal else f"Not a personal project ({owner or url})"
    reason = "You chose this" if override else who
    if mode in ("pr", "full-send") and not url:
        mode, reason = "local", who
        outcome = "there is no remote to open a pull request on, so finished work stays on its own branch."
    elif mode != "local" and not target:
        mode, reason = "local", who
        outcome = "it is unclear which branch takes finished work, so it stays on its own branch."

    ships_builds = personal and mode in ("merge", "full-send")
    return {"mode": mode, "target": target, "remote": "origin" if url else None,
            "why": f"{reason}: {outcome}",
            "testflight": testflight_way(repo) if ships_builds else None}


def same_commit(a, b):
    a, b = a or "", b or ""
    return min(len(a), len(b)) >= SHORTEST_SHA and (a.startswith(b) or b.startswith(a))


def target_ref(rules):
    target, remote = rules.get("target"), rules.get("remote")
    if not target:
        return None
    return f"refs/remotes/{remote}/{target}" if remote else f"refs/heads/{target}"


def is_part_of(repo, older, newer):
    if not (repo and older and newer):
        return False
    return subprocess.run(["git", "-C", repo, "merge-base", "--is-ancestor", older, newer], capture_output=True).returncode == 0


def commits_not_on_target(repo, rules, base):
    ref = target_ref(rules)
    return git(repo, "log", "--format=%h %s", f"{ref}..{base}").splitlines() if ref else []


def counts_as_landed(landed, author):
    if not landed or landed["state"] == "failed":
        return False
    return not landed.get("head") or same_commit(landed["head"], author.get("head"))


def tests_words(gate):
    verdict = (gate.get("tests") or {}).get("verdict")
    return f"tests: {verdict}" if verdict and verdict != "no test" else "no tests were run"


def base_problem(store, worker):
    run, base = store.get("run", "run") or {}, worker.get("baseSha")
    repo, rules = run.get("repo"), run.get("landing") or {}
    if not base:
        return "it is not known which commit this work started from"
    owner_reviews_the_result = rules.get("mode") in ("pr", "local")
    if is_part_of(repo, base, target_ref(rules)) or (owner_reviews_the_result and is_part_of(repo, base, run.get("startBase"))):
        return None

    others = [w for w in store.all("worker").values() if w["name"] != worker["name"] and w.get("head")]
    landed = store.all("landed")
    for w in others:
        doc = landed.get(w["name"])
        if doc and doc["state"] != "failed" and is_part_of(repo, base, doc.get("head") or w["head"]):
            return None

    def made_this_commit(w):
        return not same_commit(w.get("baseSha"), base) and is_part_of(repo, w.get("baseSha"), base) and is_part_of(repo, base, w["head"])

    makers = [w for w in others if made_this_commit(w)]
    missing = {w["name"]: ready(store, w["name"]) for w in makers if same_commit(w["head"], base)}
    if [] in missing.values():
        return None
    if missing:
        name, reasons = next(iter(missing.items()))
        return f"it builds on {name}, which may not land yet: {'; '.join(reasons)}"
    if makers:
        return f"it builds on an older version of {makers[0]['name']} that never landed; do this work again on the newest commit of that branch"
    return f"it builds on commit {base[:10]}, which is not on {rules.get('target') or 'any target branch'}"


def has_bug_proof(gate, verdict=None):
    return bool((gate.get("tests") or {}).get("failsWithoutChange") or (verdict or {}).get("noBugTest"))


def ready(store, worker):
    author = store.get("worker", worker) or {}
    head = author.get("head")
    if not head:
        return ["there is no committed work to land yet"]
    if author.get("abandoned"):
        return [f"it was given up: {author['abandoned']}"]
    gate, verdict, live = (store.get(kind, worker) for kind in ("gate", "verdict", "live"))
    reasons = []

    if not gate:
        reasons.append("the quality gate has not run on this work")
    elif not same_commit(gate["head"], head):
        reasons.append("the quality gate ran on an older version of this work; it must run again")
    elif not same_commit(gate.get("base"), author.get("baseSha")):
        reasons.append("the quality gate did not look at the whole change; the author must run it again without --base")
    elif not gate["ok"]:
        reasons.append("the quality gate found problems that are not fixed")

    if not verdict:
        reasons.append("no quality reviewer has approved this work")
    elif not same_commit(verdict["head"], head):
        reasons.append("the quality review was of an older version of this work; it must be reviewed again")
    elif verdict["verdict"] != "approve":
        reasons.append("the quality reviewer asked for changes")
    elif verdict.get("role", "quality") != "quality":
        reasons.append("the approval came from a reviewer without the role quality; a quality reviewer must judge this work")

    if not live:
        reasons.append("nobody has used the running product with this work yet")
    elif not same_commit(live["head"], head):
        reasons.append("the running product was checked with an older version of this work; it must be checked again")

    if author.get("bug") and gate and not has_bug_proof(gate, verdict):
        reasons.append("it fixes a bug, but no test of it fails on the old code; add one that shows the bug, "
                       "or let the quality reviewer say with --no-bug-test why no test can")

    problem_below = base_problem(store, author)
    return reasons + ([problem_below] if problem_below else [])
