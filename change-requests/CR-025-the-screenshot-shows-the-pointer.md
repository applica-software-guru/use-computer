---
title: "The screenshot shows the pointer"
status: applied
author: "bruno.fortunato@applica.guru"
created-at: "2026-11-25T00:00:00.000Z"
---

# The screenshot shows the pointer

## Why

A screenshot taken by the `local` backend never contains the mouse pointer, on any platform. Capture
goes through `mss`, whose `with_cursor` defaults to `False` and is honoured only on Linux. On macOS
and Windows the capture APIs `mss` uses leave the cursor out, and `mss` does not accept the option
there at all. The `vnc` backend is different: `vncdotool` asks the server for the cursor shape and,
by default, paints it into what `captureScreen` writes. Some servers also draw it into the
framebuffer themselves. So the same `screenshot` shows the pointer on one backend and not on the
other, and nothing in the result says which.

An agent needs to see the pointer:

- **Where it is.** After a coordinate click, the pointer in the after-screenshot is the cheapest
  check of where the click actually went. [BUG-017](../bugs/BUG-017-a-click-lands-where-the-pointer-used-to-be.md)
  was exactly a click landing somewhere other than intended. A visible pointer makes that kind of
  miss show up in the next picture instead of three steps later.
- **What it is over.** The cursor's shape is information the tree often lacks: a hand over
  something clickable, an I-beam over editable text, a resize arrow on a border, a busy spinner while
  an application is still working. On rung three, with no tree at all, it is often the *only*
  signal that the thing under the pointer will react.

## What changes

### `screenshot` draws the pointer, by default

```bash
use-computer screenshot                 # the pointer is in the picture
use-computer screenshot --no-cursor     # it is not
```

The pointer is drawn into the image **when the file is written**, never into the frame the tool
compares (see below). It is drawn at its current position, converted from actuation units to
screenshot pixels with the screen's `scale` (the same boundary `screenshot --of` crosses, and for
the same reason: unscaled on a HiDPI display it lands half-way to the right place and looks
plausible). The cursor image is scaled the same way.

It applies to every picture the tool writes: a bare `screenshot`, `--of`, `--x/--y` (with
`--zoom` the pointer is magnified along with everything else, because it is drawn before the zoom),
the `--verify` after-screenshot, and the tree fallback capture. A crop that does not contain the
pointer's position simply does not show it.

### The real cursor where it is cheap, a marker where it is not

Each backend supplies the pointer as a **position** plus, when it can, the **cursor sprite**:
an RGBA image and its hot spot.

| Platform | Sprite from | Extra dependency |
|---|---|---|
| macOS | `NSCursor.currentSystemCursor()` — image and `hotSpot` | `pyobjc-framework-Cocoa`, already pulled in by `tree`; added to `local` on darwin |
| Windows | `GetCursorInfo` + `GetIconInfo`, rendered with `DrawIconEx` through `ctypes` | none |
| Linux (X11) | XFixes `GetCursorImage` | none beyond what `mss` already uses for `with_cursor` |
| VNC | the cursor shape the server sent (RFB cursor pseudo-encoding) | none |

When the sprite cannot be had (Wayland, a VNC server that does not send a cursor shape, a missing
optional dependency, or any error while reading it), the tool draws a **marker** instead: a small,
high-contrast crosshair centred on the position. Not a fake arrow. An arrow would claim a cursor
shape nobody observed, and the shape is half of what this change is for. The result says which was
drawn:

```
screenshot …/20261125T101500.120Z-screenshot.png 1920x1080 cursor 860,420
screenshot …/20261125T101500.120Z-screenshot.png 1920x1080 cursor 860,420 marker
```

In JSON, `Screenshot` gains `cursor`: `{"x": 860, "y": 420, "drawn": "sprite" | "marker"}` in
screenshot pixels of the *uncropped* screen, or `null` when it was not drawn (`--no-cursor`, or the
position itself could not be read).

### Change detection never sees it

`verify` compares a before and an after capture. Moving the pointer is, by itself, a change of
twenty-odd pixels, enough to clear the 16-pixel floor in
[change-detection.md](../product/features/change-detection.md), so a click that did nothing would
report `changed` just because the pointer moved onto the button. Therefore:

- `Backend.screenshot()` returns a frame **without** the pointer, on every backend. On VNC this
  means telling `vncdotool` not to paint the cursor into captures, so the overlay is applied the
  same way everywhere.
- The pointer is drawn onto a copy, only for the file that is written. `compare()` always works on
  pointer-free frames.

This also fixes an inconsistency that exists today: on VNC the pointer is baked into both frames
`verify` compares.

### Turning it off

`--no-cursor` on `screenshot`, and a `screenshot-cursor` setting (default `true`) for runs and
profiles that never want it: pixel-for-pixel comparison against a reference image, or a capture
that will be shown to a person.

## Deliberately not done

**No `mss(with_cursor=True)`.** It would paint the pointer into the frame itself, which is the one
thing change detection cannot tolerate, and it covers one platform out of three.

**No ScreenCaptureKit, no `screencapture -C`.** Either would include the real cursor on macOS, but
the first means replacing `mss` there (macOS 14+, another framework binding) and the second spawns a
process and writes a temporary file per capture. `NSCursor` gives the same sprite without touching
the capture path.

**No hiding the pointer before capturing.** Moving the user's own pointer out of the way to get a
"clean" screenshot is an action the agent did not ask for, on a machine where the local backend
already takes over the real keyboard and mouse.

## Documentation to update

- `product/features/actions.md`: in "Screenshots are files", the pointer is drawn, `--no-cursor`,
  and the `cursor …` / `marker` suffix in "What an action prints".
- `product/features/change-detection.md`: compared frames never contain the pointer.
- `product/features/configuration.md`: `screenshot-cursor`.
- `product/features/backends.md`: what each backend can supply as a sprite, and the marker
  fallback.
- `system/interfaces.md`: `--no-cursor`, the text suffix, `Screenshot.cursor` in JSON, and
  `Backend.pointer()` in the protocol.
- `system/entities.md`: `Pointer` (position in actuation units, optional sprite + hot spot),
  `Screenshot.cursor`, `ScreenshotAction.cursor`.
- `system/tech-stack.md`: `pyobjc-framework-Cocoa` in the `local` extra on darwin.
- `skill/SKILL.md`: read the pointer in an after-screenshot to confirm where a click went, and its
  shape for what it is over; a `marker` says nothing about the shape.

## Agent Notes

- The overlay is a pure function in `compare.py`, alongside `crop()` and `magnify()`:
  `overlay_pointer(shot, pointer, scale) -> Screenshot`. It works on a copy of the frame and does
  no backend calls. The order in `_capture` is capture, overlay, crop, magnify, write: overlay
  happens before crop so that `box` and the pointer agree on one coordinate space.
- `Backend.pointer()` returns position and optional sprite. Reading the sprite must never fail the
  action: any exception becomes "no sprite", and the marker is drawn. Only a position that cannot
  be read at all leaves `cursor` null.
- Read the pointer **immediately after** the frame, not before. A pointer read before the capture
  can belong to a moment the picture does not show.
- On VNC, confirm the actual `vncdotool` behaviour while implementing (whether it composites the
  cursor, and the option that turns it off); it was not verified when this CR was written.
- `_safe_screenshot()` (the frames `verify` compares) must stay pointer-free. Only the written
  after-screenshot gets the overlay.
- Fake backend: give it a `pointer()` so tests cover sprite, marker, crop-excludes-pointer, and
  "verify does not report a change when only the pointer moved".
