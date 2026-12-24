"""Private Chromium home with the qualified Linux image's system CA trust.

NSS does not automatically use Debian's OpenSSL CA bundle. Import its public
CA certificates into a new per-browser database; never disable TLS validation
or accept a certificate supplied by a page/model. No keys or host profile copy.
"""

from __future__ import annotations

import hashlib
import os
import ssl
import stat
import subprocess
from dataclasses import replace

from ..ide.managed_browser import DefaultBrowserProcessLauncher
from .computer_locale import locale_environment, time_zone_environment


def prepare_system_trust(home):
    bundle = "/etc/ssl/certs/ca-certificates.crt"
    fd = os.open(bundle, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != 0
            or info.st_mode & 0o022
            or info.st_size > 2 * 1024 * 1024
        ):
            raise ValueError("System CA bundle is not a bounded administrator-owned file.")
        with os.fdopen(os.dup(fd), "rb") as stream:
            pem = stream.read(2 * 1024 * 1024 + 1).decode("ascii")
        if len(pem) > 2 * 1024 * 1024:
            raise ValueError("System CA bundle exceeds its allowance.")
    finally:
        os.close(fd)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_verify_locations(cadata=pem)
    certificates = context.get_ca_certs(binary_form=True)
    if not 1 <= len(certificates) <= 1024:
        raise ValueError("System CA collection is unavailable or too large.")
    database = home / ".pki" / "nssdb"
    database.mkdir(mode=0o700, parents=True)

    def run(args, payload=None):
        result = subprocess.run(
            ["/usr/bin/certutil", *args, "-d", "sql:" + str(database)],
            input=payload,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
            env={"PATH": "/usr/bin:/bin"},
            check=False,
        )
        if result.returncode:
            raise RuntimeError("Private browser system trust initialization failed.")

    run(["-N", "--empty-password"])
    for certificate in certificates:
        run(
            ["-A", "-t", "C,,", "-n", "system-" + hashlib.sha256(certificate).hexdigest()],
            certificate,
        )


# Chromium's answer to "is this browser already the app for this kind of address?" comes from the
# desktop's ``xdg-settings``. This one says yes for every kind, and nothing else.
_HANDLES_EVERY_ADDRESS = """#!/bin/sh
[ "$1 $2" = "check default-url-scheme-handler" ] && { echo yes; exit 0; }
exit 1
"""


def decline_outside_apps(home):
    """A folder that, first on the browser's PATH, keeps it from offering to open other apps.

    A page can send the browser to an address that belongs to an app (a meeting client, a mail
    program, a shop). The browser then asks its person whether to open that app, in a prompt of
    its own that no page view shows and that swallows every click on the page while it is open.
    An owl's computer has no such app, so the prompt can only get in the way. A browser that is
    itself the app for an address drops the request without asking, and the page carries on.
    """
    folder = home / "browser-bin"
    folder.mkdir(mode=0o700, exist_ok=True)
    settings = folder / "xdg-settings"
    settings.write_text(_HANDLES_EVERY_ADDRESS, encoding="ascii")
    settings.chmod(0o700)
    return folder


class PrivateBrowserLauncher(DefaultBrowserProcessLauncher):
    def __init__(self, home, *, language=None):
        self.home = home
        self.language = language

    def launch(self, spec):
        arguments = spec.arguments
        if self.language is not None:
            from .models import BrowserLanguageSettings

            language = BrowserLanguageSettings(browser_language=self.language).browser_language
            arguments = (*arguments, f"--lang={language}", f"--accept-lang={language}")
        return super().launch(
            replace(
                spec,
                arguments=arguments,
                environment={
                    **spec.environment,
                    **locale_environment(self.language),
                    **time_zone_environment(),
                    "HOME": str(self.home),
                    "PATH": f"{decline_outside_apps(self.home)}:/usr/bin:/bin",
                },
            )
        )
