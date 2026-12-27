from common import CLAUDE_REFUSE, LIVE, ORCHESTRATOR, is_claude, span


def names(keys, config):
    return " or ".join(config[k]["name"] for k in keys)


def choose(worker, hosts, workers, config, claude_used, claude_back_s=None):
    online = [k for k in config if (hosts.get(k) or {}).get("online")]
    if worker["name"] == ORCHESTRATOR:
        return ("air", None) if "air" in online else (None, f"waits for {names(['air'], config)}")

    needs, want = set(worker.get("needs") or []), worker.get("wantHost")
    able = [k for k in config if needs <= set(config[k]["can"]) and want in (None, k)]
    if not able:
        place = f"{config[want]['name']} cannot do" if want in config else "no machine can do"
        return None, f"cannot start: {place} {' and '.join(sorted(needs)) or 'this'}"

    if is_claude(worker["model"]):
        no_fresh_reading = claude_used is None
        if no_fresh_reading:
            return None, "waits for a fresh reading of the Claude limit"
        if claude_used >= CLAUDE_REFUSE:
            back = f", back in {span(claude_back_s)}" if claude_back_s else ""
            return None, f"waits for the Claude limit{back}"

    measured = [k for k in able if k in online and hosts[k].get("cpu") is not None]
    if not measured:
        return None, f"waits for {names(able, config)}"

    writes_code = worker.get("useRepo") is not False and worker.get("role") in ("worker", "lander")
    if writes_code:
        committing = [k for k in measured if hosts[k].get("canCommit") is not False]
        if not committing:
            return None, f"waits for {names(measured, config)}: git there asks for the passphrase of its signing key"
        measured = committing

    takes_no_place = (ORCHESTRATOR, worker.get("lands"))
    living = {k: [w for w in workers.values() if w.get("host") == k and w["state"] in LIVE and w["name"] not in takes_no_place]
              for k in measured}
    roomy = [k for k in measured if len(living[k]) < config[k]["max"]
             and hosts[k]["ram"] < config[k]["maxRam"] and hosts[k]["cpu"] < config[k]["maxCpu"]]
    if not roomy:
        return None, f"waits for room on {names(measured, config)}"

    author = workers.get(worker.get("lands"), {})
    author_runs_big_job = author.get("heavy") and author["state"] == "running"

    def has_big_job(k):
        return any(w.get("heavy") for w in living[k]) or (author_runs_big_job and author.get("host") == k)
    free = [k for k in roomy if not (worker.get("heavy") and has_big_job(k))]
    if not free:
        return None, f"waits for the other big job on {names(roomy, config)}"

    def busyness(k):
        return (hosts[k]["cpu"] + hosts[k]["ram"]) / 2 + 0.15 * len(living[k]) + config[k]["extra"]
    return min(free, key=busyness), None
