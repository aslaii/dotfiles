import collections, concurrent.futures, datetime, json, os, subprocess, textwrap

import landing
from common import GATES, LIVE, ORCHESTRATOR, span

TIMEOUT_S = 15
MANY_NEWER_COMMITS = 50
GH_FIELDS = "state,mergeable,reviewDecision,statusCheckRollup"
CHECK_PASSED = ("SUCCESS", "NEUTRAL", "SKIPPED")
CHECK_FAILED = ("FAILURE", "ERROR", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "STARTUP_FAILURE")
ADVISERS = {"fable": "Fable", "neon": "Neon"}
NEVER_ASK_FOR_A_PASSWORD = {"GIT_TERMINAL_PROMPT": "0", "GH_PROMPT_DISABLED": "1",
                            "GIT_SSH_COMMAND": "ssh -o BatchMode=yes -o ConnectTimeout=8"}
WHAT_HELPERS_DO = {"planner": "is being planned", "reviewer": "is being reviewed", "quality": "is being reviewed",
                   "lander": "is being landed"}
WORKING_ON_IT = {"queued": "waits to start", "starting": "is starting", "running": "is being worked on",
                 "idle": "has finished a step, and the orchestrator decides what comes next", "blocked": "waits for an approval",
                 "held": "is paused for now", "stopping": "is being closed", "reviving": "stopped and is being brought back"}
THE_RUN_GOES_ON = "Nothing for you to do; the run goes on with it."


def moment(iso):
    return datetime.datetime.fromisoformat(iso).timestamp()


def clock(iso):
    return datetime.datetime.fromisoformat(iso).astimezone().strftime("%a %d %b, %H:%M")


def brief_text(text, limit=300):
    return textwrap.shorten(text or "", limit, placeholder="…")


def sentence(text):
    text = " ".join((text or "").split())
    return text if text.endswith((".", "!", "?", "…")) else f"{text}."


def quoted(title):
    return f"“{title}”"


def run_tool(*command):
    try:
        return subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=TIMEOUT_S,
                              env={**os.environ, **NEVER_ASK_FOR_A_PASSWORD})
    except (OSError, subprocess.TimeoutExpired):
        return None


def git(repo, *args):
    done = run_tool("git", "-C", repo, *args)
    return done.stdout.strip() if done and done.returncode == 0 else None


def ask_github(url):
    if "github.com/" not in url:
        return None, "it is not on GitHub"
    done = run_tool(os.environ.get("OD_GH") or "gh", "pr", "view", url, "--json", GH_FIELDS)
    if done is None:
        return None, "GitHub did not answer"
    if done.returncode != 0:
        return None, "GitHub gave an error"
    try:
        return json.loads(done.stdout), None
    except ValueError:
        return None, "GitHub gave an unreadable answer"


def check_result(check):
    return (check.get("conclusion") or check.get("state") or "").upper()


def pull_request_state(url):
    answer, problem = ask_github(url)
    if problem:
        return {"state": "unknown", "notes": [f"could not check the pull request, because {problem}"], "blockers": []}
    checks = answer.get("statusCheckRollup") or []
    failed = [c.get("name") or c.get("context") or "a check" for c in checks if check_result(c) in CHECK_FAILED]
    pending = [c for c in checks if check_result(c) not in CHECK_PASSED + CHECK_FAILED]
    notes, blockers = [], []
    if failed:
        blockers.append(f"these checks fail: {', '.join(failed)}")
    if pending:
        blockers.append("some checks are still running")
    if answer.get("mergeable") == "CONFLICTING":
        blockers.append("it conflicts with the target branch")
    if answer.get("mergeable") == "UNKNOWN":
        notes.append("GitHub does not know yet whether it can be merged")
    if answer.get("reviewDecision") == "CHANGES_REQUESTED":
        blockers.append("a reviewer asks for changes")
    if answer.get("reviewDecision") == "REVIEW_REQUIRED":
        blockers.append("it still needs a review")
    if answer.get("reviewDecision") == "APPROVED":
        notes.append("it is approved")
    if checks and not failed and not pending:
        notes.append("all checks pass")
    if not checks:
        notes.append("it has no checks")
    return {"state": answer["state"].lower(), "notes": notes, "blockers": blockers}


