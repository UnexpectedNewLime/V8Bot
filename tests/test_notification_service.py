"""Tests for scheduled digest notifications."""

import asyncio
from datetime import datetime, time
from decimal import Decimal
from zoneinfo import ZoneInfo

from car_watch_bot.core.models import DigestPayload, WatchDeliveryTarget
from car_watch_bot.db.models import Watch
from car_watch_bot.db.repositories import (
    ListingRepository,
    ScrapeAttemptRepository,
    SourceRepository,
    UserRepository,
    WatchRepository,
)
from car_watch_bot.scrapers.mock import MockScraper
from car_watch_bot.services.notification_service import NotificationService
from car_watch_bot.services.scrape_service import ScrapeService


class FakeDigestSender:
    """Digest sender test double."""

    def __init__(self) -> None:
        self.sent_digests: list[tuple[WatchDeliveryTarget, DigestPayload]] = []
        self.no_update_messages: list[WatchDeliveryTarget] = []
        self.resolved_thread_id: str | None = "thread-123"

    async def send_digest(
        self,
        target: WatchDeliveryTarget,
        digest: DigestPayload,
    ) -> str | None:
        """Record a sent digest."""

        self.sent_digests.append((target, digest))
        return self.resolved_thread_id

    async def send_no_updates(self, target: WatchDeliveryTarget) -> str | None:
        """Record a no-update message."""

        self.no_update_messages.append(target)
        return self.resolved_thread_id


def _seed_due_watch_with_listings(db_session_factory) -> int:
    with db_session_factory() as session:
        user = UserRepository(session).get_or_create_by_discord_id("123")
        watch = WatchRepository(session).create_watch(
            user_id=user.id,
            name="C5 digest",
            query="C5 Corvette",
            included_keywords=["manual", "HUD", "targa"],
            excluded_keywords=["automatic", "convertible"],
            notification_time=time(hour=9, minute=30),
            channel_id="999",
            timezone="Australia/Sydney",
        )
        source = SourceRepository(session).create_source(name="Mock Cars", kind="mock")
        SourceRepository(session).add_source_to_watch(watch.id, source.id)
        scrape_service = ScrapeService(
            watch_repository=WatchRepository(session),
            source_repository=SourceRepository(session),
            listing_repository=ListingRepository(session),
            scrape_attempt_repository=ScrapeAttemptRepository(session),
            scraper_adapters={"mock": MockScraper()},
            usd_to_aud_rate=Decimal("1.50"),
        )
        asyncio.run(scrape_service.run_once())
        watch_id = watch.id
        session.commit()
        return watch_id


def test_due_digest_sends_and_marks_listings_notified(db_session_factory) -> None:
    watch_id = _seed_due_watch_with_listings(db_session_factory)
    sender = FakeDigestSender()
    service = NotificationService(db_session_factory, sender)
    now = datetime(2026, 4, 27, 23, 30)

    sent_count = asyncio.run(service.send_due_digests(now))

    with db_session_factory() as session:
        pending = ListingRepository(session).list_unnotified_for_watch(watch_id)
    assert sent_count == 1
    assert len(sender.sent_digests) == 1
    assert sender.sent_digests[0][0].channel_id == "999"
    assert sender.sent_digests[0][0].thread_id is None
    assert sender.sent_digests[0][1].listing_count == 3
    assert pending == []


def test_digest_is_not_sent_when_watch_time_is_not_due(db_session_factory) -> None:
    _seed_due_watch_with_listings(db_session_factory)
    sender = FakeDigestSender()
    service = NotificationService(db_session_factory, sender)
    now = datetime(2026, 4, 28, 9, 29, tzinfo=ZoneInfo("Australia/Sydney"))

    sent_count = asyncio.run(service.send_due_digests(now))

    assert sent_count == 0
    assert sender.sent_digests == []


