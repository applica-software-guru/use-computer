"""The pointer in the picture -- and never in what change detection compares (CR-025)."""

from __future__ import annotations

import io
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image
from typer.testing import CliRunner

from tests.conftest import WriteConfig, strip_ansi
from tests.fake_backend import FakeBackend, png
from use_computer.actions import ClickAction, ScreenshotAction
from use_computer.backends.vnc import VNCBackend, _pointer_free_factory
from use_computer.cli import app
from use_computer.compare import Pointer, Screenshot, crop, magnify, overlay_pointer
from use_computer.config import Settings, load
from use_computer.coordinates import CoordinateSpace
from use_computer.runner import Session

RED = (255, 0, 0)


def sprite(size: int = 4, colour: tuple[int, int, int] = RED) -> bytes:
    """An opaque square: easy to find in a black frame."""
    buffer = io.BytesIO()
    Image.new("RGBA", (size, size), (*colour, 255)).save(buffer, format="PNG")
    return buffer.getvalue()


def frame(width: int = 200, height: int = 100) -> Screenshot:
    return Screenshot(data=png(width, height), width=width, height=height)


def pixel(shot: Screenshot, x: int, y: int) -> tuple[int, ...]:
    value = shot.to_image().convert("RGB").getpixel((x, y))
    assert isinstance(value, tuple)
    return value


def session(backend: FakeBackend, tmp_path: Path, **settings: Any) -> Session:
    return Session(
        backend,
        profile="fake",
        settings=Settings(screenshot_dir=tmp_path / "shots", **settings),
    )


# --- the overlay itself ---------------------------------------------------------------------------


def test_the_sprite_is_drawn_at_the_scaled_position_and_scaled_with_it() -> None:
    # Actuation (30, 20) on a 2x screen is screenshot (60, 40); a 4px sprite at sprite_scale 1
    # becomes 8px. Unscaled, it would land half-way there and look plausible.
    pointer = Pointer(x=30, y=20, sprite=sprite(4), sprite_scale=1.0)
    drawn = overlay_pointer(frame(), pointer, 2.0)

    assert drawn.cursor is not None
    assert (drawn.cursor.x, drawn.cursor.y, drawn.cursor.drawn) == (60, 40, "sprite")
    assert pixel(drawn, 60, 40) == RED
    assert pixel(drawn, 67, 47) == RED
    assert pixel(drawn, 68, 48) == (0, 0, 0)
    assert pixel(drawn, 30, 20) == (0, 0, 0)


def test_the_hot_spot_is_what_lands_on_the_position() -> None:
    pointer = Pointer(x=50, y=50, sprite=sprite(10), hot_x=5, hot_y=5)
    drawn = overlay_pointer(frame(), pointer, 1.0)
    assert pixel(drawn, 45, 45) == RED
    assert pixel(drawn, 44, 44) == (0, 0, 0)


def test_a_retina_sprite_is_not_doubled_again() -> None:
    # 2 sprite pixels per point on a 2x screen: drawn at its own size.
    pointer = Pointer(x=10, y=10, sprite=sprite(8), sprite_scale=2.0)
    drawn = overlay_pointer(frame(), pointer, 2.0)
    assert pixel(drawn, 27, 27) == RED
    assert pixel(drawn, 28, 28) == (0, 0, 0)


def test_the_frame_passed_in_is_left_alone() -> None:
    original = frame()
    overlay_pointer(original, Pointer(x=10, y=10, sprite=sprite()), 1.0)
    assert original.cursor is None
    assert pixel(original, 10, 10) == (0, 0, 0)


def test_no_sprite_draws_a_marker_and_says_so() -> None:
    drawn = overlay_pointer(frame(), Pointer(x=100, y=50), 1.0)
    assert drawn.cursor is not None and drawn.cursor.drawn == "marker"
    assert pixel(drawn, 100 + 6, 50) == (255, 255, 255)  # an arm of the crosshair
    assert pixel(drawn, 100, 50) == (0, 0, 0)  # the point itself stays visible


