"""An owl's computer shows the person's time, and has a plain text editor.

The owner tells the computer host the person's time zone (ALYSIS_TIME_ZONE, an IANA name); the
host sends it with browser_start, before the computer's desktop and browser start; the computer
sets TZ for its clock, its apps and the owl's commands, but only to a zone its own time zone
database has. Anything else leaves the computer on UTC, and its clock says so.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
from test_bots_cloud_browser import BrowserProvider

from alysis_code.bots import computer_locale
from alysis_code.bots.cloud_desktop import CloudDesktopFactory
from alysis_code.bots.compute import ComputerSpec
from alysis_code.bots.computer_locale import time_zone_environment, time_zone_name
from alysis_code.bots.desktop_worker import DOCK_APPS, write_dock
from alysis_code.owl_computer.state import HostState


@pytest.fixture
def zoneinfo(tmp_path, monkeypatch):
    root = tmp_path / "zoneinfo"
    for name in ("Europe/Athens", "America/Argentina/Buenos_Aires", "Asia/Shanghai", "UTC"):
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_bytes(b"TZif")
    monkeypatch.setattr(computer_locale, "ZONEINFO", root)
    return root


def test_only_an_iana_zone_the_computer_has_is_taken(zoneinfo):
    for name in ("Europe/Athens", "America/Argentina/Buenos_Aires", "Asia/Shanghai", "UTC"):
        assert time_zone_name(name) == name
    for value in (
        None,
        5,
        "",
        "Europe/Atlantis",  # well formed, but not in the computer's database
        "../etc/passwd",
        "Europe/../../etc/passwd",
        "/usr/share/zoneinfo/Europe/Athens",
        "EST5EDT,M3.2.0",  # a POSIX rule, not a name
        "Europe/Athens\n",
        "Ευρώπη/Αθήνα",
        "A/" + "b" * 64,
    ):
        assert time_zone_name(value) is None, value
    # The host, on another system, checks the name alone.
    assert time_zone_name("Europe/Atlantis", check_files=False) == "Europe/Atlantis"
    assert time_zone_name("../etc", check_files=False) is None


def test_the_computers_processes_get_tz_only_for_a_zone_it_has(zoneinfo):
    assert time_zone_environment({"TZ": "Asia/Shanghai"}) == {"TZ": "Asia/Shanghai"}
    assert time_zone_environment({"TZ": "Europe/Atlantis"}) == {}
    assert time_zone_environment({}) == {}


def test_the_host_sends_the_persons_time_zone_with_browser_start(tmp_path):
    for zone in ("Europe/Athens", None):
        provider = BrowserProvider()
        state = HostState(tmp_path / (zone or "none").replace("/", "-"), time_zone=zone)
        factory = CloudDesktopFactory(
            "owner", provider, ComputerSpec("image"), tmp_path, browser_enabled=True, store=state
        )
        browser = factory.browser("owl", lambda: False)
        try:
            start = next(
                call
                for call in reversed(provider.actions)
                if isinstance(call, dict) and call.get("operation") == "browser_start"
            )
            assert start["arguments"].get("time_zone") == zone
        finally:
            browser.finish()


def test_a_store_that_knows_no_time_zone_sends_none(tmp_path):
    from alysis_code.bots.models import BotInput
    from alysis_code.bots.store import Store

    store = Store(tmp_path / "bots.db")
    bot = store.save_bot("owner", BotInput(name="Assistant", purpose="Browse"))
    provider = BrowserProvider()
    factory = CloudDesktopFactory(
        "owner", provider, ComputerSpec("image"), tmp_path, browser_enabled=True, store=store
    )
    browser = factory.browser(bot["id"], lambda: False)
    try:
        start = next(
            call
            for call in reversed(provider.actions)
            if isinstance(call, dict) and call.get("operation") == "browser_start"
        )
        assert "time_zone" not in start["arguments"]
    finally:
        browser.finish()


def test_the_host_reads_the_owners_time_zone_from_its_environment(monkeypatch):
    from alysis_code.owl_computer import service

    assert service.TIME_ZONE_ENV == "ALYSIS_TIME_ZONE"
    # An unknown bootstrap field is refused, so the zone never rides the bootstrap.
    assert "time_zone" not in service.FIELDS


@pytest.mark.skipif(sys.platform != "linux", reason="the desktop's jail is Linux's")
def test_the_desktop_jail_gets_tz(zoneinfo, tmp_path, monkeypatch):
    from alysis_code.bots.desktop_linux import OfflineLinuxDesktop

    desktop = object.__new__(OfflineLinuxDesktop)
    desktop.language, desktop.shared_display, desktop.packages = "el", None, None
    desktop.workspace, desktop.launchers, desktop.session_id = tmp_path, tmp_path, "session"
    monkeypatch.setenv("TZ", "Europe/Athens")
    argv = desktop.build_argv(tmp_path)
    assert (
        argv[argv.index("TZ") - 1] == "--setenv" and argv[argv.index("TZ") + 1] == "Europe/Athens"
    )
    monkeypatch.setenv("TZ", "Europe/Atlantis")
    assert "TZ" not in desktop.build_argv(tmp_path)


def test_the_dock_offers_a_plain_text_editor_once_installed(tmp_path):
    assert any(argv[0] == "/usr/bin/mousepad" for _, _, _, argv in DOCK_APPS)
    settings = write_dock(tmp_path, available=lambda path: True).read_text()
    editor = (tmp_path / "text.desktop").read_text(encoding="utf-8")
    assert "Exec=/usr/bin/mousepad" in editor
    assert "Name=Text editor" in editor and "Name[el]=Επεξεργαστής κειμένου" in editor
    assert f"launcher_item_app = {tmp_path / 'text.desktop'}" in settings
    # An image from before it has none, and gets no launcher.
    os.remove(tmp_path / "text.desktop")
    write_dock(tmp_path, available=lambda path: path != "/usr/bin/mousepad")
    assert not (tmp_path / "text.desktop").exists()


def test_the_image_installs_the_editor_and_the_time_zone_database():
    root = Path(__file__).resolve().parents[1] / "scripts" / "bots-local"
    for builder in ("build_windows_image.py", "build_macos_image.py"):
        text = (root / builder).read_text(encoding="utf-8")
        assert '"mousepad",' in text and '"tzdata",' in text, builder
    cloud = (root.parent / "bots-cloud" / "Dockerfile").read_text(encoding="utf-8").split()
    assert "mousepad" in cloud and "tzdata" in cloud