def test_empty_due_digest_sends_no_update_message(db_session_factory) -> None:
    with db_session_factory() as session:
        user = UserRepository(session).get_or_create_by_discord_id("123")
        watch = WatchRepository(session).create_watch(
            user_id=user.id,
            name="Empty digest",
            query="C5 Corvette",
            included_keywords=["manual"],
            notification_time=time(hour=9, minute=30),
            channel_id="999",
            timezone="Australia/Sydney",
        )
        session.commit()
    sender = FakeDigestSender()
    service = NotificationService(db_session_factory, sender)
    now = datetime(2026, 4, 27, 23, 30)

    sent_count = asyncio.run(service.send_due_digests(now))

    with db_session_factory() as session:
        db_watch = WatchRepository(session).get_active_for_user(watch.id, user.id)
        assert db_watch is not None
        last_sent = db_watch.last_digest_sent_at

    assert sent_count == 1
    assert sender.sent_digests == []
    assert len(sender.no_update_messages) == 1
    assert sender.no_update_messages[0].channel_id == "999"
    assert sender.no_update_messages[0].watch_name == "Empty digest"
    assert last_sent is not None


def test_empty_due_digest_can_suppress_no_update_message(db_session_factory) -> None:
    with db_session_factory() as session:
        user = UserRepository(session).get_or_create_by_discord_id("123")
        watch = WatchRepository(session).create_watch(
            user_id=user.id,
            name="Empty digest",
            query="C5 Corvette",
            included_keywords=["manual"],
            notification_time=time(hour=9, minute=30),
            channel_id="999",
            timezone="Australia/Sydney",
        )
        watch.digest_no_update_enabled = False
        watch_id = watch.id
        session.commit()
    sender = FakeDigestSender()
    service = NotificationService(db_session_factory, sender)
    now = datetime(2026, 4, 27, 23, 30)

    sent_count = asyncio.run(service.send_due_digests(now))

    with db_session_factory() as session:
        db_watch = session.get(Watch, watch_id)
        assert db_watch is not None
        last_sent = db_watch.last_digest_sent_at

    assert sent_count == 0
    assert sender.sent_digests == []
    assert sender.no_update_messages == []
    assert last_sent is not None


def test_due_digest_respects_max_listing_limit(db_session_factory) -> None:
    watch_id = _seed_due_watch_with_listings(db_session_factory)
    with db_session_factory() as session:
        watch = session.get(Watch, watch_id)
        assert watch is not None
        watch.digest_max_listings = 2
        session.commit()
    sender = FakeDigestSender()
    service = NotificationService(db_session_factory, sender)
    now = datetime(2026, 4, 27, 23, 30)

    sent_count = asyncio.run(service.send_due_digests(now))

    with db_session_factory() as session:
        pending = ListingRepository(session).list_unnotified_for_watch(watch_id)
    assert sent_count == 1
    assert sender.sent_digests[0][1].listing_count == 2
    assert len(pending) == 1


def test_due_digest_can_send_summary_only_payload(db_session_factory) -> None:
    watch_id = _seed_due_watch_with_listings(db_session_factory)
    with db_session_factory() as session:
        watch = session.get(Watch, watch_id)
        assert watch is not None
        watch.digest_summary_only = True
        session.commit()
    sender = FakeDigestSender()
    service = NotificationService(db_session_factory, sender)
    now = datetime(2026, 4, 27, 23, 30)

    sent_count = asyncio.run(service.send_due_digests(now))

    assert sent_count == 1
    assert sender.sent_digests[0][1].summary_only is True


def test_due_digest_skips_quiet_hours(db_session_factory) -> None:
    watch_id = _seed_due_watch_with_listings(db_session_factory)
    with db_session_factory() as session:
        watch = session.get(Watch, watch_id)
        assert watch is not None
        watch.digest_quiet_hours_start = time(hour=9)
        watch.digest_quiet_hours_end = time(hour=10)
        session.commit()
    sender = FakeDigestSender()
    service = NotificationService(db_session_factory, sender)
    now = datetime(2026, 4, 27, 23, 30)

    sent_count = asyncio.run(service.send_due_digests(now))

    with db_session_factory() as session:
        pending = ListingRepository(session).list_unnotified_for_watch(watch_id)
    assert sent_count == 0
    assert sender.sent_digests == []
    assert len(pending) == 3