def test_a_sprite_that_cannot_be_drawn_falls_back_to_the_marker() -> None:
    drawn = overlay_pointer(frame(), Pointer(x=100, y=50, sprite=b"not a png"), 1.0)
    assert drawn.cursor is not None and drawn.cursor.drawn == "marker"


def test_a_pointer_off_this_screen_is_not_drawn() -> None:
    original = frame()
    drawn = overlay_pointer(original, Pointer(x=500, y=10, sprite=sprite()), 1.0)
    assert drawn.cursor is None
    assert drawn.data == original.data


def test_a_crop_keeps_uncropped_coordinates_and_may_not_contain_the_pointer() -> None:
    drawn = overlay_pointer(frame(), Pointer(x=150, y=50, sprite=sprite()), 1.0)

    around = crop(drawn, (140, 40, 20, 20))
    assert around.cursor is not None and (around.cursor.x, around.cursor.y) == (150, 50)
    assert pixel(around, 10, 10) == RED

    elsewhere = crop(drawn, (0, 0, 50, 50))
    assert elsewhere.cursor is not None  # still says where it was
    assert elsewhere.to_image().convert("RGB").getextrema() == ((0, 0), (0, 0), (0, 0))


def test_a_zoom_magnifies_the_pointer_with_everything_else() -> None:
    drawn = overlay_pointer(frame(), Pointer(x=100, y=50, sprite=sprite(4)), 1.0)
    zoomed = magnify(crop(drawn, (90, 40, 20, 20)), 4)
    # Sprite at (10..13, 10..13) in the crop is (40..55, 40..55) after a 4x zoom.
    red, green, blue = pixel(zoomed, 47, 47)[:3]
    assert red > 200 and green < 40 and blue < 40  # LANCZOS rings a little; it is still red
    assert zoomed.cursor is not None and (zoomed.cursor.x, zoomed.cursor.y) == (100, 50)


# --- the session --------------------------------------------------------------------------------


def test_a_screenshot_shows_the_pointer_by_default(tmp_path: Path) -> None:
    backend = FakeBackend(pointer_at=Pointer(x=100, y=100, sprite=sprite()))
    result = session(backend, tmp_path).run([ScreenshotAction()])
    shot = result.results[0].screenshot
    assert shot is not None and shot.path is not None and shot.cursor is not None
    assert (shot.cursor.x, shot.cursor.y, shot.cursor.drawn) == (200, 200, "sprite")
    assert Image.open(shot.path).convert("RGB").getpixel((201, 201)) == RED


@pytest.mark.parametrize(
    ("action", "settings"),
    [
        (ScreenshotAction(cursor=False), {}),
        (ScreenshotAction(), {"screenshot_cursor": False}),
    ],
)
def test_no_cursor_and_the_setting_leave_it_out(
    tmp_path: Path, action: ScreenshotAction, settings: dict[str, Any]
) -> None:
    backend = FakeBackend(pointer_at=Pointer(x=100, y=100, sprite=sprite()))
    shot = session(backend, tmp_path, **settings).run([action]).results[0].screenshot
    assert shot is not None and shot.cursor is None


def test_the_action_overrides_the_setting(tmp_path: Path) -> None:
    backend = FakeBackend(pointer_at=Pointer(x=100, y=100))
    run = session(backend, tmp_path, screenshot_cursor=False).run([ScreenshotAction(cursor=True)])
    shot = run.results[0].screenshot
    assert shot is not None and shot.cursor is not None


def test_an_unreadable_pointer_never_fails_the_screenshot(tmp_path: Path) -> None:
    for backend in (FakeBackend(pointer_at=None), FakeBackend(pointer_fails=True)):
        result = session(backend, tmp_path).run([ScreenshotAction()])
        assert result.ok
        shot = result.results[0].screenshot
        assert shot is not None and shot.path is not None and shot.cursor is None


def test_an_unknown_scale_draws_nothing_rather_than_guess(tmp_path: Path) -> None:
    backend = FakeBackend(scale=None, pointer_at=Pointer(x=100, y=100))
    shot = session(backend, tmp_path).run([ScreenshotAction()]).results[0].screenshot
    assert shot is not None and shot.cursor is None


