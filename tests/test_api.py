import asyncio
import importlib.util
import pathlib
import sys
import time

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

_p = pathlib.Path(__file__).parents[1] / "custom_components/malarenergi/api.py"
_spec = importlib.util.spec_from_file_location("me_api", _p)
api = importlib.util.module_from_spec(_spec)
sys.modules["me_api"] = api
_spec.loader.exec_module(api)


def test_hidden_field_parsing_unescapes():
    page = '<input type="hidden" id="ReturnUrl" name="ReturnUrl" value="/connect?a=1&amp;b=2" />'
    assert api._hidden(page, "ReturnUrl") == "/connect?a=1&b=2"
    assert api._hidden(page, "Missing") == ""


def test_tokens_roundtrip():
    t = api.Tokens.from_response({"access_token": "a", "refresh_token": "r", "expires_in": 60})
    d = t.as_dict()
    assert d["access_token"] == "a" and d["refresh_token"] == "r" and d["expires_at"] > 0


def test_tokens_keep_the_refresh_token_when_the_response_has_none():
    t = api.Tokens.from_response({"access_token": "a2", "expires_in": 60}, "old")
    assert t.refresh_token == "old"
    # a rotated one wins
    assert api.Tokens.from_response({"access_token": "a2", "refresh_token": "new"}, "old").refresh_token == "new"


class FakeServer:
    """Identity server + BFF in one: rotating one-time refresh tokens, like the real login."""

    def __init__(self, *, rotate=True):
        self.rotate = rotate
        self.access, self.refresh = "a1", "r1"
        self.n = 0
        self.token_calls = 0
        self.token_status = 200
        self.userinfo_status = 200
        self.revoke_access_after_requests = 0  # >0: the next N data requests answer 401

    async def token(self, request):
        self.token_calls += 1
        await asyncio.sleep(0.05)  # a slow answer: concurrent callers pile up behind it
        if self.token_status != 200:
            return web.Response(status=self.token_status)
        form = await request.post()
        if form["refresh_token"] != self.refresh:  # used or unknown refresh token
            return web.json_response({"error": "invalid_grant"}, status=400)
        self.n += 1
        self.access = f"a{self.n + 1}"
        body = {"access_token": self.access, "expires_in": 3600}
        if self.rotate:
            self.refresh = f"r{self.n + 1}"
            body["refresh_token"] = self.refresh
        return web.json_response(body)

    async def thing(self, request):
        await asyncio.sleep(0.01)
        if self.revoke_access_after_requests > 0:
            self.revoke_access_after_requests -= 1
            return web.Response(status=401)
        if request.headers["Authorization"] != f"Bearer {self.access}":
            return web.Response(status=401)
        return web.json_response({"ok": 1})

    async def account(self, request):
        return web.json_response({})

    async def userinfo(self, request):
        if self.userinfo_status != 200:
            return web.Response(status=self.userinfo_status, text="<html>nope</html>", content_type="text/html")
        return web.json_response({"mecid": ["123"]})


@pytest.fixture
async def srv(monkeypatch):
    fake = FakeServer()
    app = web.Application()
    app.router.add_post("/connect/token", fake.token)
    app.router.add_get("/connect/userinfo", fake.userinfo)
    app.router.add_get("/api/v2/thing", fake.thing)
    app.router.add_get("/api/v2/account", fake.account)
    async with TestServer(app) as server:
        base = str(server.make_url("")).rstrip("/")
        monkeypatch.setattr(api, "IDENTITY", base)
        monkeypatch.setattr(api, "BFF", base)
        fake.url = base
        yield fake


def _client(session, *, expires_in=3600, saved=None):
    tokens = api.Tokens("a1", "r1", time.time() + expires_in)
    return api.MalarenergiClient(session, tokens, saved.append if saved is not None else None)


async def test_refresh_without_rotation_keeps_and_persists_the_refresh_token(srv):
    srv.rotate = False
    saved = []
    async with aiohttp.ClientSession() as s:
        client = _client(s, expires_in=0, saved=saved)
        assert await client.get("/api/v2/thing") == {"ok": 1}
        assert client.tokens.access_token == "a2" and client.tokens.refresh_token == "r1"
        assert [t.refresh_token for t in saved] == ["r1"]
        # and the next refresh still works with it
        client.tokens.expires_at = 0
        assert await client.get("/api/v2/thing") == {"ok": 1}


async def test_concurrent_requests_refresh_once_when_the_access_token_expired(srv):
    saved = []
    async with aiohttp.ClientSession() as s:
        client = _client(s, expires_in=0, saved=saved)
        res = await asyncio.gather(*(client.get("/api/v2/thing") for _ in range(3)))
        assert res == [{"ok": 1}] * 3
        # a second refresh with the already rotated token would have been rejected as invalid_grant
        assert srv.token_calls == 1 and len(saved) == 1 and client.tokens.refresh_token == "r2"


async def test_concurrent_401s_refresh_once(srv):
    srv.access = "a-rotated-elsewhere"  # the server no longer accepts a1
    saved = []
    async with aiohttp.ClientSession() as s:
        client = _client(s, saved=saved)
        res = await asyncio.gather(*(client.get("/api/v2/thing") for _ in range(3)))
        assert res == [{"ok": 1}] * 3
        assert srv.token_calls == 1 and len(saved) == 1


async def test_rejected_refresh_token_is_an_auth_error(srv):
    srv.refresh = "something-else"
    async with aiohttp.ClientSession() as s:
        client = _client(s, expires_in=0)
        with pytest.raises(api.AuthError):
            await client.get("/api/v2/thing")


async def test_server_error_on_refresh_is_not_an_auth_error(srv):
    srv.token_status = 503
    async with aiohttp.ClientSession() as s:
        client = _client(s, expires_in=0)
        with pytest.raises(aiohttp.ClientResponseError):  # transient: the login stays
            await client.get("/api/v2/thing")
        assert client.tokens.refresh_token == "r1"


async def test_userinfo_server_error_is_a_plain_error_and_401_an_auth_error(srv):
    async with aiohttp.ClientSession() as s:
        client = _client(s)
        srv.userinfo_status = 503
        with pytest.raises(api.MalarenergiError) as err:
            await client.account()
        assert not isinstance(err.value, api.AuthError)
        srv.userinfo_status = 401
        with pytest.raises(api.AuthError):
            await client.account()
        srv.userinfo_status = 200
        assert await client.account() == {} and client.customer_id == "123"
