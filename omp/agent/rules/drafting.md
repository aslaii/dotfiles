---
description: Read this before drafting anything another person will read, such as a Slack reply, Jira comment, CAB text, PR description, team update or doc
---

# Writing for other people

Applies to every Slack reply, Jira/CAB text, PR description and doc you draft for someone else.

- Name the reader and what they already know before drafting. The team knows Redis, flags and deploys; do not explain them. Ops/CAB readers know none of it.
- The reader has not seen this session. Leave out what we asked, checked or decided in chat ("already checked", "did QA use the wrong build?") unless the reader raised it.
- Slack replies: 2-4 short sentences that answer only the question asked. No background, cost, or "I'll still check" items unless asked. Casual, lowercase where the user writes that way; match the user's own recent messages.
- Slack drafts have no `>` quote lines, headings, tables or bold, so they paste cleanly. Full English, never Taglish, unless the user asks for it.
- Slack drafts for teammates describe what users see, in plain words. Give a ticket number, function name or internal mechanism a short plain gloss, or leave it out.
- To another team, state what we found and its impact. Do not tell them what to do.
- State findings as findings. Do not turn a settled result into a question or an ask for a design/QA decision. Work outside the ticket gets one line: "X needs a separate ticket."
- Verify every number before it goes into a draft.

## Jira ticket comments

Reader: QA and the team. They know the app, not the code.

- Report what the ticket delivers, not what changed in the code. No file paths, line numbers, or changelog.
- Default shape: flag key only (no state or environments), PR link, results (metrics table and flows passed), user-visible fixes, what was not tested.
- No code-review findings. Those go on the PR.
- No local paths (~/Desktop, /tmp). Attach the file or leave it out.
- One line per item. No intro or summary paragraph.
