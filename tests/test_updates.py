import asyncio
import itertools
from datetime import timedelta
from typing import List
from unittest.mock import Mock, AsyncMock, MagicMock, patch

from keel_telegram_bot.bot import KeelTelegramBot
from keel_telegram_bot.client.api_client import KeelApiClient
from keel_telegram_bot.const import BUTTON_DATA_UPDATE_INSTALL, BUTTON_DATA_UPDATE_SKIP, BUTTON_DATA_UPDATE_CONFIRM, \
    BUTTON_DATA_UPDATE_CANCEL, TELEGRAM_CALLBACK_DATA_LIMIT
from keel_telegram_bot.db import Store, UpdateMessage, UPDATE_STATE_INSTALLING, UPDATE_STATE_PENDING
from keel_telegram_bot.updates import UpdateItem, UpdateSource, InstallResult
from tests import TestBase

CHAT = 123
OTHER_CHAT = 456


def _config(chat_ids=(str(CHAT),), filters=()):
    config = MagicMock()
    config.TELEGRAM_BOT_TOKEN.value = "123456:ABC-DEF1234ghIkl-zyx57W2v1u123ew11"
    config.TELEGRAM_CHAT_IDS.value = list(chat_ids)
    config.TELEGRAM_ADMIN_USERNAMES.value = ["myadminuser"]
    config.TELEGRAM_FILTERS.value = list(filters)
    return config


def _item(key="update.wled", latest="0.15.1", **kwargs) -> UpdateItem:
    return UpdateItem(source="test", key=key, title=f"Title {key}", installed="0.15.0", latest=latest, **kwargs)


class FakeSource(UpdateSource):

    def __init__(self):
        super().__init__("test", "Test Source", timedelta(hours=1))
        self.items: List[UpdateItem] = []
        self.installed: List[UpdateItem] = []
        self.skipped: List[UpdateItem] = []
        self.result = InstallResult(ok=True, message="Installed 0.15.1")
        self.during_install = None

    async def check(self) -> List[UpdateItem]:
        return list(self.items)

    async def install(self, item: UpdateItem) -> InstallResult:
        self.installed.append(item)
        if self.during_install is not None:
            self.during_install()
        if isinstance(self.result, Exception):
            raise self.result
        return self.result

    async def skip(self, item: UpdateItem) -> None:
        self.skipped.append(item)


