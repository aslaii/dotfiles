#!/usr/bin/env python3
import argparse, bisect, contextlib, datetime, glob, json, math, os, re, select, shutil, signal, sqlite3, subprocess, sys, tempfile, termios, threading, time, tty

from common import (CLAUDE_HOLD, DEEPSEEK, FABLE, GATES, LIVE, MODEL_NAMES, NEON, OPUS, ORCHESTRATOR, RUNS, die, load_hosts,
                    model_label, span)
from daemon import OMP, SSH, gemini_report, read_usage, run_command
from store import Store, now_iso

SURFACE = "overdrive"
TABS = {"overview": "Overview", "models": "Models", "devices": "Devices", "log": "Log"}
TAB_ICONS = {"overview": "grid", "models": "sparkle", "devices": "laptop", "log": "list"}
STORE_KINDS = ("request", "decision", "worker", "host", "limits", "model", "owned", "gate", "verdict", "live", "pattern", "landed", "cpu")
KINDS_PER_RUN = tuple(kind for kind in STORE_KINDS if kind not in ("host", "limits", "model", "cpu"))
WIDE_FROM_COLS = 105
SECONDS_BETWEEN_LOOKS, SECONDS_BETWEEN_HIDDEN_LOOKS = 0.5, 10
SECONDS_BETWEEN_TEXT_REFRESHES = 15
SECONDS_BETWEEN_FULL_RESENDS = 60
SECONDS_BETWEEN_LIMIT_READS, SECONDS_BETWEEN_GEMINI_READS = 15, 60
SECONDS_BETWEEN_BATTERY_READS, BATTERY_OLD_AFTER = 15, 5 * 60
IN_USE_AFTER_A_REPLY = 60
SECONDS_BETWEEN_REPLY_READS, REPLIES_KEPT_FOR = 2, 49 * 3600
ENOUGH_MS_FOR_A_SPEED = 250
LATEST_REPLIES, NEW_REPLY_FOR = 7, 15
# words on the button, words on a phone, the time before it, head of the trend, seconds
RANGES = {"1h": ("1 hour", "1h", "the hour before", "Last hour", 3600), "4h": ("4 hours", "4h", "the 4 hours before", "Last 4 hours", 4 * 3600),
          "6h": ("6 hours", "6h", "the 6 hours before", "Last 6 hours", 6 * 3600),
          "12h": ("12 hours", "12h", "the 12 hours before", "Last 12 hours", 12 * 3600), "day": ("Day", "Day", "the day before", "Last day", 24 * 3600)}
# the longest time shown, the seconds in one point of the chart, the seconds between two labels under it
POINTS = ((600, 20, 120), (1800, 60, 300), (3600, 120, 600), (4 * 3600, 300, 3600), (6 * 3600, 600, 3600), (12 * 3600, 900, 2 * 3600),
          (24 * 3600, 1800, 4 * 3600))
WORKERS_RANKED, ROOM_FOR_EVERY_BAR = 5, 160
# the charts of the Models tab and the lists under them share one grid, so that their columns start at the same place
LEFT_SHARE, RIGHT_SHARE = 5, 7
MOTION = """
@keyframes rise { from { opacity: 0; transform: translateY(8px) } to { opacity: 1; transform: none } }
@keyframes arrive { from { opacity: 0; transform: translateX(-10px) } to { opacity: 1; transform: none } }
[data-role^='board.rise'] { animation: rise 0.5s cubic-bezier(0.2, 0.8, 0.2, 1) backwards }
[data-role='board.rise2'] { animation-delay: 0.08s }
[data-role='board.rise3'] { animation-delay: 0.16s }
[data-role='board.number'] { text-align: right }
[data-role='board.reply'] { animation: arrive 0.45s cubic-bezier(0.2, 0.8, 0.2, 1) backwards }
.gap-charts { gap: 32px }
[data-role^='board.lane'] .sf-mt-mark { opacity: 0.35 }
[data-role='board.lane.over'] .sf-mt-part { opacity: 0.5 }
[data-role='board.left'] .sf-t-strong { font-size: 22px; line-height: 30px; font-weight: 550; letter-spacing: -0.02em; font-variant-numeric: tabular-nums }
[data-role='board.hover'] { position: relative }
[data-role='board.hover'] .xl .x { left: clamp(15px, calc(var(--x) * 100%), calc(100% - 15px)) }
[data-role^='board.spots'] { position: absolute; left: 0; right: 0; bottom: 20px; height: 112px }
[data-role$='.lg'] { height: 176px }
[data-role^='board.tip'], [data-role='board.rank'] { --c1: var(--sf-c-accent); --c2: oklch(from var(--c1) l max(c, 0.11) calc(h + 120)); --c3: oklch(from var(--c1) l max(c, 0.11) calc(h + 240));
  --c4: oklch(from var(--c1) l max(c, 0.11) calc(h + 60)); --c5: oklch(from var(--c1) l max(c, 0.11) calc(h + 180)); --c6: oklch(from var(--c1) l max(c, 0.11) calc(h + 300));
  --c7: var(--data-5); --c8: var(--data-6); --c9: var(--data-8); --c10: var(--data-9) }
.sf-hovercard:has(> [data-role='board.tip']) { width: 264px; padding: 12px 14px; pointer-events: none }
.sf-hovercard:has(> [data-role='board.tip.empty']) { width: auto; pointer-events: none }
[data-role='board.tip.total'] .sf-t-strong { font-size: 20px; line-height: 26px; font-weight: 550; letter-spacing: -0.02em; font-variant-numeric: tabular-nums }
[data-role='board.tip.shares'] { height: 6px; gap: 2px }
[data-role='board.tip.shares'] > * { min-width: 3px; height: 6px; border-radius: 3px }
[data-role='board.rank'] { padding-top: 2px }
[data-role='board.whole'][data-size='lg'] .fig { margin-left: -7px }
[data-role='board.feed'] { padding-top: 3px }
[data-role='board.rank.row'] { transition: opacity 0.18s }
[data-role='board.rank']:has(> [data-role='board.rank.row']:hover) > :not(:hover) { opacity: 0.35 }
[data-role='board.rank.bar'] { height: 8px; gap: 2px }
[data-role='board.rank.bar'] > * { height: 8px; border-radius: 4px }
[data-role='board.rank.bar'] > [class*='paint-'] { min-width: 3px }
[data-role='board.tip.dot'] { width: 8px; height: 8px; border-radius: 50%; flex: none }
.paint-1 { background: var(--c1) } .paint-2 { background: var(--c2) } .paint-3 { background: var(--c3) }
.paint-4 { background: var(--c4) } .paint-5 { background: var(--c5) } .paint-6 { background: var(--c6) }
.paint-7 { background: var(--c7) } .paint-8 { background: var(--c8) } .paint-9 { background: var(--c9) } .paint-10 { background: var(--c10) }
.paint-accent { background: var(--sf-c-accent) } .paint-success { background: var(--sf-c-success) }
.paint-warning { background: var(--sf-c-warning) } .paint-muted { background: var(--sf-c-muted) }
.paint-error { background: var(--sf-c-error) }
[data-role='board.battery'] { position: relative; flex: none; box-sizing: border-box; width: 14px; height: 9px; margin-right: 2px; padding: 1px; gap: 0; border: 1.25px solid var(--sf-c-muted); border-radius: 3px }
[data-role='board.battery']::after { content: ''; position: absolute; right: -3.25px; top: 1.75px; width: 1.5px; height: 3px; border-radius: 0 1px 1px 0; background: var(--sf-c-muted) }
[data-role='board.share'] .sf-mt-lbl { min-width: 4ch; text-align: right }
[data-role='board.battery'] > * { height: 100%; border-radius: 1px }
.sf-chart .band { transition: opacity 0.18s, background 0.18s }
"""
# a hover card lies on a transparent spot over the chart, so the chart learns from the spot's place which of its own parts to light up
MOST_SPOTS = 52
MOTION += "".join(f"""
[data-role='board.hover']:has([data-role^='board.spots'] > :nth-child({n}):hover) {{
  .band:not(:nth-child({n})) {{ opacity: 0.35 }}
  .band:nth-child({n}) {{ background: var(--l1); border-radius: 6px }}
}}""" for n in range(1, MOST_SPOTS + 1))
WORKER_QUIET_AFTER = 15 * 60
LIMITS_OLD_AFTER = 15 * 60
DAEMON_QUIET_AFTER = 60
LOG_LENGTH, EVENTS_LISTED = 1000, 80
UNFOLDED_EVENTS_NARROW, UNFOLDED_EVENTS_WIDE = 12, 25
UNFOLDED_HEALTH_ROWS, UNFOLDED_PATTERNS = 6, 5
SECONDS_PER_HISTORY_SAMPLE = 2
MINUTES_OF_CPU_KEPT, ENOUGH_MINUTES_OF_CPU, POINTS_IN_A_CPU_LINE = 24 * 60, 5, 120
BATTERY_LOW, BATTERY_ALMOST_EMPTY = 0.2, 0.1
# prints "19%; discharging;" on a Mac and on Linux, and nothing on a machine without a battery
READ_BATTERY = ("if command -v pmset >/dev/null; then pmset -g batt; else for b in /sys/class/power_supply/BAT*; do "
                "[ -e $b/capacity ] && echo \"$(cat $b/capacity)%; $(cat $b/status);\"; done; fi")
BATTERY_READING = re.compile(r"(\d+)%; ([^;\n]+)")
POWER_WORDS = {"charging": "charging", "finishing charge": "charging", "discharging": "on battery",
               **dict.fromkeys(("charged", "full", "ac attached", "not charging"), "plugged in")}
POWER_ICONS = {"charging": "bolt", "plugged in": "plug"}
PROVIDERS = {"anthropic": ("Claude", "provider:anthropic"), "antigravity-cli": ("Gemini", "provider:gemini"),
             "opencode-go": ("OpenCode", "provider:opencode")}
WINDOW_NAMES = {"anthropic:5h": "5 hours", "anthropic:7d": "week", "anthropic:7d:fable": "week, Fable only",
                "rolling-5h": "5 hours", "weekly": "week", "monthly": "month", "gemini-5h": "5 hours", "gemini-week": "week"}
MONTH_MS = 30 * 24 * 3600 * 1000
PROVIDER_OF = {spec.split("/", 1)[1]: spec.split("/", 1)[0] for spec in MODEL_NAMES}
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
               "stalled": ("clock", "warning"), "check_in": ("message", "info"),
               "message": ("message", "muted"), "gate": ("shield", "muted"), "verdict": ("scale", "muted"), "live": ("eye", "info"),
               "flag": ("bug", "warning"), "landed": ("merge", "success"), "news": ("newspaper", "info"), "abandoned": ("x", "muted"),
               "delivery_failed": ("warn", "warning"), "decision_open": ("help", "warning"), "decision_answered": ("check", "success"), "answer": ("check", "success"),
               "limit_paused": ("pause", "warning"), "limit_resumed": ("play", "success"), "host_offline": ("plug", "error"),
               "host_online": ("plug", "success"), "wake": ("sun", "info"), "kept": ("folder", "warning"), "run_ended": ("check", "success"),
               "done": ("check", "success"), "sleep": ("moon", "info"), "awake": ("sun", "info"), "up": ("play", "accent"),
               "pause": ("pause", "warning"), "go": ("play", "success"), "allow": ("lock", "info"), "deny": ("lock", "warning")}
