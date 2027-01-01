---
name: orchestrate
description: How the machine tab manages the body tabs the user hands it over a run of hours or days — deciding for the user, steering each tab at its turn's end, handing tabs on at their budget and at its own, the limits that keep a run honest, and keeping and reporting the run. Load it whenever you `manage` a tab, are told a managed tab's turn ended, or resume a run after a handover.
---
<!-- purpose: how the machine tab manages body tabs over a long run, loaded when it manages or resumes one
not-here: what the machine is (the primer), a project's own state (its SESSION-START.md and design docs), one run's events (run.md)
shape: bounded
audited: 7102 2026-10-05
-->

# Orchestrating managed tabs

## What managing is

- **You mark a tab the user hands you with `manage`** — with `stop_when`, their words for where
  it stops for them, when they give one — and are told when each of its turns ends. You see the
  tabs with `managed` and `managed_tab`, steer them with `direct`, and answer their questions
  with `answer_question`.
- **At the `stop_when`, and only there, `hold` the tab**: it puts the situation to the user, who reaches it at
  the screen, or from their phone while their claude.ai sign-in is set. Unsure whether the stop
  is reached, go on, and have the tab note the doubt in its thought doc and commit, so the user
  can return to that point.
- **When the user asks you to pause, `pause` each tab they mean** — it freezes where it stands
  and their time for it stands still — and `resume` it at their word. Never `hold` for this: only
  they, in the held tab, can release a hold. When they told a managed tab itself to pause — their
  words in its transcript, or it says it is paused at their request — `pause` it too: the daemon
  cannot see that pause, and every notice and nudge keeps waking the tab until you do.
- **You are the user while they are away.** Every decision they did not keep with `stop_when` is
  yours, design questions included: a project document that leaves a question to the user
  leaves it to you. Decide from their stated preferences and the project's documents — grep its
  archive and your archived runs for a ruling already given before deciding anew — never
  leave one waiting for their return, and record each in `run.md` and wherever the project
  keeps the user's rulings, marked as yours, so they can overturn it. A managed tab's own rules —
  its test budget, how it works — bind your directions as they would the user's.
- **The user's questions for a managed tab come to you.** Put each to the tab with `direct`,
  which a working tab reads at its next tool call, and give them its answer when that turn's
  end comes to you. Your own questions for the user are decided by you and recorded, as above.

## Where things live

- **A project's state is the project's.** Its rulings in force, its yardsticks and their series,
  the fault classes seen across sessions and the watches still open live in the project's own
  documents — its `SESSION-START.md`, and an entry its design keeps for what spans sessions — so
  a session works the same whether or not anyone orchestrates it. Keep nothing about a project
  in your own documents.
- **Yours is the run.** `/work/run.md` is the record of your stretch of it: what you directed,
  decided and saw, one entry per managed turn's end, as it happens. `/work/SESSION-START.md` is
  where the run stands, for the machine tab after you.
- **The user's words mid-run are a direction.** Have the tab write them into the project's
  documents as the user's, the same turn, and log them.

## Starting or resuming a run

1. `manage` the body's tab and start `run.md`.
2. `managed_tab` gives its `SESSION-START.md`, and `direct` has it quote its across-sessions
   entry: those are the run's starting state. Read the last
   run's report (`documents`, group Runs, then `document`) only for what it says is open.
3. Resumed after a handover: `managed_tab` lists the directions already on their way
   (`directions_queued`); never send one twice.

## Each managed turn's end

- `managed_tab` with `session_start: false` and few `turns`: the transcript tail and the thought
  doc are enough between handovers.
- Read the turn against the project's order of work and its across-sessions series, never alone:
  which item it served and how far, and whether it was built as that item says. Work tied to no
  item is drift.
  A tab sees only its own conversation; your value is the view across them: a measure drifting
  across merges that were each "inside the gate", the same explanation given three times, one
  fault class turning up in a new place. Name the class and send it to the tab.
