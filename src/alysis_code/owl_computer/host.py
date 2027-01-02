"""The owl computers of one host: each owl's own computer, kept and stopped when idle.

One owl has one computer, never shared with another owl.

A host that manages who uses an owl's computer itself (the Owls harness does, with its own
leases and idle timer) just calls its tools: each call runs on the owl's computer, one at a time,
and the computer stays on until the host stops it. A host that wants this one to decide begins a
**turn** of the owl before it uses the computer and ends it when the answer is done, however it
ends: the turn holds the computer, a second turn of the same owl is refused (``Busy``) until it
ends, and a computer no turn has used for ``idle_seconds`` is stopped. Either way, stopping
saves the workspace, and the computer starts again from there.

Where the computers can sleep with their memory (the Cloud, cloud.py), stopping one puts it to
sleep instead: its programs, its browser and its sign-ins are there when the owl's next work wakes
it, also after this host was restarted or ended unexpectedly. It is deleted only with its owl.

The computers and their tools are the old Owls runtime's (``bots/cloud_desktop.py``,
``bots/desktop.py``), used unchanged: the same VM drivers, image, desktop and tool rules.
"""

from __future__ import annotations

import hmac
import secrets
import shlex
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from ..bots.browser import BrowserComputers
from ..bots.browser_tools import DEFINITIONS as BROWSER_DEFINITIONS
from ..bots.browser_tools import NO_WEBSITE_APPROVAL_TOOLS, BrowserNotSent
from ..bots.cloud_desktop import CloudDesktopFactory, CloudDesktopFiles
from ..bots.compute import ComputerSpec
from ..bots.computer import ComputerControlPause, ComputerViews
from ..bots.desktop import DEFINITIONS, DesktopComputers
from ..bots.desktop_linux import ComputerRefused, DesktopError, DesktopNotSent
from ..bots.human_input import paste_ignored
from ..bots.local_resources import CPU_PER_COMPUTER, MEMORY_PER_COMPUTER
from ..cancellation import CooperativeCancellationError, EventCancellationToken
from .browser_storage import OwlBrowserStorage
from .browser_storage import remove as remove_browser_storage
from .sending import owl_step_sends
from .state import HostState, owl_key

# The longest a stopped turn's tool call keeps going: a running command's own grace.
DEFAULT_IDLE_SECONDS = 300
WORKSPACE = "/workspace"
IDLE_CHECK_SECONDS = 5
# How long giving control back waits for what the person typed to reach the computer: well
# inside the owl host's own wait for the answer (owl-computer/host.ts, two minutes).
TYPING_DRAIN_SECONDS = 60
TOOL_NAMES = (*DEFINITIONS, *BROWSER_DEFINITIONS)
# Said of each tool of the owl's own computer (person_request.py), and of the ones among them that
# give no input a website could receive.
OWN_COMPUTER_META = {"alysis": {"ownComputer": True}}
NO_WEBSITE_INPUT_META = {"alysis": {"ownComputer": True, "noWebsiteInput": True}}
# Of those, the looks that show what its screen or its browser's page shows now (not its
# clipboard, programs, files or list of pages): such a look shows what an earlier step there did.
SHOWS_SCREEN = frozenset({"computer_observe", "browser_observe", "browser_screenshot"})
SHOWS_SCREEN_META = {"alysis": {"ownComputer": True, "noWebsiteInput": True, "showsScreen": True}}
# What an owl may still do on its computer while the person drives it and lets it look: see the
# whole screen. Nothing that opens or starts anything, so not the browser's own looks, which start
# the browser when it is closed.
LOOKS_WHILE_DRIVING = frozenset({"computer_observe"})
CONTROL_HELD = "The person has taken control of this computer. Wait until they give it back."
CONTROL_HELD_LOOKING = (
    "The person is driving this computer and lets you look: computer_observe shows the screen, "
    "but nothing else runs on it until they give it back."
)
# Of the tools that give no website input, its browser's moving about and reading: opening an
# address, going back or forward, scrolling, switching or closing a page, reading it. One that
# fails has changed nothing a website or the person receives, as a failed web read hasn't
# (``onlyBrowses``); its programs, files and commands may have.
ONLY_BROWSES = NO_WEBSITE_APPROVAL_TOOLS
# Of those same tools, its commands, programs and files: what came of such a step is in its own
# answer (an exit code, what it printed, the file it saved), not on the screen (``tellsOutcome``).
TELLS_OUTCOME = frozenset(
    {
        "computer_run",
        "computer_launch",
        "computer_process",
        "computer_stop_process",
        "computer_import_file",
        "computer_save_file",
        "computer_check_file",
        "computer_read_clipboard",
    }
)
# Of those, a program that was only started has done nothing yet that its answer could tell: a
# later step there or a look does (``onlyStarts``).
ONLY_STARTS = frozenset({"computer_launch"})
# The tools an owl reaches for first, listed first: look at the screen, open a page and read it, act
# on the page, then on the desktop, and keep a file. An engine may send only a server's first tools
# with every request and share a small budget among the servers a host mounts
# (agent/tool_discovery.py), so these come before the rest, which wait behind its tool search.
FIRST_TOOLS = (
    "computer_observe",
    "browser_navigate",
    "browser_observe",
    "browser_click",
    "browser_type",
    "browser_key",
    "browser_scroll",
    "computer_click",
    "computer_type",
    "computer_key",
    "computer_scroll",
    "computer_launch",
    "browser_select",
    "browser_fill",
    "browser_pages",
    "browser_switch_page",
    "browser_screenshot",
    "computer_run",
    "computer_save_file",
    "computer_check_file",
)
_FIRST_RANK = {name: rank for rank, name in enumerate(FIRST_TOOLS)}
# A tool whose result tells the owl to go on with another: wherever an engine sends the first
# one up front, it sends the other with it (``_meta.alysis.upFrontWith``), so text an owl
# entered can always be sent with its key.
UP_FRONT_WITH = {
    "browser_type": ("browser_key",),
    "browser_fill": ("browser_key",),
    "computer_type": ("computer_key",),
}


