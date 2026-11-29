import html
import logging
from typing import Dict, List, Optional, Tuple

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Message, Update
from telegram.ext import ContextTypes

from keel_telegram_bot.const import BUTTON_DATA_NOTHING, BUTTON_DATA_UPDATE_INSTALL, BUTTON_DATA_UPDATE_SKIP, \
    BUTTON_DATA_UPDATE_CONFIRM, BUTTON_DATA_UPDATE_CANCEL
from keel_telegram_bot.db import UpdateMessage, UPDATE_STATE_PENDING, UPDATE_STATE_INSTALLING
from keel_telegram_bot.stats import UPDATE_SOURCE_NOTIFICATION_COUNTER, UPDATE_SOURCE_ACTION_COUNTER
from keel_telegram_bot.updates import UpdateItem, UpdateSource, InstallResult
from keel_telegram_bot.util import send_message

LOGGER = logging.getLogger(__name__)

# release notes longer than this are cut, the link has the rest
RELEASE_SUMMARY_LIMIT = 600


def update_item_to_str(source: UpdateSource, item: UpdateItem) -> str:
    """
    Formats an update notification (HTML)
    """
    lines = [
        f"<b>{html.escape(f'Update: {item.title}')}</b>",
        html.escape(f"Source: {source.display_name}"),
        html.escape(f"Version: {item.installed} -> {item.latest}"),
    ]
    if item.in_progress:
        lines.append("An installation is running.")
    if not item.can_install:
        lines.append("Install it by hand, it cannot be installed from here.")
    if item.release_summary:
        summary = item.release_summary.strip()
        if len(summary) > RELEASE_SUMMARY_LIMIT:
            summary = summary[:RELEASE_SUMMARY_LIMIT].rstrip() + "..."
        lines.extend(["", html.escape(summary)])
    if item.release_url:
        lines.extend(["", f'<a href="{html.escape(item.release_url, quote=True)}">Release notes</a>'])
    return "\n".join(lines)