def test_the_pointer_is_drawn_before_the_crop(tmp_path: Path) -> None:
    # Actuation (100, 100) is screenshot (200, 200): the crop around that point contains it.
    backend = FakeBackend(pointer_at=Pointer(x=100, y=100, sprite=sprite()))
    action = ScreenshotAction(x=200, y=200, radius=10, zoom=2)
    shot = session(backend, tmp_path).run([action]).results[0].screenshot
    assert shot is not None and shot.path is not None
    # Sprite 8x8 at (200, 200) is (10..17) in the 20x20 crop, (20..35) once zoomed 2x.
    assert Image.open(shot.path).convert("RGB").getpixel((25, 25)) == RED


def test_verify_does_not_report_a_change_when_only_the_pointer_moved(tmp_path: Path) -> None:
    backend = FakeBackend(
        pointer_path=[
            Pointer(x=10, y=10, sprite=sprite(12)),
            Pointer(x=300, y=200, sprite=sprite(12)),
        ]
    )
    action = ClickAction(x=600, y=400, space=CoordinateSpace.SCREENSHOT)
    result = session(backend, tmp_path, verify=True).run([action]).results[0]
    assert result.change is not None and result.change.changed is False
    # ...and the picture written for the agent still shows where the click went.
    assert result.screenshot is not None and result.screenshot.cursor is not None
    assert (result.screenshot.cursor.x, result.screenshot.cursor.y) == (600, 400)


def test_the_frame_carried_to_the_next_action_is_pointer_free(tmp_path: Path) -> None:
    # Carrying the written picture would compare a pointer against no pointer: `changed` on the
    # second click for nothing but the first one's pointer.
    backend = FakeBackend(
        pointer_path=[
            Pointer(x=10, y=10, sprite=sprite(12)),
            Pointer(x=300, y=200, sprite=sprite(12)),
            Pointer(x=400, y=300, sprite=sprite(12)),
        ]
    )
    actions = [
        ClickAction(x=600, y=400, space=CoordinateSpace.SCREENSHOT),
        ClickAction(x=800, y=600, space=CoordinateSpace.SCREENSHOT),
    ]
    results = session(backend, tmp_path, verify=True).run(actions).results
    assert [r.change.changed for r in results if r.change is not None] == [False, False]


def test_the_tree_fallback_capture_shows_the_pointer_too(tmp_path: Path) -> None:
    backend = FakeBackend(pointer_at=Pointer(x=50, y=50))
    shot = session(backend, tmp_path)._fallback_screenshot("tree")
    assert shot is not None and shot.cursor is not None and shot.cursor.drawn == "marker"


# --- the setting --------------------------------------------------------------------------------


def test_the_setting_reads_false_from_the_environment(
    monkeypatch: pytest.MonkeyPatch, write_config: WriteConfig
) -> None:
    write_config('[profiles.fake]\nbackend = "vnc"\nhost = "127.0.0.1"\n')
    assert load().settings.screenshot_cursor is True
    monkeypatch.setenv("USE_COMPUTER_SCREENSHOT_CURSOR", "false")
    assert load().settings.screenshot_cursor is False


# --- what the CLI prints ------------------------------------------------------------------------

CONFIG = """
default-profile = "fake"

[profiles.fake]
backend = "vnc"
host = "127.0.0.1"
"""


@pytest.fixture
def cli_backend(monkeypatch: pytest.MonkeyPatch) -> FakeBackend:
    instance = FakeBackend()
    monkeypatch.setattr("use_computer.runner.create_backend", lambda profile: instance)
    return instance


def test_the_line_says_where_the_pointer_was_drawn(
    cli_backend: FakeBackend, write_config: WriteConfig
) -> None:
    write_config(CONFIG)
    cli_backend.pointer_at = Pointer(x=430, y=210, sprite=sprite())
    line = strip_ansi(CliRunner().invoke(app, ["screenshot"]).stdout).split("\n")[0]
    assert line.endswith("2560x1600 cursor 860,420")