def compare_with_target(repo, commit, ref, target):
    merged = run_tool("git", "-C", repo, "merge-tree", "--write-tree", ref, commit)
    newer = git(repo, "rev-list", "--count", f"{commit}..{ref}")
    if not merged or merged.returncode not in (0, 1) or newer is None:
        return None, [f"could not compare it with {target}"]
    if merged.returncode == 0 and merged.stdout.strip() == git(repo, "rev-parse", f"{ref}^{{tree}}"):
        return False, [f"its changes are already on {target}"]
    notes = []
    if merged.returncode == 1:
        notes.append(f"it no longer merges into {target} without conflicts")
    if int(newer) >= MANY_NEWER_COMMITS:
        notes.append(f"{target} has moved a lot since then ({newer} newer commits), so check that it still fits")
    return True, notes


def fetched_target(run):
    rules = run.get("landing") or {}
    repo, target, remote, ref = run.get("repo"), rules.get("target"), rules.get("remote"), landing.target_ref(rules)
    if not repo or not ref:
        return None, None
    if not remote:
        return ref, None
    fetched = git(repo, "fetch", "--quiet", remote, target) is not None
    warning = None if fetched else f"could not fetch the newest {target}, so this compares with the last known one"
    return ref, warning


def check_change(run, ref, warning, author, landed):
    url = landed.get("pr")
    pull = pull_request_state(url) if url else {"state": "branch", "notes": [], "blockers": []}
    change = {"title": author["title"], "branch": author.get("branch"), "url": url, **pull}
    if pull["state"] == "merged":
        return {**change, "needed": False, "notes": ["it is already merged"], "blockers": []}
    if pull["state"] == "closed":
        return {**change, "needed": False, "notes": ["it was closed without a merge"], "blockers": []}
    commit = author.get("head") or author.get("branch")
    if not ref or not commit:
        return {**change, "needed": None, "notes": pull["notes"] + ["could not compare it with a target branch"]}
    target = run["landing"]["target"]
    needed, notes = compare_with_target(run["repo"], commit, ref, target)
    if needed is False and landed.get("state") == "failed":
        needed, notes = None, [f"it reached {target}, but the landing failed; check whether it was taken back"]
    if needed and pull["state"] == "unknown":
        needed = None
    return {**change, "needed": needed, "notes": pull["notes"] + notes + ([warning] if warning else [])}


def check_changes(run, workers, landed):
    def has_open_work(name, worker):
        has_commits = worker.get("branch") and worker.get("commits")
        is_merged = landed.get(name, {}).get("state") == "merged"
        return worker["role"] == "worker" and (has_commits or name in landed) and not is_merged
    authors = {name: w for name, w in workers.items() if has_open_work(name, w)}
    if not authors:
        return {}
    ref, warning = fetched_target(run)
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        checked = pool.map(lambda name: check_change(run, ref, warning, authors[name], landed.get(name, {})), authors)
        return dict(zip(authors, checked))


def lander_is_busy(author, workers):
    return any(w["role"] == "lander" and w.get("lands") == author["name"] and w["state"] in LIVE and w["state"] != "idle"
               for w in workers.values())


def step(place, left=(), next=None):
    return {"place": place, "left": list(left), "next": next}


def pull_request_step(author, doc, change, workers):
    url, title = doc.get("pr"), quoted(author["title"])
    if change["state"] == "merged":
        return step(f"The pull request for {title} was merged ({url}).")
    if change["state"] == "closed":
        return step(f"The pull request for {title} was closed without a merge ({url}).", ["to know whether you still want it"],
                    "Say whether you still want it.")
    if change["state"] == "unknown":
        return step(f"A pull request for {title} was opened ({url}).", ["your merge, if it is still open"],
                    "Look at the pull request; its state could not be checked.")
    place = f"The pull request for {title} is open ({url})."
    if doc.get("mode") == "full-send" and lander_is_busy(author, workers):
        return step(place, change["blockers"] or ["the merge"], "Nothing for you to do; the run merges it once everything is settled.")
    if change["blockers"]:
        return step(place, [*change["blockers"], "your merge"], "Wait with the merge until this is settled.")
    return step(place, ["your merge"], "Merge the pull request.")


