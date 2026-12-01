"""Расписание сверки ассортимента с товарным фидом Sunlight."""

from types import SimpleNamespace

from app.infrastructure.scheduler.jobs import create_scheduler, register_assortment_job


def test_assortment_alert_is_daily_at_nine() -> None:
    scheduler = create_scheduler()
    settings = SimpleNamespace(assortment_check_hour=9, assortment_check_minute=0)

    register_assortment_job(scheduler, settings, SimpleNamespace())

    job = scheduler.get_job("mcz_assortment_daily")
    assert job is not None
    trigger = str(job.trigger)
    assert "hour='9'" in trigger
    assert "minute='0'" in trigger
    assert str(scheduler.timezone) == "Europe/Moscow"
