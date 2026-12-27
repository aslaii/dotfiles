#!/usr/bin/env python3
import argparse, bisect, datetime, json, math, os, re, select, shutil, signal, sqlite3, sys, tempfile, termios, time, tty

from common import (CLAUDE_HOLD, DEEPSEEK, FABLE, GATES, LIVE, MODEL_NAMES, NEON, OPUS, ORCHESTRATOR, RUNS, die, load_hosts,
                    model_label, span)
from store import Store, now_iso

SURFACE = "overdrive"
TABS = {"overview": "Overview", "models": "Models", "devices": "Devices", "log": "Log"}
TAB_ICONS = {"overview": "grid", "models": "sparkle", "devices": "laptop", "log": "list"}
STORE_KINDS = ("request", "decision", "worker", "host", "limits", "model", "owned", "gate", "verdict", "live", "pattern", "landed")
KINDS_PER_RUN = tuple(kind for kind in STORE_KINDS if kind not in ("host", "limits", "model"))
WIDE_FROM_COLS = 105
SECONDS_BETWEEN_LOOKS, SECONDS_BETWEEN_HIDDEN_LOOKS = 0.5, 10
SECONDS_BETWEEN_TEXT_REFRESHES = 15
SECONDS_BETWEEN_FULL_RESENDS = 60
WORKER_QUIET_AFTER = 15 * 60
LIMITS_OLD_AFTER = 15 * 60
DAEMON_QUIET_AFTER = 60
LOG_LENGTH = 80
UNFOLDED_EVENTS_NARROW, UNFOLDED_EVENTS_WIDE = 15, 40
UNFOLDED_HEALTH_ROWS = 8
SECONDS_PER_HISTORY_SAMPLE = 2
PROVIDERS = {"anthropic": ("Claude", "provider:anthropic"), "antigravity-cli": ("Gemini", "provider:gemini"),
             "opencode-go": ("OpenCode", "provider:opencode")}
WINDOW_NAMES = {"anthropic:5h": "5 hours", "anthropic:7d": "week", "anthropic:7d:fable": "week, Fable only",
                "rolling-5h": "5 hours", "weekly": "week", "monthly": "month", "gemini-5h": "5 hours", "gemini-week": "week"}
NAMES_WITHOUT_PROVIDER = {spec.split("/", 1)[1]: name for spec, name in MODEL_NAMES.items()}
MODEL_ICONS = {"Opus": "provider:anthropic", "Fable": "provider:anthropic", "DeepSeek": "provider:deepseek", "Neon": "provider:gemini"}
WORKING = ("starting", "running", "stopping", "reviving")
STATE_TONES = {"queued": "warning", "blocked": "warning", "idle": "muted", "held": "muted", "done": "success", "failed": "error"}
STATE_WORDS = {"queued": "waiting for a free place", "starting": "starting", "running": "working", "idle": "waiting for the orchestrator",
               "blocked": "waiting for an approval", "held": "paused for the Claude limit", "stopping": "cleaning up",
               "reviving": "coming back after a crash", "done": "finished", "failed": "failed"}
OWNED_WORDS = {"pid": ("process", "processes"), "simulator": ("simulator", "simulators"), "emulator": ("emulator", "emulators"),
               "path": ("folder", "folders"), "worktree": ("checkout", "checkouts")}
EVENT_ICONS = {"worker_started": ("play", "accent"), "worker_crashed": ("warn", "warning"), "worker_back": ("repeat", "info"),
               "worker_failed": ("x-circle", "error"), "worker_ended": ("check", "success"), "turn_ended": ("check", "muted"),
               "turn_failed": ("warn", "warning"), "approval": ("lock", "warning"), "blocked_call": ("lock", "warning"), "quiet": ("clock", "warning"),
               "message": ("message", "muted"), "gate": ("shield", "muted"), "verdict": ("scale", "muted"), "live": ("eye", "info"),
               "flag": ("bug", "warning"), "landed": ("merge", "success"), "news": ("newspaper", "info"), "abandoned": ("x", "muted"),
               "delivery_failed": ("warn", "warning"), "decision_open": ("help", "warning"), "decision_answered": ("check", "success"),
               "limit_paused": ("pause", "warning"), "limit_resumed": ("play", "success"), "host_offline": ("plug", "error"),
               "host_online": ("plug", "success"), "wake": ("sun", "info"), "kept": ("folder", "warning"), "run_ended": ("check", "success"),
               "done": ("check", "success"), "sleep": ("moon", "info"), "awake": ("sun", "info"), "up": ("play", "accent"),
               "pause": ("pause", "warning"), "go": ("play", "success"), "allow": ("lock", "info"), "deny": ("lock", "warning")}
PLAIN_EVENT_ICON = ("info", "muted")
BUSY_ENOUGH_FOR_A_CHART = 25
SHELL_CODE = re.compile(r"[$;|&=<>]")
COMMIT = re.compile(r" at [0-9a-f]{7,40}\b")
EVENTS_THAT_SAY_NOTHING_NEW = ("queued", "stop", "turn_ended")
CHECK_NAMES = ("Code", "Tests", "Review", "Live")
CHECK_ICONS = {"success": "check", "warning": "warn", "muted": "minus"}
LANDED_BADGES = {"pr open": ("PR open", "info"), "on branch": ("on branch", "neutral"), "failed": ("landing failed", "error")}
TEST_VERDICTS = {"proves the change": ("tests prove the change", "success"), "proves nothing new": ("tests prove nothing new", "warning"),
                 "no test": ("no test", "warning")}


class RunningClock:
    def __init__(self, started_ms):
        self.started_ms = started_ms

    def __eq__(self, other):
        return isinstance(other, RunningClock) and other.started_ms == self.started_ms

    def age(self):
        return int(time.time() * 1000 - self.started_ms)


def encode(body):
    return json.dumps(body, default=RunningClock.age)


def t(text, style=None):
    return {"t": text, "s": style} if style else {"t": text}


def node(id, kind, /, *children, **props):
    return {"id": id, "k": kind, "p": {k: v for k, v in props.items() if v is not None}, "c": [c for c in children if c]}


def text(id, *spans, **props):
    return node(id, "text", spans=list(spans), **props)


def nodes_by_id(root):
    found, todo = {}, [root]
    while todo:
        item = todo.pop()
        found[item["id"]] = item
        todo += item["c"]
    return found


def positions_of_longest_increasing_run(numbers):
    tails, ends, previous = [], [], {}
    for i, number in enumerate(numbers):
        at = bisect.bisect_left(tails, number)
        previous[i] = ends[at - 1] if at else None
        tails[at:at + 1], ends[at:at + 1] = [number], [i]
    positions, i = set(), ends[-1] if ends else None
    while i is not None:
        positions.add(i)
        i = previous[i]
    return positions


def changed_props(old, new):
    changed = {key: value for key, value in new.items() if key not in old or old[key] != value}
    changed.update({key: None for key in old if key not in new})
    return changed


def diff(old, new):
    old_nodes, new_nodes = nodes_by_id(old), nodes_by_id(new)
    delete_first, delete_last, kept, added, ops = [], [], set(), set(), []

    def sort_out_old(item, parent_is_deleted):
        twin = new_nodes.get(item["id"])
        if twin and twin["k"] != item["k"]:
            delete_first.append(["del", item["id"]])
            return
        if twin:
            kept.add(item["id"])
        elif not parent_is_deleted:
            delete_last.append(["del", item["id"]])
        for child in item["c"]:
            sort_out_old(child, not twin)

    def without_kept_nodes(item):
        added.add(item["id"])
        return {**item, "c": [without_kept_nodes(child) for child in item["c"] if child["id"] not in kept]}

    def children_that_stay_put(item):
        if item["id"] not in kept:
            return set()
        old_place = {child["id"]: i for i, child in enumerate(old_nodes[item["id"]]["c"])}
        staying = [child["id"] for child in item["c"] if child["id"] in kept and child["id"] in old_place]
        return {staying[i] for i in positions_of_longest_increasing_run([old_place[id] for id in staying])}

    def update(item):
        id = item["id"]
        if id in kept:
            props = changed_props(old_nodes[id]["p"], item["p"])
            if props:
                ops.append(["set", id, props])
        in_place, already_placed_sibling = children_that_stay_put(item), None
        for child in reversed(item["c"]):
            if child["id"] in kept:
                if child["id"] not in in_place:
                    ops.append(["move", child["id"], id, already_placed_sibling])
            elif child["id"] not in added:
                ops.append(["add", child["id"], id, already_placed_sibling, without_kept_nodes(child)])
            already_placed_sibling = child["id"]
        for child in item["c"]:
            update(child)

    sort_out_old(old, False)
    update(new)
    return delete_first + ops + delete_last


def snapshot(store):
    data = {kind: store.all(kind) for kind in STORE_KINDS}
    data["run"] = store.get("run", "run") or {}
    data["events"] = store.events(limit=LOG_LENGTH)
    return data


class Source:
    def __init__(self, path):
        self.path, self.data, self.missing = path, None, True
        self.store = self.file = self.version = None

    def close(self):
        if self.store:
            self.store.db.close()
        self.store = self.file = self.version = None

    def open(self, file):
        self.close()
        self.store = Store(self.path)
        self.store.db.execute("pragma query_only=on")
        self.file = file

    def found_news(self):
        was_missing = self.missing
        try:
            info = os.stat(self.path)
        except OSError:
            self.missing = True
            self.close()
            return not was_missing
        self.missing = False
        try:
            if self.file != (info.st_dev, info.st_ino):
                self.open((info.st_dev, info.st_ino))
            version = self.store.version()
            if version == self.version:
                return was_missing
            self.data, self.version = snapshot(self.store), version
            return True
        except sqlite3.Error:
            self.close()
            return False


