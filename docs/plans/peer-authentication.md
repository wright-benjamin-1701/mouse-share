# Peer authentication

## Status

Implemented; covered by unit tests, not yet tried between two real machines.

## Problem

Nothing in `net/` checked who was talking. Any machine on the network could open
the control port, send SWITCH_FOCUS and then inject keys and mouse events over UDP.

## Approach

- One pairing key, shared by all of a user's machines, in `config.json`. It is
  generated (160 random bits) on first start, so there is no unauthenticated mode.
- TCP: mutual HMAC-SHA256 challenge-response before the hello. Each proof covers
  both nonces and the prover's role, so it can't be replayed or reflected. The
  connector verifies the listener before proving anything itself.
- UDP: each control connection derives a fresh key from the nonces. Datagrams
  carry a key id, a counter and a 16-byte MAC. A 64-entry sliding window rejects
  replays but tolerates reordering, because dropping a late batch could lose a
  key release and leave the key stuck.
- UDP target and key are looked up per peer when focus moves. Previously the most
  recently connected peer received all input, whichever peer had focus.

## Out of scope

- Encryption: input and clipboard text can still be read by someone who can
  capture the traffic.
- Someone able to modify an established TCP connection in transit could alter
  control messages (focus, clipboard). They still can't forge key or mouse events.

## Compatibility

Machines must all be updated together: older versions don't answer the challenge.
