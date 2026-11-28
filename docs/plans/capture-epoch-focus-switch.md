# Fix repeat focus switches after returning to the controller

## Status

Completed

## Problem

On a Windows controller with two monitors, the first move to the Linux peer and the
move back work, but a second move to Linux is ignored. The controller's edge
detector is reset to the hand-back entry point when focus returns. Mouse events
captured just before that reset can still be queued on the event loop; they are
then applied after the reset and move the detector away from the real cursor, so
the next edge push is no longer at the peer's boundary.

## Approach

- Tag captured events with an epoch when they are received from the capture thread.
- Advance the epoch on every focus/suppression transition and drop stale events.
- Add a regression test that queues a pre-hand-back event, returns focus, and
  verifies the next crossing works.
- Also resync the controller's edge detector from the real OS cursor on every
  local move, so any remaining drift (warps, clamping, DPI, queued events)
  cannot leave the detector away from the actual edge.
- Tag UDP batches with the focus session that sent them; drop packets from an
  old session instead of dropping all packets while not CONTROLLED. Late input
  from a previous visit was being injected and re-captured as local input,
  bouncing focus back and eventually leaving a machine stuck.
- Give SWITCH_FOCUS an explicit intent (`return_focus` / `release`) and session,
  so both ends interpret it identically even if both machines connected to
  each other.
- Notify the peer on the Escape hotkey; previously only the local side stopped
  driving, leaving the peer stuck in CONTROLLED.
- Log an INFO `Edge did not jump:` line once per edge/reason, explaining
  missing neighbours, local neighbours, missing connections and held buttons.
- Run unit tests, lint, and type checking.
