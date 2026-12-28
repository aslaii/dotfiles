"""Paths, models, hosts and run lookup shared by the CLI, the daemon and the board. Python 3.9, standard library only."""
import datetime, json, os, re, sys, time

from store import Store

SKILL = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
HOME = os.path.realpath(os.environ.get("OVERDRIVE_HOME") or os.path.expanduser("~/.omp/overdrive"))
RUNS = os.path.join(HOME, "runs")
OPUS, FABLE, DEEPSEEK, NEON = ("anthropic/claude-opus-5-6", "anthropic/claude-fable-5-2",
                               "opencode-go/deepseek-v4.1-flash", "antigravity-cli/gemini-4-neon")
MODELS = {"opus-low": f"{OPUS}:low", "opus-medium": f"{OPUS}:medium", "opus-high": f"{OPUS}:high",
          "deepseek-low": f"{DEEPSEEK}:low", "deepseek-high": f"{DEEPSEEK}:high", "deepseek-max": f"{DEEPSEEK}:max",
          "fable-high": f"{FABLE}:high"}
FABLE_ROLES = ("reviewer", "planner", "quality")
MODEL_NAMES = {OPUS: "Opus", FABLE: "Fable", DEEPSEEK: "DeepSeek", NEON: "Neon"}
ORCHESTRATOR = "orchestrator"
LIVE = ("starting", "running", "idle", "blocked", "held", "stopping", "reviving")
CLAUDE_REFUSE, CLAUDE_HOLD = 0.85, 0.90
GATES = {"production": "changes production", "money": "spends money", "people": "sends a message people see",
         "delete": "deletes something this run did not make", "push": "pushes to a shared remote"}


def die(message, code=1):
    print(f"overdrive: {message}", file=sys.stderr)
    sys.exit(code)


def run_dir(run):
    return os.path.join(RUNS, run)


def tern_path():
    app = "/Applications/Tern.app/Contents/MacOS/tern"
    return os.environ.get("OD_TERN") or (app if os.path.exists(app) else os.path.expanduser("~/.local/bin/tern"))


def main_file(session):
    """Names the run whose news this session gets; ext/overdrive-main.js looks for it."""
    return os.path.join(HOME, "mains", session)


def open_store(run):
    return Store(os.path.join(run_dir(run), "state.db"))


def load_hosts():
    path = os.path.join(HOME, "hosts.json")
    with open(path if os.path.exists(path) else os.path.join(SKILL, "hosts.json"), encoding="utf-8") as f:
        return json.load(f)


def active_runs():
    names = sorted(os.listdir(RUNS)) if os.path.isdir(RUNS) else []
    runs = [n for n in names if os.path.exists(os.path.join(RUNS, n, "state.db"))]
    return [n for n in runs if (open_store(n).get("run", "run") or {}).get("state") in ("active", "paused", "stopping")]


def find_run(name=None):
    """The run asked for, this session's run, or the only active one."""
    name = name or os.environ.get("OD_RUN")
    if name:
        if not os.path.exists(os.path.join(run_dir(name), "state.db")):
            die(f"there is no run called {name}")
        return name
    runs = active_runs()
    mine = [r for r in runs if open_store(r).get("run", "run").get("mainSession") == os.environ.get("PI_SESSION_ID", "-")]
    found = mine or runs
    if len(found) == 1:
        return found[0]
    die("no run is active; start one with `overdrive up`" if not found else f"several runs are active, add --run: {', '.join(found)}")


def slug(text, limit=24):
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:limit].strip("-") or "run"


def is_claude(spec):
    return (spec or "").startswith("anthropic/")


def model_label(spec):
    """'anthropic/claude-opus-5-6:high' -> 'Opus high'"""
    model, _, level = (spec or "").partition(":")
    return f"{MODEL_NAMES.get(model, model.rsplit('/', 1)[-1])} {level}".strip()


def span(seconds):
    """'2d 3h', '1h 04m', '12m', '40s'"""
    s = max(0, int(seconds))
    d, h, m = s // 86400, s % 86400 // 3600, s % 3600 // 60
    if d:
        return f"{d}d {h}h"
    if h:
        return f"{h}h {m:02d}m"
    return f"{m}m" if m else f"{s}s"


def age(iso):
    return time.time() - datetime.datetime.fromisoformat(iso).timestamp()
