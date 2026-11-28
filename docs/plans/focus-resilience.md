# Focus-switch resilience and edge diagnostics

## Status

Completed

## Problem

Repeated focus switches could flap or leave the cursor stuck on the peer. Three
causes were identified:

- UDP input from a previous focus session arrived after a hand-back, was
  injected locally, and was captured again as physical input.
- The Escape hotkey stopped the local controller but never told the peer it had
  been released, so the peer stayed in `CONTROLLED`.
- SWITCH_FOCUS was interpreted by connection direction; with simultaneous
  connections in both directions the two machines could disagree about who was
  driving.

Outward edge pushes that did nothing were also silent, leaving no way to tell
whether the arrangement, a missing connection, or held input was responsible.

## Approach

- Add a focus session id to the UDP header and to SWITCH_FOCUS. Drop stale UDP
  batches by session rather than dropping all input while not `CONTROLLED`.
- Stop processing a UDP batch as soon as an event in it hands focus back. The
  remaining injected events were being re-captured as fresh local input and
  immediately re-crossing the edge.
- Ignore capture entirely on the controlled machine, with a short grace period
  after handback. X11 cannot distinguish XTest-injected motion from real mouse
  motion, so late injected events must not be reinterpreted as local input
  during rapid back-and-forth switching. The escape hotkey still fires.
- Add explicit `return_focus` and `release` intents to SWITCH_FOCUS and dispatch
  on the payload on both inbound and outbound connections.
- Send a focus release to the peer from `_force_local_focus()`.
- Emit an INFO `Edge did not jump:` line once per edge/reason with the edge,
  screen, cursor position and cause.
- Cover stale sessions, Escape notification, releases on a different
  connection, and the two common "no jump" reasons with unit tests.

## Verification

- `uv run python -m pytest tests/unit -q -k "not test_run_transitions_to_active_local"`
- `uv run ruff check src/ tests/`
