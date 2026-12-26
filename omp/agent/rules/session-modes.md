---
alwaysApply: true
---

# Session modes

Use Ponytail full for coding tasks. Read `~/.agents/skills/ponytail/SKILL.md` once
before the first code change, review or design in a session, then keep that level
active. Skip it for questions, audits and other work that touches no code.

Ponytail full controls implementation choices: reuse existing code, then the
standard library, native platform features and installed dependencies. Make the
smallest correct change and verify it. It does not control how you write; the
`writing` rule does.

Readability beats line count, including over Ponytail's "one line" and "shortest
diff". Give any condition or expression a reader would have to decode a named
`const`. Never nest ternaries.

`stop ponytail` or `normal mode` disables it for this session. A new session starts
with it again.
