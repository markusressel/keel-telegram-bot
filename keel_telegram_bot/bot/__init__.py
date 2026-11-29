import asyncio
import dataclasses
import html
import logging
import re
from typing import Dict, List, Optional, Tuple

from container_app_conf.formatter.toml import TomlFormatter
from requests import HTTPError, Timeout
from telegram import Update, InlineKeyboardMarkup, InlineKeyboardButton, ReplyKeyboardRemove
from telegram.error import BadRequest, Forbidden, RetryAfter, TelegramError
from telegram.ext import CommandHandler, filters, MessageHandler, CallbackQueryHandler, \
    ApplicationBuilder, ContextTypes
from telegram_click.argument import Argument, Flag, Selection
from telegram_click.decorator import command
from telegram_click.error_handler import DefaultErrorHandler

from keel_telegram_bot import util
from keel_telegram_bot.db import ApprovalMessage, Store, DeferredApproval, DEFERRAL_SOURCE_BUTTON, \
    DEFERRAL_SOURCE_COMMAND
from keel_telegram_bot.bot.permissions import CONFIG_ADMINS, CONFIGURED_CHAT_ID
from keel_telegram_bot.bot.reply_keyboard_handler import ReplyKeyboardHandler
from keel_telegram_bot.bot.updates import UpdateNotifier
from keel_telegram_bot.client.api_client import KeelApiClient
from keel_telegram_bot.client.approval import Approval
from keel_telegram_bot.client.poll_result import PollBusyError, PollNotWatchedError, PollResult, \
    PollUnsupportedError
from keel_telegram_bot.client.resource import Resource
from keel_telegram_bot.client.self_pod import SelfPodClient
from keel_telegram_bot.client.tracked_image import TrackedImage
from keel_telegram_bot.client.types import SemverPolicy, Policy, PollSchedule, SemverPolicyType, Trigger
from keel_telegram_bot.config import Config
from keel_telegram_bot.helm.chart import HelmChart, SkipReason
from keel_telegram_bot.helm.checker import HelmChartUpdateChecker, HelmChartCheckResult
from keel_telegram_bot.helm.client import HelmChartClient, InstallJobStatus
from keel_telegram_bot.helm.index import ChartVersion, HelmChartUpdate
from keel_telegram_bot.helm.state import HelmChartState
from keel_telegram_bot.helm.version import SemVer, get_update_level
from keel_telegram_bot.stats import *
from keel_telegram_bot.updates import UpdateSource
from keel_telegram_bot.util import send_message, approval_to_str, approval_signature, resource_to_str, approval_button_data, parse_approval_button_data, \
    tracked_image_to_str, helm_chart_update_to_str, helm_chart_check_result_to_str, \
    helm_chart_auto_upgrade_to_str, resource_identifier, poll_button_data, poll_results_to_str, image_repository, \
    approval_new_digest, approval_repository

LOGGER = logging.getLogger(__name__)

# Telegram answers with these when a message can never be edited again (too old, deleted, not ours)
PERMANENT_EDIT_ERRORS = ("message to edit not found", "message can't be edited", "message_id_invalid",
                         "chat not found")
# edits that failed in a row for another reason, before the message is forgotten
MAX_EDIT_FAILURES = 5
# label of the button that polls the registry for the resource of a message
BUTTON_TEXT_POLL = "Check now"
# label of the button that approves an update of Keel's own workload without waiting for the work in progress
BUTTON_TEXT_APPROVE_ANYWAY = "Approve now anyway"
# label of an approval of Keel's own workload whose image is running already
BUTTON_TEXT_ALREADY_RUNNING = "Already running, closed"
# voter name of the approvals the bot closes by itself
BOT_VOTER = "keel-telegram-bot"


class CustomErrorHandler(DefaultErrorHandler):

    def __init__(self):
        super().__init__(silent_denial=True, print_error=True)