def _keyboard(items: Dict[str, str]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup.from_column(
        [InlineKeyboardButton(text, callback_data=data) for text, data in items.items()])


def update_item_menu(item: UpdateItem) -> InlineKeyboardMarkup:
    items = {}
    if item.can_install:
        items["Install"] = BUTTON_DATA_UPDATE_INSTALL
    items["Skip"] = BUTTON_DATA_UPDATE_SKIP
    return _keyboard(items)


def confirm_menu(item: UpdateItem) -> InlineKeyboardMarkup:
    return _keyboard({
        f"Yes, install {item.latest}": BUTTON_DATA_UPDATE_CONFIRM,
        "Cancel": BUTTON_DATA_UPDATE_CANCEL,
    })


def closed_menu(text: str) -> InlineKeyboardMarkup:
    return _keyboard({text: BUTTON_DATA_NOTHING})


class UpdateNotifier:
    """
    Announces the pending updates of the update sources in Telegram and handles the buttons of these messages.

    One message per update and chat. The message is closed (its buttons replaced by a label) once the update is not
    pending anymore, a newer version replaces it, or it was skipped or installed.
    """

    def __init__(self, owner, sources: List[UpdateSource]):
        """
        :param owner: the KeelTelegramBot, for the Telegram bot, the config, the store and the permission checks
        :param sources: the enabled update sources
        """
        self._owner = owner
        self._sources: Dict[str, UpdateSource] = {}
        for source in sources:
            if source.name in self._sources:
                raise ValueError(f"Duplicate update source name: '{source.name}'")
            self._sources[source.name] = source
        # the installations that run in this process: (source, key) -> "the <title> <version> installation"
        self._installing: Dict[Tuple[str, str], str] = {}

    @property
    def sources(self) -> List[UpdateSource]:
        return list(self._sources.values())

    @property
    def _store(self):
        return self._owner._store

    @property
    def _bot(self):
        return self._owner.bot

    def running_installations(self) -> List[str]:
        """
        :return: the installations a restart of the bot would interrupt, f.ex. ["the WLED 0.15.1 installation"]
        """
        return list(self._installing.values())

    async def on_check_results(self, source: UpdateSource, items: List[UpdateItem]) -> List[UpdateItem]:
        """
        Processes the result of a check of a source: closes the messages of updates that are not pending anymore
        and announces the new ones.
        :return: the updates that were announced now
        """
        pending = {x.key: x for x in items}

        for message in self._store.update_messages(source.name):
            if (message.source, message.key) in self._installing:
                continue
            item = pending.get(message.key)
            if item is None:
                await self._close(message, "Up to date")
            elif item.latest != message.version:
                await self._close(message, f"Replaced by {item.latest}")
            elif message.state == UPDATE_STATE_INSTALLING:
                # the bot was restarted during the installation, and the update is still pending
                self._store.set_update_message_state(message, UPDATE_STATE_PENDING)
                await self._set_menu(message, update_item_menu(item))

        self._store.forget_announced_updates_except(source.name, [(x.key, x.latest) for x in items])

        announced = []
        for item in items:
            if self._store.is_update_skipped(source.name, item.key, item.latest):
                continue
            if await self._announce(source, item):
                announced.append(item)
        return announced

    async def _announce(self, source: UpdateSource, item: UpdateItem) -> bool:
        text = update_item_to_str(source, item)
        sent = False
        for chat_id in self._owner._config.TELEGRAM_CHAT_IDS.value:
            if self._owner._is_filtered_for(chat_id, item.identifier):
                continue
            if self._store.is_update_announced(source.name, item.key, item.latest, int(chat_id)):
                continue
            try:
                result = await send_message(self._bot, chat_id, text, parse_mode="HTML", menu=update_item_menu(item))
            except Exception as ex:
                LOGGER.exception(ex)
                continue
            message: Message = result[-1] if isinstance(result, list) else result
            self._store.add_update_message(UpdateMessage(
                chat_id=int(chat_id), message_id=message.message_id, source=source.name, key=item.key,
                version=item.latest, title=item.title))
            self._store.mark_update_announced(source.name, item.key, item.latest, int(chat_id))
            UPDATE_SOURCE_NOTIFICATION_COUNTER.labels(source=source.name).inc()
            sent = True
        return sent

    async def on_button(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """
        Handles the buttons of update notifications (BUTTON_DATA_UPDATE_*)
        """
        bot = context.bot
        query = update.callback_query
        data = query.data
        chat_id = update.effective_chat.id
        message_id = update.effective_message.message_id

        async def answer(text: str):
            await bot.answer_callback_query(query.id, text=text[:200])

        if not self._owner._is_button_press_allowed(update):
            await answer("You are not allowed to do this")
            return

        message = self._store.find_update_message(chat_id, message_id)
        if message is None:
            await answer("This update is not pending anymore")
            return
        if self._owner._is_filtered_for(chat_id, f"{message.source}/{message.key}"):
            await answer("You are not allowed to do this")
            return
        source = self._sources.get(message.source)
        if source is None:
            await answer(f"The update source '{message.source}' is disabled")
            return
        if message.state == UPDATE_STATE_INSTALLING or (message.source, message.key) in self._installing:
            await answer("The installation is running")
            return

        try:
            item = await self._current_item(source, message)
        except Exception as ex:
            LOGGER.exception(ex)
            await answer(f"Cannot check {source.display_name}: {ex}")
            return
        if item is None:
            await self._close_all(message, "Up to date")
            await answer(f"{message.title} is up to date")
            return
        if item.latest != message.version:
            await self._close(message, f"Replaced by {item.latest}")
            await answer(f"{item.latest} is available now, a new message follows")
            await self._announce(source, item)
            return

        username = query.from_user.username
        try:
            if data == BUTTON_DATA_UPDATE_SKIP:
                await source.skip(item)
                self._store.skip_update(source.name, item.key, item.latest)
                LOGGER.info(f"Skipped {item.identifier} {item.latest} (requested by {username})")
                UPDATE_SOURCE_ACTION_COUNTER.labels(action="skip", source=source.name).inc()
                await self._close_all(message, f"Skipped {item.latest}")
                await answer(f"Skipped {item.title} {item.latest}")
            elif data == BUTTON_DATA_UPDATE_CANCEL:
                await self._set_menu(message, update_item_menu(item))
                await answer("Cancelled")
            elif data in (BUTTON_DATA_UPDATE_INSTALL, BUTTON_DATA_UPDATE_CONFIRM):
                if not item.can_install:
                    await answer("This update has to be installed by hand")
                elif item.in_progress:
                    await answer("An installation is running already")
                elif item.confirm and data == BUTTON_DATA_UPDATE_INSTALL:
                    await self._set_menu(message, confirm_menu(item))
                    await answer("Please confirm the installation")
                else:
                    await self._start_install(source, item, message, username)
                    await answer(f"Installing {item.title} {item.latest}")
            else:
                await answer("Unknown button")
        except Exception as ex:
            LOGGER.exception(ex)
            await answer(f"Error: {ex}")

    @staticmethod
    async def _current_item(source: UpdateSource, message: UpdateMessage) -> Optional[UpdateItem]:
        for item in await source.check():
            if item.key == message.key:
                return item
        return None

    def _messages_of(self, message: UpdateMessage) -> List[UpdateMessage]:
        """
        The messages of the same update in all chats
        """
        return [x for x in self._store.update_messages(message.source)
                if x.key == message.key and x.version == message.version]

    async def _start_install(self, source: UpdateSource, item: UpdateItem, message: UpdateMessage, username: str):
        LOGGER.info(f"Installing {item.identifier} {item.latest} (requested by {username})")
        UPDATE_SOURCE_ACTION_COUNTER.labels(action="install", source=source.name).inc()
        self._installing[(source.name, item.key)] = f"the {item.title} {item.latest} installation"
        for x in self._messages_of(message):
            self._store.set_update_message_state(x, UPDATE_STATE_INSTALLING)
            await self._set_menu(x, closed_menu(f"Installing {item.latest}..."))
        self._owner._run_in_background(self._install(source, item, message))

    async def _install(self, source: UpdateSource, item: UpdateItem, message: UpdateMessage):
        try:
            try:
                result = await source.install(item)
            except Exception as ex:
                LOGGER.exception(ex)
                result = InstallResult(ok=False, message=f"Installation failed: {ex}")
        finally:
            self._installing.pop((source.name, item.key), None)

        if result.ok:
            LOGGER.info(f"Installed {item.identifier} {item.latest}: {result.message}")
            await self._close_all(message, f"Installed {item.latest}")
        else:
            LOGGER.warning(f"Installing {item.identifier} {item.latest} failed: {result.message}")
            UPDATE_SOURCE_ACTION_COUNTER.labels(action="install_failed", source=source.name).inc()
            for x in self._messages_of(message):
                self._store.set_update_message_state(x, UPDATE_STATE_PENDING)
                await self._set_menu(x, update_item_menu(item))

        text = f"{item.title}: {result.message}"
        try:
            await send_message(self._bot, message.chat_id, text, reply_to=message.message_id)
        except Exception as ex:
            LOGGER.warning(f"Cannot report the installation of {item.identifier}: {ex}")
        # approvals of Keel's own workload may wait for this installation
        await self._owner._on_work_finished()

    async def _close_all(self, message: UpdateMessage, label: str):
        for x in self._messages_of(message):
            await self._close(x, label)

    async def _close(self, message: UpdateMessage, label: str):
        self._store.remove_update_message(message)
        await self._set_menu(message, closed_menu(label))

    async def _set_menu(self, message: UpdateMessage, menu: InlineKeyboardMarkup):
        try:
            await self._bot.edit_message_reply_markup(
                chat_id=message.chat_id, message_id=message.message_id, reply_markup=menu)
        except Exception as ex:
            LOGGER.warning(f"Cannot update the message of {message.source}/{message.key}: {ex}")
