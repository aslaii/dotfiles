import json, os, subprocess, threading

from common import FABLE, NEON

OMP = os.path.expanduser("~/.local/bin/omp")
ADVISERS = {"fable": f"{FABLE}:high", "neon": f"{NEON}:high"}
NAMES = {"fable": "Fable", "neon": "Neon"}
TRIES = 2


def prompt_for(decision):
    options = "\n".join(f"{n}. {text}" for n, text in enumerate(decision["options"], 1))
    return (f"A software team works without its owner tonight and needs a decision.\n\nQuestion: {decision['question']}\n\n"
            f"Options:\n{options}\n\nThe planner leans to option {decision['pick']}, because: {decision['why']}\n\n"
            "Judge the options yourself. You may read files in this folder, but change nothing. Answer with `choice` (the number of "
            "the best option), `why` (one plain sentence) and `undo` (the number of the option that is easiest to undo later).")


def consult(spec, decision, cwd=None):
    count = len(decision["options"])
    number = {"type": "integer", "minimum": 1, "maximum": count}
    schema = {"type": "object", "additionalProperties": False, "required": ["choice", "why", "undo"],
              "properties": {"choice": number, "why": {"type": "string"}, "undo": number}}
    command = [OMP, "-p", "--no-session", "--no-tools", "--tools", "read", "--no-skills", "--no-rules",
               "--output-schema", json.dumps(schema), "--max-time", "4m", "--model", spec, prompt_for(decision)]
    error = None
    for _ in range(TRIES):
        try:
            done = subprocess.run(command, cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=270)
            if done.returncode != 0:
                raise RuntimeError(done.stderr.strip()[-200:] or f"omp ended with {done.returncode}")
            answer = json.loads(done.stdout.strip().splitlines()[-1])
            if answer["choice"] not in range(1, count + 1) or answer["undo"] not in range(1, count + 1):
                raise ValueError("it chose an option that does not exist")
            return {"choice": answer["choice"], "why": str(answer["why"]), "undo": answer["undo"]}
        except Exception as e:
            error = f"{type(e).__name__}: {e}"[:300]
    return {"error": error}


def ask(decision, cwd=None):
    advice = {}

    def run(name, spec):
        advice[name] = consult(spec, decision, cwd)
    threads_that_never_delay_exit = [threading.Thread(target=run, args=item, daemon=True) for item in ADVISERS.items()]
    for t in threads_that_never_delay_exit:
        t.start()
    for t in threads_that_never_delay_exit:
        t.join()
    return advice


def settle(decision):
    answers = {name: a for name, a in (decision.get("advice") or {}).items() if "error" not in a}
    if not answers:
        return decision["easiest"], "No adviser answered, so this is the option that is easiest to undo."
    if len(answers) == 1:
        (name, only), = answers.items()
        return only["choice"], f"Only {NAMES[name]} answered: {only['why']}"
    choices = {a["choice"] for a in answers.values()}
    if len(choices) == 1:
        return choices.pop(), f"Both advisers chose this: {next(iter(answers.values()))['why']}"
    undo = {a.get("undo") for a in answers.values()}
    advisers_easiest = undo.pop() if len(undo) == 1 else None
    return advisers_easiest or decision["easiest"], "The advisers disagreed, so this is the option that is easiest to undo."
