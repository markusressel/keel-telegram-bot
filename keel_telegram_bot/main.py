import asyncio
import logging
import os
import sys
from typing import List

from container_app_conf.formatter.toml import TomlFormatter
from prometheus_client import start_http_server

from keel_telegram_bot.bot import KeelTelegramBot
from keel_telegram_bot.client.api_client import KeelApiClient
from keel_telegram_bot.client.self_pod import SelfPodClient
from keel_telegram_bot.config import Config
from keel_telegram_bot.db import Store
from keel_telegram_bot.helm.checker import HelmChartUpdateChecker
from keel_telegram_bot.helm.client import HelmChartClient
from keel_telegram_bot.helm.state import HelmChartState
from keel_telegram_bot.monitoring.helm_chart_monitor import HelmChartMonitor
from keel_telegram_bot.monitoring.monitor import Monitor
from keel_telegram_bot.monitoring.update_source_monitor import UpdateSourceMonitor
from keel_telegram_bot.updates import UpdateSource
from keel_telegram_bot.updates.busy_bar import BusyBarUpdateSource
from keel_telegram_bot.updates.home_assistant import HomeAssistantUpdateSource
from keel_telegram_bot.webserver import WebsocketServer

parent_dir = os.path.abspath(os.path.join(os.path.abspath(__file__), "..", ".."))
sys.path.append(parent_dir)

logging.basicConfig(format='%(asctime)s - %(name)s - %(levelname)s - %(message)s')
LOGGER = logging.getLogger(__name__)


def main():
    config = Config()

    log_level = logging._nameToLevel.get(str(config.LOG_LEVEL.value).upper(), config.LOG_LEVEL.default)
    logging.getLogger("keel_telegram_bot").setLevel(log_level)

    LOGGER.debug("Config:\n{}".format(config.print(TomlFormatter())))

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    # start prometheus server
    if config.STATS_ENABLED.value:
        start_http_server(config.STATS_PORT.value)

    api_client = KeelApiClient(
        config.KEEL_HOST.value,
        config.KEEL_PORT.value,
        config.KEEL_SSL.value,
        config.KEEL_USER.value,
        config.KEEL_PASSWORD.value,
    )

    helm_chart_client = None
    helm_chart_checker = None
    helm_chart_state = None
    if config.HELM_CHARTS_ENABLED.value:
        helm_chart_client = HelmChartClient(config.HELM_CHARTS_NAMESPACE.value)
        helm_chart_checker = HelmChartUpdateChecker(
            helm_chart_client,
            allow=config.HELM_CHARTS_ALLOW.value,
            deny=config.HELM_CHARTS_DENY.value,
        )
        helm_chart_state = HelmChartState(config.HELM_CHARTS_STATE_PATH.value)

    store = Store(config.DATABASE_URL.value)

    # the pod of Keel and the bot, to tell which image Keel runs (keel.self_identifier)
    self_pod = SelfPodClient() if config.KEEL_SELF_IDENTIFIER.value else None

    # other things with updates to announce and install, see keel_telegram_bot.updates
    update_sources: List[UpdateSource] = []
    if config.HOME_ASSISTANT_ENABLED.value:
        update_sources.append(HomeAssistantUpdateSource(
            url=config.HOME_ASSISTANT_URL.value,
            token=config.HOME_ASSISTANT_TOKEN.value,
            interval=config.HOME_ASSISTANT_INTERVAL.value,
            include=config.HOME_ASSISTANT_INCLUDE.value,
            exclude=config.HOME_ASSISTANT_EXCLUDE.value,
            confirm=config.HOME_ASSISTANT_CONFIRM.value,
            install_timeout=config.HOME_ASSISTANT_INSTALL_TIMEOUT.value,
        ))
    if config.BUSY_BAR_ENABLED.value:
        update_sources.append(BusyBarUpdateSource(
            address=config.BUSY_BAR_ADDRESS.value,
            token=config.BUSY_BAR_TOKEN.value,
            interval=config.BUSY_BAR_INTERVAL.value,
            install_timeout=config.BUSY_BAR_INSTALL_TIMEOUT.value,
        ))

    bot = KeelTelegramBot(config, api_client, helm_chart_client, helm_chart_checker, helm_chart_state, store,
                          self_pod, update_sources)
    monitor = Monitor(config, api_client, bot, store)
    server = WebsocketServer(config, bot)

    monitors = [monitor]
    if helm_chart_checker is not None:
        monitors.append(HelmChartMonitor(config, helm_chart_checker, bot))
    for source in bot.updates.sources:
        monitors.append(UpdateSourceMonitor(source, bot.updates))

    async def start_bot_and_monitors():
        # the monitors send Telegram messages, so the bot has to be started first
        await bot.start()
        await asyncio.gather(*[x.start() for x in monitors])

    workers = [
        start_bot_and_monitors(),
        server.start(),
    ]

    tasks = asyncio.gather(*workers)

    loop.run_until_complete(tasks)
    loop.run_forever()

    # monitor.stop()
    # bot.stop()


if __name__ == '__main__':
    main()
