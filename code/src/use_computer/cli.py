"""The command line the calling agent actually uses.

Two constraints here are not style choices:

* The default command is implemented by rewriting ``argv`` in the console-script entry point.
  It is never implemented by subclassing ``TyperGroup``: typer 0.27 stopped being click-based
  and that approach breaks silently.
* JSON is printed with plain ``json.dumps``. rich soft-wraps long strings and can emit a
  newline inside a JSON string, which corrupts the output an agent parses. rich is used only
  for human-facing text, and only on stderr.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Sequence
from enum import Enum
from getpass import getpass
from pathlib import Path
from typing import Annotated, Any, NoReturn

import typer
from rich.console import Console
from rich.markup import escape

from use_computer import render
from use_computer.actions import (
    DEFAULT_ZOOM_RADIUS,
    Action,
    ActionListAdapter,
    ActivateAction,
    ClickAction,
    CollapseAction,
    DoubleClickAction,
    DragAction,
    ExpandAction,
    FocusAction,
    KeyAction,
    MouseButton,
    MoveAction,
    RightClickAction,
    ScreenshotAction,
    ScrollAction,
    ScrollDirection,
    SelectAction,
    SetValueAction,
    ShowMenuAction,
    ToggleAction,
    TreeAction,
    TypeAction,
    WindowsAction,
    check_action_names,
    normalise_action_names,
)
from use_computer.config import (
    ResolvedConfig,
    default_screenshot_dir,
    profile_env_var,
    write_initial_config,
)
from use_computer.config import load as load_config
from use_computer.coordinates import CoordinateSpace
from use_computer.errors import UseComputerError
from use_computer.prune import prune as prune_screenshots
from use_computer.runner import Session, as_json
from use_computer.secrets import Secrets, check_name, store_for
from use_computer.skill import Scope
from use_computer.skill import install as skill_install
from use_computer.skill import remove as skill_remove
from use_computer.skill import status as skill_status
from use_computer.skill import update as skill_update
from use_computer.tree import NodeSelector, OutputFormat, TreeScope, Via


class BackendKind(str, Enum):
    """The backends `config init` can write a profile for."""

    LOCAL = "local"
    VNC = "vnc"


EXIT_OK = 0
EXIT_FAILURE = 1
EXIT_USAGE = 2

#: The command a bare invocation means. `use-computer actions.json` and `use-computer -` work.
DEFAULT_COMMAND = "batch"

#: How much typed text a result line carries. Enough to recognise it, not enough to become a log.
TYPED_TEXT_LIMIT = 48

app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help="Execute input on a screen: move, click, drag, scroll, type, key, screenshot.",
)
skill_app = typer.Typer(no_args_is_help=True, help="Manage the bundled agent skill.")
config_app = typer.Typer(no_args_is_help=True, help="Inspect configuration.")
secret_app = typer.Typer(
    no_args_is_help=True,
    help="Store values an action types by name. Nothing here ever prints one.",
)
app.add_typer(skill_app, name="skill")
app.add_typer(config_app, name="config")
app.add_typer(secret_app, name="secret")

_err = Console(stderr=True, highlight=False, soft_wrap=True)


def _version_callback(value: bool) -> None:
    if value:
        from use_computer import __version__

        # Text, like everything else. A contract is worth what its least consistent command is
        # worth, and `--version` answering in JSON was the cheapest possible way to break it.
        _write(f"use-computer {__version__}")
        raise typer.Exit(EXIT_OK)


@app.callback()
def _main(
    version: Annotated[
        bool,
        typer.Option(
            "--version", callback=_version_callback, is_eager=True, help="Print the version."
        ),
    ] = False,
) -> None:
    """Execute input on a screen: move, click, drag, scroll, type, key, screenshot."""

# --- shared options ----------------------------------------------------------------------------

UseOption = Annotated[
    str | None, typer.Option("--use", "-u", help="Named profile to use.", metavar="PROFILE")
]
XOption = Annotated[int | None, typer.Option("--x", help="X coordinate.")]
YOption = Annotated[int | None, typer.Option("--y", help="Y coordinate.")]
SpaceOption = Annotated[
    CoordinateSpace | None,
    typer.Option("--space", help="Coordinate space of the coordinates given."),
]
DelayOption = Annotated[
    float | None, typer.Option("--delay", help="Seconds to wait after each action.")
]
DryRunOption = Annotated[
    bool, typer.Option("--dry-run", help="Resolve and log without performing.")
]
VerifyOption = Annotated[
    bool, typer.Option("--verify", help="Compare the screen before and after each action.")
]
VerboseOption = Annotated[
    # Counted, not given a number: `-v 2` leaves the 2 behind as an extra argument, and the
    # metavar click prints for a count option says otherwise all by itself.
    int,
    typer.Option("-v", count=True, help="Diagnostics on stderr. Repeat for more: -vv."),
]
#: Text is the output. JSON is what you ask for, and it is never inferred from isatty(): agents
#: run under a pty often enough that switching format on them would fail as a parse error far
#: from its cause, on the caller least able to diagnose it.

SecretOption = Annotated[
    str | None,
    typer.Option(
        "--secret", help="Send a stored secret by name, without reading it.", metavar="NAME"
    ),
]

# --- selector options ---------------------------------------------------------------------------
# An action names its target by coordinate or by element. These are the element half, shared by
# every command that accepts one, so an agent learns them once.

IdOption = Annotated[
    str | None, typer.Option("--id", help="Node id from `tree`. Checked against role and name.")
]
RoleOption = Annotated[str | None, typer.Option("--role", help="Match by role.")]
NameOption = Annotated[str | None, typer.Option("--name", help="Match by name (substring).")]
ExactOption = Annotated[bool, typer.Option("--exact", help="Match the name exactly.")]
NthOption = Annotated[
    int | None, typer.Option("--nth", help="Pick one of several candidates, 0-based.")
]
WindowOption = Annotated[
    str | None, typer.Option("--window", help="focused | all | TITLE | @PID.", metavar="SCOPE")
]
ViaOption = Annotated[Via, typer.Option("--via", help="Which rung to take.")]
FormatOption = Annotated[
    OutputFormat,
    typer.Option("--format", help="Prose (default), or the JSON envelope for a parser."),
]


def _required(value: Any, flag: str) -> Any:
    """Enforce a required option ourselves, and exit 2 rather than 1.

    typer does not enforce one the same way across the supported range: at the 0.16 floor it hands
    the command ``None``, which then fails validation and reports *failure* where the contract
    promises *bad usage* -- and an agent branching on the exit code retries a call that was simply
    wrong. Relying on a dependency's behaviour without testing the version actually supported is
    the same mistake as the undeclared `click` import.
    """
    if value is None:
        _say("[red]error:[/red] {flag} is required", flag=flag)
        raise typer.Exit(EXIT_USAGE)
    return value


def _build(
    kind: Any,
    selector: NodeSelector | None,
    via: Via,
    *,
    window: str | None = None,
    **fields: Any,
) -> Action:
    """Construct an action from either a coordinate or an element -- never both.

    Choosing between them would be exactly the kind of silent reinterpretation this tool refuses
    to do with coordinate spaces, so a caller that gives both is told to pick one.

    `--window` is not part of that choice: on a coordinate it names the window the coordinate
    belongs to, which is brought forward before the coordinate is sent.
    """
    if selector is None:
        if window is not None:
            fields["window"] = window
        return kind(**fields)  # type: ignore[no-any-return]
    if fields.get("x") is not None or fields.get("y") is not None:
        _err.print(
            "[red]error:[/red] give a coordinate or a selector, not both -- "
            "the target is one thing or the other"
        )
        raise typer.Exit(EXIT_USAGE)
    fields = {k: v for k, v in fields.items() if k not in ("x", "y", "space")}
    return kind(selector=selector, via=via, **fields)  # type: ignore[no-any-return]


def _one_source(literal: str | None, secret: str | None, flag: str) -> None:
    """Exactly one of a literal and a secret name.

    Giving both is bad usage rather than a precedence rule, for the same reason a coordinate and a
    selector together are: deciding which wins would be a silent reinterpretation.
    """
    if literal is not None and secret is not None:
        _err.print(
            "[red]error:[/red] give a literal or a secret, not both -- "
            "the value comes from one place"
        )
        raise typer.Exit(EXIT_USAGE)
    if literal is None and secret is None:
        _say("[red]error:[/red] {flag} is required, or --secret to send a stored one", flag=flag)
        raise typer.Exit(EXIT_USAGE)


def _scope(window: str | None) -> TreeScope | None:
    """`--window` as a scope. `None` keeps a bare coordinate meaning what it always meant."""
    return TreeScope.parse(window) if window is not None else None


def _selector(
    node_id: str | None,
    role: str | None,
    name: str | None,
    exact: bool,
    nth: int | None,
    window: str | None,
) -> NodeSelector | None:
    """Build a selector from the flags, or None when the action was given a coordinate."""
    if node_id is None and role is None and name is None:
        return None
    return NodeSelector(
        node_id=node_id,
        role=role,
        name=name,
        exact=exact,
        nth=nth,
        window=TreeScope.parse(window),
    )


def _require_selector(
    node_id: str | None,
    role: str | None,
    name: str | None,
    exact: bool,
    nth: int | None,
    window: str | None,
) -> NodeSelector:
    """For the actions that only exist against an element."""
    selector = _selector(node_id, role, name, exact, nth, window)
    if selector is None:
        _err.print("[red]error:[/red] this action needs an element: pass --id, --role or --name")
        raise typer.Exit(EXIT_USAGE)
    return selector


def _say(template: str, **values: Any) -> None:
    """Print a diagnostic, with every interpolated value escaped.

    rich parses ``[...]`` as markup, so a message carrying ``[tree]`` -- the extra it exists to
    name -- loses it silently, and a window titled ``[draft] Report`` loses its brackets in a
    candidate list. Styling is ours and stays markup; values are data and are printed literally.

    The project already refuses to put JSON through rich for the same class of reason. This is
    that rule applied to the other thing rich is handed.
    """
    _err.print(template.format(**{key: escape(str(value)) for key, value in values.items()}))


def _emit(payload: Any) -> None:
    """stdout is JSON and nothing else."""
    _write(json.dumps(payload, ensure_ascii=False))


def _write(text: str) -> None:
    """stdout, unstyled. Never through rich: it soft-wraps and eats square brackets."""
    sys.stdout.write(text + "\n")
    sys.stdout.flush()


def _fail(exc: BaseException) -> NoReturn:
    _say("[red]error:[/red] {exc}", exc=exc)
    raise typer.Exit(EXIT_FAILURE)


def _config(
    profile: str | None,
    *,
    space: CoordinateSpace | None = None,
    delay: float | None = None,
    dry_run: bool = False,
    verify: bool = False,
    continue_on_error: bool = False,
    verbose: int = 0,
) -> ResolvedConfig:
    overrides: dict[str, Any] = {
        "space": space,
        "delay": delay,
        "dry_run": dry_run or None,
        "verify": verify or None,
        "continue_on_error": continue_on_error or None,
    }
    resolved = load_config(overrides, profile=profile)
    for warning in resolved.warnings:
        _say("[yellow]warning:[/yellow] {warning}", warning=warning)
    if verbose:
        _say("[dim]profile: {profile}[/dim]", profile=resolved.profile_name)
    return resolved


def _shared_directory(result: Any) -> Path | None:
    """The directory every screenshot in this run went to, if they share one.

    A path is 23 tokens and a batch of five verified actions repeats the same directory in every
    one of them -- 70 tokens of it, five times what the whole closing line costs. Naming it once
    and printing filenames is the same information for a third of the price.
    """
    paths = [
        item.screenshot.path
        for item in result.results
        if item.screenshot is not None and item.screenshot.path is not None
    ]
    parents = {path.parent for path in paths}
    return parents.pop() if len(parents) == 1 and len(paths) > 1 else None


def _text_lines(result: Any) -> str:
    """What a run says, as prose: the read, or a line per action.

    A rendering of what is already in the result, never a second source of truth. The consumer of
    this CLI is a model -- vision.md says so, and a Python API exists underneath for programs --
    and a model reads this at a third of the tokens the JSON costs.
    """
    chunks: list[str] = []
    folder = _shared_directory(result)
    for item in result.results:
        if item.tree is not None:
            if item.tree.text:
                chunks.append(item.tree.text)
                if item.tree.limited_by:
                    # Said, not implied: a tree with nothing under its root looks exactly like an
                    # application that exposes nothing, and the two call for opposite moves.
                    chunks.append(
                        f"# nothing below the root: {item.tree.limited_by} emptied it, "
                        "not the application"
                    )
            elif item.tree.reason is not None:
                shot = item.tree.screenshot
                where = f"; screenshot at {shot.path}" if shot is not None else ""
                chunks.append(f"no tree here ({item.tree.reason.value}){where}")
            continue
        if item.windows is not None:
            if item.windows.windows:
                chunks.append(render.windows_for_a_reader(item.windows.windows))
            elif item.windows.text:
                chunks.append(item.windows.text)
            continue
        if item.error is not None:
            continue  # errors are on stderr, and stdout stays empty
        if item.action.action == "screenshot" and item.screenshot is not None:
            # The path is the answer, and the only part of it worth any tokens.
            shot = item.screenshot
            if shot.of is not None:
                where = f" {shot.box[2]}x{shot.box[3]} of {shot.of}"
            elif shot.box is not None:
                where = f" {shot.box[2]}x{shot.box[3]} at {shot.box[0]},{shot.box[1]}"
            else:
                where = f" {shot.width}x{shot.height}"
            if shot.zoom is not None:
                # `box`'s size is the pre-zoom crop; width/height is what the file now holds.
                where += f" zoom {shot.zoom}x -> {shot.width}x{shot.height}"
            chunks.append(f"{_shorten(shot.path, folder)}{where}{_cursor(shot)}")
            continue
        if item.action.action == "activate" and item.activated:
            chunks.append(
                f"{'would activate ' if not item.performed else 'activated '}{item.activated}"
                f" \u2014 {item.duration_ms:.0f} ms"
            )
            continue
        what = item.action.action + _payload(item)
        if item.matched is not None:
            what += f" {item.matched.role}"
            if item.matched.name:
                what += f" {item.matched.name!r}"
            what += f" at {item.matched.id}"
        how = ""
        if item.via is not None:
            how = " via the platform API" if item.via.value == "action" else " via a coordinate"
            if item.via.value != "action" and item.resolved is not None:
                how += f" ({item.resolved.x}, {item.resolved.y})"
        elif item.resolved is not None and item.resolved_from is None:
            how = f" at ({item.resolved.x}, {item.resolved.y})"
        done = "would " if not item.performed else ""
        # --verify exists to give feedback, so its answer belongs on the line. `unchanged` is the
        # word an agent has to notice: it means the coordinate was stale, and it is what stops it
        # clicking the same wrong pixel forever.
        verified = ""
        if item.change is not None:
            verified = f" \u2014 {_changed(item.change)}"
        elif item.verify_skipped:
            # Silence here would read as "nothing changed". A safety decision that leaves no
            # trace in the output is the one thing this tool does not do.
            verified = " \u2014 not verified (secret)"
        chunks.append(f"{done}{what}{how}{verified} \u2014 {item.duration_ms:.0f} ms")
        if item.screenshot is not None and item.screenshot.path is not None:
            # Already captured and already paid for. Saying where saves the agent asking again,
            # which is the whole reason verify writes it down.
            chunks.append(f"  {_shorten(item.screenshot.path, folder)}{_cursor(item.screenshot)}")

    chunks.append(_summary(result, folder))
    return "\n".join(chunks)


def _cursor(shot: Any) -> str:
    """Where the pointer was drawn, so the agent can check a click against it without looking.

    `marker` is said, never implied: a crosshair carries the position and nothing about the shape,
    and an agent reading a hand into it would be reading something nobody observed.
    """
    cursor = getattr(shot, "cursor", None)
    if cursor is None:
        return ""
    suffix = f" cursor {cursor.x},{cursor.y}"
    return suffix + " marker" if cursor.drawn == "marker" else suffix


def _payload(item: Any) -> str:
    """What this action actually did, on the line that is its only record.

    `key` without its combination, `type` without its text, a `drag` with one of its two points:
    each is blank in exactly the place an agent looks when the screen does not match its model.
    Eleven such lines could not be reconstructed into what a batch had done.
    """
    action = item.action
    name = action.action
    if name == "key":
        return f" {action.combo}"
    if name == "type":
        if action.secret is not None:
            # The count still catches the truncated paste; the name is what an agent debugging a
            # rejected login needs. The value is not here, and no flag puts it here.
            count = item.typed
            chars = f"{count} chars " if count is not None else ""
            return f" {chars}(secret {action.secret})"
        text = action.text
        shown = text if len(text) <= TYPED_TEXT_LIMIT else text[: TYPED_TEXT_LIMIT - 1] + "\u2026"
        # The count is what catches a truncated or a doubled paste; the text is what identifies it.
        return f" {len(text)} chars {shown!r}"
    if name == "drag" and item.resolved is not None and item.resolved_from is not None:
        start, end = item.resolved_from, item.resolved
        return f" ({start.x}, {start.y}) \u2192 ({end.x}, {end.y})"
    if name == "move" and item.resolved is not None:
        return f" ({item.resolved.x}, {item.resolved.y})"
    return ""


def _changed(change: Any) -> str:
    """Where the screen changed, which is what an agent can act on.

    A percentage cannot be compared against what was expected to happen, and rounds a real change
    of a few thousand pixels to `changed 0%`, which reads as a denial.
    """
    if not change.changed:
        return "unchanged"
    if change.bbox is None:
        return "changed"
    left, top, right, bottom = change.bbox
    return f"changed {right - left}x{bottom - top} at {left},{top}"


def _shorten(path: Path | None, folder: Path | None) -> str:
    """The filename when the directory has already been named, the whole path otherwise."""
    if path is None:
        return ""
    return path.name if folder is not None and path.parent == folder else str(path)


def _summary(result: Any, folder: Path | None = None) -> str:
    """The closing line: everything the envelope carried, for about twenty tokens.

    Cheap must not mean lossy. The envelope was dropped because 177 tokens of braces and repeated
    keys is a bad price for it, not because the facts in it were worthless -- and the scale in
    particular is what an agent needs the moment a coordinate lands somewhere surprising.
    """
    screen = result.screen
    scale = f"scale {screen.scale:g}" if screen.scale is not None else "scale unknown"
    where = f"screen {screen.width}x{screen.height}, {scale}"
    state = "ok" if result.ok else f"failed at action {(result.failed_index or 0) + 1}"
    shots = f", screenshots in {folder}" if folder is not None else ""
    return f"{state} — profile {result.profile}, backend {result.backend}, {where}{shots}"


def _run(
    actions: Sequence[Action],
    config: ResolvedConfig,
    verbose: int = 0,
    *,
    fmt: OutputFormat = OutputFormat.TEXT,
) -> NoReturn:
    try:
        session = Session.from_profile(config=config)
    except UseComputerError as exc:
        _fail(exc)
    except Exception as exc:  # a backend can fail to connect in its own vocabulary
        _fail(exc)
    try:
        result = session.run(actions)
    finally:
        session.close()

    if fmt is OutputFormat.JSON:
        # The envelope, for a parser. Measured at 177 tokens before any content, which is why it
        # is no longer what everyone pays by default.
        _emit(as_json(result))
    else:
        text = _text_lines(result)
        if text:
            sys.stdout.write(text + "\n")
            sys.stdout.flush()
    if not result.ok:
        for item in result.results:
            if item.error is not None:
                _say(
                    "[red]{kind}:[/red] {message}",
                    kind=item.error.type,
                    message=item.error.message,
                )
                for candidate in item.error.candidates or ():
                    # A window titled "[draft] Report" or a button named "[x]" would lose its
                    # brackets here, in the very list an agent uses to choose between them.
                    _say(
                        "  [dim]{node}[/dim] {role}{name} at ({x}, {y})",
                        node=candidate.id,
                        role=candidate.role,
                        name=f" {candidate.name!r}" if candidate.name else "",
                        x=candidate.box.x,
                        y=candidate.box.y,
                    )
                for window in item.error.windows or ():
                    _say(
                        "  [dim]{node}[/dim] {app} {title} at ({x}, {y})",
                        node=window.id,
                        app=window.app or window.role,
                        title=repr(window.title) if window.title else "",
                        x=window.box.x,
                        y=window.box.y,
                    )
                if item.error.screenshot is not None:
                    _say(
                        "  [dim]screenshot: {path}[/dim]",
                        path=item.error.screenshot.path,
                    )
        raise typer.Exit(EXIT_FAILURE)
    if verbose:
        _err.print(f"[green]ok[/green] {len(result.results)} action(s)")
    raise typer.Exit(EXIT_OK)


# --- action commands ---------------------------------------------------------------------------


@app.command()
def move(
    x: Annotated[int, typer.Option("--x", help="X coordinate.")],
    y: Annotated[int, typer.Option("--y", help="Y coordinate.")],
    window: WindowOption = None,
    use: UseOption = None,
    space: SpaceOption = None,
    delay: DelayOption = None,
    dry_run: DryRunOption = False,
    verify: VerifyOption = False,
    format: FormatOption = OutputFormat.TEXT,
    verbose: VerboseOption = 0,
) -> None:
    """Move the pointer."""
    config = _config(use, space=space, delay=delay, dry_run=dry_run, verify=verify, verbose=verbose)
    _run(
        [MoveAction(x=x, y=y, space=space, window=_scope(window))], config, verbose, fmt=format
    )


@app.command()
def click(
    x: XOption = None,
    y: YOption = None,
    button: Annotated[MouseButton, typer.Option("--button")] = MouseButton.LEFT,
    id: IdOption = None,
    role: RoleOption = None,
    name: NameOption = None,
    exact: ExactOption = False,
    nth: NthOption = None,
    window: WindowOption = None,
    via: ViaOption = Via.AUTO,
    use: UseOption = None,
    space: SpaceOption = None,
    delay: DelayOption = None,
    dry_run: DryRunOption = False,
    verify: VerifyOption = False,
    format: FormatOption = OutputFormat.TEXT,
    verbose: VerboseOption = 0,
) -> None:
    """Click an element, a coordinate, or where the pointer already is."""
    config = _config(use, space=space, delay=delay, dry_run=dry_run, verify=verify, verbose=verbose)
    selector = _selector(id, role, name, exact, nth, window)
    _run(
        [_build(ClickAction, selector, via, window=window, x=x, y=y, space=space, button=button)],
        config,
        verbose,
        fmt=format,
    )


@app.command("double-click")
def double_click(
    x: XOption = None,
    y: YOption = None,
    id: IdOption = None,
    role: RoleOption = None,
    name: NameOption = None,
    exact: ExactOption = False,
    nth: NthOption = None,
    window: WindowOption = None,
    via: ViaOption = Via.AUTO,
    use: UseOption = None,
    space: SpaceOption = None,
    delay: DelayOption = None,
    dry_run: DryRunOption = False,
    verify: VerifyOption = False,
    format: FormatOption = OutputFormat.TEXT,
    verbose: VerboseOption = 0,
) -> None:
    """Double-click an element or a coordinate."""
    config = _config(use, space=space, delay=delay, dry_run=dry_run, verify=verify, verbose=verbose)
    selector = _selector(id, role, name, exact, nth, window)
    action = _build(DoubleClickAction, selector, via, window=window, x=x, y=y, space=space)
    _run([action], config, verbose, fmt=format)


@app.command("right-click")
def right_click(
    x: XOption = None,
    y: YOption = None,
    id: IdOption = None,
    role: RoleOption = None,
    name: NameOption = None,
    exact: ExactOption = False,
    nth: NthOption = None,
    window: WindowOption = None,
    via: ViaOption = Via.AUTO,
    use: UseOption = None,
    space: SpaceOption = None,
    delay: DelayOption = None,
    dry_run: DryRunOption = False,
    verify: VerifyOption = False,
    format: FormatOption = OutputFormat.TEXT,
    verbose: VerboseOption = 0,
) -> None:
    """Click an element or a coordinate with the secondary button."""
    config = _config(use, space=space, delay=delay, dry_run=dry_run, verify=verify, verbose=verbose)
    selector = _selector(id, role, name, exact, nth, window)
    action = _build(RightClickAction, selector, via, window=window, x=x, y=y, space=space)
    _run([action], config, verbose, fmt=format)


@app.command()
def drag(
    from_x: Annotated[int | None, typer.Option("--from-x")] = None,
    from_y: Annotated[int | None, typer.Option("--from-y")] = None,
    to_x: Annotated[int | None, typer.Option("--to-x")] = None,
    to_y: Annotated[int | None, typer.Option("--to-y")] = None,
    button: Annotated[MouseButton, typer.Option("--button")] = MouseButton.LEFT,
    window: WindowOption = None,
    use: UseOption = None,
    space: SpaceOption = None,
    delay: DelayOption = None,
    dry_run: DryRunOption = False,
    verify: VerifyOption = False,
    format: FormatOption = OutputFormat.TEXT,
    verbose: VerboseOption = 0,
) -> None:
    """Press, move, release."""
    from_x = _required(from_x, "--from-x")
    from_y = _required(from_y, "--from-y")
    to_x = _required(to_x, "--to-x")
    to_y = _required(to_y, "--to-y")
    config = _config(use, space=space, delay=delay, dry_run=dry_run, verify=verify, verbose=verbose)
    action = DragAction(
        from_x=from_x, from_y=from_y, to_x=to_x, to_y=to_y, space=space, button=button,
        window=_scope(window),
    )
    _run([action], config, verbose, fmt=format)


@app.command()
def scroll(
    amount: Annotated[int | None, typer.Option("--amount")] = None,
    direction: Annotated[ScrollDirection, typer.Option("--direction")] = ScrollDirection.DOWN,
    x: XOption = None,
    y: YOption = None,
    id: IdOption = None,
    role: RoleOption = None,
    name: NameOption = None,
    exact: ExactOption = False,
    nth: NthOption = None,
    window: WindowOption = None,
    via: ViaOption = Via.AUTO,
    use: UseOption = None,
    space: SpaceOption = None,
    delay: DelayOption = None,
    dry_run: DryRunOption = False,
    verify: VerifyOption = False,
    format: FormatOption = OutputFormat.TEXT,
    verbose: VerboseOption = 0,
) -> None:
    """Scroll, at an element or a coordinate."""
    amount = _required(amount, "--amount")
    config = _config(use, space=space, delay=delay, dry_run=dry_run, verify=verify, verbose=verbose)
    selector = _selector(id, role, name, exact, nth, window)
    _run(
        [
            _build(
                ScrollAction, selector, via, window=window, amount=amount,
                direction=direction, x=x, y=y, space=space,
            )
        ],
        config,
        verbose,
        fmt=format,
    )


@app.command("type")
def type_text(
    text: Annotated[str | None, typer.Option("--text")] = None,
    secret: SecretOption = None,
    rate: Annotated[
        float | None, typer.Option("--rate", help="Seconds between keystrokes.")
    ] = None,
    use: UseOption = None,
    delay: DelayOption = None,
    dry_run: DryRunOption = False,
    verify: VerifyOption = False,
    format: FormatOption = OutputFormat.TEXT,
    verbose: VerboseOption = 0,
) -> None:
    """Type literal text, or a stored secret. For shortcuts use `key`."""
    _one_source(text, secret, "--text")
    config = _config(use, delay=delay, dry_run=dry_run, verify=verify, verbose=verbose)
    _run([TypeAction(text=text, secret=secret, rate=rate)], config, verbose, fmt=format)


@app.command()
def key(
    combo: Annotated[str, typer.Argument(help="A key combination, e.g. ctrl+shift+t.")],
    use: UseOption = None,
    delay: DelayOption = None,
    dry_run: DryRunOption = False,
    verify: VerifyOption = False,
    format: FormatOption = OutputFormat.TEXT,
    verbose: VerboseOption = 0,
) -> None:
    """Press a key combination."""
    config = _config(use, delay=delay, dry_run=dry_run, verify=verify, verbose=verbose)
    try:
        action = KeyAction(combo=combo)
    except Exception as exc:
        _err.print(f"[red]error:[/red] {exc}")
        raise typer.Exit(EXIT_USAGE) from exc
    _run([action], config, verbose, fmt=format)


@app.command()
def screenshot(
    out: Annotated[
        Path | None,
        typer.Option("--out", help="Write the PNG here. Otherwise the screenshot directory."),
    ] = None,
    of: Annotated[
        str | None,
        typer.Option("--of", help="Crop to this node's box, from `tree`."),
    ] = None,
    pad: Annotated[int, typer.Option("--pad", help="Grow the crop by N pixels each side.")] = 0,
    x: Annotated[
        int | None,
        typer.Option("--x", help="Crop centred on this point, in screenshot pixels."),
    ] = None,
    y: Annotated[int | None, typer.Option("--y", help="Paired with --x.")] = None,
    radius: Annotated[
        int, typer.Option("--radius", help="Half the side of the crop around --x/--y.")
    ] = DEFAULT_ZOOM_RADIUS,
    zoom: Annotated[
        int | None,
        typer.Option(
            "--zoom", help="Magnify the crop by this factor. Needs --of or --x/--y."
        ),
    ] = None,
    window: WindowOption = None,
    no_cursor: Annotated[
        bool, typer.Option("--no-cursor", help="Leave the mouse pointer out of the picture.")
    ] = False,
    use: UseOption = None,
    format: FormatOption = OutputFormat.TEXT,
    verbose: VerboseOption = 0,
) -> None:
    """Capture the current screen to a file and report its path."""
    config = _config(use, verbose=verbose)
    try:
        action = ScreenshotAction(
            out=out,
            of=of,
            pad=pad,
            x=x,
            y=y,
            radius=radius,
            zoom=zoom,
            window=TreeScope.parse(window),
            cursor=False if no_cursor else None,
        )
    except Exception as exc:
        _err.print(f"[red]error:[/red] {exc}")
        raise typer.Exit(EXIT_USAGE) from exc
    _run([action], config, verbose, fmt=format)


@app.command()
def activate(
    window: WindowOption = None,
    use: UseOption = None,
    delay: DelayOption = None,
    dry_run: DryRunOption = False,
    verify: VerifyOption = False,
    format: FormatOption = OutputFormat.TEXT,
    verbose: VerboseOption = 0,
) -> None:
    """Bring a window forward and give it keyboard focus."""
    config = _config(use, delay=delay, dry_run=dry_run, verify=verify, verbose=verbose)
    _run(
        [ActivateAction(window=_required(window, "--window"))],
        config,
        verbose,
        fmt=format,
    )


# --- element commands ---------------------------------------------------------------------------


@app.command()
def windows(
    format: FormatOption = OutputFormat.TEXT,
    use: UseOption = None,
    verbose: VerboseOption = 0,
) -> None:
    """List what is open. Make this call first: it costs a fraction of a tree."""
    config = _config(use, verbose=verbose)
    # A reader gets columns, which needs the objects to lay out; the packed line is for the
    # agent, which is not the one asking here.
    # A reader gets columns, which needs the objects to lay out.
    _run([WindowsAction(format=OutputFormat.JSON)], config, verbose, fmt=format)


@app.command()
def tree(
    window: WindowOption = None,
    depth: Annotated[int | None, typer.Option("--depth", help="Maximum depth.")] = None,
    role: RoleOption = None,
    name: NameOption = None,
    of: Annotated[
        str | None, typer.Option("--of", help="Re-enter at a node id from an earlier tree.")
    ] = None,
    full: Annotated[
        bool,
        typer.Option("--full", help="Everything: no pruning, no budget, all fields, all subtrees."),
    ] = False,
    out: Annotated[
        Path | None, typer.Option("--out", help="Write the tree JSON here and return its path.")
    ] = None,
    no_fallback: Annotated[
        bool, typer.Option("--no-fallback", help="Do not capture a screenshot when there is none.")
    ] = False,
    format: FormatOption = OutputFormat.TEXT,
    use: UseOption = None,
    verbose: VerboseOption = 0,
) -> None:
    """Read the accessibility tree of the focused window."""
    config = _config(use, verbose=verbose)
    _run(
        [
            TreeAction(
                window=TreeScope.parse(window),
                depth=depth,
                role=role,
                name=name,
                of=of,
                full=full,
                out=out,
                fallback=False if no_fallback else None,
                format=format,
            )
        ],
        config,
        verbose,
        fmt=format,
    )


def _element_command(kind: Any, help_text: str) -> Any:
    """Every element-only action takes the same flags; declaring them once keeps them the same."""

    def command(
        id: IdOption = None,
        role: RoleOption = None,
        name: NameOption = None,
        exact: ExactOption = False,
        nth: NthOption = None,
        window: WindowOption = None,
        use: UseOption = None,
        delay: DelayOption = None,
        dry_run: DryRunOption = False,
        verify: VerifyOption = False,
        format: FormatOption = OutputFormat.TEXT,
        verbose: VerboseOption = 0,
    ) -> None:
        config = _config(use, delay=delay, dry_run=dry_run, verify=verify, verbose=verbose)
        selector = _require_selector(id, role, name, exact, nth, window)
        _run([kind(selector=selector)], config, verbose, fmt=format)

    command.__doc__ = help_text
    command.__name__ = kind.__name__
    return command


@app.command("set-value")
def set_value(
    value: Annotated[
        str | None,
        typer.Option("--value", help="The text to assign."),
    ] = None,
    secret: SecretOption = None,
    id: IdOption = None,
    role: RoleOption = None,
    name: NameOption = None,
    exact: ExactOption = False,
    nth: NthOption = None,
    window: WindowOption = None,
    use: UseOption = None,
    delay: DelayOption = None,
    dry_run: DryRunOption = False,
    verify: VerifyOption = False,
    format: FormatOption = OutputFormat.TEXT,
    verbose: VerboseOption = 0,
) -> None:
    """Assign a value atomically, without keystrokes.

    Not a faster `type`: this emits no key events, and some applications only validate on them.
    """
    _one_source(value, secret, "--value")
    config = _config(use, delay=delay, dry_run=dry_run, verify=verify, verbose=verbose)
    selector = _require_selector(id, role, name, exact, nth, window)
    _run(
        [SetValueAction(selector=selector, value=value, secret=secret)],
        config,
        verbose,
        fmt=format,
    )


app.command("focus")(_element_command(FocusAction, "Give keyboard focus to an element."))
app.command("toggle")(_element_command(ToggleAction, "Flip a checkbox, switch or toggle button."))
app.command("expand")(
    _element_command(ExpandAction, "Open a disclosure, combo box or tree item.")
)
app.command("collapse")(_element_command(CollapseAction, "Close one."))
app.command("select")(
    _element_command(SelectAction, "Select an item in a list, tab strip or menu.")
)
app.command("show-menu")(
    _element_command(ShowMenuAction, "Open an element's context menu through the platform.")
)


@app.command()
def prune(
    keep: Annotated[int, typer.Option("--keep", help="Leave the most recent N.")] = 0,
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Say what would go; remove nothing.")
    ] = False,
    use: UseOption = None,
    verbose: VerboseOption = 0,
) -> None:
    """Remove the screenshots this tool wrote. Only those, and never the directory."""
    config = _config(use, verbose=verbose)
    settings = config.settings
    directory = settings.screenshot_dir or default_screenshot_dir()
    result = prune_screenshots(directory, keep=keep, dry_run=dry_run)
    sys.stdout.write(result.describe() + "\n")
    raise typer.Exit(EXIT_OK)


@app.command()
def batch(
    source: Annotated[str, typer.Argument(metavar="PATH|-", help="JSON array of actions, or -.")],
    continue_on_error: Annotated[
        bool, typer.Option("--continue-on-error", help="Run the rest after a failure.")
    ] = False,
    use: UseOption = None,
    space: SpaceOption = None,
    delay: DelayOption = None,
    dry_run: DryRunOption = False,
    verify: VerifyOption = False,
    format: FormatOption = OutputFormat.TEXT,
    verbose: VerboseOption = 0,
) -> None:
    """Run a batch of actions over one connection."""
    raw = _read_stdin() if source == "-" else _read_file(source)
    try:
        payload = normalise_action_names(json.loads(raw))
        # Named before the union gets a chance: its own error is four hundred characters listing
        # every variant except the one the caller should have written.
        check_action_names(payload)
        actions = ActionListAdapter.validate_python(payload)
    except ValueError as exc:
        _say(
            "[red]error:[/red] {source} is not a valid action list: {exc}",
            source=source,
            exc=exc,
        )
        raise typer.Exit(EXIT_USAGE) from exc
    config = _config(
        use,
        space=space,
        delay=delay,
        dry_run=dry_run,
        verify=verify,
        continue_on_error=continue_on_error,
        verbose=verbose,
    )
    _run(actions, config, verbose, fmt=format)


def _read_stdin() -> str:
    """The piped action list, with any byte order mark taken off the front.

    A BOM is what an ordinary Windows shell puts there: `echo '[...]' | use-computer -`, the
    form the README teaches, arrives with one and `json.loads` refuses the whole batch over a
    character nobody typed. `utf-8-sig` is the same decoder applied to a file for the same
    reason; on stdin the text has already been decoded, so the mark comes off as a character.
    """
    return sys.stdin.read().lstrip("\ufeff")


def _read_file(source: str) -> str:
    path = Path(source)
    try:
        # utf-8-sig, not utf-8: a JSON file written by PowerShell or Notepad starts with a BOM.
        return path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        _say("[red]error:[/red] cannot read {source}: {exc}", source=source, exc=exc)
        raise typer.Exit(EXIT_USAGE) from exc


# --- config ------------------------------------------------------------------------------------


@config_app.command("init")
def config_init(
    backend: Annotated[
        BackendKind | None,
        typer.Option("--backend", help="Backend to configure. Given, nothing is asked."),
    ] = None,
    profile: Annotated[
        str | None, typer.Option("--profile", help="Profile name. Defaults to the backend name.")
    ] = None,
    host: Annotated[str | None, typer.Option("--host", help="VNC host.")] = None,
    port: Annotated[int, typer.Option("--port", help="VNC port.")] = 5900,
    allow_local: Annotated[
        bool, typer.Option("--allow-local", help="Opt in to driving this machine.")
    ] = False,
    dir: DirOption = None,
    no_probe: Annotated[
        bool, typer.Option("--no-probe", help="Skip opening the backend afterwards.")
    ] = False,
    force: Annotated[bool, typer.Option("--force", help="Replace an existing config.")] = False,
) -> None:
    """Write a config, then prove it works."""
    root = dir or Path.cwd()
    interactive = backend is None and _stdin_is_a_tty()

    if interactive:
        kind, profile_name, host, port, allow_local, password = _ask(profile, port)
    else:
        if backend is None:
            _err.print(
                "[red]error:[/red] no backend given and stdin is not a terminal. Pass "
                "--backend local|vnc (and --host for vnc, or --allow-local for local)."
            )
            raise typer.Exit(EXIT_USAGE)
        kind = backend
        profile_name = profile or kind.value
        password = None
        if kind is BackendKind.VNC and not host:
            _err.print("[red]error:[/red] --backend vnc needs --host.")
            raise typer.Exit(EXIT_USAGE)
        if kind is BackendKind.LOCAL and not allow_local:
            _err.print(
                "[red]error:[/red] the local backend moves this machine's pointer and types on "
                "its keyboard. Pass --allow-local to opt in."
            )
            raise typer.Exit(EXIT_USAGE)

    try:
        config_path, env_path = write_initial_config(
            root,
            profile_name,
            kind.value,
            host=host,
            port=port,
            allow_local=allow_local,
            password=password,
            force=force,
        )
    except UseComputerError as exc:
        _fail(exc)

    payload: dict[str, Any] = {
        "action": "init",
        "config-file": str(config_path),
        "env-file": str(env_path) if env_path else None,
        "profile": profile_name,
        "backend": kind.value,
        "probe": None,
    }

    if no_probe:
        _emit(payload)
        _report_next_steps(kind, profile_name, env_path is None)
        raise typer.Exit(EXIT_OK)

    probe = _probe(root, profile_name)
    payload["probe"] = probe
    _emit(payload)
    if not probe["ok"]:
        _say("[red]probe failed:[/red] {error}", error=probe["error"])
        _say(
            "[dim]{path} was written; correct it and try again.[/dim]",
            path=config_path,
        )
        raise typer.Exit(EXIT_FAILURE)
    _report_next_steps(kind, profile_name, env_path is None)
    raise typer.Exit(EXIT_OK)


def _ask(
    profile: str | None, port: int
) -> tuple[BackendKind, str, str | None, int, bool, str | None]:
    """The guided half. Every question goes to stderr; stdout stays JSON."""
    _err.print("[bold]use-computer setup[/bold]")
    kind = _prompt_backend()
    host: str | None = None
    password: str | None = None
    allow_local = False

    if kind is BackendKind.VNC:
        host = typer.prompt("VNC host", err=True)
        port = int(typer.prompt("VNC port", default=port, err=True))
        password = (
            typer.prompt(
                "VNC password (leave empty for none; it is written to .use-computer/.env)",
                default="",
                hide_input=True,
                show_default=False,
                err=True,
            )
            or None
        )
    else:
        # Asked out loud. An opt-in nobody was asked for is not an opt-in.
        _err.print(
            "[yellow]The local backend moves this machine's pointer and types on its "
            "keyboard.[/yellow]"
        )
        allow_local = typer.confirm("Enable it?", default=False, err=True)
        if not allow_local:
            _err.print("[dim]Aborted: a local profile without the opt-in cannot run.[/dim]")
            raise typer.Exit(EXIT_OK)

    name = profile or typer.prompt("Profile name", default=kind.value, err=True)
    return kind, name, host, port, allow_local, password


def _stdin_is_a_tty() -> bool:
    """Whether there is a human to ask. Indirect so it can be exercised in tests."""
    return sys.stdin.isatty()


def _prompt_backend() -> BackendKind:
    """Ask until the answer is one of the backends.

    Validated here rather than with click's Choice: click is typer's dependency, not ours, and
    importing someone else's transitive dependency is how it breaks when they drop it.
    """
    choices = [kind.value for kind in BackendKind]
    while True:
        answer = typer.prompt(
            "Backend: local drives this machine, vnc drives a remote framebuffer",
            default=BackendKind.LOCAL.value,
            err=True,
        ).strip().lower()
        if answer in choices:
            return BackendKind(answer)
        _say(
            "[red]{answer} is not a backend.[/red] Choose one of: {choices}",
            answer=repr(answer),
            choices=", ".join(choices),
        )


def _probe(root: Path, profile: str) -> dict[str, Any]:
    """Open the backend just configured and report what it sees.

    A scale that cannot be derived is the most expensive failure this tool has, so setup is
    where it should surface -- not the first click.
    """
    try:
        resolved = load_config(profile=profile, start=root)
        session = Session.from_profile(config=resolved)
    except Exception as exc:
        return {"ok": False, "screen": None, "error": f"{type(exc).__name__}: {exc}"}
    try:
        screen = session.screen
    except Exception as exc:
        return {"ok": False, "screen": None, "error": f"{type(exc).__name__}: {exc}"}
    finally:
        session.close()
    if screen.scale is None:
        return {
            "ok": False,
            "screen": screen.model_dump(mode="json"),
            "error": (
                f"the backend reports {screen.width}x{screen.height} actuation units and "
                f"{screen.screenshot_width}x{screen.screenshot_height} screenshot pixels, from "
                "which no consistent scale can be derived. Set `scale` explicitly in the profile."
            ),
        }
    return {"ok": True, "screen": screen.model_dump(mode="json"), "error": None}


def _report_next_steps(kind: BackendKind, profile: str, needs_password: bool) -> None:
    if kind is BackendKind.VNC and needs_password:
        _err.print(
            f"[dim]If the server needs a password, set "
            f"{profile_env_var(profile, 'password')} or put it in .use-computer/.env[/dim]"
        )
    _say("[green]ready[/green] try: use-computer screenshot --use {profile}", profile=profile)


@config_app.command("show")
def config_show(
    use: UseOption = None, format: FormatOption = OutputFormat.TEXT
) -> None:
    """Print every resolved value, the layer it came from, and the variable that overrides it."""
    try:
        resolved = _config(use)
    except UseComputerError as exc:
        _fail(exc)
    payload = resolved.show()
    if format is OutputFormat.JSON:
        _emit(payload)
        return
    # This is the command named first when a profile misbehaves, so it is the worst one to answer
    # with two kilobytes on one line.
    _write(render.config(payload))


# --- secrets -----------------------------------------------------------------------------------
# One invariant holds this group together: a secret never enters the agent's context. It leaves the
# store into the keyboard (`--secret`) or into another command's argument through a shell
# substitution (`secret get`), and `list` knows only names. `get` adds nothing a process running as
# the user could not already do with `type --secret`; what keeps it out of the agent's context is
# the skill, which teaches that it runs only inside `$(...)`.

ProjectStoreOption = Annotated[
    bool,
    typer.Option("--project", help="Use this project's store instead of the global one."),
]


@secret_app.command("set")
def secret_set(
    name: Annotated[str, typer.Argument(help="The name actions will refer to.")],
    project: ProjectStoreOption = False,
) -> None:
    """Store a secret, read from stdin. Never pass the value as an argument.

    An argument is visible in `ps` for the life of the process and is written to the shell
    history verbatim -- the same reason `config init` has no `--password`.
    """
    try:
        check_name(name)
        store = store_for(project)
    except UseComputerError as exc:
        _fail(exc)
    value = getpass("Value: ", stream=sys.stderr) if _stdin_is_a_tty() else _read_stdin()
    value = value.strip("\r\n")
    if not value:
        _err.print("[red]error:[/red] no value given; a secret cannot be empty")
        raise typer.Exit(EXIT_USAGE)
    try:
        store.put(name, value)
    except OSError as exc:
        _fail(exc)
    _write(f"stored {name} in {store.path}")


@secret_app.command("list")
def secret_list(format: FormatOption = OutputFormat.TEXT) -> None:
    """List stored secrets by name. Never a value."""
    entries = Secrets().entries()
    if format is OutputFormat.JSON:
        _emit(
            {
                "secrets": [
                    {
                        "name": entry.name,
                        "store": entry.store,
                        "set-at": entry.set_at.isoformat() if entry.set_at else None,
                    }
                    for entry in entries
                ]
            }
        )
        return
    _write(render.secrets(entries))


@secret_app.command("get")
def secret_get(
    name: Annotated[str, typer.Argument(help="The secret to print.")],
) -> None:
    """Print one secret, raw, for a shell substitution: `fill "$(use-computer secret get NAME)"`.

    Only ever inside `$(...)`, as the argument of the command that uses it: run bare, the value
    lands in the agent's context. No trailing newline, so a pipe receives the exact bytes.
    """
    try:
        value = Secrets().require(check_name(name))
    except UseComputerError as exc:
        _fail(exc)
    sys.stdout.write(value.get_secret_value())
    sys.stdout.flush()


@secret_app.command("rm")
def secret_rm(
    name: Annotated[str, typer.Argument(help="The secret to remove.")],
    project: ProjectStoreOption = False,
) -> None:
    """Remove a stored secret."""
    try:
        store = store_for(project)
    except UseComputerError as exc:
        _fail(exc)
    if not store.remove(name):
        _say("[red]error:[/red] no secret named {name} in {path}", name=name, path=store.path)
        raise typer.Exit(EXIT_FAILURE)
    _write(f"removed {name} from {store.path}")


# --- skill -------------------------------------------------------------------------------------

ScopeOption = Annotated[Scope, typer.Option("--scope", help="Where to install the skill.")]
DirOption = Annotated[
    Path | None, typer.Option("--dir", help="Skills directory, overriding the scope.")
]


@skill_app.command("install")
def skill_install_command(
    scope: ScopeOption = Scope.PROJECT,
    dir: DirOption = None,
    force: Annotated[bool, typer.Option("--force", help="Overwrite an existing copy.")] = False,
    format: FormatOption = OutputFormat.TEXT,
) -> None:
    """Install the bundled skill."""
    try:
        state = skill_install(scope, override=dir, force=force)
    except UseComputerError as exc:
        _fail(exc)
    _skill_say("install", state, format)


@skill_app.command("update")
def skill_update_command(
    scope: ScopeOption = Scope.PROJECT,
    dir: DirOption = None,
    format: FormatOption = OutputFormat.TEXT,
) -> None:
    """Refresh an installed skill from the bundled copy."""
    try:
        state = skill_update(scope, override=dir)
    except UseComputerError as exc:
        _fail(exc)
    _skill_say("update", state, format)


@skill_app.command("remove")
def skill_remove_command(
    scope: ScopeOption = Scope.PROJECT,
    dir: DirOption = None,
    format: FormatOption = OutputFormat.TEXT,
) -> None:
    """Remove an installed skill."""
    try:
        state = skill_remove(scope, override=dir)
    except UseComputerError as exc:
        _fail(exc)
    _skill_say("remove", state, format)


@skill_app.command("status")
def skill_status_command(
    scope: ScopeOption = Scope.PROJECT,
    dir: DirOption = None,
    format: FormatOption = OutputFormat.TEXT,
) -> None:
    """Report whether the skill is installed and current."""
    state = skill_status(scope, override=dir)
    _skill_say("status", state, format)


def _skill_say(action: str, state: Any, format: OutputFormat) -> None:
    """The skill commands answer in text like everything else.

    This is the command an agent runs to find out whether its own instructions are current, and it
    was the last one still replying with a JSON object. A contract with three exceptions is not a
    contract.
    """
    payload = {"action": action, **_skill_json(state)}
    if format is OutputFormat.JSON:
        _emit(payload)
        return
    _write(render.skill(payload))


def _skill_json(state: Any) -> dict[str, Any]:
    return {
        "scope": state.scope.value,
        "path": str(state.path),
        "status": state.status,
        "installed": state.installed,
        "up-to-date": state.up_to_date,
    }


# --- entry point -------------------------------------------------------------------------------

#: Every name argv may start with. Anything else is an argument to the default command.
_COMMANDS = frozenset(
    {
        "move",
        "click",
        "double-click",
        "right-click",
        "drag",
        "scroll",
        "type",
        "key",
        "screenshot",
        "prune",
        "tree",
        "windows",
        "focus",
        "toggle",
        "expand",
        "collapse",
        "select",
        "set-value",
        "show-menu",
        "activate",
        "batch",
        "config",
        "secret",
        "skill",
    }
)


def apply_default_command(argv: list[str]) -> list[str]:
    """Insert the default command when argv looks like a batch source, not a mistyped command.

    This is why the entry point exists: it is the supported way to have a default command in
    typer, and it keeps working across the versions that changed how typer builds its group.

    "Looks like a batch source" is `-` (stdin) or a path that exists -- never a bare word that
    merely isn't a recognised command. Without that check `use-computer bda-command --help`
    silently became `batch bda-command --help` and showed batch's help, as if `bda-command` had
    been understood; a typo left unrewritten instead reaches typer's own dispatch, which reports
    "No such command" for what was actually typed. A batch file that does not exist yet is the
    trade: it now gets the same "no such command" rather than a file-not-found, since nothing in
    the bare word itself says which mistake it is.
    """
    if len(argv) < 2:
        return argv
    first = argv[1]
    if first in _COMMANDS or first.startswith("-") and first != "-":
        return argv
    if first == "-" or Path(first).is_file():
        return [argv[0], DEFAULT_COMMAND, *argv[1:]]
    return argv


def main() -> None:
    """Console-script entry point."""
    sys.argv = apply_default_command(sys.argv)
    app()


if __name__ == "__main__":  # pragma: no cover
    main()