def _with_companions(meta: dict, companions: tuple[str, ...]) -> dict:
    if not companions:
        return meta
    return {"alysis": {**meta["alysis"], "upFrontWith": list(companions)}}


def _marked(meta: dict, name: str) -> dict:
    marks = {
        mark: True
        for mark, names in (
            ("onlyBrowses", ONLY_BROWSES),
            ("tellsOutcome", TELLS_OUTCOME),
            ("onlyStarts", ONLY_STARTS),
        )
        if name in names
    }
    return {"alysis": {**meta["alysis"], **marks}} if marks else meta


# What the owl's receipts say becomes of its computer after a reply. A turn's end closes nothing
# here: the computer stays on as it is until it has gone unused for a while, and then it sleeps
# with its memory (where computers can) or is stopped with its workspace saved.
AFTER_REPLY = (
    "This receipt describes the computer at observation time. The computer stays on after your "
    "reply, with its applications and browser pages as they are until something changes them."
)
AFTER_REPLY_SLEEPS = (
    f"{AFTER_REPLY} After a while unused it sleeps with its memory, and its applications, pages "
    "and sign-ins are normally still there when it wakes."
)
AFTER_REPLY_STOPS = (
    f"{AFTER_REPLY} After a while unused it is stopped, which closes its applications and pages."
)
BROWSER_SLEEPS = (
    "This browser is a window on your computer's desktop. It stays open after your reply, and its "
    "tabs and sign-ins are kept while the computer sleeps."
)
BROWSER_STOPS = (
    "This browser is a window on your computer's desktop. It stays open after your reply until "
    "the computer is stopped after a while unused, which closes its tabs. Its sign-ins and website "
    "storage are kept for its next start when the computer stops normally."
)


def stays_inside(name: str) -> bool:
    """Whether a tool is one of the owl's own computer's: its programs, files, windows, screen,
    keyboard and pointer, and its browser. All of it is inside the owl's own computer, so the
    person's own request is the permission for every one of them (person_request.py), input to
    the websites its browser opens included; before a step there that pays, buys, sends or
    posts as the person, the owl asks them itself (owl_rules.py). A tool these lists don't know
    never says so."""
    return name in DEFINITIONS or name in BROWSER_DEFINITIONS


# The desktop tools that give no pointer or keyboard input: its files, commands, programs, windows
# and clipboard, and looking at its screen. Pointer and keyboard input lands in whichever window
# is under it or has the keyboard, and the owl's browser is one of the windows on its one desktop.
DESKTOP_NO_INPUT = frozenset(
    {
        "computer_check_file",
        "computer_import_file",
        "computer_save_file",
        "computer_observe",
        "computer_run",
        "computer_launch",
        "computer_stop_process",
        "computer_process",
        "computer_focus_window",
        "computer_read_clipboard",
    }
)


def gives_no_website_input(name: str) -> bool:
    """Whether a tool of the owl's computer gives no input a website could receive: its programs
    and files, and its browser's reading and moving about. Such a step that shows a page only
    looked at it (connector_result_evidence.observed_page); a click or typing did more."""
    return (name in DESKTOP_NO_INPUT and name in DEFINITIONS) or name in NO_WEBSITE_APPROVAL_TOOLS


class Busy(Exception):
    """Another turn of this owl holds its computer."""


class NoTurn(Exception):
    """No running turn holds this owl's computer."""


class ControlHeld(Exception):
    """The person has taken control of this owl's computer: the owl waits."""


class NotInControl(Exception):
    """The person's input reaches the owl's computer only while they hold control of it."""


# A viewer's credential lasts as long as the computer it was given for, and at most this long.
VIEWER_SECONDS = 12 * 60 * 60
VIEWERS_PER_OWL = 8


@dataclass
class Turn:
    id: str
    owl: str
    session: str
    began_at: float
    # The grant (one conversation's credential, api.py) whose tool calls this turn makes, or
    # None when the host calls the tools itself.
    holder: str | None = None
    cancel: threading.Event = field(default_factory=threading.Event)
    # A step of this turn that sends a form or a field failed after its input went out: whether
    # it went through is unknown, so no other submission is sent in this turn.
    unsettled_submission: bool = False