def test_due_digest_skips_midnight_crossing_quiet_hours(db_session_factory) -> None:
    watch_id = _seed_due_watch_with_listings(db_session_factory)
    with db_session_factory() as session:
        watch = session.get(Watch, watch_id)
        assert watch is not None
        watch.notification_time = time(hour=23, minute=30)
        watch.digest_quiet_hours_start = time(hour=22)
        watch.digest_quiet_hours_end = time(hour=6)
        session.commit()
    sender = FakeDigestSender()
    service = NotificationService(db_session_factory, sender)
    now = datetime(2026, 4, 28, 23, 30, tzinfo=ZoneInfo("Australia/Sydney"))

    sent_count = asyncio.run(service.send_due_digests(now))

    with db_session_factory() as session:
        pending = ListingRepository(session).list_unnotified_for_watch(watch_id)
    assert sent_count == 0
    assert sender.sent_digests == []
    assert len(pending) == 3


def test_due_digest_sends_outside_midnight_crossing_quiet_hours(db_session_factory) -> None:
    watch_id = _seed_due_watch_with_listings(db_session_factory)
    with db_session_factory() as session:
        watch = session.get(Watch, watch_id)
        assert watch is not None
        watch.notification_time = time(hour=9, minute=30)
        watch.digest_quiet_hours_start = time(hour=22)
        watch.digest_quiet_hours_end = time(hour=6)
        session.commit()
    sender = FakeDigestSender()
    service = NotificationService(db_session_factory, sender)
    now = datetime(2026, 4, 28, 9, 30, tzinfo=ZoneInfo("Australia/Sydney"))

    sent_count = asyncio.run(service.send_due_digests(now))

    assert sent_count == 1
    assert len(sender.sent_digests) == 1


def test_due_digest_uses_frequency_slots(db_session_factory) -> None:
    watch_id = _seed_due_watch_with_listings(db_session_factory)
    with db_session_factory() as session:
        watch = session.get(Watch, watch_id)
        assert watch is not None
        watch.digest_frequency_minutes = 120
        session.commit()
    sender = FakeDigestSender()
    service = NotificationService(db_session_factory, sender)
    now = datetime(2026, 4, 28, 11, 30, tzinfo=ZoneInfo("Australia/Sydney"))

    sent_count = asyncio.run(service.send_due_digests(now))

    assert sent_count == 1
    assert len(sender.sent_digests) == 1


def test_due_digest_frequency_throttles_recent_sends(db_session_factory) -> None:
    watch_id = _seed_due_watch_with_listings(db_session_factory)
    with db_session_factory() as session:
        watch = session.get(Watch, watch_id)
        assert watch is not None
        watch.digest_frequency_minutes = 120
        watch.last_digest_sent_at = datetime(2026, 4, 28, 0, 30)
        session.commit()
    sender = FakeDigestSender()
    service = NotificationService(db_session_factory, sender)
    now = datetime(2026, 4, 28, 11, 30, tzinfo=ZoneInfo("Australia/Sydney"))

    sent_count = asyncio.run(service.send_due_digests(now))

    assert sent_count == 0
    assert sender.sent_digests == []


def test_due_digest_fires_at_slot_crossing_midnight(db_session_factory) -> None:
    watch_id = _seed_due_watch_with_listings(db_session_factory)
    with db_session_factory() as session:
        watch = session.get(Watch, watch_id)
        assert watch is not None
        watch.notification_time = time(hour=23, minute=0)
        watch.digest_frequency_minutes = 100
        session.commit()
    sender = FakeDigestSender()
    service = NotificationService(db_session_factory, sender)
    # 100 minutes after 23:00 is 00:40 the next day
    now = datetime(2026, 4, 29, 0, 40, tzinfo=ZoneInfo("Australia/Sydney"))

    sent_count = asyncio.run(service.send_due_digests(now))

    assert sent_count == 1
    assert len(sender.sent_digests) == 1


def test_due_digest_skips_non_slot_after_midnight(db_session_factory) -> None:
    watch_id = _seed_due_watch_with_listings(db_session_factory)
    with db_session_factory() as session:
        watch = session.get(Watch, watch_id)
        assert watch is not None
        watch.notification_time = time(hour=23, minute=0)
        watch.digest_frequency_minutes = 100
        session.commit()
    sender = FakeDigestSender()
    service = NotificationService(db_session_factory, sender)
    # 01:20 is NOT a 100-minute slot from 23:00 (slots: 23:00, 00:40, 02:20, ...)
    now = datetime(2026, 4, 29, 1, 20, tzinfo=ZoneInfo("Australia/Sydney"))

    sent_count = asyncio.run(service.send_due_digests(now))

    assert sent_count == 0
    assert sender.sent_digests == []