def landed_step(author, doc, change, workers):
    title = quoted(author["title"])
    if doc["state"] == "merged":
        build = f" TestFlight build: {sentence(doc['testflight'])}" if doc.get("testflight") else ""
        link = f" ({doc['pr']})" if doc.get("pr") else ""
        return step(f"{title} is merged into {doc['target']}{link}.{build}")
    if doc["state"] == "pr open":
        return pull_request_step(author, doc, change, workers)
    if doc["state"] == "on branch":
        return step(f"{title} is finished on the branch {author['branch']}, and nothing was merged.", ["the merge"],
                    f"Merge the branch into {doc.get('target') or 'your own branch'} when you want it.")
    why = f": {doc['note']}" if doc.get("note") else ""
    return step(sentence(f"{title} is written, but landing it failed{why}"), ["fixing what stopped the landing"], THE_RUN_GOES_ON)


def outdated_landing_words(doc):
    if doc["state"] == "merged":
        return f"is merged into {doc['target']}"
    if doc["state"] == "pr open":
        return f"has an open pull request ({doc.get('pr')})"
    return "is finished on its own branch"


def working_step(store, author, change, outdated):
    title, state = quoted(author["title"]), author["state"]
    if state == "failed":
        return step(f"{title} failed: it {author.get('note') or 'could not go on'}.", ["the work itself"],
                    "Say whether to try it again or drop it; until then the run decides.")
    if change and change["needed"] is False:
        return step(f"{title}: {change['notes'][0]}.")
    if state == "done" and not change:
        return step(f"{title} has ended.")
    missing = landing.ready(store, author["name"]) or ["the landing"]
    if outdated:
        return step(f"An earlier version of {title} {outdated_landing_words(outdated)}, but it was changed after that.", missing, THE_RUN_GOES_ON)
    if state == "done":
        return step(f"{title} is written, but not landed.", missing, THE_RUN_GOES_ON)
    why = author.get("waitReason") if state == "queued" else (author.get("tool") or {}).get("intent")
    detail = f" ({why})" if why and state in ("queued", "running") else ""
    left = missing if state == "idle" and change else ["the rest of the work, its review and the landing"]
    return step(f"{title} {WORKING_ON_IT[state]}{detail}.", left, THE_RUN_GOES_ON)


def request_facts(store, run, request, workers, landed, outdated, changes):
    mine = {name: w for name, w in workers.items() if request["id"] in (w.get("requests") or [])}
    authors = {name: w for name, w in mine.items() if w["role"] == "worker"}
    closed = request["state"] in ("done", "dropped")
    merged_before_it_closed = {name: doc for name, doc in outdated.items() if closed and doc["state"] == "merged"}
    places = {**merged_before_it_closed, **landed}
    steps = [landed_step(w, places[name], changes.get(name), workers) for name, w in authors.items() if name in places]
    if not closed:
        steps += [working_step(store, w, changes.get(name), outdated.get(name)) for name, w in authors.items() if name not in landed]
        busy = {w["role"] for w in mine.values() if w["state"] in LIVE and w["state"] != "idle"}
        steps += [step(f"It {words}.") for words in dict.fromkeys(WHAT_HELPERS_DO[r] for r in WHAT_HELPERS_DO if r in busy)]
        if any(landed.get(name, {}).get("state") in ("merged", "pr open") and not store.get("live", name) for name in authors):
            steps.append(step(None, ["trying it in the running product"]))
    if not steps and not closed:
        steps = [step("Nobody works on it right now.", ["all of it"], THE_RUN_GOES_ON)]

    if request["state"] == "dropped":
        steps = [step(f"It was dropped. {sentence(request.get('proof'))}")]
    elif request["state"] == "done":
        steps = [{**s, "left": [], "next": None} if s["next"] == THE_RUN_GOES_ON else s for s in steps]
    nexts = list(dict.fromkeys(s["next"] for s in steps if s["next"]))
    needs_owner = [n for n in nexts if n != THE_RUN_GOES_ON]
    if not nexts and not closed:
        nexts = [THE_RUN_GOES_ON]
    if run["state"] == "done" and THE_RUN_GOES_ON in nexts:
        nexts = ["The run is over; ask for it again in a new run if you still want it."]
    live = [store.get("live", name) for name in authors]
    return {"id": request["id"], "text": request["text"], "state": request["state"],
            "proof": request.get("proof") if request["state"] == "done" else None,
            "places": [s["place"] for s in steps if s["place"]], "left": list(dict.fromkeys(item for s in steps for item in s["left"])),
            "next": needs_owner or nexts, "live": [live_facts(doc) for doc in live if doc]}


