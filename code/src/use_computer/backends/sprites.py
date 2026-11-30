"""Reading the cursor's own image on the machine `local` runs on.

One reader per platform, and every one of them is allowed to fail: the sprite is what the pointer
looks like, the position is where it is, and only the position is essential. Any error here becomes
"no sprite", and the caller draws a marker instead. Nothing in this module raises.

`mss(with_cursor=True)` is deliberately not the route. It paints the pointer into the frame itself,
which is the one thing change detection cannot tolerate, and it is honoured on Linux only.
"""

from __future__ import annotations

import io
import os
import sys
from typing import Any, NamedTuple

from PIL import Image


class Sprite(NamedTuple):
    """An RGBA PNG and its hot spot, in sprite pixels."""

    png: bytes
    hot_x: int
    hot_y: int
    #: Sprite pixels per actuation unit.
    scale: float


def read_sprite(screen_scale: float) -> Sprite | None:
    """The cursor image on this platform, or None. Never raises.

    ``screen_scale`` is screenshot pixels per actuation unit. Windows and X11 hand back a cursor in
    device pixels -- the screenshot's own -- so that is the sprite's scale too. macOS knows its own.
    """
    try:
        if sys.platform == "darwin":
            return _macos()
        if sys.platform == "win32":
            return _windows(screen_scale)
        if sys.platform.startswith("linux"):
            return _xfixes(screen_scale)
    except Exception:
        return None
    return None


def _png(image: Image.Image) -> bytes:
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


# --- macOS ---------------------------------------------------------------------------------------


def _macos() -> Sprite | None:  # pragma: no cover - requires macOS
    """`NSCursor.currentSystemCursor()`: the cursor the window server is showing, whoever set it.

    The image carries several representations; the largest is the Retina one, and the ratio of its
    pixels to the image's size in points is the sprite's scale. `hotSpot` is in points, measured
    from the top-left corner.
    """
    import AppKit

    cursor = AppKit.NSCursor.currentSystemCursor()
    if cursor is None:
        return None
    image = cursor.image()
    size = image.size()
    reps = [rep for rep in image.representations() if isinstance(rep, AppKit.NSBitmapImageRep)]
    if not reps or size.width <= 0:
        return None
    best = max(reps, key=lambda rep: rep.pixelsWide())
    data = best.representationUsingType_properties_(AppKit.NSBitmapImageFileTypePNG, {})
    if data is None:
        return None
    ratio = best.pixelsWide() / size.width
    hot = cursor.hotSpot()
    return Sprite(bytes(data), round(hot.x * ratio), round(hot.y * ratio), ratio)


# --- Windows -------------------------------------------------------------------------------------

_CURSOR_SHOWING = 0x1
_DI_NORMAL = 0x3
_DIB_RGB_COLORS = 0