@dataclass
class _Owl:
    lock: threading.Lock = field(default_factory=threading.Lock)
    session: str | None = None
    turn: Turn | None = None
    idle_since: float | None = None
    # The computer whose incomplete last save a command's note has already told the owl of.
    told_not_saved: str | None = None
    # Stops the calls no turn makes, when the computer is stopped; replaced after each stop.
    unheld: threading.Event = field(default_factory=threading.Event)


def default_spec() -> ComputerSpec:
    return ComputerSpec(
        "bundled-linux", cpu=CPU_PER_COMPUTER, memory_mib=MEMORY_PER_COMPUTER, internet=True
    )


class _CallToken(EventCancellationToken):
    """Stops one tool call when its turn is stopped, and nothing after the call returns.

    The computer remembers the token of its last call to decide whether its work was
    abandoned (``DesktopComputers._reap``, and the save at its end). A stopped turn ends that
    turn's call; it does not abandon the owl's computer, which the next turn goes on using.
    """

    def __init__(self, event: threading.Event):
        super().__init__(event)
        self.returned = False

    @property
    def is_cancelled(self) -> bool:
        return not self.returned and self._event.is_set()


def _allow(*_args, **_kwargs) -> None:
    """The host does not review an owl's actions inside its own computer: the person's own
    request is the permission there, and the owl's engine asks for anything else first."""


UNSETTLED_SUBMISSION = (
    "Nothing was sent: an earlier submission in this turn may already have gone through, and "
    "its outcome is unknown."
)


_NOT_SENT = (BrowserNotSent, DesktopNotSent, ComputerControlPause)


class _Submissions:
    """Holds a step of ``turn`` that would send a form or a field once one of its submissions
    has an unknown outcome: one whose arguments send (owl_step_sends), or one the page's own
    structure says submits a form (browser_effects.structural_effects: its button, Enter in a
    field of a form). The browser passes each step's effects to ``review`` before it sends it."""

    def __init__(self, turn: Turn | None, arguments: dict, refusal: type[Exception]):
        self.turn = turn
        self.refusal = refusal
        self.sends = owl_step_sends(arguments)
        self.check()

    def check(self) -> None:
        if self.sends and self.turn is not None and self.turn.unsettled_submission:
            raise self.refusal(UNSETTLED_SUBMISSION)

    def review(self, _name, _arguments, context=None, **_effects) -> None:
        effects = context.get("website_effects") if isinstance(context, dict) else None
        form = effects.get("form") if isinstance(effects, dict) else None
        if isinstance(form, dict) and form.get("submits") is True:
            self.sends = True
        self.check()

    def failed(self, error: BaseException) -> None:
        """The step failed: when it would have sent and its input may have gone out (anything but
        a refusal before sending), this turn's submissions are unsettled."""
        if self.sends and self.turn is not None and not isinstance(error, _NOT_SENT):
            self.turn.unsettled_submission = True