def live_facts(doc):
    return {"what": doc["what"], "saw": doc["saw"],
            "shots": [{"path": os.path.abspath(p), "found": os.path.isfile(p)} for p in doc.get("shots") or []]}


def waiting_changes(store, workers, landed, changes):
    requests, found = store.all("request"), []
    for name, change in changes.items():
        doc, author = landed.get(name, {}), workers[name]
        run_still_merges_it = doc.get("mode") == "full-send" and lander_is_busy(author, workers)
        waits = doc.get("state") in ("pr open", "on branch") and change["needed"] is not False and not run_still_merges_it
        if not waits:
            continue
        live = store.get("live", name)
        found.append({**change, "asked": [requests[r]["text"] for r in author.get("requests") or [] if r in requests],
                      "target": doc.get("target"), "live": live_facts(live) if live else None})
    return found


def pause_facts(events, recent):
    spans, began = [], None
    for event in events:
        if event["type"] == "limit_paused":
            began = event["ts"]
        elif event["type"] == "limit_resumed" and began:
            spans.append((began, event["ts"]))
            began = None
    ended = [moment(end) - moment(start) for start, end in spans if recent(end)]
    return {"count": len(ended) + bool(began), "seconds": sum(ended), "still": bool(began)}


def cleanup_facts(store, run):
    owned = store.all("owned").values()
    ended = [e for e in store.events() if e["type"] == "run_ended"]
    removed = ended[-1].get("removed") if ended else [o for o in owned if o["state"] == "removed"]
    kept = [f"{o['kind']} {o['ref']}" + (f" ({o['note']})" if o.get("note") else "") for o in owned if o["state"] == "kept"]
    return {"removed": len(removed or []), "kept": run.get("leftovers") or kept}


def split_landings(docs, workers):
    landed, outdated = {}, {}
    for name, doc in docs.items():
        author = workers.get(name, {})
        newer_commits_do_not_matter = author.get("abandoned") or doc["state"] == "failed"
        still_true = newer_commits_do_not_matter or landing.counts_as_landed(doc, author)
        (landed if still_true else outdated)[name] = doc
    return landed, outdated


def was_given_up(worker, landed):
    return bool(worker.get("abandoned")) and landed.get(worker["name"], {"state": "failed"})["state"] == "failed"


