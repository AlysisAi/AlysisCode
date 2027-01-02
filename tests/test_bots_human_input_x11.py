"""End-to-end checks for private typing into an X11 application."""

import base64
import os
import select
import shutil
import subprocess
import sys
from contextlib import ExitStack

import pytest

from alysis_code.bots.human_input import HumanInput, InputUnconfirmed


@pytest.mark.skipif(
    sys.platform != "linux" or not all(shutil.which(tool) for tool in ("Xvfb", "wish", "xdotool")),
    reason="requires Xvfb, Tk and xdotool",
)
def test_typing_acknowledges_consumed_text_once_and_refuses_unconsumed_text(tmp_path):
    script = tmp_path / "editor.tcl"
    script.write_text(
        """text .editor
pack .editor
update
focus -force .editor
bind .editor <F6> {
    puts [binary encode base64 [encoding convertto utf-8 [.editor get 1.0 end-1c]]]
    flush stdout
}
bind .editor <F7> {focus -force .; puts unfocused; flush stdout}
bind .editor <F8> {
    if {[catch {selection get -selection CLIPBOARD -type UTF8_STRING} value]} {set value empty}
    puts $value
    flush stdout
}
bind .editor <ButtonPress-1> {puts down; flush stdout}
bind .editor <ButtonRelease-1> {puts up; flush stdout}
puts ready
flush stdout
""",
        encoding="utf-8",
    )

    def line(stream):
        assert select.select([stream], [], [], 5)[0], "The private display did not respond"
        return stream.readline().strip()

    with ExitStack() as stack:
        read, write = os.pipe()
        ready = stack.enter_context(os.fdopen(read, "rb"))
        with os.fdopen(write, "wb") as fd:
            server = stack.enter_context(
                subprocess.Popen(
                    [
                        "Xvfb",
                        "-displayfd",
                        str(write),
                        "-screen",
                        "0",
                        "640x480x24",
                        "-nolisten",
                        "tcp",
                    ],
                    pass_fds=(fd.fileno(),),
                )
            )
            stack.callback(server.terminate)
        number = line(ready)
        assert number.isdigit()
        display = ":" + number.decode("ascii")
        editor = stack.enter_context(
            subprocess.Popen(
                ["wish", str(script)],
                env={**os.environ, "DISPLAY": display},
                stdout=subprocess.PIPE,
            )
        )
        stack.callback(editor.terminate)
        assert line(editor.stdout) == b"ready"

        human = HumanInput(display)
        stack.callback(human.close)
        parts = ["Q", "ui", "ck ", "café", " 東京" * 1800, "!"]
        for part in parts:
            assert human({"kind": "text", "text": part}) == {"dispatched": True}
        human({"kind": "key", "keys": ["F6"]})
        assert base64.b64decode(line(editor.stdout)).decode("utf-8") == "".join(parts)

        assert human.private_clipboard
        human({"kind": "key", "keys": ["F8"]})
        assert line(editor.stdout) == b"!"
        human({"kind": "release"})
        assert not human.private_clipboard
        human({"kind": "key", "keys": ["F8"]})
        assert line(editor.stdout) == b"empty"

        human({"kind": "pointer", "x": 20, "y": 20, "buttons": 1})
        assert line(editor.stdout) == b"down"
        with pytest.raises(ValueError, match="exceeded"):
            human({"kind": "text", "text": "X" * 70000})
        assert line(editor.stdout) == b"up"

        human({"kind": "key", "keys": ["F7"]})
        assert line(editor.stdout) == b"unfocused"
        # The computer says that nothing took it: an answer, not a failure of its input.
        ignored = human({"kind": "text", "text": "no editor has focus"})
        assert ignored == {"dispatched": True, "taken": False}
        # The unread text is gone, and the same helper takes the next gesture.
        helper = human._process
        human({"kind": "pointer", "x": 20, "y": 20, "buttons": 1})
        assert line(editor.stdout) == b"down"
        human({"kind": "pointer", "x": 20, "y": 20, "buttons": 0})
        assert line(editor.stdout) == b"up"
        assert human._process is helper
        assert human({"kind": "release"}) == {"dispatched": True}
        # A helper that ends without an answer is still a failure.
        human({"kind": "pointer", "x": 20, "y": 20, "buttons": 0})
        human._process.kill()
        human._process.wait(5)
        with pytest.raises((InputUnconfirmed, OSError)):
            human({"kind": "text", "text": "lost"})
        assert human({"kind": "release"}) == {"dispatched": True}


@pytest.mark.skipif(
    sys.platform != "linux" or not all(shutil.which(tool) for tool in ("Xvfb", "wish", "xdotool")),
    reason="requires Xvfb, Tk and xdotool",
)
def test_letters_the_keyboard_lacks_and_held_keys_reach_a_slow_application(tmp_path):
    script = tmp_path / "keys.tcl"
    # The application is busy while the keys arrive, and reads them only afterwards.
    script.write_text(
        """text .editor
pack .editor
update
focus -force .editor
bind .editor <Pause> {after 1500}
bind .editor <F6> {
    puts [binary encode base64 [encoding convertto utf-8 [.editor get 1.0 end-1c]]]
    flush stdout
}
bind .editor <Control-ButtonPress-1> {puts control-click; flush stdout; break}
bind .editor <ButtonPress-1> {puts click; flush stdout; break}
puts ready
flush stdout
""",
        encoding="utf-8",
    )

    def line(stream):
        assert select.select([stream], [], [], 20)[0], "The private display did not respond"
        return stream.readline().strip()

    def press(symbol):
        return {"kind": "key", "keys": [f"0x{symbol:x}"]}

    with ExitStack() as stack:
        read, write = os.pipe()
        ready = stack.enter_context(os.fdopen(read, "rb"))
        with os.fdopen(write, "wb"):
            server = stack.enter_context(
                subprocess.Popen(
                    ["Xvfb", "-displayfd", str(write), "-screen", "0", "640x480x24"],
                    pass_fds=(write,),
                )
            )
            stack.callback(server.terminate)
        display = ":" + line(ready).decode("ascii")
        editor = stack.enter_context(
            subprocess.Popen(
                ["wish", str(script)],
                env={**os.environ, "DISPLAY": display},
                stdout=subprocess.PIPE,
            )
        )
        stack.callback(editor.terminate)
        assert line(editor.stdout) == b"ready"
        human = HumanInput(display)
        stack.callback(human.close)
        # Greek and Latin letters as a viewer names them, capitals without Shift (Caps Lock).
        symbols = {"ά": 0x7B1, "β": 0x7E2, "Γ": 0x7C3, "é": 0xE9, "Ü": 0xDC, "ж": 0x6D6, "Ł": 0x1A3}
        human(press(0xFF13))  # Pause
        for symbol in symbols.values():
            human(press(symbol))
        human({"kind": "presses", "presses": [[f"0x{0x01000000 | ord(c):x}"] for c in "日本 Ελλ"]})
        human({"kind": "key", "keys": ["F6"]})
        typed = base64.b64decode(line(editor.stdout)).decode("utf-8")
        assert typed == "".join(symbols) + "日本 Ελλ"

        for keys, seen in ({"keys": ["0xffe3"]}, b"control-click"), ({}, b"click"):
            human({"kind": "pointer", "x": 20, "y": 20, "buttons": 1, **keys})
            assert line(editor.stdout) == seen
            human({"kind": "pointer", "x": 20, "y": 20, "buttons": 0})
