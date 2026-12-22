---
description: "Read this before any read-only investigation or root-cause claim: is it our code or infra, is this critical, is it the deploy, burst or recurring, root cause and metrics claims"
---

# Investigation rules

Apply to every read-only investigation: "is it our code or infra", "is this critical", "is it related to the deploy", "burst or recurring".

## Before answering

- Before a claim that code is or is not on a branch ("not in X", "is it in 6.25"), run `git fetch` and search `origin/<branch>` for every relevant branch (new-staging, release/*, master). Name the branches checked. A local checkout can be behind origin.
- An estimate is not a measurement. Before you reject a design option on an estimate, build a throwaway spike when one fits in the session, measure the user's metric, then delete the spike.
- Treat code that looks slow or wrong as a hypothesis. Before recommending a remedy, check what the library or runtime already does with a small test. Source and docs suggest; they do not prove. Never base a recommendation on library behavior recalled from memory.
- For "does the library honor this argument" or "do paths A and B return the same thing", run it: a throwaway script against the installed version, or the same input through both paths with the outputs diffed. A source read stays unverified until then. Two reviews that agree are not a run.
- Proof bar for a rate change or a cause on a flag-gated or replaced path: (1) a comparison that separates the competing causes, (2) the mechanism executed, (3) the predicted signature counted in production. Missing any one means "undetermined, leaning X". State the bar at the start and stop when it is met.
- When the user pushes back, hold the new claim to the same evidence bar. If it is untested, answer "unknown, here is the test". Do not switch to the opposite claim.
- When the user links a dashboard, read its panel titles first (`dd-tool dashboard get ID --out FILE`, then `dashboard eval ID`) and answer in its terms. Do not replace its definition of healthy with your own queries.

## Diagnosis

- List the competing causes. For each, write what it predicts over time, then check that against the per-hour and per-day series before it reaches the verdict.
- Name any observation your leading cause cannot explain before anything else. It is the lead, not a footnote.
- Separate "breaks on deploy" from "degrades after deploy". Cite health evidence only from after the deploy.
- The verdict is as strong as the weakest side checked. If infra metrics were not checked, say "undetermined, leaning X", not "it is X".
- Baseline first for any staging anomaly: daily counts over several days, the time the feature flag went on (log history starts there), and function deploy times. Count in invocations, not log rows.
- Pick the strongest control available. A partial percentage rollout is a randomized experiment: compare the two arms in the same minutes before any before/after or other-night comparison.
- A refutation states its sample size and comparison design, the same as a confirmation. A small, non-randomized sample cannot overturn a randomized one.
- A `ponytail:` or `shortcut:` comment marks where to look. Do not cite it as proof of the cause.

## Reply

- For "is this critical", lead with blast radius (fallback, user impact, cost), then rate, then trend.
- Propose a fix only after the cause is confirmed. Before that, propose the check that would confirm it. "No change needed, watch metric X" is a valid answer.
- An answer-first claim must not rest on a check listed as skipped.
- Do not hand the user a check you could run yourself.
- Every Datadog-based claim carries a Log Explorer link with the query and absolute `from_ts`/`to_ts`, in the reply and in any Jira comment.
