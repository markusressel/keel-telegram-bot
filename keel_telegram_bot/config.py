import logging
import re

import voluptuous
from container_app_conf import ConfigBase
from container_app_conf.entry.bool import BoolConfigEntry
from container_app_conf.entry.dict import DictConfigEntry
from container_app_conf.entry.int import IntConfigEntry
from container_app_conf.entry.list import ListConfigEntry
from container_app_conf.entry.string import StringConfigEntry
from container_app_conf.entry.timedelta import TimeDeltaConfigEntry
from container_app_conf.source.env_source import EnvSource
from container_app_conf.source.toml_source import TomlSource
from container_app_conf.source.yaml_source import YamlSource
from voluptuous import Schema

from keel_telegram_bot.helm.version import AUTO_UPGRADE_LEVELS

NODE_MAIN = "keel-telegram-bot"

NODE_TELEGRAM = "telegram"

NODE_KEEL = "keel"
NODE_HOST = "host"
NODE_WEBHOOK = "webhook"

NODE_FILTERS = "filters"

NODE_HELM_CHARTS = "helm_charts"

NODE_UPDATES = "updates"
NODE_HOME_ASSISTANT = "home_assistant"
NODE_BUSY_BAR = "busy_bar"

NODE_STATS = "stats"
NODE_ENABLED = "enabled"
NODE_PORT = "port"