def test_the_line_says_marker_when_it_was_a_crosshair(
    cli_backend: FakeBackend, write_config: WriteConfig
) -> None:
    write_config(CONFIG)
    cli_backend.pointer_at = Pointer(x=430, y=210)
    line = strip_ansi(CliRunner().invoke(app, ["screenshot"]).stdout).split("\n")[0]
    assert line.endswith("cursor 860,420 marker")


def test_no_cursor_says_nothing_and_json_carries_null(
    cli_backend: FakeBackend, write_config: WriteConfig
) -> None:
    write_config(CONFIG)
    cli_backend.pointer_at = Pointer(x=430, y=210)
    text = strip_ansi(CliRunner().invoke(app, ["screenshot", "--no-cursor"]).stdout)
    assert text.split("\n")[0].endswith("2560x1600")
    payload = json.loads(
        CliRunner().invoke(app, ["screenshot", "--no-cursor", "--format", "json"]).stdout
    )
    assert payload["results"][0]["screenshot"]["cursor"] is None


def test_json_carries_the_cursor(cli_backend: FakeBackend, write_config: WriteConfig) -> None:
    write_config(CONFIG)
    cli_backend.pointer_at = Pointer(x=430, y=210, sprite=sprite())
    payload = json.loads(CliRunner().invoke(app, ["screenshot", "--format", "json"]).stdout)
    assert payload["results"][0]["screenshot"]["cursor"] == {"x": 860, "y": 420, "drawn": "sprite"}


# --- vnc ----------------------------------------------------------------------------------------


class _Client:
    def __init__(self) -> None:
        self.protocol: Any = None

    def captureScreen(self, path: str) -> None:  # noqa: N802 - vncdotool's spelling
        Image.new("RGB", (64, 48), (0, 0, 0)).save(path)

    def mouseMove(self, x: int, y: int) -> None:  # noqa: N802 - vncdotool's spelling
        pass


def test_vnc_knows_no_position_until_the_run_has_moved_the_pointer() -> None:
    # RFB never says where the pointer is. Drawing it at 0,0 would be a lie in a picture.
    backend = VNCBackend(host=None, client=_Client())
    assert backend.pointer() is None
    backend.move(12, 34)
    pointer = backend.pointer()
    assert pointer is not None and (pointer.x, pointer.y, pointer.sprite) == (12, 34, None)


def test_vnc_hands_over_the_shape_the_server_sent() -> None:
    client = _Client()
    client.protocol = SimpleNamespace(use_computer_cursor=(sprite(), 3, 4))
    backend = VNCBackend(host=None, client=client)
    backend.move(12, 34)
    pointer = backend.pointer()
    assert pointer is not None and pointer.sprite == sprite()
    assert (pointer.hot_x, pointer.hot_y, pointer.sprite_scale) == (3, 4, 1.0)


def test_the_vnc_factory_asks_for_the_shape_keeps_it_and_never_paints_it() -> None:
    class BaseClient:
        _image_mode = "RGBX"
        cursor = None

    class BaseFactory:
        nocursor = False

    factory = _pointer_free_factory(
        SimpleNamespace(VNCDoToolClient=BaseClient, VNCDoToolFactory=BaseFactory)
    )
    # `nocursor` is what makes vncdotool request the cursor pseudo-encoding.
    assert factory.nocursor is True

    client = factory.protocol()
    width, height = 2, 2
    image = bytes([255, 0, 0, 0]) * 4  # four red pixels, RGBX
    mask = bytes([0b10000000, 0b01000000])  # top-left and bottom-right visible
    client.updateCursor(1, 1, width, height, image, mask)
    shape, hot_x, hot_y = client.use_computer_cursor
    assert (hot_x, hot_y) == (1, 1)
    decoded = Image.open(io.BytesIO(shape)).convert("RGBA")
    assert decoded.getpixel((0, 0)) == (255, 0, 0, 255)
    transparent = decoded.getpixel((1, 0))
    assert isinstance(transparent, tuple) and transparent[3] == 0
    assert decoded.getpixel((1, 1)) == (255, 0, 0, 255)
    assert client.cursor is None  # vncdotool's own drawCursor has nothing to paint

    client.updateCursor(0, 0, 2, 2, b"short", b"")  # garbage must not reach the reactor
    assert client.use_computer_cursor is None
