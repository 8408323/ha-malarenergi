"""BankID on the same device: autostart token, app links, the login page's state and the config flow step."""

import asyncio
import importlib.util
import pathlib
import re
import sys
import types
from unittest.mock import MagicMock

import aiohttp
import pytest

ROOT = pathlib.Path(__file__).parents[1] / "custom_components" / "malarenergi"
PKG = "me_bankid_pkg"


class _ConfigFlow:
    def __init_subclass__(cls, domain=None, **kw):
        super().__init_subclass__(**kw)


def _load(name: str):
    for mod in (
        "homeassistant",
        "homeassistant.components",
        "homeassistant.components.http",
        "homeassistant.config_entries",
        "homeassistant.core",
        "homeassistant.helpers",
        "homeassistant.helpers.aiohttp_client",
    ):
        sys.modules.setdefault(mod, MagicMock())
    sys.modules["homeassistant.components.http"].HomeAssistantView = type("HomeAssistantView", (), {})
    sys.modules["homeassistant.config_entries"].ConfigFlow = _ConfigFlow
    if PKG not in sys.modules:
        pkg = types.ModuleType(PKG)
        pkg.__path__ = [str(ROOT)]
        sys.modules[PKG] = pkg
    full = f"{PKG}.{name}"
    if full not in sys.modules:
        spec = importlib.util.spec_from_file_location(full, ROOT / f"{name}.py")
        mod = importlib.util.module_from_spec(spec)
        sys.modules[full] = mod
        spec.loader.exec_module(mod)
    return sys.modules[full]


def test_autostart_token_and_app_links():
    api = _load("api")
    url = "bankid:///?autostarttoken=29b729bf-9521-4e81-9dc4-7b6e26261c00&redirect=null"
    tok = api.autostart_token(url)
    assert tok == "29b729bf-9521-4e81-9dc4-7b6e26261c00"
    assert api.autostart_token("") == "" and api.autostart_token("bankid:///?redirect=null") == ""
    assert api.bankid_app_url(tok) == f"https://app.bankid.com/?autostarttoken={tok}&redirect=null"
    assert api.bankid_app_url(tok, legacy=True) == f"bankid:///?autostarttoken={tok}&redirect=null"


LOGIN_FORM = (
    '<input name="__RequestVerificationToken" type="hidden" value="csrf" />'
    '<input type="hidden" id="ReturnUrl" name="ReturnUrl" value="/connect/authorize/callback?x=1" />'
)
ORDER_PAGE = (
    '<input type="hidden" id="AMRSelected" value="0" />'
    '<input type="hidden" id="LoginOrderRef" value="ref-1" />'
    '<input type="hidden" id="ReturnUrl" value="/connect/authorize/callback?x=1" />'
    '<input type="hidden" id="AutoStartAppUrl" value="bankid:///?autostarttoken=tok-1&amp;redirect=null" />'
    '<input type="hidden" id="QrCode" value="UVI=" />'
    '<input type="hidden" id="QrCodeStartState" value="qrstate" />'
)


class _Resp:
    def __init__(self, body, status=200):
        self.body, self.status = body, status

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def raise_for_status(self):
        if self.status >= 400:
            raise aiohttp.ClientResponseError(None, (), status=self.status)

    async def text(self):
        return self.body

    async def json(self, content_type=None):
        return self.body


class _Session:
    """Mitt Mälarenergi's login pages (aioresponses can't mock this aiohttp version)."""

    def __init__(self, status=200):
        self.sent = []
        self.status = status  # of every answer: 503 plays an error page

    def get(self, url, **kw):
        assert url.startswith("https://identity.malarenergi.se/connect/authorize?")
        return _Resp(LOGIN_FORM, self.status)

    def post(self, url, **kw):
        self.sent.append((url, kw))
        if url.endswith("/BankID/Login"):
            return _Resp(ORDER_PAGE, self.status)
        if url.endswith("/BankID/QrCode"):
            return _Resp({"qrCodeAsBase64": "TkVX"}, self.status)
        assert url.endswith("/BankID/Collect")
        return _Resp({"status": "failed", "hintCode": "startFailed", "message": "Starta BankID-appen."}, self.status)

    async def close(self):
        pass


