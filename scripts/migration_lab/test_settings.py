"""Loaded only in the disposable test archive."""

from lab_settings import *  # noqa: F403

# Source deletion tests exercise both native directory prefixes. Audit assertions
# need the application logger enabled, while the harness blocks network syslog.
SOURCE_DOWNLOAD_DIRECTORY_PREFIX = True
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "handlers": {"null": {"class": "logging.NullHandler"}},
    "root": {"handlers": ["null"]},
}