def _windows(screen_scale: float) -> Sprite | None:  # pragma: no cover - requires Windows
    """`GetCursorInfo` + `GetIconInfo`, rendered with `DrawIconEx`.

    A cursor can be colour with alpha, colour without, or a monochrome AND/XOR pair -- and the
    only rendering that handles all three is to draw it twice, once onto black and once onto white,
    and recover alpha from the difference. A pixel that is brighter on black than on white is an
    *inverting* one (the classic I-beam); it has no colour of its own, so it is drawn opaque black.
    """
    import ctypes
    from ctypes import wintypes

    class CURSORINFO(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("flags", wintypes.DWORD),
            ("hCursor", wintypes.HANDLE),
            ("ptScreenPos", wintypes.POINT),
        ]

    class ICONINFO(ctypes.Structure):
        _fields_ = [
            ("fIcon", wintypes.BOOL),
            ("xHotspot", wintypes.DWORD),
            ("yHotspot", wintypes.DWORD),
            ("hbmMask", wintypes.HBITMAP),
            ("hbmColor", wintypes.HBITMAP),
        ]

    class BITMAP(ctypes.Structure):
        _fields_ = [
            ("bmType", wintypes.LONG),
            ("bmWidth", wintypes.LONG),
            ("bmHeight", wintypes.LONG),
            ("bmWidthBytes", wintypes.LONG),
            ("bmPlanes", wintypes.WORD),
            ("bmBitsPixel", wintypes.WORD),
            ("bmBits", ctypes.c_void_p),
        ]

    class BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [
            ("biSize", wintypes.DWORD),
            ("biWidth", wintypes.LONG),
            ("biHeight", wintypes.LONG),
            ("biPlanes", wintypes.WORD),
            ("biBitCount", wintypes.WORD),
            ("biCompression", wintypes.DWORD),
            ("biSizeImage", wintypes.DWORD),
            ("biXPelsPerMeter", wintypes.LONG),
            ("biYPelsPerMeter", wintypes.LONG),
            ("biClrUsed", wintypes.DWORD),
            ("biClrImportant", wintypes.DWORD),
        ]

    user32: Any = ctypes.WinDLL("user32")  # type: ignore[attr-defined]
    gdi32: Any = ctypes.WinDLL("gdi32")  # type: ignore[attr-defined]
    # Handles are pointer-sized. Left to ctypes' default `int`, a 64-bit handle is truncated and
    # the next call fails somewhere unrelated.
    handle = ctypes.c_void_p
    user32.GetCursorInfo.argtypes = [ctypes.POINTER(CURSORINFO)]
    user32.GetIconInfo.argtypes = [handle, ctypes.POINTER(ICONINFO)]
    user32.GetDC.restype = handle
    user32.GetDC.argtypes = [handle]
    user32.ReleaseDC.argtypes = [handle, handle]
    user32.DrawIconEx.argtypes = [
        handle, ctypes.c_int, ctypes.c_int, handle, ctypes.c_int, ctypes.c_int,
        wintypes.UINT, handle, wintypes.UINT,
    ]
    gdi32.GetObjectW.argtypes = [handle, ctypes.c_int, ctypes.c_void_p]
    gdi32.CreateCompatibleDC.restype = handle
    gdi32.CreateCompatibleDC.argtypes = [handle]
    gdi32.CreateDIBSection.restype = handle
    gdi32.CreateDIBSection.argtypes = [
        handle, ctypes.c_void_p, wintypes.UINT, ctypes.POINTER(ctypes.c_void_p), handle,
        wintypes.DWORD,
    ]
    gdi32.SelectObject.restype = handle
    gdi32.SelectObject.argtypes = [handle, handle]
    gdi32.DeleteObject.argtypes = [handle]
    gdi32.DeleteDC.argtypes = [handle]

    info = CURSORINFO()
    info.cbSize = ctypes.sizeof(CURSORINFO)
    if not user32.GetCursorInfo(ctypes.byref(info)):
        return None
    if not info.flags & _CURSOR_SHOWING or not info.hCursor:
        return None
    icon = ICONINFO()
    if not user32.GetIconInfo(info.hCursor, ctypes.byref(icon)):
        return None
    try:
        bitmap = BITMAP()
        source = icon.hbmColor or icon.hbmMask
        if not gdi32.GetObjectW(source, ctypes.sizeof(BITMAP), ctypes.byref(bitmap)):
            return None
        width = bitmap.bmWidth
        # A monochrome cursor's mask is the AND mask stacked on the XOR mask: twice as tall.
        height = bitmap.bmHeight if icon.hbmColor else bitmap.bmHeight // 2
        if width <= 0 or height <= 0:
            return None

        def render(fill: int) -> bytes:
            screen_dc = user32.GetDC(None)
            memory_dc = gdi32.CreateCompatibleDC(screen_dc)
            header = BITMAPINFOHEADER()
            header.biSize = ctypes.sizeof(BITMAPINFOHEADER)
            header.biWidth = width
            header.biHeight = -height  # top-down
            header.biPlanes = 1
            header.biBitCount = 32
            bits = ctypes.c_void_p()
            dib = gdi32.CreateDIBSection(
                memory_dc, ctypes.byref(header), _DIB_RGB_COLORS, ctypes.byref(bits), None, 0
            )
            previous = gdi32.SelectObject(memory_dc, dib)
            try:
                ctypes.memset(bits, fill, width * height * 4)
                user32.DrawIconEx(memory_dc, 0, 0, info.hCursor, width, height, 0, None, _DI_NORMAL)
                gdi32.GdiFlush()
                return ctypes.string_at(bits, width * height * 4)
            finally:
                gdi32.SelectObject(memory_dc, previous)
                gdi32.DeleteObject(dib)
                gdi32.DeleteDC(memory_dc)
                user32.ReleaseDC(None, screen_dc)

        on_black = render(0x00)
        on_white = render(0xFF)
    finally:
        if icon.hbmColor:
            gdi32.DeleteObject(icon.hbmColor)
        if icon.hbmMask:
            gdi32.DeleteObject(icon.hbmMask)

    pixels = bytearray(width * height * 4)
    for offset in range(0, len(pixels), 4):
        # BGRA in memory. Green alone decides alpha: the difference is the same in every channel.
        b0, g0, r0 = on_black[offset], on_black[offset + 1], on_black[offset + 2]
        g1 = on_white[offset + 1]
        if g0 > g1 + 64:  # inverts what is under it: no colour of its own
            pixels[offset : offset + 4] = b"\x00\x00\x00\xff"
            continue
        alpha = 255 - max(0, min(255, g1 - g0))
        if alpha:
            pixels[offset] = min(255, r0 * 255 // alpha)
            pixels[offset + 1] = min(255, g0 * 255 // alpha)
            pixels[offset + 2] = min(255, b0 * 255 // alpha)
        pixels[offset + 3] = alpha
    image = Image.frombytes("RGBA", (width, height), bytes(pixels))
    return Sprite(_png(image), int(icon.xHotspot), int(icon.yHotspot), screen_scale)


# --- Linux (X11) ---------------------------------------------------------------------------------


def _xfixes(screen_scale: float) -> Sprite | None:  # pragma: no cover - requires X11
    """XFixes `GetCursorImage`, through libX11 and libXfixes directly.

    Not through mss: the route there is private API that moved between mss releases. On Wayland
    there is nothing to ask -- XWayland only knows the cursor over its own windows -- so a Wayland
    session gets the marker rather than a sprite that is sometimes someone else's.
    """
    import ctypes
    import ctypes.util

    if os.environ.get("WAYLAND_DISPLAY") or os.environ.get("XDG_SESSION_TYPE") == "wayland":
        return None
    if not os.environ.get("DISPLAY"):
        return None
    x11_name = ctypes.util.find_library("X11")
    xfixes_name = ctypes.util.find_library("Xfixes")
    if x11_name is None or xfixes_name is None:
        return None

    class XFixesCursorImage(ctypes.Structure):
        _fields_ = [
            ("x", ctypes.c_short),
            ("y", ctypes.c_short),
            ("width", ctypes.c_ushort),
            ("height", ctypes.c_ushort),
            ("xhot", ctypes.c_ushort),
            ("yhot", ctypes.c_ushort),
            ("cursor_serial", ctypes.c_ulong),
            # `unsigned long`, not uint32: 64 bits on a 64-bit system, with the pixel in the low 32.
            ("pixels", ctypes.POINTER(ctypes.c_ulong)),
            ("atom", ctypes.c_ulong),
            ("name", ctypes.c_char_p),
        ]

    x11: Any = ctypes.CDLL(x11_name)
    xfixes: Any = ctypes.CDLL(xfixes_name)
    x11.XOpenDisplay.restype = ctypes.c_void_p
    x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
    x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
    x11.XFree.argtypes = [ctypes.c_void_p]
    xfixes.XFixesQueryExtension.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int)
    ]
    xfixes.XFixesGetCursorImage.restype = ctypes.POINTER(XFixesCursorImage)
    xfixes.XFixesGetCursorImage.argtypes = [ctypes.c_void_p]

    display = x11.XOpenDisplay(None)
    if not display:
        return None
    try:
        event_base, error_base = ctypes.c_int(), ctypes.c_int()
        if not xfixes.XFixesQueryExtension(
            display, ctypes.byref(event_base), ctypes.byref(error_base)
        ):
            return None
        reply = xfixes.XFixesGetCursorImage(display)
        if not reply:
            return None
        try:
            cursor = reply.contents
            width, height = cursor.width, cursor.height
            if not width or not height:
                return None
            pixels = bytearray(width * height * 4)
            for index in range(width * height):
                argb = cursor.pixels[index] & 0xFFFFFFFF
                alpha = argb >> 24
                red, green, blue = (argb >> 16) & 0xFF, (argb >> 8) & 0xFF, argb & 0xFF
                if alpha and alpha < 255:  # premultiplied
                    red = min(255, red * 255 // alpha)
                    green = min(255, green * 255 // alpha)
                    blue = min(255, blue * 255 // alpha)
                pixels[index * 4 : index * 4 + 4] = bytes((red, green, blue, alpha))
            hot_x, hot_y = cursor.xhot, cursor.yhot
        finally:
            x11.XFree(reply)
    finally:
        x11.XCloseDisplay(display)
    image = Image.frombytes("RGBA", (width, height), bytes(pixels))
    return Sprite(_png(image), int(hot_x), int(hot_y), screen_scale)


__all__ = ["Sprite", "read_sprite"]
