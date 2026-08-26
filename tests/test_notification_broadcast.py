"""Тесты устойчивости массовой рассылки уведомлений."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiogram.exceptions import TelegramForbiddenError

from app.domain.entities.user import User
from app.domain.enums import UserStatus
from app.infrastructure.database.unit_of_work import UnitOfWork
from app.services.notification_service import NotificationService


def _user(*, telegram_id: int, username: str) -> User:
    return User(
        id=telegram_id,
        phone="",
        telegram_id=telegram_id,
        first_name=username,
        last_name=None,
        username=username,
        status=UserStatus.ACTIVE,
    )


@pytest.mark.asyncio
async def test_notify_all_active_users_skips_blocked_and_continues() -> None:
    users = [
        _user(telegram_id=1, username="alice"),
        _user(telegram_id=2, username="blocked"),
        _user(telegram_id=3, username="bob"),
    ]

    bot = MagicMock()
    bot.send_message = AsyncMock(
        side_effect=[
            None,
            TelegramForbiddenError(method=MagicMock(), message="Forbidden: bot was blocked by the user"),
            None,
        ]
    )

    mock_uow = MagicMock()
    mock_uow.users.list_active = AsyncMock(return_value=users)

    with patch("app.services.notification_service.UnitOfWork") as mock_uow_cls:
        mock_uow_cls.return_value.__aenter__ = AsyncMock(return_value=mock_uow)
        mock_uow_cls.return_value.__aexit__ = AsyncMock(return_value=None)

        service = NotificationService(bot, MagicMock(), session_factory=MagicMock())
        delivered = await service.notify_all_active_users("test alert")

    assert delivered == 2
    assert bot.send_message.await_count == 3


@pytest.mark.asyncio
async def test_notify_new_issues_marks_notified_if_at_least_one_user_received(session_factory) -> None:
    from app.domain.entities.issue import Issue
    from app.domain.enums import FeedType, IssueCategory, Severity

    issue = Issue(
        fingerprint="fp-broadcast-1",
        severity=Severity.CRITICAL,
        category=IssueCategory.MISSING_FIELD,
        feed_type=FeedType.STORE,
        message_key="STORE_MISSING_PHOTO",
        object_id="company-1",
        object_name="Магазин",
        context={
            "id": "company-1",
            "company_id": "company-1",
            "name": "Магазин",
            "address": "Адрес",
            "field": "photo",
            "message_key": "STORE_MISSING_PHOTO",
        },
    )

    async with UnitOfWork(session_factory) as uow:
        await uow.errors.upsert_active_error(issue, notified=False)

    bot = MagicMock()
    settings = MagicMock()
    settings.min_product_price_warning = 1000
    settings.get_feed_url = MagicMock(return_value="https://example.com/feed.xml")

    service = NotificationService(bot, settings, session_factory=session_factory)
    service.notify_all_active_users = AsyncMock(return_value=1)

    await service.notify_new_issues([issue])

    async with UnitOfWork(session_factory) as uow:
        active = await uow.errors.get_active_by_fingerprint(issue.fingerprint)
        assert active is not None
        assert active.notified is True


@pytest.mark.asyncio
async def test_notify_new_issues_does_not_mark_if_nobody_received(session_factory) -> None:
    from app.domain.entities.issue import Issue
    from app.domain.enums import FeedType, IssueCategory, Severity

    issue = Issue(
        fingerprint="fp-broadcast-2",
        severity=Severity.CRITICAL,
        category=IssueCategory.MISSING_FIELD,
        feed_type=FeedType.STORE,
        message_key="STORE_MISSING_PHOTO",
        object_id="company-2",
        object_name="Магазин",
        context={
            "id": "company-2",
            "company_id": "company-2",
            "name": "Магазин",
            "address": "Адрес",
            "field": "photo",
            "message_key": "STORE_MISSING_PHOTO",
        },
    )

    async with UnitOfWork(session_factory) as uow:
        await uow.errors.upsert_active_error(issue, notified=False)

    bot = MagicMock()
    settings = MagicMock()
    settings.min_product_price_warning = 1000
    settings.get_feed_url = MagicMock(return_value="https://example.com/feed.xml")

    service = NotificationService(bot, settings, session_factory=session_factory)
    service.notify_all_active_users = AsyncMock(return_value=0)

    await service.notify_new_issues([issue])

    async with UnitOfWork(session_factory) as uow:
        active = await uow.errors.get_active_by_fingerprint(issue.fingerprint)
        assert active is not None
        assert active.notified is False