def merge(snapshots):
    """Joins the runs into one: their items keep apart by run, while hosts, limits and models are shared."""
    data = {"runs": {}, "events": [], **{kind: {} for kind in STORE_KINDS}}
    for name, one in snapshots.items():
        if not one["run"]:
            continue
        reports = [to_ms(host["at"]) for host in one["host"].values() if host.get("at")]
        data["runs"][name] = {**one["run"], "heardAt": max(reports, default=None)}
        for kind in KINDS_PER_RUN:
            for id, doc in one[kind].items():
                data[kind][f"{name}/{id}"] = {**doc, "run": name, "key": f"{name}/{id}"}
        for kind in ("host", "limits"):
            for id, doc in one[kind].items():
                if to_ms(doc.get("at") or 0) >= to_ms(data[kind].get(id, {}).get("at") or 0):
                    data[kind][id] = doc
        for id, doc in one["model"].items():
            total = data["model"].setdefault(id, {})
            for field, value in doc.items():
                total[field] = total.get(field, 0) + value if isinstance(value, (int, float)) else value
        data["events"] += [{**event, "run": name} for event in one["events"]]
    data["events"] = sorted(data["events"], key=lambda event: to_ms(event["ts"]))[-LOG_LENGTH:]
    return data


class Runs:
    """Every run that is active, and those that ended while the board was open. Or only the run asked for."""

    def __init__(self, folder=RUNS, only=None):
        self.folder, self.only, self.sources, self.ended_before, self.data = folder, only, {}, set(), merge({})

    def close(self):
        for source in self.sources.values():
            source.close()

    def names(self):
        if self.only:
            return [self.only]
        return sorted(os.listdir(self.folder)) if os.path.isdir(self.folder) else []

    def find_new_runs(self):
        found = False
        for name in self.names():
            if name in self.sources or name in self.ended_before:
                continue
            source = Source(os.path.join(self.folder, name, "state.db"))
            source.found_news()
            run = source.data["run"] if source.data else {}
            if run and (self.only or run.get("state") != "done"):
                self.sources[name], found = source, True
                continue
            source.close()
            if run:
                self.ended_before.add(name)
        return found

    def found_news(self):
        changed = [source.found_news() for source in self.sources.values()]
        if not self.find_new_runs() and not any(changed):
            return False
        self.data = merge({name: source.data for name, source in self.sources.items()})
        for name, source in self.sources.items():
            if name in self.data["runs"]:
                self.data["runs"][name]["missing"] = source.missing
        return True


def to_ms(when):
    if not isinstance(when, str):
        return when
    return datetime.datetime.fromisoformat(when.replace("Z", "+00:00")).timestamp() * 1000


def clock(when):
    return datetime.datetime.fromtimestamp(to_ms(when) / 1000).strftime("%H:%M")


def count(number, one, many=None):
    return f"{number:,} {one if number == 1 else many or one + 's'}"


def dollars(value):
    if not value:
        return "free"
    return f"${value:,.2f}" if value >= 0.01 else "<$0.01"


def sentence(words):
    words = (words or "").strip()
    return words if not words or words[-1] in ".!?" else words + "."


def capital(words):
    return words[:1].upper() + words[1:]


def title_of(worker):
    return worker.get("title") or worker.get("name") or "worker"


def provider_look(provider):
    return PROVIDERS.get(provider, (provider, f"provider:{provider}"))


def model_icon(spec):
    return MODEL_ICONS.get(MODEL_NAMES.get((spec or "").partition(":")[0]), "sparkle")


