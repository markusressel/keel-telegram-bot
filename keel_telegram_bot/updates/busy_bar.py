import asyncio
import logging
import re
import time
from datetime import timedelta
from typing import Any, Dict, List, Optional, Tuple

import aiohttp

from keel_telegram_bot.updates import UpdateItem, UpdateSource, InstallResult

LOGGER = logging.getLogger(__name__)

GITHUB_REPOSITORY = "busy-app/busybar-firmware"
REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=30)
# the update package has about 13 MB, uploaded over WiFi
TRANSFER_TIMEOUT = aiohttp.ClientTimeout(total=600)
# the device rejects bigger packages anyway (413)
MAX_PACKAGE_SIZE = 100 * 1024 * 1024
# interval to read the firmware version while the device installs and reboots
INSTALL_POLL_INTERVAL = 10
KEY = "firmware"


def compare_versions(a: str, b: str) -> int:
    """
    Compares dotted versions numerically, a leading "v" and a suffix ("-rc1") of a part are ignored
    :return: -1, 0 or 1
    """

    def parts(version: str) -> List[int]:
        result = []
        for part in version.strip().lstrip("vV").split("."):
            match = re.match(r"\d+", part)
            result.append(int(match.group(0)) if match else 0)
        return result

    x, y = parts(a), parts(b)
    length = max(len(x), len(y))
    x += [0] * (length - len(x))
    y += [0] * (length - len(y))
    return (x > y) - (x < y)


