import logging
import time

from keel_telegram_bot.bot.updates import UpdateNotifier
from keel_telegram_bot.monitoring import RegularIntervalWorker
from keel_telegram_bot.stats import WATCHER_TIME
from keel_telegram_bot.updates import UpdateSource

LOGGER = logging.getLogger(__name__)


class UpdateSourceMonitor(RegularIntervalWorker):
    """
    Regularly checks one update source and announces its pending updates
    """

    def __init__(self, source: UpdateSource, notifier: UpdateNotifier):
        super().__init__(source.interval.total_seconds())
        self._source = source
        self._notifier = notifier
        self._timer = WATCHER_TIME.labels(type=f"update_{source.name}")

    async def _run(self):
        """
        Called repeatedly
        """
        start = time.monotonic()
        try:
            items = await self._source.check()
            announced = await self._notifier.on_check_results(self._source, items)
        finally:
            self._timer.observe(time.monotonic() - start)
        LOGGER.debug(f"Checked update source '{self._source.name}': {len(items)} pending, "
                     f"{len(announced)} announced")
