from typing import List

from prometheus_client import Summary, Counter
from prometheus_client.metrics import MetricWrapperBase

from keel_telegram_bot.const import *

COMMAND_TIME = Summary('command_processing_seconds', 'Time spent in a command handler', ['command'])
COMMAND_TIME_START = COMMAND_TIME.labels(command=COMMAND_START)
COMMAND_TIME_LIST_RESOURCES = COMMAND_TIME.labels(command=COMMAND_LIST_RESOURCES[0])
COMMAND_TIME_LIST_TRACKED = COMMAND_TIME.labels(command=COMMAND_LIST_TRACKED[0])
COMMAND_TIME_LIST_APPROVALS = COMMAND_TIME.labels(command=COMMAND_LIST_APPROVALS[0])
COMMAND_TIME_UPDATE = COMMAND_TIME.labels(command=COMMAND_UPDATE[0])
COMMAND_TIME_POLL = COMMAND_TIME.labels(command=COMMAND_POLL[0])
COMMAND_TIME_APPROVE = COMMAND_TIME.labels(command=COMMAND_APPROVE[0])
COMMAND_TIME_REJECT = COMMAND_TIME.labels(command=COMMAND_REJECT[0])
COMMAND_TIME_DELETE = COMMAND_TIME.labels(command=COMMAND_DELETE[0])
COMMAND_TIME_STATS = COMMAND_TIME.labels(command=COMMAND_STATS)
COMMAND_TIME_LIST_HELM_CHARTS = COMMAND_TIME.labels(command=COMMAND_LIST_HELM_CHARTS[0])
COMMAND_TIME_CHECK_HELM_CHARTS = COMMAND_TIME.labels(command=COMMAND_CHECK_HELM_CHARTS[0])

WATCHER_TIME = Summary('watcher_processing_seconds', 'Time spent in a watcher', ['type'])
APPROVAL_WATCHER_TIME = WATCHER_TIME.labels(type="approval")
HELM_CHART_WATCHER_TIME = WATCHER_TIME.labels(type="helm_chart")
# update sources use the label "update_<source name>"

NEW_PENDING_APPROVAL_COUNTER = Counter('keel_new_pending_approval',
                                       'Counts new pending approvals recognized by this bot')

REST_TIME = Summary('rest_endpoint_processing_seconds', 'Time spent in a rest command handler', ['endpoint'])
REST_TIME_WEBHOOK = REST_TIME.labels(endpoint=ENDPOINT_WEBHOOK)

KEEL_NOTIFICATION_COUNTER = Counter('keel_notifications', 'Counts notifications received from keel')
KEEL_APPROVAL_ACTION_COUNTER = Counter('keel_approval_action_counter',
                                       'Counts approval notificaion actions', ['action', 'identifier'])
KEEL_POLL_COUNTER = Counter('keel_poll', 'Counts on-demand registry polls requested from Telegram', ['source'])
HELM_CHART_UPDATE_COUNTER = Counter('helm_chart_update', 'Counts helm chart update notifications sent by this bot')
HELM_CHART_ACTION_COUNTER = Counter('helm_chart_action_counter',
                                    'Counts helm chart notification actions', ['action', 'name'])
UPDATE_SOURCE_NOTIFICATION_COUNTER = Counter('update_source_notification',
                                            'Counts update notifications of the update sources', ['source'])
UPDATE_SOURCE_ACTION_COUNTER = Counter('update_source_action_counter',
                                      'Counts actions on update notifications', ['action', 'source'])


def get_metrics() -> List:
    entries = set()
    for name, obj in globals().items():
        if isinstance(obj, MetricWrapperBase):
            entries.add(obj)

    return list(entries)


def format_metrics() -> str:
    def format_sample(sample):
        result = "  "
        if len(sample[0]) > 0:
            result += str(sample[0])
        if len(sample[1]) > 0:
            result += str(sample[1])

        if len(result) > 0:
            result += " "
        result += str(sample[2])

        return result

    def format_samples(samples):
        return "\n".join(list(map(format_sample, samples)))

    def format_metric(metric):
        name = metric._name
        samples = list(metric._samples())
        samples_text = format_samples(samples)

        return "{}:\n{}".format(name, samples_text)

    return "\n\n".join(map(format_metric, get_metrics()))