class BusyBarUpdateSource(UpdateSource):
    """
    The firmware of a BUSY Bar, through its local API (https://busy.app). The device does not need internet access:
    the bot compares its version with the latest release on GitHub, downloads the update package of the release and
    uploads it to the device (POST /api/update). The device installs it and reboots.
    """

    def __init__(self, address: str, token: str, interval: timedelta,
                 install_timeout: timedelta = timedelta(minutes=15), repository: str = GITHUB_REPOSITORY,
                 github_url: str = "https://api.github.com", poll_interval: float = INSTALL_POLL_INTERVAL):
        """
        :param address: host name or address of the device, f.ex. "192.168.5.109", or a base URL
        :param token: API key of the device (X-API-Token)
        :param install_timeout: maximum time from the upload until the device reports the new version
        """
        super().__init__("busy_bar", "BUSY Bar", interval)
        if not address or not token:
            raise ValueError("The BUSY Bar needs an address and an API key")
        self._url = (address if "://" in address else f"http://{address}").rstrip("/")
        self._token = str(token)
        self._install_timeout = install_timeout
        self._repository = repository
        self._github_url = github_url.rstrip("/")
        self._poll_interval = poll_interval

    async def _device(self, method: str, path: str, data: Optional[bytes] = None,
                      timeout: aiohttp.ClientTimeout = REQUEST_TIMEOUT) -> Any:
        headers = {"X-API-Token": self._token}
        if data is not None:
            headers["Content-Type"] = "application/octet-stream"
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.request(method, f"{self._url}{path}", data=data, headers=headers) as response:
                if response.status in (401, 403):
                    raise RuntimeError(f"The BUSY Bar answered {response.status}: the API key is wrong or missing")
                if response.status >= 400:
                    text = (await response.text())[:200]
                    raise RuntimeError(f"The BUSY Bar answered {response.status} for {method} {path}: {text}")
                return await response.json(content_type=None)

    async def _firmware(self) -> Dict:
        return await self._device("GET", "/api/status/firmware")

    async def _latest_release(self) -> Dict:
        headers = {"Accept": "application/vnd.github+json"}
        url = f"{self._github_url}/repos/{self._repository}/releases/latest"
        async with aiohttp.ClientSession(timeout=REQUEST_TIMEOUT) as session:
            async with session.get(url, headers=headers) as response:
                if response.status >= 400:
                    raise RuntimeError(f"GitHub answered {response.status} for the latest release")
                return await response.json(content_type=None)

    @staticmethod
    def _find_package(release: Dict, target: Optional[int]) -> Optional[Dict]:
        """
        The update package of the release for the hardware target of the device, f.ex.
        "busybar-f22-update_signed-1.5.1.tgz" for target 22
        """
        packages = [x for x in release.get("assets", []) if x.get("name", "").endswith(".tgz")]
        if target is not None:
            packages = [x for x in packages if x["name"].startswith(f"busybar-f{target}-")]
        return packages[0] if len(packages) == 1 else None

    async def _state(self) -> Tuple[Dict, Dict]:
        return await asyncio.gather(self._firmware(), self._latest_release())

    async def check(self) -> List[UpdateItem]:
        firmware, release = await self._state()
        installed = str(firmware.get("version") or "")
        latest = str(release.get("tag_name") or "")
        if not installed or not latest:
            raise RuntimeError(f"No version: installed '{installed}', latest '{latest}'")
        if compare_versions(installed, latest) >= 0:
            return []

        package = self._find_package(release, firmware.get("target"))
        in_progress = False
        try:
            status = await self._device("GET", "/api/update/status")
            in_progress = (status.get("install") or {}).get("action", "none") not in ("none", "")
        except Exception as ex:
            LOGGER.debug(f"Cannot read the update status of the BUSY Bar: {ex}")

        return [UpdateItem(
            source=self.name,
            key=KEY,
            title="BUSY Bar firmware",
            installed=installed,
            latest=latest,
            release_url=release.get("html_url"),
            release_summary=release.get("body"),
            can_install=package is not None,
            # an upload reboots the device
            confirm=True,
            in_progress=in_progress,
        )]

    async def install(self, item: UpdateItem) -> InstallResult:
        firmware, release = await self._state()
        if str(release.get("tag_name")) != item.latest:
            return InstallResult(ok=False, message=f"The latest release is {release.get('tag_name')} now, "
                                                   f"not {item.latest}")
        package = self._find_package(release, firmware.get("target"))
        if package is None:
            return InstallResult(ok=False, message=f"No update package for target {firmware.get('target')} "
                                                   f"in release {item.latest}")
        if package.get("size", 0) > MAX_PACKAGE_SIZE:
            return InstallResult(ok=False, message=f"The update package {package['name']} is too big")

        LOGGER.info(f"Downloading {package['name']}")
        async with aiohttp.ClientSession(timeout=TRANSFER_TIMEOUT) as session:
            async with session.get(package["browser_download_url"]) as response:
                if response.status >= 400:
                    return InstallResult(ok=False, message=f"GitHub answered {response.status} for "
                                                           f"{package['name']}")
                data = await response.read()
        if package.get("size") is not None and len(data) != package["size"]:
            return InstallResult(ok=False, message=f"Downloaded {len(data)} bytes of {package['name']}, "
                                                   f"expected {package['size']}")

        LOGGER.info(f"Uploading {package['name']} ({len(data)} bytes) to the BUSY Bar")
        # the device checks the signature of the package, installs it and reboots
        await self._device("POST", "/api/update", data=data, timeout=TRANSFER_TIMEOUT)

        deadline = time.monotonic() + self._install_timeout.total_seconds()
        installed = item.installed
        while time.monotonic() < deadline:
            await asyncio.sleep(self._poll_interval)
            try:
                installed = str((await self._firmware()).get("version"))
            except Exception as ex:
                # rebooting
                LOGGER.debug(f"BUSY Bar not reachable: {ex}")
                continue
            if installed == item.latest:
                return InstallResult(ok=True, message=f"Installed {installed}")

        status = ""
        try:
            install = (await self._device("GET", "/api/update/status")).get("install") or {}
            status = f" (update status: {install.get('status')}, {install.get('detail') or 'no detail'})"
        except Exception:
            pass
        minutes = round(self._install_timeout.total_seconds() / 60)
        return InstallResult(ok=False, message=f"{installed} is still installed {minutes} minutes after the "
                                               f"upload{status}")
