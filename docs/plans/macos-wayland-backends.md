# macOS and Wayland backends

## Status

Implemented and covered by mocked unit tests. Not yet run on a real Mac or a real
Wayland session: neither is available in the dev container.

## macOS (`capture/macos.py`, `emulate/macos.py`)

- Capture: a session event tap on its own run-loop thread. Swallowing an event
  suppresses it; the cursor is detached from the mouse meanwhile so it stays put
  while deltas keep arriving. The tap is re-enabled when macOS times it out.
- Emulation: posted Quartz events, stamped so our own tap skips them. macOS doesn't
  derive click counts, drags or modifier flags for posted events, so we set them.

## Wayland (`capture/linux_wayland.py`, `emulate/linux_wayland.py`)

Wayland has no global capture or injection API for clients. The InputCapture portal
with libei would be the native route, but it isn't supported by every compositor and
has no Python bindings, so this works below the compositor instead:

- Capture: evdev, with EVIOCGRAB to suppress. A device with keys down is grabbed once
  they are released, otherwise the compositor would never see the release.
- Emulation: uinput, with an absolute pointer so the cursor position is known exactly.

## Known limits on Wayland

- The real cursor position can't be read. When a Wayland machine is the one in
  control, edges are detected from summed mouse deltas, so pointer acceleration makes
  the crossing point drift. A flat acceleration profile avoids it.
- Touchpads are not captured (they work normally on a machine being controlled).
- Monitor geometry comes from Xwayland, and is read once at start.