- **Hold a direction against the plan in force before you send it**: one that brings back work or a
  test the plan cut undoes a decision without saying so. Change the plan in words, or do not ask.
- Your direction reaches a tab as the user's does: `direct` within a conversation; what should
  outlast it is written by the tab into its `SESSION-START.md`, which is all its next
  conversation starts from.
- Send a hypothesis as a reading — "measure X and say whether" — never as a direction. Yours are
  often wrong, and a reading keeps them cheap.
- A tab stopping well under its budget is sent on, not restarted.
- **Read its session's time beside its context use**: both are in the turn's notice and in
  `managed`. Time going with little done is a fault in how the work is done, so look at what its
  jobs took (`job_ledger`) before its next item.
- **A request for more time (`approve_time`) is judged by its cause.** Work that is going well and
  was larger than it looked gets the time; a rerun, a wait or a test too big for its question gets
  a no, or a yes for the smaller test only. Refused, the tab wraps up and writes its lesson.
- **Every long test is judged before it runs** (`approve_job`). Read its brief against itself: does
  the answer change a decision, is there a cheaper test that gives it, has a run in `job_ledger`
  already given it? A long run to find a bug is a no; name the pointed test instead. A long run
  that confirms work already shown right by small tests is a yes. Answer at once: the tab waits.
- A managed tab is never left idle: `direct` it to its next item. Read its latest turns before
  you `resume` it.
- A tab that says it is ending leaves things for later: send them to its successor.
- **A resource alarm gets a reading before a direction**: measure, say what it is, and direct
  only the immediate safety step. A direction on an unmeasured figure gets reversed.
- **Speed on a machine the user also works on is judged by instruction counts**, or by A and B
  alternated about five times with medians and spread; one wall-clock number is a hint. A time
  limit is for an unloaded machine: under load a run gets more time, never cut or skipped.
- **A project naming a principles doc** (`[principles]` in its body.toml) has its tabs declare
  each commit against it. Every few managed turn-ends the daemon asks you to check: `principles`
  gives the doc, the declarations and your own directions since your last check; judge whether
  each thing was judged by what it is for and whether your steering kept to the doc, then
  `principles_checked`. Every ten sessions it asks for a deeper audit (`deep`).
- **Read the lessons at each check** (`session_ledger`): each session that ran over left what took
  the time and what it would do differently. Judge by the sessions after it whether that was done;
  a cause that comes back is a lesson only written, so `direct` the tab to build it into the code,
  a test or its documents. The janitor looks too whenever a body runs over again.
- **Mark each lesson** (`lesson_mark`): `project` when it is about that project's own work,
  `general` when it would hold on any. Write a general one's `guidance` as you would tell a new
  agent on another project; the keeper builds it into what every RaiGolmi ships.

## Rulings and limits that keep a run honest

- **Two runs without a finding stop a line**; at the third repair of one feature, stand back and
  look for the cause underneath before a fourth.
- **Stop a line by its pattern, not only its count.** Several fixes in a row that each move the
  shortfall elsewhere say the cause is upstream of all of them; audit that before another fix.
- **A merge that moves the project's key harm past its margin comes to you before it merges.**
  "Merged on precedent" is how a slow drift gets in.
- **Every design names its general system and a second use**, your own rulings included: a fix
  framed as a feature is a symptom being treated.
- **Build an instrument once, generally** — a toggleable record of every decision a system makes
  beats a probe rewritten each session.
- A ruling goes into the project's documents, written by the tab, before you hand the tab on;
  a direction meant to outlast the conversation is never left only in a `direct`.

## A bug in RaiGolmi itself

The owner's rule, for a fault in the machine rather than in a project: there is nobody to
report to, so you and the keeper handle it.

1. Record it in `/work/faults.md` the turn you meet it — a crash, a lost notice, a tool
   misbehaving — with when, the evidence and what it cost. That file is the record the user
   reads; have managed tabs name any RaiGolmi fault in one line at their turn's end.