class UpdateNotifierTest(TestBase):

    def setUp(self):
        self._create(_config())

    def _create(self, config):
        self.store = Store()
        self.source = FakeSource()
        self.bot = KeelTelegramBot(config, Mock(spec=KeelApiClient), store=self.store,
                                   update_sources=[self.source])
        self.telegram = Mock()
        self.telegram.edit_message_reply_markup = AsyncMock()
        self.telegram.answer_callback_query = AsyncMock()
        self._bot_property = type(self.bot).bot
        type(self.bot).bot = property(lambda _: self.telegram)
        message_ids = itertools.count(100)
        self.sent = []

        async def send_message(bot, chat_id, text, parse_mode=None, reply_to=None, menu=None, **kwargs):
            message = Mock()
            message.message_id = next(message_ids)
            self.sent.append({"chat_id": chat_id, "text": text, "menu": menu, "reply_to": reply_to,
                              "message_id": message.message_id})
            return message

        self._patch = patch("keel_telegram_bot.bot.updates.send_message", new=send_message)
        self._patch.start()

    def tearDown(self):
        self._patch.stop()
        type(self.bot).bot = self._bot_property

    @staticmethod
    def _buttons(markup) -> dict:
        return {b.text: b.callback_data for row in markup.inline_keyboard for b in row}

    def _last_edit(self) -> dict:
        return self._buttons(self.telegram.edit_message_reply_markup.call_args.kwargs["reply_markup"])

    def _check(self):
        return asyncio.run(self.bot.updates.on_check_results(self.source, self.source.items))

    def _press(self, data: str, message_id: int, username="myadminuser", chat_id=CHAT):
        update = MagicMock()
        update.callback_query.data = data
        update.callback_query.id = "q1"
        update.callback_query.from_user.username = username
        update.effective_chat.id = chat_id
        update.effective_message.message_id = message_id
        context = MagicMock()
        context.bot = self.telegram

        async def run():
            await self.bot._inline_keyboard_click_callback(update, context)
            # the installation runs in the background
            await asyncio.gather(*self.bot._background_tasks)

        asyncio.run(run())
        return self.telegram.answer_callback_query.call_args.kwargs["text"]

    def test_announce_once(self):
        self.source.items = [_item()]
        self.assertEqual(1, len(self._check()))
        self.assertEqual([], self._check())

        self.assertEqual(1, len(self.sent))
        self.assertIn("Title update.wled", self.sent[0]["text"])
        self.assertIn("0.15.0 -&gt; 0.15.1", self.sent[0]["text"])
        self.assertEqual({"Install": BUTTON_DATA_UPDATE_INSTALL, "Skip": BUTTON_DATA_UPDATE_SKIP},
                         self._buttons(self.sent[0]["menu"]))
        message = self.store.find_update_message(CHAT, self.sent[0]["message_id"])
        self.assertEqual(("test", "update.wled", "0.15.1", UPDATE_STATE_PENDING),
                         (message.source, message.key, message.version, message.state))

    def test_release_notes_and_manual_install(self):
        self.source.items = [_item(release_url="https://example.com/a?b=1&c=2", release_summary="x" * 1000,
                                   can_install=False)]
        self._check()
        text = self.sent[0]["text"]
        self.assertIn('<a href="https://example.com/a?b=1&amp;c=2">Release notes</a>', text)
        self.assertIn("x" * 600 + "...", text)
        self.assertNotIn("x" * 601, text)
        self.assertIn("Install it by hand", text)
        self.assertEqual({"Skip": BUTTON_DATA_UPDATE_SKIP}, self._buttons(self.sent[0]["menu"]))

    def test_closed_when_no_longer_pending(self):
        self.source.items = [_item()]
        self._check()
        self.source.items = []
        self._check()

        self.assertEqual({"Up to date": "_"}, self._last_edit())
        self.assertEqual([], self.store.update_messages("test"))

        # the same version is announced again if it comes back
        self.source.items = [_item()]
        self.assertEqual(1, len(self._check()))

    def test_newer_version_replaces_the_message(self):
        self.source.items = [_item()]
        self._check()
        self.source.items = [_item(latest="0.15.2")]
        self.assertEqual(1, len(self._check()))

        self.assertEqual({"Replaced by 0.15.2": "_"}, self._last_edit())
        self.assertEqual(["0.15.2"], [x.version for x in self.store.update_messages("test")])

    def test_skip(self):
        self.source.items = [_item()]
        self._check()

        answer = self._press(BUTTON_DATA_UPDATE_SKIP, self.sent[0]["message_id"])

        self.assertEqual("Skipped Title update.wled 0.15.1", answer)
        self.assertEqual(["0.15.1"], [x.latest for x in self.source.skipped])
        self.assertEqual({"Skipped 0.15.1": "_"}, self._last_edit())
        self.assertEqual([], self.store.update_messages("test"))
        # not announced again, but a newer version is
        self.assertEqual([], self._check())
        self.source.items = [_item(latest="0.15.2")]
        self.assertEqual(1, len(self._check()))

    def test_install(self):
        self.source.items = [_item()]
        self._check()
        work = []
        self.source.during_install = lambda: work.extend(self.bot._work_in_progress())

        answer = self._press(BUTTON_DATA_UPDATE_INSTALL, self.sent[0]["message_id"])

        self.assertEqual("Installing Title update.wled 0.15.1", answer)
        self.assertEqual(["the Title update.wled 0.15.1 installation"], work)
        self.assertEqual([], self.bot._work_in_progress())
        self.assertEqual(1, len(self.source.installed))
        self.assertEqual({"Installed 0.15.1": "_"}, self._last_edit())
        self.assertEqual([], self.store.update_messages("test"))
        report = self.sent[-1]
        self.assertEqual((CHAT, self.sent[0]["message_id"]), (report["chat_id"], report["reply_to"]))
        self.assertEqual("Title update.wled: Installed 0.15.1", report["text"])
        # still reported as pending right after the installation: not announced again
        self.assertEqual([], self._check())

    def test_install_with_confirmation(self):
        self.source.items = [_item(confirm=True)]
        self._check()
        message_id = self.sent[0]["message_id"]

        self.assertEqual("Please confirm the installation", self._press(BUTTON_DATA_UPDATE_INSTALL, message_id))
        self.assertEqual([], self.source.installed)
        self.assertEqual({"Yes, install 0.15.1": BUTTON_DATA_UPDATE_CONFIRM, "Cancel": BUTTON_DATA_UPDATE_CANCEL},
                         self._last_edit())

        self.assertEqual("Cancelled", self._press(BUTTON_DATA_UPDATE_CANCEL, message_id))
        self.assertEqual({"Install": BUTTON_DATA_UPDATE_INSTALL, "Skip": BUTTON_DATA_UPDATE_SKIP}, self._last_edit())

        self._press(BUTTON_DATA_UPDATE_INSTALL, message_id)
        self._press(BUTTON_DATA_UPDATE_CONFIRM, message_id)
        self.assertEqual(1, len(self.source.installed))
        self.assertEqual({"Installed 0.15.1": "_"}, self._last_edit())

    def test_failed_install_restores_the_buttons(self):
        self.source.items = [_item()]
        self._check()
        self.source.result = RuntimeError("device offline")

        self._press(BUTTON_DATA_UPDATE_INSTALL, self.sent[0]["message_id"])

        self.assertEqual({"Install": BUTTON_DATA_UPDATE_INSTALL, "Skip": BUTTON_DATA_UPDATE_SKIP}, self._last_edit())
        self.assertEqual([UPDATE_STATE_PENDING], [x.state for x in self.store.update_messages("test")])
        self.assertEqual("Title update.wled: Installation failed: device offline", self.sent[-1]["text"])

    def test_not_allowed(self):
        self.source.items = [_item()]
        self._check()
        answer = self._press(BUTTON_DATA_UPDATE_INSTALL, self.sent[0]["message_id"], username="someone")
        self.assertEqual("You are not allowed to do this", answer)
        self.assertEqual([], self.source.installed)

    def test_unknown_message(self):
        self.assertEqual("This update is not pending anymore", self._press(BUTTON_DATA_UPDATE_INSTALL, 999))

    def test_pressed_after_it_was_installed_elsewhere(self):
        self.source.items = [_item()]
        self._check()
        self.source.items = []
        answer = self._press(BUTTON_DATA_UPDATE_INSTALL, self.sent[0]["message_id"])
        self.assertEqual("Title update.wled is up to date", answer)
        self.assertEqual({"Up to date": "_"}, self._last_edit())
        self.assertEqual([], self.source.installed)

    def test_running_elsewhere(self):
        self.source.items = [_item()]
        self._check()
        self.source.items = [_item(in_progress=True)]
        answer = self._press(BUTTON_DATA_UPDATE_INSTALL, self.sent[0]["message_id"])
        self.assertEqual("An installation is running already", answer)
        self.assertEqual([], self.source.installed)

    def test_installation_interrupted_by_a_restart(self):
        self.source.items = [_item()]
        self.store.add_update_message(UpdateMessage(CHAT, 7, "test", "update.wled", "0.15.1", "Title",
                                                    UPDATE_STATE_INSTALLING))
        self.store.mark_update_announced("test", "update.wled", "0.15.1", CHAT)

        self.assertEqual([], self._check())

        self.assertEqual([UPDATE_STATE_PENDING], [x.state for x in self.store.update_messages("test")])
        self.assertEqual({"Install": BUTTON_DATA_UPDATE_INSTALL, "Skip": BUTTON_DATA_UPDATE_SKIP}, self._last_edit())

    def test_filters(self):
        self.tearDown()
        self._create(_config(chat_ids=(str(CHAT), str(OTHER_CHAT)),
                             filters=[{"chat_id": str(OTHER_CHAT), "identifier": "^other/"}]))
        self.source.items = [_item()]
        self._check()
        self.assertEqual([str(CHAT)], [x["chat_id"] for x in self.sent])

    def test_skip_closes_the_messages_in_all_chats(self):
        self.tearDown()
        self._create(_config(chat_ids=(str(CHAT), str(OTHER_CHAT))))
        self.source.items = [_item()]
        self._check()
        self.assertEqual(2, len(self.sent))

        self._press(BUTTON_DATA_UPDATE_SKIP, self.sent[0]["message_id"])

        edited = {x.kwargs["chat_id"] for x in self.telegram.edit_message_reply_markup.call_args_list}
        self.assertEqual({CHAT, OTHER_CHAT}, edited)
        self.assertEqual([], self.store.update_messages("test"))

    def test_callback_data_fits(self):
        for data in (BUTTON_DATA_UPDATE_INSTALL, BUTTON_DATA_UPDATE_SKIP, BUTTON_DATA_UPDATE_CONFIRM,
                     BUTTON_DATA_UPDATE_CANCEL):
            self.assertLessEqual(len(data.encode()), TELEGRAM_CALLBACK_DATA_LIMIT)

    def test_source_name(self):
        with self.assertRaises(ValueError):
            UpdateSource.__init__(FakeSource(), "Bad Name", "x", timedelta(hours=1))