async def test_one_order_has_both_the_qr_and_the_autostart_token():
    api = _load("api")
    session = _Session()
    login = api.BankIDLogin(lambda: session)
    await login.start()
    assert session.sent[0][1]["data"]["button"] == "loginMobileBankIDOtherDevice"
    assert login.status == "pending"
    assert login.qr_png_b64 == "UVI="
    assert login.autostart_token == "tok-1"
    assert await login.collect() is None
    assert session.sent[1][1]["json"]["orderRef"] == "ref-1"
    assert (login.status, login.hint_code) == ("failed", "startFailed")
    await login.refresh_qr()  # a frame is only worth a short wait
    assert login.qr_png_b64 == "TkVX" and session.sent[2][1]["timeout"] is api.QR_TIMEOUT


async def test_a_server_error_page_is_a_retryable_failure_not_an_answer():
    api = _load("api")
    login = api.BankIDLogin(lambda: _Session(status=503))
    with pytest.raises(aiohttp.ClientResponseError):
        await login.start()
    login._order_ref = "ref-1"
    with pytest.raises(aiohttp.ClientResponseError):  # not read as a failed order
        await login.collect()
    # any other status is Mälarenergi's answer about the order, read as before
    login = api.BankIDLogin(lambda: _Session(status=400))
    login._order_ref = "ref-1"
    assert await login.collect() is None
    assert (login.status, login.hint_code) == ("failed", "startFailed")


async def test_login_requests_give_up_on_a_stuck_connection():
    api, view = _load("api"), _load("bankid_view")
    # a handshake that loses packets is abandoned for a new try long before TCP's own ~30 s of retries
    assert api.LOGIN_TIMEOUT.sock_connect and api.LOGIN_TIMEOUT.sock_connect < 10
    assert api.LOGIN_TIMEOUT.total and api.LOGIN_TIMEOUT.total <= 30
    session = view._login_session()
    try:
        assert session.timeout is api.LOGIN_TIMEOUT
    finally:
        await session.close()


class _FakeLogin:
    """Two orders: the first times out unscanned (startFailed), the second is signed."""

    made = []

    def __init__(self, factory):
        self.n = len(_FakeLogin.made) + 1
        _FakeLogin.made.append(self)
        self.status, self.message, self.hint_code, self.qr_png_b64 = "starting", "", "", "QR"
        self.autostart_token = ""

    async def start(self, this_device=False):
        self.status, self.autostart_token = "pending", f"tok-{self.n}"

    async def collect(self):
        if self.n == 1:
            self.status, self.hint_code, self.message = "failed", "startFailed", "Starta BankID-appen."
            return None
        self.status = "complete"
        return "/connect/authorize/callback?x=1"

    async def finish(self, url):
        return "tokens"

    async def close(self):
        pass


def _hass():
    flow = types.SimpleNamespace(calls=[])

    async def configure(flow_id, data):
        flow.calls.append((flow_id, data))

    flow.async_configure = configure
    return types.SimpleNamespace(config_entries=types.SimpleNamespace(flow=flow), data={})


async def test_attempt_renews_an_expired_order_and_its_app_link(monkeypatch):
    view = _load("bankid_view")
    _FakeLogin.made = []
    monkeypatch.setattr(view, "BankIDLogin", _FakeLogin)
    real_sleep = asyncio.sleep
    monkeypatch.setattr(view.asyncio, "sleep", lambda s: real_sleep(0))
    hass = _hass()
    att = view.LoginAttempt(hass, "flow-1")
    assert att.app_url() == "" and not att.done  # no order yet
    view.ATTEMPTS[att.key] = att
    await att._run()
    assert len(_FakeLogin.made) == 2  # unscanned order replaced instead of failing the login
    assert att.status == "complete" and att.tokens == "tokens" and att.done
    assert hass.config_entries.flow.calls == [("flow-1", {"done": True})]
    assert att.key not in view.ATTEMPTS