def facts(store, run, since_iso):
    since = since_iso or run["startedAt"]

    def recent(iso):
        return bool(iso) and moment(iso) >= moment(since)

    everyone, events = store.all("worker"), store.events()
    landed, outdated = split_landings(store.all("landed"), everyone)
    workers = {name: w for name, w in everyone.items() if name != ORCHESTRATOR and not was_given_up(w, landed)}
    decisions = store.all("decision").values()
    changes = check_changes(run, workers, landed)
    revived = collections.Counter(e["who"] for e in events if e["type"] == "worker_back" and recent(e["ts"]))
    titles = {name: "The orchestrator" if name == ORCHESTRATOR else quoted(w["title"]) for name, w in everyone.items()}
    return {
        "project": run["project"], "since": since, "over": run["state"] == "done",
        "landing": (run.get("landing") or {}).get("why"),
        "decisions": [d for d in decisions if d["state"] == "open"],
        "advising": [d["question"] for d in decisions if d["state"] == "advising"],
        "approvals": [w["title"] for w in workers.values() if w["state"] == "blocked"],
        "merges": waiting_changes(store, workers, landed, changes),
        "requests": [request_facts(store, run, r, workers, landed, outdated, changes) for r in store.all("request").values()
                     if r["state"] not in ("done", "dropped") or recent(r.get("doneAt"))],
        "decided": [d for d in decisions if d["state"] == "answered" and d.get("answeredBy") == "overdrive" and recent(d.get("answeredAt"))],
        "changes": list(changes.values()),
        "patterns": [p for p in store.all("pattern").values() if recent(p["at"])],
        "revived": {titles.get(name, "A session"): times for name, times in revived.items()},
        "failed": [{"title": w["title"], "why": w.get("note")} for w in workers.values() if w["state"] == "failed" and recent(w.get("endedAt"))],
        "offline": [e["text"] for e in events if e["type"] == "host_offline" and recent(e["ts"])],
        "pauses": pause_facts(events, recent), "cleanup": cleanup_facts(store, run),
        "cost": sum(m.get("cost") or 0 for m in store.all("model").values()),
    }


def count(number, one, many=None):
    return f"{number} {one if number == 1 else many or one + 's'}"


def joined(parts):
    return parts[0] if len(parts) == 1 else f"{', '.join(parts[:-1])} and {parts[-1]}"


def opening(f):
    branches = [m for m in f["merges"] if not m["url"]]
    kinds = ((len(f["decisions"]), "decision", None), (len(f["merges"]) - len(branches), "pull request to merge", "pull requests to merge"),
             (len(branches), "branch to merge", "branches to merge"), (len(f["approvals"]), "approval", None))
    parts = [count(number, one, many) for number, one, many in kinds if number]
    return f"Waiting for you: {joined(parts)}." if parts else "Nothing waits for you."


def option_lines(decision):
    lines = []
    for number, option in enumerate(decision["options"], 1):
        marks = [words for words, choice in (("recommended", decision["pick"]), ("easiest to undo", decision["easiest"])) if choice == number]
        lines.append(f"  {number}. {option}" + (f" ({', '.join(marks)})" if marks else ""))
    return lines


def decision_text(decision):
    lines = [f"- {decision['id']}: {decision['question']}", *option_lines(decision),
             f"  Why option {decision['pick']} is recommended: {sentence(decision['why'])}"]
    if decision.get("gate"):
        lines.append(f"  Only you can decide this, because it {GATES[decision['gate']]}.")
    for key, name in ADVISERS.items():
        advice = (decision.get("advice") or {}).get(key)
        if advice and "error" not in advice:
            lines.append(f"  {name} would take option {advice['choice']}: {sentence(advice['why'])}")
    return lines


def live_lines(live):
    lines = [f"  Tried in the running product: {sentence(live['what'])} Result: {sentence(live['saw'])}"]
    return lines + [f"  Screenshot: {s['path']}" + ("" if s["found"] else " (not found on this Mac)") for s in live["shots"]]


def merge_text(change):
    target = change["target"] or "your own branch"
    place = change["url"] or f"branch {change['branch']}"
    pick = "wait, because " + joined(change["blockers"]) if change["blockers"] else "merge it"
    if change["needed"] is None or change["state"] == "unknown":
        pick = "look at it first, because its state could not be checked fully" if not change["blockers"] else pick
    lines = [f"- Merge {quoted(change['title'])} into {target}? {place}", *[f"  You asked: {brief_text(text)}" for text in change["asked"]]]
    if change["notes"]:
        lines.append(f"  State: {sentence('; '.join(change['notes']))}")
    lines += live_lines(change["live"]) if change["live"] else ["  Nobody has tried it in the running product yet."]
    return [*lines, f"  Recommended: {sentence(pick)}"]