class View:
    def __init__(self, data, hosts, tab="overview", cols=140, now=None):
        self.data, self.tab, self.wide = data, tab, cols >= WIDE_FROM_COLS
        self.now = time.time() if now is None else now
        self.runs, self.workers = data["runs"], data["worker"]
        self.hosts = {key: {"name": config["name"], **data["host"].get(key, {})} for key, config in hosts.items()}
        self.finished = all(self.is_over(name) for name in self.runs)

    def is_over(self, name):
        return self.runs[name].get("state") == "done"

    def of_run(self, kind, name):
        return [doc for doc in self.data[kind].values() if doc["run"] == name]

    def project(self, name):
        return self.runs[name].get("project") or "Overdrive"

    def seconds_since(self, when):
        return max(0, self.now - to_ms(when) / 1000)

    def ago(self, when):
        seconds = self.seconds_since(when)
        return f"{span(seconds)} ago" if seconds >= 60 else "just now"

    def tree(self):
        if not self.runs:
            return node("main", "col", text("title", t("Overdrive", "title")),
                        node("nothing", "empty", icon="rocket", title="No run here yet", text="The board fills in as soon as the run starts."),
                        gap="lg")
        tabs = node("tabs", "tabs", active=self.tab, items=[{"id": id, "label": f"\u00a0{label}", "icon": TAB_ICONS[id], "title": f"Press {i}"}
                                                          for i, (id, label) in enumerate(TABS.items(), 1)])
        body = {"overview": self.overview, "models": self.models, "devices": self.devices, "log": self.log}[self.tab]()
        if self.tab == "overview":
            body = [self.summary(), *body]
        return node("main", "col", self.head(), self.notice(), tabs, *body, gap="lg")

    def head(self):
        working = sum(w.get("state") in WORKING for w in self.workers.values())
        label = t(f"{working} working", "muted")
        activity = node("busy", "spinner", style="dots", label=[label]) if working else text("still", label, wrap="none")
        return node("head", "row", text("title", t("Overdrive", "title"), truncate="end", grow=1, basis=0),
                    None if self.finished else activity, gap="md")

    def badges(self, name):
        run, id = self.runs[name], f"run:{name}"
        if self.is_over(name):
            return [node(f"{id}.mode", "badge", text="Finished", tone="success")]
        sleeping, wake = run.get("mode") == "sleep", run.get("wakeAt")
        extra = {"paused": "Paused", "stopping": "Cleaning up"}.get(run.get("state"))
        mode = node(f"{id}.mode", "badge", text="Sleep mode", tone="pending", title=f"until {clock(wake)}" if wake else None) if sleeping else None
        return [node(f"{id}.state", "badge", text=extra, tone="warning") if extra else None, mode]

    def notice(self):
        problems = list(filter(None, map(self.out_of_date, self.runs)))
        lines = [text(f"notice.{i}", t(words)) for i, words in enumerate(problems)]
        return node("notice", "card", *lines, tone="warning") if lines else None

    def out_of_date(self, name):
        run = self.runs[name]
        if run.get("missing"):
            return f"The data of {self.project(name)} is gone. The board shows the last state it saw."
        if self.is_over(name) or not run["heardAt"] or self.seconds_since(run["heardAt"]) < DAEMON_QUIET_AFTER:
            return None
        quiet = span(self.seconds_since(run["heardAt"]))
        return f"No news from {self.project(name)} for {quiet}, so it may be out of date. Any overdrive command starts the updates again."

    def summary(self):
        requests = [r for r in self.data["request"].values() if r.get("state") != "dropped"]
        done, waiting = sum(r.get("state") == "done" for r in requests), len(self.decisions("open"))
        stuck = sum(bool(self.trouble(w)) for w in self.workers.values())
        facts = [self.fact("done", "list-checks", f"{done} of {len(requests)} done" if requests else "no tasks yet")]
        if waiting:
            facts.append(self.fact("waiting", "question", f"{count(waiting, 'decision')} for you", "warning"))
        if stuck:
            facts.append(self.fact("stuck", "warn", f"{stuck} stuck", "warning"))
        if not waiting and not stuck and not self.finished:
            facts.append(self.fact("calm", "check", "nothing needs you", "success"))
        return node("summary", "col", node("facts", "row", *facts, gap="lg", wrap=True),
                    node("limits.left", "row", *self.tightest_limits(), gap="lg", wrap=True), gap="sm")

    def fact(self, id, icon, words, tone=None, title=None):
        return node(f"fact.{id}", "row", node(f"fact.{id}.i", "icon", name=icon, tone=tone or "muted", basis="content"),
                    text(f"fact.{id}.t", t(words, tone), wrap="none", basis="content"), gap="sm", align="center", basis="content", title=title)

    def tightest_limits(self):
        facts = []
        for provider, items in self.limits_by_provider().items():
            name, icon = provider_look(provider)
            tone = self.how_it_is_going(items)[1]
            words = f"{max(0, 1 - max(item['used'] for item in items)):.0%} left"
            facts.append(self.fact(provider, icon, words, None if tone == "success" else tone, title=name))
        return facts

    def limits(self):
        return (self.data["limits"].get("all") or {}).get("items") or []

    def resets(self, limit):
        if not limit.get("resetsAt"):
            return "no reset time"
        seconds = limit["resetsAt"] / 1000 - self.now
        return f"resets in {span(seconds)}" if seconds >= 60 else "resets now"

    def overview(self):
        asked = [self.decision(d) for d in self.decisions("open")] + [self.advised(d) for d in self.decisions("advising")]
        runs = [self.run_section(name) for name in sorted(self.runs, key=self.is_over)]
        if self.finished:
            return runs
        machines = node("machines", "col", text("machines.head", t("Machines", "title")), *map(self.machine_line, self.hosts), gap="md")
        if not self.wide:
            return [*asked, *runs, machines]
        main = node("work", "col", *asked, *runs, grow=1, basis=0, gap="lg")
        side = node("side", "col", machines, basis="content", min={"w": "40ch"}, max={"w": "40ch"})
        return [node("wide", "row", main, side, gap="lg", align="start")]

    def run_section(self, name):
        id, tasks = f"run:{name}", [r for r in self.of_run("request", name) if r.get("state") != "dropped"]
        done = [r for r in tasks if r.get("state") == "done"]
        head = node(f"{id}.head", "row", text(f"{id}.title", t(self.project(name), "title"), truncate="end", grow=1, basis=0),
                    text(f"{id}.count", t(f"{len(done)} of {len(tasks)} done" if tasks else "no tasks yet", "muted"), wrap="none", basis="content"),
                    *self.badges(name), gap="sm", align="center")
        if self.is_over(name):
            return node(id, "col", head, self.result(name), self.done_tasks(name, done), gap="md")
        unfinished = [r for r in tasks if r.get("state") != "done"]
        now = [r for r in unfinished if self.workers_for(r, LIVE)]
        left = [r for r in unfinished if r not in now]
        shown = {r["key"] for r in now}
        extra = [w for w in self.of_run("worker", name) if w.get("state") in LIVE and w.get("role") != ORCHESTRATOR
                 and not shown.intersection(self.task_keys(w))]
        why = (self.runs[name].get("landing") or {}).get("why")
        return node(id, "col", head, self.orchestrator_line(name),
                    self.group(f"{id}.now", "Being worked on", [*self.tasks_in_work(now), *map(self.extra_work, extra)], "Nothing right now."),
                    self.group(f"{id}.left", "What's left", [self.task_left(r) for r in left],
                               "Nothing else is waiting." if now else "Nothing is waiting."),
                    self.done_tasks(name, done),
                    self.item(f"{id}.landing", ("merge", "muted"), [t(why, "muted")]) if why else None, gap="md")

    def group(self, id, title, rows, when_empty):
        how_many = [t(f"  {len(rows)}", "muted")] if rows else []
        return node(id, "col", text(f"{id}.h", t(title, "strong"), *how_many), *(rows or [text(f"{id}.none", t(when_empty, "muted"))]), gap="md")

    def task_keys(self, w):
        return [f"{w['run']}/{id}" for id in w.get("requests") or []]

    def workers_for(self, task, states):
        return [w for w in self.of_run("worker", task["run"]) if task["key"] in self.task_keys(w) and w.get("state") in states]

    def task_title(self, task):
        """The title of the one worker that writes the task, because the owner's words can be very long."""
        authors = [w for w in self.of_run("worker", task["run"]) if task["key"] in self.task_keys(w) and w.get("role", "worker") == "worker"]
        return title_of(authors[0]) if len(authors) == 1 else (task.get("text") or "").strip().partition("\n")[0]

    def tasks_in_work(self, tasks):
        """Tasks that the same workers do right now share one entry."""
        by_team = {}
        for task in tasks:
            team = self.workers_for(task, (*LIVE, "queued"))
            busy = [w for w in team if w.get("state") != "idle"] or team
            by_team.setdefault(tuple(w["key"] for w in busy), []).append(task)
        return [self.entry(f"task:{shared[0]['key']}", list(map(self.task_title, shared)), [self.workers[key] for key in team])
                for team, shared in by_team.items()]

    def extra_work(self, w):
        return self.entry(f"extra:{w['key']}", [title_of(w)], [w])

    def entry(self, id, titles, team):
        names = [text(f"{id}.n{i}", t(title), truncate="end") for i, title in enumerate(titles)]
        return node(id, "col", *names, *[self.worker_line(id, w, titles) for w in team], gap="xs")

    def worker_line(self, parent, w, titles):
        id = f"{parent}.{w['name']}"
        words, tone = self.part_in_task(w, titles)
        first = node(f"{id}.1", "row", text(f"{id}.d", t(words, tone), truncate="end", grow=1, basis=0), self.worked_for(id, w),
                     gap="sm", align="center")
        lines = node(f"{id}.c", "col", first, text(f"{id}.m", *self.place_and_model(w), truncate="end"), grow=1, basis=0)
        dot = "accent" if w.get("state") in WORKING else STATE_TONES.get(w.get("state"), "muted")
        return node(id, "row", node(f"{id}.i", "avatar", icon=model_icon(w.get("model")), status="warning" if self.trouble(w) else dot,
                                    title=capital(self.state_words(w))), lines, gap="md", align="start")

    def part_in_task(self, w, titles):
        words, tone = self.doing(w)
        if title_of(w) in titles:
            return words, tone
        part = title_of(w)
        if w.get("role") == "lander":
            opens_pull_request = (self.runs[w["run"]].get("landing") or {}).get("mode") == "pr"
            part = "Opening the pull request" if opens_pull_request else "Merging the finished work"
        return (part, None) if w.get("state") == "running" and not self.trouble(w) else (f"{part}: {words[:1].lower()}{words[1:]}", tone)

    def task_left(self, task):
        id = f"task:{task['key']}"
        why, tone = self.why_not_started(task)
        return self.item(id, ("clock", "muted"), [t(self.task_title(task))], [t(why, tone)], truncate="end")

    def why_not_started(self, task):
        for w in reversed(self.workers_for(task, ("queued", "failed"))):
            return self.doing(w)
        return ("Not started yet" if task.get("state") == "open" else "Waiting for the orchestrator"), "muted"

    def orchestrator_line(self, name):
        w = self.workers.get(f"{name}/{ORCHESTRATOR}")
        if not w:
            return None
        id = f"run:{name}.lead"
        words, tone = self.doing(w)
        if w.get("state") == "idle" and not self.memory(w):
            return None
        return text(id, t("Orchestrator: ", "muted"), t(words, tone or "muted"), *self.memory(w), truncate="end")

    def done_tasks(self, name, tasks):
        if not tasks:
            return None
        id = f"run:{name}.done"
        newest_first = sorted(tasks, key=lambda r: to_ms(r.get("doneAt") or 0), reverse=True)
        return node(id, "section", *map(self.done_task, newest_first), head=[t(f"{len(tasks)} finished", "muted")], collapsible=True, collapsed=True)

    def done_task(self, task):
        id = f"task:{task['key']}"
        landed = [self.data["landed"][w["key"]] for w in self.workers_for(task, ("done",)) if w["key"] in self.data["landed"]]
        badge = node(f"{id}.b", "badge", **self.landed_badge(landed[-1]), basis="content") if landed else None
        return node(id, "row", node(f"{id}.i", "icon", name="check", tone="success", basis="content"),
                    text(f"{id}.n", t(self.task_title(task)), truncate="end", grow=1, basis=0), badge, gap="sm", align="center",
                    href=landed[-1].get("pr") if landed else None)

    def decisions(self, state):
        return [d for d in self.data["decision"].values() if d.get("state") == state]

    def decision(self, d):
        id, options, pick = f"ask{d['key']}", d.get("options") or [], d.get("pick") or 0
        lines = [text(f"{id}.q", t(d.get("question", ""), "strong"))]
        recommended = [t("Recommended: ", "success"), t(sentence(options[pick - 1]) + " ")] if 0 < pick <= len(options) else []
        backing = " ".join(filter(None, [capital(sentence(d.get("why"))), self.advice(d)]))
        if recommended or backing:
            lines.append(text(f"{id}.pick", *recommended, t(backing, "muted")))
        others = [option for i, option in enumerate(options, 1) if i != pick]
        if others:
            lines.append(text(f"{id}.or", t("Or: ", "muted"), t(sentence(" / ".join(others)))))
        if d.get("gate"):
            lines.append(text(f"{id}.gate", t(f"Only you can decide this: it {GATES.get(d['gate'], 'needs you')}.", "warning")))
        return node(id, "card", *lines, tone="warning", icon="question", head=f"{self.project(d['run'])}: decision {d['id'][1:]} for you",
                    meta=f"asked {self.ago(d['at'])}" if d.get("at") else None)

    def advised(self, d):
        id = f"ask{d['key']}"
        return node(id, "card", text(f"{id}.q", t(d.get("question", ""))), icon="clock", head=f"{self.project(d['run'])}: decision {d['id'][1:]}",
                    meta="Fable and Neon are looking at it")

    def advice(self, d):
        options, said = d.get("options") or [], {}
        for key, name in (("fable", "Fable"), ("neon", "Neon")):
            choice = ((d.get("advice") or {}).get(key) or {}).get("choice") or 0
            if 0 < choice <= len(options):
                said[name] = choice
        if len(said) == 2 and said["Fable"] == said["Neon"]:
            if said["Neon"] == d.get("pick"):
                return "Fable and Neon agree."
            return f"Fable and Neon both say: {sentence(options[said['Neon'] - 1])}"
        return " ".join(f"{name} says: {sentence(options[choice - 1])}" for name, choice in said.items())

    def result(self, name):
        run, requests, id = self.runs[name], self.of_run("request", name), f"run:{name}.result"
        done = sum(r.get("state") == "done" for r in requests)
        unfinished = [r for r in requests if r.get("state") in ("open", "working")]
        leftovers = run.get("leftovers") or []
        still_there = sum(o.get("state") == "open" for o in self.of_run("owned", name))
        rest = f", {len(unfinished)} not finished." if unfinished else ". Nothing is left open."
        lines = [text(f"{id}.done", t(count(done, "task") + " done", "strong"), t(rest))]
        lines += [text(f"{id}.{r['id']}", t("Not finished: ", "warning"), t(r.get("text", ""))) for r in unfinished]
        lines += [text(f"{id}.left{i}", t("Left behind: ", "warning"), t(left)) for i, left in enumerate(leftovers)]
        if still_there and not leftovers:
            lines.append(text(f"{id}.open", t("Left behind: ", "warning"), t(f"{count(still_there, 'item')} this run made")))
        if not leftovers and not still_there:
            lines.append(text(f"{id}.clean", t("Everything the run made has been removed.", "muted")))
        when = None
        if run.get("endedAt"):
            when = f"at {clock(run['endedAt'])}"
            if run.get("startedAt"):
                when += f" after {span((to_ms(run['endedAt']) - to_ms(run['startedAt'])) / 1000)}"
        return node(id, "card", *lines, tone="warning" if unfinished or leftovers or still_there else "success", icon="check",
                    head="The run is finished", meta=when)

    def trouble(self, w):
        if w.get("state") == "blocked":
            return STATE_WORDS["blocked"]
        seen = w.get("lastActivity")
        if w.get("state") == "running" and seen and self.seconds_since(seen) >= WORKER_QUIET_AFTER:
            return f"quiet for {span(self.seconds_since(seen))}"
        return None

    def state_words(self, w):
        state = w.get("state")
        if state == "held" and self.runs[w["run"]].get("state") == "paused":
            return "paused by you"
        if state == "idle" and w.get("role") == ORCHESTRATOR:
            return "waiting for news"
        if state == "queued" and w.get("waitReason"):
            return w["waitReason"]
        if state == "failed" and w.get("note"):
            return f"failed: {w['note']}"
        return STATE_WORDS.get(state, "")

    def host_name(self, key):
        return self.hosts.get(key, {}).get("name", key)

    def doing(self, w):
        state, trouble, tool = w.get("state"), self.trouble(w), w.get("tool") or {}
        if trouble:
            return capital(trouble), "warning"
        if state == "done":
            return (w.get("reportHead") or "").replace("`", ""), None
        if state == "running" and tool.get("intent") and not SHELL_CODE.search(tool["intent"]):
            is_path = tool["intent"].startswith(("/", "~/"))
            return f"{capital(tool.get('name') or 'open')} {os.path.basename(tool['intent'])}" if is_path else tool["intent"], None
        return capital(self.state_words(w)), {"failed": "error", "queued": "warning"}.get(state)

    def place_and_model(self, w):
        facts = [self.host_name(w["host"]) if w.get("host") else None, model_label(w["model"]) if w.get("model") else None]
        return [t(" · ".join(filter(None, facts)), "muted"), *self.memory(w)]

    def memory(self, w):
        context = w.get("context") or {}
        share = (context.get("used") or 0) / context["limit"] if context.get("limit") else 0
        return [t(f" · memory {share:.0%} full", "warning")] if share >= 0.75 else []

    def worked_for(self, id, w):
        start = w.get("queuedAt") if w.get("state") == "queued" else w.get("startedAt")
        if not start:
            return None
        if w.get("state") in WORKING or w.get("state") == "queued":
            return node(f"{id}.t", "elapsed", age=RunningClock(to_ms(start)), tone="muted", basis="content")
        end = w.get("endedAt") or w.get("lastActivity") or start
        return text(f"{id}.t", t(span(max(0, to_ms(end) - to_ms(start)) / 1000), "muted mono"), wrap="none", basis="content")

    def landed_badge(self, landed):
        if landed.get("state") == "merged":
            words = "on TestFlight" if landed.get("testflight") else f"merged to {landed.get('target') or 'the main branch'}"
            return {"text": words, "tone": "success"}
        words, tone = LANDED_BADGES.get(landed.get("state"), (landed.get("state") or "not landed", "neutral"))
        return {"text": words, "tone": tone}

    def workers_on(self, key):
        return [w for w in self.workers.values() if w.get("host") == key and w.get("state") in LIVE and w.get("role") != ORCHESTRATOR]

    def machine_line(self, key):
        host, id = self.hosts[key], f"on:{key}"
        here = len(self.workers_on(key))
        workers, tone = count(here, "worker") if here else "free", "muted"
        if not host.get("online"):
            workers, tone = (f"offline for {span(self.seconds_since(host['at']))}", "error") if host.get("at") else ("not connected yet", "muted")
        full = [f"{label} {host[field]:.0%}" for field, label in (("cpu", "CPU"), ("ram", "RAM"), ("disk", "Disk"))
                if host.get("online") and (host.get(field) or 0) >= 0.75]
        return node(id, "row", node(f"{id}.i", "icon", name=self.machine_icon(key), tone="error" if tone == "error" else "muted", basis="content"),
                    text(f"{id}.n", t(host["name"]), truncate="end", grow=1, basis=0),
                    text(f"{id}.f", t(", ".join(full), "warning"), wrap="none", basis="content") if full else None,
                    text(f"{id}.w", t(workers, tone), wrap="none", basis="content"), gap="sm", align="center")

    def machine_icon(self, key):
        return "monitor" if key == "air" else "laptop"

    def machine(self, key):
        host, here = self.hosts[key], self.workers_on(key)
        frame = {"head": [t(host["name"], "strong")], "icon": self.machine_icon(key), "grow": 1, "basis": 0, "min": {"w": "34ch"}}
        if not host.get("online"):
            return self.offline_machine(key, host, here, frame)
        details = {"cpu": count(host["cores"], "core") if host.get("cores") else "", "ram": f"{host['ramGB']:.0f} GB" if host.get("ramGB") else "",
                   "disk": f"{host['freeGB']:.0f} GB free" if host.get("freeGB") is not None else ""}
        bars = [self.bar(f"{key}.{field}", icon, label, host.get(field), details[field])
                for field, icon, label in (("cpu", "cpu", "CPU"), ("ram", "layers", "RAM"), ("disk", "database", "Disk"))]
        return node(key, "card", *bars, self.cpu_chart(key, host), *[self.machine_worker(key, w) for w in here],
                    meta=count(len(here), "worker") if here else "free", **frame)

    def offline_machine(self, key, host, here, frame):
        seen = host.get("at")
        lines = [text(f"{key}.off", t(f"Last seen at {clock(seen)}. Overdrive keeps trying to reach it.", "muted"))] if seen else []
        if here:
            lines.append(text(f"{key}.on", t(f"{count(len(here), 'worker')} there: {', '.join(map(title_of, here))}")))
        return node(key, "card", *lines, tone="error" if seen else None,
                    meta=f"offline for {span(self.seconds_since(seen))}" if seen else "not connected yet", **frame)

    def bar(self, id, icon, label, value, detail):
        known = value is not None
        return node(id, "row", node(f"{id}.i", "icon", name=icon, tone="muted", basis="content"), text(f"{id}.l", t(label), min={"w": "5ch"}),
                    node(f"{id}.m", "meter", value=round(value, 2) if known else None, size="md", thresholds={"warn": 0.75, "bad": 0.9},
                         label=f"{value:.0%}" if known else "–", grow=1),
                    text(f"{id}.d", t(detail, "muted"), wrap="none", min={"w": "11ch"}), gap="sm", align="center")

    def cpu_chart(self, key, host):
        history = [round(100 * (sample or 0)) for sample in host.get("history") or []]
        if len(history) < 2 or max(history) < BUSY_ENOUGH_FOR_A_CHART:
            return None
        oldest = span(len(history) * SECONDS_PER_HISTORY_SAMPLE)
        return node(f"{key}.chart", "chart", kind="line", size="sm", series=history, min=0, max=100, unit="%", last=False,
                    labels=[f"CPU {oldest} ago", *[""] * (len(history) - 2), "now"], aria=f"CPU over the last {oldest}")

    def machine_worker(self, key, w):
        id, trouble = f"{key}.w:{w['key']}", self.trouble(w)
        return node(id, "row", node(f"{id}.i", "icon", name=model_icon(w.get("model")), basis="content"),
                    text(f"{id}.n", t(title_of(w)), truncate="end", grow=1, basis=0),
                    text(f"{id}.s", t(trouble or self.state_words(w), "warning" if trouble else "muted"), wrap="none", basis="content"),
                    gap="sm", align="center")

    def devices(self):
        cards = [self.machine(key) for key in self.hosts]
        return [node("machines", "row" if self.wide else "col", *cards, gap="md", align="start" if self.wide else None), self.cleanup()]

    def cleanup(self):
        owned = list(self.data["owned"].values())
        kinds = [o.get("kind") for o in owned if o.get("state") == "open"]
        removed = sum(o.get("state") == "removed" for o in owned)
        parts = [count(kinds.count(kind), *OWNED_WORDS.get(kind, ("other thing",))) for kind in dict.fromkeys(kinds)]
        if not owned:
            return None
        words = f"{', '.join(parts)} in use, removed when their task ends" if kinds else "nothing left to remove"
        done = f" · {removed} removed" if removed else ""
        kept = [text(f"kept{o['key']}", t("Kept: ", "warning"), t(o.get("note") or str(o.get("ref")), "muted"))
                for o in owned if o.get("state") == "kept"]
        return node("cleanup", "col", self.item("cleanup.now", ("trash", "muted"), [t("Cleanup", "strong")], [t(capital(words) + done, "muted")]), *kept, gap="xs")

    def models(self):
        read_at = (self.data["limits"].get("all") or {}).get("at")
        note = t("  shared by all machines", "muted")
        if read_at and self.seconds_since(read_at) >= LIMITS_OLD_AFTER:
            note = t(f"  last read {self.ago(read_at)}", "warning")
        limits = self.provider_cards() or [text("limits.none", t("No reading yet.", "muted"))]
        layout = {"gap": "lg", "wrap": True, "align": "start"} if self.wide else {"gap": "lg"}
        return [text("limits.head", t("Limits", "title"), note), node("limits", "row" if self.wide else "col", *limits, **layout),
                text("models.head", t("Models", "title"), t("  active runs, all machines, at API prices", "muted")), self.model_list()]

    def provider_cards(self):
        return [self.provider_card(provider, items) for provider, items in self.limits_by_provider().items()]

    def limits_by_provider(self):
        by_provider = {provider: [] for provider in PROVIDERS}
        for item in self.limits():
            if item.get("used") is not None:
                by_provider.setdefault(item["provider"], []).append(item)
        return {provider: items for provider, items in by_provider.items() if items}

    def provider_card(self, provider, items):
        id = f"p:{provider}"
        name, icon = provider_look(provider)
        size = {"grow": 1, "basis": 0.3, "min": {"w": "34ch"}} if self.wide else {}
        words, tone = self.how_it_is_going(items)
        shortest_first = sorted(items, key=lambda item: item.get("spanMs") or math.inf)
        return node(id, "card", node(f"{id}.state", "badge", text=words, tone=tone),
                    node(f"{id}.windows", "col", *map(self.limit, shortest_first), gap="md"),
                    icon=icon, head=[t(name, "strong")], end=f"{id}.state", **size)

    def how_it_is_going(self, items):
        fullest = max(item["used"] for item in items)
        if fullest >= CLAUDE_HOLD:
            return "Nearly used up", "error"
        if fullest >= 0.75:
            return "Running low", "warning"
        if max(self.projected_use(item) or 0 for item in items) >= CLAUDE_HOLD:
            return "Going fast", "warning"
        return "Plenty left", "success"

    def limit(self, item):
        id, used, claude = f"l:{item['provider']}:{item['id']}", item["used"], item["provider"] == "anthropic"
        name = capital(WINDOW_NAMES.get(item["id"], item.get("label") or item["id"]))
        marks = [{"at": CLAUDE_HOLD, "tone": "warning", "title": "Claude workers pause here"}] if claude else None
        return node(id, "col",
                    node(f"{id}.h", "row", text(f"{id}.n", t(name)), text(f"{id}.l", t(f"{max(0, 1 - used):.0%} left", "strong")), justify="between"),
                    node(f"{id}.m", "meter", value=used, size="md", thresholds={"warn": 0.75, "bad": CLAUDE_HOLD}, marks=marks),
                    node(f"{id}.s", "row", text(f"{id}.r", t(self.resets(item), "muted")), self.pace(item, claude), justify="between"), gap="xs")

    def projected_use(self, item):
        whole, resets = item.get("spanMs"), item.get("resetsAt")
        if not whole or not resets:
            return None
        passed = 1 - (resets - self.now * 1000) / whole
        enough_to_judge = 0.1 < passed <= 1
        return item["used"] / passed if enough_to_judge else None

    def pace(self, item, claude):
        id, used, projected = f"l:{item['provider']}:{item['id']}.p", item["used"], self.projected_use(item)
        if claude and used >= CLAUDE_HOLD:
            return text(id, t("workers paused until then", "warning"))
        if projected is None:
            return None
        if claude and projected >= CLAUDE_HOLD:
            seconds_to_pause = item["spanMs"] / 1000 * (CLAUDE_HOLD - used) / projected
            return text(id, t(f"on pace to pause in {span(seconds_to_pause)}", "warning"))
        return text(id, t(f"on pace to use {min(projected, 9.99):.0%}", "warning" if projected >= CLAUDE_HOLD else "muted"))

    def model_list(self):
        models = sorted(self.data["model"].values(), key=lambda m: -(m.get("cost") or 0))
        if not models:
            return node("models.none", "empty", variant="inline", icon="chart", text="No model has answered yet.")
        spent = sum(m.get("cost") or 0 for m in models)
        facts = [self.model_facts(m, spent) for m in models]
        return self.model_table(facts) if self.wide else node("models.list", "col", *map(self.model_block, facts), gap="lg")

    def model_facts(self, m, spent):
        read = (m.get("input") or 0) + (m.get("cached") or 0)
        speed = f"{1000 * (m.get('genTokens') or 0) / m['genMs']:.0f} tok/s" if m.get("genMs") else "–"
        first = f"{(m.get('ttftMs') or 0) / m['ttftN'] / 1000:.1f}s" if m.get("ttftN") else "–"
        name = NAMES_WITHOUT_PROVIDER.get(m.get("model"), m.get("model") or "unknown")
        return {"name": name, "icon": MODEL_ICONS.get(name, "sparkle"), "speed": speed, "value": dollars(m.get("cost")),
                "requests": f"{m.get('requests') or 0:,}", "share": round((m.get("cost") or 0) / spent, 3) if spent else 0, "first": first,
                "cached": f"{(m.get('cached') or 0) / read:.0%}" if read else "–", "errors": f"{m.get('errors') or 0:,}"}

    def model_table(self, facts):
        columns = [("name", "Model", 9), ("speed", "Speed", 8), ("value", "Value", 7), ("requests", "Requests", 6), ("share", "Share", 2),
                   ("first", "First reply", 4), ("cached", "Cached", 3), ("errors", "Errors", 5)]
        cols = []
        for id, head, priority in columns:
            layout = {} if id in ("name", "share") else {"align": "end", "mono": True}
            cols.append({"id": id, "head": head, "priority": priority, "grow": 1, **layout})
        rows = []
        for f in facts:
            drawn = {"name": {"text": [t(f["name"], "strong")], "icon": f["icon"]},
                     "share": {"meter": {"value": f["share"], "title": f"{f['share']:.0%} of the value"}},
                     "errors": [t(f["errors"], "muted" if f["errors"] == "0" else "error")]}
            shown = {id: f[id] for id, _, _ in columns}
            rows.append({"id": f["name"], "cells": {**shown, **drawn}})
        return node("models.table", "table", cols=cols, rows=rows)

    def model_block(self, f):
        id = f"m:{f['name']}"
        known = [f"{f['requests']} requests", f["speed"], f"first reply {f['first']}", f"{f['cached']} cached"]
        facts = [t(" · ".join(fact for fact in known if "–" not in fact), "muted")]
        if f["errors"] != "0":
            facts.append(t(f" · {f['errors']} {'error' if f['errors'] == '1' else 'errors'}", "error"))
        numbers = node(f"{id}.c", "col",
                       node(f"{id}.h", "row", text(f"{id}.n", t(f["name"], "strong")), text(f"{id}.v", t(f["value"], "mono")), justify="between"),
                       node(f"{id}.m", "meter", value=f["share"], size="md", title=f"{f['share']:.0%} of the value"), text(f"{id}.f", *facts),
                       gap="xs", grow=1, basis=0)
        return node(id, "row", node(f"{id}.i", "avatar", icon=f["icon"], title=f["name"]), numbers, gap="md", align="start")

    def log(self):
        size = {"grow": 1, "basis": 0} if self.wide else {}
        news = node("news", "col", text("news.head", t("Activity", "title")), *self.event_rows(), gap="sm", **size)
        side = [*self.night_decisions(), *self.finished_requests()]
        if not side or not self.wide:
            return [self.code_health(), news, *side]
        return [self.code_health(), node("wide", "row", news, node("side", "col", *side, gap="lg", **size), gap="lg", align="start")]

    def code_health(self):
        gates, verdicts, lives = self.data["gate"], self.data["verdict"], self.data["live"]
        checked = {**gates, **verdicts, **lives}
        names = sorted((n for n in checked if self.workers.get(n, {}).get("role", "worker") == "worker"), key=lambda name: to_ms(checked[name].get("at") or 0), reverse=True)
        patterns = [p for p in self.data["pattern"].values() if p.get("state") == "open"]
        if not names and not patterns:
            return None
        checks = [(name, self.health_checks(name)) for name in names]
        recent, older = checks[:UNFOLDED_HEALTH_ROWS], checks[UNFOLDED_HEALTH_ROWS:]
        parts = self.health_rows("health.recent", recent) if recent else []
        if older:
            parts.append(node("health.older", "section", *self.health_rows("health.rest", older), head=[t(f"{len(older)} older", "muted")],
                              collapsible=True, collapsed=True))
        note = t(f"  {count(len(patterns), 'bad pattern')} to fix", "warning") if patterns else t("  no bad patterns open", "muted")
        return node("health", "col", text("health.head", t("Code health", "title"), note), *parts, self.pattern_list(patterns), gap="md")

    def pattern_list(self, patterns):
        if not patterns:
            return None
        return node("patterns", "section", *map(self.pattern, patterns), head=[t(count(len(patterns), "bad pattern"), "muted")], collapsible=True, collapsed=True)

    def health_checks(self, name):
        gate, verdict, live = (self.data[kind].get(name) for kind in ("gate", "verdict", "live"))
        head = self.workers.get(name, {}).get("head") or (gate or {}).get("head")
        return [self.gate_words(gate, head), self.test_words(gate, head), self.quality_words(verdict, head), self.live_words(live, head)]

    def gate_words(self, gate, head):
        if not gate:
            return "code not checked yet", "muted"
        if gate.get("head") != head:
            return "changed since the code check", "warning"
        to_fix = sum(finding.get("level") == "stop" for finding in gate.get("findings") or [])
        return (f"{count(to_fix, 'thing')} to fix", "warning") if to_fix else ("clean", "success")

    def test_words(self, gate, head):
        verdict = ((gate or {}).get("tests") or {}).get("verdict")
        if not verdict or gate.get("head") != head:
            return "tests not checked yet", "muted"
        return TEST_VERDICTS.get(verdict, (verdict, "muted"))

    def quality_words(self, verdict, head):
        if not verdict:
            return "not reviewed yet", "muted"
        if verdict.get("verdict") != "approve":
            return "review asks for changes", "warning"
        if verdict.get("head") != head:
            return "changed since the approval", "warning"
        return "approved", "success"

    def live_words(self, live, head):
        if not live:
            return "not tried live yet", "muted"
        return ("seen working live", "success") if live.get("head") == head else ("changed since the live check", "warning")

    def health_rows(self, id, checks):
        if not self.wide:
            return [self.health_block(name, words) for name, words in checks]
        cols = [{"id": id, "head": head, "grow": 1, "priority": priority} for id, head, priority in
                (("work", "Work", 9), ("code", "Code", 8), ("tests", "Tests", 7), ("quality", "Quality", 6), ("live", "Live", 5))]
        rows = [{"id": name, "cells": {"work": [t(title_of(self.workers.get(name) or {"name": name.partition("/")[2]}), "strong")],
                                       **{col["id"]: {"text": capital(words), "dot": tone} for col, (words, tone) in zip(cols[1:], checked)}}}
                for name, checked in checks]
        return [node(id, "table", cols=cols, rows=rows)]

    def health_block(self, name, checked):
        id = f"health:{name}"
        marks = [node(f"{id}.{label}", "row", node(f"{id}.{label}.i", "icon", name=CHECK_ICONS[tone], tone=tone, basis="content"),
                      text(f"{id}.{label}.t", t(label, "muted" if tone == "muted" else None), wrap="none", basis="content"),
                      gap="xs", align="center", basis="content", title=capital(words)) for label, (words, tone) in zip(CHECK_NAMES, checked)]
        problems = [words for words, tone in checked if tone == "warning"]
        return node(id, "col", text(f"{id}.n", t(title_of(self.workers.get(name) or {"name": name.partition("/")[2]}), "strong"), lines=2), node(f"{id}.c", "row", *marks, gap="lg", wrap=True),
                    text(f"{id}.p", t(capital(", ".join(problems)), "warning")) if problems else None, gap="xs")

    def pattern(self, p):
        id = f"pattern{p['key']}"
        return node(id, "card", text(f"{id}.where", t(p.get("where", ""), "path"), truncate="middle"), text(f"{id}.why", t(capital(sentence(p.get("why"))), "muted")),
                    text(f"{id}.fix", t("Fix: ", "strong"), t(sentence(p["fix"]))) if p.get("fix") else None,
                    icon="bug", head=p.get("name", ""), meta=self.project(p["run"]) if len(self.runs) > 1 else None, collapsible=True, collapsed=True)

    def event_rows(self):
        rows, day = [], None
        for event in reversed([e for e in self.data["events"] if e["type"] not in EVENTS_THAT_SAY_NOTHING_NEW]):
            id, when = f"e{event['run']}/{event['seq']}", datetime.datetime.fromtimestamp(to_ms(event["ts"]) / 1000)
            if day and when.date() != day:
                rows.append(node(f"before.{id}", "rule", label=[t(when.strftime("%A, %d %B"), "muted")]))
            day = when.date()
            icon, tone = EVENT_ICONS.get(event["type"], PLAIN_EVENT_ICON)
            about, words = self.about_whom(COMMIT.sub("", event["text"]), event["run"])
            project = [t(self.project(event["run"]), "muted")] if len(self.runs) > 1 else []
            named = [t(about, "strong")] if about else []
            between = [t(" · ", "muted")] if about and project else []
            who = [*named, *between, *project]
            lines = [text(f"{id}.w", *who, truncate="end") if who else None, text(f"{id}.x", t(words, "muted" if about else None), lines=2)]
            rows.append(node(id, "row", node(f"{id}.i", "icon", name=icon, tone=tone, basis="content"), node(f"{id}.c", "col", *lines, grow=1, basis=0),
                             text(f"{id}.t", t(f"{when:%H:%M}", "muted mono"), basis="content", wrap="none"), gap="sm", align="start"))
        unfolded = UNFOLDED_EVENTS_WIDE if self.wide else UNFOLDED_EVENTS_NARROW
        if len(rows) > unfolded:
            older = node("news.older", "section", *rows[unfolded:], head=[t(f"{len(rows) - unfolded} older", "muted")], collapsible=True, collapsed=True)
            rows = [*rows[:unfolded], older]
        return rows or [text("news.none", t("Nothing yet.", "muted"))]

    def about_whom(self, words, run):
        titles = [title_of(w) for w in self.of_run("worker", run) if words.startswith(title_of(w) + " ")]
        if not titles:
            return None, words
        title = max(titles, key=len)
        return title, capital(words[len(title) + 1:])

    def night_decisions(self):
        made = [d for d in self.data["decision"].values() if d.get("answeredBy") == "overdrive"]
        if not made:
            return []
        rows = [self.item(f"night{d['key']}", ("moon", "info"), [t(d.get("question", ""))],
                          [t(sentence(d.get("answer")), "strong"), t(f" {capital(sentence(d.get('reason')))}", "muted")]) for d in reversed(made)]
        return [node("night", "col", text("night.head", t("Decided while you slept", "title"), t(f"  {len(made)}", "muted")), *rows, gap="md")]

    def finished_requests(self):
        done = [r for r in self.data["request"].values() if r.get("state") == "done"]
        done.sort(key=lambda r: to_ms(r.get("doneAt") or 0), reverse=True)
        if not done:
            return []
        rows = [self.item(f"done{r['key']}", ("check", "success"), [t(self.task_title(r))], [t(r["proof"], "muted")] if r.get("proof") else None, lines=2)
                for r in done]
        return [node("requests", "col", text("requests.head", t("Finished tasks", "title"), t(f"  {len(done)}", "muted")), *rows, gap="md")]

    def item(self, id, icon, first_line, second_line=None, **props):
        return node(id, "row", node(f"{id}.i", "icon", name=icon[0], tone=icon[1], basis="content"),
                    node(f"{id}.c", "col", text(f"{id}.1", *first_line, **props), text(f"{id}.2", *second_line, **props) if second_line else None, grow=1, basis=0),
                    gap="sm", align="start")


