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
- Drop UDP input events unless this machine is currently CONTROLLED; events
  still in flight after a hand-back were being injected and re-captured as
  local input, bouncing focus back and causing the eventual stuck state.
- Run unit tests, lint, and type checking.
