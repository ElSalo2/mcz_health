"""Тесты настройки логирования."""

from __future__ import annotations

import logging

from app.core.logging import NOISY_LOGGER_NAMES, setup_logging


def test_setup_logging_suppresses_noisy_third_party_loggers() -> None:
    setup_logging("INFO")

    for logger_name in NOISY_LOGGER_NAMES:
        assert logging.getLogger(logger_name).level == logging.WARNING

    assert logging.getLogger("app.services.notification_service").level == logging.NOTSET
