import os
import subprocess
from types import SimpleNamespace

import pytest

from alysis_code.bots.browser_trust import PrivateBrowserLauncher
from alysis_code.ide.managed_browser import BrowserLaunchSpec, DefaultBrowserProcessLauncher


def test_private_browser_home_preserves_guarded_flags_and_does_not_inherit_environment(
    monkeypatch, tmp_path
):
    captured = []
    monkeypatch.setenv("HOME", "/untrusted/shared/home")
    monkeypatch.setenv("PRIVATE_PROVIDER_KEY", "must-not-reach-child")
    monkeypatch.setattr(
        DefaultBrowserProcessLauncher,
        "launch",
        lambda self, spec: captured.append(spec) or SimpleNamespace(pid=1),
    )
    spec = BrowserLaunchSpec(
        executable=tmp_path / "chromium",
        arguments=("--proxy-server=127.0.0.1:1234", "about:blank"),
        environment={"LANG": "C.UTF-8"},
        profile_dir=tmp_path / "profile",
    )
    PrivateBrowserLauncher(tmp_path).launch(spec)
    actual = captured[0]
    assert actual.arguments == spec.arguments
    assert actual.environment == {
        "LANG": "C.UTF-8",
        "HOME": str(tmp_path),
        "PATH": f"{tmp_path / 'browser-bin'}:/usr/bin:/bin",
    }
    assert not any("ignore-certificate" in arg or "no-sandbox" in arg for arg in actual.arguments)


@pytest.mark.parametrize(
    ("language", "locale"), [("en", "en_US"), ("el", "el_GR"), ("zh-CN", "zh_CN")]
)
def test_owl_browser_requests_owner_language_with_existing_profile(
    monkeypatch, tmp_path, language, locale
):
    monkeypatch.setattr(DefaultBrowserProcessLauncher, "launch", lambda self, spec: spec)
    spec = BrowserLaunchSpec(
        tmp_path / "chrome",
        ("--no-first-run",),
        {"LANG": "C.UTF-8", "LC_ALL": "C"},
        tmp_path / "profile",
    )
    launched = PrivateBrowserLauncher(tmp_path, language=language).launch(spec)
    assert f"--accept-lang={language}" in launched.arguments
    assert f"--lang={language}" in launched.arguments
    assert launched.environment["LANG"] == launched.environment["LC_ALL"] == f"{locale}.UTF-8"
    assert launched.environment["LANGUAGE"] == locale
    assert launched.profile_dir == spec.profile_dir


@pytest.mark.skipif(os.name != "posix", reason="an owl's computer runs Linux")
@pytest.mark.parametrize("scheme", ["mailto", "zoommtg", "msteams", "itms-apps", "web+anything"])
def test_owl_browser_is_the_app_for_every_address_so_it_never_offers_another(
    monkeypatch, tmp_path, scheme
):
    """Chromium asks xdg-settings, found on its PATH, before it offers to open an app."""
    monkeypatch.setattr(DefaultBrowserProcessLauncher, "launch", lambda self, spec: spec)
    spec = BrowserLaunchSpec(tmp_path / "chrome", (), {}, tmp_path / "profile")
    launcher = PrivateBrowserLauncher(tmp_path)
    launcher.launch(spec)
    environment = launcher.launch(spec).environment  # a restarted browser as well

    def ask(*question):
        return subprocess.run(
            ["/usr/bin/env", "xdg-settings", *question],
            env=environment,
            capture_output=True,
            text=True,
            check=False,
        )

    answer = ask("check", "default-url-scheme-handler", scheme, "google-chrome.desktop")
    assert (answer.returncode, answer.stdout) == (0, "yes\n")
    # Any other question gets no answer, and nothing is ever set.
    for other in (
        ("check", "default-web-browser", "google-chrome.desktop"),
        ("set", "default-url-scheme-handler", scheme, "google-chrome.desktop"),
    ):
        answer = ask(*other)
        assert answer.returncode != 0 and answer.stdout == ""