APC = re.compile(rb"\x1b_(?:tsp;([a-z]);)?(.*?)(?:\x1b\\|\x07)", re.S)
CSI = re.compile(rb"\x1b\[[0-?]*[ -/]*[@-~]")
DEVICE_ATTRIBUTES = re.compile(rb"\x1b\[\?[0-9;]*c")
ASK_DEVICE_ATTRIBUTES = "\x1b[c"


def parse(data):
    messages, keys = [], []
    while data:
        if data[:1] != b"\x1b":
            keys.append(chr(data[0]))
            data = data[1:]
            continue
        if len(data) == 1:
            break
        if data[1:2] not in (b"_", b"["):
            data = data[1:]
            continue
        found = (APC if data[1:2] == b"_" else CSI).match(data)
        if not found:
            break
        if found.re is APC and found.group(1):
            messages.append((found.group(1).decode(), json.loads(found.group(2))))
        elif DEVICE_ATTRIBUTES.fullmatch(found.group()):
            messages.append(("attributes", {}))
        data = data[found.end():]
    return messages, keys, data


def packets(verb, body, size=60000):
    body, start, options = encode(body), 0, ""
    while len(body) - start > size:
        cut = start + size
        while body[cut].isalnum() or body[cut] in "_-":
            cut -= 1
        options = "c=board;"
        yield f"\x1b_tsp;{verb};{options}m=1;{body[start:cut]}\x1b\\"
        start = cut
    yield f"\x1b_tsp;{verb};{options}{body[start:]}\x1b\\"


