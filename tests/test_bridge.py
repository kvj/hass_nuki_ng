"""Local Bridge regression tests. Run with unittest in a Home Assistant environment."""

import asyncio
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import requests

from custom_components.nuki_ng import nuki


def response(data, status=200):
    result = Mock(status_code=status)
    result.json.return_value = data
    return result


class BridgeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        def submit(fn):
            return asyncio.get_running_loop().run_in_executor(None, fn)

        hass = SimpleNamespace(async_add_executor_job=submit)
        self.api = nuki.NukiInterface(hass, bridge="bridge.invalid", token="test")
        self.get = self.enterContext(patch.object(nuki.requests, "get"))
        self.enterContext(patch.object(nuki, "BRIDGE_RETRY_DELAYS", (0, 0)))
        self.enterContext(patch.object(nuki, "BRIDGE_GAP", 0))

    async def test_transient_errors(self):
        self.get.side_effect = [
            requests.exceptions.ChunkedEncodingError(),
            requests.ConnectionError(),
            response({"ok": True}),
        ]
        self.assertEqual(await self.api.bridge_info(), {"ok": True})
        self.assertEqual(self.get.call_count, 3)

    async def test_busy_then_success(self):
        self.get.side_effect = [response({}, 503), response([{"nukiId": 42}])]
        self.assertIn(42, await self.api.bridge_list())
        self.assertEqual(self.get.call_count, 2)

    async def test_timeout_limit(self):
        self.get.side_effect = requests.Timeout("private-url")
        with self.assertRaises(nuki.HomeAssistantError) as ctx:
            await self.api.bridge_info()
        self.assertNotIn("private-url", str(ctx.exception))
        self.assertEqual(self.get.call_count, 3)

    async def test_permanent_error(self):
        self.get.return_value = response({}, 401)
        with self.assertRaises(nuki.HomeAssistantError):
            await self.api.bridge_info()
        self.get.assert_called_once()

    async def test_no_action_retries(self):
        self.get.side_effect = requests.Timeout()
        for call in (
            self.api.bridge_lock_action("1", "unlock", 0),
            self.api.bridge_reboot(),
            self.api.bridge_fwupdate(),
            self.api._bridge_request("/callback/add"),
            self.api._bridge_request("/callback/remove"),
        ):
            self.get.reset_mock()
            with self.assertRaises(nuki.HomeAssistantError):
                await call
            self.get.assert_called_once()
            self.assertFalse(self.get.call_args.kwargs["allow_redirects"])

    async def test_spacing(self):
        import time

        times = []

        def get(*args, **kwargs):
            times.append(time.monotonic())
            return response({})

        self.get.side_effect = get
        with patch.object(nuki, "BRIDGE_GAP", 0.25):
            await asyncio.gather(self.api.bridge_info(), self.api.bridge_info())
        self.assertGreaterEqual(times[1] - times[0], 0.24)

    async def test_cancelled_request_still_holds_lock(self):
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        release = threading.Event()

        def get(*args, **kwargs):
            loop.call_soon_threadsafe(started.set)
            release.wait(2)
            return response({})

        self.get.side_effect = get
        first = asyncio.create_task(self.api.bridge_info())
        await asyncio.wait_for(started.wait(), 2)
        first.cancel()
        second = asyncio.create_task(self.api.bridge_info())
        await asyncio.sleep(0.02)
        release.set()
        self.assertEqual(self.get.call_count, 1)
        with self.assertRaises(asyncio.CancelledError):
            await first
        await second
        self.assertEqual(self.get.call_count, 2)

    async def test_callback_in_second_slot(self):
        slots = [{"id": 0, "url": "other"}, {"id": 1, "url": "ours"}]
        self.get.return_value = response({"callbacks": slots})
        self.assertEqual(await self.api.bridge_check_callback("ours"), slots)
        self.get.assert_called_once()

    async def test_duplicate_slots(self):
        slots = [{"id": i, "url": "ours"} for i in range(3)]
        request = self.api._bridge_request = AsyncMock(
            side_effect=[{"callbacks": slots}, {}, {}, {"callbacks": slots[:1]}]
        )
        self.assertEqual(await self.api.bridge_check_callback("ours"), slots[:1])
        self.assertEqual(
            [call.args for call in request.await_args_list[1:3]],
            [("/callback/remove", {"id": 2}), ("/callback/remove", {"id": 1})],
        )

    async def test_full_bridge_preserves_other_clients(self):
        slots = [{"id": i, "url": str(i)} for i in range(3)]
        self.get.return_value = response({"callbacks": slots})
        with self.assertRaises(nuki.HomeAssistantError):
            await self.api.bridge_check_callback("ours")
        self.get.assert_called_once()

    async def test_add_only_when_missing(self):
        slots = [{"id": 0, "url": "other"}]
        final = slots + [{"id": 1, "url": "ours"}]
        self.get.side_effect = [
            response({"callbacks": slots}), response({"success": True}),
            response({"callbacks": final}),
        ]
        self.assertEqual(await self.api.bridge_check_callback("ours"), final)
        self.assertIn("/callback/add?", self.get.call_args_list[1].args[0])
