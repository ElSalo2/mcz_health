"""Сравнение артикулов Московского Цепевязального Завода с фидом Sunlight."""

from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass
from io import BytesIO

from lxml import etree
from openpyxl import Workbook
from openpyxl.styles import Font

from app.core.config import Settings
from app.domain.entities.issue import Issue
from app.domain.enums import FeedType, IssueCategory, Severity
from app.infrastructure.http.client import HttpClient
from app.infrastructure.xml.extractors import ProductItem
from app.services.monitoring.issue_registry import IssueRegistry

logger = logging.getLogger(__name__)

MCZ_VENDOR_NAME = "Московский Цепевязальный Завод"
ARTICLE_PREVIEW_LIMIT = 20
EXPORT_ROWS_KEY = "export_rows"
MISSING_ARTICLES_FILENAME = "МЦЗ_нет_в_фиде_МЦЗ.xlsx"
_VENDOR_MARKERS = ("цепевязальн", "цеповязальн")


@dataclass(frozen=True, slots=True)
class SunlightOffer:
    """Артикул завода из общего фида Sunlight."""

    offer_id: str
    name: str
    url: str


def is_mcz_vendor(vendor: str) -> bool:
    """Завод в фиде: полное имя и оба написания «цепе/цепо»."""
    normalized = vendor.casefold().replace("ё", "е").strip()
    if normalized == "mcz":
        return True
    compact = normalized.replace(" ", "")
    return any(marker in compact for marker in _VENDOR_MARKERS)


def extract_offer_ids(content: bytes) -> set[str]:
    """Достаёт идентификаторы всех офферов из YML, не держа фид в памяти."""
    offer_ids: set[str] = set()
    for _, element in etree.iterparse(BytesIO(content), events=("end",), tag="offer", recover=True):
        offer_id = (element.get("id") or "").strip()
        if offer_id:
            offer_ids.add(offer_id)
        _release_element(element)
    return offer_ids


def extract_mcz_offers(content: bytes) -> list[SunlightOffer]:
    """Достаёт из YML только офферы Московского Цепевязального Завода."""
    offers: list[SunlightOffer] = []
    for _, element in etree.iterparse(BytesIO(content), events=("end",), tag="offer", recover=True):
        vendor = (element.findtext("vendor") or "").strip()
        offer_id = (element.get("id") or "").strip()
        if offer_id and is_mcz_vendor(vendor):
            offers.append(
                SunlightOffer(
                    offer_id=offer_id,
                    name=(element.findtext("name") or "").strip(),
                    url=(element.findtext("url") or "").strip(),
                )
            )
        _release_element(element)
    offers.sort(key=lambda offer: offer.offer_id)
    return offers


def build_missing_articles_xlsx(rows: list[list[str]]) -> bytes:
    """Таблица «Артикул» и «Ссылка на Санлайт» для вложения в утренний алерт."""
    book = Workbook()
    sheet = book.active
    sheet.title = "Нет в фиде МЦЗ"
    sheet.append(["Артикул", "Ссылка на Санлайт"])
    for cell in sheet[1]:
        cell.font = Font(bold=True)
    for offer_id, url in rows:
        sheet.append([offer_id, url])
        if url:
            link = sheet.cell(sheet.max_row, 2)
            link.hyperlink = url
            link.font = Font(color="0563C1", underline="single")
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = f"A1:B{sheet.max_row}"
    sheet.column_dimensions["A"].width = 16
    sheet.column_dimensions["B"].width = 72
    buffer = BytesIO()
    book.save(buffer)
    return buffer.getvalue()


def missing_articles_file(context: dict[str, object]) -> tuple[str, bytes] | None:
    """Файл со всем списком, если артикулов больше превью в тексте алерта."""
    rows = context.get(EXPORT_ROWS_KEY)
    if not isinstance(rows, list) or len(rows) <= ARTICLE_PREVIEW_LIMIT:
        return None
    cleaned = [[str(offer_id), str(url)] for offer_id, url in rows]
    return MISSING_ARTICLES_FILENAME, build_missing_articles_xlsx(cleaned)


def format_missing_articles(offers: list[SunlightOffer], *, limit: int = ARTICLE_PREVIEW_LIMIT) -> str:
    """Короткий список артикулов для Telegram."""
    lines: list[str] = []
    for offer in offers[:limit]:
        title = offer.name or "—"
        lines.append(f"{offer.offer_id} — {title}")
        if offer.url:
            lines.append(offer.url)
    text = "\n".join(lines) if lines else "—"
    if len(offers) > limit:
        text += f"\n\nПоказаны первые {limit} из {len(offers)}."
    return text