def opening():
    return {"id": SURFACE, "mode": "screen", "title": "Overdrive", "font": "sans", "closable": True}


class Board:
    def __init__(self, source, hosts, tab, cols, send):
        self.source, self.hosts, self.tab, self.cols, self.send = source, hosts, tab, cols, send
        self.shown, self.frames_sent, self.frames_drawn, self.frames_in_flight = None, 0, 0, 2
        self.visible, self.in_tern, self.next_draw, self.scroll_to_top = True, False, 0, False
        self.last_full_resend = 0
        self.saw_it_running = not self.every_run_has_ended()

    def every_run_has_ended(self):
        runs = self.source.data["runs"].values()
        return bool(runs) and all(run.get("state") == "done" for run in runs)

    def look(self):
        if self.source.found_news():
            self.draw_soon()
        self.saw_it_running = self.saw_it_running or not self.every_run_has_ended()

    def is_finished(self):
        return self.saw_it_running and self.every_run_has_ended()

    def draw_soon(self):
        self.next_draw = 0

    def switch(self, tab):
        if tab in TABS and tab != self.tab:
            self.tab, self.scroll_to_top = tab, True
            self.draw_soon()

    def press(self, key):
        if key in "1234":
            self.switch(list(TABS)[int(key) - 1])

    def receive(self, verb, body):
        event = body.get("ev")
        if verb == "r" and body.get("r") == "hello":
            self.in_tern, self.frames_in_flight = True, body.get("credits", self.frames_in_flight)
        if event == "ack":
            self.frames_drawn = max(self.frames_drawn, body["s"])
        if event == "select" and body.get("id") == "tabs":
            self.switch(body.get("item"))
        if event == "error" and "op" in body:
            self.resend_everything()
        for field in ("cols", "visible"):
            if field in body and body[field] != getattr(self, field):
                setattr(self, field, body[field])
                self.draw_soon()

    def resend_everything(self):
        if time.time() - self.last_full_resend > SECONDS_BETWEEN_FULL_RESENDS:
            self.last_full_resend, self.shown = time.time(), None
            self.draw_soon()

    def ops_towards(self, tree):
        if self.shown:
            return diff(self.shown, tree)
        add_all = ["add", "main", SURFACE, None, tree]
        return [["del", "main"], add_all] if self.frames_sent else [add_all]

    def draw(self, now):
        tern_is_busy = self.frames_sent - self.frames_drawn >= self.frames_in_flight
        if now < self.next_draw or not self.visible or tern_is_busy:
            return
        self.next_draw = now + SECONDS_BETWEEN_TEXT_REFRESHES
        tree = View(self.source.data, self.hosts, self.tab, self.cols, now).tree()
        ops = self.ops_towards(tree)
        if self.scroll_to_top:
            ops.append(["scroll", "main", "start"])
        if ops:
            self.frames_sent += 1
            self.send("f", {"sf": SURFACE, "s": self.frames_sent, "ops": ops})
        self.shown, self.scroll_to_top = tree, False