def test_due_digest_preserves_multiday_frequency_offset(db_session_factory) -> None:
    watch_id = _seed_due_watch_with_listings(db_session_factory)
    with db_session_factory() as session:
        watch = session.get(Watch, watch_id)
        assert watch is not None
        watch.notification_time = time(hour=9, minute=30)
        watch.digest_frequency_minutes = 1500
        watch.last_digest_sent_at = datetime(2026, 4, 27, 23, 30)
        session.commit()
    sender = FakeDigestSender()
    service = NotificationService(db_session_factory, sender)
    # 1500 minutes (25 hours) after 09:30 is 10:30 the next day.
    now = datetime(2026, 4, 29, 10, 30, tzinfo=ZoneInfo("Australia/Sydney"))

    sent_count = asyncio.run(service.send_due_digests(now))

    assert sent_count == 1
    assert len(sender.sent_digests) == 1


def test_due_digest_multiday_frequency_skips_same_clock_time_next_day(db_session_factory) -> None:
    watch_id = _seed_due_watch_with_listings(db_session_factory)
    with db_session_factory() as session:
        watch = session.get(Watch, watch_id)
        assert watch is not None
        watch.notification_time = time(hour=9, minute=30)
        watch.digest_frequency_minutes = 1500
        watch.last_digest_sent_at = datetime(2026, 4, 27, 23, 30)
        session.commit()
    sender = FakeDigestSender()
    service = NotificationService(db_session_factory, sender)
    # 48 hours after 09:30 is not on a 25-hour schedule.
    now = datetime(2026, 4, 30, 9, 30, tzinfo=ZoneInfo("Australia/Sydney"))

    sent_count = asyncio.run(service.send_due_digests(now))

    assert sent_count == 0
    assert sender.sent_digests == []

def test_due_digest_weekly_frequency_fires_at_notification_time(db_session_factory) -> None:
    watch_id = _seed_due_watch_with_listings(db_session_factory)
    with db_session_factory() as session:
        watch = session.get(Watch, watch_id)
        assert watch is not None
        watch.notification_time = time(hour=9, minute=30)
        watch.digest_frequency_minutes = 10080
        session.commit()
    sender = FakeDigestSender()
    service = NotificationService(db_session_factory, sender)
    now = datetime(2026, 4, 28, 9, 30, tzinfo=ZoneInfo("Australia/Sydney"))

    sent_count = asyncio.run(service.send_due_digests(now))

    assert sent_count == 1
    assert len(sender.sent_digests) == 1


def test_due_digest_weekly_frequency_throttles_recent_sends(db_session_factory) -> None:
    watch_id = _seed_due_watch_with_listings(db_session_factory)
    with db_session_factory() as session:
        watch = session.get(Watch, watch_id)
        assert watch is not None
        watch.notification_time = time(hour=9, minute=30)
        watch.digest_frequency_minutes = 10080
        # Sent 1 day ago — not yet 7 days
        watch.last_digest_sent_at = datetime(2026, 4, 27, 9, 30, tzinfo=ZoneInfo("Australia/Sydney"))
        session.commit()
    sender = FakeDigestSender()
    service = NotificationService(db_session_factory, sender)
    now = datetime(2026, 4, 28, 9, 30, tzinfo=ZoneInfo("Australia/Sydney"))

    sent_count = asyncio.run(service.send_due_digests(now))

    assert sent_count == 0
    assert sender.sent_digests == []


def test_due_digest_persists_resolved_thread_id(db_session_factory) -> None:
    watch_id = _seed_due_watch_with_listings(db_session_factory)
    sender = FakeDigestSender()
    service = NotificationService(db_session_factory, sender)
    now = datetime(2026, 4, 28, 9, 30, tzinfo=ZoneInfo("Australia/Sydney"))

    asyncio.run(service.send_due_digests(now))

    with db_session_factory() as session:
        watch = session.get(Watch, watch_id)
        assert watch is not None
        assert watch.thread_id == "thread-123"