class AssortmentComparator:
    """Ищет артикулы завода, которые есть в Sunlight и отсутствуют в фиде МЦЗ."""

    def __init__(self, http_client: HttpClient, settings: Settings) -> None:
        self._http_client = http_client
        self._settings = settings

    async def compare(self, products: list[ProductItem]) -> list[Issue]:
        """Сравнивает артикулы завода. Другие вендоры фида МЦЗ не учитывает."""
        mcz_ids = {product.offer_id for product in products if product.offer_id}
        return await self._compare_ids(mcz_ids)

    async def compare_mcz_feed(self) -> list[Issue]:
        """Скачивает фид МЦЗ и сравнивает его артикулы с фидом Sunlight."""
        feed_url = self._settings.product_feed_url_str
        response = await self._http_client.get_bytes(
            feed_url,
            timeout=self._settings.sunlight_feed_timeout,
        )
        if response.status_code is None or response.status_code >= 400 or not response.content:
            reason = response.error or str(response.status_code or "недоступен")
            logger.warning("Фид МЦЗ недоступен для сравнения ассортимента: %s", reason)
            return []
        try:
            mcz_ids = extract_offer_ids(response.content)
        except etree.XMLSyntaxError as exc:
            logger.warning("Фид МЦЗ не разобран для сравнения ассортимента: %s", exc)
            return []
        return await self._compare_ids(mcz_ids)

    async def _compare_ids(self, mcz_ids: set[str]) -> list[Issue]:
        """Сравнивает набор артикулов фида МЦЗ с вендором завода в фиде Sunlight."""
        feed_url = self._settings.sunlight_feed_url_str
        response = await self._http_client.get_bytes(
            feed_url,
            timeout=self._settings.sunlight_feed_timeout,
        )
        if response.status_code is None or response.status_code >= 400 or not response.content:
            reason = response.error or str(response.status_code or "недоступен")
            logger.warning("Фид Sunlight недоступен для сравнения ассортимента: %s", reason)
            return [self._unavailable_issue(feed_url, reason)]

        try:
            sunlight_offers = extract_mcz_offers(response.content)
        except etree.XMLSyntaxError as exc:
            logger.warning("Фид Sunlight не разобран: %s", exc)
            return [self._unavailable_issue(feed_url, f"Некорректный XML: {exc}")]

        if not sunlight_offers:
            logger.warning("В фиде Sunlight нет артикулов %s", MCZ_VENDOR_NAME)
            return [self._vendor_missing_issue(feed_url)]

        missing = [offer for offer in sunlight_offers if offer.offer_id not in mcz_ids]
        logger.info(
            "Сравнение ассортимента МЦЗ: в Sunlight %s, нет в фиде МЦЗ %s",
            len(sunlight_offers),
            len(missing),
        )
        if not missing:
            return []
        return [self._missing_issue(sunlight_offers, missing)]

    def _missing_issue(self, sunlight_offers: list[SunlightOffer], missing: list[SunlightOffer]) -> Issue:
        missing = sorted(missing, key=lambda offer: offer.offer_id)
        missing_ids = [offer.offer_id for offer in missing]
        digest = hashlib.sha256("\n".join(missing_ids).encode()).hexdigest()
        context: dict[str, object] = {
            "vendor": MCZ_VENDOR_NAME,
            "sunlight_count": str(len(sunlight_offers)),
            "missing_count": str(len(missing)),
            "articles": format_missing_articles(missing),
            "feed_url": self._settings.sunlight_feed_url_str,
        }
        if len(missing) > ARTICLE_PREVIEW_LIMIT:
            context[EXPORT_ROWS_KEY] = [[offer.offer_id, offer.url] for offer in missing]
        return Issue(
            fingerprint=IssueRegistry.build_fingerprint(
                IssueCategory.ASSORTMENT_GAP,
                FeedType.PRODUCT,
                object_id=digest,
            ),
            severity=Severity.WARNING,
            category=IssueCategory.ASSORTMENT_GAP,
            feed_type=FeedType.PRODUCT,
            message_key="MCZ_ASSORTMENT_MISSING",
            object_id=digest,
            object_name=MCZ_VENDOR_NAME,
            context=context,
        )

    def _vendor_missing_issue(self, feed_url: str) -> Issue:
        return Issue(
            fingerprint=IssueRegistry.build_fingerprint(
                IssueCategory.ASSORTMENT_GAP,
                FeedType.PRODUCT,
                object_id="vendor-missing",
            ),
            severity=Severity.WARNING,
            category=IssueCategory.ASSORTMENT_GAP,
            feed_type=FeedType.PRODUCT,
            message_key="MCZ_VENDOR_NOT_IN_SUNLIGHT",
            object_id="vendor-missing",
            object_name=MCZ_VENDOR_NAME,
            context={
                "feed_url": feed_url,
                "vendor": MCZ_VENDOR_NAME,
                "reason": (
                    f"Среди товаров Sunlight не найден вендор «{MCZ_VENDOR_NAME}». "
                    "Сравнение ассортимента не выполнено."
                ),
            },
        )

    def _unavailable_issue(self, feed_url: str, reason: str) -> Issue:
        return Issue(
            fingerprint=IssueRegistry.build_fingerprint(
                IssueCategory.REFERENCE_FEED_UNAVAILABLE,
                FeedType.PRODUCT,
                object_id="sunlight",
            ),
            severity=Severity.WARNING,
            category=IssueCategory.REFERENCE_FEED_UNAVAILABLE,
            feed_type=FeedType.PRODUCT,
            message_key="SUNLIGHT_FEED_UNAVAILABLE",
            object_id="sunlight",
            object_name="Sunlight",
            context={
                "feed_url": feed_url,
                "reason": reason,
            },
        )


def _release_element(element: etree._Element) -> None:
    """Отпускает разобранный оффер, чтобы не держать весь фид в памяти."""
    parent = element.getparent()
    element.clear()
    if parent is None:
        return
    while element.getprevious() is not None:
        del parent[0]