class _FlakyLogin:
    """A bad line: the first order doesn't start, then one poll and one token fetch fail; each try goes through."""

    made = []
    att = None
    seen_retrying = []

    def __init__(self, factory):
        self.n = len(_FlakyLogin.made) + 1
        _FlakyLogin.made.append(self)
        self.status, self.message, self.hint_code, self.qr_png_b64, self.autostart_token = "starting", "", "", "", ""
        self.polls = self.fetches = 0

    def _seen(self):
        _FlakyLogin.seen_retrying.append(_FlakyLogin.att.retrying)

    async def start(self, this_device=False):
        if self.n == 1:
            raise TimeoutError
        self._seen()
        self.status, self.qr_png_b64, self.autostart_token = "pending", "QR", "tok"

    async def collect(self):
        self.polls += 1
        if self.polls == 1:
            raise aiohttp.ServerDisconnectedError
        self._seen()
        self.status = "complete"
        return "/connect/authorize/callback?x=1"

    async def finish(self, url):
        self.fetches += 1
        if self.fetches == 1:
            raise aiohttp.ClientConnectionError("connection reset")
        self._seen()
        return "tokens"

    async def close(self):
        pass


def _quick_sleep(monkeypatch, view):
    real_sleep = asyncio.sleep
    monkeypatch.setattr(view.asyncio, "sleep", lambda s: real_sleep(0))


async def test_network_failures_are_retried_instead_of_ending_the_login(monkeypatch):
    view = _load("bankid_view")
    _FlakyLogin.made, _FlakyLogin.seen_retrying = [], []
    monkeypatch.setattr(view, "BankIDLogin", _FlakyLogin)
    _quick_sleep(monkeypatch, view)
    hass = _hass()
    att = _FlakyLogin.att = view.LoginAttempt(hass, "flow-1")
    view.ATTEMPTS[att.key] = att
    await att._run()
    assert len(_FlakyLogin.made) == 2  # the order that didn't start was tried again on a new session
    assert _FlakyLogin.seen_retrying == [True, True, True]  # the page said so while each retry ran
    assert att.status == "complete" and att.tokens == "tokens" and not att.retrying
    assert hass.config_entries.flow.calls == [("flow-1", {"done": True})]


async def test_the_login_gives_up_when_mitt_malarenergi_stays_unreachable(monkeypatch):
    view = _load("bankid_view")

    class Unreachable(_FlakyLogin):
        async def start(self, this_device=False):
            raise aiohttp.ClientConnectionError("no route to host")

    _FlakyLogin.made = []
    monkeypatch.setattr(view, "BankIDLogin", Unreachable)
    _quick_sleep(monkeypatch, view)
    hass = _hass()
    att = view.LoginAttempt(hass, "flow-1")
    view.ATTEMPTS[att.key] = att
    await att._run()
    assert len(_FlakyLogin.made) == view.NETWORK_TRIES
    assert att.status == "error" and att.message == view.NO_CONTACT and att.done and not att.retrying
    assert hass.config_entries.flow.calls == [("flow-1", {"done": True})]


async def test_a_slow_order_start_is_logged(monkeypatch, caplog):
    view = _load("bankid_view")
    _FakeLogin.made = []
    monkeypatch.setattr(view, "BankIDLogin", _FakeLogin)
    monkeypatch.setattr(view, "SLOW_START", -1)  # every start counts as slow
    att = view.LoginAttempt(_hass(), "flow-1")
    await att._new_order()
    assert "connection to Mälarenergi is slow" in caplog.text


async def test_a_qr_frame_that_times_out_is_skipped():
    view = _load("bankid_view")
    att = view.LoginAttempt(_hass(), "flow-1")

    async def slow_frame():
        raise TimeoutError

    att._login = types.SimpleNamespace(refresh_qr=slow_frame, qr_png_b64="OLD", autostart_token="")
    att.status = "pending"
    await att.fresh_qr()  # no exception: the page asks for the next frame within a second
    assert att.state()["qr"] == "OLD"


