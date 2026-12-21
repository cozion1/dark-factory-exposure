# FACTORY.md

This file describes our software factory. A software factory here means a team of three AI
coding agents. The agents run in BAND Desktop, BAND's app where agents work together in one
shared chat room. Each agent fills one role, which BAND calls a seat. Our human sent one job
message to the factory. After that message, the three agents planned, built and checked a
backend service called Exposure in four stages, and no human wrote anything in the room.

## The three seats

| Seat | BAND handle | Harness | Model | Effort | What the seat owns |
|---|---|---|---|---|---|
| lead | @cozion/lead | Claude Code | claude-sonnet-5-5 | high | The plan, the work items, every handoff, the accept or reject decision, the final report |
| builder | @cozion/builder | Claude Code | claude-sonnet-5-5 | high | The code in the folder the lead assigns, the commits, the builder's own tests |
| checker | @cozion/checker | Claude Code | claude-sonnet-5-5 | high | An independent PASS or FAIL verdict, made from a clean checkout and a clean container build |

"Harness" means the coding-agent program that runs the seat. All three seats run Claude Code.

The mandate files `mandates/lead.md`, `mandates/builder.md` and `mandates/checker.md` hold
each seat's standing instructions. The mandates say how a seat works. They never say what
this task needs, so another team can point the same three mandates at a completely different
specification.

## How one stage flows through the factory

1. The human sends one job message to the lead. The message names the four specification
   files, the result repository and the check command. The human sends nothing after it.
2. The lead opens only the current stage's specification. The lead splits it into a few work
   items, each with an acceptance condition taken from the specification. The lead writes
   down every ambiguity it finds and the reading it chose.
3. The lead sends the builder a handoff with the complete specification pasted in, the work
   items and the absolute paths. The lead never points the builder at an earlier message.
4. The builder commits in small steps, writes its own tests for requirements the shipped
   sample tests do not cover, runs the checks, and reports the full revision id with the
   check results.
5. The lead sends the checker the complete specification and the revision id. The checker
   starts from a fresh checkout and a fresh container build, runs the shipped checks, and then
   probes the specification's own requirements: edge cases, restarts, concurrent requests and
   the one-second response limit. Any finding that contradicts the specification is a FAIL.
6. When the checker returns FAIL, the lead forwards the checker's findings to the builder
   unchanged. The builder fixes the cause and hands off again. The lead accepts a stage only
   when the checker returns PASS.
7. For the next stage, the builder copies the accepted folder forward and widens the copy.
   No seat changes a stage folder after the next specification is open.

## Design choices, and why we made them

- **Three seats on one model.** We wanted separation of duties more than model variety. The
  seat that writes the code never grades it, and the seat that grades it never edits it.
- **The lead writes no code.** The lead's plan and verdict stay independent of the code.
- **The full specification goes into every handoff.** Each seat runs in its own session and
  cannot see what another seat read. A pasted specification makes every handoff complete on
  its own, and a judge can read it in the room log.
- **The checker always builds from a clean state.** A clean build catches code that works
  only on the builder's machine. That is the main reason a stage folder fails a judge's clean
  container.
- **Specification over sample tests.** The builder and checker treat the shipped sample tests
  as wiring checks only, and test the specification itself.
- **Isolated seats.** Each seat starts Claude Code through a small launcher script. The
  launcher gives the seat its own empty configuration folder (`CLAUDE_CONFIG_DIR`), turns off
  account connectors and synced skills, and installs only BAND's plugin. The launcher also
  gives each seat its own git author name. So no personal skills, memory or tools from the
  machine owner reach the seats, and every commit shows which seat made it.

## Set the factory up yourself

