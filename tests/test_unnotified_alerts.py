"""Тесты досылки алертов и пометки non-alert как notified."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.domain.entities.issue import Issue
from app.domain.enums import FeedType, IssueCategory, Severity
from app.infrastructure.database.unit_of_work import UnitOfWork
from app.services.monitoring.alert_policy import should_alert_issue
from app.services.monitoring.issue_registry import IssueRegistry
from app.services.notification_service import NotificationService


def _store_missing_photo(*, fingerprint: str = "fp-store-photo") -> Issue:
    return Issue(
        fingerprint=fingerprint,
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


def _category_empty(*, fingerprint: str = "fp-empty-cat") -> Issue:
    return Issue(
        fingerprint=fingerprint,
        severity=Severity.WARNING,
        category=IssueCategory.EMPTY_CATEGORY,
        feed_type=FeedType.PRODUCT,
        message_key="CATEGORY_EMPTY",
        context={
            "id": "001",
            "name": "Категория",
            "reason": "Категория существует в дереве, но не связана ни с одним товаром.",
            "message_key": "CATEGORY_EMPTY",
        },
    )


@pytest.mark.asyncio
async def test_registry_marks_non_alert_as_notified(session_factory) -> None:
    issue = _category_empty()
    assert not should_alert_issue(issue)

    async with UnitOfWork(session_factory) as uow:
        registry = IssueRegistry(uow.errors)
        opened = await registry.update(FeedType.PRODUCT, [issue])
        assert len(opened.new_issues) == 1
        active = await uow.errors.get_active_by_fingerprint(issue.fingerprint)
        assert active is not None
        assert active.notified is True


@pytest.mark.asyncio
async def test_registry_keeps_alertable_unnotified(session_factory) -> None:
    issue = _store_missing_photo()
    assert should_alert_issue(issue)

    async with UnitOfWork(session_factory) as uow:
        registry = IssueRegistry(uow.errors)
        opened = await registry.update(FeedType.STORE, [issue])
        assert len(opened.new_issues) == 1
        active = await uow.errors.get_active_by_fingerprint(issue.fingerprint)
        assert active is not None
        assert active.notified is False


@pytest.mark.asyncio
async def test_notify_unnotified_sends_and_marks(session_factory) -> None:
    issue = _store_missing_photo()
    async with UnitOfWork(session_factory) as uow:
        await uow.errors.upsert_active_error(issue, notified=False)

    bot = MagicMock()
    settings = MagicMock()
    settings.min_product_price_warning = 1000
    settings.get_feed_url = MagicMock(return_value="https://example.com/feed.xml")

    service = NotificationService(bot, settings, session_factory=session_factory)
    service.notify_all_active_users = AsyncMock()

    await service.notify_unnotified_active_errors(FeedType.STORE)

    service.notify_all_active_users.assert_awaited()
    async with UnitOfWork(session_factory) as uow:
        active = await uow.errors.get_active_by_fingerprint(issue.fingerprint)
        assert active is not None
        assert active.notified is True


@pytest.mark.asyncio
async def test_notify_unnotified_marks_non_alert_without_send(session_factory) -> None:
    issue = _category_empty()
    async with UnitOfWork(session_factory) as uow:
        await uow.errors.upsert_active_error(issue, notified=False)

    bot = MagicMock()
    settings = MagicMock()
    service = NotificationService(bot, settings, session_factory=session_factory)
    service.notify_all_active_users = AsyncMock()

    await service.notify_unnotified_active_errors(FeedType.PRODUCT)

    service.notify_all_active_users.assert_not_called()
    async with UnitOfWork(session_factory) as uow:
        active = await uow.errors.get_active_by_fingerprint(issue.fingerprint)
        assert active is not None
        assert active.notified is True


@pytest.mark.asyncio
async def test_get_unnotified_errors(session_factory) -> None:
    alertable = _store_missing_photo(fingerprint="fp-a")
    other = _store_missing_photo(fingerprint="fp-b")
    async with UnitOfWork(session_factory) as uow:
        await uow.errors.upsert_active_error(alertable, notified=False)
        await uow.errors.upsert_active_error(other, notified=True)
        pending = await uow.errors.get_unnotified_errors(FeedType.STORE)
        assert [e.fingerprint for e in pending] == ["fp-a"]