def show(board, fd):
    unfinished, next_look = b"", 0
    while True:
        now = time.time()
        if now >= next_look:
            board.look()
            if board.is_finished():
                return None
            next_look = now + (SECONDS_BETWEEN_LOOKS if board.visible else SECONDS_BETWEEN_HIDDEN_LOOKS)
        board.draw(now)
        patience = max(0, next_look - time.time())
        if not select.select([fd], [], [], patience)[0]:
            continue
        chunk = os.read(fd, 65536)
        messages, keys, unfinished = parse(unfinished + chunk)
        was_hidden = not board.visible
        for verb, body in messages:
            board.receive(verb, body)
            if verb == "attributes" and not board.in_tern:
                return "this terminal cannot show the board; open it in a Tern tab"
        if not chunk or "q" in keys or "\x03" in keys:
            return None
        for key in keys:
            board.press(key)
        if was_hidden and board.visible:
            next_look = 0


def live(source, hosts, tab):
    fd = sys.stdin.fileno()
    if not os.isatty(fd):
        die("the board needs a Tern pane; use --record FILE to write a replay")

    def send(verb, body):
        for packet in packets(verb, body):
            sys.stdout.write(packet)
        sys.stdout.flush()

    def close_and_swallow_late_answers():
        send("x", {"id": SURFACE, "keep": False})
        time.sleep(0.05)
        termios.tcsetattr(fd, termios.TCSAFLUSH, terminal_before)

    for number in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(number, lambda *_: sys.exit(0))
    terminal_before = termios.tcgetattr(fd)
    tty.setraw(fd)
    try:
        send("q", {"q": "hello", "v": [1], "app": SURFACE})
        sys.stdout.write(ASK_DEVICE_ATTRIBUTES)
        send("o", opening())
        problem = show(Board(source, hosts, tab, shutil.get_terminal_size().columns, send), fd)
    finally:
        close_and_swallow_late_answers()
    if problem:
        die(problem)


