"""When a Bubblewrap sandbox has ended, as far as the kernel says.

``test_contained_command_approval_linux.py`` checks the reserved folders with
real sandboxes.
"""

from __future__ import annotations

import errno
import os

import pytest

from alysis_code.bubblewrap_owner import sandbox_ended

pytestmark = pytest.mark.skipif(os.name == "nt", reason="holds POSIX locks and descriptors")


@pytest.mark.parametrize(
    ("answer", "ended"),
    [
        (errno.ESRCH, True),
        # The kernel's answer about a process that is gone while its number is still in use.
        (errno.EINVAL, True),
        (errno.EMFILE, False),
        (errno.ENOSYS, False),
    ],
)
def test_sandbox_has_ended_only_if_the_kernel_says_so(monkeypatch, answer, ended):
    def pidfd_open(pid):
        assert pid == 4242
        raise OSError(answer, "pidfd_open")

    monkeypatch.setattr(os, "pidfd_open", pidfd_open, raising=False)
    report, written = os.pipe()
    try:
        os.write(written, b'{"child-pid": 4242}')
        assert sandbox_ended(report) is ended
    finally:
        os.close(report)
        os.close(written)