class Config(ConfigBase):

    def __new__(cls, *args, **kwargs):
        yaml_source = YamlSource(NODE_MAIN)
        toml_source = TomlSource(NODE_MAIN)
        data_sources = [
            EnvSource(),
            yaml_source,
            toml_source
        ]
        return super(Config, cls).__new__(cls, data_sources=data_sources)

    LOG_LEVEL = StringConfigEntry(
        description="Log level",
        key_path=[
            NODE_MAIN,
            "log_level"
        ],
        regex=re.compile(f"{'|'.join(logging._nameToLevel.keys())}", flags=re.IGNORECASE),
        default="WARNING",
    )

    TELEGRAM_BOT_TOKEN = StringConfigEntry(
        description="The telegram bot token to use",
        key_path=[
            NODE_MAIN,
            NODE_TELEGRAM,
            "bot_token"
        ],
        example="123456:ABC-DEF1234ghIkl-zyx57W2v1u123ew11",
        secret=True,
        required=True
    )

    DATABASE_URL = StringConfigEntry(
        description="SQLAlchemy URL of the database that keeps the state of the bot (approval messages, announced "
                    "approvals, running helm chart upgrades). SQLite file or PostgreSQL, "
                    "e.g. postgresql://user:password@host:5432/keel_bot. The schema is created and updated "
                    "automatically.",
        key_path=[
            NODE_MAIN,
            "database",
            "url"
        ],
        default="sqlite:///keel-telegram-bot.db",
        example="postgresql://keel:secret@postgres.postgres:5432/keel_telegram_bot",
        secret=True,
        required=True,
    )

    TELEGRAM_ADMIN_USERNAMES = ListConfigEntry(
        item_type=StringConfigEntry,
        key_path=[
            NODE_MAIN,
            NODE_TELEGRAM,
            "admin_usernames"
        ],
        required=True,
        example=[
            "myadminuser",
            "myotheradminuser"
        ]
    )

    TELEGRAM_CHAT_IDS = ListConfigEntry(
        item_type=StringConfigEntry,
        key_path=[
            NODE_MAIN,
            NODE_TELEGRAM,
            "chat_ids"
        ],
        required=True,
        example=[
            12345678,
            87654321
        ]
    )

    KEEL_HOST = StringConfigEntry(
        description="Hostname of the keel HTTP endpoint",
        key_path=[
            NODE_MAIN,
            NODE_KEEL,
            NODE_HOST
        ],
        default="localhost",
        required=True
    )

    KEEL_PORT = IntConfigEntry(
        description="Port of the keel HTTP endpoint",
        key_path=[
            NODE_MAIN,
            NODE_KEEL,
            NODE_PORT
        ],
        default=9300,
        required=True
    )

    KEEL_SSL = BoolConfigEntry(
        description="Whether to use HTTPS or not",
        key_path=[
            NODE_MAIN,
            NODE_KEEL,
            "ssl"
        ],
        default=True
    )

    KEEL_USER = StringConfigEntry(
        description="Keel basic auth username",
        key_path=[
            NODE_MAIN,
            NODE_KEEL,
            "username"
        ],
        required=True
    )

    KEEL_PASSWORD = StringConfigEntry(
        description="Keel basic auth password",
        key_path=[
            NODE_MAIN,
            NODE_KEEL,
            "password"
        ],
        required=True,
        secret=True
    )

    KEEL_SELF_IDENTIFIER = StringConfigEntry(
        description="Resource identifier of Keel's own workload (\"<kind>/<namespace>/<name>\"), whose pod the "
                    "bot runs in. Approving an update of it restarts Keel and the bot, so such an approval waits "
                    "until running Helm chart upgrades and polls are done, and an offer of the image that is "
                    "running already is closed. Empty to turn both off.",
        key_path=[
            NODE_MAIN,
            NODE_KEEL,
            "self_identifier"
        ],
        default="deployment/keel/keel",
        example="deployment/keel/keel",
        required=False,
    )

    MONITOR_INTERVAL = TimeDeltaConfigEntry(
        description="Interval to check for new pending approvals",
        key_path=[
            NODE_MAIN,
            "monitor",
            "interval"
        ],
        default="1m",
        required=True,
    )

    TELEGRAM_FILTERS = ListConfigEntry(
        description="Per chat-id filter to apply to the list of approvals",
        key_path=[
            NODE_MAIN,
            NODE_TELEGRAM,
            NODE_FILTERS,
        ],
        item_type=DictConfigEntry,
        item_args={
            "schema": Schema({
                voluptuous.Required('chat_id'): str,
                voluptuous.Required('identifier'): str,
            })
        },
        default=None,
    )

    HELM_CHARTS_ENABLED = BoolConfigEntry(
        description="Whether to check HelmChart objects of the k3s helm-controller for new chart versions.",
        key_path=[
            NODE_MAIN,
            NODE_HELM_CHARTS,
            NODE_ENABLED
        ],
        default=False
    )

    HELM_CHARTS_INTERVAL = TimeDeltaConfigEntry(
        description="Interval to check for new helm chart versions",
        key_path=[
            NODE_MAIN,
            NODE_HELM_CHARTS,
            "interval"
        ],
        default="24h",
        required=True,
    )

    HELM_CHARTS_NAMESPACE = StringConfigEntry(
        description="Namespace of the HelmChart objects",
        key_path=[
            NODE_MAIN,
            NODE_HELM_CHARTS,
            "namespace"
        ],
        default="kube-system",
        required=True,
    )

    HELM_CHARTS_ALLOW = ListConfigEntry(
        description="Names of HelmCharts to check, all if empty",
        item_type=StringConfigEntry,
        key_path=[
            NODE_MAIN,
            NODE_HELM_CHARTS,
            "allow"
        ],
        default=[],
        example=[
            "loki",
            "alloy"
        ]
    )

    HELM_CHARTS_DENY = ListConfigEntry(
        description="Names of HelmCharts to never check",
        item_type=StringConfigEntry,
        key_path=[
            NODE_MAIN,
            NODE_HELM_CHARTS,
            "deny"
        ],
        default=[],
        example=[
            "prometheus"
        ]
    )

    HELM_CHARTS_NOTIFY_ONLY = ListConfigEntry(
        description="Names of HelmCharts whose updates are only announced, without an upgrade button",
        item_type=StringConfigEntry,
        key_path=[
            NODE_MAIN,
            NODE_HELM_CHARTS,
            "notify_only"
        ],
        default=[],
        example=[
            "traefik"
        ]
    )

    HELM_CHARTS_AUTO_UPGRADE = ListConfigEntry(
        description="Update levels that are upgraded automatically, without pressing \"Upgrade\": "
                    "\"minor\" and/or \"patch\", relative to the current version. Major updates are never "
                    "upgraded automatically, \"major\" is rejected. Empty: every upgrade needs a button press",
        item_type=StringConfigEntry,
        item_args={"regex": f"^({'|'.join(AUTO_UPGRADE_LEVELS)})$"},
        key_path=[
            NODE_MAIN,
            NODE_HELM_CHARTS,
            "auto_upgrade"
        ],
        default=[],
        example=[
            "minor",
            "patch"
        ]
    )

    HELM_CHARTS_AUTO_UPGRADE_EXCLUDE = ListConfigEntry(
        description="Names of HelmCharts that are never upgraded automatically, their updates are announced "
                    "with an \"Upgrade\" button",
        item_type=StringConfigEntry,
        key_path=[
            NODE_MAIN,
            NODE_HELM_CHARTS,
            "auto_upgrade_exclude"
        ],
        default=[],
        example=[
            "loki"
        ]
    )

    HELM_CHARTS_STATE_PATH = StringConfigEntry(
        description="File to remember announced, ignored and failed chart versions in",
        key_path=[
            NODE_MAIN,
            NODE_HELM_CHARTS,
            "state_path"
        ],
        default="helm-chart-state.json",
        required=True,
    )

    HELM_CHARTS_JOB_TIMEOUT = TimeDeltaConfigEntry(
        description="Maximum time to wait for the helm-controller install job after an upgrade",
        key_path=[
            NODE_MAIN,
            NODE_HELM_CHARTS,
            "job_timeout"
        ],
        default="10m",
        required=True,
    )

    HOME_ASSISTANT_ENABLED = BoolConfigEntry(
        description="Whether to announce the update entities of Home Assistant and install them from Telegram",
        key_path=[NODE_MAIN, NODE_UPDATES, NODE_HOME_ASSISTANT, NODE_ENABLED],
        default=False
    )

    HOME_ASSISTANT_URL = StringConfigEntry(
        description="Base URL of Home Assistant",
        key_path=[NODE_MAIN, NODE_UPDATES, NODE_HOME_ASSISTANT, "url"],
        default=None,
        example="http://home-assistant.home-assistant:8123",
    )

    HOME_ASSISTANT_TOKEN = StringConfigEntry(
        description="Long-lived access token of a Home Assistant user that may call the update services",
        key_path=[NODE_MAIN, NODE_UPDATES, NODE_HOME_ASSISTANT, "token"],
        default=None,
        secret=True,
    )

    HOME_ASSISTANT_INTERVAL = TimeDeltaConfigEntry(
        description="Interval to check the update entities",
        key_path=[NODE_MAIN, NODE_UPDATES, NODE_HOME_ASSISTANT, "interval"],
        default="1h",
        required=True,
    )

    HOME_ASSISTANT_INCLUDE = ListConfigEntry(
        description="Entity ids to announce, shell patterns, all update entities if empty",
        item_type=StringConfigEntry,
        key_path=[NODE_MAIN, NODE_UPDATES, NODE_HOME_ASSISTANT, "include"],
        default=[],
        example=["update.*_firmware"]
    )

    HOME_ASSISTANT_EXCLUDE = ListConfigEntry(
        description="Entity ids to never announce, shell patterns",
        item_type=StringConfigEntry,
        key_path=[NODE_MAIN, NODE_UPDATES, NODE_HOME_ASSISTANT, "exclude"],
        default=[],
        example=["update.home_assistant_*"]
    )

    HOME_ASSISTANT_CONFIRM = ListConfigEntry(
        description="Entity ids whose \"Install\" asks for a confirmation first, shell patterns",
        item_type=StringConfigEntry,
        key_path=[NODE_MAIN, NODE_UPDATES, NODE_HOME_ASSISTANT, "confirm"],
        default=[],
        example=["update.*_firmware"]
    )

    HOME_ASSISTANT_INSTALL_TIMEOUT = TimeDeltaConfigEntry(
        description="Maximum time an installation may take",
        key_path=[NODE_MAIN, NODE_UPDATES, NODE_HOME_ASSISTANT, "install_timeout"],
        default="30m",
        required=True,
    )

    BUSY_BAR_ENABLED = BoolConfigEntry(
        description="Whether to announce new firmware releases of a BUSY Bar and install them from Telegram",
        key_path=[NODE_MAIN, NODE_UPDATES, NODE_BUSY_BAR, NODE_ENABLED],
        default=False
    )

    BUSY_BAR_ADDRESS = StringConfigEntry(
        description="Host name or address of the BUSY Bar",
        key_path=[NODE_MAIN, NODE_UPDATES, NODE_BUSY_BAR, "address"],
        default=None,
        example="192.168.5.109",
    )

    BUSY_BAR_TOKEN = StringConfigEntry(
        description="API key of the BUSY Bar (X-API-Token)",
        key_path=[NODE_MAIN, NODE_UPDATES, NODE_BUSY_BAR, "token"],
        default=None,
        secret=True,
    )

    BUSY_BAR_INTERVAL = TimeDeltaConfigEntry(
        description="Interval to check for a new firmware release",
        key_path=[NODE_MAIN, NODE_UPDATES, NODE_BUSY_BAR, "interval"],
        default="6h",
        required=True,
    )

    BUSY_BAR_INSTALL_TIMEOUT = TimeDeltaConfigEntry(
        description="Maximum time from the upload of the firmware until the BUSY Bar reports the new version",
        key_path=[NODE_MAIN, NODE_UPDATES, NODE_BUSY_BAR, "install_timeout"],
        default="15m",
        required=True,
    )

    STATS_ENABLED = BoolConfigEntry(
        description="Whether to enable prometheus statistics or not.",
        key_path=[
            NODE_MAIN,
            NODE_STATS,
            NODE_ENABLED
        ],
        default=True
    )

    STATS_PORT = IntConfigEntry(
        description="The port to expose statistics on.",
        key_path=[
            NODE_MAIN,
            NODE_STATS,
            NODE_PORT
        ],
        default=8000
    )