def record(path, source, hosts, tab, cols):
    tree = View(source.data, hosts, tab, cols).tree()
    messages = [("o", opening()), ("f", {"sf": SURFACE, "s": 1, "ops": [["add", "main", SURFACE, None, tree]]})]
    with open(path, "w", encoding="utf-8") as f:
        for verb, body in messages:
            f.write(encode({"t": 0, "dir": "out", "verb": verb, "params": {}, "body": body}) + "\n")


def fill_second_demo(store):
    now = datetime.datetime.now().astimezone()
    store.put("run", "run", {"run": "penny-1227-1900", "project": "Penny bug fixes", "mode": "you", "state": "active", "startedAt": now_iso()})
    for id, words, state in (("R1", "Save the right price when a time follows it", "working"), ("R2", "Rename the export button", "open"),
                             ("R3", "Correct the microphone text", "done")):
        store.put("request", id, {"id": id, "text": words, "state": state, "at": now_iso()})
    store.put("worker", ORCHESTRATOR, {"name": ORCHESTRATOR, "title": "Orchestrator", "role": ORCHESTRATOR, "state": "idle", "model": f"{OPUS}:high"})
    store.put("worker", "price", {"name": "price", "title": "Save the right price", "role": "worker", "state": "running", "model": f"{OPUS}:medium",
                                  "host": "air", "requests": ["R1"], "startedAt": now_iso(), "lastActivity": now_iso(),
                                  "tool": {"name": "bash", "intent": "Running the parser tests", "at": now_iso()}})
    store.put("host", "air", {"key": "air", "name": "This Mac", "online": True, "cpu": 0.4, "ram": 0.71, "disk": 0.62, "at": (now - datetime.timedelta(seconds=5)).isoformat()})
    store.event("worker_started", "price", "Save the right price started on This Mac")


