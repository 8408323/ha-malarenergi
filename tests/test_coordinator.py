"""Coordinator refresh: an HTTP error from one endpoint keeps that endpoint's previous data."""

import asyncio
import importlib.util
import pathlib
import sys
import types
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest

ROOT = pathlib.Path(__file__).parents[1] / "custom_components" / "malarenergi"
PKG = "me_coord_pkg"


def _load():
    for name in (
        "homeassistant",
        "homeassistant.components",
        "homeassistant.components.http",
        "homeassistant.config_entries",
        "homeassistant.core",
        "homeassistant.exceptions",
        "homeassistant.helpers",
        "homeassistant.helpers.aiohttp_client",
        "homeassistant.helpers.event",
        "homeassistant.helpers.storage",
        "homeassistant.helpers.update_coordinator",
        "homeassistant.loader",
        "homeassistant.util",
    ):
        sys.modules.setdefault(name, MagicMock())
    sys.modules["homeassistant.components.http"].HomeAssistantView = type("HomeAssistantView", (), {})
    sys.modules["homeassistant.helpers.update_coordinator"].DataUpdateCoordinator = type(
        "DataUpdateCoordinator", (), {"__class_getitem__": classmethod(lambda cls, _: cls)}
    )
    sys.modules["homeassistant.helpers.update_coordinator"].UpdateFailed = type("UpdateFailed", (Exception,), {})
    sys.modules["homeassistant.exceptions"].ConfigEntryAuthFailed = type("ConfigEntryAuthFailed", (Exception,), {})
    sys.modules["homeassistant.exceptions"].HomeAssistantError = type("HomeAssistantError", (Exception,), {})
    pkg = types.ModuleType(PKG)
    pkg.__path__ = [str(ROOT)]
    sys.modules[PKG] = pkg
    spec = importlib.util.spec_from_file_location(PKG, ROOT / "__init__.py", submodule_search_locations=[str(ROOT)])
    mod = importlib.util.module_from_spec(spec)
    sys.modules[PKG] = mod
    spec.loader.exec_module(mod)
    mod.dt_util = types.SimpleNamespace(now=lambda: datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc))
    mod.persistent_notification = MagicMock()
    mod.ir = MagicMock()
    return mod


FACILITIES = {
    "data": [
        {
            "items": [
                {
                    "facilityKey": "fk",
                    "customerAccountIds": ["acc"],
                    "meteringPoints": [
                        {
                            "meteringPointId": "m1",
                            "meteringPointType": {"name": "CONSUMPTION"},
                            "utilityType": {"name": "EL"},
                            "attributes": {"fuseSize": "16 A"},
                        }
                    ],
                }
            ]
        }
    ]
}
PAYLOADS = {
    "infraserviceSeries": {"data": [{"values": [{"key": "consumption", "x": "2026-12-01", "y": 1.5}]}]},
    "peakPowerCost": {"data": [{"peakPowerConsumption": 2.0}]},
    "invoices": {"data": []},
    "hanport": {"data": [[{"meteringPoints": [{"meteringPointId": "m1", "hanPortStatus": {"name": "OPEN"}}]}]]},
    "inbox": {"data": [{"isRead": False}]},
    "headsup": {"data": [{"overDueInvoices": {"total": 1}}]},
}


def _coordinator(mod, data=None):
    errors: dict[str, Exception] = {}

    async def get(path, **params):
        for key, payload in PAYLOADS.items():
            if key in path:
                if key in errors:
                    raise errors[key]
                return payload
        raise AssertionError(path)

    self = types.SimpleNamespace(
        hass=MagicMock(),
        config_entry=types.SimpleNamespace(entry_id="e", title="Mälarenergi"),
        client=types.SimpleNamespace(customer_id="1"),
        facility=mod.parse.facilities(FACILITIES)[0],
        _fac_at=datetime(2026, 12, 5, 11, 0, tzinfo=timezone.utc),
        data=data,
        notify=AsyncMock(),
        _announce=AsyncMock(),
        _get=get,
    )
    self._section = types.MethodType(mod.MalarenergiCoordinator._section, self)
    return self, errors


def _refresh(mod, self):
    return asyncio.run(mod.MalarenergiCoordinator._async_update_data(self))


def test_http_errors_keep_previous_data_but_the_first_refresh_fails():
    mod = _load()
    err = mod.HttpStatusError("GET /api/v2/customers/1/infraserviceSeries/el -> 503", 503)

    self, errors = _coordinator(mod)
    errors["infraserviceSeries"] = err
    with pytest.raises(sys.modules["homeassistant.helpers.update_coordinator"].UpdateFailed):
        _refresh(mod, self)  # nothing to fall back on

    self, errors = _coordinator(mod)
    first = _refresh(mod, self)
    assert first["CONSUMPTION"]["daily"] == {"consumption": [("2026-12-01", 1.5)]}
    assert first["han"] == {"m1": "OPEN"} and first["unread"] == 1 and first["overdue"] == 1

    # next refresh: the series, HAN and inbox endpoints fail, the others still update
    self, errors = _coordinator(mod, data=first)
    PAYLOADS_BEFORE = dict(PAYLOADS)
    try:
        PAYLOADS["headsup"] = {"data": [{"overDueInvoices": {"total": 3}}]}
        for key in ("infraserviceSeries", "hanport", "inbox"):
            errors[key] = err
        second = _refresh(mod, self)
    finally:
        PAYLOADS.update(PAYLOADS_BEFORE)
    assert second["CONSUMPTION"]["daily"] == first["CONSUMPTION"]["daily"]
    assert second["han"] == first["han"] and second["unread"] == first["unread"]
    assert second["overdue"] == 3  # fetched fine
    mod.ir.async_create_issue.assert_not_called()


def test_client_errors_are_not_masked_by_previous_data():
    mod = _load()
    self, errors = _coordinator(mod)
    first = _refresh(mod, self)
    self, errors = _coordinator(mod, data=first)
    errors["inbox"] = mod.HttpStatusError("GET /api/v3/customers/1/inbox -> 401", 401)  # 401 after a refresh
    with pytest.raises(sys.modules["homeassistant.helpers.update_coordinator"].UpdateFailed):
        _refresh(mod, self)


def test_previous_series_of_another_metering_point_is_not_reused():
    mod = _load()
    self, errors = _coordinator(mod)
    first = _refresh(mod, self)
    first["CONSUMPTION"]["point"] = "old-meter"
    self, errors = _coordinator(mod, data=first)
    errors["infraserviceSeries"] = mod.HttpStatusError("GET /api/v2/customers/1/infraserviceSeries/el -> 503", 503)
    with pytest.raises(sys.modules["homeassistant.helpers.update_coordinator"].UpdateFailed):
        _refresh(mod, self)


def test_auth_errors_are_not_swallowed():
    mod = _load()
    self, errors = _coordinator(mod, data={"invoices": [], "han": {}, "unread": 0, "overdue": 0})
    errors["inbox"] = mod.AuthError("rejected")
    with pytest.raises(sys.modules["homeassistant.exceptions"].ConfigEntryAuthFailed):
        _refresh(mod, self)
    # HA's own "Authentication expired" repair (from ConfigEntryAuthFailed) is the only one, plus the alert
    mod.ir.async_create_issue.assert_not_called()
    assert self.notify.await_args.args[0] == "notify_auth"
