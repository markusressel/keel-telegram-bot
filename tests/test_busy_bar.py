import asyncio
import unittest
from datetime import timedelta

from aiohttp import web

from keel_telegram_bot.updates.busy_bar import BusyBarUpdateSource, compare_versions

KEY = "123456"
PACKAGE = b"signed update package"


class FakeBusyBarAndGitHub:
    """
    The local API of the device and the release API of GitHub, in one server
    """

    def __init__(self):
        self.version = "1.4.0"
        self.target = 22
        self.tag = "1.5.1"
        self.assets = None
        self.uploads = []
        # the version the device reports after an upload, None: it keeps the old one
        self.version_after_upload = "1.5.1"
        # firmware reads that fail after the upload (reboot)
        self.offline_reads = 2
        self.action = "none"
        self.app = web.Application(client_max_size=10 * 1024 * 1024)
        self.app.router.add_get("/api/status/firmware", self._firmware)
        self.app.router.add_get("/api/update/status", self._status)
        self.app.router.add_post("/api/update", self._update)
        self.app.router.add_get("/repos/busy-app/busybar-firmware/releases/latest", self._release)
        self.app.router.add_get("/download/{name}", self._download)
        self.base = None

    def _authorized(self, request):
        return request.headers.get("X-API-Token") == KEY

    async def _firmware(self, request):
        if not self._authorized(request):
            return web.json_response({"error": "forbidden"}, status=403)
        if self.uploads and self.offline_reads > 0:
            self.offline_reads -= 1
            return web.Response(status=503)
        return web.json_response({"version": self.version, "target": self.target, "branch": "release"})

    async def _status(self, request):
        return web.json_response({"install": {"action": self.action, "status": "ok", "detail": ""}})

    async def _update(self, request):
        if not self._authorized(request):
            return web.json_response({"error": "forbidden"}, status=403)
        self.uploads.append((request.content_type, await request.read()))
        if self.version_after_upload is not None:
            self.version = self.version_after_upload
        return web.json_response({"result": "OK"})

    async def _release(self, request):
        assets = self.assets if self.assets is not None else [
            {"name": f"busybar-f22-update_signed-{self.tag}.tgz", "size": len(PACKAGE),
             "browser_download_url": f"{self.base}/download/busybar-f22-update_signed-{self.tag}.tgz"},
        ]
        return web.json_response({"tag_name": self.tag, "html_url": f"https://github.com/x/{self.tag}",
                                  "body": "## What's New\n\nApps", "assets": assets})

    async def _download(self, request):
        return web.Response(body=PACKAGE)


class BusyBarSourceTest(unittest.TestCase):

    def _run(self, test, token=KEY, setup=None, **kwargs):
        fake = FakeBusyBarAndGitHub()
        if setup is not None:
            setup(fake)

        async def run():
            runner = web.AppRunner(fake.app)
            await runner.setup()
            site = web.TCPSite(runner, "127.0.0.1", 0)
            await site.start()
            port = site._server.sockets[0].getsockname()[1]
            fake.base = f"http://127.0.0.1:{port}"
            source = BusyBarUpdateSource(f"127.0.0.1:{port}", token, timedelta(hours=6), github_url=fake.base,
                                         poll_interval=0, **kwargs)
            try:
                return await test(fake, source)
            finally:
                await runner.cleanup()

        return asyncio.run(run())

    def test_compare_versions(self):
        self.assertEqual(-1, compare_versions("1.4.0", "1.5.1"))
        self.assertEqual(0, compare_versions("v1.5", "1.5.0"))
        self.assertEqual(1, compare_versions("1.10.0", "1.9.9"))
        self.assertEqual(0, compare_versions("1.5.1-rc1", "1.5.1"))

    def test_check(self):
        async def test(fake, source):
            return await source.check()

        items = self._run(test)
        self.assertEqual(1, len(items))
        item = items[0]
        self.assertEqual(("busy_bar", "firmware", "1.4.0", "1.5.1"), (item.source, item.key, item.installed,
                                                                         item.latest))
        self.assertEqual("https://github.com/x/1.5.1", item.release_url)
        self.assertIn("Apps", item.release_summary)
        self.assertTrue(item.can_install)
        self.assertTrue(item.confirm)
        self.assertFalse(item.in_progress)

    def test_up_to_date(self):
        async def test(fake, source):
            fake.version = "1.5.1"
            return await source.check()

        self.assertEqual([], self._run(test))

    def test_no_package_for_the_target(self):
        async def test(fake, source):
            fake.target = 23
            return await source.check()

        self.assertFalse(self._run(test)[0].can_install)

    def test_wrong_key(self):
        async def test(fake, source):
            await source.check()

        with self.assertRaisesRegex(RuntimeError, "API key is wrong"):
            self._run(test, token="999")

    def test_install(self):
        async def test(fake, source):
            item = (await source.check())[0]
            return await source.install(item), fake.uploads

        result, uploads = self._run(test)
        self.assertTrue(result.ok)
        self.assertEqual("Installed 1.5.1", result.message)
        self.assertEqual([("application/octet-stream", PACKAGE)], uploads)

    def test_install_not_applied(self):
        def setup(fake):
            fake.version_after_upload = None

        async def test(fake, source):
            item = (await source.check())[0]
            return await source.install(item)

        result = self._run(test, setup=setup, install_timeout=timedelta(seconds=0.2))
        self.assertFalse(result.ok)
        self.assertIn("1.4.0 is still installed", result.message)
        self.assertIn("update status: ok", result.message)

    def test_install_refuses_a_changed_release(self):
        async def test(fake, source):
            item = (await source.check())[0]
            fake.tag = "1.5.2"
            return await source.install(item), fake.uploads

        result, uploads = self._run(test)
        self.assertFalse(result.ok)
        self.assertIn("1.5.2", result.message)
        self.assertEqual([], uploads)

    def test_install_refuses_a_truncated_download(self):
        async def test(fake, source):
            item = (await source.check())[0]
            fake.assets = [{"name": "busybar-f22-update_signed-1.5.1.tgz", "size": len(PACKAGE) + 1,
                            "browser_download_url": f"{fake.base}/download/x.tgz"}]
            return await source.install(item), fake.uploads

        result, uploads = self._run(test)
        self.assertFalse(result.ok)
        self.assertIn("expected", result.message)
        self.assertEqual([], uploads)

    def test_needs_address_and_key(self):
        with self.assertRaises(ValueError):
            BusyBarUpdateSource("", KEY, timedelta(hours=6))
        with self.assertRaises(ValueError):
            BusyBarUpdateSource("192.168.5.109", None, timedelta(hours=6))