class KeelTelegramBot:
    """
    The main entry class of the keel telegram bot
    """

    def __init__(self, config: Config, api_client: KeelApiClient,
                 helm_chart_client: Optional[HelmChartClient] = None,
                 helm_chart_checker: Optional[HelmChartUpdateChecker] = None,
                 helm_chart_state: Optional[HelmChartState] = None,
                 store: Optional[Store] = None,
                 self_pod: Optional[SelfPodClient] = None,
                 update_sources: Optional[List[UpdateSource]] = None):
        """
        Creates an instance.
        :param config: configuration object
        :param helm_chart_client: HelmChart client, None if helm chart updates are disabled
        :param helm_chart_checker: HelmChart update checker, None if helm chart updates are disabled
        :param helm_chart_state: announced/ignored helm chart versions, None if helm chart updates are disabled
        :param store: persistent state (approval messages, announced approvals, running helm chart upgrades),
        None to remember it only until the next restart
        :param self_pod: reads the pod of the bot (and Keel), to tell which image Keel runs. None if unknown
        :param update_sources: other things with updates to announce and install (keel_telegram_bot.updates)
        """
        self._config = config
        self._api_client = api_client
        self._helm_chart_client = helm_chart_client
        self._helm_chart_checker = helm_chart_checker
        self._helm_chart_state = helm_chart_state
        self._store = store or Store()
        self._self_pod = self_pod
        self._background_tasks = set()
        # polls that are running now, see _poll_and_report()
        self._running_polls = 0
        # whether the approvals of Keel's own workload were checked for stale offers since the start
        self._stale_check_done = False

        self._updates = UpdateNotifier(self, update_sources or [])

        self._response_handler = ReplyKeyboardHandler()

        self._app = ApplicationBuilder().token(self._config.TELEGRAM_BOT_TOKEN.value).build()

        handler_groups = {
            0: [CallbackQueryHandler(callback=self._inline_keyboard_click_callback)],
            1: [
                CommandHandler(COMMAND_START,
                               filters=(~ filters.REPLY) & (~ filters.FORWARDED),
                               callback=self._start_callback),
                CommandHandler(COMMAND_LIST_RESOURCES,
                               filters=(~ filters.REPLY) & (~ filters.FORWARDED),
                               callback=self._list_resources_callback),
                CommandHandler(COMMAND_LIST_TRACKED,
                               filters=(~ filters.REPLY) & (~ filters.FORWARDED),
                               callback=self._list_tracked_callback),
                CommandHandler(COMMAND_LIST_APPROVALS,
                               filters=(~ filters.REPLY) & (~ filters.FORWARDED),
                               callback=self._list_approvals_callback),
                CommandHandler(COMMAND_UPDATE,
                               filters=(~ filters.REPLY) & (~ filters.FORWARDED),
                               callback=self._update_callback),
                CommandHandler(COMMAND_POLL,
                               filters=(~ filters.REPLY) & (~ filters.FORWARDED),
                               callback=self._poll_callback),
                CommandHandler(COMMAND_APPROVE,
                               filters=(~ filters.REPLY) & (~ filters.FORWARDED),
                               callback=self._approve_callback),
                CommandHandler(COMMAND_REJECT,
                               filters=(~ filters.REPLY) & (~ filters.FORWARDED),
                               callback=self._reject_callback),
                CommandHandler(COMMAND_DELETE,
                               filters=(~ filters.REPLY) & (~ filters.FORWARDED),
                               callback=self._delete_callback),
                CommandHandler(COMMAND_STATS,
                               filters=(~ filters.REPLY) & (~ filters.FORWARDED),
                               callback=self._stats_callback),
                CommandHandler(COMMAND_LIST_HELM_CHARTS,
                               filters=(~ filters.REPLY) & (~ filters.FORWARDED),
                               callback=self._list_helm_charts_callback),
                CommandHandler(COMMAND_CHECK_HELM_CHARTS,
                               filters=(~ filters.REPLY) & (~ filters.FORWARDED),
                               callback=self._check_helm_charts_callback),
                CommandHandler(COMMAND_CHATID,
                               filters=(~ filters.REPLY) & (~ filters.FORWARDED),
                               callback=self._chatid_callback),

                CommandHandler(COMMAND_HELP,
                               filters=(~ filters.REPLY) & (~ filters.FORWARDED),
                               callback=self._help_callback),
                CommandHandler(COMMAND_CONFIG,
                               filters=(~ filters.REPLY) & (~ filters.FORWARDED),
                               callback=self._config_callback),
                CommandHandler(COMMAND_VERSION,
                               filters=(~ filters.REPLY) & (~ filters.FORWARDED),
                               callback=self._version_callback),
                CommandHandler(CANCEL_KEYBOARD_COMMAND[1:],
                               filters=(~ filters.REPLY) & (~ filters.FORWARDED),
                               callback=self._response_handler.cancel_keyboard_callback),
                # unknown command handler
                MessageHandler(
                    filters=filters.COMMAND & (~ filters.FORWARDED),
                    callback=self._unknown_command_callback),
                MessageHandler(
                    filters=(~ filters.FORWARDED),
                    callback=self._any_message_callback),
            ]
        }

        for group, handlers in handler_groups.items():
            for handler in handlers:
                self._app.add_handler(handler, group=group)

    @property
    def bot(self):
        return self._app.bot

    @property
    def updates(self) -> UpdateNotifier:
        return self._updates

    async def start(self):
        """
        Starts up the bot.
        """
        await self._app.initialize()
        LOGGER.debug(f"Using bot id '{self._app.bot.id}' ({self._app.bot.name})")
        await self._app.start()
        await self._app.updater.start_polling()
        await self._resume_helm_chart_upgrades()
        try:
            # approvals that were deferred until a poll finished, which the restart ended. Keel may not answer
            # yet right after the start of the pod, the monitor tries again on every run.
            await self.process_deferred_approvals()
        except Exception as ex:
            LOGGER.warning(f"Cannot process deferred approvals, trying again later: {ex}")

    def stop(self):
        """
        Shuts down the bot.
        """
        loop = asyncio.get_event_loop()
        loop.run_until_complete(self._app.shutdown())

    @COMMAND_TIME_START.time()
    async def _start_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """
        Welcomes a new user with a greeting message
        :param update: the chat update object
        :param context: telegram context
        """
        bot = context.bot
        chat_id = update.effective_chat.id
        user_first_name = update.effective_user.first_name

        if not CONFIG_ADMINS.evaluate(update, context):
            await send_message(bot, chat_id, "Sorry, you do not have permissions to use this bot.")
            return

        await send_message(bot, chat_id,
                           f"Welcome {user_first_name},\nthis is your keel-telegram-bot instance, ready to go!")

    @COMMAND_TIME_LIST_RESOURCES.time()
    @command(name=COMMAND_LIST_RESOURCES,
             description="List all resources.",
             arguments=[
                 Argument(name=["glob", "f"], description="Filter entries using the given text",
                          example="	deployment/myimage", optional=True),
                 Argument(name=["limit", "l"], description="Limit the number of entries", type=int,
                          example="10", optional=True, default=10),
                 Flag(name=["tracked", "t"], description="Only list tracked resources"),
             ],
             error_handler=CustomErrorHandler(),
             permissions=CONFIGURED_CHAT_ID & CONFIG_ADMINS)
    async def _list_resources_callback(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE,
        glob: Optional[str],
        limit: int,
        tracked: bool,
    ) -> None:
        """
        Lists all available resources
        :param update: the chat update object
        :param context: telegram context
        :param glob: (optional) filter glob
        """
        bot = context.bot
        message = update.effective_message
        chat_id = update.effective_chat.id

        def filter_resources_by(resources: List[Resource], glob: Optional[str], tracked: bool) -> List[Resource]:
            result = resources
            if glob is not None:
                result = list(filter(
                    lambda x: re.search(glob, x.name) or re.search(glob, x.namespace) or re.search(glob,
                                                                                                   x.policy.value) or any(
                        list(map(lambda y: re.search(glob, y), x.images))), resources))

            if tracked:
                result = list(filter(lambda x: x.policy != SemverPolicy(SemverPolicyType.NNone), result))

            # apply limit
            result = result[:limit]

            return result

        items = self._api_client.get_resources()
        filtered_items = filter_resources_by(items, glob, tracked)

        formatted_message = "\n\n".join(
            list(map(lambda x: resource_to_str(x), filtered_items))
        )

        await send_message(bot, chat_id, formatted_message, reply_to=message.message_id)

    @COMMAND_TIME_LIST_TRACKED.time()
    @command(name=COMMAND_LIST_TRACKED,
             description="List tracked images.",
             arguments=[
                 Argument(name=["glob", "f"], description="Filter entries using the given text",
                          example="	deployment/myimage", optional=True),
                 Argument(name=["limit", "l"], description="Limit the number of entries", type=int,
                          example="10", optional=True, default=10),
             ],
             error_handler=CustomErrorHandler(),
             permissions=CONFIGURED_CHAT_ID & CONFIG_ADMINS)
    async def _list_tracked_callback(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE,
        glob: Optional[str],
        limit: int,
    ) -> None:
        """
        List tracked images
        :param update: the chat update object
        :param context: telegram context
        :param glob: (optional) filter glob
        """
        bot = context.bot
        message = update.effective_message
        chat_id = update.effective_chat.id

        def filter_tracked_images_by(images: List[TrackedImage], glob: Optional[str]) -> List[TrackedImage]:
            result = images
            if glob is not None:
                result = list(filter(
                    lambda x: re.search(glob, x.image) or
                              re.search(glob, x.namespace) or
                              re.search(glob, x.policy.value)
                ))

                # apply limit
                result = result[:limit]

            return result

        items = self._api_client.get_tracked_images()
        filtered_items = filter_tracked_images_by(items, glob)

        formatted_message = "\n\n".join(
            list(map(lambda x: tracked_image_to_str(x), filtered_items))
        )

        await send_message(bot, chat_id, formatted_message, reply_to=message.message_id)

    @COMMAND_TIME_LIST_APPROVALS.time()
    @command(name=COMMAND_LIST_APPROVALS,
             description="List pending approvals",
             arguments=[
                 Argument(name=["limit", "l"], description="Limit the number of entries per category", type=int,
                          example="3", optional=True, default=3),
                 Flag(name=["archived", "h"], description="Include archived items"),
                 Flag(name=["approved", "a"], description="Include approved items"),
                 Flag(name=["rejected", "r"], description="Include rejected items"),
             ],
             error_handler=CustomErrorHandler(),
             permissions=CONFIGURED_CHAT_ID & CONFIG_ADMINS)
    async def _list_approvals_callback(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE,
        limit: int,
        archived: bool, approved: bool, rejected: bool) -> None:
        """
        List pending approvals
        """
        bot = context.bot
        message = update.effective_message
        chat_id = update.effective_chat.id

        items = self._api_client.get_approvals()
        items = list(filter(lambda x: not self._is_filtered_for(chat_id, x.identifier), items))

        rejected_items = list(filter(lambda x: x.rejected, items))
        archived_items = list(filter(lambda x: x.archived, items))
        pending_items = list(filter(
            lambda x: x not in archived_items and x not in rejected_items
                      and x.votesReceived < x.votesRequired, items))
        approved_items = list(
            filter(lambda x: x not in rejected_items and x not in archived_items and x not in pending_items, items))

        rejected_items_limited = rejected_items[:limit]
        archived_items_limited = archived_items[:limit]
        pending_items_limited = pending_items[:limit]
        approved_items_limited = approved_items[:limit]

        lines = []
        if archived:
            lines.append("\n".join([
                f"<b>=== Archived ({len(archived_items_limited)}/{len(archived_items)}) ===</b>",
                "",
                "\n\n".join(list(map(lambda x: "> " + approval_to_str(x, detailed=True), archived_items)))
            ]).strip())

        if approved:
            lines.append("\n".join([
                f"<b>=== Approved ({len(approved_items_limited)}/{len(approved_items)}) ===</b>",
                "",
                "\n\n".join(list(map(lambda x: "> " + approval_to_str(x, detailed=True), approved_items))),
            ]).strip())

        if rejected:
            lines.append("\n".join([
                f"<b>=== Rejected ({len(rejected_items_limited)}{len(rejected_items)}) ===</b>",
                "",
                "\n\n".join(list(map(lambda x: "> " + approval_to_str(x, detailed=True), rejected_items))),
            ]).strip())

        lines.append("\n".join([
            f"<b>=== Pending ({len(pending_items_limited)}/{len(pending_items)}) ===</b>",
            "",
            "\n\n".join(list(map(lambda x: "> " + approval_to_str(x, detailed=True), pending_items))),
        ]))

        text = "\n\n".join(lines).strip()
        await send_message(bot, chat_id, text, reply_to=message.message_id, parse_mode="HTML")

    @COMMAND_TIME_UPDATE.time()
    @command(name=COMMAND_UPDATE,
             description="Update the properties of a resource",
             arguments=[
                 Argument(name=["identifier", "i"], description="Resource identifier",
                          example="daemonset/docker-proxy/docker-proxy"),
                 Argument(name=["count", "c"], description="Approval count", example="2", type=int, optional=True),
                 Argument(name=["policy", "p"], description="Policy", example="all", type=Policy,
                          converter=lambda x: Policy.from_value(x), optional=True),
                 Argument(name=["schedule", "s"], description="Schedule to use for polling image versions",
                          example="24h", type=PollSchedule,
                          converter=lambda x: PollSchedule.from_value(x), optional=True),
                 Selection(name=["trigger", "t"], description="Trigger to use for polling image versions",
                           type=Trigger, converter=lambda x: Trigger.from_value(x),
                           allowed_values=[Trigger.Default, Trigger.Poll, Trigger.Approval], optional=True),
             ],
             error_handler=CustomErrorHandler(),
             permissions=CONFIGURED_CHAT_ID & CONFIG_ADMINS)
    async def _update_callback(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE,
        identifier: str,
        count: Optional[int],
        policy: Optional[Policy],
        schedule: Optional[PollSchedule],
        trigger: Optional[Trigger],
    ) -> None:
        """
        Set the required approval count for a resource
        """
        bot = context.bot
        message = update.effective_message
        chat_id = update.effective_chat.id

        # NOTE: validation needs to happen before entering the keyboard callback, because errors in the keyboard callback
        # are currently not propagated properly.
        if schedule is not None:
            if trigger is None:
                raise ValueError("Cannot set schedule without trigger")

        async def execute(update: Update, context: ContextTypes.DEFAULT_TYPE, item: Resource, data: dict):
            bot = context.bot
            message = update.effective_message
            chat_id = update.effective_chat.id

            if count is not None:
                self._api_client.set_required_approvals_count(
                    identifier=item.identifier,
                    votes_required=count,
                )

            if policy is not None:
                self._api_client.set_policy(
                    identifier=item.identifier,
                    policy=policy,
                )

            if schedule is not None:
                self._api_client.set_schedule(
                    identifier=item.identifier,
                    schedule=schedule,
                    trigger=trigger,
                )
            else:
                if trigger is not None:
                    self._api_client.set_trigger(
                        identifier=item.identifier,
                        trigger=trigger,
                    )

            resource = self._api_client.get_resource(identifier=item.identifier)
            resource_lines = resource_to_str(resource)
            text = resource_lines

            await send_message(bot, chat_id, text, reply_to=message.message_id,
                               menu=ReplyKeyboardRemove(selective=True))

        items = self._api_client.get_resources()
        items = list(filter(lambda x: not self._is_filtered_for(chat_id, x.identifier), items))

        # then fuzzy match to "identifier"
        await self._response_handler.await_user_selection(
            update, context, identifier, choices=items, key=lambda x: x.identifier,
            callback=execute
        )

    @COMMAND_TIME_POLL.time()
    @command(name=COMMAND_POLL,
             description="Check the registry for new versions now, instead of waiting for the poll schedule",
             arguments=[
                 Argument(name=["identifier", "i"],
                          description="Resource identifier or part of its name, all watched images if not given",
                          example="deployment/default/myapp", optional=True),
             ],
             error_handler=CustomErrorHandler(),
             permissions=CONFIGURED_CHAT_ID & CONFIG_ADMINS)
    async def _poll_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE,
                             identifier: Optional[str]) -> None:
        """
        Asks Keel to poll the registry now, for all watched images or the images of one resource
        """
        await self._poll(update, context, identifier)

    async def _poll(self, update: Update, context: ContextTypes.DEFAULT_TYPE, identifier: Optional[str]) -> None:
        chat_id = update.effective_chat.id

        async def execute(update: Update, context: ContextTypes.DEFAULT_TYPE, item: Optional[Resource], data: dict):
            bot = context.bot
            message = update.effective_message
            chat_id = update.effective_chat.id
            target = item.identifier if item is not None else None

            if target is not None:
                text = f"Polling {target}..."
            else:
                text = "Polling all watched images, this can take a minute..."
            status_message = await send_message(bot, chat_id, text, reply_to=message.message_id,
                                                menu=ReplyKeyboardRemove(selective=True))
            KEEL_POLL_COUNTER.labels(source="command").inc()
            # a poll can take a minute, which must not block the other commands and buttons
            self._run_in_background(self._poll_and_report(bot, chat_id, target, status_message=status_message))

        if identifier is None:
            await execute(update, context, None, {})
            return

        items = self._api_client.get_resources()
        items = list(filter(lambda x: not self._is_filtered_for(chat_id, x.identifier), items))

        exact_matches = list(filter(lambda x: x.identifier == identifier, items))
        if len(exact_matches) > 0:
            await execute(update, context, exact_matches[0], {})
            return

        # then fuzzy match to "identifier"
        await self._response_handler.await_user_selection(
            update, context, identifier, choices=items, key=lambda x: x.identifier,
            callback=execute,
        )

    async def _poll_and_report(self, bot, chat_id: int, identifier: Optional[str], status_message=None,
                               reply_to: Optional[int] = None):
        """
        Polls and reports the result, by editing the status message, or else as a new message
        :param identifier: resource identifier, None to poll all watched images
        :param status_message: the "Polling ..." message to replace by the result
        :param reply_to: message to reply to, if there is no status message
        """
        # an approval of Keel's own workload waits for running polls, see _work_in_progress()
        self._running_polls += 1
        try:
            text = await self._run_poll(chat_id, identifier)
        finally:
            self._running_polls -= 1
        try:
            if isinstance(status_message, list):
                status_message = status_message[-1]
            if status_message is not None:
                try:
                    await bot.edit_message_text(text[:4096], chat_id=status_message.chat_id,
                                                message_id=status_message.message_id)
                    return
                except TelegramError as ex:
                    LOGGER.warning(f"Cannot edit poll status message, sending the result instead: {ex}")
                    reply_to = status_message.message_id
            await send_message(bot, chat_id, text, reply_to=reply_to)
        except Exception as ex:
            LOGGER.exception(ex)
        finally:
            await self._on_work_finished()

    async def _run_poll(self, chat_id: int, identifier: Optional[str]) -> str:
        """
        Asks Keel to poll the registry
        :param identifier: resource identifier, None to poll all watched images
        :return: the summary to show
        """
        target = identifier or "all images"
        try:
            results = await asyncio.to_thread(self._api_client.poll, identifier)
            if identifier is None:
                results = await asyncio.to_thread(self._filter_poll_results, chat_id, results)
        except PollUnsupportedError:
            return ("Keel has no POST /v1/poll endpoint. Polling on demand needs a Keel build with it "
                    "(f.ex. github.com/markusressel/keel).")
        except PollNotWatchedError as ex:
            return f"{target} is not watched by Keel's poll trigger: {ex}"
        except PollBusyError:
            return "Keel is polling all images already, try again in a minute."
        except Timeout:
            return (f"Keel did not answer in time while polling {target}. The poll may still be running, "
                    f"updates and approvals arrive as usual.")
        except HTTPError as ex:
            LOGGER.error(ex)
            if ex.response is None:
                return f"Polling {target} failed: {ex}"
            return f"Polling {target} failed: HTTP {ex.response.status_code} {ex.response.text.strip()[:200]}"
        except Exception as ex:
            LOGGER.exception(ex)
            return f"Polling {target} failed: {ex}"

        return poll_results_to_str(results, identifier)

    def _filter_poll_results(self, chat_id: int, results: List[PollResult]) -> List[PollResult]:
        """
        Keeps only the images of resources that the chat may see, if it has filters
        """
        filters = self._config.TELEGRAM_FILTERS.value or []
        if not any(map(lambda x: str(x["chat_id"]) == str(chat_id), filters)):
            return results
        visible = set()
        for resource in self._api_client.get_resources():
            if not self._is_filtered_for(chat_id, resource.identifier):
                visible.update(map(image_repository, resource.images))
        return list(filter(lambda x: image_repository(x.image) in visible, results))

    def _run_in_background(self, coroutine):
        task = asyncio.create_task(coroutine)
        # a task without a reference can be garbage collected before it finished
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        return task

    @COMMAND_TIME_APPROVE.time()
    @command(name=COMMAND_APPROVE,
             description="Approve a pending item",
             arguments=[
                 Argument(name=["identifier", "i"], description="Approval identifier or id",
                          example="default/myimage:1.5.5"),
                 Argument(name=["voter", "v"], description="Name of voter", example="john", optional=True),
                 Flag(name=["force", "f"],
                      description="Approve an update of Keel itself now, instead of waiting for running "
                                  "Helm chart upgrades and polls"),
             ],
             error_handler=CustomErrorHandler(),
             permissions=CONFIGURED_CHAT_ID & CONFIG_ADMINS)
    async def _approve_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE,
                                identifier: str, voter: Optional[str], force: bool = False) -> None:
        """
        Approve a pending item
        """
        chat_id = update.effective_chat.id

        if voter is None:
            voter = update.effective_user.full_name

        async def execute(update: Update, context: ContextTypes.DEFAULT_TYPE, item: Approval, data: dict):
            bot = context.bot
            message = update.effective_message
            chat_id = update.effective_chat.id

            work = self._work_in_progress() if self._is_self(item.identifier) and not force else []
            if len(work) > 0:
                what = self._describe_work(work)
                text = (f"{self._deferred_text(what)}: approving {item.identifier} restarts Keel and this bot. "
                        f"The approval is sent to Keel as soon as that is done, "
                        f"/approve {item.id} --force sends it now.")
                response = await send_message(bot, chat_id, text, reply_to=message.message_id,
                                              menu=ReplyKeyboardRemove(selective=True))
                if isinstance(response, list):
                    response = response[-1]
                self._store.add_deferral(DeferredApproval(
                    approval_id=item.id, identifier=item.identifier, voter=voter, reason=what,
                    chat_id=response.chat_id, message_id=response.message_id, source=DEFERRAL_SOURCE_COMMAND))
                KEEL_APPROVAL_ACTION_COUNTER.labels(action="defer", identifier=item.identifier).inc()
                return

            self._store.remove_deferral(item.id)
            self._api_client.approve(item.id, item.identifier, voter)
            text = f"Approved {item.identifier}"
            await send_message(bot, chat_id, text, reply_to=message.message_id,
                               menu=ReplyKeyboardRemove(selective=True))

        items = self._api_client.get_approvals(rejected=False, archived=False)
        items = list(filter(lambda x: not self._is_filtered_for(chat_id, x.identifier), items))

        # compare to the "id" first
        exact_matches = list(filter(lambda x: x.id == identifier, items))
        if len(exact_matches) > 0:
            await execute(update, context, exact_matches[0], {})
            return

        # then fuzzy match to "identifier"
        await self._response_handler.await_user_selection(
            update, context, identifier, choices=items, key=lambda x: x.identifier,
            callback=execute,
        )

    @COMMAND_TIME_REJECT.time()
    @command(name=COMMAND_REJECT,
             description="Reject a pending item",
             arguments=[
                 Argument(name=["identifier", "i"], description="Approval identifier or id",
                          example="default/myimage:1.5.5"),
                 Argument(name=["voter", "v"], description="Name of voter", example="john", optional=True),
             ],
             error_handler=CustomErrorHandler(),
             permissions=CONFIGURED_CHAT_ID & CONFIG_ADMINS)
    async def _reject_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE,
                               identifier: str, voter: Optional[str]) -> None:
        """
        Reject a pending item
        """
        chat_id = update.effective_chat.id
        if voter is None:
            voter = update.effective_user.full_name
        if not voter:
            voter = update.effective_user.name

        async def execute(update: Update, context: ContextTypes.DEFAULT_TYPE, item: Approval, data: dict):
            bot = context.bot
            message = update.effective_message
            chat_id = update.effective_chat.id

            self._api_client.reject(item.id, item.identifier, voter)
            text = f"Rejected {item.identifier}"
            await send_message(bot, chat_id, text, reply_to=message.message_id,
                               menu=ReplyKeyboardRemove(selective=True))

        items = self._api_client.get_approvals(rejected=False, archived=False)
        items = list(filter(lambda x: not self._is_filtered_for(chat_id, x.identifier), items))

        # compare to the "id" first
        exact_matches = list(filter(lambda x: x.id == identifier, items))
        if len(exact_matches) > 0:
            await execute(update, context, exact_matches[0], {})
            return

        # then fuzzy match to "identifier"
        await self._response_handler.await_user_selection(
            update, context, identifier, choices=items, key=lambda x: x.identifier,
            callback=execute,
        )

    @COMMAND_TIME_DELETE.time()
    @command(name=COMMAND_DELETE,
             description="Delete an approval item",
             arguments=[
                 Argument(name=["identifier", "i"], description="Approval identifier or id",
                          example="default/myimage:1.5.5"),
                 Argument(name=["voter", "v"], description="Name of voter", example="john", optional=True),
             ],
             error_handler=CustomErrorHandler(),
             permissions=CONFIGURED_CHAT_ID & CONFIG_ADMINS)
    async def _delete_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE,
                               identifier: str, voter: Optional[str]) -> None:
        """
        Delete an archived item
        """
        chat_id = update.effective_chat.id
        if voter is None:
            voter = update.effective_user.full_name

        async def execute(update: Update, context: ContextTypes.DEFAULT_TYPE, item: Approval, data: dict):
            bot = context.bot
            message = update.effective_message
            chat_id = update.effective_chat.id

            self._api_client.delete(item.id, item.identifier, voter)
            text = f"Deleted {item.identifier}"
            await send_message(bot, chat_id, text, reply_to=message.message_id,
                               menu=ReplyKeyboardRemove(selective=True))

        items = self._api_client.get_approvals()
        items = list(filter(lambda x: not self._is_filtered_for(chat_id, x.identifier), items))

        # compare to the "id" first
        exact_matches = list(filter(lambda x: x.id == identifier, items))
        if len(exact_matches) > 0:
            await execute(update, context, exact_matches[0], {})
            return

        # then fuzzy match to "identifier"
        await self._response_handler.await_user_selection(
            update, context, identifier, choices=items, key=lambda x: x.identifier,
            callback=execute,
        )

    @COMMAND_TIME_STATS.time()
    @command(
        name=COMMAND_STATS,
        description="Print keel statistics.",
        error_handler=CustomErrorHandler(),
        permissions=CONFIG_ADMINS,
    )
    async def _stats_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        bot = context.bot
        message = update.effective_message
        chat_id = update.effective_chat.id

        stats = self._api_client.get_stats()

        text = f"{stats}"
        await send_message(bot, chat_id, text, reply_to=message.message_id)

    @COMMAND_TIME_LIST_HELM_CHARTS.time()
    @command(name=COMMAND_LIST_HELM_CHARTS,
             description="List HelmCharts with their current and latest version.",
             error_handler=CustomErrorHandler(),
             permissions=CONFIGURED_CHAT_ID & CONFIG_ADMINS)
    async def _list_helm_charts_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """
        Lists all HelmCharts with their current and latest version
        """
        bot = context.bot
        message = update.effective_message
        chat_id = update.effective_chat.id

        if self._helm_chart_checker is None:
            await send_message(bot, chat_id, "Helm chart updates are disabled.", reply_to=message.message_id)
            return

        results = await asyncio.to_thread(self._helm_chart_checker.check)
        results = list(filter(lambda x: not self._is_filtered_for(chat_id, x.chart.identifier), results))
        if len(results) == 0:
            await send_message(bot, chat_id, "No HelmCharts found.", reply_to=message.message_id)
            return

        text = "\n\n".join(list(map(
            lambda x: helm_chart_check_result_to_str(x, ignored=self._is_helm_chart_update_ignored(x)),
            results)))
        await send_message(bot, chat_id, text, reply_to=message.message_id, parse_mode="HTML")

    @COMMAND_TIME_CHECK_HELM_CHARTS.time()
    @command(name=COMMAND_CHECK_HELM_CHARTS,
             description="Check HelmCharts for new chart versions now.",
             arguments=[
                 Flag(name=["force", "f"], description="Notify again about already announced versions"),
             ],
             error_handler=CustomErrorHandler(),
             permissions=CONFIGURED_CHAT_ID & CONFIG_ADMINS)
    async def _check_helm_charts_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE,
                                          force: bool) -> None:
        """
        Checks all HelmCharts for updates and sends notifications for new versions
        """
        bot = context.bot
        message = update.effective_message
        chat_id = update.effective_chat.id

        if self._helm_chart_checker is None:
            await send_message(bot, chat_id, "Helm chart updates are disabled.", reply_to=message.message_id)
            return

        results = await asyncio.to_thread(self._helm_chart_checker.check)
        notified = await self.on_helm_chart_check_results(results, force=force)

        results = list(filter(lambda x: not self._is_filtered_for(chat_id, x.chart.identifier), results))
        checked = list(filter(lambda x: x.skip_reason is None and x.error is None, results))
        updates = list(filter(lambda x: x.update is not None, checked))
        skipped = list(filter(
            lambda x: x.skip_reason is not None and x.skip_reason != SkipReason.FILTERED, results))
        errors = list(filter(lambda x: x.error is not None, results))

        lines = [f"Checked {len(checked)} HelmChart(s): {len(updates)} update(s), {len(notified)} notification(s) sent"]
        if len(updates) > 0:
            lines.append("Updates: " + ", ".join(
                map(lambda x: f"{x.chart.name} ({x.chart.version} -> {x.update.newest.version})", updates)))
        if len(skipped) > 0:
            lines.append("Skipped: " + ", ".join(
                map(lambda x: f"{x.chart.name} ({x.skip_reason.value})", skipped)))
        if len(errors) > 0:
            lines.append("Errors:\n" + "\n".join(map(lambda x: f"{x.chart.name}: {x.error}", errors)))

        await send_message(bot, chat_id, "\n".join(lines), reply_to=message.message_id)

    async def on_helm_chart_check_results(self, results: List[HelmChartCheckResult],
                                          force: bool = False) -> List[HelmChartCheckResult]:
        """
        Upgrades HelmCharts automatically if allowed by helm_charts.auto_upgrade, and sends a notification for
        each HelmChart with a new version, unless it was already announced or ignored
        :param results: results of a HelmChart update check
        :param force: notify again about versions that were already announced (but not ignored)
        :return: results that a notification was sent for (including automatic upgrades)
        """
        notified = []
        for result in results:
            chart = result.chart
            if result.skip_reason is not None or result.error is not None:
                continue

            # forget versions that are installed by now
            self._helm_chart_state.prune(chart.name, chart.version)

            update = result.update
            if update is None:
                continue

            target = self._get_auto_upgrade_target(chart, update)
            if target is not None and await self._auto_upgrade_helm_chart(chart, update, target):
                notified.append(result)
                # announce what is left, f.ex. a major update, relative to the version installed now
                update = update.remaining_after(target)
                if update is None:
                    continue
                chart = dataclasses.replace(chart, version=target.version)

            versions = update.offered_versions
            if force:
                if all(map(lambda x: self._helm_chart_state.is_ignored(chart.name, x), versions)):
                    continue
            elif not self._helm_chart_state.should_announce(chart.name, versions):
                LOGGER.debug(f"Already announced helm chart versions {versions} of '{chart.name}'")
                continue

            await self.on_new_helm_chart_update(chart, update)
            self._helm_chart_state.mark_announced(chart.name, versions)
            if result not in notified:
                notified.append(result)
        return notified

    def _get_auto_upgrade_target(self, chart: HelmChart, update: HelmChartUpdate) -> Optional[ChartVersion]:
        """
        Determines the version a chart is upgraded to automatically
        :return: the version, or None if the update needs a button press (or is only announced)
        """
        levels = self._config.HELM_CHARTS_AUTO_UPGRADE.value or []
        if len(levels) == 0:
            return None
        if chart.name in (self._config.HELM_CHARTS_AUTO_UPGRADE_EXCLUDE.value or []):
            return None
        if chart.get_manual_upgrade_reason(self._config.HELM_CHARTS_NOTIFY_ONLY.value) is not None:
            return None
        if not any(map(lambda x: not self._is_filtered_for(x, chart.identifier), self._config.TELEGRAM_CHAT_IDS.value)):
            # nobody would be told about the upgrade
            return None
        if any(map(lambda x: x.name == chart.name, self._store.pending_upgrades())):
            # an upgrade of this chart is running already
            return None
        current = SemVer.parse(chart.version)
        if current is None:
            return None

        # the newest version within the current major version first, then within the current minor version,
        # f.ex. 1.2.5 for 1.2.3 if 1.3.0 is available too, but only patch updates are allowed
        candidates = (update.newest_in_major, update.newest_in_minor)
        return next((x for x in candidates if self._is_auto_upgrade_allowed(chart, current, x, levels)), None)

    def _is_auto_upgrade_allowed(self, chart: HelmChart, current: SemVer, candidate: Optional[ChartVersion],
                                 levels: List[str]) -> bool:
        if candidate is None or candidate.semver <= current or candidate.semver.is_prerelease:
            return False
        if get_update_level(current, candidate.semver) not in levels:
            return False
        if self._helm_chart_state.is_ignored(chart.name, candidate.version):
            return False
        if self._helm_chart_state.is_failed(chart.name, candidate.version):
            LOGGER.debug(f"Not upgrading '{chart.name}' to {candidate.version} automatically, "
                         f"an upgrade to it failed before")
            return False
        return True

    async def _auto_upgrade_helm_chart(self, chart: HelmChart, update: HelmChartUpdate, target: ChartVersion) -> bool:
        """
        Upgrades a chart without a button press: sets spec.version, notifies all chats and watches the install job
        in the background, like an upgrade started from Telegram
        :return: true if the upgrade was started, false if spec.version could not be set
        """
        name, version = chart.name, target.version
        try:
            await asyncio.to_thread(self._helm_chart_client.set_version, name, version)
        except Exception as ex:
            LOGGER.exception(ex)
            # announce the update with buttons instead, without trying again on the next check
            self._helm_chart_state.mark_failed(name, version)
            for chat_id in self._config.TELEGRAM_CHAT_IDS.value:
                if not self._is_filtered_for(chat_id, chart.identifier):
                    await self._send_helm_chart_report(
                        self.bot, chat_id, None, f"Automatic upgrade of {name} to {version} failed: {ex}", None)
            return False
        LOGGER.info(f"Set version of HelmChart '{name}' from {chart.version} to {version} automatically")
        HELM_CHART_ACTION_COUNTER.labels(action="auto_upgrade", name=name).inc()

        text = helm_chart_auto_upgrade_to_str(chart, update, target)
        menu = self._build_inline_keyboard({f"Upgrading to {version}...": BUTTON_DATA_NOTHING})
        targets = []
        for chat_id in self._config.TELEGRAM_CHAT_IDS.value:
            if self._is_filtered_for(chat_id, chart.identifier):
                continue
            try:
                response = await send_message(self.bot, chat_id, text, parse_mode="HTML", menu=menu)
                if isinstance(response, list):
                    response = response[-1]
                self._store.add_pending_upgrade(name, version, response.chat_id, response.message_id)
                targets.append((response.chat_id, response.message_id))
            except Exception as ex:
                LOGGER.exception(ex)

        task = asyncio.create_task(self._watch_helm_chart_upgrade(self.bot, chart, version, targets))
        # a task without a reference can be garbage collected before it finished
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        return True

    async def on_new_helm_chart_update(self, chart: HelmChart, item: HelmChartUpdate):
        """
        Sends a helm chart update notification including an inline keyboard to all configured chat ids
        :param chart: the HelmChart
        :param item: the update
        """
        HELM_CHART_UPDATE_COUNTER.inc()
        manual_reason = chart.get_manual_upgrade_reason(self._config.HELM_CHARTS_NOTIFY_ONLY.value)
        text = helm_chart_update_to_str(chart, item, manual_reason)
        menu = self.create_helm_chart_update_menu(chart, item)

        for chat_id in self._config.TELEGRAM_CHAT_IDS.value:

            if self._is_filtered_for(chat_id, chart.identifier):
                LOGGER.debug(f"Skipping helm chart update for chat '{chat_id}' due to filters")
                continue

            LOGGER.debug(f"Sending helm chart update message to '{chat_id}'")
            try:
                await send_message(
                    self.bot, chat_id,
                    text, parse_mode="HTML",
                    menu=menu
                )
            except Exception as ex:
                LOGGER.exception(ex)

    async def on_notification(self, data: dict):
        """
        Handles incoming notifications (via Webhook)
        :param data: notification data
        """
        KEEL_NOTIFICATION_COUNTER.inc()

        identifier: str = data.get("identifier", "")
        if identifier == "":
            LOGGER.error("Received notification without identifier")
            return

        title = data.get("name", None)
        type = data.get("type", None)
        level = data.get("level", None)  # success/failure
        message = data.get("message", None)

        text = "\n".join([
            f"<b>{title}: {level}</b>",
            f"{identifier}",
            f"{type}",
            f"{message}",
        ])
        # the identifier is the second line of the text, the "Check now" button reads it from there if it is
        # too long for the button data
        menu = self._build_inline_keyboard({BUTTON_TEXT_POLL: poll_button_data(resource_identifier(identifier))})

        for chat_id in self._config.TELEGRAM_CHAT_IDS.value:

            if self._is_filtered_for(chat_id, identifier):
                continue

            await send_message(
                self.bot, chat_id,
                text, parse_mode="HTML",
                menu=menu
            )

    async def on_new_pending_approval(self, item: Approval) -> bool:
        """
        Handles pending approvals by sending a message including an inline keyboard to all configured chat ids
        that did not get one for this approval yet, so an approval is announced exactly once per chat, also
        when it appeared while the bot was down.
        :param item: pending approval
        :return: True if a message was sent
        """
        identifier = item.identifier
        text = approval_to_str(item)
        menu = self.create_approval_notification_menu(item)
        sent = False

        chat_ids = []
        for chat_id in self._config.TELEGRAM_CHAT_IDS.value:
            if self._is_filtered_for(chat_id, identifier):
                LOGGER.debug(f"Skipping new pending approval for chat '{chat_id}' due to filters")
                continue
            if self._store.is_announced(item.id, int(chat_id)):
                continue
            chat_ids.append(chat_id)
        if len(chat_ids) == 0:
            return False

        # an offer of the image Keel runs already: approving it would only restart Keel and the bot
        closed = self._is_self(identifier) and await self._is_offer_running(item) is True \
            and await self._close_stale_approval(item)
        if closed:
            menu = self._build_inline_keyboard({BUTTON_TEXT_ALREADY_RUNNING: BUTTON_DATA_NOTHING})

        for chat_id in chat_ids:
            LOGGER.debug(f"Sending pending approval message to '{chat_id}'")
            try:
                response = await send_message(
                    self.bot, chat_id,
                    text, parse_mode="HTML",
                    menu=menu
                )
                if not closed:
                    self._register_message(response.chat_id, response.message_id, item)
                self._store.mark_announced(item.id, int(chat_id))
                sent = True
            except Exception as ex:
                LOGGER.exception(ex)
        return sent

    @command(
        name=COMMAND_CONFIG,
        description="Print bot config.",
        error_handler=CustomErrorHandler(),
        permissions=CONFIGURED_CHAT_ID & CONFIG_ADMINS,
    )
    async def _config_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        bot = context.bot
        message = update.effective_message
        chat_id = update.effective_chat.id
        text = self._config.print(TomlFormatter())
        await send_message(bot, chat_id, text, reply_to=message.message_id)

    @command(
        name=COMMAND_HELP,
        description="List commands supported by this bot.",
        error_handler=CustomErrorHandler(),
        permissions=CONFIG_ADMINS,
    )
    async def _help_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        bot = context.bot
        message = update.effective_message
        chat_id = update.effective_chat.id

        from telegram_click import generate_command_list
        text = await generate_command_list(update, context)
        await send_message(bot, chat_id, text,
                           parse_mode="MARKDOWN",
                           reply_to=message.message_id)

    @command(
        name=COMMAND_CHATID,
        description="Print chat ID.",
        error_handler=CustomErrorHandler(),
        permissions=CONFIG_ADMINS,
    )
    async def _chatid_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        bot = context.bot
        message = update.effective_message
        chat_id = update.effective_chat.id

        text = update.message.chat_id
        await send_message(bot, chat_id, str(text), reply_to=message.message_id)

    @command(
        name=COMMAND_VERSION,
        description="Print bot version.",
        error_handler=CustomErrorHandler(),
        permissions=CONFIG_ADMINS,
    )
    async def _version_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        bot = context.bot
        message = update.effective_message
        chat_id = update.effective_chat.id

        from keel_telegram_bot import __version__
        text = __version__
        await send_message(bot, chat_id, text, reply_to=message.message_id)

    async def _unknown_command_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """
        Handles unknown commands send by a user
        :param update: the chat update object
        :param context: telegram context
        """
        message = update.effective_message
        username = "N/A"
        if update.effective_user is not None:
            username = update.effective_user.username

        user_is_admin = username in self._config.TELEGRAM_ADMIN_USERNAMES.value
        if user_is_admin:
            await self._help_callback(update, context)
            return

    async def _any_message_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """
        Used to respond to response keyboard entry selections
        :param update: the chat update object
        :param context: telegram context
        """
        await self._response_handler.on_message(update, context)

    async def _inline_keyboard_click_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """
        Handles inline keyboard button click callbacks
        :param update:
        :param context:
        """
        bot = context.bot
        from_user = update.callback_query.from_user

        message_text = update.effective_message.text
        query = update.callback_query
        query_id = query.id
        data = query.data

        if data == BUTTON_DATA_NOTHING:
            return

        if data.startswith(BUTTON_DATA_HELM_UPGRADE_PREFIX) or data.startswith(BUTTON_DATA_HELM_IGNORE_PREFIX):
            await self._helm_chart_button_callback(update, context)
            return

        if data.startswith(BUTTON_DATA_UPDATE_PREFIX):
            await self._updates.on_button(update, context)
            return

        if data == BUTTON_DATA_POLL or data.startswith(BUTTON_DATA_POLL_PREFIX):
            await self._poll_button_callback(update, context)
            return

        try:
            action, approval_id = parse_approval_button_data(data)
            if approval_id is not None:
                approval_identifier = self._find_identifier(update.effective_chat.id,
                                                            update.effective_message.message_id, approval_id)
            else:
                # button of a message from before the buttons carried the id: the text has it
                matches = re.search(r"^Id: (.*)", message_text, flags=re.MULTILINE)
                approval_id = matches.group(1)
                matches = re.search(r"^Identifier: (.*)", message_text, flags=re.MULTILINE)
                approval_identifier = matches.group(1)

            if not self._is_button_press_allowed(update) \
                    or self._is_filtered_for(update.effective_chat.id, approval_identifier):
                await bot.answer_callback_query(query_id, text="You are not allowed to do this")
                return

            # Make sure this message gets updated, also when it was sent before the last restart of the bot
            # and the state of that time is lost, or when the bot never knew it.
            self._store.register(update.effective_chat.id, update.effective_message.message_id,
                                             approval_id, approval_identifier)

            if action == BUTTON_DATA_APPROVE or action == BUTTON_DATA_APPROVE_FORCE:
                if action == BUTTON_DATA_APPROVE:
                    answer_text = await self._defer_button_approval(update, approval_id, approval_identifier,
                                                                    from_user.full_name)
                    if answer_text is not None:
                        await context.bot.answer_callback_query(query_id, text=answer_text[:200])
                        return
                self._store.remove_deferral(approval_id)
                self._api_client.approve(approval_id, approval_identifier, from_user.full_name)
                answer_text = f"Approved '{approval_identifier}'"
                KEEL_APPROVAL_ACTION_COUNTER.labels(action="approve", identifier=approval_identifier).inc()
            elif action == BUTTON_DATA_REJECT:
                self._api_client.reject(approval_id, approval_identifier, from_user.full_name)
                answer_text = f"Rejected '{approval_identifier}'"
                KEEL_APPROVAL_ACTION_COUNTER.labels(action="reject", identifier=approval_identifier).inc()
            else:
                await bot.answer_callback_query(query_id, text="Unknown button")
                return

            await context.bot.answer_callback_query(query_id, text=answer_text)
            await self.update_messages()
        except HTTPError as e:
            LOGGER.error(e)
            await bot.answer_callback_query(query_id, text=f"{e.response.content.decode('utf-8')}")
            try:
                # most likely the approval does not exist anymore, which replaces the buttons of this message
                await self.update_messages()
            except Exception as ex:
                LOGGER.exception(ex)
        except LookupError as e:
            await bot.answer_callback_query(query_id, text=str(e))
        except Exception as e:
            LOGGER.error(e)
            await bot.answer_callback_query(query_id, text=f"Unknown error")

    async def _poll_button_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """
        Handles the "Check now" button of approval requests and notifications: polls the registry for the
        resource of the message and replies to it with the result
        """
        bot = context.bot
        query = update.callback_query
        query_id = query.id
        message = update.effective_message
        chat_id = update.effective_chat.id

        if not self._is_button_press_allowed(update):
            await bot.answer_callback_query(query_id, text="You are not allowed to do this")
            return

        identifier = self._find_poll_identifier(chat_id, message.message_id, message.text or "", query.data)
        if identifier is None:
            await bot.answer_callback_query(query_id, text="Cannot tell which resource this is about, use /poll")
            return
        if self._is_filtered_for(chat_id, identifier):
            await bot.answer_callback_query(query_id, text="You are not allowed to do this")
            return

        await bot.answer_callback_query(query_id, text=f"Checking {identifier}...")
        KEEL_POLL_COUNTER.labels(source="button").inc()
        self._run_in_background(self._poll_and_report(bot, chat_id, identifier, reply_to=message.message_id))

    def _find_poll_identifier(self, chat_id: int, message_id: int, text: str, data: str) -> Optional[str]:
        """
        :return: the resource identifier of a "Check now" button: from its data, or else from the remembered
        approval message or the text of the message
        """
        if data.startswith(BUTTON_DATA_POLL_PREFIX):
            return data[len(BUTTON_DATA_POLL_PREFIX):]
        stored = self._store.find(chat_id, message_id)
        if stored is not None:
            return resource_identifier(stored.identifier)
        matches = re.search(r"^Identifier: (.*)", text, flags=re.MULTILINE)
        if matches is not None:
            return resource_identifier(matches.group(1).strip())
        # notifications have the identifier in the second line
        lines = text.splitlines()
        if len(lines) >= 2 and re.fullmatch(r"[\w.-]+(/[\w.-]+)+(:[\w.-]+)?", lines[1].strip()):
            return resource_identifier(lines[1].strip())
        return None

    async def _helm_chart_button_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """
        Handles the "Upgrade" and "Ignore" buttons of helm chart update notifications
        """
        bot = context.bot
        query = update.callback_query
        query_id = query.id
        data = query.data
        message = update.effective_message
        chat_id = update.effective_chat.id
        from_user = query.from_user

        if not self._is_button_press_allowed(update):
            await bot.answer_callback_query(query_id, text="You are not allowed to do this")
            return

        if self._helm_chart_client is None:
            await bot.answer_callback_query(query_id, text="Helm chart updates are disabled")
            return

        try:
            matches = re.search(r"^Release: (.*)", message.text, flags=re.MULTILINE)
            name = matches.group(1).strip()
            chart = await asyncio.to_thread(self._helm_chart_client.get_helm_chart, name)
            if self._is_filtered_for(chat_id, chart.identifier):
                await bot.answer_callback_query(query_id, text="You are not allowed to do this")
                return

            if data.startswith(BUTTON_DATA_HELM_IGNORE_PREFIX):
                versions = data[len(BUTTON_DATA_HELM_IGNORE_PREFIX):].split(",")
                self._helm_chart_state.ignore(name, versions)
                HELM_CHART_ACTION_COUNTER.labels(action="ignore", name=name).inc()
                await bot.answer_callback_query(query_id, text=f"Ignoring {name} {', '.join(versions)}")
                await message.edit_reply_markup(self._build_inline_keyboard({"Ignored": BUTTON_DATA_NOTHING}))
                return

            version = data[len(BUTTON_DATA_HELM_UPGRADE_PREFIX):]
            error = self._validate_helm_chart_upgrade(chart, version)
            if error is not None:
                await bot.answer_callback_query(query_id, text=error)
                return

            await asyncio.to_thread(self._helm_chart_client.set_version, name, version)
            LOGGER.info(f"Set version of HelmChart '{name}' from {chart.version} to {version} "
                        f"(requested by {from_user.username})")
            HELM_CHART_ACTION_COUNTER.labels(action="upgrade", name=name).inc()
            await bot.answer_callback_query(query_id, text=f"Upgrading {name} to {version}")
            await message.edit_reply_markup(
                self._build_inline_keyboard({f"Upgrading to {version}...": BUTTON_DATA_NOTHING}))
            self._store.add_pending_upgrade(name, version, chat_id, message.message_id)
            context.application.create_task(
                self._watch_helm_chart_upgrade(bot, chart, version, [(chat_id, message.message_id)]))
        except Exception as e:
            LOGGER.exception(e)
            await bot.answer_callback_query(query_id, text=f"Error: {e}"[:200])

    def _validate_helm_chart_upgrade(self, chart: HelmChart, version: str) -> Optional[str]:
        """
        Checks whether a chart may be upgraded to the given version from Telegram
        :return: an error message, or None if the upgrade is allowed
        """
        skip_reason = chart.get_skip_reason(self._config.HELM_CHARTS_ALLOW.value, self._config.HELM_CHARTS_DENY.value)
        if skip_reason is not None:
            return f"Cannot upgrade {chart.name}: {skip_reason.value}"
        current = SemVer.parse(chart.version)
        target = SemVer.parse(version)
        if current is None or target is None:
            return f"Cannot compare versions {chart.version} and {version}"
        if target <= current:
            return f"{chart.name} is already at version {chart.version}"
        if target.major != current.major:
            return "Major updates need manual steps and cannot be done from Telegram"
        manual_reason = chart.get_manual_upgrade_reason(self._config.HELM_CHARTS_NOTIFY_ONLY.value)
        if manual_reason is not None:
            return f"Cannot upgrade {chart.name} from Telegram: {manual_reason}"
        return None

    async def _watch_helm_chart_upgrade(self, bot, chart: HelmChart, version: str,
                                        messages: List[Tuple[int, int]]):
        """
        Waits for the install job of a helm chart upgrade and reports the outcome as a reply to the notifications
        :param messages: (chat id, message id) of the notifications of this upgrade
        """
        try:
            await self._report_helm_chart_upgrade(bot, chart, version, messages)
        finally:
            for chat_id, message_id in messages:
                self._store.remove_pending_upgrade(chat_id, message_id)
            await self._on_work_finished()

    async def _report_helm_chart_upgrade(self, bot, chart: HelmChart, version: str,
                                         messages: List[Tuple[int, int]]):
        try:
            result = await asyncio.to_thread(
                self._helm_chart_client.wait_for_install_job, chart, version,
                self._config.HELM_CHARTS_JOB_TIMEOUT.value)
        except Exception as ex:
            LOGGER.exception(ex)
            self._mark_helm_chart_upgrade_failed(chart, version)
            for chat_id, message_id in messages:
                await self._send_helm_chart_report(
                    bot, chat_id, message_id, f"Cannot watch upgrade of {chart.name} to {version}: {ex}", None)
                await self._set_helm_chart_button(bot, chat_id, message_id, f"Upgrade to {version} unknown")
            return

        if result.status == InstallJobStatus.SUCCEEDED:
            title = f"Upgraded {chart.name} to {version}"
            button = f"Upgraded to {version}"
        elif result.status == InstallJobStatus.FAILED:
            title = f"Upgrade of {chart.name} to {version} failed"
            button = f"Upgrade to {version} failed"
        else:
            title = f"Upgrade of {chart.name} to {version} timed out"
            button = f"Upgrade to {version} timed out"

        if result.status != InstallJobStatus.SUCCEEDED:
            self._mark_helm_chart_upgrade_failed(chart, version)

        lines = [f"<b>{html.escape(title)}</b>", html.escape(result.message)]
        if result.log_tail:
            lines.append(f"<pre>{html.escape(result.log_tail.strip()[-3000:])}</pre>")
        for chat_id, message_id in messages:
            await self._send_helm_chart_report(bot, chat_id, message_id, "\n".join(lines), "HTML")
            await self._set_helm_chart_button(bot, chat_id, message_id, button)

    @staticmethod
    async def _send_helm_chart_report(bot, chat_id: int | str, message_id: Optional[int], text: str,
                                      parse_mode: Optional[str]):
        try:
            await send_message(bot, chat_id, text, parse_mode=parse_mode, reply_to=message_id)
        except Exception as ex:
            # one chat failing must not keep the others from getting the report
            LOGGER.exception(ex)

    def _mark_helm_chart_upgrade_failed(self, chart: HelmChart, version: str):
        """
        Remembers a failed (or timed out, or unknown) upgrade, so the version is never upgraded automatically again
        but announced with an "Upgrade" button instead
        """
        if self._helm_chart_state is not None:
            self._helm_chart_state.mark_failed(chart.name, version)

    async def _set_helm_chart_button(self, bot, chat_id: int, message_id: int, button: str):
        try:
            await bot.edit_message_reply_markup(
                chat_id=chat_id, message_id=message_id,
                reply_markup=self._build_inline_keyboard({button: BUTTON_DATA_NOTHING}))
        except Exception as ex:
            LOGGER.warning(f"Cannot update helm chart notification: {ex}")

    async def _resume_helm_chart_upgrades(self):
        """
        Picks up the upgrades that were started (from Telegram or automatically) before the last restart of the bot,
        so their notification does not show "Upgrading to ..." forever
        """
        if self._helm_chart_client is None:
            return
        # an automatic upgrade has one notification per chat, watch its job only once
        upgrades: Dict[Tuple[str, str], List[Tuple[int, int]]] = {}
        for pending in self._store.pending_upgrades():
            upgrades.setdefault((pending.name, pending.version), []).append((pending.chat_id, pending.message_id))
        for (name, version), messages in upgrades.items():
            try:
                chart = await asyncio.to_thread(self._helm_chart_client.get_helm_chart, name)
            except Exception as ex:
                LOGGER.warning(f"Cannot resume the upgrade of '{name}' to {version}: {ex}")
                for chat_id, message_id in messages:
                    await self._set_helm_chart_button(self.bot, chat_id, message_id, f"Upgrade to {version} unknown")
                    self._store.remove_pending_upgrade(chat_id, message_id)
                continue
            LOGGER.info(f"Resuming to watch the upgrade of '{name}' to {version}")
            task = asyncio.create_task(
                self._watch_helm_chart_upgrade(self.bot, chart, version, messages))
            # a task without a reference can be garbage collected before it finished
            self._background_tasks.add(task)
            task.add_done_callback(self._background_tasks.discard)

    def _is_helm_chart_update_ignored(self, result: HelmChartCheckResult) -> bool:
        if result.update is None or self._helm_chart_state is None:
            return False
        return all(map(lambda x: self._helm_chart_state.is_ignored(result.chart.name, x),
                       result.update.offered_versions))

    def create_helm_chart_update_menu(self, chart: HelmChart, item: HelmChartUpdate) -> InlineKeyboardMarkup:
        keyboard_items = {}
        manual_reason = chart.get_manual_upgrade_reason(self._config.HELM_CHARTS_NOTIFY_ONLY.value)
        if item.newest_in_major is not None and manual_reason is None:
            label = f"Upgrade to {item.newest_in_major.version}" if item.is_major else "Upgrade"
            keyboard_items[label] = BUTTON_DATA_HELM_UPGRADE_PREFIX + item.newest_in_major.version
        ignore_data = BUTTON_DATA_HELM_IGNORE_PREFIX + ",".join(item.offered_versions)
        if len(ignore_data.encode("utf-8")) > TELEGRAM_CALLBACK_DATA_LIMIT:
            # very long version strings, only ignore the newest version
            ignore_data = BUTTON_DATA_HELM_IGNORE_PREFIX + item.newest.version
        keyboard_items["Ignore"] = ignore_data
        return self._build_inline_keyboard(keyboard_items)

    @staticmethod
    def _build_inline_keyboard(items: Dict[str, str]) -> InlineKeyboardMarkup:
        """
        Builds an inline button menu
        :param items: dictionary of "button text" -> "callback data" items
        :return: reply markup
        """
        keyboard = list(map(lambda x: InlineKeyboardButton(x[0], callback_data=x[1]), items.items()))
        return InlineKeyboardMarkup.from_column(keyboard)

    def _find_identifier(self, chat_id: int, message_id: int, approval_id: str) -> str:
        """
        :return: the identifier of an approval: from the remembered message, or else from Keel
        """
        message = self._store.find(chat_id, message_id)
        if message is not None and message.approval_id == approval_id:
            return message.identifier
        for approval in self._api_client.get_approvals():
            if approval.id == approval_id:
                return approval.identifier
        raise LookupError(f"Approval {approval_id} does not exist anymore")

    def create_approval_notification_menu(self, item: Approval) -> InlineKeyboardMarkup:
        keyboard_items = {}
        if item.archived:
            keyboard_items["Approved"] = BUTTON_DATA_NOTHING
        elif item.rejected:
            keyboard_items["Rejected"] = BUTTON_DATA_NOTHING
        else:
            if item.votesRequired > item.votesReceived:
                keyboard_items["Approve"] = approval_button_data(BUTTON_DATA_APPROVE, item.id)
                keyboard_items["Reject"] = approval_button_data(BUTTON_DATA_REJECT, item.id)
                keyboard_items[BUTTON_TEXT_POLL] = poll_button_data(resource_identifier(item.identifier))

        return self._build_inline_keyboard(keyboard_items)

    def _register_message(self, chat_id: int, message_id: int, approval: Approval):
        """
        Registers a telegram message, that corresponds with an approval notification.
        This is used to update this message, also after a restart of the bot.
        :param chat_id: chat id
        :param message_id: message id
        :param approval: the approval the message shows
        """
        self._store.register(chat_id, message_id, approval.id, approval.identifier,
                                         approval_signature(approval))

    async def update_messages(self):
        """
        Fetch approvals and update existing approval messages accordingly, then send or drop deferred approvals
        of Keel's own workload.
        """
        await self._refresh_approval_messages()
        try:
            await self.process_deferred_approvals()
        except Exception as ex:
            LOGGER.exception(ex)

    async def _refresh_approval_messages(self):
        """
        Fetch approvals and update existing approval messages accordingly.
        A message is only edited when the approval changed since the message was last written, because edits
        are rate limited by Telegram and an unchanged message is refused with "message is not modified".
        """
        self._store.prune()
        messages = self._store.all()
        if len(messages) == 0:
            return

        approvals = {x.id: x for x in self._api_client.get_approvals()}

        for message in messages:
            if self._is_filtered_for(message.chat_id, message.identifier):
                continue

            approval = approvals.get(message.approval_id)
            try:
                if approval is None:
                    # Keel deletes an approval after its deadline, so there is nothing to approve anymore
                    await self._edit_approval_message(message, None, None)
                    self._store.remove(message)
                    continue

                signature = approval_signature(approval)
                if signature != message.signature:
                    await self._edit_approval_message(message, approval_to_str(approval),
                                                      self.create_approval_notification_menu(approval))
                    self._store.update(message, signature=signature, failures=0)
                if approval.archived or approval.rejected:
                    # decided, the message shows the outcome and has nothing left to update
                    self._store.remove(message)
            except RetryAfter as ex:
                # Telegram asks to slow down: everything else would fail too, try again at the next run
                LOGGER.warning(f"Telegram rate limit reached, updating approval messages again later: {ex}")
                return
            except Exception as ex:
                self._handle_edit_error(message, ex)

    async def _edit_approval_message(self, message: ApprovalMessage, text: Optional[str],
                                     menu: Optional[InlineKeyboardMarkup]):
        """
        Edits a message of an approval notification
        :param message: the message
        :param text: the new text, None to keep the text and only replace the buttons by "Expired"
        :param menu: the new buttons
        """
        try:
            if text is None:
                keyboard_items = {"Expired": BUTTON_DATA_NOTHING}
                poll_data = poll_button_data(resource_identifier(message.identifier))
                if poll_data != BUTTON_DATA_POLL:
                    # without the identifier in the data, the button could not find it anymore: the message is
                    # forgotten after this edit and its text does not show the identifier
                    keyboard_items[BUTTON_TEXT_POLL] = poll_data
                await self.bot.edit_message_reply_markup(
                    chat_id=message.chat_id,
                    message_id=message.message_id,
                    reply_markup=self._build_inline_keyboard(keyboard_items),
                )
            else:
                await self.bot.edit_message_text(
                    text,
                    chat_id=message.chat_id,
                    message_id=message.message_id,
                    parse_mode="HTML",
                    reply_markup=menu,
                )
        except BadRequest as ex:
            if "message is not modified" not in str(ex).lower():
                raise

    def _handle_edit_error(self, message: ApprovalMessage, ex: Exception):
        """
        Decides what happens with a message that could not be edited: a message that Telegram will never accept
        edits for is forgotten, everything else (timeouts, network errors) is tried again at the next run.
        """
        permanent = isinstance(ex, Forbidden) or (
                isinstance(ex, BadRequest) and any(x in str(ex).lower() for x in PERMANENT_EDIT_ERRORS))
        failures = message.failures + 1
        if permanent or failures >= MAX_EDIT_FAILURES:
            LOGGER.warning(f"Cannot update message {message.message_id} in chat {message.chat_id}, "
                           f"not trying again: {ex}")
            self._store.remove(message)
        else:
            LOGGER.warning(f"Cannot update message {message.message_id} in chat {message.chat_id} "
                           f"(attempt {failures} of {MAX_EDIT_FAILURES}): {ex}")
            self._store.update(message, failures=failures)

    # Keel's own workload: approving an update of it restarts the pod of Keel and the bot

    def _is_self(self, identifier: str) -> bool:
        """
        :param identifier: approval or resource identifier
        :return: True if it is Keel's own workload (keel.self_identifier)
        """
        self_identifier = self._config.KEEL_SELF_IDENTIFIER.value
        if not isinstance(self_identifier, str) or not self_identifier.strip():
            return False
        return resource_identifier(identifier) == self_identifier.strip()

    def _work_in_progress(self) -> List[str]:
        """
        :return: what the bot is doing that a restart would interrupt, f.ex. ["the loki 20.3.0 upgrade", "a poll"]
        """
        work = []
        if self._helm_chart_client is not None:
            # upgrades started from Telegram or automatically, until their install job is done
            for upgrade in self._store.pending_upgrades():
                text = f"the {upgrade.name} {upgrade.version} upgrade"
                if text not in work:
                    work.append(text)
        if self._running_polls > 0:
            work.append("a poll")
        work.extend(self._updates.running_installations())
        return work

    @staticmethod
    def _describe_work(work: List[str]) -> str:
        if len(work) == 1:
            return work[0]
        return ", ".join(work[:-1]) + " and " + work[-1]

    @staticmethod
    def _deferred_text(what: str) -> str:
        verb = "finish" if " and " in what else "finishes"
        return f"Deferred until {what} {verb}"

    async def _defer_button_approval(self, update: Update, approval_id: str, identifier: str,
                                     voter: str) -> Optional[str]:
        """
        Defers the approval of an "Approve" button if it is one of Keel's own workload and the bot has work in
        progress, and replaces the buttons of the message by the deferral and "Approve now anyway"
        :return: the answer to the button press if the approval was deferred, None to approve it now
        """
        if not self._is_self(identifier):
            return None
        work = self._work_in_progress()
        if len(work) == 0:
            return None
        what = self._describe_work(work)
        message = update.effective_message
        self._store.add_deferral(DeferredApproval(
            approval_id=approval_id, identifier=identifier, voter=voter, reason=what,
            chat_id=update.effective_chat.id, message_id=message.message_id, source=DEFERRAL_SOURCE_BUTTON))
        KEEL_APPROVAL_ACTION_COUNTER.labels(action="defer", identifier=identifier).inc()
        try:
            await message.edit_reply_markup(self._build_inline_keyboard({
                self._deferred_text(what): BUTTON_DATA_NOTHING,
                BUTTON_TEXT_APPROVE_ANYWAY: approval_button_data(BUTTON_DATA_APPROVE_FORCE, approval_id),
                "Reject": approval_button_data(BUTTON_DATA_REJECT, approval_id),
            }))
        except Exception as ex:
            LOGGER.warning(f"Cannot show the deferral of {identifier}: {ex}")
        return f"{self._deferred_text(what)}, approving restarts Keel and this bot"

    async def _on_work_finished(self):
        """
        Called when a Helm chart upgrade, a poll or an update installation is done: sends the deferred approvals if
        nothing else runs
        """
        try:
            if len(self._work_in_progress()) == 0:
                await self.process_deferred_approvals()
        except Exception as ex:
            LOGGER.exception(ex)

    async def process_deferred_approvals(self):
        """
        Drops the deferred approvals that were decided, deleted or expired meanwhile, and sends the others to Keel
        if the bot has no work in progress anymore
        """
        deferrals = self._store.deferrals()
        if len(deferrals) == 0:
            return
        approvals = {x.id: x for x in self._api_client.get_approvals()}

        pending = []
        for deferral in deferrals:
            approval = approvals.get(deferral.approval_id)
            reason = None
            if approval is None:
                reason = "the approval expired or was deleted"
            elif approval.rejected:
                reason = "the approval was rejected"
            elif approval.archived or approval.votesReceived >= approval.votesRequired:
                reason = "the approval was approved already"
            if reason is None:
                pending.append(deferral)
            elif self._store.remove_deferral(deferral.approval_id):
                LOGGER.info(f"Dropped the deferred approval of {deferral.identifier}: {reason}")
                await self._report_deferral(deferral, f"Dropped the deferred approval of {deferral.identifier}: "
                                                      f"{reason}.")

        if len(pending) == 0 or len(self._work_in_progress()) > 0:
            return

        sent = False
        for deferral in pending:
            # whoever removes it sends it, so it is sent once also if two runs overlap
            if not self._store.remove_deferral(deferral.approval_id):
                continue
            LOGGER.info(f"Sending the deferred approval of {deferral.identifier}, {deferral.reason} finished")
            # tell first: Keel restarts the pod of the bot right after the approval
            await self._report_deferral(deferral, f"Sending the deferred approval of {deferral.identifier} "
                                                  f"to Keel: {deferral.reason} finished.")
            try:
                self._api_client.approve(deferral.approval_id, deferral.identifier, deferral.voter)
                KEEL_APPROVAL_ACTION_COUNTER.labels(action="approve", identifier=deferral.identifier).inc()
                sent = True
            except Exception as ex:
                LOGGER.exception(ex)
                await self._report_deferral(deferral, f"Sending the deferred approval of {deferral.identifier} "
                                                      f"to Keel failed: {ex}")
        if sent:
            await self._refresh_approval_messages()

    async def _report_deferral(self, deferral: DeferredApproval, text: str):
        """
        Tells what became of a deferred approval: edits the reply to /approve, or replies to the approval
        notification whose button deferred it (its buttons follow the approval)
        """
        try:
            if deferral.source == DEFERRAL_SOURCE_COMMAND:
                try:
                    await self.bot.edit_message_text(text, chat_id=deferral.chat_id, message_id=deferral.message_id)
                    return
                except TelegramError as ex:
                    LOGGER.warning(f"Cannot edit the deferral message, replying instead: {ex}")
            await send_message(self.bot, deferral.chat_id, text, reply_to=deferral.message_id)
        except Exception as ex:
            LOGGER.exception(ex)

    async def _is_offer_running(self, item: Approval) -> Optional[bool]:
        """
        Compares the digest an approval of Keel's own workload offers with the digest of the image Keel runs
        :return: True if Keel runs the offered image already, False if not, None if either digest is unknown
        """
        if self._self_pod is None:
            return None
        new_digest = approval_new_digest(item)
        if new_digest is None:
            return None
        repository = approval_repository(item)
        if repository is not None:
            repositories = {repository}
        else:
            try:
                resource = await asyncio.to_thread(self._api_client.get_resource, resource_identifier(item.identifier))
            except Exception as ex:
                LOGGER.warning(f"Cannot find the images of {item.identifier}: {ex}")
                return None
            if resource is None:
                return None
            repositories = set(map(image_repository, resource.images))
        running = await asyncio.to_thread(self._self_pod.running_digests, repositories)
        if running is None:
            return None
        return new_digest in running

    async def _close_stale_approval(self, item: Approval) -> bool:
        """
        Deletes an approval of Keel's own workload whose image Keel runs already, drops its deferral and marks its
        messages as closed
        :return: True if it was deleted
        """
        try:
            await asyncio.to_thread(self._api_client.delete, item.id, item.identifier, BOT_VOTER)
        except Exception as ex:
            LOGGER.warning(f"Cannot close the approval {item.identifier}, whose image is running already: {ex}")
            return False
        LOGGER.info(f"Closed the approval {item.identifier} ({item.id}), its image is running already")
        KEEL_APPROVAL_ACTION_COUNTER.labels(action="close_stale", identifier=item.identifier).inc()

        deferral = self._store.get_deferral(item.id)
        if deferral is not None and self._store.remove_deferral(item.id):
            await self._report_deferral(deferral, f"Dropped the deferred approval of {item.identifier}: "
                                                  f"Keel runs the offered image already.")
        for message in self._store.all():
            if message.approval_id != item.id:
                continue
            try:
                await self.bot.edit_message_reply_markup(
                    chat_id=message.chat_id, message_id=message.message_id,
                    reply_markup=self._build_inline_keyboard({BUTTON_TEXT_ALREADY_RUNNING: BUTTON_DATA_NOTHING}))
            except Exception as ex:
                LOGGER.warning(f"Cannot mark message {message.message_id} in chat {message.chat_id} as closed: {ex}")
            self._store.remove(message)
        return True

    async def close_stale_self_approvals_once(self):
        """
        Closes stale offers of Keel's own workload once after the start of the bot. Run by the monitor until it
        worked, because Keel may not answer yet when the pod starts.
        """
        if self._stale_check_done:
            return
        await self._close_stale_self_approvals()
        self._stale_check_done = True

    async def _close_stale_self_approvals(self):
        """
        Closes the pending approvals of Keel's own workload whose image Keel runs already, f.ex. because Keel was
        restarted and pulled the same tag before the approval was answered
        """
        if self._self_pod is None:
            return
        approvals = self._api_client.get_approvals(rejected=False, archived=False)
        for item in approvals:
            if self._is_self(item.identifier) and await self._is_offer_running(item) is True:
                await self._close_stale_approval(item)

    def _is_button_press_allowed(self, update: Update) -> bool:
        """
        Same rule as for the bot commands: configured chat and admin user. The user is the one who
        pressed the button (callback_query.from_user); effective_message.from_user is the bot itself.
        """
        chat_id = update.effective_chat.id
        username = update.callback_query.from_user.username
        return str(chat_id) in self._config.TELEGRAM_CHAT_IDS.value \
            and username in self._config.TELEGRAM_ADMIN_USERNAMES.value

    def _is_filtered_for(self, chat_id: str | int, identifier: str) -> bool:
        chat_ids: List[str] = self._config.TELEGRAM_CHAT_IDS.value
        filter_config: List[Dict] = self._config.TELEGRAM_FILTERS.value

        chat_unknown = str(chat_id) not in chat_ids
        filter_doesnt_match = util._is_filtered_for(filter_config, str(chat_id), identifier)

        result = chat_unknown or filter_doesnt_match
        LOGGER.debug(
            f"Filtered identifier '{identifier}' for chat {chat_id} because: chat_unknown: {chat_unknown}, filter_doesnt_match: {filter_doesnt_match}, result: {result}")

        return result
