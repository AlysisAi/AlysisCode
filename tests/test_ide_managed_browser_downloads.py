"""Saving a file from the owl's browser: what the click may lead to, and what the caller hears."""

import base64
import threading
import time
from pathlib import Path

import pytest

import alysis_code.ide.managed_browser as mb
from alysis_code.ide.managed_browser import (
    BrowserDownloadTooLargeError,
    BrowserNoDownloadError,
    BrowserSecurityError,
)
from tests.test_ide_managed_browser_hands import PAGE, FakePage, Node, start

NEW = "new-tab-session"
OTHER = "other-tab-session"


class Site(FakePage):
    """A page with one control, whose click does what the test says."""

    HANDLED = FakePage.HANDLED | {"Page.getFrameTree"}

    def __init__(self, does):
        super().__init__()
        self.browser_events: list[dict] = []
        self.folder: Path | None = None
        self.tabs = {"other-tab": OTHER}
        self.shows = {OTHER: ("other-tab", "https://other.test/", "text/html")}
        self.main = ("loader-1", "https://example.test/start", "text/html", None)
        self.file = b"%PDF-1.7 \xce\xb1"
        self.status = 200
        self.add(PAGE, 14, Node("main-frame", "A", [(10, 10, 80, 20)]))
        self.nodes[(PAGE, 14)].on_click = lambda values: does(self)

    def guarded_page_sessions(self, *, session_id):
        return dict(self.tabs)

    def drain_browser_events(self, *, max_events, timeout, cancel=None):
        found, self.browser_events = self.browser_events, []
        if not found:
            time.sleep(0.005)
        return found

    def call(self, method, params=None, *, session_id=None, timeout, cancel=None):
        values = dict(params or {})
        if method == "Browser.setDownloadBehavior" and values["behavior"] == "allowAndName":
            self.folder = Path(values["downloadPath"])
        if method == "Network.loadNetworkResource":
            self.loaded = (values, session_id)
            stream = {"stream": "1"} if self.status < 400 else {}
            return {"resource": {"success": True, "httpStatusCode": self.status, **stream}}
        if method == "IO.read":
            data, self.file = self.file[: values["size"]], self.file[values["size"] :]
            encoded = base64.b64encode(data).decode()
            return {"data": encoded, "base64Encoded": True, "eof": not self.file}
        if method == "IO.close":
            return {}
        return super().call(method, params, session_id=session_id, timeout=timeout, cancel=cancel)

    def _Page_getFrameTree(self, values, session):
        if session in self.shows:
            frame, url, kind = self.shows[session]
            return {
                "frameTree": {
                    "frame": {"id": frame, "url": url, "mimeType": kind, "loaderId": "x-" + url}
                }
            }
        tree = super()._Page_getFrameTree(values, session)
        if session == PAGE:
            loader, url, kind, unreachable = self.main
            tree["frameTree"]["frame"].update(loaderId=loader, url=url, mimeType=kind)
            if unreachable:
                tree["frameTree"]["frame"]["unreachableUrl"] = unreachable
        return tree

    def begins(self, frame, data=b"data", *, guid="g1", ends=True):
        (self.folder / guid).write_bytes(data)
        progress = {"guid": guid, "receivedBytes": len(data), "totalBytes": len(data)}
        self.browser_events.append(
            {"method": "Browser.downloadWillBegin", "params": {"guid": guid, "frameId": frame}}
        )
        if ends:
            self.browser_events.append(
                {
                    "method": "Browser.downloadProgress",
                    "params": {**progress, "state": "completed"},
                }
            )


def save(tmp_path, does, *, max_bytes=1000, **changes):
    page = Site(does)
    for name, value in changes.items():
        setattr(page, name, value)
    service, sid = start(tmp_path, page)
    try:
        return page, service.download(
            "owner", sid, None, max_bytes=max_bytes, expected_backend_node_id=14
        )
    finally:
        service.close_all()


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    monkeypatch.setattr(mb, "_DOWNLOAD_START_SECONDS", 0.3)
    monkeypatch.setattr(mb, "_SHOWN_FILE_POLL_SECONDS", 0.02)


