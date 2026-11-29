import asyncio
import unittest
from datetime import timedelta

from aiohttp import web

from keel_telegram_bot.updates.home_assistant import HomeAssistantUpdateSource

TOKEN = "test-token"


def _entity(entity_id, state="on", installed="1.0.0", latest="1.1.0", features=1 | 4 | 16, **attributes):
    return {
        "entity_id": entity_id,
        "state": state,
        "attributes": {
            "friendly_name": f"Name of {entity_id}",
            "title": "Software",
            "installed_version": installed,
            "latest_version": latest,
            "release_url": "https://example.com/release",
            "release_summary": "Fixes",
            "in_progress": False,
            "supported_features": features,
            **attributes,
        },
    }


class FakeHomeAssistant:
    """
    The parts of the REST API of Home Assistant the source uses
    """

    def __init__(self):
        self.states = []
        self.calls = []
        # what the entity reports after update.install, one state per read, the last one stays
        self.after_install = {}
        self.app = web.Application()
        self.app.router.add_get("/api/states", self._get_states)
        self.app.router.add_get("/api/states/{entity_id}", self._get_state)
        self.app.router.add_post("/api/services/update/{service}", self._service)

    def _authorized(self, request):
        return request.headers.get("Authorization") == f"Bearer {TOKEN}"

    async def _get_states(self, request):
        if not self._authorized(request):
            return web.Response(status=401, text="401: Unauthorized")
        return web.json_response(self.states + [{"entity_id": "light.kitchen", "state": "on", "attributes": {}}])

    async def _get_state(self, request):
        entity_id = request.match_info["entity_id"]
        pending = self.after_install.get(entity_id)
        if pending:
            state = pending.pop(0) if len(pending) > 1 else pending[0]
            return web.json_response(state)
        for state in self.states:
            if state["entity_id"] == entity_id:
                return web.json_response(state)
        return web.Response(status=404)

    async def _service(self, request):
        if not self._authorized(request):
            return web.Response(status=401)
        self.calls.append((request.match_info["service"], await request.json()))
        return web.json_response([])


class HomeAssistantSourceTest(unittest.TestCase):

    def _run(self, test, **kwargs):
        fake = FakeHomeAssistant()

        async def run():
            runner = web.AppRunner(fake.app)
            await runner.setup()
            site = web.TCPSite(runner, "127.0.0.1", 0)
            await site.start()
            port = site._server.sockets[0].getsockname()[1]
            options = {"poll_interval": 0, **kwargs}
            source = HomeAssistantUpdateSource(f"http://127.0.0.1:{port}/", options.pop("token", TOKEN),
                                               timedelta(hours=1), **options)
            try:
                return await test(fake, source)
            finally:
                await runner.cleanup()

        return asyncio.run(run())

    def test_check(self):
        async def test(fake, source):
            fake.states = [
                _entity("update.wled_firmware"),
                _entity("update.esphome", features=0),
                # up to date, skipped, unavailable
                _entity("update.shelly", state="off", latest="1.0.0"),
                _entity("update.skipped", state="off", skipped_version="1.1.0"),
                _entity("update.gone", state="unavailable", latest=None),
                _entity("update.hacs_card", in_progress=True),
            ]
            return await source.check()

        items = self._run(test, confirm=["update.*_firmware"])
        self.assertEqual(["update.wled_firmware", "update.esphome", "update.hacs_card"], [x.key for x in items])
        wled, esphome, hacs = items
        self.assertEqual(("home_assistant", "Name of update.wled_firmware", "1.0.0", "1.1.0"),
                         (wled.source, wled.title, wled.installed, wled.latest))
        self.assertEqual(("https://example.com/release", "Fixes"), (wled.release_url, wled.release_summary))
        self.assertTrue(wled.can_install)
        self.assertTrue(wled.confirm)
        self.assertFalse(esphome.can_install)
        self.assertFalse(esphome.confirm)
        self.assertTrue(hacs.in_progress)

    def test_include_exclude(self):
        async def test(fake, source):
            fake.states = [_entity("update.wled_firmware"), _entity("update.hacs"), _entity("update.home_assistant")]
            return [x.key for x in await source.check()]

        self.assertEqual(["update.wled_firmware", "update.hacs"],
                         self._run(test, exclude=["update.home_assistant*"]))
        self.assertEqual(["update.wled_firmware"], self._run(test, include=["update.*_firmware"]))

    def test_wrong_token(self):
        async def test(fake, source):
            await source.check()

        with self.assertRaisesRegex(RuntimeError, "answered 401"):
            self._run(test, token="wrong")

    def test_install_waits_for_the_new_version(self):
        async def test(fake, source):
            fake.states = [_entity("update.wled_firmware")]
            item = (await source.check())[0]
            fake.after_install["update.wled_firmware"] = [
                _entity("update.wled_firmware", in_progress=True),
                _entity("update.wled_firmware", in_progress=True),
                _entity("update.wled_firmware", state="off", installed="1.1.0"),
            ]
            return await source.install(item), fake.calls

        result, calls = self._run(test)
        self.assertTrue(result.ok)
        self.assertEqual("Installed 1.1.0", result.message)
        self.assertEqual([("install", {"entity_id": "update.wled_firmware"})], calls)

    def test_install_fails_when_not_in_progress(self):
        async def test(fake, source):
            fake.states = [_entity("update.wled_firmware")]
            item = (await source.check())[0]
            return await source.install(item)

        result = self._run(test)
        self.assertFalse(result.ok)
        self.assertIn("Installation failed, 1.0.0 is installed", result.message)

    def test_install_timeout_without_progress(self):
        async def test(fake, source):
            fake.states = [_entity("update.hacs", features=1)]
            item = (await source.check())[0]
            return await source.install(item)

        result = self._run(test, install_timeout=timedelta(seconds=0))
        self.assertFalse(result.ok)
        self.assertIn("1.0.0 is still installed after 0 minutes", result.message)

    def test_skip(self):
        async def test(fake, source):
            fake.states = [_entity("update.wled_firmware")]
            await source.skip((await source.check())[0])
            return fake.calls

        self.assertEqual([("skip", {"entity_id": "update.wled_firmware"})], self._run(test))

    def test_needs_url_and_token(self):
        with self.assertRaises(ValueError):
            HomeAssistantUpdateSource("", TOKEN, timedelta(hours=1))
        with self.assertRaises(ValueError):
            HomeAssistantUpdateSource("http://x", None, timedelta(hours=1))
