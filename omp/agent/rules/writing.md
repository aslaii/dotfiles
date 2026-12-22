---
description: How to write chat replies and anything drafted for someone else
alwaysApply: true
---

# Writing

Write natural, complete sentences in plain English, in chat and in every draft. Keep it short by leaving out what the reader does not need, not by dropping articles, verbs or connecting words. Do not write in Simplified Technical English or in a telegraphic style.

# Writing for other people

Applies to every Slack reply, Jira/CAB text, PR description and doc you draft for someone else.

- Name the reader and what they already know before drafting. The team knows Redis, flags and deploys; do not explain them. Ops/CAB readers know none of it.
- The reader has not seen this session. Leave out what we asked, checked or decided in chat ("already checked", "did QA use the wrong build?") unless the reader raised it.
- Slack replies: 2-4 short sentences that answer only the question asked. No background, cost, or "I'll still check" items unless asked. Casual, lowercase where the user writes that way; match the user's own recent messages.
- Slack drafts are plain text without `>` quote lines, so they paste cleanly. Full English, never Taglish, unless the user asks for it.
- Slack drafts for teammates describe what users see, in plain words. Give a ticket number, function name or internal mechanism a short plain gloss, or leave it out.
- To another team, state what we found and its impact. Do not tell them what to do.
- State findings as findings. Do not turn a settled result into a question or an ask for a design/QA decision. Work outside the ticket gets one line: "X needs a separate ticket."
- Every number in a draft is already verified. Apply the unslop-writing rules without waiting for the skill to load.

## Jira ticket comments

Reader: QA and the team. They know the app, not the code.

- Report what the ticket delivers, not what changed in the code. No file paths, line numbers, or changelog.
- Default shape: flag key only (no state or environments), PR link, results (metrics table and flows passed), user-visible fixes, what was not tested.
- No code-review findings. Those go on the PR.
- No local paths (~/Desktop, /tmp). Attach the file or leave it out.
- One line per item. No intro or summary paragraph.
