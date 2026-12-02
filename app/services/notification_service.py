"""Сервис отправки уведомлений в Telegram."""

from __future__ import annotations

import logging
from typing import Any

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramForbiddenError
from aiogram.types import BufferedInputFile, InlineKeyboardMarkup, ReplyParameters

from app.core.config import Settings
from app.core.error_handler import handle_service_errors
from app.core.exceptions import NotificationError
from app.domain.entities.issue import Issue
from app.locales.ru import Messages
from app.services.monitoring.alert_context import (
    enrich_alert_context,
    format_alert_template,
    truncate_alert_text,
)
from app.bot.access_flow import send_access_restricted, send_main_menu

from app.domain.enums import FeedType
from app.services.monitoring.alert_policy import (
    CRITICAL_ALERT_KEYS,
    filter_alert_issues,
    should_alert_issue,
)
from app.services.monitoring.assortment_comparator import missing_articles_file
from app.services.monitoring.issue_registry import IssueRegistry

logger = logging.getLogger(__name__)


class NotificationService:
    """Форматирует и отправляет уведомления пользователям."""

    def __init__(
        self,
        bot: Bot,
        settings: Settings,
        session_factory=None,
    ) -> None:
        self._bot = bot
        self._settings = settings
        self._session_factory = session_factory

    def format_alert(self, message_key: str, context: dict[str, Any], *, feed_type: str | None = None) -> str:
        """Форматирует Telegram-алерт по шаблону из локализации."""
        template = getattr(Messages, message_key, None)
        if template is None:
            raise ValueError(f"Неизвестный ключ сообщения: {message_key}")

        feed_url = None
        if message_key == "XML_UNAVAILABLE" and feed_type is not None:
            feed_url = self._settings.get_feed_url(feed_type)

        enriched = enrich_alert_context(
            message_key,
            context,
            feed_url=feed_url,
            min_price_threshold=self._settings.min_product_price_warning,
        )
        text = format_alert_template(template, enriched)
        return truncate_alert_text(text)

    def format_message(self, message_key: str, context: dict[str, Any]) -> str:
        """Форматирует шаблон сообщения из локализации."""
        return self.format_alert(message_key, context)

    @handle_service_errors
    async def notify_user(self, telegram_id: int, text: str) -> None:
        """Отправляет сообщение одному пользователю."""
        try:
            await self._bot.send_message(chat_id=telegram_id, text=text)
            logger.debug("Уведомление отправлено пользователю %s", telegram_id)
        except TelegramAPIError as exc:
            logger.error("Ошибка отправки уведомления пользователю %s: %s", telegram_id, exc)
            raise NotificationError(
                "Не удалось отправить уведомление пользователю",
                details={"telegram_id": telegram_id, "error": str(exc)},
            ) from exc

    async def _send_alert_document(
        self,
        telegram_id: int,
        document: tuple[str, bytes],
        message: object,
    ) -> None:
        """Прикладывает файл ответом на уже отправленный алерт."""
        filename, content = document
        reply_to = getattr(message, "message_id", None) if message is not None else None
        kwargs: dict[str, object] = {}
        if isinstance(reply_to, int):
            kwargs["reply_parameters"] = ReplyParameters(message_id=reply_to)
        try:
            await self._bot.send_document(
                chat_id=telegram_id,
                document=BufferedInputFile(content, filename=filename),
                **kwargs,
            )
        except TelegramAPIError as exc:
            logger.error(
                "Не удалось приложить файл ассортимента пользователю %s: %s",
                telegram_id,
                exc,
            )

    @handle_service_errors
    async def notify_all_active_users(
        self,
        text: str,
        document: tuple[str, bytes] | None = None,
    ) -> int:
        """Отправляет сообщение всем активным пользователям.

        Returns:
            Число пользователей, которым сообщение успешно доставлено.
            Если пользователь заблокировал бота, рассылка продолжается остальным.
            Файл, если он передан, уходит ответом на это сообщение.
        """
        if self._session_factory is None:
            raise NotificationError("Session factory не настроен для массовых уведомлений")

        from app.infrastructure.database.unit_of_work import UnitOfWork

        async with UnitOfWork(self._session_factory) as uow:
            users = await uow.users.list_active()

        delivered = 0
        for user in users:
            if not user.telegram_id:
                continue
            try:
                message = await self._bot.send_message(chat_id=user.telegram_id, text=text)
                if document is not None:
                    await self._send_alert_document(user.telegram_id, document, message)
                delivered += 1
                logger.debug("Уведомление отправлено пользователю %s", user.telegram_id)
            except TelegramForbiddenError as exc:
                logger.warning(
                    "Пользователь %s (%s) заблокировал бота, пропускаем: %s",
                    user.telegram_id,
                    user.username or user.first_name,
                    exc,
                )
            except TelegramAPIError as exc:
                logger.error(
                    "Ошибка отправки уведомления пользователю %s: %s",
                    user.telegram_id,
                    exc,
                )
                raise NotificationError(
                    "Не удалось отправить уведомление пользователю",
                    details={"telegram_id": user.telegram_id, "error": str(exc)},
                ) from exc
        return delivered

    @handle_service_errors
    async def revoke_user_access(
        self,
        telegram_id: int,
        *,
        blocked: bool = False,
        revoked: bool = True,
    ) -> None:
        """Сразу отзывает доступ: убирает меню и показывает экран ограничения."""
        try:
            await send_access_restricted(
                self._bot,
                telegram_id,
                self._settings,
                blocked=blocked,
                revoked=revoked,
            )
        except TelegramAPIError as exc:
            logger.error(
                "Ошибка отзыва доступа пользователю %s: %s",
                telegram_id,
                exc,
            )
            raise NotificationError(
                "Не удалось отозвать доступ пользователю",
                details={"telegram_id": telegram_id, "error": str(exc)},
            ) from exc

    @handle_service_errors
    async def restore_user_access(self, telegram_id: int, *, is_admin: bool) -> None:
        """Восстанавливает главное меню после разблокировки."""
        try:
            await self.notify_user(telegram_id, Messages.AUTH_ACCESS_GRANTED)
            await send_main_menu(self._bot, telegram_id, is_admin=is_admin)
        except TelegramAPIError as exc:
            logger.error(
                "Ошибка восстановления доступа пользователю %s: %s",
                telegram_id,
                exc,
            )
            raise NotificationError(
                "Не удалось восстановить доступ пользователю",
                details={"telegram_id": telegram_id, "error": str(exc)},
            ) from exc

    @handle_service_errors
    async def notify_admin(
        self,
        text: str,
        reply_markup: InlineKeyboardMarkup | None = None,
    ) -> None:
        """Отправляет сообщение администратору."""
        try:
            await self._bot.send_message(
                chat_id=self._settings.admin_id,
                text=text,
                reply_markup=reply_markup,
            )
            logger.info("Уведомление отправлено администратору")
        except TelegramAPIError as exc:
            logger.error("Ошибка отправки уведомления администратору: %s", exc)
            raise NotificationError(
                "Не удалось отправить уведомление администратору",
                details={"admin_id": self._settings.admin_id, "error": str(exc)},
            ) from exc

    @handle_service_errors
    async def notify_new_issues(self, issues: list[Issue]) -> None:
        """Отправляет уведомления о новых проблемах согласно политике алертов."""
        alert_issues = filter_alert_issues(issues)
        if not alert_issues:
            return
        for issue in alert_issues:
            text = self.format_alert(
                issue.message_key,
                issue.context,
                feed_type=issue.feed_type.value,
            )
            document = missing_articles_file(issue.context)
            if document is not None:
                text = f"{text.rstrip()}\n\nПолный список артикулов во вложенном файле."
            delivered = await self.notify_all_active_users(text, document)
            if delivered == 0:
                logger.warning(
                    "Алерт %s не доставлен ни одному пользователю (fingerprint=%s)",
                    issue.message_key,
                    issue.fingerprint,
                )
                continue
            if self._session_factory is not None:
                from app.infrastructure.database.unit_of_work import UnitOfWork

                async with UnitOfWork(self._session_factory) as uow:
                    await uow.errors.mark_notified(issue.fingerprint)

    @handle_service_errors
    async def notify_unnotified_active_errors(self, feed_type: FeedType) -> None:
        """Досылает алерты по active_errors с notified=false (новые и ранее сорванные)."""
        if self._session_factory is None:
            raise NotificationError("Session factory не настроен для досылки алертов")

        from app.infrastructure.database.unit_of_work import UnitOfWork

        async with UnitOfWork(self._session_factory) as uow:
            pending = await uow.errors.get_unnotified_errors(feed_type)

        alert_issues: list[Issue] = []
        skip_fingerprints: list[str] = []
        for active_error in pending:
            issue = IssueRegistry.active_error_to_alert_issue(active_error)
            if issue.message_key and should_alert_issue(issue):
                alert_issues.append(issue)
            else:
                skip_fingerprints.append(active_error.fingerprint)

        if skip_fingerprints:
            async with UnitOfWork(self._session_factory) as uow:
                for fingerprint in skip_fingerprints:
                    await uow.errors.mark_notified(fingerprint)
            logger.info(
                "Помечено notified без Telegram (%s): %s",
                feed_type.value,
                len(skip_fingerprints),
            )

        if alert_issues:
            logger.info(
                "Досылка алертов (%s): %s",
                feed_type.value,
                len(alert_issues),
            )
            await self.notify_new_issues(alert_issues)

    @handle_service_errors
    async def notify_resolved_issues(self, issues: list[Issue]) -> None:
        """Отправляет уведомления об устранении ранее отправленных critical-алертов."""
        for issue in issues:
            if issue.message_key != "ISSUE_RESOLVED":
                continue
            if not issue.context.get("notified"):
                continue
            original_key = str(issue.context.get("error_code") or issue.context.get("message_key") or "")
            if original_key not in CRITICAL_ALERT_KEYS:
                continue
            text = self.format_alert("ISSUE_RESOLVED", issue.context)
            await self.notify_all_active_users(text)
