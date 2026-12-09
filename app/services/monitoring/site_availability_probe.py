"""Быстрая проверка доступности ключевых страниц сайта."""

from __future__ import annotations

import asyncio
import logging
from contextlib import suppress

from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.config import Settings
from app.domain.entities.issue import Issue
from app.domain.enums import ErrorEventType, FeedType, IssueCategory, Severity
from app.infrastructure.database.unit_of_work import UnitOfWork
from app.infrastructure.http.client import HttpClient, HttpResponse
from app.infrastructure.http.waf_detection import is_waf_challenge
from app.services.monitoring.alert_context import check_datetime
from app.services.monitoring.alert_policy import should_alert_issue
from app.services.monitoring.issue_registry import IssueRegistry
from app.services.notification_service import NotificationService

logger = logging.getLogger(__name__)


class SiteAvailabilityProbe:
    """
    Параллельный сторож: GET по фиксированным URL раз в N секунд.

    Ловит 4xx/5xx и таймауты за минуты. WAF JS-challenge считаем
    «сайт отвечает» (иначе QRATOR давал бы ложные алерты); реальный 503
    challenge не маскируем.
    """

    def __init__(
        self,
        settings: Settings,
        http_client: HttpClient,
        session_factory: async_sessionmaker,
        notification_service: NotificationService,
    ) -> None:
        self._settings = settings
        self._http_client = http_client
        self._session_factory = session_factory
        self._notification_service = notification_service
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()

    @property
    def is_running(self) -> bool:
        return self._task is not None and not self._task.done()

    def start(self) -> None:
        """Запускает фоновый цикл пробы."""
        if not self._settings.site_probe_url_list:
            logger.info("Быстрый сторож сайта выключен (SITE_PROBE_URLS пуст)")
            return
        if self.is_running:
            logger.warning("Быстрый сторож сайта уже запущен")
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._run_loop())
        logger.info(
            "Запущен быстрый сторож сайта: %s URL, каждые %s с",
            len(self._settings.site_probe_url_list),
            self._settings.site_probe_interval_seconds,
        )

    async def stop(self) -> None:
        """Останавливает фоновый цикл пробы."""
        self._stop_event.set()
        if self._task is not None:
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        await self._http_client.stop()
        logger.info("Быстрый сторож сайта остановлен")

    async def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Ошибка цикла быстрого сторожа сайта")
            try:
                await asyncio.wait_for(
                    self._stop_event.wait(),
                    timeout=self._settings.site_probe_interval_seconds,
                )
                break
            except TimeoutError:
                continue

    async def run_once(self) -> None:
        """Одна итерация: проверить все probe URL."""
        for url in self._settings.site_probe_url_list:
            if self._stop_event.is_set():
                return
            response = await self._http_client.get_bytes(url)
            if self._is_available(response):
                await self._clear_if_active(url)
            else:
                await self._report_unavailable(url, response)

    @staticmethod
    def _is_available(response: HttpResponse) -> bool:
        if response.status_code is None:
            return False
        if response.status_code < 400:
            return True
        # QRATOR challenge = край жив; реальный 503/500 challenge не похож.
        return is_waf_challenge(response)

    def _build_issue(self, url: str, response: HttpResponse) -> Issue:
        if response.status_code is not None:
            status: object = response.status_code
            reason = f"HTTP {response.status_code}"
        else:
            status = response.error or "недоступен"
            reason = str(response.error or "Сервер не ответил или соединение прервано")
        return Issue(
            fingerprint=IssueRegistry.build_fingerprint(
                IssueCategory.URL_UNAVAILABLE,
                FeedType.PRODUCT,
                url=url,
                field="site_probe",
            ),
            severity=Severity.CRITICAL,
            category=IssueCategory.URL_UNAVAILABLE,
            feed_type=FeedType.PRODUCT,
            message_key="SITE_UNAVAILABLE",
            context={
                "url": url,
                "status": status,
                "reason": reason,
                "check_datetime": check_datetime(),
                "message_key": "SITE_UNAVAILABLE",
            },
        )

    async def _report_unavailable(self, url: str, response: HttpResponse) -> None:
        issue = self._build_issue(url, response)
        if not should_alert_issue(issue):
            return

        should_notify = False
        async with UnitOfWork(self._session_factory) as uow:
            existing = await uow.errors.get_active_by_fingerprint(issue.fingerprint)
            if existing is None:
                await uow.errors.upsert_active_error(issue, notified=False)
                await uow.errors.add_history_event(
                    fingerprint=issue.fingerprint,
                    event_type=ErrorEventType.OPENED,
                    context=issue.context,
                )
                should_notify = True
            else:
                await uow.errors.upsert_active_error(issue)
                should_notify = not existing.notified

        if should_notify:
            await self._notification_service.notify_new_issues([issue])
            logger.info("Алерт SITE_UNAVAILABLE: %s (%s)", url, issue.context.get("status"))

    async def _clear_if_active(self, url: str) -> None:
        fingerprint = IssueRegistry.build_fingerprint(
            IssueCategory.URL_UNAVAILABLE,
            FeedType.PRODUCT,
            url=url,
            field="site_probe",
        )
        async with UnitOfWork(self._session_factory) as uow:
            existing = await uow.errors.get_active_by_fingerprint(fingerprint)
            if existing is None:
                return
            await uow.errors.resolve_error(
                fingerprint,
                context={"resolved_from": "site_probe"},
            )
        logger.info("SITE_UNAVAILABLE снята: %s", url)
