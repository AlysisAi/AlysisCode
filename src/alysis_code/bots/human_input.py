"""Atomic human gestures on an executor-owned X11 display.

Standalone for the offline namespace. Text travels over stdin, never argv, files,
logs or tool history. No shell, display discovery or listener. Atomic gestures release pressed input. Continuous pointer state is released
when the authenticated human lease disconnects or expires. Clipboard ownership lasts only within the human handoff.
"""

from __future__ import annotations

import ctypes
import json
import os
import re
import select
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path


def integer(value, lower, upper):
    if type(value) is not int or not lower <= value <= upper:
        raise ValueError("Invalid input coordinate or count.")
    return value


def validate(event):
    if not isinstance(event, dict):
        raise ValueError("Invalid human input.")
    kind = event.get("kind")
    fields = {
        "release": {"kind"},
        "click": {"kind", "x", "y", "button"},
        "pointer": {"kind", "x", "y", "buttons"},
        "drag": {"kind", "x", "y", "to_x", "to_y", "button"},
        "scroll": {"kind", "x", "y", "ticks"},
        "text": {"kind", "text"},
        "key": {"kind", "keys"},
    }
    if kind not in fields or set(event) != fields[kind]:
        raise ValueError("Invalid human input shape.")
    for key in ("x", "y", "to_x", "to_y"):
        if key in event:
            integer(event[key], 0, 2559 if key.endswith("x") else 1599)
    if "buttons" in event:
        integer(event["buttons"], 0, 7)
    if "button" in event:
        integer(event["button"], 1, 3)
    if "ticks" in event:
        integer(event["ticks"], -10, 10)
    if kind == "text":
        value = event["text"]
        if not isinstance(value, str) or not 1 <= len(value) <= 8000 or "\0" in value:
            raise ValueError("Invalid input text.")
    if kind == "key":
        keys = event["keys"]
        if not isinstance(keys, list) or not 1 <= len(keys) <= 4:
            raise ValueError("Invalid key combination.")
        xlib = ctypes.CDLL("libX11.so.6")
        xlib.XStringToKeysym.argtypes = [ctypes.c_char_p]
        xlib.XStringToKeysym.restype = ctypes.c_ulong
        for key in keys:
            if (
                not isinstance(key, str)
                or not re.fullmatch(r"[A-Za-z0-9_]{1,40}", key)
                or not xlib.XStringToKeysym(key.encode())
            ):
                raise ValueError("Invalid X11 key name.")


