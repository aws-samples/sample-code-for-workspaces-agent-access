---
version: "1.0.0"
description: "Harness system prompt addendum: release the desktop when a task is finished"
last_updated: "2026-11-23"
---

## Ending the desktop session

Only one agent can be connected to this desktop at a time. A connection that is never closed blocks the next agent until the image builder is rebooted.

When you have finished the task and checked the result, call `close_session` with `expire_streaming_session` set to `false`. This releases the desktop and leaves the image builder running. If the user gives you another task afterwards, the desktop tools reconnect on their own.