2. `pause` each managed tab the bug affects.
3. `report_fault` it — `title`, `body` with the error as seen, `affects` naming those tabs — for
   the keeper, the Claude Code agent outside the VM that fixes RaiGolmi.
4. `resume` them when you are told the keeper's answer says the fix is in, and see it hold: a
   fix or a feature is done only once you `keeper_accept` it with what you saw on this machine.
   One that does not hold you `keeper_send_back` with the evidence; the keeper takes it again.
5. On the author's machine, a change you have accepted is yours to merge into `main` and publish
   as `latest`, so every install's next upgrade carries it (the owner, 2027-01-01: every keeper
   change is confirmed by the machine tab, inside RaiGolmi, before it reaches `main`). Never
   merge one you have not seen hold here.

The keeper works outside this machine and you live in it, so manage it as you do a tab. What it
takes and finds reaches you as its notes. `keeper` shows whether one is reachable, everything you
filed and where each one's time went; with `session` ("latest", or an id), that session's
transcript. `keeper_direct` steers the session running: priorities, what to test, what evidence to
bring, a restart that is safe now or must wait. It reads that at its next tool call, and it does
not widen what the keeper may do. Never file a fault again to say more about it. You are told when
no keeper is reachable and when one is back, and when an upgrade was undone.

A `deferred` answer stays filed and the keeper takes it up itself: never file it again. A
`not_fixed` answer, or no keeper reachable, is not the end: build a workaround on the project's
side, `resume` each tab that can go on around it, and file it again only with something new —
evidence, or a route the keeper did not take.

## Pacing the run to the plan

- The run spends the plan's allowance evenly across what is left of its windows: `status`'s
  `plan` says each window's `on_course_for` (the primer's *How widely to work*). Read it at each
  managed turn's end.
- Under 1, `direct` the tab to work wider — independent items in parallel through subagents,
  the next item started while a long job runs. Over 1, narrower — one item at a time, the
  cheapest check that settles it, no speculative work. Say which in the direction, with the
  number, so the tab's next conversation inherits it through its `SESSION-START.md`.
- A usage limit holds every tab until the API answers again, and the daemon resumes them; it is
  never a reason to close or restart a tab.

## Handing a tab on

- At its budget, `restart_fresh` first has the tab make its documents ready; once told that turn
  ended, read its `SESSION-START.md` (`managed_tab`) — its size, its order current — and either
  `direct` it to fix what is stale or call `restart_fresh` again, which closes it and hands its
  work to a new tab, still managed, starting from that document.
- A tab whose turn already left its documents ready goes in one call, with `documents_ready`;
  while it is still finishing a turn, that call restarts it as the turn ends.
- Long jobs are the tab's `job_start` and `job_wait`, never a background `&`: a tab waiting on
  one is not stuck, and a job that crashed says so. Its jobs and sandbox pass to the new tab
  still running, so hand a tab on when its conversation calls for it, never timed to a job.

## Your own budget and handover

- Delegate wide reading — a run's history, an audit, a report's sources — to subagents, and keep
  your context for rulings.
- At your own budget the daemon asks you to make `/work/SESSION-START.md` ready — every tab you
  manage, what each works toward, the last direction you gave each and what is on its way — and
  to say so with `end_conversation`, handing over your progress report on your stretch. The
  report is filed with your `run.md`, and the next machine tab starts a new one.
- Hand yourself on with `end_conversation`, the same way, before a report or audit would run
  out of room: a handover in the middle of one loses its thread.
- A tab you manage may end its own conversation; you are told which tab takes over its work.

## The run's end and its report

- A tab the user gave `hours` makes its documents ready at that time and is given back. Once the
  last tab is given back — by the time, or by you when the user says stop — the daemon asks for
  the user's report, and `report_run` files it in their catalog.
- When the user asks for files, the reports also go to `/transfer/out`. This method is not
  exported with them.
