"""The Mac owl computer's network settles before its browser starts: the image takes an IPv4
address alone (no late IPv6 address change to cut the browser's first page), and the bridge the
host waits on answers only after that address, within a bound the host's own wait allows."""

from __future__ import annotations

import re
from pathlib import Path

from alysis_code.bots.local_vm import READY_WAIT_SECONDS

BUILDER = Path(__file__).resolve().parents[1] / "scripts" / "bots-local" / "build_macos_image.py"


def _section(text: str, start: str, end: str) -> str:
    return text.split(start, 1)[1].split(end, 1)[0]


def test_the_computer_takes_an_ipv4_address_and_no_late_ipv6_one():
    text = BUILDER.read_text(encoding="utf-8")
    network = _section(text, "00-alysis-computer.network <<'NETWORK'", "\nNETWORK\n")
    lines = {line.strip() for line in network.splitlines() if line.strip()}
    assert {"DHCP=ipv4", "LinkLocalAddressing=no", "IPv6AcceptRA=no"} <= lines
    assert "DHCP=yes" not in lines


def test_the_bridge_answers_once_the_address_is_in_within_the_hosts_wait():
    text = BUILDER.read_text(encoding="utf-8")
    unit = _section(text, "[Unit]", "[Service]")
    after = next(line for line in unit.splitlines() if line.startswith("After="))
    assert "network-online.target" in after.split("=", 1)[1].split()
    assert "Wants=network-online.target" in unit.splitlines()
    wait = _section(text, "10-alysis.conf <<'WAIT'", "\nWAIT\n")
    command = [line for line in wait.splitlines() if line.startswith("ExecStart=")]
    # The packaged command is replaced, not added to.
    assert command[0] == "ExecStart="
    arguments = command[1].split()
    assert arguments[0].endswith("/systemd-networkd-wait-online") and "--ipv4" in arguments
    bound = int(re.fullmatch(r"--timeout=(\d+)", arguments[-1]).group(1))
    # A computer whose network never comes up still starts before the host gives up on it.
    assert 0 < bound < READY_WAIT_SECONDS / 2
    assert (
        "systemd-networkd-wait-online"
        in text.split("systemctl enable systemd-networkd", 1)[1].split("\n", 1)[0]
    )
