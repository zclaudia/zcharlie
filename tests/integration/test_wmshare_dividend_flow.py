"""Recorded public responses through provider, storage and the existing factor."""

import json
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select

from investment_agent.dividends.service import dividend_context, persist_wmshare_capture
from investment_agent.providers.wmshare_dividends import WmshareDividendClient
from investment_agent.storage.models.pit_snapshot import DividendEventSnapshot
from investment_agent.storage.repositories.dividend import DividendRepository
from investment_agent.storage.repositories.listing import ListingRepository
from investment_agent.storage.repositories.market_snapshot import MarketSnapshotRepository

FIXTURE = Path(__file__).parents[1] / "fixtures/wmshare/dividends-real.json"
DAY = date(2026, 11, 13)
CAPTURED = datetime(2026, 11, 13, 3, tzinfo=UTC)


async def test_recorded_cash_and_platform_values_remain_distinct(db_session):
    recorded = json.loads(FIXTURE.read_text())["stocks"]["600036.SH"]
    listing = await ListingRepository(db_session).ensure_a_share_listing(
        "600036.SH", company_name="招商银行"
    )
    price = Decimal(str(recorded["last"]["result"]["close"]))
    await MarketSnapshotRepository(db_session).insert(
        listing_id=listing.id,
        trade_date=date(2026, 11, 12),
        open=price,
        high=price,
        low=price,
        close=price,
        volume=Decimal(1),
        provider="baostock",
        captured_at=CAPTURED,
    )
    repository = DividendRepository(db_session)
    await repository.upsert_event(
        listing_id=listing.id,
        ex_date=date(2026, 7, 10),
        available_from=date(2026, 7, 4),
        operate_year=2026,
        provider="baostock",
        captured_at=CAPTURED,
        payload={
            "cash_per_share_pre_tax": Decimal("1"),
            "stock_per_share": Decimal(0),
            "reserve_per_share": Decimal(0),
        },
        details={"dividCashStock": "10派10元"},
    )
    for year in (2025, 2026):
        await repository.record_coverage(
            listing_id=listing.id,
            provider="baostock",
            year=year,
            checked_at=CAPTURED,
            event_count=1,
        )
    sdk = SimpleNamespace(
        last_ec_cost=None,
        dividend=SimpleNamespace(
            history=lambda *a, **k: recorded["history_recent"]["result"],
            snapshot=lambda **k: recorded["snapshot"]["result"],
        ),
    )
    capture = await WmshareDividendClient(sdk).fetch("600036.SH", DAY)
    capture.captured_at = CAPTURED
    assert capture.history_error is None
    await persist_wmshare_capture(db_session, listing.id, capture, raw_ref="fixture")
    first = await dividend_context(db_session, "600036.SH", DAY)
    assert first["cash"]["provider"] == "wmshare"
    assert first["cash"]["cash_per_share"] == pytest.approx(2.016)
    assert first["cash"]["value"] == pytest.approx(0.04729064)
    assert first["platform"]["yield_ttm"] == pytest.approx(0.0235280319)
    # Quoted on the 12th, so judged on the 12th with the same dividends: the
    # known gap for 600036.SH (the platform counts one of the two payments).
    assert first["difference"]["quote_date"] == "2026-11-12"
    assert first["difference"]["cash_value"] == pytest.approx(0.04729064)
    assert first["difference"]["points"] == pytest.approx(-2.376, abs=0.001)
    count = await db_session.scalar(select(func.count()).select_from(DividendEventSnapshot))
    await persist_wmshare_capture(db_session, listing.id, capture, raw_ref="same-fixture")
    assert await db_session.scalar(select(func.count()).select_from(DividendEventSnapshot)) == count
    assert (await dividend_context(db_session, "600036.SH", DAY))["cash"] == first["cash"]
    # Captures made on the 13th cannot become knowledge on the 12th.
    earlier = await dividend_context(db_session, "600036.SH", date(2026, 11, 12))
    assert earlier["platform"] is None
    assert earlier["cash"]["value"] is None