def release(display_name):
    # This protocol emits only core buttons 1–5; it never admits arbitrary devices.
    x11, xtst = ctypes.CDLL("libX11.so.6"), ctypes.CDLL("libXtst.so.6")
    pointer = ctypes.c_void_p
    x11.XOpenDisplay.argtypes, x11.XOpenDisplay.restype = [ctypes.c_char_p], pointer
    x11.XDefaultRootWindow.argtypes, x11.XDefaultRootWindow.restype = [pointer], ctypes.c_ulong
    x11.XQueryKeymap.argtypes = [pointer, pointer]
    x11.XQueryPointer.argtypes = [pointer, ctypes.c_ulong] + [pointer] * 7
    x11.XSync.argtypes, x11.XCloseDisplay.argtypes = [pointer, ctypes.c_int], [pointer]
    xtst.XTestFakeKeyEvent.argtypes = [pointer, ctypes.c_uint, ctypes.c_int, ctypes.c_ulong]
    xtst.XTestFakeButtonEvent.argtypes = [pointer, ctypes.c_uint, ctypes.c_int, ctypes.c_ulong]
    display = x11.XOpenDisplay(display_name.encode())
    if not display:
        raise ValueError("Private display unavailable.")

    def pressed():
        keys = (ctypes.c_ubyte * 32)()
        root, child = ctypes.c_ulong(), ctypes.c_ulong()
        x, y, wx, wy = (ctypes.c_int() for _ in range(4))
        mask = ctypes.c_uint()
        if not x11.XQueryKeymap(display, keys) or not x11.XQueryPointer(
            display,
            x11.XDefaultRootWindow(display),
            ctypes.byref(root),
            ctypes.byref(child),
            ctypes.byref(x),
            ctypes.byref(y),
            ctypes.byref(wx),
            ctypes.byref(wy),
            ctypes.byref(mask),
        ):
            raise ValueError("Input state unavailable.")
        return [k for k in range(8, 256) if keys[k // 8] & (1 << (k % 8))], [
            b for b in range(1, 6) if mask.value & (1 << (7 + b))
        ]

    try:
        keys, buttons = pressed()
        for key in keys:
            if not xtst.XTestFakeKeyEvent(display, key, 0, 0):
                raise ValueError("Key release failed.")
        for button in buttons:
            if not xtst.XTestFakeButtonEvent(display, button, 0, 0):
                raise ValueError("Button release failed.")
        x11.XSync(display, 0)
        if any(pressed()):
            raise ValueError("Input release is unconfirmed.")
    finally:
        x11.XCloseDisplay(display)


def pointer(display_name, event):
    """Continuous pointer state, released by lease expiry/disconnect or failure."""
    x11, xtst = ctypes.CDLL("libX11.so.6"), ctypes.CDLL("libXtst.so.6")
    ptr, ulong = ctypes.c_void_p, ctypes.c_ulong
    x11.XOpenDisplay.argtypes, x11.XOpenDisplay.restype = [ctypes.c_char_p], ptr
    x11.XDefaultRootWindow.argtypes, x11.XDefaultRootWindow.restype = [ptr], ulong
    x11.XQueryPointer.argtypes = [ptr, ulong] + [ptr] * 7
    x11.XSync.argtypes, x11.XCloseDisplay.argtypes = [ptr, ctypes.c_int], [ptr]
    xtst.XTestFakeMotionEvent.argtypes = [ptr, ctypes.c_int, ctypes.c_int, ctypes.c_int, ulong]
    xtst.XTestFakeButtonEvent.argtypes = [ptr, ctypes.c_uint, ctypes.c_int, ulong]
    display = x11.XOpenDisplay(display_name.encode())
    if not display:
        raise ValueError("Private display unavailable.")
    try:
        root, child, mask = ulong(), ulong(), ctypes.c_uint()
        x, y, wx, wy = (ctypes.c_int() for _ in range(4))
        if not x11.XQueryPointer(
            display,
            x11.XDefaultRootWindow(display),
            ctypes.byref(root),
            ctypes.byref(child),
            ctypes.byref(x),
            ctypes.byref(y),
            ctypes.byref(wx),
            ctypes.byref(wy),
            ctypes.byref(mask),
        ):
            raise ValueError("Pointer state unavailable.")
        if not xtst.XTestFakeMotionEvent(display, -1, event["x"], event["y"], 0):
            raise ValueError("Pointer move unconfirmed.")
        # DOM buttons: left=1, right=2, middle=4. X11 core buttons: 1, 3, 2.
        for button, bit in ((1, 1), (2, 4), (3, 2)):
            down = bool(event["buttons"] & bit)
            if down != bool(mask.value & (1 << (7 + button))):
                if not xtst.XTestFakeButtonEvent(display, button, int(down), 0):
                    raise ValueError("Pointer state unconfirmed.")
        x11.XSync(display, 0)
    except BaseException:
        release(display_name)
        raise
    finally:
        x11.XCloseDisplay(display)


def paste(display_name, text, env, xdo, *, persistent=False):
    """Serve UTF-8 through the executor's private X11 selection.

    Use the X11 INCR handshake even for short text. A receiver can leave an
    ordinary property in place after reading it. INCR explicitly acknowledges
    each data chunk before the sender publishes the end of the transfer.
    Persistent ownership ends when HumanInput replaces or releases this helper.
    """
    ptr, ulong = ctypes.c_void_p, ctypes.c_ulong
    common = [
        ("type", ctypes.c_int),
        ("serial", ulong),
        ("send_event", ctypes.c_int),
        ("display", ptr),
    ]

    class Request(ctypes.Structure):
        _fields_ = common + [
            (name, ulong)
            for name in ("owner", "requestor", "selection", "target", "property", "time")
        ]

    class Selection(ctypes.Structure):
        _fields_ = common + [
            (name, ulong) for name in ("requestor", "selection", "target", "property", "time")
        ]

    class Property(ctypes.Structure):
        _fields_ = (
            common
            + [(name, ulong) for name in ("window", "atom", "time")]
            + [("state", ctypes.c_int)]
        )

    class Event(ctypes.Union):
        _fields_ = [
            ("type", ctypes.c_int),
            ("request", Request),
            ("selection", Selection),
            ("property", Property),
            ("pad", ctypes.c_long * 24),
        ]

    x11 = ctypes.CDLL("libX11.so.6")
    x11.XOpenDisplay.argtypes, x11.XOpenDisplay.restype = [ctypes.c_char_p], ptr
    x11.XDefaultRootWindow.argtypes, x11.XDefaultRootWindow.restype = [ptr], ulong
    x11.XCreateSimpleWindow.argtypes = [
        ptr,
        ulong,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_uint,
        ctypes.c_uint,
        ctypes.c_uint,
        ulong,
        ulong,
    ]
    x11.XCreateSimpleWindow.restype = ulong
    x11.XInternAtom.argtypes, x11.XInternAtom.restype = [ptr, ctypes.c_char_p, ctypes.c_int], ulong
    x11.XSetSelectionOwner.argtypes = [ptr, ulong, ulong, ulong]
    x11.XGetSelectionOwner.argtypes, x11.XGetSelectionOwner.restype = [ptr, ulong], ulong
    x11.XSync.argtypes = [ptr, ctypes.c_int]
    x11.XFlush.argtypes = [ptr]
    x11.XPending.argtypes = [ptr]
    x11.XConnectionNumber.argtypes, x11.XConnectionNumber.restype = [ptr], ctypes.c_int
    x11.XNextEvent.argtypes = [ptr, ptr]
    x11.XSelectInput.argtypes = [ptr, ulong, ctypes.c_long]
    x11.XChangeProperty.argtypes = [
        ptr,
        ulong,
        ulong,
        ulong,
        ctypes.c_int,
        ctypes.c_int,
        ptr,
        ctypes.c_int,
    ]
    x11.XSendEvent.argtypes = [ptr, ulong, ctypes.c_int, ctypes.c_long, ptr]
    x11.XDestroyWindow.argtypes = [ptr, ulong]
    x11.XCloseDisplay.argtypes = [ptr]
    display = x11.XOpenDisplay(display_name.encode())
    if not display:
        raise ValueError("Private clipboard unavailable.")
    window = None
    try:

        def atom(name):
            return x11.XInternAtom(display, name, 0)

        clipboard, targets, utf8, plain, string, incr = [
            atom(name)
            for name in (
                b"CLIPBOARD",
                b"TARGETS",
                b"UTF8_STRING",
                b"text/plain;charset=utf-8",
                b"STRING",
                b"INCR",
            )
        ]
        window = x11.XCreateSimpleWindow(
            display, x11.XDefaultRootWindow(display), 0, 0, 1, 1, 0, 0, 0
        )
        x11.XSetSelectionOwner(display, clipboard, window, 0)
        x11.XSync(display, 0)
        if x11.XGetSelectionOwner(display, clipboard) != window:
            raise ValueError("Private clipboard ownership unavailable.")
        connection = x11.XConnectionNumber(display)
        xdo("key", "--clearmodifiers", "Control_L+v")
        deadline, acknowledged = time.monotonic() + 3, False
        utf8_bytes = text.encode("utf-8")
        latin1_bytes = text.encode("latin-1") if all(ord(c) <= 255 for c in text) else None
        transfers = {}
        while acknowledged or time.monotonic() < deadline:
            if not acknowledged and not x11.XPending(display):
                if not select.select([connection], [], [], max(0, deadline - time.monotonic()))[0]:
                    break
                continue
            event = Event()
            x11.XNextEvent(display, ctypes.byref(event))
            if event.type == 28 and event.property.state == 1:  # PropertyDelete
                key = (event.property.window, event.property.atom)
                transfer = transfers.get(key)
                if transfer is None:
                    continue
                target, payload, offset = transfer
                chunk = payload[offset : offset + 8192]
                x11.XChangeProperty(display, *key, target, 8, 2, ctypes.c_char_p(chunk), len(chunk))
                if chunk:
                    transfers[key] = (target, payload, offset + len(chunk))
                    x11.XFlush(display)
                else:
                    del transfers[key]
                    x11.XSync(display, 0)  # Publish the terminator before replacing this owner.
                    if not persistent:
                        return
                    if not acknowledged:
                        print("consumed", flush=True)
                        acknowledged = True
                continue
            if event.type != 30:
                continue
            request = event.request
            prop = request.property or request.target
            notify = Event()
            notify.selection = Selection(
                31,
                0,
                1,
                display,
                request.requestor,
                request.selection,
                request.target,
                0,
                request.time,
            )
            if request.selection == clipboard and request.target == targets:
                formats = (
                    (targets, utf8, plain)
                    if latin1_bytes is None
                    else (targets, utf8, plain, string)
                )
                supported = (ulong * len(formats))(*formats)
                x11.XChangeProperty(
                    display, request.requestor, prop, 4, 32, 0, supported, len(formats)
                )
                notify.selection.property = prop
            elif request.selection == clipboard and request.target in (utf8, plain, string):
                payload = latin1_bytes if request.target == string else utf8_bytes
                key = (request.requestor, prop)
                if payload is not None and key not in transfers and len(transfers) < 16:
                    x11.XSelectInput(display, request.requestor, 1 << 22)
                    length = ulong(len(payload))
                    x11.XChangeProperty(display, *key, incr, 32, 0, ctypes.byref(length), 1)
                    transfers[key] = (request.target, payload, 0)
                    notify.selection.property = prop
            x11.XSendEvent(display, request.requestor, 0, 0, ctypes.byref(notify))
            x11.XFlush(display)
        raise ValueError("Paste consumption was not confirmed.")
    finally:
        if window:
            x11.XDestroyWindow(display, window)
        x11.XCloseDisplay(display)


def dispatch(display, event, *, persistent=False):
    validate(event)
    env = {"PATH": "/usr/bin:/bin", "DISPLAY": display, "LANG": "C.UTF-8"}

    def xdo(*args):
        subprocess.run(
            ["/usr/bin/xdotool", *args],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=True,
            timeout=5,
        )

    kind = event["kind"]
    if kind == "pointer":
        pointer(display, event)
        return
    try:
        if kind in {"click", "drag", "scroll"}:
            xdo("mousemove", str(event["x"]), str(event["y"]), "getmouselocation", "--shell")
        if kind == "click":
            xdo("click", str(event["button"]))
        elif kind == "drag":
            xdo("mousedown", str(event["button"]))
            xdo("mousemove", str(event["to_x"]), str(event["to_y"]), "getmouselocation", "--shell")
            xdo("mouseup", str(event["button"]))
        elif kind == "scroll" and event["ticks"]:
            xdo(
                "click",
                "--repeat",
                str(abs(event["ticks"])),
                "--delay",
                "20",
                "5" if event["ticks"] > 0 else "4",
            )
        elif kind == "key":
            xdo("key", "--clearmodifiers", "+".join(event["keys"]))
        elif kind == "text":
            paste(display, event["text"], env, xdo, persistent=persistent)
    finally:
        release(display)


def _clipboard_owner(display, event, channel):
    # Fork only inside the single-threaded, credential-free input helper.
    # A new owner keeps serving repeated selection requests after its receipt.
    read, write = os.pipe()
    try:
        pid = os.fork()
        if pid == 0:
            try:
                channel.close()
                os.close(read)
                os.dup2(write, 1)
                os.close(write)
                dispatch(display, event, persistent=True)
            finally:
                os._exit(1)
    except BaseException:
        os.close(read)
        os.close(write)
        raise
    os.close(write)
    try:
        if os.read(read, 32) != b"consumed\n":
            raise ValueError("Human paste was not confirmed.")
    except BaseException:
        _end_owner(pid)
        raise
    finally:
        os.close(read)
    return pid


def _end_owner(pid):
    if pid is not None:
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        os.waitpid(pid, 0)


def _serve_gestures(display):
    owner = None
    with socket.socket(fileno=0) as channel:
        try:
            while packet := channel.recv(65537):
                if len(packet) > 65536:
                    raise ValueError("Private input exceeded its allowance.")
                event = json.loads(packet)
                if event.get("kind") in {"text", "release"}:
                    _end_owner(owner)
                    owner = None
                if event.get("kind") == "text":
                    owner = _clipboard_owner(display, event, channel)
                else:
                    dispatch(display, event)
                del packet, event
                channel.sendall(b"1")
        finally:
            _end_owner(owner)


class HumanInput:
    def __init__(self, display):
        if not re.fullmatch(r":[0-9]{1,5}(?:\.[0-9]{1,3})?", display):
            raise ValueError("An owned private display is required.")
        self.display = display
        self._lock = threading.Lock()
        self._process = None
        self._channel = None
        self._private_clipboard = False

    @property
    def private_clipboard(self):
        with self._lock:
            return self._private_clipboard

    def _start(self):
        parent, child = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        try:
            parent.settimeout(8)
            self._process = subprocess.Popen(
                [sys.executable, "-I", str(Path(__file__)), self.display, "--gestures"],
                stdin=child,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env={"PATH": os.defpath},
                start_new_session=True,
            )
            self._channel = parent
        except BaseException:
            parent.close()
            raise
        finally:
            child.close()

    def _stop(self, *, uncertain=False):
        child, self._process = self._process, None
        if child is None:
            return
        self._channel.close()
        self._channel = None
        if not uncertain:
            try:
                if child.wait(timeout=2) == 0:  # EOF lets the helper reap its clipboard owner.
                    self._private_clipboard = False
                    return
            except subprocess.TimeoutExpired:
                pass
        # Stop every writer before releasing pressed input. Never replay a gesture.
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        child.wait(timeout=2)
        self._private_clipboard = False

    def close(self):
        with self._lock:
            self._stop()

    def __call__(self, event):
        with self._lock:
            try:
                packet = json.dumps(event, ensure_ascii=False).encode()
                if len(packet) > 65536:
                    raise ValueError("Private input exceeded its allowance.")
                if self._process is None:
                    self._start()
                if event.get("kind") == "text":
                    self._private_clipboard = True
                self._channel.sendall(packet)
                if self._channel.recv(1) != b"1":
                    raise ValueError(
                        "Human paste was not confirmed."
                        if event.get("kind") == "text"
                        else "Human input was not confirmed."
                    )
            except BaseException:
                self._stop(uncertain=True)
                subprocess.run(
                    [sys.executable, "-I", str(Path(__file__)), self.display, "--release"],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    env={"PATH": os.defpath},
                    timeout=3,
                    check=True,
                )
                raise
            if event.get("kind") == "release":
                self._stop()
            return {"dispatched": True}


if __name__ == "__main__":
    try:
        if len(sys.argv) == 3 and sys.argv[2] == "--release":
            release(sys.argv[1])
        elif len(sys.argv) == 3 and sys.argv[2] == "--gestures":
            _serve_gestures(sys.argv[1])
        elif len(sys.argv) == 3 and sys.argv[2] == "--paste":
            dispatch(sys.argv[1], json.loads(sys.stdin.buffer.readline(65537)), persistent=True)
        elif len(sys.argv) == 2:
            dispatch(sys.argv[1], json.loads(sys.stdin.buffer.read(65537)))
        else:
            raise ValueError("Invalid invocation.")
    except Exception:
        raise SystemExit(1) from None
