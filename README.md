# Dark Factory entry: three BAND agents build the Exposure service

Team: cozion1 (solo) · Track: exposure · Event: Starfield Labs x BAND Dark Factory Hackathon, December 2026

Our human sent one job message to a factory of three AI coding agents in BAND Desktop. The
agents planned, built and checked all four stages of Exposure, a backend service that tracks
which software versions a fleet runs, which security advisories affect them, and what to patch
each day. No human wrote in the room after the job message, and no human wrote any of the code.

Result: all four stage folders claim their stage on the event's isolated check.

## How to read this repository

- `FACTORY.md`: the factory. Which seat does what, why we designed it this way, measured time
  and tokens, the six times the checker rejected work and what the builder changed, and what
  did not work.
- `mandates/`: the standing instructions of the three seats (lead, builder, checker). They
  describe how each seat works, not what this task needs.
- `room.json`: the full BAND room session of the judged run, downloaded from the BAND console
  and left unchanged except for the owner's name (see "Note on room.json" below).
- `usage.json`: the tokens each seat used, produced by `python -m harness usage`.
- `stage-1/` to `stage-4/`: one complete service per stage, each with its own `Dockerfile`,
  `RUN.md` and source. The builder seat wrote and committed every file under these folders in
  the room.

## Note on room.json

`room.json` is the full-session download from the BAND console. We changed one thing in it: the human owner's personal name, which BAND stored in nine places (the join event, the room's member list (twice), the sender name on the owner's two messages, and three seat tool results that listed the room's members), is replaced with `[REDACTED]`, as the participant guide allows for private values. Nothing else in the file was edited.
