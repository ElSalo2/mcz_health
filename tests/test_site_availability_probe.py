"""Тесты быстрого сторожа доступности сайта."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.domain.enums import FeedType, IssueCategory
from app.infrastructure.database.unit_of_work import UnitOfWork
from app.infrastructure.http.client import HttpResponse
from app.services.monitoring.issue_registry import IssueRegistry
from app.services.monitoring.site_availability_probe import SiteAvailabilityProbe


def _settings(urls: str = "https://mczgold.ru/,https://mczgold.ru/catalog/") -> MagicMock:
    settings = MagicMock()
    settings.site_probe_urls = urls
    settings.site_probe_url_list = [u.strip() for u in urls.split(",") if u.strip()]
    settings.site_probe_interval_seconds = 120
    return settings


def _response(
    url: str,
    *,
    status: int | None,
    error: str | None = None,
    content: bytes | None = None,
) -> HttpResponse:
    return HttpResponse(
        url=url,
        status_code=status,
        content_type="text/html",
        content_length=None,
        content=content,
        error=error,
    )


@pytest.mark.asyncio
async def test_probe_alerts_on_503(session_factory) -> None:
    settings = _settings("https://mczgold.ru/")
    http = MagicMock()
    http.get_bytes = AsyncMock(return_value=_response("https://mczgold.ru/", status=503))
    notifications = MagicMock()
    notifications.notify_new_issues = AsyncMock()

    probe = SiteAvailabilityProbe(settings, http, session_factory, notifications)
    await probe.run_once()

    notifications.notify_new_issues.assert_awaited_once()
    issue = notifications.notify_new_issues.await_args.args[0][0]
    assert issue.message_key == "SITE_UNAVAILABLE"
    assert issue.context["status"] == 503

    fingerprint = IssueRegistry.build_fingerprint(
        IssueCategory.URL_UNAVAILABLE,
        FeedType.PRODUCT,
        url="https://mczgold.ru/",
        field="site_probe",
    )
    async with UnitOfWork(session_factory) as uow:
        active = await uow.errors.get_active_by_fingerprint(fingerprint)
        assert active is not None


@pytest.mark.asyncio
async def test_probe_alerts_on_timeout(session_factory) -> None:
    settings = _settings("https://mczgold.ru/")
    http = MagicMock()
    http.get_bytes = AsyncMock(
        return_value=_response("https://mczgold.ru/", status=None, error="ConnectTimeout")
    )
    notifications = MagicMock()
    notifications.notify_new_issues = AsyncMock()

    probe = SiteAvailabilityProbe(settings, http, session_factory, notifications)
    await probe.run_once()

    notifications.notify_new_issues.assert_awaited_once()
    issue = notifications.notify_new_issues.await_args.args[0][0]
    assert issue.context["status"] == "ConnectTimeout"


@pytest.mark.asyncio
async def test_probe_no_alert_on_200(session_factory) -> None:
    settings = _settings("https://mczgold.ru/")
    http = MagicMock()
    http.get_bytes = AsyncMock(return_value=_response("https://mczgold.ru/", status=200))
    notifications = MagicMock()
    notifications.notify_new_issues = AsyncMock()

    probe = SiteAvailabilityProbe(settings, http, session_factory, notifications)
    await probe.run_once()

    notifications.notify_new_issues.assert_not_called()


@pytest.mark.asyncio
async def test_probe_waf_challenge_is_not_failure(session_factory) -> None:
    settings = _settings("https://mczgold.ru/")
    http = MagicMock()
    http.get_bytes = AsyncMock(
        return_value=_response(
            "https://mczgold.ru/",
            status=401,
            content=b'<script src="/__qrator/qauth.js"></script>',
        )
    )
    notifications = MagicMock()
    notifications.notify_new_issues = AsyncMock()

    probe = SiteAvailabilityProbe(settings, http, session_factory, notifications)
    await probe.run_once()

    notifications.notify_new_issues.assert_not_called()


@pytest.mark.asyncio
async def test_probe_dedup_second_failure(session_factory) -> None:
    settings = _settings("https://mczgold.ru/")
    http = MagicMock()
    http.get_bytes = AsyncMock(return_value=_response("https://mczgold.ru/", status=500))
    notifications = MagicMock()
    notifications.notify_new_issues = AsyncMock()

    probe = SiteAvailabilityProbe(settings, http, session_factory, notifications)
    await probe.run_once()
    # mark as notified like notify_new_issues would
    fingerprint = IssueRegistry.build_fingerprint(
        IssueCategory.URL_UNAVAILABLE,
        FeedType.PRODUCT,
        url="https://mczgold.ru/",
        field="site_probe",
    )
    async with UnitOfWork(session_factory) as uow:
        await uow.errors.mark_notified(fingerprint)

    notifications.notify_new_issues.reset_mock()
    await probe.run_once()
    notifications.notify_new_issues.assert_not_called()


@pytest.mark.asyncio
async def test_probe_clears_when_recovered(session_factory) -> None:
    settings = _settings("https://mczgold.ru/")
    http = MagicMock()
    notifications = MagicMock()
    notifications.notify_new_issues = AsyncMock()
    probe = SiteAvailabilityProbe(settings, http, session_factory, notifications)

    http.get_bytes = AsyncMock(return_value=_response("https://mczgold.ru/", status=503))
    await probe.run_once()

    fingerprint = IssueRegistry.build_fingerprint(
        IssueCategory.URL_UNAVAILABLE,
        FeedType.PRODUCT,
        url="https://mczgold.ru/",
        field="site_probe",
    )
    async with UnitOfWork(session_factory) as uow:
        assert await uow.errors.get_active_by_fingerprint(fingerprint) is not None

    http.get_bytes = AsyncMock(return_value=_response("https://mczgold.ru/", status=200))
    await probe.run_once()

    async with UnitOfWork(session_factory) as uow:
        assert await uow.errors.get_active_by_fingerprint(fingerprint) is None
