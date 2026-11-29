"""
Update sources: things other than Keel and HelmCharts that have updates the bot announces in Telegram and installs
on a button press, f.ex. the update entities of Home Assistant or the firmware of a device.

A source implements UpdateSource. The bot checks every source in its own interval (UpdateSourceMonitor), sends one
message per pending update with "Install" and "Skip" buttons, and closes the message once the update is not pending
anymore.
"""
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import timedelta
from typing import List, Optional

# names of sources end up in the database and in log lines
SOURCE_NAME_PATTERN = re.compile(r"^[a-z0-9_]{1,32}$")


@dataclass(frozen=True)
class UpdateItem:
    """
    A pending update of one thing of a source
    """
    # name of the source (UpdateSource.name)
    source: str
    # stable id of the thing within its source, f.ex. the entity id "update.wled_firmware"
    key: str
    # shown in the message, f.ex. "WLED Kitchen Firmware"
    title: str
    installed: str
    latest: str
    release_url: Optional[str] = None
    # a few lines about the release, plain text
    release_summary: Optional[str] = None
    # False: the update is only announced, it has to be installed by hand
    can_install: bool = True
    # True: "Install" asks for a confirmation first (firmware uploads and other things that are hard to undo)
    confirm: bool = False
    # an installation is running now (started from here or elsewhere)
    in_progress: bool = False

    @property
    def identifier(self) -> str:
        """
        The identifier the chat filters (telegram.filters) match against: "<source>/<key>"
        """
        return f"{self.source}/{self.key}"


@dataclass(frozen=True)
class InstallResult:
    ok: bool
    # shown in the chat, f.ex. "Installed 0.15.1" or the error
    message: str


class UpdateSource(ABC):
    """
    A source of updates. check() and install() run on the event loop of the bot: blocking calls belong in
    asyncio.to_thread().
    """

    def __init__(self, name: str, display_name: str, interval: timedelta):
        """
        :param name: unique name, [a-z0-9_], at most 32 characters
        :param display_name: shown in the messages, f.ex. "Home Assistant"
        :param interval: time between two checks
        """
        if not SOURCE_NAME_PATTERN.match(name):
            raise ValueError(f"Invalid update source name: '{name}'")
        self.name = name
        self.display_name = display_name
        self.interval = interval

    @abstractmethod
    async def check(self) -> List[UpdateItem]:
        """
        Returns all updates that are pending now. A thing without an update is not in the list.

        Raise an exception when the check fails (device offline, API error): an empty list means "nothing pending"
        and closes the open messages of this source.
        """
        raise NotImplementedError()

    @abstractmethod
    async def install(self, item: UpdateItem) -> InstallResult:
        """
        Installs the given update and returns when it is done (or failed). May take minutes.
        Exceptions count as a failed installation.
        """
        raise NotImplementedError()

    async def skip(self, item: UpdateItem) -> None:
        """
        Called when the update is skipped in Telegram, f.ex. to skip it in the source too.
        The bot remembers skipped versions itself, so this is optional.
        """
        return None