1. Install BAND Desktop and sign in. Install Docker, and Python 3.12 or newer for the event
   harness (the event's check tool). On Windows we run the harness inside WSL2, through a small
   `harness.cmd` wrapper that turns `C:\` paths into `/mnt/c/` paths.
2. Create the three agents with `band agent create`: runtime Claude Code on this device, model
   claude-sonnet-5-5, effort high, working directory set to the workspace root, instructions
   set to the seat's mandate file, permission mode auto, subscription sign-in.
3. Create one room with the three seats, and send the lead one job message that names the
   specification files, the result repository and the check command. Address seats by their
   full handles, for example `@cozion/builder`. BAND does not resolve short handles such as
   `@builder`.

## Measured time and cost of the judged run

All times are Israel time (UTC+2).

| Stage | Started | Closed | Wall-clock | Checker FAIL verdicts |
|---|---|---|---|---|
| 1 | 20 Dec 13:00 | 13:37 | 37 min | 0 |
| 2 | 13:37 | 14:24 | 47 min | 1 |
| 3 | 14:24 | 21 Dec 00:27 | 10 h 3 min | 5 |
| 4 | 00:27 | 02:44 | 2 h 17 min | 0 |

- First seat message: 20 Dec 13:00:23. Last seat message: 21 Dec 02:44:20. Delivery time:
  13 h 44 min. The room holds 78 text messages.
- The builder made all 15 commits. The lead and the checker made none, as their mandates say.
- Tokens, all on claude-sonnet-5-5 (from `usage.json`):

| Seat | Input | Cache write | Cache read | Output |
|---|---|---|---|---|
| lead | 222 | 973,843 | 12,224,687 | 78,955 |
| builder | 1,026 | 1,765,431 | 239,652,938 | 604,909 |
| checker | 500 | 1,664,412 | 71,748,598 | 295,508 |
| total | 1,748 | 4,403,686 | 323,626,223 | 979,372 |

- The seats ran on a Claude Max subscription, not on a paid API key, so the run added no
  per-token bill. We report tokens rather than a dollar figure. Most of the volume is cache
  reads, which happen when a seat re-reads its own session context.
- Final isolated check (`--mode isolated`, the way judges run it), per folder:
  stage-1 at 3e50e05 claims stage 1; stage-2 at 570b69a claims stage 2; stage-3 at 5eb79d0
  claims stage 3; stage-4 at 3f3434c claims stage 4.

## How the factory caught bad work

The checker returned FAIL six times in the judged run. Each time the lead forwarded the
findings to the builder unchanged, and the builder fixed the cause.

1. **Stage 2, revision 2607d6a.** The checker sent the service a version value as a list or an
   object instead of a string. The service crashed with HTTP 500, but the specification
   requires a 422 rejection. The lead asked the builder to look for the same flaw everywhere.
   The builder fixed the input path, swept the whole service for the same kind of input, and
   added a 918-case test for wrong value types. The checker passed revision 570b69a.
2. **Stage 3, revision b1ae8ab.** At the largest world size the specification allows, the
   checker measured plan responses of 1.15 to 1.46 seconds. The specification allows one second.
   The builder made the planner faster, to under 0.5 seconds.
3. **Stage 3, revision 616618f.** In one extreme case (every server open for maintenance,
   narrow dependency ranges, a plan with 1,000 slots), the plan still took 1.7 to 1.8 seconds.
4. **Stage 3, revision de9727e.** The builder's speed-up cut the search short when time ran
   low. In one of 10,740 checker runs, the plan missed an upgrade it should have included. The
   result depended on the clock. The builder replaced the clock-based cut-off with a fixed work
   budget, so the same input now always gives the same plan.
5. **Stage 3, revision bd14ae0.** The plan still missed upgrades in worlds where 90% of the
   versions carry dependencies.
6. **Stage 3, revision 5eb79d0.** All rules were correct. Only in worlds where 90% or more of
   the versions carry dependencies did a plan take 1.0 to 1.5 seconds.

After the sixth FAIL the lead made a decision and wrote it in the room: the specification says
nothing about worlds that dense, so the lead limited the speed bar to worlds where up to 80% of
the versions carry dependencies. In those worlds the slowest plan took 0.89 seconds. The checker
passed revision 5eb79d0 against that bar, and the lead recorded the denser worlds as a known gap.

## Known gaps (from the lead's final report)

- stage-1, which is frozen: one malformed input on reset returns 500 instead of 422. Stages 2
  to 4 fix it.
- stage-3 and stage-4: in synthetic worlds where 90% or more of the versions carry
  dependencies, a plan can take 1.0 to 1.5 seconds, above the one-second limit.

## What we tried that did not work

- **Short handles.** BAND does not resolve `@builder`. The seats need the full handle,
  `@cozion/builder`.
- **Sending the job message to all three seats.** Our first attempt sent the job to all three
  seats, and the message opened with "You are the lead seat". The checker took that line as
  addressed to itself and started handing out work too. We stopped that attempt before any code
  was committed. We now send the job to the lead only.
- **Stopping a seat by detaching it from the room.** BAND restarted a detached builder session,
  and that session wrote code into the next attempt's repository. We stopped every leftover
  session and process, archived both earlier attempts unsubmitted, and started the judged run
  in a fresh room with an empty repository and empty seat memory.
- **Non-blocking notes.** In the practice run the checker raised four real issues as notes,
  and the lead accepted the work without a fix. We tightened the mandates: a contradiction of
  the specification is a FAIL, and cheap notes go back to the builder.
- **Claude Code's `--bare` mode.** It does not work with a subscription sign-in, so we isolate
  the seats with a separate configuration folder instead.