PLAIN_EVENT_ICON = ("info", "muted")
# without a token Tern picks the color by position, which no other kind has in a light or a dark theme
KINDS_OF_EVENTS = {"work": ("Work", "accent"), "decision": ("Decisions", None), "check": ("Checks", "success"), "problem": ("Problems", "warning"),
                   "message": ("Messages", "muted")}
SHOWN_EVENTS = {"all": "All", **{id: label for id, (label, _) in KINDS_OF_EVENTS.items()}}
EVENT_KINDS = {"message": "message", "news": "message", "check_in": "message", **dict.fromkeys(("gate", "verdict", "live"), "check"),
               **dict.fromkeys(("decision_open", "decision_answered", "answer", "allow", "deny"), "decision"),
               **dict.fromkeys(("worker_crashed", "worker_failed", "turn_failed", "approval", "blocked_call", "quiet", "stalled", "flag", "delivery_failed",
                                "host_offline", "limit_paused", "kept"), "problem")}
SHELL_CODE = re.compile(r"[$;|&=<>]|://")
TICKET = re.compile(r"([A-Z]{2,}-\d+)\b[\s,:]*(.*)", re.S)
LONGEST_TIMELINE, ROWS_IN_A_TIMELINE, POINTS_IN_A_SMALL_TREND = 24 * 3600, 7, 20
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
        for id, doc in one["cpu"].items():
            data["cpu"].setdefault(id, {}).update(doc["points"])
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
        self.replied_at, self.replies = {}, Replies(folder)
        self.cpu_seen, self.cpu_seen_at = {}, {}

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
        before = self.data["model"]
        changed = [source.found_news() for source in self.sources.values()]
        new_runs = self.find_new_runs()
        new_replies = self.replies.read(self.sources)
        if not new_runs and not any(changed) and not new_replies:
            return False
        self.data = merge({name: source.data for name, source in self.sources.items()})
        self.add_cpu_seen()
        if not new_runs:
            self.replied_at.update({model: time.time() for model, total in self.data["model"].items()
                                    if total.get("requests", 0) > before.get(model, {}).get("requests", 0)})
        self.data.update(repliedAt=self.replied_at, replies=self.replies.recent, repliesMissing=self.replies.missing(self.data["worker"]))
        for name, source in self.sources.items():
            if name in self.data["runs"]:
                self.data["runs"][name]["missing"] = source.missing
        return True

    def add_cpu_seen(self):
        """The minute that is not over yet, and all minutes of a run whose background program does not store them."""
        for key, host in self.data["host"].items():
            at, history = to_ms(host.get("at") or 0) / 1000, host.get("history") or []
            minutes, before = self.cpu_seen.setdefault(key, {}), self.cpu_seen_at.get(key, 0)
            for i, cpu in enumerate(reversed(history)):
                moment = at - i * SECONDS_PER_HISTORY_SAMPLE
                if moment <= before:
                    break
                total, readings = minutes.get(int(moment // 60), (0, 0))
                minutes[int(moment // 60)] = (total + (cpu or 0), readings + 1)
            self.cpu_seen_at[key] = max(at, before)
            for old in [minute for minute in minutes if at / 60 - minute > MINUTES_OF_CPU_KEPT]:
                del minutes[old]
            seen = {minute: total / readings for minute, (total, readings) in minutes.items()}
            self.data["cpu"][key] = {**seen, **self.data["cpu"].get(key, {})}


class Replies:
    """Every answer of a model in the last two days, from the files the workers write."""

    def __init__(self, folder):
        self.folder, self.offsets, self.recent, self.next_read, self.workers_read = folder, {}, [], 0, set()

    def read(self, runs):
        if time.monotonic() < self.next_read:
            return False
        self.next_read = time.monotonic() + SECONDS_BETWEEN_REPLY_READS
        oldest, found = (time.time() - REPLIES_KEPT_FOR) * 1000, []
        for run in runs:
            for path in glob.glob(os.path.join(glob.escape(os.path.join(self.folder, run)), "[ir]*", "*.jsonl")):
                if os.path.basename(os.path.dirname(path)) in ("inbox", "replies"):
                    worker = f"{run}/{os.path.splitext(os.path.basename(path))[0]}"
                    self.workers_read.add(worker)
                    found += [{**reply, "worker": worker} for reply in self.new_lines(path) if reply["t"] >= oldest]
        if found:
            self.recent = sorted((r for r in self.recent + found if r["t"] >= oldest), key=lambda r: r["t"])
        return bool(found)

    def new_lines(self, path):
        start = self.offsets.get(path, 0)
        try:
            if os.path.getsize(path) <= start:
                return []
            with open(path, "rb") as f:
                f.seek(start)
                data = f.read()
        except OSError:
            return []
        whole = data[:data.rfind(b"\n") + 1]
        self.offsets[path] = start + len(whole)
        return [json.loads(line) for line in whole.splitlines() if b'"kind":"req"' in line.replace(b" ", b"")]

    def missing(self, workers):
        """Runs that began before remote workers' answers were copied here have none of them."""
        return any(w.get("inboxOffset") and w.get("state") in LIVE and key not in self.workers_read for key, w in workers.items())


class FreshReadings:
    """What the board reads itself in the background, while it is seen."""

    def __init__(self):
        self.readings, self.news, self.seen = {}, False, threading.Event()

    def start(self):
        threading.Thread(target=self.read_forever, daemon=True).start()

    def found_news(self):
        news, self.news = self.news, False
        return news


class Batteries(FreshReadings):
    """The battery of each machine. The board asks the machines, so that runs which are already going show it too."""

    def read_forever(self):
        while True:
            self.seen.wait()
            with contextlib.suppress(OSError, ValueError):
                self.read_all(load_hosts())
            time.sleep(SECONDS_BETWEEN_BATTERY_READS)

    def read_all(self, hosts):
        readers = [threading.Thread(target=self.read, args=(key, host["ssh"]), daemon=True) for key, host in hosts.items()]
        for reader in readers:
            reader.start()
        for reader in readers:
            reader.join()

    def read(self, key, ssh):
        with contextlib.suppress(OSError, RuntimeError, subprocess.TimeoutExpired):
            self.keep(key, run_command([*SSH, ssh, READ_BATTERY] if ssh else ["sh", "-c", READ_BATTERY], timeout=20))

    def keep(self, key, printed):
        found = BATTERY_READING.search(printed)
        if found:
            self.readings[key] = {"level": int(found[1]) / 100, "power": POWER_WORDS.get(found[2].strip().lower()), "at": now_iso()}
            self.news = True

    def put_into(self, data):
        return {**data, "battery": dict(self.readings)}


class FreshLimits(FreshReadings):
    """Reads the limits, because the runs read them only every few minutes."""

    def read_forever(self):
        gemini_due = 0
        while True:
            self.seen.wait()
            self.read(lambda: json.loads(run_command([OMP, "usage", "--json"], timeout=60)))
            if time.monotonic() >= gemini_due:
                gemini_due = time.monotonic() + SECONDS_BETWEEN_GEMINI_READS
                self.read(lambda: {"reports": [gemini_report(run_command(["agy", "--no-server", "-p", "/usage"], timeout=30))]})
            time.sleep(SECONDS_BETWEEN_LIMIT_READS)

    def read(self, fetch):
        with contextlib.suppress(OSError, RuntimeError, ValueError, KeyError, subprocess.TimeoutExpired):
            limits = read_usage(fetch(), None, time.time())
            read = {}
            for item in limits["items"]:
                read.setdefault(item["provider"], {"at": limits["at"], "items": []})["items"].append(item)
            if read:
                self.readings, self.news = {**self.readings, **read}, True

    def put_into(self, data):
        readings = self.readings
        if not readings:
            return data
        known = data["limits"].get("all") or {"items": []}
        others = [item for item in known["items"] if item["provider"] not in readings]
        parts = [*readings.values(), *([{"at": known["at"], "items": others}] if others else [])]
        oldest = min((part["at"] for part in parts), key=to_ms)
        return {**data, "limits": {**data["limits"], "all": {"at": oldest, "items": [item for part in parts for item in part["items"]]}}}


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


def name_of(model):
    """Models are written with and without their provider."""
    return MODEL_NAMES.get(model) or NAMES_WITHOUT_PROVIDER.get(model) or model.rpartition("/")[2]


def tokens_written(reply):
    return (reply.get("usage") or {}).get("output") or 0


def tokens_from_cache(reply):
    return (reply.get("usage") or {}).get("cacheRead") or 0


def tokens_used(reply):
    """Everything that the model read and wrote. The conversation so far counts again in each reply, mostly from the cache."""
    usage = reply.get("usage") or {}
    return sum(usage.get(kind) or 0 for kind in ("input", "output", "cacheRead", "cacheWrite"))


def short_number(value):
    for size, letter in ((1e9, "B"), (1e6, "M"), (1e3, "k")):
        if value >= size:
            return f"{value / size:.1f}{letter}"
    return f"{value:.0f}"


def battery_tone(battery):
    if battery["power"] in POWER_ICONS:
        return "success" if battery["power"] == "charging" else None
    if battery["level"] <= BATTERY_ALMOST_EMPTY:
        return "error"
    return "warning" if battery["level"] <= BATTERY_LOW else None


def battery_picture(id, battery):
    """A small battery, filled as far as the real one."""
    level = battery["level"]
    parts = [node(f"{id}.{part}", "el", grow=share, basis=0, **{"class": color})
             for part, share, color in (("full", level, f"paint-{battery_tone(battery) or 'muted'}"), ("empty", 1 - level, None)) if share]
    return node(id, "row", *parts, role="board.battery", align="stretch", basis="content")


def model_icon(spec):
    return MODEL_ICONS.get(MODEL_NAMES.get((spec or "").partition(":")[0]), "sparkle")


def titled(id, title, unit, chart, grow, wide):
    size = {"grow": grow, "basis": 0} if wide else {}
    return node(id, "col", text(f"{id}.head", t(title, "strong"), t(f"  {unit}", "muted"), truncate="end"), chart, gap="md", **size)


def bare(kind, *children, **props):
    """A node of a hover card, which has no id."""
    return {"k": kind, "p": props, "c": [c for c in children if c]}


def words(*spans, **props):
    return bare("text", spans=list(spans), **props)


def paint(series, i):
    """The color that Tern gives a series: its token, or its position."""
    return f"paint-{series.get('token') or i % 10 + 1}"


def hover_card(about, rows, total, nothing):
    """The rows are (color, name, amount, share of the whole)."""
    head = words(t(about, "muted"))
    if not rows:
        return bare("col", head, words(t(nothing, "muted")), gap="xs", role="board.tip.empty")
    shares = bare("row", *(bare("el", **{"class": color}, grow=share, basis=0) for color, _, _, share in rows), role="board.tip.shares")
    lines = [bare("row", bare("el", **{"class": color}, role="board.tip.dot"), words(t(name), truncate="end", grow=1, basis=0),
                  words(t(amount, "strong"), role="board.number", wrap="none"),
                  words(t(f"{share:.0%}" if share >= 0.01 else "<1%", "muted"), role="board.number", wrap="none", min={"w": "5ch"}),
                  gap="md", align="center") for color, name, amount, share in rows]
    top = bare("col", head, words(t(total[0], "strong"), t(f" {total[1]}", "muted"), role="board.tip.total", wrap="none"))
    return bare("col", top, shares, bare("col", *lines, gap="sm"), gap="md", role="board.tip")


def with_cards(part, starts, cards):
    """Lay a spot with a hover card over each bar."""
    chart = part["c"][1]
    spots = [node(f"{chart['id']}.at:{start:.0f}", "el", grow=1, basis=0, hovercard=card)
             for start, card in zip(starts, cards)]
    part["c"].append(node(f"{chart['id']}.spots", "row", *spots, align="stretch", role=f"board.spots.{chart['p']['size']}"))
    part["p"]["role"] = "board.hover"
    return part


def stacked_cards(series, starts, width, now, say, unit, nothing):
    """For each bar the time, the whole, and the part of each series, the largest first."""
    cards = []
    for i, start in enumerate(starts):
        parts = sorted(((one["values"][i], paint(one, place), one["label"]) for place, one in enumerate(series) if one["values"][i]), key=lambda part: -part[0])
        whole = sum(value for value, _, _ in parts)
        rows = [(color, name, say(value), value / whole) for value, color, name in parts]
        cards.append(hover_card(from_to(start, width, now), rows, (say(whole), unit(whole)), nothing))
    return cards


def from_to(start, width, now):
    return f"{clock(start * 1000)} – {'now' if start + width > now else clock((start + width) * 1000)}"


def clock_labels(starts, width, every, now):
    """A round clock time under each bar that contains one."""
    labels = []
    for start in starts:
        at = datetime.datetime.fromtimestamp(start)
        wait = -(at.hour * 3600 + at.minute * 60 + at.second) % every
        labels.append(clock((start + wait) * 1000) if wait < width and start + wait <= now else "")
    return labels


class View:
    def __init__(self, data, hosts, tab="overview", cols=140, now=None, range="1h", show="all"):
        self.range, self.show = range, show
        self.data, self.tab, self.cols, self.wide = data, tab, cols, cols >= WIDE_FROM_COLS
        self.now = time.time() if now is None else now
        self.runs, self.workers = data["runs"], data["worker"]
        self.hosts = {key: {**data["host"].get(key, {}), "name": config["name"]} for key, config in hosts.items()}
        self.in_use = {w["model"].split("/", 1)[-1].partition(":")[0] for w in self.workers.values() if w.get("state") == "running" and w.get("model")}
        self.in_use |= {model for model, at in data.get("repliedAt", {}).items() if self.now - at < IN_USE_AFTER_A_REPLY}
        self.replies = data.get("replies", [])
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
        return node("main", "col", self.head(), self.notice(), tabs, *body, gap="lg")

    def head(self):
        working = sum(w.get("state") in WORKING for w in self.workers.values())
        label = t(f"{working} working", "muted")
        activity = node("busy", "spinner", style="dots", label=[label]) if working else text("still", label, wrap="none")
        return node("head", "row", text("title", t("Overdrive", "title"), truncate="end", grow=1, basis=0),
                    *(self.needs() if self.tab == "overview" and not self.finished else []), None if self.finished else activity, gap="lg", align="center")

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

    def needs(self):
        waiting, stuck = len(self.decisions("open")), sum(bool(self.trouble(w)) for w in self.workers.values())
        words = [("waiting", "question", f"{count(waiting, 'decision')} for you")] if waiting else []
        words += [("stuck", "warn", f"{stuck} stuck")] if stuck else []
        return [node(f"needs.{id}", "row", node(f"needs.{id}.i", "icon", name=icon, tone="warning", basis="content"),
                     text(f"needs.{id}.t", t(said, "warning"), wrap="none", basis="content"), gap="sm", align="center", basis="content")
                for id, icon, said in words]

    def at_a_glance(self):
        cards = [self.all_tasks(), self.limits_left(), self.all_machines()]
        return node("glance", "row" if self.wide else "col", *cards, gap="md", align="stretch" if self.wide else None, role="board.rise")

    def glance_card(self, id, title, meta, *parts):
        return node(id, "card", *parts, head=[t(title, "strong")], meta=meta, **({"grow": 1, "basis": 0} if self.wide else {}))

    def all_tasks(self):
        """Parts of a whole: a donut."""
        tasks = [r for r in self.data["request"].values() if r.get("state") != "dropped"]
        if not tasks:
            return self.glance_card("tasks", "Tasks", None, text("tasks.none", t("No tasks yet.", "muted")))
        done = sum(r.get("state") == "done" for r in tasks)
        now = sum(r.get("state") != "done" and bool(self.workers_for(r, LIVE)) for r in tasks)
        series = [{"label": "Done", "value": done, "token": "success"}, {"label": "Being worked on", "value": now, "token": "accent"},
                  {"label": "Waiting", "value": len(tasks) - done - now, "token": "muted"}]
        return self.glance_card("tasks", "Tasks", f"{done} of {len(tasks)} done",
                                node("tasks.chart", "chart", kind="donut", size="sm", series=series, total=f"{done / len(tasks):.0%}"))

    def limits_left(self):
        """A share of a limit: a bar for the fullest limit of each provider."""
        rows = []
        for provider, items in self.limits_by_provider().items():
            id, (name, icon), used = f"left:{provider}", provider_look(provider), max(item["used"] for item in items)
            words, tone = self.how_it_is_going(items)
            calm = tone == "success"
            rows.append(node(id, "row", node(f"{id}.i", "icon", name=icon, basis="content"), text(f"{id}.n", t(name), min={"w": "10ch"}, basis="content"),
                             node(f"{id}.m", "meter", value=used, size="md", thresholds={"warn": 0.75, "bad": CLAUDE_HOLD}, grow=1),
                             text(f"{id}.s", t(words, tone), wrap="none", basis="content") if not calm and self.cols >= ROOM_FOR_EVERY_BAR else None,
                             text(f"{id}.w", t(f"{max(0, 1 - used):.0%} left", "strong" if calm else f"strong {tone}"), role="board.number",
                                  min={"w": "9ch"}, wrap="none", basis="content"), gap="md", align="center"))
        return self.glance_card("left", "Limits", "the fullest of each", *(rows or [text("left.none", t("No reading yet.", "muted"))]))

    def all_machines(self):
        return self.glance_card("machines", "Machines", "CPU, last 2 minutes", *map(self.machine_line, self.hosts))

    def limits(self):
        return (self.data["limits"].get("all") or {}).get("items") or []

    def resets(self, limit):
        if not limit.get("resetsAt"):
            return "no reset time"
        seconds = limit["resetsAt"] / 1000 - self.now
        return f"resets in {span(seconds)}" if seconds >= 60 else "resets now"

    def overview(self):
        asked = [*map(self.decision, self.decisions("open")), *map(self.advised, self.decisions("advising"))]
        runs = [self.run_section(name) for name in sorted(self.runs, key=self.is_over)]
        if self.finished:
            return runs
        if not self.wide:
            return [*asked, self.at_a_glance(), *runs]
        pairs = [node(f"asked.{i}", "row", *asked[i:i + 2], gap="md", align="stretch") for i in range(0, len(asked), 2)]
        return [self.at_a_glance(), *pairs, *runs]

    def run_section(self, name):
        id, tasks = f"run:{name}", [r for r in self.of_run("request", name) if r.get("state") != "dropped"]
        done = [r for r in tasks if r.get("state") == "done"]
        landing = (self.runs[name].get("landing") or {}).get("why")
        head = node(f"{id}.head", "row", text(f"{id}.title", t(self.project(name), "title"), truncate="end", title=landing),
                    text(f"{id}.count", t(f"{len(done)} of {len(tasks)} done" if tasks else "no tasks yet", "muted"), wrap="none", basis="content"),
                    *self.badges(name), gap="md", align="center")
        if self.is_over(name):
            return node(id, "col", head, self.result(name), self.done_tasks(name, done), gap="md")
        unfinished = [r for r in tasks if r.get("state") != "done"]
        now = [r for r in unfinished if self.workers_for(r, LIVE)]
        left = [r for r in unfinished if r not in now]
        size = (lambda grow: {"grow": grow, "basis": 0}) if self.wide else lambda grow: {}
        lists = node(f"{id}.tasks", "col", self.group(f"{id}.now", "Being worked on", list(map(self.task_in_work, now)), "Nothing right now."),
                     self.group(f"{id}.left", "What's left", list(map(self.task_left, left)), "Nothing is waiting.") if left else None,
                     self.done_tasks(name, done), gap="lg", **size(2))
        return node(id, "col", head, self.orchestrator_line(name),
                    node(f"{id}.body", "row" if self.wide else "col", lists, self.timeline(name, **size(3)),
                         gap="charts" if self.wide else "lg", align="start" if self.wide else None), gap="md", role="board.rise2")

    def group(self, id, title, rows, when_empty):
        how_many = [t(f"  {len(rows)}", "muted")] if rows else []
        return node(id, "col", text(f"{id}.h", t(title, "strong"), *how_many), *(rows or [text(f"{id}.none", t(when_empty, "muted"))]), gap="md")

    def task_keys(self, w):
        return [f"{w['run']}/{id}" for id in w.get("requests") or []]

    def workers_for(self, task, states):
        return [w for w in self.of_run("worker", task["run"]) if task["key"] in self.task_keys(w) and w.get("state") in states]

    def task_title(self, task):
        """The title of the first worker that writes only this task, because the owner's words can be very long."""
        for w in self.of_run("worker", task["run"]):
            if self.task_keys(w) == [task["key"]] and w.get("role", "worker") == "worker":
                return title_of(w)
        return (task.get("text") or "").strip().partition("\n")[0]

    def task_words(self, task):
        """The ticket, and what is asked. The owner's words can start with a link or with branches and flags."""
        words = re.sub(r"https?://\S*/", "", self.task_title(task))
        found = TICKET.match(words)
        if not found:
            return [t(words)]
        ticket, asked = found.groups()
        before, _, after = asked.partition(": ")
        return [t(ticket, "strong"), t(f"  {capital(after if after and len(before) > 20 else asked)}")]

    def task_in_work(self, task):
        id = f"task:{task['key']}"
        return node(id, "row", node(f"{id}.i", "icon", name="play", tone="accent", basis="content"),
                    text(f"{id}.n", *self.task_words(task), truncate="end", grow=1, basis=0, title=self.task_title(task)), gap="sm", align="center")

    def worked_from(self, w):
        return to_ms(w["startedAt"]) / 1000 if w.get("startedAt") else None

    def worked_until(self, w):
        if w.get("state") in WORKING:
            return self.now
        return min(self.now, to_ms(w.get("endedAt") or w.get("lastActivity") or w["startedAt"]) / 1000)

    def timeline_start(self):
        """All runs share one scale, so that their lanes can be compared."""
        starts = [self.worked_from(w) for w in self.workers.values() if w.get("startedAt") and not self.is_over(w["run"])]
        return max(self.now - LONGEST_TIMELINE, min([self.now - 600, *starts]))

    def timeline(self, name, **size):
        """When each worker worked, drawn to scale."""
        id, team = f"run:{name}.time", [w for w in self.of_run("worker", name) if w.get("role") != ORCHESTRATOR]
        live = [w for w in team if w.get("state") in (*LIVE, "queued")]
        over = sorted((w for w in team if w not in live and w.get("startedAt")), key=self.worked_until, reverse=True)
        if not live and not over:
            return None
        shown = max(0, ROWS_IN_A_TIMELINE - len(live))
        older = node(f"{id}.older", "section", *map(self.lane, over[shown:]), head=[t(f"{len(over) - shown} earlier", "muted")],
                     collapsible=True, collapsed=True) if over[shown:] else None
        return node(id, "col", self.time_axis(id), *map(self.lane, [*live, *over[:shown]]), older, gap="sm", **size)

    def hours(self):
        """Round clock times on the timeline, as shares of its length."""
        start = self.timeline_start()
        length = self.now - start
        every = next((step for step in (600, 1800, 3600, 7200, 14400) if length / step <= 5), 6 * 3600)
        zone = datetime.datetime.fromtimestamp(start).astimezone().utcoffset().total_seconds()
        first = -(-(start + zone) // every) * every - zone
        return [((at - start) / length, at) for at in (first + i * every for i in range(int(length // every) + 1)) if at < self.now - length / 12]

    def time_axis(self, id):
        hours = self.hours()
        starts = [at for at, _ in hours] + [1]
        labels = [node(f"{id}.gap", "row", grow=round(starts[0], 4), basis=0)] if starts[0] > 0 else []
        labels += [text(f"{id}.h{i}", t(clock(when * 1000), "dim"), wrap="none", grow=round(starts[i + 1] - at, 4), basis=0) for i, (at, when) in enumerate(hours)]
        return node(f"{id}.axis", "row", text(f"{id}.head", t("Workers", "strong"), grow=5 if self.wide else 1, basis=0),
                    node(f"{id}.hours", "row", *labels, grow=6, basis=0) if self.wide else None,
                    text(f"{id}.now", t("now", "dim"), role="board.number", min={"w": "8ch"}, wrap="none", basis="content") if self.wide else None, gap="md")

    def lane(self, w):
        id, live = f"w:{w['key']}", w.get("state") in (*LIVE, "queued")
        state = "warning" if self.trouble(w) else "accent" if w.get("state") in WORKING else STATE_TONES.get(w.get("state"), "muted")
        words, tone = self.part_in_task(w, [title_of(w)])
        about = [text(f"{id}.d", t(words, tone or "muted"), *self.memory(w), t(self.place_and_model(w), "muted"), truncate="end")] if live else []
        name = node(f"{id}.who", "row", node(f"{id}.i", "avatar" if live else "icon", basis="content",
                                             **({"icon": model_icon(w.get("model")), "status": state} if live else {"name": model_icon(w.get("model"))})),
                    node(f"{id}.c", "col", text(f"{id}.n", t(title_of(w), None if live else "muted"), truncate="end"), *about, grow=1, basis=0),
                    gap="sm", align="center", grow=5, basis=0)
        bar = self.lane_bar(id, w, state)
        return node(id, "row", name, bar if self.wide else None, node(f"{id}.e", "row", self.worked_for(id, w), justify="end", min={"w": "8ch"}, basis="content"),
                    gap="md", align="center", title=capital(self.state_words(w)))

    def lane_bar(self, id, w, state):
        if not w.get("startedAt"):
            return node(f"{id}.b", "row", grow=6, basis=0)
        start = self.timeline_start()
        length = self.now - start
        begin, end = max(start, self.worked_from(w)), max(start, self.worked_until(w))
        parts = [{"value": round((begin - start) / length, 4), "token": "track"},
                 {"value": round(max((end - begin) / length, 0.008), 4), "token": state, "label": f"{clock(begin * 1000)} to {'now' if w.get('state') in WORKING else clock(end * 1000)}"}]
        marks = [{"at": round(at, 4), "tone": "neutral"} for at, _ in self.hours()]
        return node(f"{id}.b", "meter", parts=parts, marks=marks, size="md", role="board.lane.over" if state == "success" else "board.lane", grow=6, basis=0)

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
        return self.item(id, ("clock", "muted"), self.task_words(task), [t(why, tone)], truncate="end")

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
                    text(f"{id}.n", *self.task_words(task), truncate="end", grow=1, basis=0, title=self.task_title(task)), badge, gap="sm", align="center",
                    href=landed[-1].get("pr") if landed else None)

    def decisions(self, state):
        return [d for d in self.data["decision"].values() if d.get("state") == state]

    def decision(self, d):
        id, options, pick = f"ask{d['key']}", d.get("options") or [], d.get("pick") or 0
        lines = [text(f"{id}.q", t(d.get("question", ""), "strong"))]
        recommended = [t("Recommended: ", "success"), t(sentence(options[pick - 1]) + " ")] if 0 < pick <= len(options) else []
        if recommended:
            lines.append(text(f"{id}.pick", *recommended))
        if d.get("gate"):
            lines.append(text(f"{id}.gate", t(f"Only you can decide this: it {GATES.get(d['gate'], 'needs you')}.", "warning")))
        backing = " ".join(filter(None, [capital(sentence(d.get("why"))), self.advice(d)]))
        others = [text(f"{id}.or{i}", t("Or: ", "muted"), t(sentence(option))) for i, option in enumerate(options, 1) if i != pick]
        if backing or others:
            why = [text(f"{id}.why", t(backing, "muted"))] if backing else []
            title = " and ".join(filter(None, ["Why" if backing else None, count(len(others), "other option") if others else None]))
            lines.append(node(f"{id}.more", "section", *why, *others, head=[t(capital(title), "muted")], collapsible=True, collapsed=True))
        return node(id, "card", *lines, tone="warning", icon="question", head=f"{self.project(d['run'])}: decision {d['id'][1:]} for you",
                    meta=f"asked {self.ago(d['at'])}" if d.get("at") else None, **self.half())

    def half(self):
        return {"grow": 1, "basis": 0} if self.wide else {}

    def advised(self, d):
        id = f"ask{d['key']}"
        return node(id, "card", text(f"{id}.q", t(d.get("question", ""))), icon="clock", head=f"{self.project(d['run'])}: decision {d['id'][1:]}",
                    meta="Fable and Neon are looking at it", **self.half())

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
        return "".join(f" · {fact}" for fact in facts if fact)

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
        history = host.get("history") or []
        size = max(1, len(history) // POINTS_IN_A_SMALL_TREND)
        trend = [{"value": round(100 * sum(part) / len(part))} for part in (list(map(lambda v: v or 0, history[i:i + size])) for i in range(0, len(history), size))]
        one_line = self.cols >= ROOM_FOR_EVERY_BAR
        icon = node(f"{id}.i", "icon", name=self.machine_icon(key), tone="error" if tone == "error" else "muted", basis="content")
        name = text(f"{id}.n", t(host["name"]), truncate="end", grow=1, basis=0)
        work = text(f"{id}.w", t(workers, tone), role="board.number", min={"w": "9ch"}, wrap="none", basis="content")
        warning = text(f"{id}.f", t(", ".join(full), "warning"), wrap="none", basis="content") if full else None
        battery = self.small_battery(f"{id}.b", key) if host.get("online") else None
        size = {"basis": "16ch"} if one_line else {"grow": 1, "basis": 0}
        spark = node(f"{id}.s", "chart", kind="spark", series=trend, min=0, max=100, **size) if trend and host.get("online") else None
        if one_line:
            return node(id, "row", icon, name, warning, battery, spark, work, gap="md", align="center")
        readings = node(f"{id}.r", "row", battery, warning, spark, gap="md", align="center") if battery or warning or spark else None
        return node(id, "row", icon, node(f"{id}.c", "col", node(f"{id}.h", "row", name, work, gap="md", align="center"), readings, gap="xs", grow=1, basis=0),
                    gap="md", align="start")

    def battery(self, key):
        reading = self.data.get("battery", {}).get(key)
        return reading if reading and self.seconds_since(reading["at"]) < BATTERY_OLD_AFTER else None

    def small_battery(self, id, key):
        battery = self.battery(key)
        if not battery:
            return None
        level, power, tone = f"{battery['level']:.0%}", battery["power"], battery_tone(battery)
        # an icon without a name keeps its place empty, so that the numbers of all machines stay in one column
        sign = node(f"{id}.s", "icon", name=POWER_ICONS.get(power, ""), tone=tone or "muted", basis="content")
        return node(id, "row", battery_picture(f"{id}.p", battery), text(f"{id}.l", t(level, tone or "muted"), role="board.number", min={"w": "4ch"}, wrap="none"), sign,
                    gap="sm", align="center", basis="content", title=f"Battery {level}" + (f", {power}" if power else ""))

    def machine_icon(self, key):
        return "monitor" if key == "air" else "laptop"

    def machine(self, key):
        host, here = self.hosts[key], self.workers_on(key)
        frame = {"head": [t(host["name"], "strong")], "icon": self.machine_icon(key), **self.half()}
        if not host.get("online"):
            return self.offline_machine(key, host, here, frame)
        details = {"ram": f"{host['ramGB']:.0f} GB" if host.get("ramGB") else "", "disk": f"{host['freeGB']:.0f} GB free" if host.get("freeGB") is not None else ""}
        bars = [self.bar(f"{key}.{field}", icon, label, host.get(field), details[field])
                for field, icon, label in (("ram", "layers", "RAM"), ("disk", "database", "Disk"))]
        bars.append(self.battery_bar(f"{key}.battery", key))
        team = node(f"{key}.team", "col", *[self.machine_worker(key, w) for w in here], gap="sm") if here else None
        return node(key, "card", self.cpu_chart(key, host), node(f"{key}.bars", "col", *bars, gap="sm"), team,
                    meta=count(len(here), "worker") if here else "free", **frame)

    def offline_machine(self, key, host, here, frame):
        seen = host.get("at")
        lines = [text(f"{key}.off", t(f"Last seen at {clock(seen)}. Overdrive keeps trying to reach it.", "muted"))] if seen else []
        # however old it is: an empty battery may be why the machine is offline
        battery = self.data.get("battery", {}).get(key)
        if battery:
            lines.append(text(f"{key}.battery", t(f"Battery at {clock(battery['at'])}: {', '.join(filter(None, (format(battery['level'], '.0%'), battery['power'])))}.", "muted")))
        if here:
            lines.append(text(f"{key}.on", t(f"{count(len(here), 'worker')} there: {', '.join(map(title_of, here))}")))
        return node(key, "card", *lines, tone="error" if seen else None,
                    meta=f"offline for {span(self.seconds_since(seen))}" if seen else "not connected yet", **frame)

    def bar(self, id, icon, label, value, detail):
        return self.bar_row(id, node(f"{id}.i", "icon", name=icon, tone="muted", basis="content"), label, value,
                            text(f"{id}.d", t(detail, "muted"), wrap="none", min={"w": "11ch"}), thresholds={"warn": 0.75, "bad": 0.9})

    def bar_row(self, id, picture, label, value, detail, **color):
        known = value is not None
        return node(id, "row", picture, text(f"{id}.l", t(label), min={"w": "6ch"}),
                    node(f"{id}.m", "meter", value=round(value, 2) if known else None, size="md", label=f"{value:.0%}" if known else "–", grow=1,
                         role="board.share", **color),
                    detail, gap="sm", align="center")

    def battery_bar(self, id, key):
        battery = self.battery(key)
        if not battery:
            return None
        power, tone = battery["power"], battery_tone(battery)
        sign = node(f"{id}.s", "icon", name=POWER_ICONS[power], tone=tone or "muted", basis="content") if power in POWER_ICONS else None
        detail = node(f"{id}.d", "row", sign, text(f"{id}.w", t(power or "", tone or "muted"), wrap="none"), gap="xs", align="center", min={"w": "11ch"})
        return self.bar_row(id, battery_picture(f"{id}.i", battery), "Battery", battery["level"], detail, tone=tone)

    def cpu_minutes(self):
        """The first minute that the CPU charts show, and the minutes in one point. All machines share one scale."""
        known = [min(minutes) for key, minutes in self.data["cpu"].items() if key in self.hosts and minutes]
        first = max(min(known, default=math.inf), int((self.now - RANGES[self.range][4]) // 60))
        return first, max(1, math.ceil((self.now / 60 - first) / POINTS_IN_A_CPU_LINE)) if known else 1

    def cpu_chart(self, key, host):
        """A value that rises and falls: a line. A gap is a time without readings."""
        first, step = self.cpu_minutes()
        if self.now / 60 - first < ENOUGH_MINUTES_OF_CPU:
            return self.cpu_of_two_minutes(key, host)
        points = [[] for _ in range(first // step, int(self.now / 60) // step + 1)]
        for minute, cpu in self.data["cpu"].get(key, {}).items():
            if first <= minute <= self.now / 60:
                points[minute // step - first // step].append(cpu)
        values = [round(100 * sum(part) / len(part)) if part else None for part in points]
        load = round(100 * (host.get("cpu") or 0))
        cores = f"  {count(host['cores'], 'core')}" if host.get("cores") else ""
        chart = node(f"{key}.chart", "chart", kind="line", size="md", series=values, min=0, max=100, unit="%",
                     token="error" if load >= 90 else "warning" if load >= 75 else "accent",
                     labels=[clock(first * 60000), *[""] * (len(values) - 2), "now"], aria=f"CPU use since {clock(first * 60000)}")
        return node(f"{key}.load", "col", text(f"{key}.cpu", t("CPU"), t(cores, "muted")), chart, gap="sm")

    def cpu_of_two_minutes(self, key, host):
        history = [round(100 * (sample or 0)) for sample in host.get("history") or []]
        cores = f"  {count(host['cores'], 'core')}" if host.get("cores") else ""
        head = text(f"{key}.cpu", t("CPU"), t(cores, "muted"))
        if len(history) < 2:
            return node(f"{key}.load", "col", head, text(f"{key}.quiet", t("No reading yet.", "muted")), gap="sm")
        oldest, load = span(len(history) * SECONDS_PER_HISTORY_SAMPLE), history[-1]
        chart = node(f"{key}.chart", "chart", kind="line", size="md", series=history, min=0, max=100, unit="%",
                     token="error" if load >= 90 else "warning" if load >= 75 else "accent", labels=[f"{oldest} ago", *[""] * (len(history) - 2), "now"],
                     aria=f"CPU use over the last {oldest}")
        return node(f"{key}.load", "col", head, chart, gap="sm")

    def machine_worker(self, key, w):
        id, trouble = f"{key}.w:{w['key']}", self.trouble(w)
        return node(id, "row", node(f"{id}.i", "icon", name=model_icon(w.get("model")), basis="content"),
                    text(f"{id}.n", t(title_of(w)), truncate="end", grow=1, basis=0),
                    text(f"{id}.s", t(trouble or self.state_words(w), "warning" if trouble else "muted"), wrap="none", basis="content"),
                    gap="sm", align="center")

    def devices(self):
        cards = [self.machine(key) for key in self.hosts]
        use = [self.workers_over_time(), self.time_by_machine(), self.cleanup()]
        known = self.now - self.used_from()
        since = text("devices.scope", t(f"since {clock(self.used_from() * 1000)}", "muted"), wrap="none", basis="content") if known < RANGES[self.range][4] else None
        head = text("devices.head", t(RANGES[self.range][3], "title"), wrap="none", grow=1)
        bar = node("devices.bar", "row", head, since, node("devices.key", "kbd", keys=["r"], basis="content") if self.wide else None, self.range_control(),
                   gap="md", align="center", wrap=not self.wide or None)
        return [bar, node("machines", "row" if self.wide else "col", *cards, gap="md", align="stretch" if self.wide else None, role="board.rise"),
                node("use", "row" if self.wide else "col", *use, gap="charts" if self.wide else "lg", align="start" if self.wide else None, role="board.rise2")]

    def range_control(self):
        items = [{"id": id, "label": words if self.wide else short, "title": "Press r for the next range, R for the one before"}
                 for id, (words, short, *_) in RANGES.items()]
        return node("range", "tabs", variant="segmented", active=self.range, items=items, basis="content")

    def used_from(self):
        """The Devices tab shows the range that the owner picked, or less when the runs are younger."""
        return max(self.timeline_start(), self.now - RANGES[self.range][4])

    def workers_that_ran(self):
        start = self.used_from()
        return [(w["host"], max(start, self.worked_from(w)), self.worked_until(w)) for w in self.workers.values()
                if w.get("startedAt") and w.get("host") in self.hosts and w.get("role") != ORCHESTRATOR and self.worked_until(w) > start]

    def workers_over_time(self):
        """An amount in each period, and where: stacked bars."""
        ran = self.workers_that_ran()
        if not ran:
            return None
        starts, step, every = self.steps(self.used_from())
        series = [{"label": self.host_name(key), "values": [self.average_workers(ran, key, at, step) for at in starts]}
                  for key in self.hosts]
        chart = node("busy.c", "chart", kind="bars", stacked=True, size="md", unit="workers", labels=clock_labels(starts, step, every, self.now), series=series)
        part = titled("busy.time", "Workers", f"on average, every {span(step).replace(' 00m', '')}", chart, 5 if self.cols >= ROOM_FOR_EVERY_BAR else 4, self.wide)
        return with_cards(part, starts, stacked_cards(series, starts, step, self.now, lambda value: f"{value:.1f}", lambda _: "workers on average", "No worker was running"))

    def average_workers(self, ran, key, start, step):
        """A worker that takes over from another one within a bar counts for its own part of the time."""
        stop = min(start + step, self.now)
        worked = sum(max(0, min(end, stop) - max(begin, start)) for host, begin, end in ran if host == key)
        return round(worked / max(1, stop - start), 1)

    def time_by_machine(self):
        """Parts of a whole: a donut."""
        hours = {key: sum(end - begin for host, begin, end in self.workers_that_ran() if host == key) / 3600 for key in self.hosts}
        whole = sum(hours.values())
        if not whole:
            return None
        most = max(hours, key=hours.get)
        series = [{"label": self.host_name(key), "value": round(spent, 1), "title": f"{self.host_name(key)}: {span(spent * 3600)}"} for key, spent in hours.items()]
        chart = node("spent.time.c", "chart", kind="donut", size="md", unit="h", series=series, total=f"{hours[most] / whole:.0%}", caption=self.host_name(most))
        return titled("spent.time", "Work time", "hours of all workers", chart, 4 if self.cols >= ROOM_FOR_EVERY_BAR else 5, self.wide)

    def cleanup(self):
        """What the workers started or made, and what is still there."""
        owned = list(self.data["owned"].values())
        if not owned:
            return None
        open_ones, removed = [o for o in owned if o.get("state") == "open"], sum(o.get("state") == "removed" for o in owned)
        kept = {}
        for o in owned:
            if o.get("state") == "kept":
                kept.setdefault((o.get("kind"), o.get("host"), o.get("note") or "no reason given"), []).append(str(o.get("ref")))
        kept_ones = sum(map(len, kept.values()))
        parts = [{"value": n / len(owned), "token": token, "label": f"{n} {words}"}
                 for n, token, words in ((len(open_ones), "accent", "in use"), (kept_ones, "warning", "kept"), (removed, "muted", "removed")) if n]
        lines = [node("cleanup.m", "meter", parts=parts, size="lg")]
        if open_ones:
            lines.append(self.cleanup_line("open", "accent", f"{self.things(o.get('kind') for o in open_ones)} in use", "removed when their task ends"))
        for i, ((kind, host, note), refs) in enumerate(kept.items()):
            where = f" on {self.host_name(host)}" if host else ""
            lines.append(self.cleanup_line(f"kept{i}", "warning", f"{self.things([kind] * len(refs))} kept{where}", note, "\n".join(refs)))
        if removed:
            lines.append(self.cleanup_line("removed", "muted", f"{removed} removed", None))
        return titled("cleanup", "Cleanup", "what the workers started or made", node("cleanup.rows", "col", *lines, gap="md"), 4, self.wide)

    def things(self, kinds):
        kinds = list(kinds)
        return ", ".join(count(kinds.count(kind), *OWNED_WORDS.get(kind, ("other thing",))) for kind in dict.fromkeys(kinds))

    def cleanup_line(self, id, tone, words, why, title=None):
        id = f"cleanup.{id}"
        return node(id, "row", text(f"{id}.dot", t("●", tone), basis="content", wrap="none"),
                    text(f"{id}.w", t(words), t(f"  {why}" if why else "", "muted"), grow=1, basis=0), gap="sm", title=title)

    def models(self):
        return ModelsTab(self).body()

    def side_by_side(self, id, *cards):
        return node(id, "row" if self.wide else "col", *cards, gap="md", align="stretch" if self.wide else None)

    def worker_title(self, key):
        worker = self.workers.get(key)
        return title_of(worker) if worker else key.rpartition("/")[2]

    def replies_in_a_row(self):
        """The newest replies first. Replies that a worker got from one model without a break share a row."""
        rows = []
        for r in reversed(self.replies):
            if rows and (rows[-1][0]["worker"], rows[-1][0]["model"]) == (r["worker"], r["model"]):
                rows[-1].append(r)
            elif len(rows) == LATEST_REPLIES:
                break
            else:
                rows.append([r])
        return rows

    def limits_by_provider(self):
        by_provider = {provider: [] for provider in PROVIDERS}
        for item in self.limits():
            if item.get("used") is not None:
                by_provider.setdefault(item["provider"], []).append(item)
        return {provider: items for provider, items in by_provider.items() if items}

    @staticmethod
    def name_spans(name, in_use):
        return [{**t(name, "strong"), "fx": "shimmer"}, t("  in use", "accent")] if in_use else [t(name, "strong")]

    def how_it_is_going(self, items):
        fullest = max(item["used"] for item in items)
        if fullest >= CLAUDE_HOLD:
            return "Nearly used up", "error"
        if fullest >= 0.75:
            return "Running low", "warning"
        if max(self.projected_use(item) or 0 for item in items) >= CLAUDE_HOLD:
            return "Going fast", "warning"
        return "Plenty left", "success"

    def passed(self, item):
        """How much of the time until the reset is over, from 0 to 1."""
        whole, resets = item.get("spanMs") or (MONTH_MS if item["id"] == "monthly" else None), item.get("resetsAt")
        return 1 - (resets - self.now * 1000) / whole if whole and resets else None

    def projected_use(self, item):
        passed = self.passed(item)
        enough_to_judge = passed is not None and 0.1 < passed <= 1
        return item["used"] / passed if enough_to_judge else None

    def log(self):
        self.counted = [event for event in self.data["events"] if event["type"] not in EVENTS_THAT_SAY_NOTHING_NEW]
        side = [*self.night_decisions(), *self.finished_requests()]
        if not self.wide:
            return [self.log_charts(), self.code_health(), self.activity(), *side]
        size = {"grow": 2, "basis": 0}
        return [self.log_charts(), self.code_health(),
                node("wide", "row", self.activity(grow=3, basis=0), node("side", "col", *side, gap="lg", **size) if side else None,
                     gap="charts", align="start", role="board.rise3")]

    def log_charts(self):
        charts = [chart for chart in (self.what_happened(), self.checks_passed(), self.tasks_over_time()) if chart]
        return node("log.charts", "row" if self.wide else "col", *charts, gap="charts" if self.wide else "lg",
                    align="start" if self.wide else None, role="board.rise") if charts else None

    def steps(self, start):
        """The bars from a time until now: when each starts, how long it is, and the time between two labels."""
        start = min(start, self.now)
        length = self.now - start
        step, every = next(((step, every) for limit, step, every in POINTS if length <= limit), POINTS[-1][1:])
        step *= 1 if self.cols >= ROOM_FOR_EVERY_BAR else 2
        while length / every > (6 if self.cols >= ROOM_FOR_EVERY_BAR else 3):
            every *= 2
        first = int(start // step)
        return [(first + i) * step for i in range(int(self.now // step) - first + 1)], step, every

    def what_happened(self):
        """An amount in each period, by kind: stacked bars."""
        times = [(to_ms(event["ts"]) / 1000, EVENT_KINDS.get(event["type"], "work")) for event in self.counted]
        times = [(at, kind) for at, kind in times if self.now - at <= LONGEST_TIMELINE]
        if not times:
            return None
        starts, step, every = self.steps(min(at for at, _ in times))
        series = []
        for id, (label, token) in KINDS_OF_EVENTS.items():
            values = [0] * len(starts)
            for at, kind in times:
                if kind == id:
                    values[max(0, min(int((at - starts[0]) // step), len(starts) - 1))] += 1
            series.append({"label": label, "values": values, **({"token": token} if token else {})})
        chart = node("happened.c", "chart", kind="bars", stacked=True, size="md", labels=clock_labels(starts, step, every, self.now), series=series)
        part = titled("happened", "What happened", f"events every {span(step).replace(' 00m', '')}", chart, 5, self.wide)
        return with_cards(part, starts, stacked_cards(series, starts, step, self.now, str, lambda whole: "event" if whole == 1 else "events", "Nothing happened"))

    def checks_passed(self):
        """Parts of a whole: a donut."""
        tones = [tone for name in self.checked_work() for _, tone in self.health_checks(name)]
        if not tones:
            return None
        passed = tones.count("success")
        series = [{"label": "Passed", "value": passed, "token": "success"}, {"label": "To fix or redo", "value": tones.count("warning"), "token": "warning"},
                  {"label": "Not checked yet", "value": tones.count("muted"), "token": "muted"}]
        chart = node("checks.c", "chart", kind="donut", size="md", series=series, total=f"{passed / len(tones):.0%}", caption="passed")
        return titled("checks", "Checks", "of the latest work", chart, 4, self.wide)

    def tasks_over_time(self):
        """Two values that rise, and the gap between them: lines."""
        tasks = [r for r in self.data["request"].values() if r.get("state") != "dropped" and r.get("at")]
        if not tasks:
            return None
        asked = [to_ms(r["at"]) / 1000 for r in tasks]
        done = [to_ms(r["doneAt"]) / 1000 for r in tasks if r.get("state") == "done" and r.get("doneAt")]
        starts, step, _ = self.steps(max(min(asked), self.now - LONGEST_TIMELINE))
        ends = [min(start + step, self.now) for start in starts]
        series = [{"label": label, "values": [sum(at <= end for at in times) for end in ends], "token": token}
                  for label, times, token in (("Asked", asked, "muted"), ("Finished", done, "success"))]
        chart = node("tasks.time.c", "chart", kind="line", size="md", min=0, max=len(tasks), series=series,
                     labels=[clock(starts[0] * 1000), *[""] * (len(starts) - 2), "now"])
        return titled("tasks.time", "Tasks", f"{len(done)} finished of {len(tasks)}", chart, 4, self.wide)

    def activity(self, **size):
        items = [{"id": id, "label": label, "title": "Press f for the next, F for the one before"} for id, label in SHOWN_EVENTS.items()]
        pick = node("show", "tabs", variant="segmented", active=self.show, items=items, basis="content")
        head = node("news.bar", "row", text("news.head", t("Activity", "title"), basis="content", wrap="none", **({"grow": 1} if self.wide else {})),
                    node("news.key", "kbd", keys=["f"], basis="content") if self.wide else None, pick, gap="md", align="center", wrap=not self.wide or None)
        return node("news", "col", head, *self.event_rows(), gap="sm", **size)

    def checked_work(self):
        checked = {**self.data["gate"], **self.data["verdict"], **self.data["live"]}
        return sorted((name for name in checked if self.workers.get(name, {}).get("role", "worker") == "worker"),
                      key=lambda name: to_ms(checked[name].get("at") or 0), reverse=True)

    def code_health(self):
        checks = [(name, self.health_checks(name)) for name in self.checked_work()]
        patterns = [p for p in self.data["pattern"].values() if p.get("state") == "open"]
        if not checks and not patterns:
            return None
        recent, older = checks[:UNFOLDED_HEALTH_ROWS], checks[UNFOLDED_HEALTH_ROWS:]
        rest = node("health.older", "section", *(self.health_row(*check) for check in older), head=[t(f"{len(older)} older", "muted")],
                    collapsible=True, collapsed=True) if older else None
        size = (lambda grow: {"grow": grow, "basis": 0}) if self.wide else lambda grow: {}
        health = node("health", "col", text("health.head", t("Code health", "title")), *(self.health_row(*check) for check in recent), rest,
                      gap="md", **size(3)) if checks else None
        return node("quality", "row" if self.wide else "col", health, self.pattern_list(patterns, **size(2)),
                    gap="charts" if self.wide else "lg", align="start" if self.wide else None, role="board.rise2")

    def pattern_list(self, patterns, **size):
        if not patterns:
            return None
        shown, rest = patterns[:UNFOLDED_PATTERNS], patterns[UNFOLDED_PATTERNS:]
        more = node("patterns.more", "section", *map(self.pattern, rest), head=[t(f"{len(rest)} more", "muted")], collapsible=True, collapsed=True) if rest else None
        return node("patterns", "col", text("patterns.head", t("Bad patterns", "title"), t(f"  {len(patterns)} to fix", "warning")),
                    *map(self.pattern, shown), more, gap="sm", **size)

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

    def health_row(self, name, checked):
        """All four checks stay visible at every width. Hovering a check shows its words."""
        id, title = f"health:{name}", title_of(self.workers.get(name) or {"name": name.partition("/")[2]})
        marks = [node(f"{id}.{label}", "row", node(f"{id}.{label}.i", "icon", name=CHECK_ICONS[tone], tone=tone, basis="content"),
                      text(f"{id}.{label}.t", t(label, "muted" if tone == "muted" else None), wrap="none", basis="content"),
                      gap="xs", align="center", basis="content", min={"w": "9ch"} if self.wide else None, title=capital(words))
                 for label, (words, tone) in zip(CHECK_NAMES, checked)]
        problems = [words for words, tone in checked if tone == "warning"]
        problem = text(f"{id}.p", t(capital(", ".join(problems)), "warning")) if problems else None
        if self.wide:
            line = node(f"{id}.c", "row", text(f"{id}.n", t(title, "strong"), truncate="end", grow=1, basis=0, title=title), *marks, gap="md", align="center")
            return node(id, "col", line, problem, gap="xs")
        return node(id, "col", text(f"{id}.n", t(title, "strong"), lines=2), node(f"{id}.c", "row", *marks, gap="lg", wrap=True), problem, gap="xs")

    def pattern(self, p):
        id, where = f"pattern{p['key']}", p.get("where", "")
        file = [t(f"  {os.path.basename(where)}", "muted")] if self.cols >= ROOM_FOR_EVERY_BAR else []
        return node(id, "section", text(f"{id}.where", t(where, "path"), truncate="middle", title=where), text(f"{id}.why", t(capital(sentence(p.get("why"))), "muted")),
                    text(f"{id}.fix", t("Fix: ", "strong"), t(sentence(p["fix"]))) if p.get("fix") else None,
                    head=[t(capital(p.get("name", ""))), *file], collapsible=True, collapsed=True)

    def event_rows(self):
        rows, day = [], None
        events = [event for event in reversed(self.counted) if self.show in ("all", EVENT_KINDS.get(event["type"], "work"))][:EVENTS_LISTED]
        for event in events:
            id, when = f"e{event['run']}/{event['seq']}", datetime.datetime.fromtimestamp(to_ms(event["ts"]) / 1000)
            if day and when.date() != day:
                rows.append(node(f"before.{id}", "rule", label=[t(when.strftime("%A, %d %B"), "muted")]))
            day = when.date()
            rows.append(self.event_row(id, event, when))
        unfolded = UNFOLDED_EVENTS_WIDE if self.wide else UNFOLDED_EVENTS_NARROW
        if len(rows) > unfolded:
            older = node("news.older", "section", *rows[unfolded:], head=[t(f"{len(rows) - unfolded} older", "muted")], collapsible=True, collapsed=True)
            rows = [*rows[:unfolded], older]
        return rows or [text("news.none", t("Nothing yet." if self.show == "all" else "Nothing of this kind yet.", "muted"))]

    def event_row(self, id, event, when):
        """One line on a wide pane. Hovering shows the project and all the words."""
        icon, tone = EVENT_ICONS.get(event["type"], PLAIN_EVENT_ICON)
        about, words = self.about_whom(COMMIT.sub("", event["text"]), event["run"])
        everything = f"{self.project(event['run'])}: {event['text']}"
        time_of_day = text(f"{id}.t", t(f"{when:%H:%M}", "muted mono"), basis="content", wrap="none")
        mark = node(f"{id}.i", "icon", name=icon, tone=tone, basis="content")
        if self.wide:
            said = [text(f"{id}.w", t(about, "strong"), truncate="end", grow=1, basis=0)] if about else []
            return node(id, "row", time_of_day, mark, *said, text(f"{id}.x", t(words, "muted" if about else None), truncate="end", grow=1, basis=0),
                        gap="md", align="center", title=everything)
        lines = [text(f"{id}.w", t(about, "strong"), truncate="end") if about else None, text(f"{id}.x", t(words, "muted" if about else None), lines=2)]
        return node(id, "row", time_of_day, mark, node(f"{id}.c", "col", *lines, grow=1, basis=0), gap="sm", align="start", title=everything)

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
        rows = [node(f"done{r['key']}", "col", node(f"done{r['key']}.h", "row", text(f"done{r['key']}.1", *self.task_words(r), truncate="end", grow=1, basis=0, title=self.task_title(r))),
                     text(f"done{r['key']}.2", t(r["proof"], "muted"), lines=2, title=r["proof"]) if r.get("proof") else None, gap="xs") for r in done]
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


class ModelsTab:
    """The limits, and what the models wrote in the range that the owner picked."""

    def __init__(self, view):
        self.v, self.range, self.wide, self.replies, self.now = view, view.range, view.wide, view.replies, view.now
        self.times = [r["t"] / 1000 for r in self.replies]
        self.missing = view.data.get("repliesMissing")
        _, _, self.before, self.last, self.span = RANGES[self.range]
        self.history = self.now - self.times[0] if self.times else 0
        self.shown = min(self.span, self.history)
        self.step, self.label_step = next(((step, label_step) for limit, step, label_step in POINTS if self.shown <= limit), POINTS[-1][1:])
        self.in_range = self.between(self.shown, 0)
        self.by_model = {}
        for r in self.in_range:
            self.by_model.setdefault(name_of(r["model"]), []).append(r)
        self.in_use = {name_of(model) for model in view.in_use}
        self.names = sorted(set(self.by_model) | self.in_use, key=lambda name: (-sum(map(tokens_used, self.by_model.get(name, []))), name))
        self.first_step = int((self.now - self.shown) // self.step)
        self.bars = int(self.now // self.step) - self.first_step + 1
        used = {name_of(id): sum(m.get(kind) or 0 for kind in ("input", "output", "cached")) for id, m in view.data["model"].items()}
        # Tern colors a chart by position, so every chart lists the models in this order, which does not depend on the range
        self.all_models = sorted({*used, *map(name_of, {r["model"] for r in self.replies})}, key=lambda name: (-used.get(name, 0), name))

    def between(self, older, newer):
        return self.replies[bisect.bisect_left(self.times, self.now - older):bisect.bisect_right(self.times, self.now - newer)]

    def in_steps(self, name, step=1):
        """The replies of a model, sorted into the bars of the chart, or into points of several bars."""
        parts = [[] for _ in range(-(-self.bars // step))]
        for r in self.by_model.get(name, []):
            parts[min(max(int(r["t"] / 1000 // self.step) - self.first_step, 0), self.bars - 1) // step].append(r)
        return parts

    def sums(self, replies):
        timed = [r for r in replies if r.get("ttft") and (r.get("ms") or 0) - r["ttft"] >= ENOUGH_MS_FOR_A_SPEED]
        ms, first = sum(r["ms"] - r["ttft"] for r in timed), [r["ttft"] for r in replies if r.get("ttft")]
        return {"used": sum(map(tokens_used, replies)), "cached": sum(map(tokens_from_cache, replies)),
                "written": sum(map(tokens_written, replies)), "value": sum((r.get("usage") or {}).get("cost") or 0 for r in replies), "replies": len(replies),
                "speed": 1000 * sum(map(tokens_written, timed)) / ms if ms else None, "first": sum(first) / len(first) / 1000 if first else None,
                "errors": sum(bool(r.get("error")) for r in replies)}

    def limits(self):
        v = self.v
        read_at = (v.data["limits"].get("all") or {}).get("at")
        old = read_at and v.seconds_since(read_at) >= LIMITS_OLD_AFTER
        cards = [self.provider_card(p, items) for p, items in v.limits_by_provider().items()]
        return [text("limits.old", t(f"Limits last read {v.ago(read_at)}", "warning")) if old else None,
                v.side_by_side("limits", *cards) if cards else text("limits.none", t("No reading yet.", "muted"))]

    def provider_card(self, provider, items):
        v, id = self.v, f"p:{provider}"
        name, icon = provider_look(provider)
        words, tone = v.how_it_is_going(items)
        shortest_first = sorted(items, key=lambda item: item.get("spanMs") or math.inf)
        in_use = provider in {PROVIDER_OF.get(model) for model in v.in_use}
        size = {"grow": len(items), "basis": 0, "min": {"w": "34ch"}} if self.wide else {}
        return node(id, "card", node(f"{id}.state", "badge", text=words, tone=tone),
                    node(f"{id}.windows", "row" if self.wide else "col", *map(self.limit, shortest_first), gap="lg", align="start" if self.wide else None),
                    icon=icon, head=View.name_spans(name, in_use), end=f"{id}.state", tone="error" if tone == "error" else None, role="board.rise", **size)

    def limit(self, item):
        v = self.v
        id, used, claude = f"l:{item['provider']}:{item['id']}", item["used"], item["provider"] == "anthropic"
        name = capital(WINDOW_NAMES.get(item["id"], item.get("label") or item["id"]))
        passed, projected = v.passed(item), v.projected_use(item) or 0
        level = "error" if used >= CLAUDE_HOLD else "warning" if used >= 0.75 or projected >= CLAUDE_HOLD else None
        marks = [{"at": round(min(max(passed, 0), 1), 3), "tone": "warning", "title": v.resets(item)}] if passed is not None else None
        left = text(f"{id}.l", t(f"{max(0, 1 - used):.0%}", f"strong {level}" if level else "strong"), t(" left", "muted"), role="board.left", basis="content")
        meter = node(f"{id}.m", "meter", value=used, size="md", thresholds={"warn": 0.75, "bad": CLAUDE_HOLD}, marks=marks)
        pace = self.pace(item, claude)
        if self.wide:
            return node(id, "col", text(f"{id}.n", t(name, "muted"), truncate="end"), left, meter, pace, gap="sm", grow=1, basis=0)
        return node(id, "col", text(f"{id}.n", t(name, "muted"), truncate="end"),
                    node(f"{id}.r", "row", left, pace, gap="md", align="baseline", justify="between"), meter, gap="sm")

    def pace(self, item, claude):
        v = self.v
        id, used, projected = f"l:{item['provider']}:{item['id']}.p", item["used"], v.projected_use(item)
        stops_at = CLAUDE_HOLD if claude else 1
        if claude and used >= stops_at:
            return text(id, t(f"paused, {v.resets(item)}", "warning"))
        if used >= 1:
            return text(id, t(f"used up, {v.resets(item)}", "error"))
        if projected is None:
            return text(id, t("just started", "dim"))
        if projected >= stops_at:
            seconds = item["spanMs"] / 1000 * (stops_at - used) / projected
            return text(id, t(f"{'pauses' if claude else 'runs out'} in {span(seconds)}", "warning"))
        return text(id, t(f"on pace for {min(projected, 9.99):.0%}", "warning" if projected >= CLAUDE_HOLD else "muted"))

    def day_and_clock(self, at):
        yesterday = datetime.date.fromtimestamp(at) < datetime.date.fromtimestamp(self.now)
        return f"{'yesterday ' if yesterday else ''}{clock(at * 1000)}"

    def scope(self):
        words = [f"since {self.day_and_clock(self.times[0])}"] if self.times and self.history < self.span else []
        words += ["this Mac only"] if self.missing else []
        why = "The replies of workers on other machines are not in these numbers. The limits count every machine." if self.missing else None
        return text("activity.scope", t(", ".join(words), "muted"), wrap="none", basis="content", title=why) if words else None

    def figures(self):
        now, before = self.sums(self.in_range), self.sums(self.between(2 * self.span, self.span))
        comparable = self.history >= 2 * self.span
        def sub(words):
            return f"{words} {self.before}" if comparable else "\u00a0"
        cached = f"{now['cached'] / now['used']:.0%} cached" if now["used"] else ""
        total_sub = ", ".join(words for words in (cached, sub(short_number(before["used"])).strip()) if words) or "\u00a0"
        items = [{"label": "Total tokens", "value": short_number(now["used"]), "sub": total_sub},
                 {"label": "Written", "value": short_number(now["written"]), "sub": sub(short_number(before["written"]))},
                 {"label": "Replies", "value": f"{now['replies']:,}", "sub": sub(f"{before['replies']:,}")},
                 {"label": "Value at API prices", "value": f"${now['value']:,.2f}", "sub": sub(f"${before['value']:,.2f}")}]
        return node("figures", "stats", items=items, basis="content")

    def toolbar(self):
        key, gap = node("range.key", "kbd", keys=["r"], basis="content"), node("activity.gap", "row", grow=1)
        if self.v.cols >= ROOM_FOR_EVERY_BAR:
            return node("activity.bar", "row", self.figures(), gap, self.scope(), key, self.v.range_control(), gap="md", align="center", role="board.rise2")
        return node("activity.bar", "col", node("activity.pick", "row", key if self.wide else None, self.v.range_control(), gap, self.scope(), gap="md", align="center"), self.figures(), gap="lg", role="board.rise2")

    def charts(self):
        if not self.in_range:
            return node("activity.none", "empty", variant="inline", text=f"No model has answered in the {self.last.lower()}.")
        shares = [self.tokens_by_model(), self.tokens_by_worker()]
        if self.wide:
            shares = [node("charts.shares", "row", *shares, gap="charts", align="start", grow=RIGHT_SHARE, basis=0)]
        return node(f"charts:{self.range}", "row" if self.wide else "col", self.tokens_over_time(), *shares,
                    gap="charts" if self.wide else "lg", align="start" if self.wide else None, role="board.rise2")

    def starts(self, step):
        return [(self.first_step + i) * self.step for i in range(0, self.bars, step)]

    def time_labels(self, step, most):
        every = self.label_step
        while self.shown / every > most:
            every *= 2
        return clock_labels(self.starts(step), step * self.step, every, self.now)

    def tokens_over_time(self):
        """An amount in each period, and which model used it: stacked bars."""
        roomy = self.v.cols >= ROOM_FOR_EVERY_BAR
        step = 1 if roomy else 2
        series = [{"label": name, "values": [sum(map(tokens_used, replies)) for replies in self.in_steps(name, step)]} for name in self.all_models]
        chart = node(f"tokens:{self.range}.c", "chart", kind="bars", stacked=True, size="lg" if self.wide else "md", unit="tokens",
                     labels=self.time_labels(step, 6 if roomy else 3), series=series)
        part = titled("tokens", "Total tokens", "every " + span(self.step * step).replace(" 00m", ""), chart, LEFT_SHARE, self.wide)
        starts = self.starts(step)
        return with_cards(part, starts, stacked_cards(series, starts, step * self.step, self.now, short_number, lambda _: "tokens", "No tokens"))

    def tokens_by_model(self):
        """Parts of a whole: a donut."""
        used = {name: sum(map(tokens_used, self.by_model.get(name, []))) for name in self.all_models}
        whole = sum(used.values())
        if not whole:
            return None
        series = [{"label": name, "value": used[name]} for name in self.all_models]
        size = "lg" if self.v.cols >= ROOM_FOR_EVERY_BAR else "sm" if self.wide else "md"
        chart = node("share.c", "chart", role="board.whole", kind="donut", size=size, series=series, total=short_number(whole), caption="tokens")
        return titled("share", "Tokens by model", self.last.lower(), chart, 3 if self.v.cols >= ROOM_FOR_EVERY_BAR else 4, self.wide)

    def tokens_by_worker(self):
        """Which work uses the most: a ranking, in the colors of the models."""
        by_worker = {}
        for r in self.in_range:
            models = by_worker.setdefault(r["worker"], {})
            models[name_of(r["model"])] = models.get(name_of(r["model"]), 0) + tokens_used(r)
        ranked = sorted(((sum(models.values()), worker, models) for worker, models in by_worker.items() if any(models.values())), key=lambda one: (-one[0], one[1]))
        if not ranked:
            return None
        most = ranked[0][0]
        rows = [self.ranked_worker(worker, models, used, most) for used, worker, models in ranked[:WORKERS_RANKED]]
        others = ranked[WORKERS_RANKED:]
        if others:
            rows.append(node("rank.others", "row", text("rank.others.n", t(count(len(others), "other worker"), "muted"), grow=1, basis=0),
                             text("rank.others.v", t(short_number(sum(used for used, _, _ in others)), "muted"), role="board.number", wrap="none", basis="content"), gap="md"))
        return titled("rank", "Tokens by worker", self.last.lower(), node("rank.rows", "col", *rows, gap="md", role="board.rank"), 4, self.wide)

    def ranked_worker(self, worker, models, used, most):
        id, title = f"rank:{worker}", self.v.worker_title(worker)
        parts = [(f"paint-{place % 10 + 1}", name, models[name]) for place, name in enumerate(self.all_models) if models.get(name)]
        bar = [node(f"{id}.{name}", "el", **{"class": color}, grow=tokens / most, basis=0) for color, name, tokens in parts]
        rest = node(f"{id}.rest", "el", grow=1 - used / most, basis=0) if used < most else None
        card = hover_card(title, [(color, name, short_number(tokens), tokens / used) for color, name, tokens in sorted(parts, key=lambda part: -part[2])],
                          (short_number(used), "tokens"), "")
        return node(id, "col", node(f"{id}.l", "row", text(f"{id}.n", t(title), truncate="end", grow=1, basis=0),
                                    text(f"{id}.v", t(short_number(used), "strong"), role="board.number", wrap="none", basis="content"), gap="md"),
                    node(f"{id}.b", "row", *bar, rest, role="board.rank.bar"), gap="sm", role="board.rank.row", hovercard=card)

    def table(self, **size):
        v = self.v
        since = {name_of(id): m.get("cost") or 0 for id, m in v.data["model"].items()}
        number = {"align": "end", "mono": True}
        cols = [{"id": "name", "head": "Model", "priority": 9, "grow": 1},
                {"id": "used", "head": "Total", "priority": 8, **number}, {"id": "written", "head": "Written", "priority": 7, **number},
                {"id": "value", "head": "Value", "priority": 5, **number},
                {"id": "replies", "head": "Replies", "priority": 4, **number}, {"id": "speed", "head": "Speed", "priority": 3, **number},
                {"id": "first", "head": "First reply", "priority": 2, **number}, {"id": "errors", "head": "Errors", "priority": 6, **number},
                {"id": "since", "head": "Since start", "priority": 2, **number}]
        rows = []
        for name in self.names:
            s, busy = self.sums(self.by_model.get(name, [])), name in self.in_use
            rows.append({"id": name, "cells": {
                "name": {"text": View.name_spans(name, busy), "icon": MODEL_ICONS.get(name, "sparkle")},
                "used": short_number(s["used"]) if s["replies"] else "–", "written": short_number(s["written"]) if s["replies"] else "–", "value": dollars(s["value"]) if s["replies"] else "–",
                "replies": f"{s['replies']:,}" if s["replies"] else "–", "speed": f"{s['speed']:.0f} tok/s" if s["speed"] else "–",
                "first": f"{s['first']:.1f}s" if s["first"] else "–", "errors": [t(f"{s['errors']:,}", "error" if s["errors"] else "muted")],
                "since": [t(dollars(since[name]) if name in since else "–", "muted")]}})
        return node("models.table", "table", cols=cols, rows=rows, **size)

    def feed(self, rows, **size):
        together = self.v.replies_in_a_row()[:rows]
        return node("latest", "col", text("latest.head", t("Latest replies", "strong")), node("latest.rows", "col", *map(self.reply, together), gap="sm"), gap="sm", role="board.feed", **size)

    def reply(self, together):
        v = self.v
        r, first = together[0], together[-1]
        id, name = f"reply:{first['worker']}:{first['model']}:{first['t']}", name_of(r["model"])
        timed = [one for one in together if one.get("ttft") and (one.get("ms") or 0) - one["ttft"] >= ENOUGH_MS_FOR_A_SPEED]
        ms = sum(one["ms"] - one["ttft"] for one in timed)
        output, age = sum(map(tokens_written, together)), max(0, v.now - r["t"] / 1000)
        speed = f"{1000 * sum(map(tokens_written, timed)) / ms:.0f} tok/s" if ms else ""
        fact = t("error", "error") if r.get("error") else t(speed, "muted")
        new = age < NEW_REPLY_FOR
        who = {**t(name, "strong"), "fx": "shimmer"} if new else t(name, "strong")
        return node(id, "row",
                    text(f"{id}.n", who, t(f" ×{len(together)}" if len(together) > 1 else "", "muted"), t(f"  {v.worker_title(r['worker'])}", "muted"), truncate="end", grow=1, basis=0),
                    text(f"{id}.o", t(f"{short_number(output)} tok", "mono"), role="board.number", min={"w": "9ch"}, wrap="none", basis="content"),
                    text(f"{id}.s", fact, role="board.number", min={"w": "10ch"}, wrap="none", basis="content") if self.wide or r.get("error") else None,
                    text(f"{id}.t", t("now" if new else span(age), "muted"), role="board.number", min={"w": "4ch"}, wrap="none", basis="content"),
                    gap="md", align="center", role="board.reply")

    def body(self):
        if not self.replies:
            return [*self.limits(), node("activity.none", "empty", icon="chart", title="No model has answered yet",
                                         text="The replies of workers on other machines are not kept on this Mac." if self.missing else None),
                    self.table() if self.names else None]
        if self.wide:
            below = node("live", "row", self.table(grow=LEFT_SHARE, basis=0) if self.names else None, self.feed(min(max(len(self.names), 6), LATEST_REPLIES), grow=RIGHT_SHARE, basis=0), gap="charts", align="start", role="board.rise3")
        else:
            below = node("live", "col", self.table() if self.names else None, self.feed(5), gap="lg", role="board.rise3")
        return [*self.limits(), self.toolbar(), self.charts(), below]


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


def motion():
    return {"sf": SURFACE, "name": "motion", "css": MOTION}


class Board:
    def __init__(self, source, hosts, tab, cols, send, limits=None, range="1h", batteries=None):
        self.range, self.show = range, "all"
        self.source, self.hosts, self.tab, self.cols, self.send = source, hosts, tab, cols, send
        self.limits, self.batteries = limits or FreshLimits(), batteries or Batteries()
        self.shown, self.frames_sent, self.frames_drawn, self.frames_in_flight = None, 0, 0, 2
        self.visible, self.in_tern, self.next_draw, self.scroll_to_top = True, False, 0, False
        self.last_full_resend = 0
        self.saw_it_running = not self.every_run_has_ended()

    def every_run_has_ended(self):
        runs = self.source.data["runs"].values()
        return bool(runs) and all(run.get("state") == "done" for run in runs)

    def look(self):
        if any([self.found_other_hosts(), self.source.found_news(), self.limits.found_news(), self.batteries.found_news()]):
            self.draw_soon()
        self.saw_it_running = self.saw_it_running or not self.every_run_has_ended()

    def found_other_hosts(self):
        """Machines can be added while the board is open. A file that is being written is read at the next look."""
        try:
            hosts = load_hosts()
        except (OSError, ValueError):
            return False
        changed, self.hosts = hosts != self.hosts, hosts
        return changed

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
        if key in ("r", "R") and self.tab in ("models", "devices"):
            self.pick_range(self.neighbour(RANGES, self.range, key == "r"))
        if key in ("f", "F") and self.tab == "log":
            self.pick_events(self.neighbour(SHOWN_EVENTS, self.show, key == "f"))

    @staticmethod
    def neighbour(choices, now, forward):
        ids = list(choices)
        return ids[(ids.index(now) + (1 if forward else -1)) % len(ids)]

    def pick_events(self, kind):
        if kind in SHOWN_EVENTS and kind != self.show:
            self.show = kind
            self.draw_soon()

    def pick_range(self, range):
        if range in RANGES and range != self.range:
            self.range = range
            self.draw_soon()

    def receive(self, verb, body):
        event = body.get("ev")
        if verb == "r" and body.get("r") == "hello":
            self.in_tern, self.frames_in_flight = True, body.get("credits", self.frames_in_flight)
        if event == "ack":
            self.frames_drawn = max(self.frames_drawn, body["s"])
        if event == "select" and body.get("id") == "tabs":
            self.switch(body.get("item"))
        if event == "select" and body.get("id") == "range":
            self.pick_range(body.get("item"))
        if event == "select" and body.get("id") == "show":
            self.pick_events(body.get("item"))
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
        tree = View(self.batteries.put_into(self.limits.put_into(self.source.data)), self.hosts, self.tab, self.cols, now, self.range, self.show).tree()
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
        for readings in (board.limits, board.batteries):
            (readings.seen.set if board.visible else readings.seen.clear)()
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


def live(source, hosts, tab, limits, range, batteries):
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
        send("s", motion())
        problem = show(Board(source, hosts, tab, shutil.get_terminal_size().columns, send, limits, range, batteries), fd)
    finally:
        close_and_swallow_late_answers()
    if problem:
        die(problem)


def record(path, source, hosts, tab, cols, range="1h"):
    tree = View(source.data, hosts, tab, cols, range=range).tree()
    messages = [("o", opening()), ("s", motion()), ("f", {"sf": SURFACE, "s": 1, "ops": [["add", "main", SURFACE, None, tree]]})]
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
    parser = argparse.ArgumentParser(prog="board.py", description="Shows all active overdrive runs in a Tern pane. Keys: 1-4 switch tabs, r changes the range on Models and Devices, f filters the Log, q closes.")
    parser.add_argument("--run", help="show only this run, also after it has ended")
    parser.add_argument("--tab", choices=list(TABS), default="overview", help="the tab to open with")
    parser.add_argument("--range", choices=list(RANGES), default="1h", help="the time that the Models and Devices tabs cover")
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
        batteries = Batteries()
        if args.record:
            if not args.demo:
                batteries.read_all(hosts)
            runs.data = batteries.put_into(runs.data)
            record(args.record, runs, hosts, args.tab, args.cols, args.range)
        else:
            limits = FreshLimits()
            if not args.demo:
                limits.start()
                batteries.start()
            live(runs, hosts, args.tab, limits, args.range, batteries)


if __name__ == "__main__":
    main()