def request_text(request):
    lines = [f"- {request['id']}: {brief_text(request['text'])}"]
    where = " ".join(sentence(place) for place in request["places"]) or "It is finished."
    if request["state"] == "done" and request["places"]:
        where = f"It is finished. {where}"
    lines.append(f"  Where it is: {where}")
    if request["proof"]:
        lines.append(f"  Proof: {sentence(request['proof'])}")
    for live in request["live"]:
        lines += live_lines(live)
    if request["left"]:
        lines.append(f"  What is left: {sentence('; '.join(request['left']))}")
    if request["next"]:
        lines.append(f"  Next step: {' '.join(request['next'])}")
    return lines


def decided_text(decision, over):
    others = [f"“{option}”" for option in decision["options"] if option != decision["answer"]]
    was_easiest = decision["options"][decision["easiest"] - 1] == decision["answer"]
    undo = f"say that you want {' or '.join(others)} instead"
    undo += ", as a request for a new run, because this one is over." if over else ", and the run changes it."
    if was_easiest:
        undo += " This was the option that is easiest to undo."
    return [f"- {decision['id']}: {decision['question']}", f"  Decided: {sentence(decision['answer'])}",
            f"  Why: {sentence(decision.get('reason') or 'no reason was given')}", f"  To undo it: {undo}"]


def change_text(change):
    verdict = {True: "Still needed", False: "Not needed any more", None: "Unclear"}[change["needed"]]
    where = f" ({change['url']})" if change["url"] else ""
    details = change["blockers"] + change["notes"]
    return [f"- {quoted(change['title'])}{where}: {sentence(verdict + (': ' + '; '.join(details) if details else ''))}"]


def pattern_text(pattern):
    fixed = " It is fixed." if pattern["state"] == "fixed" else ""
    return [f"- {pattern['name']}, in {pattern['where']}: {sentence(pattern['why'])} Fix: {sentence(pattern['fix'])}{fixed}"]


def trouble_lines(f):
    lines = [f"- {title} crashed and was brought back{'' if times == 1 else f' {times} times'}." for title, times in f["revived"].items()]
    lines += [f"- {quoted(w['title'])} failed for good" + (f": it {sentence(w['why'])}" if w["why"] else ".") for w in f["failed"]]
    pauses = f["pauses"]
    if pauses["count"]:
        length = f", {span(pauses['seconds'])} in total" if pauses["seconds"] else ""
        still = " It is still paused." if pauses["still"] else ""
        lines.append(f"- Claude work was paused {count(pauses['count'], 'time')} because of the usage limit{length}.{still}")
    return lines + [f"- {sentence(text)}" for text in f["offline"]]


def cleanup_lines(cleanup):
    removed = [f"- {count(cleanup['removed'], 'leftover')} of the work cleaned up."] if cleanup["removed"] else []
    return removed + [f"- Kept: {sentence(item)}" for item in cleanup["kept"]]


def section(title, groups):
    lines = [line for group in groups for line in group]
    return ["", title, *lines] if lines else []


def text(f):
    waiting = [*map(decision_text, f["decisions"]), *map(merge_text, f["merges"]),
               *[[f"- {quoted(title)} waits for you to approve a step in its window."] for title in f["approvals"]]]
    body = [
        *section("WAITING FOR YOU", waiting),
        *section("YOUR REQUESTS", map(request_text, f["requests"])),
        *section("DECIDED FOR YOU", [decided_text(d, f["over"]) for d in f["decided"]]),
        *section("BEING DECIDED WITH TWO ADVISERS", [[f"- {question}"] for question in f["advising"]]),
        *section("OPEN WORK: IS IT STILL NEEDED?", map(change_text, f["changes"])),
        *section("BAD PATTERNS FOUND IN THE CODE", map(pattern_text, f["patterns"])),
        *section("WHAT WENT WRONG", [trouble_lines(f)]),
        *section("CLEANUP", [cleanup_lines(f["cleanup"])]),
    ]
    nothing = [] if body else ["Nothing happened in this time."]
    how_it_lands = [f["landing"]] if f["landing"] else []
    return "\n".join([f"{f['project']}, since {clock(f['since'])}" + (" (the run is over)" if f["over"] else ""), opening(f), *nothing,
                      *body, "", *how_it_lands, f"Cost of the whole run so far, at API prices: ${f['cost']:,.2f}"])
