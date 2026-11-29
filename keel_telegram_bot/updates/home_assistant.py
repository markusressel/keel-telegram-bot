import asyncio
import fnmatch
import logging
import time
from datetime import timedelta
from typing import Any, Dict, List, Optional

import aiohttp

from keel_telegram_bot.updates import UpdateItem, UpdateSource, InstallResult

LOGGER = logging.getLogger(__name__)

# UpdateEntityFeature of Home Assistant
FEATURE_INSTALL = 1
FEATURE_PROGRESS = 4

# Home Assistant answers a service call after at most 10 seconds, the installation goes on in the background.
# The state is read in this interval until the new version is installed.
INSTALL_POLL_INTERVAL = 10
# an entity that reports its progress and is not installing anymore this many times in a row has failed
NOT_IN_PROGRESS_LIMIT = 3

REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=30)


class HomeAssistantUpdateSource(UpdateSource):
    """
    The update entities of Home Assistant (integrations, HACS, device firmware), through its REST API.

    An entity in the state "on" has an update. Skipping calls update.skip, so Home Assistant shows it as skipped
    too. Installing calls update.install and waits until the entity reports the new version.
    """

    def __init__(self, url: str, token: str, interval: timedelta,
                 include: Optional[List[str]] = None, exclude: Optional[List[str]] = None,
                 confirm: Optional[List[str]] = None, install_timeout: timedelta = timedelta(minutes=30),
                 poll_interval: float = INSTALL_POLL_INTERVAL):
        """
        :param url: base URL, f.ex. "http://home-assistant:8123"
        :param token: long-lived access token
        :param include: entity ids to announce (shell patterns), all if empty
        :param exclude: entity ids to never announce (shell patterns)
        :param confirm: entity ids whose installation needs a confirmation (shell patterns)
        """
        super().__init__("home_assistant", "Home Assistant", interval)
        if not url or not token:
            raise ValueError("Home Assistant needs a URL and a token")
        self._url = url.rstrip("/")
        self._token = token
        self._include = include or []
        self._exclude = exclude or []
        self._confirm = confirm or []
        self._install_timeout = install_timeout
        self._poll_interval = poll_interval

    @staticmethod
    def _matches(entity_id: str, patterns: List[str]) -> bool:
        return any(fnmatch.fnmatchcase(entity_id, x) for x in patterns)

    def _is_wanted(self, entity_id: str) -> bool:
        if self._include and not self._matches(entity_id, self._include):
            return False
        return not self._matches(entity_id, self._exclude)

    async def _request(self, method: str, path: str, json: Optional[Dict] = None,
                       timeout: aiohttp.ClientTimeout = REQUEST_TIMEOUT) -> Any:
        headers = {"Authorization": f"Bearer {self._token}"}
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.request(method, f"{self._url}{path}", json=json, headers=headers) as response:
                if response.status >= 400:
                    text = (await response.text())[:200]
                    raise RuntimeError(f"Home Assistant answered {response.status} for {method} {path}: {text}")
                return await response.json(content_type=None)

    async def _states(self) -> List[Dict]:
        states = await self._request("GET", "/api/states")
        return [x for x in states if x.get("entity_id", "").startswith("update.")]

    async def _state(self, entity_id: str) -> Optional[Dict]:
        try:
            return await self._request("GET", f"/api/states/{entity_id}")
        except RuntimeError as ex:
            LOGGER.warning(f"Cannot read {entity_id}: {ex}")
            return None

    def _to_item(self, state: Dict) -> UpdateItem:
        entity_id = state["entity_id"]
        attributes = state.get("attributes", {})
        features = attributes.get("supported_features") or 0
        return UpdateItem(
            source=self.name,
            key=entity_id,
            title=attributes.get("friendly_name") or attributes.get("title") or entity_id,
            installed=str(attributes.get("installed_version") or "?"),
            latest=str(attributes.get("latest_version")),
            release_url=attributes.get("release_url"),
            release_summary=attributes.get("release_summary"),
            can_install=bool(features & FEATURE_INSTALL),
            confirm=self._matches(entity_id, self._confirm),
            in_progress=bool(attributes.get("in_progress")),
        )

    async def check(self) -> List[UpdateItem]:
        items = []
        for state in await self._states():
            # "on": an update that is not skipped, "off": none or skipped, "unavailable"/"unknown": no information
            if state.get("state") != "on" or not state.get("attributes", {}).get("latest_version"):
                continue
            if self._is_wanted(state["entity_id"]):
                items.append(self._to_item(state))
        return items

    async def install(self, item: UpdateItem) -> InstallResult:
        deadline = time.monotonic() + self._install_timeout.total_seconds()
        # older versions of Home Assistant answer only when the installation is done
        timeout = aiohttp.ClientTimeout(total=self._install_timeout.total_seconds())
        await self._request("POST", "/api/services/update/install", json={"entity_id": item.key}, timeout=timeout)

        installed = item.installed
        not_in_progress = 0
        while True:
            state = await self._state(item.key)
            if state is not None:
                attributes = state.get("attributes", {})
                installed = str(attributes.get("installed_version"))
                if installed == item.latest:
                    return InstallResult(ok=True, message=f"Installed {installed}")
                reports_progress = (attributes.get("supported_features") or 0) & FEATURE_PROGRESS
                if reports_progress and not attributes.get("in_progress"):
                    not_in_progress += 1
                    if not_in_progress >= NOT_IN_PROGRESS_LIMIT:
                        return InstallResult(ok=False, message=f"Installation failed, {installed} is installed "
                                                               f"(see the log of Home Assistant)")
                else:
                    not_in_progress = 0
            if time.monotonic() >= deadline:
                minutes = round(self._install_timeout.total_seconds() / 60)
                return InstallResult(ok=False, message=f"{installed} is still installed after {minutes} minutes, "
                                                       f"the installation may go on")
            await asyncio.sleep(self._poll_interval)

    async def skip(self, item: UpdateItem) -> None:
        await self._request("POST", "/api/services/update/skip", json={"entity_id": item.key})