def test_the_page_shows_a_spinner_not_a_broken_image_while_the_order_starts():
    view = _load("bankid_view")
    att = view.LoginAttempt(_hass(), "flow-1")
    st = att.state()
    assert (st["status"], st["qr"], st["app_url"], st["retrying"]) == ("starting", "", "", False)
    att.retrying = True
    assert att.state()["retrying"] is True
    page = view.PAGE
    # no <img> without a src (a broken image) while there's no QR code: a spinner stands in for it
    assert '<img id=q alt="BankID QR" hidden>' in page and "<div class=ph id=ph>" in page
    assert "[hidden]{display:none!important}" in page
    assert "r.retrying?T.retry:r.status==='starting'?" in page and "T.slow" in page
    for text in ("starting:'Startar BankID…'", "slow:'Väntar på svar", "retry:'Får inget svar från Mälarenergi"):
        assert text in page
    for text in ("starting:'Starting BankID…'", "slow:'Waiting for", "retry:'No answer from Mälarenergi"):
        assert text in page


def test_page_state_and_open_redirect_follow_the_current_order():
    view = _load("bankid_view")
    att = view.LoginAttempt(_hass(), "flow-1")
    att._login = types.SimpleNamespace(autostart_token="tok-9", qr_png_b64="QR")
    att.status = "pending"
    st = att.state()
    assert st["app_url"] == "https://app.bankid.com/?autostarttoken=tok-9&redirect=null"
    assert st["app_url_legacy"] == "bankid:///?autostarttoken=tok-9&redirect=null"
    assert st["qr"] == "QR"

    view.ATTEMPTS[att.key] = att
    try:
        r = asyncio.run(view.BankIDOpenView().get(None, att.key))
        assert r.status == 302 and r.headers["Location"] == st["app_url"]
        att.status = "complete"  # order gone: back to the page, which shows what happened
        r = asyncio.run(view.BankIDOpenView().get(None, att.key))
        assert r.headers["Location"] == att.url
    finally:
        view.ATTEMPTS.pop(att.key, None)
    r = asyncio.run(view.BankIDOpenView().get(None, "unknown"))
    assert r.headers["Location"] == f"{view.PATH}/unknown"


def test_dialog_links_open_in_the_browser_not_inside_the_ha_app():
    view = _load("bankid_view")
    att = view.LoginAttempt(_hass(), "flow-1")
    links = view.bankid_links(att)
    assert links["open_app"] == f'<a href="{att.open_url}" target="_blank">'
    assert links["open_page"] == f'<a href="{att.url}" target="_blank">'
    assert links["end"] == "</a>"
    for lang in ("sv", "en"):
        import json

        text = json.loads((ROOT / "translations" / f"{lang}.json").read_text())["config"]["step"]["bankid"]
        assert {"{open_app}", "{open_page}", "{end}"} <= set(re.findall(r"\{\w+\}", text["description"]))


@pytest.fixture
def flow(monkeypatch):
    cf = _load("config_flow")

    class Attempt:
        def __init__(self, hass, flow_id):
            self.url, self.open_url, self.status = "/api/malarenergi/bankid/k", "/api/malarenergi/bankid/k/open", "x"

        def start(self):
            self.status = "pending"

        @property
        def done(self):
            return self.status in ("complete", "error")

    monkeypatch.setattr(cf, "LoginAttempt", Attempt)
    f = cf.MalarenergiConfigFlow()
    f.hass = types.SimpleNamespace(data={cf._VIEWS_REGISTERED: True})
    f.flow_id = "flow-1"
    f.async_external_step = lambda **kw: ("external", kw)
    f.async_external_step_done = lambda **kw: ("done", kw)
    return f


async def test_bankid_step_links_to_the_app_and_waits_while_pending(flow):
    kind, kw = await flow.async_step_bankid()
    assert kind == "external" and kw["url"] == "/api/malarenergi/bankid/k"
    assert 'href="/api/malarenergi/bankid/k/open"' in kw["description_placeholders"]["open_app"]
    # the frontend fetching the flow (e.g. back from the BankID app) re-runs the step: still waiting
    assert (await flow.async_step_bankid())[0] == "external"
    assert (await flow.async_step_bankid({"done": True})) == ("done", {"next_step_id": "finish"})


async def test_bankid_step_is_done_once_the_attempt_ended(flow):
    await flow.async_step_bankid()
    flow._attempt.status = "complete"
    assert (await flow.async_step_bankid())[0] == "done"