class OwlComputers:
    def __init__(
        self,
        provider,
        directory: Path,
        *,
        owner: str = "local",
        max_computers: int | None = 2,
        idle_seconds: int | None = DEFAULT_IDLE_SECONDS,
        language: str | None = None,
        spec: ComputerSpec | None = None,
        clock: Callable[[], float] = time.monotonic,
        idle_check_seconds: float | None = IDLE_CHECK_SECONDS,
        browser: bool = True,
        time_zone: str | None = None,
        device=None,
    ):
        if idle_seconds is not None and (type(idle_seconds) is not int or idle_seconds < 0):
            raise ValueError("Idle time must be a whole number of seconds, or none.")
        directory.mkdir(parents=True, exist_ok=True)
        self.owner = owner
        self.provider = provider
        self.idle_seconds = idle_seconds
        self.clock = clock
        spec = spec or default_spec()
        # These computers sleep with their memory instead of being saved and deleted.
        self.sleeps = spec.suspend_mode == "Memory"
        self.state = HostState(
            directory, language=language, time_zone=time_zone, sleeps=self.sleeps
        )
        self.views = ComputerViews()
        # The owl's website storage (sign-ins, cookies, passed human checks) from its last
        # completed session, so its browser is not a stranger to every site each time.
        self.browser_storage = OwlBrowserStorage(directory, self.state) if browser else None
        self.factory = CloudDesktopFactory(
            owner,
            provider,
            spec,
            directory / "computer-leases",
            persist_workspace=True,
            store=self.state,
            max_computers=max_computers,
            wait_for_capacity=True,
            # One count of owls' computers with the device's other hosts (bots/device_computers.py).
            device=device,
            # The owl's browser runs on its own computer's display, where the person watching sees
            # it; a page waiting for the person's answer is kept.
            browser_enabled=browser,
            retain_browser_while_waiting=browser,
            browser_states=self.browser_storage,
            keep_computers=self.sleeps,
        )
        # Only an owl that is being deleted leaves nothing behind.
        self._deleting: set[str] = set()
        self.factory.keeps_unfinished = lambda owl: owl not in self._deleting
        self.factory.lifecycle = lambda owl, phase: self.views.set_lifecycle(owner, owl, phase)
        self.desktops = DesktopComputers(
            owner,
            self.views,
            factory=self.factory,
            # The factory owns capacity, with its queue: a count here would refuse a waiting owl.
            max_computers=None,
            store=self.state,
            file_transfer=CloudDesktopFiles(),
            after_task=AFTER_REPLY_SLEEPS if self.sleeps else AFTER_REPLY_STOPS,
        )
        self.browsers = (
            BrowserComputers(owner, self.views, self._browser, max_computers=None, store=self.state)
            if browser
            else None
        )
        self._guard = threading.Lock()
        # Each owl's viewers' input still on its way to the computer (``typing``).
        self._typing: dict[str, set] = {}
        self._owls: dict[str, _Owl] = {}
        self._turns: dict[str, Turn] = {}
        # Viewer credentials: secret -> (owl, the computer's view generation, issued at).
        self._viewers: dict[str, tuple[str, str, float]] = {}
        self._closed = threading.Event()
        self._idle_thread = None
        if idle_check_seconds is not None:
            self._idle_thread = threading.Thread(
                target=self._idle_loop,
                args=(idle_check_seconds,),
                name="alysis-owl-computers-idle",
                daemon=True,
            )
            self._idle_thread.start()

    def _browser(self, owl: str, cancel):
        browser = self.factory.browser(owl, cancel)
        # Its own receipts say it closes when a task ends; on this host it stays open.
        browser.lifetime = BROWSER_SLEEPS if self.sleeps else BROWSER_STOPS
        return browser

    # Owls and turns --------------------------------------------------------------------------

    def _owl(self, owl: str) -> _Owl:
        owl_key(owl)
        with self._guard:
            if self._closed.is_set():
                raise DesktopError("The computer host is stopping.")
            return self._owls.setdefault(owl, _Owl())

    def begin_turn(self, owl: str, *, holder: str | None = None) -> Turn:
        entry = self._owl(owl)
        with self._guard:
            if entry.turn is not None:
                raise Busy("Another turn of this owl is using its computer.")
            if entry.session is None:
                entry.session = self.state.begin(owl)
            turn = Turn(secrets.token_hex(16), owl, entry.session, time.time(), holder)
            entry.turn = turn
            entry.idle_since = None
            self._turns[turn.id] = turn
            return turn

    def end_turn(self, turn_id: str, *, cancelled: bool = False) -> None:
        """The turn ended (answered, stopped or failed): it no longer holds the computer, and
        any of its tool calls still running stop when ``cancelled``."""
        with self._guard:
            turn = self._turns.pop(turn_id, None)
            if turn is None:
                return
            entry = self._owls.get(turn.owl)
            if entry is not None and entry.turn is turn:
                entry.turn = None
                entry.idle_since = self.clock()
        if cancelled:
            turn.cancel.set()

    def turn(self, turn_id: str) -> Turn:
        with self._guard:
            turn = self._turns.get(turn_id)
        if turn is None:
            raise NoTurn("This turn has ended.")
        return turn

    def held(self, owl: str) -> Turn:
        """The turn holding this owl's computer."""
        with self._guard:
            entry = self._owls.get(owl)
            turn = entry.turn if entry else None
        if turn is None:
            raise NoTurn("No running turn of this owl holds its computer.")
        return turn

    # Work on the computer -------------------------------------------------------------------

    def tools(self, *, image_input: bool = True, leave_out: frozenset[str] = frozenset()) -> list:
        """The computer tools an owl's model is offered, as function schemas."""
        task = {"id": "", "bot_id": "", "config": {"files_enabled": True}}
        schemas = self.desktops.schemas(task, True, approved=True, image_input=image_input)
        if self.browsers is not None:
            # The person's own request permits the owl's input on the sites it leads to; the owl's
            # engine reviews each step (and asks the person) before it reaches the computer.
            schemas += self.browsers.schemas(
                task, True, image_input=image_input, input_by_request=True
            )
        schemas.sort(
            key=lambda schema: _FIRST_RANK.get(schema["function"]["name"], len(FIRST_TOOLS))
        )
        offered = {schema["function"]["name"] for schema in schemas} - leave_out
        return [
            (
                {
                    **schema,
                    "_meta": _with_companions(
                        _marked(
                            SHOWS_SCREEN_META
                            if name in SHOWS_SCREEN
                            else NO_WEBSITE_INPUT_META
                            if gives_no_website_input(name)
                            else OWN_COMPUTER_META,
                            name,
                        ),
                        tuple(other for other in UP_FRONT_WITH.get(name, ()) if other in offered),
                    ),
                }
                if stays_inside(name)
                else schema
            )
            for schema in schemas
            if (name := schema["function"]["name"]) not in leave_out
        ]

    def call(
        self,
        owl: str,
        name: str,
        arguments: dict,
        *,
        holder: str | None = None,
        image_input: bool = True,
    ):
        """Run one computer tool on the owl's computer: in the turn that holds it, when one does
        (a caller naming another ``holder`` than the turn's is refused), else on its own."""
        if name not in TOOL_NAMES or (name in BROWSER_DEFINITIONS and self.browsers is None):
            raise DesktopError("There is no such computer tool.")
        entry = self._owl(owl)
        with self._guard:
            turn = entry.turn
        if turn is not None and holder is not None and turn.holder not in (None, holder):
            raise Busy("Another conversation of this owl is using its computer. Wait for it.")
        return self._call(owl, entry, turn, name, arguments, image_input)

    def call_in_turn(self, turn_id: str, name: str, arguments: dict, *, image_input=True):
        """Run one computer tool for this turn, which must still hold the owl's computer."""
        if name not in TOOL_NAMES or (name in BROWSER_DEFINITIONS and self.browsers is None):
            raise DesktopError("There is no such computer tool.")
        turn = self.turn(turn_id)
        return self._call(turn.owl, self._owl(turn.owl), turn, name, arguments, image_input)

    def _working(self, owl: str):
        work = getattr(self.provider, "work", None)
        return work.doing(owl, refused=_NOT_SENT) if work is not None else nullcontext()

    def _call(self, owl: str, entry: _Owl, turn: Turn | None, name, arguments, image_input):
        token = _CallToken(turn.cancel if turn is not None else entry.unheld)
        with entry.lock:
            with self._guard:
                if turn is not None and entry.turn is not turn:
                    raise NoTurn("This turn has ended.")
                if turn is None and entry.turn is not None:
                    raise Busy("A turn of this owl is using its computer. Wait for it.")
                if entry.session is None:
                    entry.session = self.state.begin(owl)
                session = entry.session
            task = {"id": session, "bot_id": owl, "config": {"files_enabled": True}}
            try:
                arguments = _checked(name, arguments)
                browser = name in BROWSER_DEFINITIONS
                submissions = _Submissions(
                    turn, arguments, BrowserNotSent if browser else DesktopNotSent
                )
                looking = (
                    self.views.only_looking() if name in LOOKS_WHILE_DRIVING else nullcontext()
                )
                try:
                    with self._working(owl), looking:
                        if browser:
                            return self.browsers.call(
                                task,
                                name,
                                arguments,
                                token,
                                image_input=image_input,
                                review_action=submissions.review,
                                input_by_request=True,
                            )
                        return self.desktops.call(
                            task,
                            name,
                            arguments,
                            token,
                            approved=True,
                            image_input=image_input,
                            review_action=_allow,
                        )
                except BaseException as error:
                    submissions.failed(error)
                    raise
            except ComputerControlPause:
                looks = self.views.looks(self.owner, owl)
                raise ControlHeld(CONTROL_HELD_LOOKING if looks else CONTROL_HELD) from None
            finally:
                token.returned = True
                if turn is None:
                    with self._guard:
                        entry.idle_since = self.clock()

    def export(self, owl: str, path: str) -> dict:
        """A copy of one file of the owl's workspace on its shelf, for the owner to read (and remove
        once it has it): the file is checked first, as ``computer_save_file`` checks it. ``path``
        is in ``/workspace``, absolute or relative to it."""
        relative = workspace_relative(path)
        if "/" not in relative and len(relative) <= 160 and relative == relative.strip():
            return self.call(owl, "computer_save_file", {"name": relative})
        # The save tool takes a file at the top of the workspace, with a name it accepts: a copy
        # goes there for it. Its name is short whatever the file's own is (a disk counts bytes,
        # and most scripts take two or more a letter) and ends the same, for the checks.
        suffix = PurePosixPath(relative).suffix.strip()
        staged = f"alysis-handoff-{secrets.token_hex(8)}{suffix if len(suffix) <= 16 else ''}"
        copied = self.call(
            owl,
            "computer_run",
            {"command": f"cp -- {shlex.quote(relative)} {shlex.quote(staged)}", "timeout": 30},
        )
        if not isinstance(copied, dict) or copied.get("exit_code") != 0:
            raise DesktopError(f"{relative} could not be read in the owl's computer.")
        try:
            return self.call(owl, "computer_save_file", {"name": staged})
        finally:
            self.call(
                owl, "computer_run", {"command": f"rm -f -- {shlex.quote(staged)}", "timeout": 30}
            )

    def run(self, owl: str, command: str, timeout: int):
        """A command in the owl's computer (the host's own command tool), with the same rules
        as ``computer_run``. The first one after the computer started from a save that could not
        keep everything says so in its ``note``, which is what the caller shows the owl."""
        result = self.call(owl, "computer_run", {"command": command, "timeout": timeout})
        missing = result.get("workspace_not_saved") if isinstance(result, dict) else None
        if isinstance(missing, dict):
            entry = self._owl(owl)
            computer = result.get("computer_session_id")
            if entry.told_not_saved != computer:
                entry.told_not_saved = computer
                notes = [result.get("note"), missing.get("note")]
                result = {**result, "note": " ".join(note for note in notes if note)}
        return result

    # The computer itself --------------------------------------------------------------------

    def start(self, owl: str) -> str:
        """Start the owl's computer now (for a person who opens it, or to have it ready)."""
        entry = self._owl(owl)
        with entry.lock:
            # Set when the owl is deleted or its computer stopped by force: a start that waits for
            # a free place would keep them waiting for as long as the other computers are on.
            unwanted = entry.unheld
            with self._guard:
                if entry.session is None:
                    entry.session = self.state.begin(owl)
                    entry.idle_since = self.clock()
                session = entry.session
            return self.desktops.open(
                owl,
                cancel=lambda: unwanted.is_set() or self._closed.is_set(),
                task={"id": session, "bot_id": owl, "config": {"files_enabled": True}},
            )

    def stop(self, owl: str, *, force: bool = False) -> None:
        """Stop the owl's computer, saving its workspace. A computer a turn holds is stopped
        only when ``force`` (the turn is cancelled first)."""
        entry = self._owl(owl)
        with self._guard:
            turn = entry.turn
        if turn is not None:
            if not force:
                raise Busy("A turn of this owl is using its computer.")
            self.end_turn(turn.id, cancelled=True)
        if force:
            entry.unheld.set()
        with entry.lock:
            entry.unheld = threading.Event()
            self._stop_locked(entry, cancelled=False)

    def _stop_locked(self, entry: _Owl, *, cancelled: bool) -> None:
        with self._guard:
            session = entry.session
            if session is None or entry.turn is not None:
                return
            entry.session = None
            entry.idle_since = None
            owl = next((name for name, item in self._owls.items() if item is entry), None)
        if owl is not None:
            # The person's hold ends with the computer: the next one starts with the owl's hands.
            self.views.fence(self.owner, owl, False)
        if self.sleeps:
            # Its session goes on when it wakes, whether or not its sleep could be confirmed now.
            self.state.sleep(session)
            if owl is not None:
                self._sleep(owl, session)
            return
        outcome = "cancelled" if cancelled else "completed"
        try:
            # The browser runs on this computer's display and holds it for the session too: it
            # lets go first, as it goes to sleep first, or the owl's next session finds its own
            # browser still held by this one and every browser step is refused as busy.
            try:
                if self.browsers is not None:
                    self.browsers.release(session, cancelled=cancelled)
            finally:
                self.desktops.release(session, cancelled=cancelled)
        except (DesktopError, CooperativeCancellationError, OSError):
            # Its workspace was not saved: the last saved one is kept.
            outcome = "failed"
            raise
        finally:
            self.state.end(session, outcome)

    def _sleep(self, owl: str, session: str) -> None:
        """Put the owl's computer to sleep with its memory, a copy of its workspace kept first."""
        self.factory.keep_workspace(owl)
        # The computer sleeps when the last of its users lets go of it.
        if self.browsers is not None:
            self.browsers.suspend(session, session, bot_id=owl)
        self.desktops.suspend(session, session, bot_id=owl)

    def delete(self, owl: str) -> None:
        """The owl is gone: stop its computer without saving, and remove what it kept."""
        entry = self._owl(owl)
        self._deleting.add(owl)
        try:
            self._delete(owl, entry)
        finally:
            self._deleting.discard(owl)

    def _delete(self, owl: str, entry: _Owl) -> None:
        with self._guard:
            turn = entry.turn
        if turn is not None:
            self.end_turn(turn.id, cancelled=True)
        entry.unheld.set()
        with entry.lock:
            try:
                self._stop_locked(entry, cancelled=True)
            finally:
                self.desktops.end(owl)
            if self.sleeps:
                if self.browsers is not None:
                    self.browsers.end(owl)
                # Asleep it would be kept, and paid for, with nobody left to wake it.
                self.factory.delete_sleeping(owl)
            lease = self.factory.leases.acquire(self.owner, owl)
            folder = Path(lease.name).parent
            lease.cleanup()
            _remove_tree(folder)
            if self.browser_storage is not None:
                self.browser_storage.clear(self.owner, owl)
            else:
                # A host without the browser keeps no storage, but an earlier one on this folder
                # may have kept the owl's sign-ins: they go with the owl all the same.
                remove_browser_storage(self.state.directory, owl)
            self.state.forget(owl)
            with self._guard:
                self._owls.pop(owl, None)

    def status(self, owl: str) -> dict:
        owl_key(owl)
        with self._guard:
            entry = self._owls.get(owl)
            turn = entry.turn if entry else None
            session = entry.session if entry else None
        lifecycle = self.views.lifecycle(self.owner, owl)
        phase = self.state.phases.get(session) if session else None
        view = self.views.status(self.owner, owl)
        if view.get("state") == "live":
            state = "running"
        elif phase == "queued":
            state = "waiting"
        elif lifecycle in {"starting", "saving", "failed"}:
            state = {"starting": "starting", "saving": "stopping", "failed": "failed"}[lifecycle]
        elif self.sleeps and self.state.asleep(owl):
            # It has run and sleeps with its apps and pages: not a computer that never started.
            state = "asleep"
        else:
            state = "off"
        return {
            "owl": owl,
            "state": state,
            "held": turn is not None,
            "control": "person" if self.views.fenced(self.owner, owl) else "owl",
            "looks": self.views.looks(self.owner, owl),
        }

    # The person's hands and eyes ---------------------------------------------------------------

    def take_control(self, owl: str) -> dict:
        """The person takes the owl's computer. A tool call already running finishes first; the
        owl's next one is refused (``ControlHeld``) until they give it back."""
        entry = self._owl(owl)
        self.views.fence(self.owner, owl, True)
        try:
            with entry.lock:
                view, _, _ = self.views.current(self.owner, owl)
                if view is None or not view.alive() or view.human_input is None:
                    raise DesktopError("The owl's computer is not on.")
                if view.prepare_input is not None:
                    view.prepare_input()
        except BaseException:
            self.views.fence(self.owner, owl, False)
            raise
        return self.status(owl)

    def let_look(self, owl: str, allowed: bool) -> dict:
        """While the person holds control, whether the owl may still see the screen
        (``LOOKS_WHILE_DRIVING``); its hands stay off either way. A computer the person does not
        hold is left as it is, and giving it back or taking it again ends the looking."""
        owl_key(owl)
        self.views.let_look(self.owner, owl, allowed)
        return self.status(owl)

    @contextmanager
    def typing(self, owl: str, inputs):
        """While a viewer lasts, its input (``InputQueue``) that giving control back waits for."""
        with self._guard:
            self._typing.setdefault(owl, set()).add(inputs)
        try:
            yield
        finally:
            with self._guard:
                waiting = self._typing.get(owl, set())
                waiting.discard(inputs)
                if not waiting:
                    self._typing.pop(owl, None)

    def give_back(self, owl: str) -> dict:
        """The owl's hands again; what the person typed before lands first, in order, and
        anything they still pressed is let go."""
        owl_key(owl)
        if self.views.fenced(self.owner, owl):
            with self._guard:
                viewers = tuple(self._typing.get(owl, ()))
            # What comes from now on came after the person gave the computer back. Moving the
            # mouse on, for one, does not keep the owl waiting.
            for inputs in viewers:
                inputs.takes(False)
            try:
                for inputs in viewers:
                    if not inputs.drain(TYPING_DRAIN_SECONDS):
                        # Not taken in time: that viewer shows it is disconnected, and what
                        # still waits is not typed under the owl's hands.
                        inputs.abandon()
                view, _, _ = self.views.current(self.owner, owl)
                if view is not None and view.human_input is not None and view.alive():
                    try:
                        view.human_input({"kind": "release"})
                    except Exception:
                        pass  # the computer lets go of input itself when its viewer ends
                self.views.fence(self.owner, owl, False)
            finally:
                for inputs in viewers:
                    inputs.takes(True)
        return self.status(owl)

    def human_input(self, owl: str, event: dict):
        """One of the person's gestures on the owl's computer, while they hold control."""
        owl_key(owl)
        if not self.views.fenced(self.owner, owl):
            raise NotInControl("Take control of the owl's computer first.")
        view, _, _ = self.views.current(self.owner, owl)
        if view is None or not view.alive() or view.human_input is None:
            raise DesktopError("The owl's computer is not on.")
        if view.input_ready is not None and not view.input_ready():
            raise DesktopError("The owl's computer is not ready for input yet.")
        with self._working(owl):
            return view.human_input(event)

    def viewer(self, owl: str) -> str:
        """A credential to watch the owl's computer while it stays on (``viewer_stream``)."""
        owl_key(owl)
        view, _, _ = self.views.current(self.owner, owl)
        if view is None or not view.alive() or view.rfb is None:
            raise DesktopError("The owl's computer is not on.")
        secret = secrets.token_urlsafe(32)
        now = self.clock()
        with self._guard:
            for key, (owner, generation, issued) in list(self._viewers.items()):
                if now - issued > VIEWER_SECONDS or (
                    owner == owl and generation != view.generation
                ):
                    del self._viewers[key]
            mine = sorted(
                (issued, key) for key, (owner, _, issued) in self._viewers.items() if owner == owl
            )
            for _, key in mine[: max(0, len(mine) - VIEWERS_PER_OWL + 1)]:
                del self._viewers[key]
            self._viewers[secret] = (owl, view.generation, now)
        return secret

    def viewer_stream(self, secret: str):
        """For a viewer credential: the owl, the computer's picture stream, and where the
        viewer's input goes (dropped unless the person holds control)."""
        with self._guard:
            found = next(
                (
                    value
                    for key, value in self._viewers.items()
                    if hmac.compare_digest(key.encode(), secret.encode())
                ),
                None,
            )
        view = self.views.current(self.owner, found[0])[0] if found is not None else None
        if (
            found is None
            or self.clock() - found[2] > VIEWER_SECONDS
            or view is None
            or view.generation != found[1]
        ):
            # Given for a computer that has since stopped, or never given.
            raise NotInControl("This viewer is not valid.")
        owl, generation, _ = found

        def exchange(arguments: dict) -> dict:
            return self.views.live_display(self.owner, owl, generation, arguments)

        def deliver(event: dict) -> bool:
            """Whether it went through; False for a pasted text that nothing took."""
            if not self.views.fenced(self.owner, owl):
                return True
            try:
                return not paste_ignored(self.human_input(owl, event))
            except (NotInControl, ValueError):
                return True  # hands of someone not in control, or a gesture no computer takes
            except ComputerRefused:
                # No text field had the keyboard, as an older image answers it: nothing landed, so
                # the person sees it did not and goes on, as on any computer.
                if event["kind"] == "text":
                    return False
                raise
            # Any other gesture the computer did not take, or one it never answered (DesktopError),
            # ends this viewer's input: keys that went on landing after a lost one would type
            # something the person did not.

        return owl, exchange, deliver

    def frame(self, owl: str) -> dict:
        """The owl's screen now, for the person watching (never waits for the owl)."""
        owl_key(owl)
        return self.views.frame(self.owner, owl)

    def capacity(self) -> dict:
        return self.factory.capacity()

    # Idle stop and shutdown -----------------------------------------------------------------

    def reap_idle(self) -> list[str]:
        """Stop each computer no turn has used for ``idle_seconds``; returns their owls."""
        if self.idle_seconds is None:
            return []
        now = self.clock()
        with self._guard:
            idle = [
                owl
                for owl, entry in self._owls.items()
                if entry.session is not None
                and entry.turn is None
                and entry.idle_since is not None
                and now - entry.idle_since >= self.idle_seconds
            ]
        stopped = []
        for owl in idle:
            with self._guard:
                entry = self._owls.get(owl)
            if entry is None or not entry.lock.acquire(blocking=False):
                continue  # someone is starting or stopping it now
            try:
                with self._guard:
                    still_idle = (
                        entry.turn is None
                        and entry.idle_since is not None
                        and self.clock() - entry.idle_since >= self.idle_seconds
                    )
                if still_idle:
                    try:
                        self._stop_locked(entry, cancelled=False)
                    except Exception:
                        pass  # recorded as failed; the next turn starts from the last save
                    stopped.append(owl)
            finally:
                entry.lock.release()
        return stopped

    def _idle_loop(self, interval: float) -> None:
        while not self._closed.wait(interval):
            self.reap_idle()

    def close(self) -> None:
        """Stop every computer, saving each workspace no turn still changes."""
        with self._guard:
            if self._closed.is_set():
                return
            self._closed.set()
            turns = list(self._turns)
            owls = list(self._owls.values())
        for turn_id in turns:
            self.end_turn(turn_id, cancelled=True)
        for entry in owls:
            entry.unheld.set()
        for entry in owls:
            with entry.lock:
                try:
                    self._stop_locked(entry, cancelled=False)
                except Exception:
                    pass
        if self._idle_thread is not None:
            self._idle_thread.join(timeout=IDLE_CHECK_SECONDS * 2)
        try:
            # A computer that could not be put to sleep just now goes to sleep by itself.
            if not self.sleeps:
                self.desktops.close()
        finally:
            close = getattr(self.provider, "close", None)
            if callable(close):
                close()