def fill_demo(store):
    now = time.time()

    def ago(minutes):
        return datetime.datetime.fromtimestamp(now - minutes * 60).astimezone().isoformat(timespec="seconds")

    def history(base, swing):
        return [round(base + swing * math.sin(i / 5) + swing / 2 * math.sin(i / 1.7), 3) for i in range(60)]

    store.put("run", "run", {"run": "shecrafts-1227-2240", "project": "SheCrafts", "mode": "you", "state": "active", "startedAt": ago(312)})
    store.update("run", "run", landing={"mode": "merge", "target": "dev", "remote": "origin", "testflight": "release-ios",
                                        "why": "Personal project: finished work is merged straight to dev and pushed."})
    asked = ["Fix the late order email", "Add a login page for the shop owners",
             "Import twelve test orders from the old shop and check that every total still matches", "Build the iPhone app for TestFlight",
             "Show refunds in the order list", "Show the size chart on phones", "Make the search find plural words", "Compress the product photos",
             "Let owners export orders", "Remove the old banner", "Correct the tax on gift cards", "Sort the reviews by date",
             "Repair the broken newsletter link", "Speed up the start page"]
    proofs = {1: "The email leaves 4 seconds after a test order.", 6: "Screenshots at 390 px, all 14 sizes readable.", 7: "31 search tests pass.",
              8: "Start page went from 4.1 MB to 1.2 MB.", 9: "Exported 212 orders, totals match.", 10: "Gone on all 6 pages.",
              11: "9 tax tests pass.", 12: "Checked on 3 products.", 13: "The link opens the sign-up page."}
    for i, words in enumerate(asked, 1):
        progress = {"state": "done", "doneAt": ago(290 - 20 * i), "proof": proofs[i]} if i in proofs else {"state": "working"}
        store.put("request", f"R{i}", {"id": f"R{i}", "text": words, "at": ago(312), **progress})

    def worker(name, title, state, model, **fields):
        store.put("worker", name, {"name": name, "title": title, "role": "worker", "state": state, "model": model, "queuedAt": ago(130), "revived": 0, **fields})

    worker(ORCHESTRATOR, "Orchestrator", "running", f"{OPUS}:high", role=ORCHESTRATOR, host="air", startedAt=ago(311), lastActivity=ago(0),
           context={"used": 62000, "limit": 200000}, tool={"name": "read", "intent": "Reading the report of Size chart", "at": ago(0.1)})
    worker("login-page", "Login page", "running", f"{OPUS}:medium", host="air", startedAt=ago(21), lastActivity=ago(0), requests=["R2"],
           context={"used": 88000, "limit": 200000}, tool={"name": "edit", "intent": "Adding the signed cookie", "at": ago(0.15)})
    worker("test-orders", "Import test orders from the old shop and check the totals", "running", f"{DEEPSEEK}:high", host="laptop",
           startedAt=ago(74), lastActivity=ago(1), requests=["R3"], context={"used": 161000, "limit": 200000},
           tool={"name": "bash", "intent": "Rehearsing the import on a local copy of the database", "at": ago(0.7)})
    worker("refunds", "Refunds in the list", "blocked", f"{OPUS}:low", host="laptop", startedAt=ago(12), lastActivity=ago(4), requests=["R5"],
           context={"used": 21000, "limit": 200000})
    worker("start-page", "Start page speed", "idle", f"{OPUS}:medium", host="air", startedAt=ago(38), lastActivity=ago(2), requests=["R14"],
           context={"used": 64000, "limit": 200000})
    worker("iphone-build", "iPhone build", "queued", f"{OPUS}:low", queuedAt=ago(26), requests=["R4"], waitReason="waits for macbook-pro")
    worker("login-review", "Login review", "done", f"{FABLE}:high", role="reviewer", host="laptop", startedAt=ago(33), endedAt=ago(24),
           requests=["R2"], reportHead="Two small problems, both fixed")
    worker("export-orders", "Export orders", "done", f"{OPUS}:medium", host="air", startedAt=ago(88), endedAt=ago(41), requests=["R9"],
           reportHead="Owners can download their orders", head="e4")
    worker("size-chart", "Size chart", "done", f"{OPUS}:low", host="air", startedAt=ago(271), endedAt=ago(251), requests=["R6"],
           reportHead="All 14 sizes are readable", head="a1")
    worker("search", "Search plurals", "done", f"{DEEPSEEK}:high", host="laptop", startedAt=ago(300), endedAt=ago(262), requests=["R7"], head="b2")
    for name, state, extra in (("export-orders", "merged", {"testflight": "build 212 is with the testers"}), ("size-chart", "merged", {}),
                               ("search", "pr open", {"pr": "https://github.com/aslaii/shecrafts/pull/41"})):
        store.put("landed", name, {"worker": name, "mode": "merge", "target": "dev", "state": state, "at": ago(40), **extra})

    def health(name, head, minutes, stops, tests, verdict=None, tried=False):
        findings = [{"rule": "comment", "file": "src/login.ts", "line": 12 + i, "text": "", "level": "stop"} for i in range(stops)]
        store.put("gate", name, {"worker": name, "head": head, "ok": not stops, "findings": findings, "keeps": [], "tests": {"verdict": tests}, "at": ago(minutes)})
        if verdict:
            store.put("verdict", name, {"worker": name, "head": head, "by": "quality", "verdict": verdict, "findings": [], "at": ago(minutes - 1)})
        if tried:
            store.put("live", name, {"worker": name, "head": head, "by": "tester", "what": "Used it on a phone", "saw": "It works", "shots": [], "at": ago(minutes - 2)})

    health("search", "b2", 266, 0, "proves the change", "approve", True)
    health("size-chart", "a1", 255, 0, "no test", "approve", True)
    health("export-orders", "e4", 46, 0, "proves the change", "approve", True)
    health("start-page", "c3", 6, 0, "proves nothing new", "changes")
    health("login-page", "d4", 3, 2, "proves the change")
    store.put("pattern", "P1", {"id": "P1", "name": "Prices kept as decimals", "where": "src/lib/price.ts:41", "why": "sums drift by a cent on large orders",
                                "fix": "store whole cents", "by": "login-review", "at": ago(30), "state": "open"})
    store.put("pattern", "P2", {"id": "P2", "name": "Every page asks for the user again", "where": "src/app/layout.tsx:18",
                                "why": "new pages copy it and each one gets slower", "fix": "read it once in the layout", "by": "start-page", "at": ago(9), "state": "open"})

    options = {"options": ["Merge it now", "Wait for the check on a real phone"], "pick": 1, "easiest": 2, "gate": None, "by": ORCHESTRATOR}
    store.put("decision", "D7", {**options, "id": "D7", "question": "Merge the login page now, or wait for the phone check?", "state": "open",
                                 "at": ago(2), "why": "one revert takes it back", "advice": {"fable": {"choice": 1}, "neon": {"choice": 1}}})
    nights = [("D5", "Which size should the product photos have?", "1200 pixels wide", "Fable and Neon agree: sharp on every phone, a third of the size"),
              ("D6", "Keep the old export button next to the new one?", "Keep both for now", "they disagreed, and this one is the easiest to undo")]
    for id, words, answer, reason in nights:
        store.put("decision", id, {**options, "id": id, "question": words, "state": "answered", "at": ago(190), "answer": answer,
                                   "answeredBy": "overdrive", "reason": reason})

    store.put("host", "air", {"key": "air", "name": "This Mac", "online": True, "cpu": 0.34, "ram": 0.71, "disk": 0.62, "cores": 8, "load": 2.9,
                              "ramGB": 16, "freeGB": 186, "workers": 2, "at": ago(0), "history": history(0.34, 0.14)})
    store.put("host", "laptop", {"key": "laptop", "name": "aslaii-laptop", "online": True, "cpu": 0.58, "ram": 0.79, "disk": 0.11, "cores": 8,
                                 "load": 4.4, "ramGB": 7.5, "freeGB": 246, "workers": 2, "at": ago(0), "history": history(0.55, 0.22)})
    store.put("host", "pro", {"key": "pro", "name": "macbook-pro", "online": False, "cpu": 0.4, "ram": 0.41, "disk": 0.47, "cores": 10,
                              "load": 4.2, "ramGB": 16, "freeGB": 261, "workers": 0, "at": ago(14), "history": []})

    hour = 3600 * 1000
    readings = [("anthropic", "anthropic:5h", 0.58, 1.9, 5), ("anthropic", "anthropic:7d", 0.41, 71, 168),
                ("anthropic", "anthropic:7d:fable", 0.06, 71, 168), ("opencode-go", "rolling-5h", 0.12, 3.1, 5),
                ("opencode-go", "weekly", 0.33, 17, 168), ("opencode-go", "monthly", 0.09, 690, None)]
    store.put("limits", "all", {"at": ago(1), "items": [
        {"provider": provider, "id": id, "label": id, "used": used, "resetsAt": now * 1000 + left * hour, "spanMs": whole and whole * hour}
        for provider, id, used, left, whole in readings]})
    fields = ("requests", "cost", "cached", "input", "genTokens", "genMs", "ttftMs", "ttftN", "errors")
    sums = {OPUS: (614, 58.31, 41200000, 1900000, 702000, 5520000, 1830000, 614, 2), DEEPSEEK: (388, 0.74, 12100000, 2300000, 415000, 2010000, 520000, 388, 5),
            FABLE: (9, 3.12, 610000, 88000, 31000, 316000, 13000, 9, 0), NEON: (4, 0.004, 0, 9000, 0, 0, 0, 0, 0)}
    for spec, values in sums.items():
        id = spec.split("/", 1)[1]
        store.put("model", id, {"model": id, **dict(zip(fields, values))})

    still_there = ["pid"] * 4 + ["worktree"] * 3 + ["simulator"] + ["path"] * 3
    for i, kind in enumerate(still_there + ["pid"] * 9):
        store.put("owned", str(i), {"id": str(i), "host": "air", "worker": "login-page", "kind": kind, "ref": str(i),
                                    "state": "open" if i < len(still_there) else "removed", "note": ""})

    events = [(311, "started", "you", "The run started with 14 tasks"),
              (251, "worker_ended", "size-chart", "Size chart is finished: all 14 sizes are readable on a phone"),
              (190, "decision_answered", "D5", "Chose 1200 pixels for the product photos, because Fable and Neon agreed"),
              (164, "cleaned", "laptop", "Cleaned up after Size chart: 1 simulator, 2 folders, 640 MB"),
              (121, "limit_paused", None, "Claude workers paused at 90% of the 5 hour limit"),
              (96, "limit_resumed", None, "The Claude limit has reset, 3 workers went on"),
              (76, "worker_crashed", "test-orders", "Import test orders crashed on aslaii-laptop"),
              (75, "worker_back", "test-orders", "Import test orders was brought back and went on"),
              (33, "worker_started", "login-review", "Login review started on aslaii-laptop"),
              (24, "worker_ended", "login-review", "Login review found two small problems, both fixed"),
              (14, "host_offline", "pro", "macbook-pro does not answer"),
              (12, "worker_started", "refunds", "Refunds in the list started on aslaii-laptop"),
              (4, "approval", "refunds", "Refunds in the list waits for an approval: it wants to push a branch"),
              (2, "decision_open", "D7", "Decision 7 needs you: merge the login page now, or wait for the phone check?")]
    for minutes, type, who, words in events:
        seq = store.event(type, who, words)
        store.db.execute("update events set ts=? where seq=?", (ago(minutes), seq))


def main():
    parser = argparse.ArgumentParser(prog="board.py", description="Shows all active overdrive runs in a Tern pane. Keys: 1-4 switch tabs, q closes.")
    parser.add_argument("--run", help="show only this run, also after it has ended")
    parser.add_argument("--tab", choices=list(TABS), default="overview", help="the tab to open with")
    parser.add_argument("--record", metavar="FILE", help="write a replay for `tern shot` (surface-play FILE) and exit")
    parser.add_argument("--cols", type=int, default=140, help="the width to record for, in columns (a phone has 53)")
    parser.add_argument("--demo", action="store_true", help="show made-up data")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="overdrive-demo-") as folder:
        if args.demo:
            for name, fill in (("shecrafts", fill_demo), ("penny", fill_second_demo)):
                os.mkdir(os.path.join(folder, name))
                fill(Store(os.path.join(folder, name, "state.db")))
        runs, hosts = Runs(folder if args.demo else RUNS, args.run), load_hosts()
        runs.found_news()
        if args.record:
            record(args.record, runs, hosts, args.tab, args.cols)
        else:
            live(runs, hosts, args.tab)


if __name__ == "__main__":
    main()
