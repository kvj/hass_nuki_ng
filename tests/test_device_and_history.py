"""Regression tests for device registration and optional Web history."""
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import requests

from custom_components.nuki_ng import (
    DOMAIN, NukiEntity, _register_parents, dr, nuki,
)
from custom_components.nuki_ng.switch import AuthEntry


def coordinator(data):
    obj = object.__new__(nuki.NukiCoordinator)
    obj.entry = SimpleNamespace(entry_id="entry")
    obj.data = data
    obj.bridge_link = {}
    obj.auth_links = {}
    obj._log_failures = set()
    return obj


class ParentTests(unittest.TestCase):
    def setUp(self):
        self.registry = Mock()
        self.registry.async_get_or_create.side_effect = [
            SimpleNamespace(id="first"), SimpleNamespace(id="second")
        ]
        self.coord = coordinator({
            "bridge_info": {"ids": {"hardwareId": 91}},
            "devices": {42: {"name": "Door", "deviceType": 0, "web_auth": {1: {}}}},
        })
        self.enterContext(patch.object(dr, "DeviceInfo", type(
            "ModernInfo", (), {"__annotations__": {"via_device_id": str}}
        )))

    def test_hybrid(self):
        _register_parents(self.registry, self.coord)
        bridge, lock = self.registry.async_get_or_create.call_args_list
        self.assertEqual(bridge.kwargs["identifiers"], {(DOMAIN, 91)})
        self.assertEqual(lock.kwargs["identifiers"], {(DOMAIN, 42)})
        self.assertEqual(lock.kwargs["via_device_id"], "first")
        self.assertEqual(lock.kwargs["config_entry_id"], "entry")
        self.assertNotIn("via_device", lock.kwargs)
        entity = SimpleNamespace(coordinator=self.coord, device_id=42, get_name="Nuki Door",
                                 model="Nuki Smart Lock", data={})
        self.assertEqual(NukiEntity.device_info.fget(entity)["via_device_id"], "first")
        auth = AuthEntry.device_info.fget(entity)
        self.assertEqual(auth["identifiers"], {("web_id", 42)})
        self.assertEqual(auth["via_device_id"], "second")
        self.assertNotIn("via_device", auth)

    def test_web_only(self):
        self.coord.data["bridge_info"] = None
        _register_parents(self.registry, self.coord)
        self.assertEqual(self.coord.bridge_link, {})
        self.assertEqual(self.coord.auth_links[42], {"via_device_id": "first"})
        self.assertNotIn("via_device_id", self.registry.async_get_or_create.call_args.kwargs)

    def test_bridge_only(self):
        self.coord.data["devices"][42].pop("web_auth")
        _register_parents(self.registry, self.coord)
        self.registry.async_get_or_create.assert_called_once()
        self.assertEqual(self.coord.auth_links, {})

    def test_older_core(self):
        with patch.object(dr, "DeviceInfo", type("LegacyInfo", (), {"__annotations__": {}})):
            _register_parents(self.registry, self.coord)
        self.assertEqual(self.coord.bridge_link, {"via_device": (DOMAIN, 91)})
        self.assertEqual(self.coord.auth_links[42], {"via_device": (DOMAIN, 42)})


class HistoryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.coord = coordinator(None)
        self.api = self.coord.api = nuki.NukiInterface(Mock(), web_token="test")
        self.api.web_list = AsyncMock(side_effect=lambda: {
            42: {"nukiId": 42, "web": True, "deviceType": 0}
        })
        self.api.web_list_all_auths = AsyncMock(return_value={})
        self.api.web_async_json = AsyncMock()
        self.rows = [
            {"deviceType": 0, "action": 2, "date": "2026-01-01T02:00:00Z"},
            {"deviceType": 0, "action": 1, "date": "2026-01-01T01:00:00Z"},
        ]

    async def update(self):
        self.coord.data = await self.coord._update()
        return self.coord.device_data(42)

    async def test_one_request_two_different_actions(self):
        self.api.web_async_json.return_value = self.rows
        device = await self.update()
        self.api.web_async_json.assert_awaited_once()
        self.assertEqual(device["last_log"]["action"], "lock")
        self.assertEqual(device["last_unlock_log"]["action"], "unlock")

    async def test_http_500_on_first_refresh_and_recovery(self):
        error = nuki.HomeAssistantError("HTTP 500")
        self.api.web_async_json.side_effect = [error, error, self.rows, error]
        with self.assertLogs(nuki._LOGGER, level="WARNING") as logs:
            first = await self.update()
            self.assertEqual(first["last_log"], {})
            self.assertEqual(first["last_unlock_log"], {})
            await self.update()
            valid = await self.update()
            stale = await self.update()
        self.assertEqual(len(logs.records), 2)
        self.assertEqual(valid["last_log"], stale["last_log"])
        self.assertEqual(valid["last_unlock_log"], stale["last_unlock_log"])

    async def test_timeout_and_invalid_payload_keep_previous_history(self):
        self.api.web_async_json.side_effect = [self.rows, requests.Timeout(), {"error": True}]
        valid = await self.update()
        with self.assertLogs(nuki._LOGGER, level="WARNING"):
            for _ in range(2):
                stale = await self.update()
                self.assertEqual(valid["last_log"], stale["last_log"])
                self.assertEqual(valid["last_unlock_log"], stale["last_unlock_log"])

    async def test_empty_history(self):
        self.api.web_async_json.return_value = []
        self.assertEqual(await self.api.web_get_logs(42), ({}, {}))