def workspace_relative(path: str) -> str:
    """A path in the owl's workspace, as the workspace's own relative path; anything outside it is
    refused."""
    if not isinstance(path, str) or not path or "\0" in path or "\\" in path:
        raise ValueError("A file path in /workspace is required.")
    relative = path.removeprefix(WORKSPACE + "/") if path.startswith("/") else path
    parts = PurePosixPath(relative).parts
    if path.startswith("/") and not path.startswith(WORKSPACE + "/"):
        raise ValueError("Only files in /workspace can be handed over.")
    if not parts or any(part in {"..", "."} for part in parts) or relative.startswith("/"):
        raise ValueError("Only files in /workspace can be handed over.")
    return "/".join(parts)


def _checked(name: str, arguments: dict) -> dict:
    """The arguments, or a refusal that says in a line which of them is wrong and why."""
    from pydantic import ValidationError

    from ..bots.models import tool_input

    try:
        tool_input((DEFINITIONS.get(name) or BROWSER_DEFINITIONS[name])[0], arguments)
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(str(part) for part in error['loc']) or 'arguments'}: {error['msg']}"
            for error in exc.errors(include_url=False, include_input=False)[:5]
        )
        # Refused before the computer did anything: the step may be tried again, corrected.
        raise DesktopNotSent(f"Nothing was done: {problems}.") from None
    return arguments


def _remove_tree(folder: Path) -> None:
    import shutil

    if folder.is_symlink():
        raise DesktopError("The owl's computer folder is not the host's own.")
    if folder.exists():
        shutil.rmtree(folder)
