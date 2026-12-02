"""Сравнение ассортимента Московского Цепевязального Завода с Sunlight."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.core.config import Settings
from app.domain.entities.issue import Issue
from app.domain.enums import FeedType, IssueCategory, Severity
from app.infrastructure.database.unit_of_work import UnitOfWork
from app.infrastructure.http.client import HttpResponse
from app.locales.ru import Messages
from app.services.monitoring.alert_context import enrich_alert_context, format_alert_template
from app.services.monitoring.alert_policy import should_alert_issue
from app.services.monitoring.assortment_comparator import (
    ARTICLE_PREVIEW_LIMIT,
    AssortmentComparator,
    SunlightOffer,
    extract_mcz_offers,
    is_mcz_vendor,
    missing_articles_file,
)
from app.services.monitoring.issue_registry import IssueRegistry
from app.services.monitoring.live_issue_reporter import LiveIssueReporter
from tests.product_helpers import make_product


@pytest.fixture
def settings(monkeypatch: pytest.MonkeyPatch) -> Settings:
    monkeypatch.setenv("BOT_TOKEN", "1234567890:ABCDEFghijklmnopQRSTUVwxyz")
    monkeypatch.setenv("ADMIN_ID", "1")
    monkeypatch.setenv(
        "STORE_FEED_URL",
        "https://st.sunlight.net/media/feed/outlets/yandex_outlets_mcz.xml",
    )
    monkeypatch.setenv(
        "PRODUCT_FEED_URL",
        "https://st.sunlight.net/media/feed/anyquery_mcz.xml",
    )
    return Settings()


def _feed(*offers: str) -> bytes:
    body = "".join(offers)
    xml = (
        "<?xml version='1.0' encoding='UTF-8'?>"
        f"<yml_catalog><shop><offers>{body}</offers></shop></yml_catalog>"
    )
    return xml.encode()


def _offer(offer_id: str, vendor: str, name: str = "Кольцо") -> str:
    return (
        f'<offer id="{offer_id}">'
        f"<name>{name}</name>"
        f"<vendor>{vendor}</vendor>"
        f"<url>https://sunlight.net/catalog/{offer_id}.html</url>"
        "</offer>"
    )


def _response(content: bytes | None, *, status: int | None = 200, error: str | None = None) -> HttpResponse:
    return HttpResponse(
        url="https://st.sunlight.net/media/feed/anyquery.xml",
        status_code=status,
        content_type="text/xml",
        content_length=len(content) if content else 0,
        content=content,
        error=error,
    )


def test_is_mcz_vendor_accepts_both_spellings() -> None:
    assert is_mcz_vendor("Московский Цепевязальный Завод")
    assert is_mcz_vendor("Московский Цеповязальный Завод")
    assert is_mcz_vendor("MCZ")
    assert not is_mcz_vendor("Академия Бриллиантов")
    assert not is_mcz_vendor("SUNLIGHT")


def test_extract_mcz_offers_ignores_other_vendors() -> None:
    content = _feed(
        _offer("1", "Московский Цепевязальный Завод", "Цепь"),
        _offer("2", "Академия Бриллиантов", "Кольцо"),
        _offer("3", "Московский Цеповязальный Завод", "Браслет"),
    )
    offers = extract_mcz_offers(content)
    assert [offer.offer_id for offer in offers] == ["1", "3"]


@pytest.mark.asyncio
async def test_missing_mcz_article_creates_one_alert(settings: Settings) -> None:
    http = MagicMock()
    http.get_bytes = AsyncMock(
        return_value=_response(
            _feed(
                _offer("110565", "Московский Цепевязальный Завод", "Подвеска"),
                _offer("186679", "Московский Цепевязальный Завод", "Колье"),
                _offer("999", "Академия Бриллиантов", "Серьги"),
            )
        )
    )
    comparator = AssortmentComparator(http, settings)
    issues = await comparator.compare([make_product("186679", name="Колье")])

    assert len(issues) == 1
    issue = issues[0]
    assert issue.message_key == "MCZ_ASSORTMENT_MISSING"
    assert issue.severity == Severity.WARNING
    assert issue.category == IssueCategory.ASSORTMENT_GAP
    assert should_alert_issue(issue)
    assert issue.context["missing_count"] == "1"
    assert issue.context["sunlight_count"] == "2"
    assert "110565" in str(issue.context["articles"])
    assert "186679" not in str(issue.context["articles"])
    assert "999" not in str(issue.context["articles"])
    http.get_bytes.assert_awaited_once()
    assert http.get_bytes.await_args.kwargs["timeout"] == settings.sunlight_feed_timeout

    text = format_alert_template(
        Messages.MCZ_ASSORTMENT_MISSING,
        enrich_alert_context(issue.message_key, issue.context),
    )
    assert "MCZ_ASSORTMENT_MISSING" in text
    assert "110565" in text
    assert "Подвеска" in text


@pytest.mark.asyncio
async def test_same_gap_keeps_fingerprint_and_changed_gap_does_not(settings: Settings) -> None:
    sunlight = [
        SunlightOffer("1", "Цепь", "https://sunlight.net/catalog/1.html"),
        SunlightOffer("2", "Кольцо", "https://sunlight.net/catalog/2.html"),
    ]
    comparator = AssortmentComparator(MagicMock(), settings)
    first = comparator._missing_issue(sunlight, sunlight)
    second = comparator._missing_issue(list(reversed(sunlight)), list(reversed(sunlight)))
    changed = comparator._missing_issue(sunlight, sunlight[:1])

    assert first.fingerprint == second.fingerprint
    assert changed.fingerprint != first.fingerprint


@pytest.mark.asyncio
async def test_complete_assortment_has_no_alert(settings: Settings) -> None:
    http = MagicMock()
    http.get_bytes = AsyncMock(
        return_value=_response(_feed(_offer("10", "Московский Цепевязальный Завод")))
    )
    comparator = AssortmentComparator(http, settings)
    issues = await comparator.compare(
        [make_product("10"), make_product("20", name="Чужой бренд")]
    )
    assert issues == []


@pytest.mark.asyncio
async def test_sunlight_without_factory_vendor_alerts(settings: Settings) -> None:
    http = MagicMock()
    http.get_bytes = AsyncMock(
        return_value=_response(_feed(_offer("10", "Академия Бриллиантов")))
    )
    comparator = AssortmentComparator(http, settings)
    issues = await comparator.compare([make_product("10")])

    assert len(issues) == 1
    assert issues[0].message_key == "MCZ_VENDOR_NOT_IN_SUNLIGHT"
    assert should_alert_issue(issues[0])


@pytest.mark.asyncio
async def test_unavailable_sunlight_does_not_look_like_empty_assortment(settings: Settings) -> None:
    http = MagicMock()
    http.get_bytes = AsyncMock(return_value=_response(None, status=None, error="ConnectTimeout"))
    comparator = AssortmentComparator(http, settings)
    issues = await comparator.compare([make_product("10")])

    assert len(issues) == 1
    assert issues[0].message_key == "SUNLIGHT_FEED_UNAVAILABLE"
    assert issues[0].category == IssueCategory.REFERENCE_FEED_UNAVAILABLE
    assert "ConnectTimeout" in str(issues[0].context["reason"])
    assert should_alert_issue(issues[0])


@pytest.mark.asyncio
async def test_report_issue_now_does_not_resolve_other_errors(session_factory) -> None:
    other = IssueRegistry.build_fingerprint(
        IssueCategory.URL_UNAVAILABLE,
        FeedType.PRODUCT,
        object_id="100",
        url="https://mczgold.ru/broken.html",
    )
    kept = Issue(
        fingerprint=other,
        severity=Severity.CRITICAL,
        category=IssueCategory.URL_UNAVAILABLE,
        feed_type=FeedType.PRODUCT,
        message_key="PRODUCT_PAGE_UNAVAILABLE",
        object_id="100",
        context={"status": "404", "name": "Кольцо"},
    )
    async with UnitOfWork(session_factory) as uow:
        await IssueRegistry(uow.errors).open_if_new(kept)

    gap = Issue(
        fingerprint=IssueRegistry.build_fingerprint(
            IssueCategory.ASSORTMENT_GAP,
            FeedType.PRODUCT,
            object_id="digest",
        ),
        severity=Severity.WARNING,
        category=IssueCategory.ASSORTMENT_GAP,
        feed_type=FeedType.PRODUCT,
        message_key="MCZ_ASSORTMENT_MISSING",
        context={
            "vendor": "Московский Цепевязальный Завод",
            "sunlight_count": "2",
            "missing_count": "1",
            "articles": "110565 — Подвеска",
        },
    )
    notifications = MagicMock()
    notifications.notify_new_issues = AsyncMock()
    reporter = LiveIssueReporter(session_factory, notifications)

    await reporter.report_issue_now(gap)
    await reporter.report_issue_now(gap)

    notifications.notify_new_issues.assert_awaited_once()
    async with UnitOfWork(session_factory) as uow:
        active = await uow.errors.get_active_errors(FeedType.PRODUCT)
    assert {error.fingerprint for error in active} == {other, gap.fingerprint}


@pytest.mark.asyncio
async def test_file_is_built_only_when_missing_articles_exceed_preview(settings: Settings) -> None:
    http = MagicMock()
    http.get_bytes = AsyncMock(
        return_value=_response(
            _feed(
                *[
                    _offer(str(index), "Московский Цепевязальный Завод", "Цепь")
                    for index in range(1, ARTICLE_PREVIEW_LIMIT + 2)
                ]
            )
        )
    )
    comparator = AssortmentComparator(http, settings)
    issues = await comparator.compare([])

    assert len(issues) == 1
    rows = issues[0].context["export_rows"]
    assert len(rows) == ARTICLE_PREVIEW_LIMIT + 1
    attachment = missing_articles_file(issues[0].context)
    assert attachment is not None
    filename, content = attachment
    assert filename == "МЦЗ_нет_в_фиде_МЦЗ.xlsx"

    from io import BytesIO

    from openpyxl import load_workbook

    sheet = load_workbook(BytesIO(content)).active
    assert sheet is not None
    assert [cell.value for cell in sheet[1]] == ["Артикул", "Ссылка на Санлайт"]
    assert sheet.max_row == ARTICLE_PREVIEW_LIMIT + 2
    assert sheet["A2"].value == "1"
    assert sheet["B2"].value == "https://sunlight.net/catalog/1.html"
    assert sheet["B2"].hyperlink.target == "https://sunlight.net/catalog/1.html"


@pytest.mark.asyncio
async def test_preview_sized_gap_has_no_file(settings: Settings) -> None:
    http = MagicMock()
    http.get_bytes = AsyncMock(
        return_value=_response(
            _feed(
                *[
                    _offer(str(index), "Московский Цепевязальный Завод")
                    for index in range(1, ARTICLE_PREVIEW_LIMIT + 1)
                ]
            )
        )
    )
    comparator = AssortmentComparator(http, settings)
    issues = await comparator.compare([])

    assert "export_rows" not in issues[0].context
    assert missing_articles_file(issues[0].context) is None