async def test_recapture_of_a_float_noised_amount_adds_no_version(db_session):
    """In production each weekly capture added an identical version of such events."""

    listing = await ListingRepository(db_session).ensure_a_share_listing(
        "600941.SH", company_name="中国移动"
    )
    sdk = SimpleNamespace(
        last_ec_cost=None,
        dividend=SimpleNamespace(
            history=lambda *a, **k: [
                {
                    "ex_div": "2026-09-30",
                    "announce": "2026-09-21",
                    "pay": "2026-09-30",
                    "dps": 2.5100000000000002,
                }
            ],
            snapshot=lambda **k: {"quote_date": "2026-11-13", "yield_ttm": 0.04, "payout_ttm": 0.03},
        ),
    )
    capture = await WmshareDividendClient(sdk).fetch("600941.SH", DAY)
    capture.captured_at = CAPTURED
    assert capture.history_error is None
    first = await persist_wmshare_capture(db_session, listing.id, capture, raw_ref="fixture")
    again = await persist_wmshare_capture(db_session, listing.id, capture, raw_ref="same")
    assert first["events_inserted"] == 1
    assert again["events_inserted"] == 0
    rows = await DividendRepository(db_session).events_as_of(
        listing.id, date(2025, 1, 1), DAY, provider="wmshare"
    )
    assert len(rows) == 1 and rows[0].version == 1


async def test_difference_is_judged_on_the_platform_quote_date(db_session):
    """A weekly capture is quoted on Friday and read days later."""

    listing = await ListingRepository(db_session).ensure_a_share_listing(
        "600036.SH", company_name="招商银行"
    )
    market = MarketSnapshotRepository(db_session)
    for day, price in ((date(2026, 11, 20), Decimal(40)), (date(2026, 11, 24), Decimal(50))):
        await market.insert(
            listing_id=listing.id,
            trade_date=day,
            open=price,
            high=price,
            low=price,
            close=price,
            volume=Decimal(1),
            provider="baostock",
            captured_at=datetime(2026, 11, day.day, 12, tzinfo=UTC),
        )
    repository = DividendRepository(db_session)
    for year in (2025, 2026):
        await repository.record_coverage(
            listing_id=listing.id,
            provider="baostock",
            year=year,
            checked_at=datetime(2026, 11, 21, tzinfo=UTC),
            event_count=0,
        )

    async def read(yield_ttm: float, captured_hour: int) -> dict:
        sdk = SimpleNamespace(
            last_ec_cost=None,
            dividend=SimpleNamespace(
                history=lambda *a, **k: [
                    {"ex_div": "2026-07-10", "announce": "2026-07-04", "dps": 1.0}
                ],
                snapshot=lambda **k: {
                    "quote_date": "2026-11-20",
                    "yield_ttm": yield_ttm,
                    "payout_ttm": 0.4,
                },
            ),
        )
        capture = await WmshareDividendClient(sdk).fetch("600036.SH", date(2026, 11, 21))
        capture.captured_at = datetime(2026, 11, 21, captured_hour, tzinfo=UTC)
        await persist_wmshare_capture(db_session, listing.id, capture, raw_ref="fixture")
        return await dividend_context(db_session, "600036.SH", date(2026, 11, 25))

    result = await read(0.02, 3)
    # 1.00 over the 24th's close of 50 agrees with the platform's 2.00%. Over
    # the quote date's close of 40 it is 2.50%, and that is what is compared.
    assert result["cash"]["value"] == pytest.approx(0.02)
    assert result["difference"]["quote_date"] == "2026-11-20"
    assert result["difference"]["cash_value"] == pytest.approx(0.025)
    assert result["difference"]["points"] == pytest.approx(-0.5)
    # Within 0.3 points on the platform's own date: no badge.
    assert (await read(0.025, 4))["difference"] is None


async def test_recorded_undated_distribution_stays_pending(db_session):
    recorded = json.loads(FIXTURE.read_text())["stocks"]["601988.SH"]
    listing = await ListingRepository(db_session).ensure_a_share_listing(
        "601988.SH", company_name="中国银行"
    )
    sdk = SimpleNamespace(
        last_ec_cost=None,
        dividend=SimpleNamespace(
            history=lambda *a, **k: recorded["history_recent"]["result"],
            snapshot=lambda **k: recorded["snapshot"]["result"],
        ),
    )
    capture = await WmshareDividendClient(sdk).fetch("601988.SH", DAY)
    capture.captured_at = CAPTURED
    await persist_wmshare_capture(db_session, listing.id, capture, raw_ref="fixture")
    result = await dividend_context(db_session, "601988.SH", DAY)
    pending = [r for r in result["pending"] if r.get("dps") == 0.119]
    assert len(pending) == 1 and pending[0]["ex_div"] is None and pending[0]["pay"] is None
    wm_events = await DividendRepository(db_session).events_as_of(
        listing.id, date(2025, 11, 13), DAY, provider="wmshare"
    )
    assert sum(float(row.cash_per_share_pre_tax) for row in wm_events) == pytest.approx(0.2263)