@pytest.mark.parametrize("frame", ["main-frame", "a frame the click added", "a tab it opened"])
def test_a_download_the_page_starts_itself_is_saved(tmp_path, frame):
    _, data = save(tmp_path, lambda page: page.begins(frame, "Τιμολόγιο".encode()))
    assert data.decode() == "Τιμολόγιο"


def test_what_another_tab_downloads_at_that_moment_is_never_taken(tmp_path):
    with pytest.raises(BrowserSecurityError):
        save(tmp_path, lambda page: page.begins("other-tab"))


@pytest.mark.parametrize("new_tab", [False, True])
def test_a_file_the_browser_shows_instead_of_downloading_is_saved_too(tmp_path, new_tab):
    url = "https://example.test/%CF%84%CE%B9%CE%BC%CE%AE.pdf"

    def opens(page):
        if new_tab:
            page.tabs["new-tab"] = NEW
            page.shows[NEW] = ("new-tab", url, "application/pdf")
        else:
            page.main = ("loader-2", url, "application/pdf", None)

    page, data = save(tmp_path, opens)
    assert data == b"%PDF-1.7 \xce\xb1"
    asked, session = page.loaded
    assert (asked["url"], session) == (url, NEW if new_tab else PAGE)
    assert asked["options"]["includeCredentials"] is True


@pytest.mark.parametrize("does", ["nothing", "opens a page", "error page", "refused"])
def test_a_click_that_brings_no_file_says_so_soon(tmp_path, does):
    def click(page):
        if does == "opens a page":
            page.main = ("loader-2", "https://example.test/next", "text/html", None)
        elif does == "error page":
            page.main = ("loader-2", "chrome-error://chromewebdata/", "text/html", "https://x.test")
        elif does == "refused":
            page.main = ("loader-2", "https://example.test/a.pdf", "application/pdf", None)

    started = time.monotonic()
    with pytest.raises(BrowserNoDownloadError) as failure:
        save(tmp_path, click, status=403)
    assert failure.value.input_sent is True
    assert time.monotonic() - started < 5


@pytest.mark.parametrize("shown", [False, True])
def test_a_file_over_the_limit_is_named_as_that(tmp_path, shown):
    def click(page):
        if shown:
            page.main = ("loader-2", "https://example.test/a.pdf", "application/pdf", None)
        else:
            page.begins("main-frame", b"x" * 50, ends=False)
            page.browser_events.append(
                {
                    "method": "Browser.downloadProgress",
                    "params": {"guid": "g1", "receivedBytes": 1, "totalBytes": 50},
                }
            )

    with pytest.raises(BrowserDownloadTooLargeError):
        save(tmp_path, click, max_bytes=9)


def test_a_long_download_goes_on_over_several_requests(monkeypatch, tmp_path):
    import alysis_code.bots.cloud_browser_worker as worker
    from alysis_code.bots.cloud_browser import RemoteBrowser

    monkeypatch.setattr(worker, "DOWNLOAD_WAIT_SECONDS", 0.05)
    release, asked = threading.Event(), []

    class Browser:
        def download(self, owner, sid, selector, *, max_bytes, collect, cancel, **options):
            assert release.wait(5)
            return collect(iter([b"ok"]), 2)

    bridge = object.__new__(worker.BrowserBridge)
    bridge.session, bridge.root, bridge.downloading = "s", tmp_path, None
    bridge.computer = type(
        "Computer",
        (),
        {"browser": Browser(), "session_id": "s", "ensure_browser": lambda self: False},
    )()
    remote = object.__new__(RemoteBrowser)
    remote.executor = type(
        "Executor",
        (),
        {
            "owner": "s",
            "session_id": "s",
            "browser_features": frozenset(worker.FEATURES),
            "_surface": None,
        },
    )()

    def rpc(method, arguments, cancel=None):
        asked.append(method)
        if len(asked) == 3:
            release.set()
        answer = bridge.call({"method": method, **arguments})
        if "path" in answer:
            raise LookupError(answer["bytes"])  # the transfer itself is tested elsewhere
        return answer

    remote._rpc = rpc
    with pytest.raises(LookupError, match="2"):
        remote.download("s", "s", "#link", max_bytes=10, collect=None)
    assert asked[:3] == ["download", "download_wait", "download_wait"]
