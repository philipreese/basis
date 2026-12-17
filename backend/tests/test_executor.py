"""Tests for the Executor (Paper) nightly pipeline (backend/executor.py, #70).

Broker I/O is a FakeBroker at the BrokerSession surface; market data is
patched at the operator/executor import sites. Everything else — gates,
control, reconciliation, order/position state — runs for real against a
temp-file database seeded the way init_db seeds production.
"""

import ast
import contextlib
import copy
import datetime
import inspect
import sys
import textwrap
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend import executor as executor_mod
from backend import operator as operator_mod
from backend import opportunity as opportunity_mod
from backend.anomaly import _market_days_between
from backend.broker import (
    ConnectionFailedError,
    FillInfo,
    LegPosition,
    MarginPreview,
    OpenOrderInfo,
    PlacedOrder,
    ReconcileReport,
    RefState,
)
from backend.calendars import is_trading_day
from backend.database import LAB_BOOKS, SEED_PLAYBOOKS, SEED_PORTFOLIO_CONFIG
from backend.dates import MARKET_TZ, market_today
from backend.executor import run_executor_evening
from backend.market_data import LegQuote
from backend.models import (
    AuditEventModel,
    Base,
    BookModel,
    BrokerSnapshotModel,
    ClosurePostMortemModel,
    FillModel,
    GateEventModel,
    IndexHistoryModel,
    MarketStateModel,
    OrderModel,
    PlaybookDefinitionModel,
    PortfolioConfigModel,
    PositionModel,
    ReconciliationRunModel,
    TradingControlModel,
)

TELEMETRY = {"spy_price": 760.0, "spy_sma20": 750.0, "vix_close": 14.5, "spy_daily_return": 0.004}


def _quote_details(quotes: dict[str, float]) -> dict[str, LegQuote]:
    return {occ: LegQuote(bid=None, ask=None, mid=mid) for occ, mid in quotes.items()}


def _priced(symbols: list[str]) -> dict[str, float]:
    """Deterministic quotes: price proportional to strike, so short (higher)
    strikes are worth more than long (lower) strikes — real credit spreads.

    Slope 1/5 makes a vertical's net 20% of its width (a $3-wide spread
    quotes a $0.60 credit → $240 live-derived risk, under the $250 cap).
    The old 1/200 slope priced credits at 0.5% of width — once #887 made
    the gates judge live-quote risk, those thin credits were (correctly)
    blocked as near-full-width risk, so the rig's market has to be sane."""
    return {s: round(int(s[-8:]) / 1000.0 / 5.0, 2) for s in symbols}


class FakeBroker:
    def __init__(self):
        self.opened = False
        self.fail_open: Exception | None = None
        self.ref_states: dict[str, RefState] = {}
        # #627: ref -> the broker's own rejection text; empty unless a test
        # opts in, mirroring ReconcileReport.rejections.
        self.rejection_reasons: dict[str, str] = {}
        self.execution_rows: list = []
        self.position_rows: list[LegPosition] = []
        # #684: run_executor_evening reads broker.positions() twice — once at
        # reconciliation, once more (fresh) right before Layer A. Unset,
        # every call just returns position_rows as-is; a test exercising the
        # SECOND read's own drift detection sets this to simulate the
        # broker-side change landing in the gap between the two reads.
        self.position_rows_after_reconciliation: list[LegPosition] | None = None
        self._positions_calls = 0
        self.open_order_rows: list = []
        self.previewed: list = []
        self.placed: list[tuple] = []
        self.closed: list[tuple] = []
        self.cancelled_refs: list[str] = []
        self._next = 500

    def open(self):
        if self.fail_open:
            raise self.fail_open
        self.opened = True

    def close(self):
        self.opened = False

    def account_net_liquidation(self):
        # #860: display telemetry the run persists to broker_snapshot.
        return 1_000_123.45

    def reconcile(self, refs, since=None):
        return ReconcileReport(
            states={r: self.ref_states.get(r, RefState.UNKNOWN) for r in refs},
            broker_refs=frozenset(self.ref_states),
            rejections=dict(self.rejection_reasons),
        )

    def executions(self, since=None):
        return list(self.execution_rows)

    def positions(self):
        self._positions_calls += 1
        if self._positions_calls > 1 and self.position_rows_after_reconciliation is not None:
            return list(self.position_rows_after_reconciliation)
        return list(self.position_rows)

    def open_orders(self):
        return list(self.open_order_rows)

    def _placed_order(self, ref):
        self._next += 1
        return PlacedOrder(order_id=self._next, perm_id=90000 + self._next, ref=ref, status="Submitted")

    def preview_spread(self, spread):
        # #626: the preview gate is now a hard precondition of every entry/
        # roll submission. Defaults to a clean approval so the existing
        # placement-focused tests don't all need to know about it; a test
        # exercising the gate itself sets fail_preview to the exception
        # preview_spread should raise (mirrors fail_open/fail_place).
        if getattr(self, "fail_preview", None):
            raise self.fail_preview
        self.previewed.append(spread)
        return MarginPreview(
            init_margin_change=100.0, maint_margin_change=100.0, commission_min=1.0, commission_max=2.0
        )

    def place_spread(self, spread, ref, profit_target_price=None):
        if getattr(self, "fail_place", None):
            raise self.fail_place
        self.placed.append((spread, ref, profit_target_price))
        return self._placed_order(ref)

    def close_spread(self, spread, ref):
        self.closed.append((spread, ref))
        return self._placed_order(ref)

    def cancel_by_ref(self, ref):
        self.cancelled_refs.append(ref)
        return self.ref_states.get(ref) is RefState.OPEN


@pytest_asyncio.fixture
async def session_maker(tmp_path, monkeypatch):
    monkeypatch.setenv("EXECUTOR_HEARTBEAT_FILE", str(tmp_path / "heartbeat.json"))
    monkeypatch.setenv("BASIS_LOCK_DIR", str(tmp_path))
    monkeypatch.delenv("NTFY_COMMAND_TOPIC", raising=False)
    engine = create_async_engine(f"sqlite+aiosqlite:///{(tmp_path / 'exec.db').as_posix()}")
    # WAL + busy_timeout (#271, matches backend.database's production engine):
    # without these, two sessions writing to the same file (the race tests
    # below deliberately do this) hit SQLite's zero-timeout default and fail
    # immediately with "database is locked" instead of serializing.
    from backend.database import _install_sqlite_pragmas

    _install_sqlite_pragmas(engine.sync_engine)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with maker() as session:
        session.add(
            PortfolioConfigModel(
                id=1,
                account=SEED_PORTFOLIO_CONFIG["account"],
                risk_profile=SEED_PORTFOLIO_CONFIG["risk_profile"],
                portfolio_greek_limits=SEED_PORTFOLIO_CONFIG["portfolio_greek_limits"],
            )
        )
        session.add(
            MarketStateModel(
                id=1,
                current_regime="CALM_BULL",
                spy_price=760.0,
                spy_sma20=750.0,
                vix_close=14.5,
                # VIX 14.5 - RV20 8.0 = 6.5 vol points of edge, comfortably
                # over the 2.0 floor, so the #1035 VRP gate lets entries
                # through and these tests keep testing placement.
                spy_rv20=8.0,
                underlying_ivrs={"SPY": 25.0},
                spy_daily_return=0.004,
                catalyst_dates=[],
                regime_scores={"CALM_BULL": 6.0},
            )
        )
        for pb in SEED_PLAYBOOKS:
            session.add(
                PlaybookDefinitionModel(
                    id=pb["id"],
                    version=pb["version"],
                    name=pb["name"],
                    underlying_ticker=pb["underlying_ticker"],
                    strategy_type=pb["strategy_type"],
                    enabled=pb.get("enabled", True),
                    entry_filters=pb["entry_filters"],
                    execution_specs=pb["execution_specs"],
                    exit_rules=pb["exit_rules"],
                )
            )
        for spec in LAB_BOOKS:
            session.add(
                BookModel(
                    id=spec["id"],
                    name=spec["name"],
                    config=spec["config"],
                    config_version=1,
                    config_hash="h",
                    starting_capital=10000.0,
                    cash_balance=10000.0,
                    status="ACTIVE",
                    created_at="t0",
                )
            )
            session.add(TradingControlModel(scope=spec["id"], state="ACTIVE", reason="", actor="t", changed_at="t0"))
        session.add(TradingControlModel(scope="GLOBAL", state="ACTIVE", reason="", actor="t", changed_at="t0"))
        await session.commit()
    yield maker
    await engine.dispose()


def _patches(entry_quotes=None, index_closes=None, rv20: float | None = 8.0):
    """Patch every network touchpoint. entry_quotes=None means unpriceable.
    index_closes=None means persist_index_history's fetch always misses
    (the pre-existing default — most tests pre-seed IndexHistoryModel
    directly and never rely on the pipeline's own fetch); pass a callable
    (symbol, days) -> list[(date, close)] | None to exercise the real
    persist-then-settle path (#692).

    rv20 stubs refresh_market_state's RV20 computation (#1035). It is not a
    network call, but it needs 21 sessions of SPY index_history, which these
    fixtures deliberately do not carry — and without it refresh writes 0.0,
    which the VRP gate correctly reads as "cannot evaluate" and holds every
    entry, so every placement test in this file would assert on a stood-down
    night. 8.0 against the fixture's VIX 14.5 is 6.5 vol points, over the
    2.0 floor. Pass None to exercise the fail-closed path end to end."""
    quotes = (lambda syms: _priced(syms)) if entry_quotes is None else entry_quotes
    index_patch = (
        patch.object(operator_mod, "fetch_index_daily_closes", return_value=None)
        if index_closes is None
        else patch.object(operator_mod, "fetch_index_daily_closes", side_effect=index_closes)
    )
    return (
        patch.object(operator_mod, "fetch_market_telemetry", return_value=TELEMETRY),
        patch.object(operator_mod, "fetch_options_latest_quotes", return_value={}),
        index_patch,
        patch.object(executor_mod, "fetch_options_quote_detail", side_effect=lambda syms: _quote_details(quotes(syms))),
        patch.object(operator_mod, "spy_rv20_value", new=AsyncMock(return_value=rv20)),
    )


def _no_collisions():
    """Neutralize the #853 cross-book collision gate for tests whose subject
    is a DIFFERENT gate: every playbook converges on the same mock chain, so
    the first placed entry's TP child contests all later identical candidates
    (the real broker behavior the gate mirrors) and shuffle order — not the
    gate under test — would decide these assertions."""

    async def _none(session, candidate_legs):
        return None

    return patch.object(executor_mod, "check_order_leg_collision", _none)


async def _run(maker, broker, index_closes=None, rv20: float | None = 8.0):
    with contextlib.ExitStack() as stack:
        for p in _patches(index_closes=index_closes, rv20=rv20):
            stack.enter_context(p)
        return await run_executor_evening(session_maker=maker, broker_factory=lambda: broker)


async def _audits(maker, event_type):
    async with maker() as session:
        rows = (await session.execute(select(AuditEventModel).filter_by(event_type=event_type))).scalars().all()
    return rows


def _nearest_trading_day_on_or_before(day: datetime.date) -> datetime.date:
    while not is_trading_day(day):
        day -= datetime.timedelta(days=1)
    return day


def _trading_days_back(day: datetime.date, sessions: int) -> datetime.date:
    """The trading day *sessions* sessions before *day* (#974) — the inverse
    of anomaly._market_days_between, which is what the executor's staleness
    guard actually measures a mark's age in. A fixture that counts CALENDAR
    days instead is only stale on the dates where the two happen to agree:
    `now - 4 days` is 4 sessions old mid-week but 1 session old when the run
    date rolls back over a long weekend, and the executor then correctly
    settles the position the test expected it to block."""
    d = day
    while sessions:
        d -= datetime.timedelta(days=1)
        if is_trading_day(d):
            sessions -= 1
    return d


# #974: the three wall-clock days the staleness guard has to behave
# identically on — the weekend day and the holiday Monday whose run date
# rolls back across Labor Day (2026-09-07), and a mid-week day whose own
# two-session lookback spans that same holiday.
_STALENESS_CLOCK_DAYS = [
    pytest.param(datetime.date(2026, 9, 6), id="sunday-of-labor-day-weekend"),
    pytest.param(datetime.date(2026, 9, 7), id="labor-day-monday"),
    pytest.param(datetime.date(2026, 9, 9), id="midweek-wednesday"),
]


def _freeze_executor_clock(monkeypatch, day: datetime.date, hour: int = 22, minute: int = 45) -> None:
    """Freeze executor.py's WALL clock to *hour*:*minute* ET on *day* (#974).

    Deliberately separate from the run date: the staleness guard reads both
    (`_market_days_between(..., summary.run_date)` for the session count, an
    absolute `datetime.now(UTC)` ceiling as the backstop), and the bug this
    pins is exactly what happens when the two disagree. A subclass keeps
    `fromisoformat` and the rest of the datetime API intact — the guard
    parses the mark with it on the very next line."""
    instant = datetime.datetime.combine(day, datetime.time(hour, minute), tzinfo=MARKET_TZ)

    class _FrozenDatetime(datetime.datetime):
        @classmethod
        def now(cls, tz=None):
            return instant.astimezone(tz) if tz is not None else instant.replace(tzinfo=None)

    monkeypatch.setattr(executor_mod, "datetime", _FrozenDatetime)


def _evening_submit(day: datetime.date, hour: int = 18, minute: int = 45) -> str:
    """A UTC ISO timestamp for *hour*:*minute* ET on *day* (#959) — built via
    MARKET_TZ (zoneinfo), not a hardcoded UTC offset, so it lands after the
    16:00 ET close in both EST and EDT without the test caring which."""
    local = datetime.datetime.combine(day, datetime.time(hour, minute), tzinfo=MARKET_TZ)
    return local.astimezone(datetime.UTC).isoformat()


# #632: pinned to the most recent real trading day, not an arbitrary fixed
# date. Several tests build fixtures with genuinely real timestamps (e.g.
# `datetime.datetime.now(UTC)` for a "fresh mark") alongside market_today()
# -relative dates; a frozen constant far from the real calendar date reads
# as artificial drift/staleness to that logic. Rolling back from the real
# market_today() to the nearest trading day keeps this within a day or two
# of "now" (never more than a long weekend) while still guaranteeing the
# holiday guard never fires.
_FROZEN_TODAY = _nearest_trading_day_on_or_before(market_today())

# Captured before any fixture ever runs, so it stays the one true identity
# every `from backend.dates import market_today` binding across backend.*
# can be recognized by, even after repeated freeze/restore cycles.
_REAL_MARKET_TODAY = market_today

# Attribute names to skip while sweeping THIS module's own globals below —
# without this, the sweep would find `_REAL_MARKET_TODAY`'s own value
# trivially `is _REAL_MARKET_TODAY` and clobber the sentinel mid-loop,
# silently breaking every comparison the rest of that same pass makes
# (clock_guard.py hits the identical footgun for its own sentinel, and
# sidesteps it by excluding its whole module — not an option here, since
# this module's actual `market_today` binding, unlike clock_guard's, DOES
# need patching).
_SWEEP_EXEMPT_ATTRS = frozenset({"_REAL_MARKET_TODAY", "_frozen_market_today"})


def _frozen_market_today() -> datetime.date:
    return _FROZEN_TODAY


def _market_today_bindings(target) -> list[tuple]:
    """Every currently-loaded backend.* (or this module's own) (module,
    attr) pair whose value `is target` — shared by the freeze sweep (target
    = the real function, to find what still needs patching) and by
    TestMarketTodayFreezeIsDayInvariant (target = the real function, to
    prove nothing does anymore, #910)."""
    found = []
    for name, mod in list(sys.modules.items()):
        if mod is None or name == "backend.backtest.clock_guard":
            continue
        if not (name == "backend" or name.startswith("backend.") or name == __name__):
            continue
        for attr, value in list(vars(mod).items()):
            if attr in _SWEEP_EXEMPT_ATTRS:
                continue
            if value is target:
                found.append((mod, attr))
    return found


@pytest.fixture(autouse=True)
def _pin_market_today(monkeypatch):
    """This whole file computes relative dates (expiry = market_today() + N
    days, staleness windows, etc.) and relies on run_executor_evening's own
    default `today` (also market_today()) landing on an actual trading day —
    the holiday guard (executor.py) correctly refuses to trade otherwise.
    Reading the real wall clock made large parts of this file fail
    deterministically on any actual Saturday/Sunday (confirmed: a completely
    unrelated flex_audit.py change surfaced dozens of failures here purely
    because it happened to be run on a real weekend).

    #910: every consumer does its own `from backend.dates import
    market_today`, a separate name binding that patching
    `backend.dates.market_today` alone does not reach (same subtlety
    clock_guard.py documents for the backtest replay guard) — so this sweeps
    every already-imported `backend.*` module and replaces each binding that
    still holds the real function, by identity, not just executor's. That
    also patches `backend.dates.market_today` itself, which is what the
    handful of call-time `from backend.dates import market_today` imports
    (restore_drill.py, gateway_lifecycle.py, fill_check.py) resolve against.

    This test module's OWN binding needs the identical by-object treatment,
    not a string-path monkeypatch: `backend/tests/` has no `__init__.py`, so
    pytest's default (prepend) import mode loads this file as the bare
    module `test_executor`, not `backend.tests.test_executor`. Patching the
    dotted path via a string target makes monkeypatch import (and patch) a
    SECOND, unused module object under that qualified name — a silent no-op
    against the module actually running the tests. That bug was invisible
    on weekdays (the frozen day and the real day coincide) and only
    surfaced on a real Saturday/Sunday, when this file's own fixtures
    silently reverted to unpinned real-clock dates while executor.py's
    reads stayed correctly pinned — exactly the split the #910 repro
    showed. A test that needs a different `today` (e.g. to exercise a date
    crossing) overrides it locally with its own monkeypatch — same escape
    hatch as before.

    backend.backtest.clock_guard is deliberately excluded: it keeps its own
    `_REAL_MARKET_TODAY` sentinel (by the same name) for its poison/restore
    bookkeeping, unrelated to this freeze. This module's OWN `_REAL_MARKET_TODAY`
    /`_frozen_market_today` names are exempt from the sweep for the same
    reason (`_SWEEP_EXEMPT_ATTRS`): the sweep runs over this module too, and
    `_REAL_MARKET_TODAY`'s value trivially `is` itself — patch it like any
    other match and every comparison for the REST of that same pass silently
    starts checking identity against the frozen callable instead of the real
    one, under-patching whatever sys.modules happened to still be ahead in
    iteration order."""
    for mod, attr in _market_today_bindings(_REAL_MARKET_TODAY):
        monkeypatch.setattr(mod, attr, _frozen_market_today)
    # #868: the telemetry-persist path merges the SEEDED real-world macro
    # calendar (CPI/FOMC) into catalyst_dates, and _FROZEN_TODAY tracks the
    # real clock — so whenever the real date drifts within 14 days of a real
    # seeded event, the macro blackout (eligibility.py) empties most books'
    # candidates and this file fails for ~3 weeks a cycle. Tests declare
    # their catalysts explicitly through telemetry; the seeded merge stays
    # out of the rig. Blackout behavior itself is covered by dedicated tests
    # with explicit dates.
    monkeypatch.setattr(operator_mod, "merge_catalysts", lambda existing, today: existing)
    # #875: backend/assignment_defense.py's entry_ex_div_block checks
    # EX_DIV_CALENDAR against the rig's rolling _FROZEN_TODAY on every scan.
    # As _FROZEN_TODAY + DTE sweeps real-world quarterly SPY/IWM ex-div dates,
    # short-call playbooks silently drop out of the default rig. Ex-div
    # behavior is covered by dedicated tests with explicit dates; neutralize
    # the check in the default executor rig.
    monkeypatch.setattr(opportunity_mod, "entry_ex_div_block", lambda *args, **kwargs: None)


class TestMarketTodayFreezeIsDayInvariant:
    """#910 tripwires: this file went red only on real Saturdays/Sundays
    because _pin_market_today's sweep was incomplete AND its patch of this
    module's own binding was a silent no-op (see the fixture's docstring).
    Both defects were invisible on weekdays, so a weekday CI run proves
    nothing about them — these assert the mechanism directly instead of
    waiting for the calendar to catch it again."""

    def test_no_backend_module_still_holds_the_real_market_today(self):
        # Runs AFTER the autouse _pin_market_today fixture already swept —
        # any surviving `is _REAL_MARKET_TODAY` binding is one the sweep
        # missed (a new module imported before pytest even collected this
        # file would still be caught; one that does something other than
        # `from backend.dates import market_today` at call time would not).
        stale = [f"{mod.__name__}.{attr}" for mod, attr in _market_today_bindings(_REAL_MARKET_TODAY)]
        assert stale == []

    @pytest.mark.parametrize(
        "weekend_day",
        [datetime.date(2026, 8, 29), datetime.date(2026, 8, 30)],  # the #910 repro's actual Sat/Sun
        ids=["saturday", "sunday"],
    )
    def test_nearest_trading_day_rolls_either_weekend_day_back_to_a_weekday(self, weekend_day):
        # _FROZEN_TODAY's own rollback helper, exercised directly against
        # the two days #910 actually failed on — proves the day this file
        # freezes to is never itself a Saturday or Sunday, regardless of
        # which weekend day the real clock happens to read at collection.
        rolled = _nearest_trading_day_on_or_before(weekend_day)
        assert is_trading_day(rolled)
        assert rolled <= weekend_day


@pytest.fixture(autouse=True)
def _keep_stored_spy_ivr(monkeypatch):
    """#989: refresh_market_state now ranks SPY's IVR from index_history and
    DROPS it when the history is too short to rank. This file's fixture
    stores SPY at 25.0 with no SPY closes — the value a prior nightly
    refresh would have written — and its entry tests are calibrated to it
    (bull spreads eligible at min_ivr 20, condor not). Keep the stored map
    as-is here; the ranking path itself is under test in test_operator.py."""

    async def _stored(session, existing):
        return dict(existing)

    monkeypatch.setattr(operator_mod, "automated_ivrs", _stored)


@pytest.fixture(autouse=True)
def _stub_quote_detail(monkeypatch):
    """No test may contact the Gateway; placement fixtures override explicitly."""
    monkeypatch.setattr(executor_mod, "fetch_options_quote_detail", lambda occs: {})


class TestBookEntryTelemetry:
    async def _prepare(
        self,
        maker: async_sessionmaker[AsyncSession],
        *,
        count: int = 1,
        ivr: float = 25.0,
        rv20: float | None = None,
    ) -> None:
        async with maker() as session:
            books = (await session.execute(select(BookModel))).scalars().all()
            for book in books:
                book.status = "ACTIVE" if book.id in ["B01", "B02", "B03"][:count] else "RETIRED"
                book.config = {
                    "engine_variant": "V0",
                    "underlying": "XSP",
                    "ignore_regime": ivr < 5,
                    "playbook_ids": ["spy_iron_condor_v1" if ivr < 5 else "spy_bull_put_spread_v1"],
                }
            state = await session.get(MarketStateModel, 1)
            assert state is not None
            state.underlying_ivrs = {"SPY": ivr}
            if rv20 is not None:
                state.spy_rv20 = rv20
            await session.commit()

    async def _night(
        self, maker: async_sessionmaker[AsyncSession], broker: FakeBroker, *, live: bool = True
    ) -> executor_mod.ExecutorRunSummary:
        summary = executor_mod.ExecutorRunSummary(run_started_at=executor_mod._now(), run_date="2026-09-08")
        async with maker() as session:
            state = await session.get(MarketStateModel, 1)
            assert state is not None
            await executor_mod._layer_c_entries(
                session, broker, state, {"V0": "CALM_BULL"}, live, summary, datetime.date(2026, 9, 8)
            )
        return summary

    @pytest.mark.asyncio
    async def test_vrp_reason_survives_scan(self, session_maker: async_sessionmaker[AsyncSession]) -> None:
        # ivr < 5 selects the seeded iron condor (see _prepare); RV20 13.5
        # against VIX 14.5 leaves 1.0 vol point, under the 2.0 floor.
        await self._prepare(session_maker, ivr=1.0, rv20=13.5)
        summary = await self._night(session_maker, FakeBroker())
        assert not summary.entries_placed
        events = await _audits(session_maker, "ENTRY_NOT_TAKEN")
        assert len(events) == 1
        assert events[0].book_id == "B01"
        assert events[0].payload["stage"] == "ineligible"
        # Verbatim, not a substring match: the reason is candidate.suppressed_
        # reason exactly, since that string is recorded in no other audit
        # event (#987 H1's 226-book-night bucket).
        assert events[0].payload["reason"] == (
            "Entry filter: VRP=1.0 below the 2.0 vol-point floor (VIX 14.5 − RV20 13.5) "
            "— the premium on offer does not pay for the risk."
        )
        assert events[0].payload["run_date"] == "2026-09-08"

    @pytest.mark.asyncio
    async def test_portfolio_block_is_attributed(self, session_maker: async_sessionmaker[AsyncSession]) -> None:
        from backend.models import OpportunityScanResult

        await self._prepare(session_maker)
        with patch.object(
            executor_mod,
            "scan_opportunities",
            return_value=OpportunityScanResult(
                portfolio_blocked=True, block_reason="portfolio capital exhausted", candidates=[]
            ),
        ):
            await self._night(session_maker, FakeBroker())
        events = await _audits(session_maker, "ENTRY_NOT_TAKEN")
        assert len(events) == 1
        assert events[0].payload["stage"] == "scan_blocked"
        assert events[0].payload["reason"] == "portfolio capital exhausted"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("missing", [True, False])
    async def test_unpriceable_leg_evidence(
        self, session_maker: async_sessionmaker[AsyncSession], missing: bool
    ) -> None:
        await self._prepare(session_maker)
        captured_at = datetime.datetime.now(datetime.UTC) - datetime.timedelta(seconds=90)

        def quotes(symbols: list[str]) -> dict[str, LegQuote]:
            result = _quote_details(_priced(symbols))
            if missing:
                del result[symbols[0]]
            else:
                result[symbols[0]] = LegQuote(None, None, None, captured_at)
            return result

        with patch.object(executor_mod, "fetch_options_quote_detail", side_effect=quotes):
            await self._night(session_maker, FakeBroker())
        events = await _audits(session_maker, "CANDIDATE_UNPRICEABLE")
        assert len(events) == 1
        payload = events[0].payload
        assert payload["leg"].startswith("XSP")
        assert payload["missing_field"] == ("quote" if missing else "mid")
        assert payload["reason"] == ("chain snapshot absent" if missing else "leg unpriceable")
        if missing:
            assert payload["snapshot_age_seconds"] is None
        else:
            assert payload["snapshot_age_seconds"] >= 90
        (outcome,) = await _audits(session_maker, "ENTRY_NOT_TAKEN")
        assert outcome.payload["stage"] == "unpriceable"

    @pytest.mark.asyncio
    async def test_limit_and_observed_mid_use_one_snapshot(
        self, session_maker: async_sessionmaker[AsyncSession]
    ) -> None:
        await self._prepare(session_maker)

        def quotes(symbols: list[str]) -> dict[str, LegQuote]:
            return {
                occ: LegQuote(mid - 0.01, mid + (0.018 if i == 0 else 0.01), mid)
                for i, (occ, mid) in enumerate(_priced(symbols).items())
            }

        with patch.object(executor_mod, "fetch_options_quote_detail", side_effect=quotes) as fetch:
            await self._night(session_maker, FakeBroker())
        assert fetch.call_count == 1
        async with session_maker() as session:
            (order,) = (await session.execute(select(OrderModel).filter_by(action="OPEN"))).scalars().all()
        assert order.limit_price != pytest.approx(order.decision_midpoint)
        legs = order.quote_snapshot["legs"]
        expected = sum((leg["bid"] + leg["ask"]) / 2 * (1 if leg["action"] == "BUY" else -1) for leg in legs)
        assert order.decision_midpoint == pytest.approx(expected)
        assert order.limit_price == round(sum(leg["mid"] * (1 if leg["action"] == "BUY" else -1) for leg in legs), 2)
        (event,) = await _audits(session_maker, "ORDER_SUBMITTED")
        assert event.payload["decision_midpoint"] == pytest.approx(expected)
        assert event.payload["limit"] == order.limit_price
        assert not await _audits(session_maker, "ENTRY_NOT_TAKEN")

    @pytest.mark.asyncio
    async def test_second_book_broker_error_does_not_starve_third(
        self, session_maker: async_sessionmaker[AsyncSession]
    ) -> None:
        from backend.broker import BrokerError, SpreadOrder

        class SecondBookFails(FakeBroker):
            def place_spread(
                self, spread: SpreadOrder, ref: str, profit_target_price: float | None = None
            ) -> PlacedOrder:
                if ref.startswith("basis:B02:"):
                    raise BrokerError("fixture connection dropped")
                return super().place_spread(spread, ref, profit_target_price)

        await self._prepare(session_maker, count=3)
        broker = SecondBookFails()
        with (
            patch.object(
                executor_mod.random.Random, "shuffle", side_effect=lambda books: books.sort(key=lambda b: b.id)
            ),
            patch.object(
                executor_mod, "fetch_options_quote_detail", side_effect=lambda syms: _quote_details(_priced(syms))
            ),
            _no_collisions(),
        ):
            await self._night(session_maker, broker)
        assert [ref.split(":")[1] for _, ref, _ in broker.placed] == ["B01", "B03"]
        (skip,) = await _audits(session_maker, "BOOK_SKIPPED_BROKER_ERROR")
        assert skip.book_id == "B02"
        assert skip.payload == {"exception_class": "BrokerError", "message": "fixture connection dropped"}
        (outcome,) = await _audits(session_maker, "ENTRY_NOT_TAKEN")
        assert outcome.book_id == "B02"
        assert "fixture connection dropped" in outcome.payload["reason"]
        assert await _audits(session_maker, "ORDER_REJECTED")
        async with session_maker() as session:
            rejected = (await session.execute(select(OrderModel).filter_by(book_id="B02"))).scalars().all()
        assert len(rejected) == 2
        assert all(order.status == "REJECTED" for order in rejected)

    @pytest.mark.asyncio
    async def test_non_broker_exception_rolls_back_before_the_finally_writes_its_row(
        self, session_maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # #987 L1: a non-BrokerError exception (here, a real NOT NULL
        # IntegrityError) must leave the session rolled back before the
        # `finally` does its own audit + commit — otherwise that commit
        # raises PendingRollbackError, which becomes the exception this test
        # (and a real run's crash alert) sees instead of the original fault.
        from sqlalchemy.exc import IntegrityError

        from backend.models import OpportunityScanResult

        await self._prepare(session_maker)
        monkeypatch.setattr(
            executor_mod,
            "scan_opportunities",
            lambda **kwargs: OpportunityScanResult(portfolio_blocked=True, block_reason="x", candidates=[]),
        )
        original_audit = executor_mod._audit

        async def _bad_audit(session, event_type, book_id, payload):
            if event_type == "SCAN_BLOCKED":
                session.add(
                    AuditEventModel(
                        run_at=executor_mod._now(), book_id=book_id, event_type=None, actor="executor", payload={}
                    )
                )
                await session.flush()
                return
            await original_audit(session, event_type, book_id, payload)

        monkeypatch.setattr(executor_mod, "_audit", _bad_audit)
        with pytest.raises(IntegrityError):
            await self._night(session_maker, FakeBroker())
        events = await _audits(session_maker, "ENTRY_NOT_TAKEN")
        assert len(events) == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize("stage", ["preview_refused", "submission_blocked", "no_candidate", "scan_blocked"])
    async def test_remaining_outcome_stages(
        self, session_maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch, stage: str
    ) -> None:
        from backend.broker import BrokerError
        from backend.models import OpportunityScanResult

        await self._prepare(session_maker)
        broker = FakeBroker()
        if stage == "preview_refused":
            monkeypatch.setattr(broker, "fail_preview", BrokerError("missing trading permissions"), raising=False)
        if stage == "submission_blocked":
            # HALT_ENTRIES is checked at the choke point right before
            # placement (assert_entries_allowed), after preview and book
            # gates both already passed — the deepest a candidate can get.
            async with session_maker() as session:
                control = await session.get(TradingControlModel, "B01")
                assert control is not None
                control.state = "HALT_ENTRIES"
                await session.commit()
        if stage == "no_candidate":
            monkeypatch.setattr(
                executor_mod,
                "scan_opportunities",
                lambda **kwargs: OpportunityScanResult(portfolio_blocked=False, candidates=[]),
            )
        monkeypatch.setattr(executor_mod, "fetch_options_quote_detail", lambda syms: _quote_details(_priced(syms)))
        await self._night(session_maker, broker, live=stage != "scan_blocked")
        (event,) = await _audits(session_maker, "ENTRY_NOT_TAKEN")
        assert event.payload["stage"] == stage
        assert event.payload["reason"]
        assert not broker.placed

    def test_deepest_stage_retains_all_equal_stage_reasons(self) -> None:
        outcome = executor_mod.EntryOutcome()
        outcome.record("ineligible", "IVR")
        outcome.record("unpriceable", "missing quote")
        outcome.record("ineligible", "regime")
        outcome.record("unpriceable", "zero mid")
        outcome.record("unpriceable", "zero mid")
        assert outcome.stage == "unpriceable"
        assert outcome.reasons == ["missing quote", "zero mid"]

    def test_shallow_gated_after_deeper_preview_refused_does_not_overwrite(self) -> None:
        # #987 H1: "gated" fires both before the quote fetch (playbook dedup,
        # spec-hard-block) and after the broker preview (duplicate order,
        # book gates) — two different real depths sharing one name. A book
        # with one candidate refused at preview and a second candidate
        # dedup-gated must keep the preview refusal, because dedup-gated is
        # the SHALLOWER of the two despite firing second here.
        outcome = executor_mod.EntryOutcome()
        outcome.record("preview_refused", "candidate A preview refused (infra: timeout)")
        outcome.record("gated", "candidate B dedup (open: p_1)")
        assert outcome.stage == "preview_refused"
        assert outcome.reasons == ["candidate A preview refused (infra: timeout)"]

    def test_book_gated_after_preview_refused_overwrites(self) -> None:
        # The mirror case: "book_gated" (duplicate order / book gates) fires
        # strictly after the broker preview, so it IS deeper than a sibling
        # candidate's preview refusal and correctly overwrites it.
        outcome = executor_mod.EntryOutcome()
        outcome.record("preview_refused", "candidate A preview refused (infra: timeout)")
        outcome.record("book_gated", "candidate B DUPLICATE_ORDER")
        assert outcome.stage == "book_gated"
        assert outcome.reasons == ["candidate B DUPLICATE_ORDER"]

    def test_catalyst_blocked_survives_a_deeper_sibling_refusal(self) -> None:
        # #1000: a book with two playbooks tonight — one catalyst-filtered
        # at "ineligible", the other refused deeper at "gated" — must not
        # lose the catalyst-block marker just because "gated" overwrites
        # outcome.reasons for the digest's stage/reason display. The digest's
        # _catalyst_confound reads catalyst_blocked, not outcome.reasons, so
        # it stays True regardless of which stage ends up deepest.
        outcome = executor_mod.EntryOutcome()
        outcome.record(
            "ineligible", "Entry filter: catalyst within 14 DTE — this playbook blocks new entries around events."
        )
        outcome.record("gated", "candidate B dedup (open: p_1)")
        assert outcome.stage == "gated"
        assert outcome.reasons == ["candidate B dedup (open: p_1)"]
        assert outcome.catalyst_blocked is True

    @pytest.mark.asyncio
    async def test_two_candidates_at_different_stages_write_one_row_naming_the_deeper(
        self, session_maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from backend.broker import BrokerError

        await self._prepare(session_maker)
        async with session_maker() as session:
            book = (await session.execute(select(BookModel).filter_by(status="ACTIVE"))).scalars().one()
            book.config = {**book.config, "playbook_ids": ["spy_bull_put_spread_v1", "spy_bear_call_spread_v1"]}
            await session.commit()
        broker = FakeBroker()
        broker.fail_preview = BrokerError("missing trading permissions")
        monkeypatch.setattr(executor_mod, "fetch_options_quote_detail", lambda syms: _quote_details(_priced(syms)))
        recorded: list[tuple[str, str]] = []
        original_record = executor_mod.EntryOutcome.record

        def _spy_record(self, stage: str, reason: str) -> None:
            recorded.append((stage, reason))
            original_record(self, stage, reason)

        monkeypatch.setattr(executor_mod.EntryOutcome, "record", _spy_record)
        await self._night(session_maker, broker)
        # spy_bear_call_spread_v1 requires a BELOW_SMA20 trend that this
        # fixture's telemetry (SPY above its SMA20) does not satisfy —
        # ineligible; spy_bull_put_spread_v1 is eligible and reaches (and is
        # refused by) the broker preview — deeper. Both stages must actually
        # have been reached (not just the winning one) for this to prove
        # collapsing, not merely a single-candidate refusal.
        stages_hit = {stage for stage, _ in recorded}
        assert "ineligible" in stages_hit
        assert "preview_refused" in stages_hit
        events = await _audits(session_maker, "ENTRY_NOT_TAKEN")
        assert len(events) == 1
        assert events[0].payload["stage"] == "preview_refused"
        # The shallower ineligible reason is dropped — deepest-wins keeps only
        # the preview refusal, exactly one reason, not both candidates'.
        assert len(events[0].payload["reasons"]) == 1
        assert "preview refused" in events[0].payload["reasons"][0].lower()
        assert not broker.placed

    @pytest.mark.asyncio
    async def test_catalyst_confound_marker_survives_a_deeper_sibling_playbook(
        self, session_maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # #1000: two playbooks, DIVERGENT block_catalyst_14dte, on the same
        # book the same night. spy_bull_put_spread_v1 keeps its seeded
        # block_catalyst_14dte=True and is blocked by the catalyst filter
        # (ineligible); xsp_tail_put_v1 (block_catalyst_14dte=False already,
        # enabled=True here) passes every filter and hard-blocks on
        # MAX_LOSS_EXCEEDED at spec generation — "gated", deeper than
        # ineligible. The catalyst-block marker must survive that deeper
        # overwrite so digest.py's _catalyst_confound still counts the
        # book-night.
        from backend.models import PlaybookDefinitionModel

        await self._prepare(session_maker)
        async with session_maker() as session:
            book = (await session.execute(select(BookModel).filter_by(status="ACTIVE"))).scalars().one()
            book.config = {
                **book.config,
                "playbook_ids": ["spy_bull_put_spread_v1", "xsp_tail_put_v1"],
                # xsp_tail_put_v1 (HEDGE role, LONG_PUT) isn't in CALM_BULL's
                # regime matrix — bypass the regime gate so it reaches spec
                # generation instead of being suppressed even earlier.
                "ignore_regime": True,
            }
            state = await session.get(MarketStateModel, 1)
            assert state is not None
            state.catalyst_dates = ["2026-09-10"]
            tail_put = (
                (await session.execute(select(PlaybookDefinitionModel).filter_by(id="xsp_tail_put_v1"))).scalars().one()
            )
            tail_put.enabled = True
            await session.commit()
        broker = FakeBroker()
        monkeypatch.setattr(executor_mod, "fetch_options_quote_detail", lambda syms: _quote_details(_priced(syms)))
        await self._night(session_maker, broker)
        (event,) = await _audits(session_maker, "ENTRY_NOT_TAKEN")
        # xsp_tail_put_v1's spec hard-blocks on MAX_LOSS_EXCEEDED — "gated",
        # strictly deeper than bull_put_spread_v1's "ineligible".
        assert event.payload["stage"] == "gated"
        # The catalyst reason itself is gone from `reasons` (deepest-wins)
        # but the confound marker must not be — that's exactly the bug.
        assert not any("catalyst" in r.lower() for r in event.payload["reasons"])
        assert event.payload["catalyst_blocked"] is True
        assert not broker.placed

    @pytest.mark.asyncio
    async def test_one_candidate_placed_suppresses_the_row_despite_a_sibling_refusal(
        self, session_maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The entries_placed guard (executor.py's per-book `finally`): a book
        # that places an entry from ANY candidate gets no ENTRY_NOT_TAKEN row,
        # even though a sibling candidate in the same book was refused.
        await self._prepare(session_maker)
        async with session_maker() as session:
            book = (await session.execute(select(BookModel).filter_by(status="ACTIVE"))).scalars().one()
            book.config = {**book.config, "playbook_ids": ["spy_bull_put_spread_v1", "spy_bear_call_spread_v1"]}
            await session.commit()
        broker = FakeBroker()
        monkeypatch.setattr(executor_mod, "fetch_options_quote_detail", lambda syms: _quote_details(_priced(syms)))
        await self._night(session_maker, broker)
        assert len(broker.placed) == 1
        assert not await _audits(session_maker, "ENTRY_NOT_TAKEN")


class TestRunLock:
    @pytest.mark.asyncio
    async def test_held_lock_aborts_without_trading(self, session_maker, tmp_path):
        # H5 (#275): a concurrent run would double-close and double-adjust cash.
        (tmp_path / "executor.lock").write_text('{"pid": 1}')
        broker = FakeBroker()
        summary = await _run(session_maker, broker)
        assert broker.opened is False
        assert broker.placed == []
        assert any("RUN LOCK HELD" in n for n in summary.notes)
        assert await _audits(session_maker, "RUN_LOCK_HELD")

    @pytest.mark.asyncio
    async def test_stale_lock_is_broken_and_the_run_proceeds(self, session_maker, tmp_path):
        import os

        lock = tmp_path / "executor.lock"
        lock.write_text('{"pid": 1}')
        ancient = 1_000_000_000  # 2001 — far past the 2h staleness bound
        os.utime(lock, (ancient, ancient))
        broker = FakeBroker()
        summary = await _run(session_maker, broker)
        # The run proceeded (reconciliation ran; broker.close() resets .opened)
        assert summary.reconciliation == "CLEAN"
        assert not any("RUN LOCK HELD" in n for n in summary.notes)
        assert not lock.exists()  # released after the run

    @pytest.mark.asyncio
    async def test_stolen_lock_mid_run_aborts_before_the_next_phase(self, session_maker, tmp_path, monkeypatch):
        # #536: a losing verify-restore race in _break_stale can strand this
        # run's lock in the graveyard while a third contender takes the
        # path — this run keeps going holding nothing. Simulate the theft
        # between _settle_expired and the first phase-boundary refresh
        # (right before reconciliation) and assert the abort lands there:
        # no reconciliation, no closes, no entries.
        import json

        original_settle = executor_mod._settle_expired

        async def stealing_settle(session, summary):
            await original_settle(session, summary)
            (tmp_path / "executor.lock").write_text(json.dumps({"pid": 999, "token": "thief"}), encoding="utf-8")

        monkeypatch.setattr(executor_mod, "_settle_expired", stealing_settle)
        broker = FakeBroker()
        summary = await _run(session_maker, broker)
        assert summary.reconciliation == "SKIPPED"  # never ran — aborted first
        assert broker.placed == []
        assert broker.closed == []
        assert any("RUN LOCK LOST" in n for n in summary.notes)
        assert await _audits(session_maker, "RUN_LOCK_LOST")
        # Not ours any more — must not release the thief's lock.
        on_disk = json.loads((tmp_path / "executor.lock").read_text(encoding="utf-8"))
        assert on_disk["token"] == "thief"


class TestUnknownRefExecutions:
    @pytest.mark.asyncio
    async def test_unknown_ref_executions_reach_the_digest(self, session_maker):
        # #842: previously these sat silently in reconciliation_runs.
        # broker_snapshot — no digest note, nothing in the urgent push.
        broker = FakeBroker()
        broker.execution_rows = [
            FillInfo(
                exec_id="x_unknown",
                con_id=1,
                side="SLD",
                quantity=1.0,
                price=1.00,
                order_ref="manual-order-nobody-knows",
                commission=None,
                exec_time="2026-08-22T20:00:00+00:00",
            )
        ]
        summary = await _run(session_maker, broker)
        assert any(
            "1 broker execution(s) with unknown order refs" in n and "reconciliation run #" in n for n in summary.notes
        )
        assert await _audits(session_maker, "UNKNOWN_REF_EXECUTIONS")

    @pytest.mark.asyncio
    async def test_zero_unknown_ref_executions_adds_no_note(self, session_maker):
        broker = FakeBroker()
        summary = await _run(session_maker, broker)
        assert not any("unknown order refs" in n for n in summary.notes)
        assert not await _audits(session_maker, "UNKNOWN_REF_EXECUTIONS")


class TestBrokerDown:
    @pytest.mark.asyncio
    async def test_failure_is_audited_and_heartbeat_still_written(self, session_maker, tmp_path):
        broker = FakeBroker()
        broker.fail_open = ConnectionFailedError("gateway down")
        summary = await _run(session_maker, broker)
        assert summary.broker_ok is False
        rows = await _audits(session_maker, "EXECUTOR_BROKER_UNAVAILABLE")
        assert rows
        # #823 parity: a failure that captured nothing still writes the key —
        # an empty list, never a missing field.
        assert rows[0].payload["api_errors"] == []
        assert summary.broker_api_errors == []
        assert (tmp_path / "heartbeat.json").exists()

    @pytest.mark.asyncio
    async def test_captured_api_errors_reach_the_audit_payload_and_summary(self, session_maker, tmp_path):
        # #823: the 2026-08-24 failure — terminal exception anonymous, the
        # real cause (10141) only ever an API error event during connect.
        broker = FakeBroker()
        broker.fail_open = ConnectionFailedError(
            "Could not open IB Gateway session: TimeoutError()",
            api_errors=((10141, "Paper trading disclaimer must first be accepted for API connection."),),
        )
        summary = await _run(session_maker, broker)
        assert summary.broker_ok is False
        assert summary.broker_api_errors == [
            (10141, "Paper trading disclaimer must first be accepted for API connection.")
        ]
        rows = await _audits(session_maker, "EXECUTOR_BROKER_UNAVAILABLE")
        assert rows[0].payload["api_errors"] == [
            {"code": 10141, "message": "Paper trading disclaimer must first be accepted for API connection."}
        ]


class TestBrokerOpenNonBrokerErrorReleasesLock:
    @pytest.mark.asyncio
    async def test_non_broker_error_from_open_still_releases_the_executor_lock(self, session_maker, tmp_path):
        # #547: only `except BrokerError` guarded broker.open() — a
        # non-BrokerError escaping it (e.g. thread/factory construction
        # failing before open()'s own try/except runs) leaked the executor
        # lock until the 2h staleness break. Any exception must release it.
        broker = FakeBroker()
        broker.fail_open = RuntimeError("thread pool exhausted")
        with pytest.raises(RuntimeError, match="thread pool exhausted"):
            await _run(session_maker, broker)
        assert not (tmp_path / "executor.lock").exists()  # lock released, not leaked


class TestCrashNight:
    @pytest.mark.asyncio
    async def test_unexpected_crash_withholds_heartbeat_and_releases_lock(self, session_maker, tmp_path):
        # Audit II (#341): the finally-block heartbeat used to stamp a crashed
        # night healthy — silencing the 22:00 watchdog on exactly the night it
        # exists for. A crash now leaves the heartbeat stale and propagates to
        # the entrypoint, which alerts.
        broker = FakeBroker()

        def boom():
            raise RuntimeError("boom mid-run")

        broker.positions = boom
        with pytest.raises(RuntimeError, match="boom mid-run"):
            await _run(session_maker, broker)
        assert not (tmp_path / "heartbeat.json").exists()
        assert not (tmp_path / "executor.lock").exists()  # lock still released
        assert broker.opened is False  # broker.close() still ran


class TestOrderPathBrokerError:
    @pytest.mark.asyncio
    async def test_repeated_broker_errors_remain_under_run_level_halt_rules(self, session_maker):
        """Books continue independently; repeated rejections still latch a halt."""
        from backend.broker import BrokerError

        broker = FakeBroker()
        broker.fail_place = BrokerError("simulated competing-session 162")
        summary = await _run(session_maker, broker)
        assert summary.entries_placed == []
        rejected = await _audits(session_maker, "ORDER_REJECTED")
        assert len(rejected) > 1
        assert len({event.book_id for event in rejected}) == len(rejected)
        assert len(await _audits(session_maker, "BOOK_SKIPPED_BROKER_ERROR")) == len(rejected)
        assert await _audits(session_maker, "REPEATED_REJECTION")
        assert not await _audits(session_maker, "ENTRY_PHASE_ABORTED")
        # #933: the run-summary blocked= counter must count this skip too.
        assert any("rejected" in b.reason for b in summary.entries_blocked)


class TestBuildQuoteSnapshot:
    """#714: _build_quote_snapshot's pessimistic-edge-net math, isolated from
    the full nightly run — fill-at-bid for SELLs, fill-at-ask for BUYs (the
    side of the spread that's worse for us), same sign convention net_mid
    itself uses (BUY=+price, SELL=-price)."""

    def test_math_against_a_hand_computed_fixture(self):
        from backend.executor import ComboLeg, _build_quote_snapshot
        from backend.market_data import LegQuote

        # A 1-wide bull put: SELL the 610 (bid 1.20/ask 1.30), BUY the 605
        # (bid 0.20/ask 0.30). Pessimistic: SELL fills at bid 1.20 -> -1.20;
        # BUY fills at ask 0.30 -> +0.30. Net = -0.90 (a smaller credit than
        # the mid-priced net_mid would show).
        combo = [
            ComboLeg(occ="SHORT_OCC", action="SELL", direction="SHORT", ratio=1),
            ComboLeg(occ="LONG_OCC", action="BUY", direction="LONG", ratio=1),
        ]
        detail = {
            "SHORT_OCC": LegQuote(bid=1.20, ask=1.30, mid=1.25),
            "LONG_OCC": LegQuote(bid=0.20, ask=0.30, mid=0.25),
        }
        snap = _build_quote_snapshot(combo, detail)
        assert snap["pessimistic_edge_net"] == pytest.approx(-0.90)
        assert snap["quote_status"] == "delayed"
        assert len(snap["legs"]) == 2
        short_leg = next(leg for leg in snap["legs"] if leg["occ"] == "SHORT_OCC")
        assert short_leg["bid"] == 1.20
        assert short_leg["ask"] == 1.30
        assert short_leg["mid"] == 1.25

    def test_a_missing_leg_is_recorded_absent_and_nets_to_none(self):
        from backend.executor import ComboLeg, _build_quote_snapshot
        from backend.market_data import LegQuote

        combo = [
            ComboLeg(occ="SHORT_OCC", action="SELL", direction="SHORT", ratio=1),
            ComboLeg(occ="LONG_OCC", action="BUY", direction="LONG", ratio=1),
        ]
        # LONG_OCC never produced a usable field at the Gateway.
        detail = {"SHORT_OCC": LegQuote(bid=1.20, ask=1.30, mid=1.25)}
        snap = _build_quote_snapshot(combo, detail)
        assert snap["pessimistic_edge_net"] is None  # not a partial sum
        long_leg = next(leg for leg in snap["legs"] if leg["occ"] == "LONG_OCC")
        assert long_leg == {"occ": "LONG_OCC", "action": "BUY", "bid": None, "ask": None, "mid": None}

    def test_a_ratio_2_leg_scales_the_pessimistic_contribution(self):
        from backend.executor import ComboLeg, _build_quote_snapshot
        from backend.market_data import LegQuote

        # A BWB body (#132): ratio 2 on the SHORT leg.
        combo = [ComboLeg(occ="BODY_OCC", action="SELL", direction="SHORT", ratio=2)]
        detail = {"BODY_OCC": LegQuote(bid=1.00, ask=1.10, mid=1.05)}
        snap = _build_quote_snapshot(combo, detail)
        assert snap["pessimistic_edge_net"] == pytest.approx(-2.00)  # -1.00 (bid) * ratio 2


class TestCandidateEntrySkipAuditTripwire:
    """#933: ENTRY_PREVIEW_REFUSED audited a per-candidate skip in
    _try_place_entry without appending to summary.entries_blocked, so the
    "Executor run complete … blocked=N" line (and any digest consumer of
    entries_blocked) silently under-counted it. Source-inspects
    _try_place_entry — same pattern as #674's states.py vocabulary tripwire
    (test_state_vocabularies.py) — rather than driving every branch through
    execution, so a NEW skip branch that audits an event from the named set
    without also appending fails here immediately instead of waiting for
    someone to notice the summary line looks short."""

    @staticmethod
    def _audit_event_name(node: ast.expr) -> str | None:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.Name):
            return node.id
        return None

    def _block_calls(self, node: ast.If | ast.ExceptHandler) -> list[ast.Call]:
        calls = []
        for stmt in node.body:
            calls.extend(n for n in ast.walk(stmt) if isinstance(n, ast.Call))
        # #933 follow-up: an ast.If's orelse is a plain statement list, not
        # a walked block node, so a bare `else:` is invisible unless scanned
        # as its own pseudo-block here. Deliberately kept separate from
        # node.body above — merging the two would let an append in the
        # if-arm mask an unpaired audit in the else-arm.
        if isinstance(node, ast.If):
            for stmt in node.orelse:
                calls.extend(n for n in ast.walk(stmt) if isinstance(n, ast.Call))
        return calls

    def test_every_named_skip_audit_event_is_paired_with_a_blocked_append(self):
        from backend.executor import (
            CANDIDATE_ENTRY_NON_SKIP_AUDIT_EVENTS,
            CANDIDATE_ENTRY_SKIP_AUDIT_EVENTS,
            _try_place_entry,
        )

        func = ast.parse(textwrap.dedent(inspect.getsource(_try_place_entry))).body[0]
        seen_events: set[str] = set()
        missing: list[tuple[str, int]] = []
        for node in ast.walk(func):
            if not isinstance(node, (ast.If, ast.ExceptHandler)):
                continue
            calls = self._block_calls(node)
            audited = {
                self._audit_event_name(c.args[1])
                for c in calls
                if isinstance(c.func, ast.Name) and c.func.id == "_audit" and len(c.args) >= 2
            }
            relevant = audited & CANDIDATE_ENTRY_SKIP_AUDIT_EVENTS
            if not relevant:
                continue
            seen_events |= relevant
            appends_blocked = any(
                isinstance(c.func, ast.Attribute)
                and c.func.attr == "append"
                and isinstance(c.func.value, ast.Attribute)
                and c.func.value.attr == "entries_blocked"
                for c in calls
            )
            if not appends_blocked:
                missing.append((", ".join(sorted(relevant)), node.lineno))
        assert not missing, (
            "audit event(s) in CANDIDATE_ENTRY_SKIP_AUDIT_EVENTS with no matching "
            f"summary.entries_blocked.append in the same branch (event, line-in-function): {missing}"
        )
        # Every enumerated event must actually be audited somewhere in the
        # function — an event that's never audited is a stale/dead entry in
        # the named set, exactly the kind of drift this tripwire exists to
        # surface (state-enumeration review, AGENTS.md).
        assert seen_events == CANDIDATE_ENTRY_SKIP_AUDIT_EVENTS
        # Forward direction (#933 follow-up): seen_events above only proves
        # every *named* event is audited somewhere; it says nothing about an
        # audited event that was never named at all. Collect every _audit
        # call in the whole function independently — not from the per-block
        # loop above, which only walks If/ExceptHandler bodies and would
        # miss a top-level call like the success path's ORDER_SUBMITTED —
        # and require it to be consciously classified as skip or non-skip.
        all_audited = {
            self._audit_event_name(c.args[1])
            for c in ast.walk(func)
            if isinstance(c, ast.Call) and isinstance(c.func, ast.Name) and c.func.id == "_audit" and len(c.args) >= 2
        }
        assert all_audited == CANDIDATE_ENTRY_SKIP_AUDIT_EVENTS | CANDIDATE_ENTRY_NON_SKIP_AUDIT_EVENTS

    @pytest.mark.asyncio
    async def test_zero_mid_candidate_is_pinned_in_the_blocked_summary(self, session_maker):
        # The one enumerated skip with no dedicated behavioral test elsewhere:
        # a spread whose legs quote to an exact zero net_mid (2135, ahead of
        # the #621 sign gate) must still increment entries_blocked.
        from types import SimpleNamespace

        from backend.executor import ExecutorRunSummary, _try_place_entry

        def leg(action: str, strike: float) -> SimpleNamespace:
            return SimpleNamespace(
                action=action, option_type="PUT", strike=strike, expiration_date="2026-10-30", quantity=1
            )

        spec = SimpleNamespace(
            underlying="XSP",
            strategy_type="BULL_PUT_SPREAD",
            premium_direction="CREDIT",
            expiration_date="2026-10-30",
            max_loss_dollars=250.0,
            legs=[leg("SELL", 500.0), leg("BUY", 499.0)],
        )
        zero_mid_quotes = {"XSP261030P00500000": 1.00, "XSP261030P00499000": 1.00}
        broker = FakeBroker()
        summary = ExecutorRunSummary(run_started_at="2026-08-20T00:00:00+00:00", run_date="2026-08-20")
        async with session_maker() as session:
            book = await session.get(BookModel, "B34")
            playbook = (
                (await session.execute(select(PlaybookDefinitionModel).filter_by(id="spy_bull_put_spread_v1")))
                .scalars()
                .one()
                .to_schema()
            )
            with patch.object(executor_mod, "fetch_options_quote_detail", return_value=_quote_details(zero_mid_quotes)):
                ok = await _try_place_entry(session, broker, book, spec, playbook, summary)
            await session.commit()
        assert ok is True
        assert broker.placed == []
        (event,) = await _audits(session_maker, "CANDIDATE_UNPRICEABLE")
        assert event.payload["reason"] == "zero mid"
        assert any(b.book_id == "B34" and "zero mid" in b.reason for b in summary.entries_blocked)


class TestEntryPlacement:
    @pytest.mark.asyncio
    async def test_entries_placed_with_gtc_profit_taker(self, session_maker):
        broker = FakeBroker()
        summary = await _run(session_maker, broker)
        assert summary.reconciliation == "CLEAN"
        assert summary.entries_placed  # V0 books trade; V1/V2 blocked on INSUFFICIENT_DATA
        spread, ref, _tp = broker.placed[0]
        # #853 shuffles book order nightly, so the first placement can come
        # from any book — assert the ref shape, not a low-numbered winner.
        assert ref.startswith("basis:B")
        assert ref.endswith(":open")
        assert spread.net_limit_price != 0
        async with session_maker() as session:
            orders = (await session.execute(select(OrderModel))).scalars().all()
            gate_events = (await session.execute(select(GateEventModel))).scalars().all()
        entry_orders = [o for o in orders if o.action == "OPEN"]
        tp_orders = {o.order_ref: o for o in orders if o.order_ref.endswith(":tp")}
        # Every profit-taker prices off its entry's own frozen snapshot
        # (#260) — the book-RESOLVED pct, so B15's 25%-take override must
        # show up in its TP, not the base playbook's 50%. Checked for every
        # entry: #853's shuffle is seeded from secrets.randbits, so which
        # book's bull put lands first is a per-run coin flip (#916 — the
        # old "first bull put is a 50% take" assertion flaked on it).
        for entry in entry_orders:
            _, _, placed_tp = next(p for p in broker.placed if p[1] == entry.order_ref)
            pct = entry.combo_legs["playbook_snapshot"]["exit_rules"]["profit_take_pct"] / 100.0
            factor = (1 - pct) if entry.limit_price < 0 else (1 + pct)
            assert placed_tp == round(entry.limit_price * factor, 2)
        # The plain (50% take) bull put buys back at half the credit —
        # selected by its snapshot pct, not by shuffle position.
        bull_put = next(
            o
            for o in entry_orders
            if o.combo_legs["strategy_type"] == "BULL_PUT_SPREAD"
            and o.combo_legs["playbook_snapshot"]["exit_rules"]["profit_take_pct"] == 50.0
        )
        _, _, bp_tp = next(p for p in broker.placed if p[1] == bull_put.order_ref)
        assert bull_put.limit_price < 0  # credit
        assert bp_tp == round(bull_put.limit_price * 0.5, 2)
        # Every profit-taker child gets its own row (#258): a GTC order that
        # can fill weeks later must be visible to the fill sync.
        for entry in entry_orders:
            tp = tp_orders[f"{entry.order_ref}:tp"]
            assert tp.action == "CLOSE"
            assert tp.status == "SUBMITTED"
            assert tp.position_id is None  # linked at parent fill
            assert tp.encumbered_risk == 0.0
        assert all(o.status == "SUBMITTED" for o in orders)
        assert all(o.ib_perm_id for o in entry_orders)
        assert gate_events  # every placement went through logged gates

    @pytest.mark.asyncio
    async def test_quote_snapshot_persisted_on_entries_and_tp_children(self, session_maker, monkeypatch):
        # #714: decision-time per-leg bid/ask, captured alongside every
        # staged entry AND its GTC profit-taker child (the child prices off
        # the same decision, not a second fetch).
        def fake_quote_detail(occs):
            from backend.market_data import LegQuote

            return {occ: LegQuote(bid=mid - 0.05, ask=mid + 0.05, mid=mid) for occ, mid in _priced(occs).items()}

        monkeypatch.setattr(executor_mod, "fetch_options_quote_detail", fake_quote_detail)
        broker = FakeBroker()
        p1, p2, p3, _p4, p5 = _patches()
        with p1, p2, p3, p5:
            await run_executor_evening(session_maker=session_maker, broker_factory=lambda: broker)
        async with session_maker() as session:
            orders = (await session.execute(select(OrderModel))).scalars().all()
        entry_orders = [o for o in orders if o.action == "OPEN"]
        tp_orders = {o.order_ref: o for o in orders if o.order_ref.endswith(":tp")}
        assert entry_orders
        for entry in entry_orders:
            snap = entry.quote_snapshot
            assert snap is not None
            assert snap["quote_status"] == "delayed"
            assert snap["captured_at"]
            assert snap["legs"]
            assert all(leg["bid"] == leg["mid"] - 0.05 and leg["ask"] == leg["mid"] + 0.05 for leg in snap["legs"])
            assert snap["pessimistic_edge_net"] is not None
            tp = tp_orders[f"{entry.order_ref}:tp"]
            assert tp.quote_snapshot == snap  # the TP child shares the parent's decision-time snapshot

    @pytest.mark.asyncio
    async def test_quote_snapshot_records_a_missing_leg_as_absent_not_fabricated(self, session_maker, monkeypatch):
        # A Gateway that produced nothing for a leg must show up as that
        # leg's bid/ask/mid all None and pessimistic_edge_net None — never a
        # plausible-looking number computed from whatever WAS available.
        monkeypatch.setattr(executor_mod, "fetch_options_quote_detail", lambda occs: {})
        broker = FakeBroker()
        p1, p2, p3, _p4, p5 = _patches()
        with p1, p2, p3, p5:
            await run_executor_evening(session_maker=session_maker, broker_factory=lambda: broker)
        async with session_maker() as session:
            orders = (await session.execute(select(OrderModel))).scalars().all()
        entry_orders = [o for o in orders if o.action == "OPEN"]
        assert not entry_orders
        events = await _audits(session_maker, "CANDIDATE_UNPRICEABLE")
        assert events
        for event in events:
            snap = event.payload["quote_snapshot"]
            assert snap["pessimistic_edge_net"] is None
            assert all(leg["bid"] is None and leg["ask"] is None and leg["mid"] is None for leg in snap["legs"])

    @pytest.mark.asyncio
    async def test_a_missing_rv20_stands_the_whole_night_down(self, session_maker):
        """#1035 fail-closed, end to end.

        RV20 needs 21 sessions of SPY index_history. When it is not there —
        a fresh database, a run of failed fetches — refresh_market_state
        writes 0.0, and a VRP gate that treated 0.0 as "quiet market" would
        read VIX - 0 as the richest premium ever recorded and open every
        book at once. It must hold instead, and say why.
        """
        broker = FakeBroker()
        await _run(session_maker, broker, rv20=None)
        # Every book that carries the gate stands down. Two do not, and both
        # are correct: B16 is the control that lifts it (min_vrp=None), and
        # B32's tail hedge BUYS premium rather than selling it, so a floor
        # demanding rich premium was never its gate to begin with.
        assert broker.placed
        assert {ref.split(":")[1] for _, ref, *_ in broker.placed} == {"B16", "B32"}
        events = await _audits(session_maker, "ENTRY_NOT_TAKEN")
        assert events
        assert not {"B16", "B32"} & {e.book_id for e in events}
        # Reasons are aggregated per book (one row can carry several
        # candidates' refusals joined by "; "), so match on the sentence.
        held = "Entry filter: no RV20 recorded — the VRP gate cannot be evaluated, so entries are held."
        # The books whose only candidate is a premium seller name the hold
        # outright; a book that also scans a debit spread reports that
        # candidate's own refusal instead, since the aggregation keeps one
        # reason per book.
        held_books = {e.book_id for e in events if held in e.payload["reason"]}
        assert held_books >= {"B11", "B18"}
        # B09 (IWM) and B10 (GLD) are NOT held: the gate is SPY-only, so a
        # missing SPY RV20 says nothing about whether their books may trade.
        assert not held_books & {"B09", "B10", "B22"}

    @pytest.mark.asyncio
    async def test_xsp_books_trade_xsp_contracts(self, session_maker):
        broker = FakeBroker()
        await _run(session_maker, broker)
        xsp_refs = [(s, r) for s, r, _ in broker.placed if s.underlying == "XSP"]
        spy_refs = [(s, r) for s, r, _ in broker.placed if s.underlying == "SPY"]
        assert xsp_refs and spy_refs  # B01 (XSP) and B04 (SPY) both traded
        assert all(occ.startswith("XSP") for s, _ in xsp_refs for occ, _a, _r in s.legs)

    @pytest.mark.asyncio
    async def test_ex_div_calendar_neutralized_in_default_rig(self, session_maker):
        # #875: verify the default rig produces SPY short-call candidates even
        # when market_today() sits right before a real seeded ex-div date (e.g.
        # 2026-09-18) where unmocked entry_ex_div_block would hard-block.
        from backend.assignment_defense import entry_ex_div_block as real_ex_div_block
        from backend.models import MarketStateSchema, PlaybookDefinitionSchema, PortfolioConfigSchema
        from backend.opportunity import generate_trade_spec

        # 1. Unmocked check against the seeded calendar would hard-block:
        real_block = real_ex_div_block(
            "SPY",
            has_short_call=True,
            today=datetime.date(2026, 9, 1),
            expiration=datetime.date(2026, 10, 5),
        )
        assert real_block is not None
        assert "goes ex-dividend 2026-09-18" in real_block

        # 2. In the rig (where entry_ex_div_block is neutralized in
        # opportunity_mod), short-call specs are generated without an
        # EX_DIV_ASSIGNMENT hard block:
        pb_dict = next(p for p in SEED_PLAYBOOKS if p["id"] == "spy_bull_call_spread_v1")
        pb = PlaybookDefinitionSchema.model_validate(pb_dict)
        market_state = MarketStateSchema(
            current_regime="CALM_BULL",
            spy_price=760.0,
            spy_sma20=750.0,
            vix_close=14.5,
            spy_daily_return=0.004,
            catalyst_dates=[],
        )
        config = PortfolioConfigSchema(
            account=SEED_PORTFOLIO_CONFIG["account"],
            risk_profile=SEED_PORTFOLIO_CONFIG["risk_profile"],
            portfolio_greek_limits=SEED_PORTFOLIO_CONFIG["portfolio_greek_limits"],
        )
        result = generate_trade_spec(
            pb,
            market_state,
            positions=[],
            portfolio_config=config,
            today=datetime.date(2026, 9, 1),
        )
        assert not any(b.check == "EX_DIV_ASSIGNMENT" for b in result.hard_blocks)

    @pytest.mark.asyncio
    async def test_v1_v2_books_blocked_without_history(self, session_maker):
        broker = FakeBroker()
        summary = await _run(session_maker, broker)
        blocked_books = {b.book_id for b in summary.entries_blocked}
        assert {"B02", "B03", "B05", "B06"} <= blocked_books  # variant reading unavailable
        assert await _audits(session_maker, "ENTRIES_BLOCKED_STALE_DATA")

    @pytest.mark.asyncio
    async def test_consensus_book_abstains_when_engines_disagree(self, session_maker):
        # B29 (#316): only V0 has a reading in the default rig (V1-V3 are
        # INSUFFICIENT_DATA), so consensus is 1/3 — the book must sit out.
        broker = FakeBroker()
        summary = await _run(session_maker, broker)
        assert not any(r.startswith("basis:B29:") for _, r, _ in broker.placed)
        assert any(b.book_id == "B29" and "consensus 1/3" in b.reason for b in summary.entries_blocked)
        (event,) = await _audits(session_maker, "ENTRIES_BLOCKED_NO_CONSENSUS")
        assert event.book_id == "B29"
        assert event.payload["votes"] == 1 and event.payload["required"] == 3

    @pytest.mark.asyncio
    async def test_consensus_book_trades_when_engines_agree(self, session_maker):
        agreeing = {"V0": "CALM_BULL", "V1": "CALM_BULL", "V2": "CALM_BULL", "V3": "TRENDING_BEAR"}
        broker = FakeBroker()
        p1, p2, p3, p4, p5 = _patches()
        with (
            p1,
            p2,
            p3,
            p4,
            p5,
            _no_collisions(),
            patch.object(executor_mod, "persist_regime_readings", return_value=agreeing),
        ):
            summary = await run_executor_evening(session_maker=session_maker, broker_factory=lambda: broker)
        # #933: fixing the entries_blocked append on the sign-inverted
        # CANDIDATE_UNPRICEABLE branch (a per-candidate skip, unrelated to
        # consensus) surfaced a real B29 candidate that was always being
        # skipped here, just never counted. Scope this assertion to the
        # consensus reason this test is actually about — B29 having an
        # unrelated per-candidate skip alongside a placement is expected.
        assert not any(b.book_id == "B29" and "consensus" in b.reason for b in summary.entries_blocked)
        assert not await _audits(session_maker, "ENTRIES_BLOCKED_NO_CONSENSUS")
        assert any(r.startswith("basis:B29:") for _, r, _ in broker.placed)

    @pytest.mark.asyncio
    async def test_cross_book_collision_skips_before_preview(self, session_maker):
        # #853: the default rig's playbooks converge on the same mock chain,
        # so after the first contested entry (and its TP child) is staged,
        # every later identical candidate must be skipped by the pre-preview
        # gate — typed audit event, blocked entry, and never shown to the
        # broker — under whatever order the nightly shuffle produced.
        broker = FakeBroker()
        summary = await _run(session_maker, broker)
        events = await _audits(session_maker, "CROSS_BOOK_ORDER_COLLISION")
        assert events
        assert all(e.payload["colliding_ref"] for e in events)
        blocked = {b.book_id for b in summary.entries_blocked if "leg collision" in b.reason}
        assert {e.book_id for e in events} == blocked
        placed_books = {r.split(":")[1] for _, r, _ in broker.placed}
        assert not blocked & placed_books  # skipped candidates never reached the broker
        (shuffle,) = await _audits(session_maker, "BOOK_ORDER_SHUFFLED")
        assert isinstance(shuffle.payload["seed"], int)
        assert set(shuffle.payload["order"]) >= blocked | placed_books

    @pytest.mark.asyncio
    async def test_knob_off_books_never_route_through_the_delta_cap(self, session_maker, monkeypatch):
        # Golden parity, executor level (#816): the ONLY book whose pipeline
        # may pass through capped_playbooks is the knob-on B33 — every other
        # book's playbook list must be structurally untouched by the feature.
        calls: list[float] = []
        real = executor_mod.capped_playbooks

        def spy(pbs, cap, vix):
            calls.append(cap)
            return real(pbs, cap, vix)

        monkeypatch.setattr(executor_mod, "capped_playbooks", spy)
        broker = FakeBroker()
        await _run(session_maker, broker)
        assert calls == [4.5]  # exactly one knob-on book: B33

    @pytest.mark.asyncio
    async def test_b33_mirrors_b01_when_the_cap_is_inert(self, session_maker):
        # VIX 14.5 → cap 4.5/14.5 ≈ 0.31, above every seeded target: B33
        # (B01's config + the knob) must place exactly B01's legs.
        broker = FakeBroker()
        with _no_collisions():
            await _run(session_maker, broker)
        b01 = [s for s, r, _ in broker.placed if r.startswith("basis:B01:")]
        b33 = [s for s, r, _ in broker.placed if r.startswith("basis:B33:")]
        assert b01  # B01 traded in the default rig
        assert [s.legs for s in b33] == [s.legs for s in b01]

    @pytest.mark.asyncio
    async def test_b33_sits_out_without_a_vix_close(self, session_maker):
        # Fail closed (#814 F6): a knob-on book must never inherit the
        # scan's `vix_close or 20.0` fabrication — no VIX, no entries,
        # with an audit row saying so. Knob-off books are untouched by
        # this gate (their own VIX entry filters may still suppress).
        broker = FakeBroker()
        telemetry = {**TELEMETRY, "vix_close": 0.0}
        _p1, p2, p3, p4, p5 = _patches()
        with patch.object(operator_mod, "fetch_market_telemetry", return_value=telemetry), p2, p3, p4, p5:
            summary = await run_executor_evening(session_maker=session_maker, broker_factory=lambda: broker)
        assert not any(r.startswith("basis:B33:") for _, r, _ in broker.placed)
        assert any(b.book_id == "B33" and "VIX close unavailable" in b.reason for b in summary.entries_blocked)
        events = await _audits(session_maker, "ENTRIES_BLOCKED_NO_VIX")
        assert [e.book_id for e in events] == ["B33"]  # only the knob-on book
        assert events[0].payload["delta_cap_vix"] == 4.5
        assert events[0].payload["vix_close"] == 0.0

    # --- Minimum-credit floor (B34's knob, #820 — #818 item 1) ------------
    # The floor lives in _try_place_entry beside the other decision-time
    # quote gates (zero-mid, #621 sign, #282 width bound): a knob-on book
    # refuses CREDIT entries with |net_mid| < min_credit_ratio * width_bound.

    @staticmethod
    def _floor_spec(direction: str, legs: list) -> object:
        from types import SimpleNamespace

        return SimpleNamespace(
            underlying="XSP",
            strategy_type="BULL_PUT_SPREAD" if direction == "CREDIT" else "BULL_CALL_SPREAD",
            premium_direction=direction,
            expiration_date="2026-10-30",
            max_loss_dollars=250.0,
            legs=legs,
        )

    @staticmethod
    def _floor_leg(action: str, strike: float, option_type: str = "PUT", expiration: str = "2026-10-30") -> object:
        from types import SimpleNamespace

        return SimpleNamespace(
            action=action, option_type=option_type, strike=strike, expiration_date=expiration, quantity=1
        )

    async def _floor_attempt(self, session_maker, book_id, spec, quotes):
        from backend.executor import ExecutorRunSummary, _try_place_entry

        broker = FakeBroker()
        summary = ExecutorRunSummary(run_started_at="2026-08-20T00:00:00+00:00", run_date="2026-08-20")
        async with session_maker() as session:
            book = await session.get(BookModel, book_id)
            playbook = (
                (await session.execute(select(PlaybookDefinitionModel).filter_by(id="spy_bull_put_spread_v1")))
                .scalars()
                .one()
                .to_schema()
            )
            with patch.object(executor_mod, "fetch_options_quote_detail", return_value=_quote_details(quotes)):
                ok = await _try_place_entry(session, broker, book, spec, playbook, summary)
            await session.commit()
        assert ok is True  # every outcome here is a per-candidate skip or a placement, never an abort
        return broker, summary

    @pytest.mark.asyncio
    async def test_thin_credit_is_refused_with_audit(self, session_maker):
        # ratio 0.15 on a $1-wide spread → floor 0.15; net_mid -0.10 is thin.
        spec = self._floor_spec("CREDIT", [self._floor_leg("SELL", 500.0), self._floor_leg("BUY", 499.0)])
        quotes = {"XSP261030P00500000": 1.10, "XSP261030P00499000": 1.00}
        broker, summary = await self._floor_attempt(session_maker, "B34", spec, quotes)
        assert broker.placed == []
        (event,) = await _audits(session_maker, "ENTRY_REFUSED_THIN_CREDIT")
        assert event.book_id == "B34"
        assert event.payload["net_mid"] == -0.10
        assert event.payload["width_bound"] == 1.0
        assert event.payload["ratio"] == 0.15
        assert event.payload["floor"] == 0.15
        # #933: the run-summary blocked= counter must count this skip too.
        assert any(b.book_id == "B34" and "thin credit" in b.reason for b in summary.entries_blocked)

    @pytest.mark.asyncio
    async def test_credit_above_the_floor_places(self, session_maker):
        # net_mid -0.20 clears the 0.15 floor on a $1 width — placed.
        spec = self._floor_spec("CREDIT", [self._floor_leg("SELL", 500.0), self._floor_leg("BUY", 499.0)])
        quotes = {"XSP261030P00500000": 1.20, "XSP261030P00499000": 1.00}
        broker, _summary = await self._floor_attempt(session_maker, "B34", spec, quotes)
        assert len(broker.placed) == 1
        assert not await _audits(session_maker, "ENTRY_REFUSED_THIN_CREDIT")

    @pytest.mark.asyncio
    async def test_debit_spread_is_never_checked(self, session_maker):
        # A debit spread pays |net_mid| as its max loss — "thin" is not a
        # hazard; +0.10 on a $1 width would be under a 0.15 floor if the
        # gate wrongly applied, and must place untouched.
        spec = self._floor_spec(
            "DEBIT", [self._floor_leg("BUY", 499.0, "CALL"), self._floor_leg("SELL", 500.0, "CALL")]
        )
        quotes = {"XSP261030C00499000": 1.10, "XSP261030C00500000": 1.00}
        broker, _summary = await self._floor_attempt(session_maker, "B34", spec, quotes)
        assert len(broker.placed) == 1
        assert not await _audits(session_maker, "ENTRY_REFUSED_THIN_CREDIT")

    @pytest.mark.asyncio
    async def test_zero_width_bound_leaves_the_floor_inert(self, session_maker):
        # A calendar (same strike, two expiries) has no same-type multi-
        # strike span → width_bound 0 → no denominator, floor documented
        # inert: the thin -0.10 credit places.
        spec = self._floor_spec(
            "CREDIT",
            [self._floor_leg("SELL", 500.0), self._floor_leg("BUY", 500.0, "PUT", "2026-11-27")],
        )
        quotes = {"XSP261030P00500000": 1.50, "XSP261127P00500000": 1.40}
        broker, _summary = await self._floor_attempt(session_maker, "B34", spec, quotes)
        assert len(broker.placed) == 1
        assert not await _audits(session_maker, "ENTRY_REFUSED_THIN_CREDIT")

    @pytest.mark.asyncio
    async def test_knob_off_book_places_the_same_thin_credit(self, session_maker):
        # Golden parity at the gate site: the identical thin candidate on
        # knob-off B01 places exactly as before the feature — the floor
        # branch is unreachable with min_credit_ratio None.
        spec = self._floor_spec("CREDIT", [self._floor_leg("SELL", 500.0), self._floor_leg("BUY", 499.0)])
        quotes = {"XSP261030P00500000": 1.10, "XSP261030P00499000": 1.00}
        broker, _summary = await self._floor_attempt(session_maker, "B01", spec, quotes)
        assert len(broker.placed) == 1
        assert not await _audits(session_maker, "ENTRY_REFUSED_THIN_CREDIT")

    # --- Gate risk provenance (#887) -----------------------------------
    # The gates judge the order that will actually rest (live net_mid), not
    # the model-side premium the spec was derived from. Caught live
    # 2026-08-28: B07/B10 staged at model risk $200/$225, true decision-time
    # risk $278/$283, ENVELOPE_BREACH_POSTHOC halted both books on fill.

    async def _gate_attempt(self, session_maker, book_id, spec, quotes):
        from backend.executor import ExecutorRunSummary, _try_place_entry

        broker = FakeBroker()
        summary = ExecutorRunSummary(run_started_at="2026-08-20T00:00:00+00:00", run_date="2026-08-20")
        async with session_maker() as session:
            book = await session.get(BookModel, book_id)
            playbook = (
                (await session.execute(select(PlaybookDefinitionModel).filter_by(id="spy_bull_put_spread_v1")))
                .scalars()
                .one()
                .to_schema()
            )
            with patch.object(executor_mod, "fetch_options_quote_detail", return_value=_quote_details(quotes)):
                ok = await _try_place_entry(session, broker, book, spec, playbook, summary)
            await session.commit()
        assert ok is True
        return broker, summary

    @pytest.mark.asyncio
    async def test_model_priced_risk_under_cap_but_live_risk_over_is_blocked(self, session_maker):
        # The #887 live shape: model says $200 (passes the $250 cap), the
        # live market prices the $3-wide credit spread at only -0.22 →
        # true risk $278 → MAX_LOSS_PER_TRADE must block.
        spec = self._floor_spec("CREDIT", [self._floor_leg("SELL", 753.0), self._floor_leg("BUY", 750.0)])
        spec.max_loss_dollars = 200.0
        quotes = {"XSP261030P00753000": 4.15, "XSP261030P00750000": 3.93}
        broker, summary = await self._gate_attempt(session_maker, "B01", spec, quotes)
        assert broker.placed == []
        assert any(b.book_id == "B01" and "MAX_LOSS_PER_TRADE" in b.reason for b in summary.entries_blocked)

    @pytest.mark.asyncio
    async def test_live_risk_under_cap_places_and_encumbers_the_live_number(self, session_maker):
        # Same $3-wide spread at a healthy -0.60 credit → live risk $240 ≤
        # $250: places, and the staged order encumbers the LIVE-derived
        # number, not the model's.
        spec = self._floor_spec("CREDIT", [self._floor_leg("SELL", 753.0), self._floor_leg("BUY", 750.0)])
        spec.max_loss_dollars = 200.0
        quotes = {"XSP261030P00753000": 4.53, "XSP261030P00750000": 3.93}
        broker, _summary = await self._gate_attempt(session_maker, "B01", spec, quotes)
        assert len(broker.placed) == 1
        async with session_maker() as session:
            (order,) = (
                (await session.execute(select(OrderModel).filter_by(book_id="B01", action="OPEN"))).scalars().all()
            )
            assert order.encumbered_risk == pytest.approx(240.0)

    @pytest.mark.asyncio
    async def test_bwb_entry_keeps_the_model_estimate(self, session_maker):
        # Named exception: span_bound_max_loss over-states a BWB's true
        # risk (total span), so recomputing would dead-arm B18 at the cap
        # (#220's B13 failure shape). A fresh BWB entry keeps its exact
        # model-side max_loss and must still place.
        spec = self._floor_spec(
            "CREDIT",
            [
                self._floor_leg("BUY", 745.0),
                self._floor_leg("SELL", 750.0),
                self._floor_leg("BUY", 752.0),
            ],
        )
        spec.strategy_type = "BROKEN_WING_BUTTERFLY"
        spec.max_loss_dollars = 200.0
        # Span 7 wide; live net -0.30 would recompute to $670 and block if
        # the exception regressed.
        quotes = {"XSP261030P00745000": 2.90, "XSP261030P00750000": 3.90, "XSP261030P00752000": 0.70}
        broker, summary = await self._gate_attempt(session_maker, "B01", spec, quotes)
        assert len(broker.placed) == 1
        assert not any(b.book_id == "B01" for b in summary.entries_blocked)

    @pytest.mark.asyncio
    async def test_default_rig_b34_mirrors_b01_when_credits_are_thick(self, session_maker):
        # Full pipeline golden parity: the rig's 20%-of-width credits
        # (0.60 on a $3 width) clear B34's 0.45 floor, so the knob-on book
        # must place exactly B01's legs with zero refusals. (The rig can no
        # longer host the thin-credit scoping case: any credit thin enough
        # to trip the 0.15 floor on a $3 width prices the spread's
        # live-derived risk over the $250 cap, and #887's gate blocks it
        # for B01 too — that scoping is pinned by the narrow-harness floor
        # tests above instead.)
        broker = FakeBroker()
        with _no_collisions():
            await _run(session_maker, broker)
        b01 = [s.legs for s, r, _ in broker.placed if r.startswith("basis:B01:")]
        b34 = [s.legs for s, r, _ in broker.placed if r.startswith("basis:B34:")]
        assert b01  # B01 traded in the default rig
        assert b34 == b01
        assert not await _audits(session_maker, "ENTRY_REFUSED_THIN_CREDIT")

    @pytest.mark.asyncio
    async def test_absurd_quotes_are_skipped_not_traded(self, session_maker):
        # H8 (#282): a spread mid beyond its strike width is a stale close or
        # broken quote — never a price to trade.
        def _absurd(syms):
            ordered = sorted(syms, key=lambda s: int(s[-8:]))
            return {s: float(i * 25) for i, s in enumerate(ordered)}  # $25 apart per strike

        broker = FakeBroker()
        p1, p2, p3, p4, p5 = _patches(entry_quotes=_absurd)
        with p1, p2, p3, p4, p5:
            summary = await run_executor_evening(session_maker=session_maker, broker_factory=lambda: broker)
        # Only B21's calendar (same strike, two expiries — span 0, no width
        # bound applies) may trade; every vertical is blocked as absurd.
        assert all(ref.startswith("basis:B21:") for _, ref, _ in broker.placed)
        events = await _audits(session_maker, "CANDIDATE_UNPRICEABLE")
        assert any("absurd quote" in (e.payload.get("reason") or "") for e in events)
        # #933: the run-summary blocked= counter must count this skip too.
        assert any("absurd quote" in b.reason for b in summary.entries_blocked)

    @pytest.mark.asyncio
    async def test_unpriceable_candidates_do_not_trade(self, session_maker):
        broker = FakeBroker()
        p1, p2, p3, p4, p5 = _patches(entry_quotes=lambda syms: {})
        with p1, p2, p3, p4, p5:
            summary = await run_executor_evening(session_maker=session_maker, broker_factory=lambda: broker)
        assert broker.placed == []
        assert summary.entries_placed == []
        assert await _audits(session_maker, "CANDIDATE_UNPRICEABLE")
        # #933: the run-summary blocked= counter must count this skip too.
        assert any("unpriceable" in b.reason for b in summary.entries_blocked)

    @pytest.mark.asyncio
    async def test_sign_inverted_credit_structure_is_blocked_not_staged(self, session_maker):
        # #621 (2026-08-21 22:45 UTC incident): a bull put spread (CREDIT) is
        # structurally correct — short strike above long strike — but a bad
        # per-leg quote (a thin, far-dated contract) produces a POSITIVE
        # net_mid within the width bound, so the existing |net_mid| >= width
        # check can't catch it. That would stage a DAY limit BUY willing to
        # PAY to open a credit structure.
        from types import SimpleNamespace

        from backend.executor import ExecutorRunSummary, _try_place_entry

        def leg(action: str, strike: float) -> SimpleNamespace:
            return SimpleNamespace(
                action=action, option_type="PUT", strike=strike, expiration_date="2026-10-30", quantity=1
            )

        spec = SimpleNamespace(
            underlying="AAPL",
            strategy_type="BULL_PUT_SPREAD",
            premium_direction="CREDIT",
            expiration_date="2026-10-30",
            max_loss_dollars=250.0,
            legs=[leg("BUY", 232.5), leg("SELL", 237.5)],
        )
        # BUY (long, lower strike) quoted ABOVE sell (short, higher strike) —
        # the real-incident shape: net_mid = 3.0 - 1.0 = +2.0, plausible
        # magnitude (width is 5.0) but the wrong sign for a credit structure.
        bad_quotes = {"AAPL261030P00232500": 3.0, "AAPL261030P00237500": 1.0}
        broker = FakeBroker()
        summary = ExecutorRunSummary(run_started_at="2026-08-20T00:00:00+00:00", run_date="2026-08-20")
        async with session_maker() as session:
            book = await session.get(BookModel, "B30")
            playbook = (
                (await session.execute(select(PlaybookDefinitionModel).filter_by(id="aapl_earnings_condor_v1")))
                .scalars()
                .one()
                .to_schema()
            )
            with patch.object(executor_mod, "fetch_options_quote_detail", return_value=_quote_details(bad_quotes)):
                ok = await _try_place_entry(session, broker, book, spec, playbook, summary)
            await session.commit()
        assert ok is True  # a skip, not an order-path abort
        assert broker.placed == []
        events = await _audits(session_maker, "CANDIDATE_UNPRICEABLE")
        (event,) = [e for e in events if e.payload.get("reason") == "sign-inverted net_mid"]
        assert event.payload["premium_direction"] == "CREDIT"
        assert event.payload["net_mid"] == 2.0
        # #933: the run-summary blocked= counter must count this skip too.
        assert any("sign-inverted" in b.reason for b in summary.entries_blocked)

    @pytest.mark.asyncio
    async def test_sign_inverted_debit_structure_is_blocked_not_staged(self, session_maker):
        # The mirror case: a debit structure (bull call spread) must price
        # positive; a bad quote making it net negative must also be blocked.
        from types import SimpleNamespace

        from backend.executor import ExecutorRunSummary, _try_place_entry

        def leg(action: str, strike: float) -> SimpleNamespace:
            return SimpleNamespace(
                action=action, option_type="CALL", strike=strike, expiration_date="2026-10-30", quantity=1
            )

        spec = SimpleNamespace(
            underlying="AAPL",
            strategy_type="BULL_CALL_SPREAD",
            premium_direction="DEBIT",
            expiration_date="2026-10-30",
            max_loss_dollars=250.0,
            legs=[leg("BUY", 232.5), leg("SELL", 237.5)],
        )
        # BUY (long, lower strike) quoted BELOW sell (short, higher strike) —
        # net_mid = 1.0 - 3.0 = -2.0: plausible magnitude, wrong sign for DEBIT.
        bad_quotes = {"AAPL261030C00232500": 1.0, "AAPL261030C00237500": 3.0}
        broker = FakeBroker()
        summary = ExecutorRunSummary(run_started_at="2026-08-20T00:00:00+00:00", run_date="2026-08-20")
        async with session_maker() as session:
            book = await session.get(BookModel, "B30")
            playbook = (
                (await session.execute(select(PlaybookDefinitionModel).filter_by(id="aapl_earnings_condor_v1")))
                .scalars()
                .one()
                .to_schema()
            )
            with patch.object(executor_mod, "fetch_options_quote_detail", return_value=_quote_details(bad_quotes)):
                ok = await _try_place_entry(session, broker, book, spec, playbook, summary)
            await session.commit()
        assert ok is True
        assert broker.placed == []
        events = await _audits(session_maker, "CANDIDATE_UNPRICEABLE")
        (event,) = [e for e in events if e.payload.get("reason") == "sign-inverted net_mid"]
        assert event.payload["premium_direction"] == "DEBIT"
        assert event.payload["net_mid"] == -2.0
        # #933: the run-summary blocked= counter must count this skip too.
        assert any("sign-inverted" in b.reason for b in summary.entries_blocked)

    @pytest.mark.asyncio
    async def test_correctly_signed_credit_structure_still_stages_normally(self, session_maker):
        # Non-regression: the sign gate must not block a legitimately-priced
        # credit spread (net_mid < 0, matching CREDIT).
        from types import SimpleNamespace

        from backend.executor import ExecutorRunSummary, _try_place_entry

        def leg(action: str, strike: float) -> SimpleNamespace:
            return SimpleNamespace(
                action=action, option_type="PUT", strike=strike, expiration_date="2026-10-30", quantity=1
            )

        spec = SimpleNamespace(
            underlying="AAPL",
            strategy_type="BULL_PUT_SPREAD",
            premium_direction="CREDIT",
            expiration_date="2026-10-30",
            max_loss_dollars=250.0,
            legs=[leg("BUY", 232.5), leg("SELL", 237.5)],
        )
        good_quotes = {"AAPL261030P00232500": 1.0, "AAPL261030P00237500": 3.0}
        broker = FakeBroker()
        summary = ExecutorRunSummary(run_started_at="2026-08-20T00:00:00+00:00", run_date="2026-08-20")
        async with session_maker() as session:
            book = await session.get(BookModel, "B30")
            playbook = (
                (await session.execute(select(PlaybookDefinitionModel).filter_by(id="aapl_earnings_condor_v1")))
                .scalars()
                .one()
                .to_schema()
            )
            with patch.object(executor_mod, "fetch_options_quote_detail", return_value=_quote_details(good_quotes)):
                ok = await _try_place_entry(session, broker, book, spec, playbook, summary)
            await session.commit()
        assert ok is True
        assert len(broker.placed) == 1
        assert not [
            e
            for e in await _audits(session_maker, "CANDIDATE_UNPRICEABLE")
            if e.payload.get("reason") == "sign-inverted net_mid"
        ]

    @pytest.mark.asyncio
    async def test_preview_rejection_blocks_the_order_even_when_the_sign_gate_passes(self, session_maker):
        # #626: defense in depth, deliberately NOT coupled to #621's sign
        # gate — this spec is CORRECTLY signed (net_mid < 0 for a CREDIT
        # structure, the #621 gate finds nothing wrong) so this proves the
        # preview gate is an independent precondition, not a fallback that
        # only fires when the sign gate already caught something.
        from types import SimpleNamespace

        from backend.broker import PreviewRejectedError
        from backend.executor import ExecutorRunSummary, _try_place_entry

        def leg(action: str, strike: float) -> SimpleNamespace:
            return SimpleNamespace(
                action=action, option_type="PUT", strike=strike, expiration_date="2026-10-30", quantity=1
            )

        spec = SimpleNamespace(
            underlying="AAPL",
            strategy_type="BULL_PUT_SPREAD",
            premium_direction="CREDIT",
            expiration_date="2026-10-30",
            max_loss_dollars=250.0,
            legs=[leg("BUY", 232.5), leg("SELL", 237.5)],
        )
        good_quotes = {"AAPL261030P00232500": 1.0, "AAPL261030P00237500": 3.0}
        broker = FakeBroker()
        # The real 2026-08-21 incident's own broker-side rejection text.
        broker.fail_preview = PreviewRejectedError(
            "whatIfOrder warning: Rejected by System: Guaranteed-to-Lose combination orders are not allowed"
        )
        summary = ExecutorRunSummary(run_started_at="2026-08-20T00:00:00+00:00", run_date="2026-08-20")
        async with session_maker() as session:
            book = await session.get(BookModel, "B30")
            playbook = (
                (await session.execute(select(PlaybookDefinitionModel).filter_by(id="aapl_earnings_condor_v1")))
                .scalars()
                .one()
                .to_schema()
            )
            with patch.object(executor_mod, "fetch_options_quote_detail", return_value=_quote_details(good_quotes)):
                ok = await _try_place_entry(session, broker, book, spec, playbook, summary)
            await session.commit()
        assert ok is True  # a skip, not an order-path abort
        assert broker.placed == []
        (event,) = await _audits(session_maker, "ENTRY_PREVIEW_REFUSED")
        assert "Guaranteed-to-Lose" in event.payload["reason"]
        # #933: a preview refusal used to leave summary.entries_blocked
        # untouched, so the "blocked=N" run-summary line silently under-counted
        # the skip most likely to need operator attention.
        (blocked,) = [b for b in summary.entries_blocked if b.book_id == "B30"]
        assert "preview refused" in blocked.reason
        assert "(other:" in blocked.reason
        assert "Guaranteed-to-Lose" in blocked.reason

    @pytest.mark.asyncio
    async def test_preview_refusal_reason_is_bounded_but_audit_payload_stays_full_fidelity(self, session_maker):
        # A preview refusal's broker text is unbounded and, unlike every
        # other BlockedEntry reason, now reaches an ntfy push body via the
        # digest — the first path in the system that does that. Bound only
        # the BlockedEntry-facing copy; the audit payload feeds
        # classify_preview_refusal and the anomaly rules and must stay
        # full-fidelity.
        from types import SimpleNamespace

        from backend.broker import PreviewRejectedError
        from backend.executor import ExecutorRunSummary, _try_place_entry

        def leg(action: str, strike: float) -> SimpleNamespace:
            return SimpleNamespace(
                action=action, option_type="PUT", strike=strike, expiration_date="2026-10-30", quantity=1
            )

        spec = SimpleNamespace(
            underlying="AAPL",
            strategy_type="BULL_PUT_SPREAD",
            premium_direction="CREDIT",
            expiration_date="2026-10-30",
            max_loss_dollars=250.0,
            legs=[leg("BUY", 232.5), leg("SELL", 237.5)],
        )
        good_quotes = {"AAPL261030P00232500": 1.0, "AAPL261030P00237500": 3.0}
        broker = FakeBroker()
        long_reason = "whatIfOrder warning: Rejected by System: " + "x" * 500
        broker.fail_preview = PreviewRejectedError(long_reason)
        summary = ExecutorRunSummary(run_started_at="2026-08-20T00:00:00+00:00", run_date="2026-08-20")
        async with session_maker() as session:
            book = await session.get(BookModel, "B30")
            playbook = (
                (await session.execute(select(PlaybookDefinitionModel).filter_by(id="aapl_earnings_condor_v1")))
                .scalars()
                .one()
                .to_schema()
            )
            with patch.object(executor_mod, "fetch_options_quote_detail", return_value=_quote_details(good_quotes)):
                ok = await _try_place_entry(session, broker, book, spec, playbook, summary)
            await session.commit()
        assert ok is True
        (blocked,) = [b for b in summary.entries_blocked if b.book_id == "B30"]
        assert len(blocked.reason) < len(long_reason)
        assert "…" in blocked.reason
        (event,) = await _audits(session_maker, "ENTRY_PREVIEW_REFUSED")
        assert event.payload["reason"] == long_reason

    @pytest.mark.asyncio
    async def test_preview_gate_runs_before_any_order_reaches_the_broker(self, session_maker):
        # Non-regression: the gate must not degrade to a no-op — a normal
        # night's entries all get previewed before they're placed.
        broker = FakeBroker()
        await _run(session_maker, broker)
        assert broker.previewed  # at least one candidate cleared preview
        assert len(broker.previewed) >= len(broker.placed)


def _tail_put_pos(pos_id: str, expiry_iso: str) -> PositionModel:
    return PositionModel(
        id=pos_id,
        underlying="XSP",
        strategy_type="LONG_PUT",
        execution_mode="PAPER",
        legs=[
            {
                "option_type": "PUT",
                "direction": "LONG",
                "strike": 610.0,
                "expiration": expiry_iso,
                "delta": -0.10,
                "theta": 0.02,
                "vega": 0.1,
                "gamma": 0.01,
            }
        ],
        entry_date="2026-08-01",
        expiration_date=expiry_iso,
        entry_premium=3.0,
        premium_direction="DEBIT",
        current_value_per_share=3.0,  # flat — no profit-take / stop-loss P1
        contracts=1,
        max_profit=607.0,
        max_loss=3.0,
        notes="",
        rolls=0,
        status="OPEN",
        journal={
            "core_thesis_rationale": "t",
            "structural_invalidation": "t",
            "expected_underlying_move_pct": 1.0,
            "pre_trade_emotional_state": "Calm",
            "pre_trade_confidence_rating": 3,
        },
        book_id="B32",
        playbook_id="xsp_tail_put_v1",
        playbook_version="1.0",
    )


class TestPlaybookDedup:
    @pytest.mark.asyncio
    async def test_b32_holds_one_put_in_steady_state(self, session_maker):
        # Audit II R2 (#411): two slots exist for the roll-night overlap
        # ONLY. Without dedup, the night after the first put fills a second
        # lot passes every gate and the sleeve settles at 2× bleed.
        expiry = (market_today() + datetime.timedelta(days=75)).isoformat()
        pos = _tail_put_pos("pos_put1", expiry)
        pos.last_priced_at = datetime.datetime.now(datetime.UTC).isoformat()
        async with session_maker() as session:
            session.add(pos)
            await session.commit()
        broker = FakeBroker()
        occ = f"XSP{datetime.date.fromisoformat(expiry):%y%m%d}P00610000"
        broker.position_rows = [
            LegPosition(con_id=1, symbol="XSP", sec_type="OPT", position=1.0, avg_cost=300.0, occ_symbol=occ)
        ]
        summary = await _run(session_maker, broker)
        assert not any("B32" in r for r in summary.entries_placed)
        assert any(b.book_id == "B32" and "dedup" in b.reason for b in summary.entries_blocked)
        assert await _audits(session_maker, "ENTRY_BLOCKED_PLAYBOOK_DEDUP")

    @pytest.mark.asyncio
    async def test_replacement_stages_in_the_exit_window(self, session_maker):
        # The roll night itself: the open put is at/inside 30 DTE, its time
        # exit fires, and the replacement must stage the same night — that
        # overlap IS what the second slot is for (#351).
        expiry = (market_today() + datetime.timedelta(days=20)).isoformat()
        pos = _tail_put_pos("pos_put2", expiry)
        pos.last_priced_at = datetime.datetime.now(datetime.UTC).isoformat()
        async with session_maker() as session:
            session.add(pos)
            await session.commit()
        broker = FakeBroker()
        occ = f"XSP{datetime.date.fromisoformat(expiry):%y%m%d}P00610000"
        broker.position_rows = [
            LegPosition(con_id=1, symbol="XSP", sec_type="OPT", position=1.0, avg_cost=300.0, occ_symbol=occ)
        ]
        summary = await _run(session_maker, broker)
        assert any("B32" in r for r in summary.closes_placed)  # the time-exit roll
        assert any("B32" in r for r in summary.entries_placed)  # …and its replacement
        assert not await _audits(session_maker, "ENTRY_BLOCKED_PLAYBOOK_DEDUP")


class TestHaltsAndStale:
    @pytest.mark.asyncio
    async def test_global_halt_blocks_placement_but_records_experiment(self, session_maker):
        async with session_maker() as session:
            row = await session.get(TradingControlModel, "GLOBAL")
            row.state = "HALT_ENTRIES"
            await session.commit()
        broker = FakeBroker()
        summary = await _run(session_maker, broker)
        assert broker.placed == []
        assert summary.entries_placed == []
        assert await _audits(session_maker, "WOULD_HAVE_TRADED")  # experiment record survives the halt
        # #933: the run-summary blocked= counter must count this skip too.
        assert any("halted" in b.reason for b in summary.entries_blocked)
        async with session_maker() as session:
            orders = (await session.execute(select(OrderModel))).scalars().all()
        assert all(o.status == "CANCELLED" for o in orders)  # encumbrance released

    @pytest.mark.asyncio
    async def test_stale_telemetry_blocks_all_entries(self, session_maker):
        broker = FakeBroker()
        with (
            patch.object(operator_mod, "fetch_market_telemetry", return_value=None),
            patch.object(operator_mod, "fetch_options_latest_quotes", return_value={}),
            patch.object(operator_mod, "fetch_index_daily_closes", return_value=None),
            patch.object(
                executor_mod, "fetch_options_quote_detail", side_effect=lambda syms: _quote_details(_priced(syms))
            ),
        ):
            summary = await run_executor_evening(session_maker=session_maker, broker_factory=lambda: broker)
        assert broker.placed == []
        assert any("STALE_DATA" in b.reason for b in summary.entries_blocked)

    @pytest.mark.asyncio
    async def test_fractional_strikes_reach_the_broker_unrounded(self, session_maker):
        # Audit II (#343): `round(leg.strike)` moved B30's legs off AAPL's
        # $2.50 grid — 232.5 became 232 (a strike that doesn't exist) while
        # banker's rounding sent 237.5 to 238, silently reshaping the spread.
        from types import SimpleNamespace

        from backend.executor import ExecutorRunSummary, _try_place_entry

        def leg(action: str, strike: float) -> SimpleNamespace:
            return SimpleNamespace(
                action=action, option_type="PUT", strike=strike, expiration_date="2026-10-30", quantity=1
            )

        spec = SimpleNamespace(
            underlying="AAPL",
            strategy_type="BULL_PUT_SPREAD",
            premium_direction="CREDIT",
            expiration_date="2026-10-30",
            max_loss_dollars=250.0,
            legs=[leg("BUY", 232.5), leg("SELL", 237.5)],
        )
        broker = FakeBroker()
        summary = ExecutorRunSummary(run_started_at="2026-08-20T00:00:00+00:00", run_date="2026-08-20")
        async with session_maker() as session:
            book = await session.get(BookModel, "B30")
            playbook = (
                (await session.execute(select(PlaybookDefinitionModel).filter_by(id="aapl_earnings_condor_v1")))
                .scalars()
                .one()
                .to_schema()
            )
            with patch.object(
                executor_mod, "fetch_options_quote_detail", side_effect=lambda syms: _quote_details(_priced(syms))
            ):
                ok = await _try_place_entry(session, broker, book, spec, playbook, summary)
            await session.commit()
        assert ok and len(summary.entries_placed) == 1
        (spread, ref, _tp) = broker.placed[0]
        assert {occ for occ, _a, _r in spread.legs} == {"AAPL261030P00232500", "AAPL261030P00237500"}
        async with session_maker() as session:
            order = (await session.execute(select(OrderModel).filter_by(order_ref=ref))).scalar_one()
        assert sorted(entry["strike"] for entry in order.combo_legs["legs"]) == [232.5, 237.5]

    @pytest.mark.asyncio
    async def test_tp_intent_row_is_committed_before_placement(self, session_maker):
        # Audit II R2 (#409): place_spread sends the entry AND its GTC
        # profit-taker; a crash before the post-placement commit left the GTC
        # child resting at the broker with no DB row — never adopted, never
        # cancelled, a double-close when it fills. Both intent rows must
        # already be committed when placeOrder goes out.
        from types import SimpleNamespace

        from backend.executor import ExecutorRunSummary, _try_place_entry

        def leg(action: str, strike: float) -> SimpleNamespace:
            return SimpleNamespace(
                action=action, option_type="PUT", strike=strike, expiration_date="2026-10-30", quantity=1
            )

        spec = SimpleNamespace(
            underlying="AAPL",
            strategy_type="BULL_PUT_SPREAD",
            premium_direction="CREDIT",
            expiration_date="2026-10-30",
            max_loss_dollars=250.0,
            legs=[leg("BUY", 232.5), leg("SELL", 237.5)],
        )
        broker = FakeBroker()
        broker.fail_place = KeyboardInterrupt("process died mid-placement")
        summary = ExecutorRunSummary(run_started_at="2026-08-20T00:00:00+00:00", run_date="2026-08-20")
        with pytest.raises(KeyboardInterrupt):
            async with session_maker() as session:
                book = await session.get(BookModel, "B30")
                playbook = (
                    (await session.execute(select(PlaybookDefinitionModel).filter_by(id="aapl_earnings_condor_v1")))
                    .scalars()
                    .one()
                    .to_schema()
                )
                with patch.object(
                    executor_mod, "fetch_options_quote_detail", side_effect=lambda syms: _quote_details(_priced(syms))
                ):
                    await _try_place_entry(session, broker, book, spec, playbook, summary)
        async with session_maker() as session:
            orders = (await session.execute(select(OrderModel))).scalars().all()
        by_ref = {o.order_ref: o for o in orders}
        (entry_ref,) = [r for r in by_ref if r.endswith(":open")]
        tp = by_ref[f"{entry_ref}:tp"]  # the crash left a traceable record
        assert tp.status == "STAGED"
        assert by_ref[entry_ref].status == "STAGED"

    @pytest.mark.asyncio
    async def test_duplicate_window_uses_run_date_not_market_today_mid_run(self, session_maker, monkeypatch):
        # #545 L1: the duplicate-order window was recomputed at entry-staging
        # time via market_evening_window_start(market_today()) instead of
        # threaded from summary.run_date — a run crossing ET midnight would
        # have market_today() answer TOMORROW, computing a FUTURE window
        # start; a non-STAGED order from tonight's run then falls outside
        # it, and duplicate detection goes inert for the rest of the run.
        # Simulate the crossing directly: market_today() answers tomorrow
        # while the run's own date (summary.run_date) is still tonight.
        from types import SimpleNamespace

        from backend.dates import market_evening_window_start
        from backend.executor import ExecutorRunSummary, _try_place_entry

        def leg(action: str, strike: float) -> SimpleNamespace:
            return SimpleNamespace(
                action=action, option_type="PUT", strike=strike, expiration_date="2026-10-30", quantity=1
            )

        spec = SimpleNamespace(
            underlying="AAPL",
            strategy_type="BULL_PUT_SPREAD",
            premium_direction="CREDIT",
            expiration_date="2026-10-30",
            max_loss_dollars=250.0,
            legs=[leg("BUY", 232.5), leg("SELL", 237.5)],
        )
        run_date = "2026-08-20"
        tomorrow = "2026-08-21"
        # Already transitioned out of STAGED this run — only non-STAGED rows
        # exercise the window comparison (a STAGED row is always in-window).
        submitted_at = market_evening_window_start(datetime.date.fromisoformat(run_date))
        async with session_maker() as session:
            session.add(
                OrderModel(
                    id="o_existing",
                    book_id="B30",
                    position_id=None,
                    order_ref="basis:B30:o_existing:open",
                    ib_order_id=1,
                    ib_perm_id=100,
                    action="OPEN",
                    combo_legs={
                        "legs": [
                            {"occ": "AAPL261030P00232500", "direction": "LONG"},
                            {"occ": "AAPL261030P00237500", "direction": "SHORT"},
                        ],
                        "quantity": 1,
                    },
                    order_type="LIMIT",
                    limit_price=-1.0,
                    decision_midpoint=-1.0,
                    status="SUBMITTED",
                    submitted_at=submitted_at,
                    encumbered_risk=0.0,
                )
            )
            await session.commit()

        broker = FakeBroker()
        summary = ExecutorRunSummary(run_started_at=f"{run_date}T23:50:00+00:00", run_date=run_date)
        monkeypatch.setattr(executor_mod, "market_today", lambda: datetime.date.fromisoformat(tomorrow))
        async with session_maker() as session:
            book = await session.get(BookModel, "B30")
            playbook = (
                (await session.execute(select(PlaybookDefinitionModel).filter_by(id="aapl_earnings_condor_v1")))
                .scalars()
                .one()
                .to_schema()
            )
            with patch.object(
                executor_mod, "fetch_options_quote_detail", side_effect=lambda syms: _quote_details(_priced(syms))
            ):
                ok = await _try_place_entry(session, broker, book, spec, playbook, summary)
            await session.commit()
        assert ok is True
        assert broker.placed == []  # blocked as a duplicate, never reached the broker
        assert any("DUPLICATE_ORDER" in b.reason for b in summary.entries_blocked)

    @pytest.mark.asyncio
    async def test_reconciliation_drift_halts_entries(self, session_maker):
        broker = FakeBroker()
        broker.position_rows = [
            LegPosition(con_id=9, symbol="SPY", sec_type="STK", position=100.0, avg_cost=650.0, occ_symbol=None)
        ]
        summary = await _run(session_maker, broker)
        assert summary.reconciliation == "DRIFT"
        assert broker.placed == []  # the latched halt blocked every entry


def _snapshot(mandatory_exit_dte: int = 21) -> dict:
    """A real seed playbook, frozen the way _try_place_entry freezes it —
    valid under PlaybookDefinitionSchema so to_schema() round-trips."""
    snap = copy.deepcopy(SEED_PLAYBOOKS[0])
    snap["exit_rules"]["mandatory_exit_dte"] = mandatory_exit_dte
    return snap


def _roll_pos(pos_id: str, expiry, *, current_value: float, rolls: int = 0) -> PositionModel:
    """A B31 credit position at 12 DTE — due for the time exit (#318)."""
    return PositionModel(
        id=pos_id,
        underlying="XSP",
        strategy_type="BULL_PUT_SPREAD",
        execution_mode="PAPER",
        legs=[
            {
                "option_type": "PUT",
                "direction": "SHORT",
                "strike": 610.0,
                "expiration": expiry.isoformat(),
                "delta": -0.3,
                "theta": 0.02,
                "vega": 0.1,
                "gamma": 0.01,
            }
        ],
        entry_date="2026-08-01",
        expiration_date=expiry.isoformat(),
        entry_premium=2.0,
        premium_direction="CREDIT",
        current_value_per_share=current_value,
        contracts=1,
        max_profit=2.0,
        max_loss=2.4,  # $240/lot — inside the 2.5% envelope
        notes="",
        rolls=rolls,
        status="OPEN",
        journal={
            "core_thesis_rationale": "t",
            "structural_invalidation": "t",
            "expected_underlying_move_pct": 1.0,
            "pre_trade_emotional_state": "Calm",
            "pre_trade_confidence_rating": 3,
        },
        playbook_snapshot=_snapshot(),
        last_priced_at=datetime.datetime.now(datetime.UTC).isoformat(),
        book_id="B31",
    )


def _roll_leg_at_broker(expiry) -> "LegPosition":
    """The broker-side mirror of _roll_pos's short leg — without it,
    reconciliation drifts and halts entries before the roll can stage."""
    return LegPosition(
        con_id=1,
        symbol="XSP",
        sec_type="OPT",
        position=-1.0,
        avg_cost=0,
        occ_symbol=f"XSP{expiry:%y%m%d}P00610000",
    )


ORDER_META = {
    "legs": [
        {
            "occ": "XSP261218P00610000",
            "option_type": "PUT",
            "direction": "SHORT",
            "strike": 610.0,
            "expiration": "2026-12-18",
        },
        {
            "occ": "XSP261218P00605000",
            "option_type": "PUT",
            "direction": "LONG",
            "strike": 605.0,
            "expiration": "2026-12-18",
        },
    ],
    "quantity": 1,
    "strategy_type": "BULL_PUT_SPREAD",
    "expiration_date": "2026-12-18",
    "underlying": "XSP",
    "playbook_id": "spy_iron_condor_v1",
    "playbook_version": "1.0",
    "playbook_snapshot": _snapshot(),
}


def _order(order_id: str, status: str, ref: str) -> OrderModel:
    return OrderModel(
        id=order_id,
        book_id="B01",
        position_id=None,
        order_ref=ref,
        ib_order_id=100,
        ib_perm_id=90100,
        action="OPEN",
        combo_legs=ORDER_META,
        order_type="LIMIT",
        limit_price=-1.20,
        decision_midpoint=-1.25,
        status=status,
        submitted_at="t0",
        completed_at=None,
        encumbered_risk=380.0,
    )


class TestOrderStateSync:
    @pytest.mark.asyncio
    async def test_filled_entry_becomes_position_with_cash_credit(self, session_maker):
        ref = "basis:B01:o_fill:open"
        async with session_maker() as session:
            session.add(_order("o_fill", "SUBMITTED", ref))
            tp = _order("o_fill_tp", "SUBMITTED", f"{ref}:tp")
            tp.action = "CLOSE"
            tp.limit_price = -0.60
            tp.encumbered_risk = 0.0
            session.add(tp)
            await session.commit()
        broker = FakeBroker()
        broker.ref_states[ref] = RefState.FILLED
        broker.ref_states[f"{ref}:tp"] = RefState.OPEN  # GTC child rests on
        # Broker holds the resulting legs so reconciliation stays clean
        broker.position_rows = [
            LegPosition(
                con_id=1, symbol="XSP", sec_type="OPT", position=-1.0, avg_cost=0, occ_symbol="XSP261218P00610000"
            ),
            LegPosition(
                con_id=2, symbol="XSP", sec_type="OPT", position=1.0, avg_cost=0, occ_symbol="XSP261218P00605000"
            ),
        ]
        summary = await _run(session_maker, broker)
        assert "pos_o_fill" in summary.positions_created
        async with session_maker() as session:
            pos = await session.get(PositionModel, "pos_o_fill")
            order = await session.get(OrderModel, "o_fill")
            book = await session.get(BookModel, "B01")
        assert pos.status == "OPEN"
        assert pos.book_id == "B01"
        assert pos.premium_direction == "CREDIT"
        assert pos.entry_premium == 1.20
        assert pos.max_loss == 3.80  # encumbered_risk 380 / 100
        assert order.status == "FILLED"
        assert book.cash_balance == 10000.0 + 120.0  # credit received
        assert summary.reconciliation == "CLEAN"
        # The playbook contract rides the fill onto the position (#260, C5):
        # exits must run under the rules the trade was ENTERED under.
        assert pos.playbook_id == "spy_iron_condor_v1"
        assert pos.playbook_version == "1.0"
        assert pos.to_schema().playbook_snapshot.exit_rules.mandatory_exit_dte == 21
        assert pos.config_hash == "h"  # the fixture book's fingerprint rides along (#284)
        # The resting profit-taker is adopted by the new position (#258).
        async with session_maker() as session:
            tp = await session.get(OrderModel, "o_fill_tp")
        assert tp.position_id == "pos_o_fill"
        assert tp.status == "SUBMITTED"

    @pytest.mark.asyncio
    async def test_filled_entry_recomputes_max_loss_from_a_worse_than_decided_fill(self, session_maker):
        # #686: entry_premium/max_profit are fill-derived (#672), but
        # max_loss stayed the decision-time estimate — a fill at a worse net
        # than decided silently understated true deployed risk for every
        # later MAX_DEPLOYED gate check against this book. The 610/605
        # vertical is 5-wide; the fixture decides at a 1.20 credit
        # (encumbered_risk 380 -> max_loss 3.80), but the fill only captures
        # a 0.85 credit -> true max loss is 5.00 - 0.85 = 4.15, wider than
        # what was reserved at staging.
        ref = "basis:B01:o_fill:open"
        async with session_maker() as session:
            session.add(_order("o_fill", "SUBMITTED", ref))
            await session.commit()
        broker = FakeBroker()
        broker.ref_states[ref] = RefState.FILLED
        broker.execution_rows = [
            FillInfo(
                exec_id="x_short_worse",
                con_id=1,
                side="SLD",
                quantity=1.0,
                price=1.00,
                order_ref=ref,
                commission=None,
                exec_time="2026-08-22T20:00:00+00:00",
            ),
            FillInfo(
                exec_id="x_long_worse",
                con_id=2,
                side="BOT",
                quantity=1.0,
                price=0.15,
                order_ref=ref,
                commission=None,
                exec_time="2026-08-22T20:00:00+00:00",
            ),
        ]
        broker.position_rows = [
            LegPosition(
                con_id=1, symbol="XSP", sec_type="OPT", position=-1.0, avg_cost=0, occ_symbol="XSP261218P00610000"
            ),
            LegPosition(
                con_id=2, symbol="XSP", sec_type="OPT", position=1.0, avg_cost=0, occ_symbol="XSP261218P00605000"
            ),
        ]
        await _run(session_maker, broker)
        async with session_maker() as session:
            pos = await session.get(PositionModel, "pos_o_fill")
        assert pos.entry_premium == 0.85  # fill-derived credit, worse than the 1.20 decided
        assert pos.max_loss == pytest.approx(4.15)  # 5.00 width - 0.85 fill credit, NOT the stale 3.80 estimate

    @pytest.mark.asyncio
    async def test_filled_entry_at_exactly_zero_net_keeps_the_decision_time_estimate(self, session_maker):
        # #686 edge fix: `width_bound - abs(net)` maps net == 0.0 exactly to
        # max_loss_ps == width_bound on the debit branch, or 0.0 on the
        # credit branch (abs(0.0) == 0.0) — a push fill would either
        # over-encumber to the full width or, worse, encumber NOTHING.
        # Treated the same as a zero-span structure: keep the decision-time
        # estimate rather than recompute off a net of exactly zero.
        ref = "basis:B01:o_zero:open"
        async with session_maker() as session:
            session.add(_order("o_zero", "SUBMITTED", ref))
            await session.commit()
        broker = FakeBroker()
        broker.ref_states[ref] = RefState.FILLED
        broker.execution_rows = [
            FillInfo(
                exec_id="x_short_zero",
                con_id=1,
                side="SLD",
                quantity=1.0,
                price=0.50,
                order_ref=ref,
                commission=None,
                exec_time="2026-08-22T20:00:00+00:00",
            ),
            FillInfo(
                exec_id="x_long_zero",
                con_id=2,
                side="BOT",
                quantity=1.0,
                price=0.50,  # BOT - SLD at the same price -> net == 0.0 exactly
                order_ref=ref,
                commission=None,
                exec_time="2026-08-22T20:00:00+00:00",
            ),
        ]
        broker.position_rows = [
            LegPosition(
                con_id=1, symbol="XSP", sec_type="OPT", position=-1.0, avg_cost=0, occ_symbol="XSP261218P00610000"
            ),
            LegPosition(
                con_id=2, symbol="XSP", sec_type="OPT", position=1.0, avg_cost=0, occ_symbol="XSP261218P00605000"
            ),
        ]
        await _run(session_maker, broker)
        async with session_maker() as session:
            pos = await session.get(PositionModel, "pos_o_zero")
        assert pos.entry_premium == 0.0
        assert pos.max_loss == pytest.approx(3.80)  # decision-time estimate (encumbered_risk 380), NOT 5.00 or 0.0

    @pytest.mark.asyncio
    async def test_filled_entry_with_zero_span_legs_keeps_the_decision_time_estimate(self, session_maker):
        # #686/#421: a calendar's two legs share one strike — no span to
        # bound against, so the fill-derived max_loss recompute is skipped
        # and the decision-time (encumbered_risk) estimate stands, the same
        # "known gap" #356's roll recompute already accepts for these
        # zero-span structures.
        ref = "basis:B01:o_cal:open"
        async with session_maker() as session:
            order = _order("o_cal", "SUBMITTED", ref)
            order.combo_legs = {
                **ORDER_META,
                "legs": [
                    {
                        "occ": "XSP260918C00610000",
                        "option_type": "CALL",
                        "direction": "SHORT",
                        "strike": 610.0,
                        "expiration": "2026-09-18",
                    },
                    {
                        "occ": "XSP261016C00610000",
                        "option_type": "CALL",
                        "direction": "LONG",
                        "strike": 610.0,
                        "expiration": "2026-10-16",
                    },
                ],
                "strategy_type": "CALENDAR_SPREAD",
            }
            order.encumbered_risk = 120.0  # decision-time estimate, $1.20/share
            session.add(order)
            await session.commit()
        broker = FakeBroker()
        broker.ref_states[ref] = RefState.FILLED
        # No execution_rows: the fallback limit-derived net (-1.20, matching
        # the decided encumbrance) exercises this exactly like a real fill
        # at the decided price would — the point under test is width_bound.
        broker.position_rows = [
            LegPosition(
                con_id=1, symbol="XSP", sec_type="OPT", position=-1.0, avg_cost=0, occ_symbol="XSP260918C00610000"
            ),
            LegPosition(
                con_id=2, symbol="XSP", sec_type="OPT", position=1.0, avg_cost=0, occ_symbol="XSP261016C00610000"
            ),
        ]
        await _run(session_maker, broker)
        async with session_maker() as session:
            pos = await session.get(PositionModel, "pos_o_cal")
        assert pos.max_loss == 1.20  # unchanged — zero-span, recompute skipped

    @pytest.mark.asyncio
    async def test_filled_close_debits_the_buyback_cost(self, session_maker):
        # Closing a credit spread PAYS limit_price (negative = cash out). The
        # inverted sign credited the buy-back instead — every close inflated
        # the book by 2× the exit value (#257, audit finding C2).
        ref = "basis:B01:o_cls:close"
        async with session_maker() as session:
            session.add(
                PositionModel(
                    id="pos_c",
                    underlying="XSP",
                    strategy_type="BULL_PUT_SPREAD",
                    execution_mode="PAPER",
                    legs=[],
                    entry_date="2026-08-01",
                    expiration_date="2026-12-18",
                    entry_premium=1.20,
                    premium_direction="CREDIT",
                    current_value_per_share=0.30,
                    contracts=1,
                    max_profit=1.20,
                    max_loss=3.80,
                    notes="",
                    rolls=0,
                    status="OPEN",
                    journal={
                        "core_thesis_rationale": "t",
                        "structural_invalidation": "t",
                        "expected_underlying_move_pct": 1.0,
                        "pre_trade_emotional_state": "Calm",
                        "pre_trade_confidence_rating": 3,
                    },
                    book_id="B01",
                )
            )
            close = _order("o_cls", "SUBMITTED", ref)
            close.action = "CLOSE"
            close.position_id = "pos_c"
            close.limit_price = -0.30  # pay 0.30/share to buy the spread back
            close.encumbered_risk = 0.0
            session.add(close)
            await session.commit()
        broker = FakeBroker()
        broker.ref_states[ref] = RefState.FILLED
        await _run(session_maker, broker)
        async with session_maker() as session:
            pos = await session.get(PositionModel, "pos_c")
            book = await session.get(BookModel, "B01")
        assert pos.status == "CLOSED"
        assert book.cash_balance == 10000.0 - 30.0  # buy-back DEBITS cash
        assert pos.current_value_per_share == 0.30  # exit price IS the final mark (#280)

    @pytest.mark.asyncio
    async def test_filled_entry_credits_price_improvement_from_actual_fills(self, session_maker):
        # #666: booking the LIMIT price unconditionally never credits price
        # improvement — the fills ledger has the REAL execution prices. The
        # short 610 put fills at 1.50 (better than the decided credit
        # implies) and the long 605 put at 0.20: net credit 1.30/share, not
        # the 1.20 the order was staged at.
        ref = "basis:B01:o_fill:open"
        async with session_maker() as session:
            session.add(_order("o_fill", "SUBMITTED", ref))
            tp = _order("o_fill_tp", "SUBMITTED", f"{ref}:tp")
            tp.action = "CLOSE"
            tp.limit_price = -0.60
            tp.encumbered_risk = 0.0
            session.add(tp)
            await session.commit()
        broker = FakeBroker()
        broker.ref_states[ref] = RefState.FILLED
        broker.ref_states[f"{ref}:tp"] = RefState.OPEN
        broker.execution_rows = [
            FillInfo(
                exec_id="x_short",
                con_id=1,
                side="SLD",
                quantity=1.0,
                price=1.50,
                order_ref=ref,
                commission=None,
                exec_time="2026-08-22T20:00:00+00:00",
            ),
            FillInfo(
                exec_id="x_long",
                con_id=2,
                side="BOT",
                quantity=1.0,
                price=0.20,
                order_ref=ref,
                commission=None,
                exec_time="2026-08-22T20:00:00+00:00",
            ),
        ]
        broker.position_rows = [
            LegPosition(
                con_id=1, symbol="XSP", sec_type="OPT", position=-1.0, avg_cost=0, occ_symbol="XSP261218P00610000"
            ),
            LegPosition(
                con_id=2, symbol="XSP", sec_type="OPT", position=1.0, avg_cost=0, occ_symbol="XSP261218P00605000"
            ),
        ]
        await _run(session_maker, broker)
        async with session_maker() as session:
            pos = await session.get(PositionModel, "pos_o_fill")
            book = await session.get(BookModel, "B01")
        assert pos.entry_premium == 1.30  # fill-derived credit, not the 1.20 limit
        assert pos.premium_direction == "CREDIT"
        assert book.cash_balance == 10000.0 + 130.0  # improvement credited, not just the limit's 120
        assert not await _audits(session_maker, "FILL_PRICE_UNAVAILABLE_LIMIT_FALLBACK")

    @pytest.mark.asyncio
    async def test_filled_entry_falls_back_to_limit_price_when_no_fills_are_on_the_ledger(self, session_maker):
        # #666: a FILLED verdict from reqCompletedOrders whose reqExecutions
        # this same reconcile pass didn't (yet) see must not crash or invent
        # a price — it falls back to the limit and audits that it did.
        ref = "basis:B01:o_fill:open"
        async with session_maker() as session:
            session.add(_order("o_fill", "SUBMITTED", ref))
            tp = _order("o_fill_tp", "SUBMITTED", f"{ref}:tp")
            tp.action = "CLOSE"
            tp.limit_price = -0.60
            tp.encumbered_risk = 0.0
            session.add(tp)
            await session.commit()
        broker = FakeBroker()
        broker.ref_states[ref] = RefState.FILLED
        broker.ref_states[f"{ref}:tp"] = RefState.OPEN
        # No execution_rows at all — the fallback path.
        broker.position_rows = [
            LegPosition(
                con_id=1, symbol="XSP", sec_type="OPT", position=-1.0, avg_cost=0, occ_symbol="XSP261218P00610000"
            ),
            LegPosition(
                con_id=2, symbol="XSP", sec_type="OPT", position=1.0, avg_cost=0, occ_symbol="XSP261218P00605000"
            ),
        ]
        await _run(session_maker, broker)
        async with session_maker() as session:
            pos = await session.get(PositionModel, "pos_o_fill")
            book = await session.get(BookModel, "B01")
        assert pos.entry_premium == 1.20  # limit-price fallback, unchanged behavior
        assert book.cash_balance == 10000.0 + 120.0
        fallback_audits = await _audits(session_maker, "FILL_PRICE_UNAVAILABLE_LIMIT_FALLBACK")
        assert len(fallback_audits) == 1
        assert fallback_audits[0].payload["action"] == "OPEN"

    @pytest.mark.asyncio
    async def test_filled_entry_with_one_leg_missing_from_the_fills_ledger_falls_back_to_limit(self, session_maker):
        # #693: reqExecutions can surface fills for SOME of a combo's legs
        # but not all, on the same "the reconcile pass didn't see it yet"
        # race #666 already names for the zero-fills case. A non-empty but
        # INCOMPLETE fills ledger used to compute a plausible-looking net
        # from whatever was captured and book it as fully measured — this
        # order's combo has 2 legs (ORDER_META); only the short leg's fill
        # ever lands.
        ref = "basis:B01:o_fill:open"
        async with session_maker() as session:
            session.add(_order("o_fill", "SUBMITTED", ref))
            tp = _order("o_fill_tp", "SUBMITTED", f"{ref}:tp")
            tp.action = "CLOSE"
            tp.limit_price = -0.60
            tp.encumbered_risk = 0.0
            session.add(tp)
            await session.commit()
        broker = FakeBroker()
        broker.ref_states[ref] = RefState.FILLED
        broker.ref_states[f"{ref}:tp"] = RefState.OPEN
        broker.execution_rows = [
            FillInfo(
                exec_id="x_short_only",
                con_id=1,
                side="SLD",
                quantity=1.0,
                price=1.50,
                order_ref=ref,
                commission=None,
                exec_time="2026-08-22T20:00:00+00:00",
            ),
            # con_id=2 (the long leg) never arrives this reconcile pass.
        ]
        broker.position_rows = [
            LegPosition(
                con_id=1, symbol="XSP", sec_type="OPT", position=-1.0, avg_cost=0, occ_symbol="XSP261218P00610000"
            ),
            LegPosition(
                con_id=2, symbol="XSP", sec_type="OPT", position=1.0, avg_cost=0, occ_symbol="XSP261218P00605000"
            ),
        ]
        await _run(session_maker, broker)
        async with session_maker() as session:
            pos = await session.get(PositionModel, "pos_o_fill")
            book = await session.get(BookModel, "B01")
        assert pos.entry_premium == 1.20  # limit-price fallback, NOT a number derived from the 1 captured leg
        assert book.cash_balance == 10000.0 + 120.0
        fallback_audits = await _audits(session_maker, "FILL_PRICE_UNAVAILABLE_LIMIT_FALLBACK")
        assert len(fallback_audits) == 1
        assert fallback_audits[0].payload["action"] == "OPEN"

    @pytest.mark.asyncio
    async def test_filled_close_with_short_quantity_on_a_leg_falls_back_to_limit(self, session_maker):
        # #693: both legs are represented in the fills ledger, but one leg's
        # captured quantity (0.5) is short of the order's full intended size
        # (1 contract) — a partial capture on quantity, not just leg count.
        ref = "basis:B01:o_cls:close"
        async with session_maker() as session:
            session.add(
                PositionModel(
                    id="pos_c2",
                    underlying="XSP",
                    strategy_type="BULL_PUT_SPREAD",
                    execution_mode="PAPER",
                    legs=[],
                    entry_date="2026-08-01",
                    expiration_date="2026-12-18",
                    entry_premium=1.20,
                    premium_direction="CREDIT",
                    current_value_per_share=0.30,
                    contracts=1,
                    max_profit=1.20,
                    max_loss=3.80,
                    notes="",
                    rolls=0,
                    status="OPEN",
                    journal={
                        "core_thesis_rationale": "t",
                        "structural_invalidation": "t",
                        "expected_underlying_move_pct": 1.0,
                        "pre_trade_emotional_state": "Calm",
                        "pre_trade_confidence_rating": 3,
                    },
                    book_id="B01",
                )
            )
            close = _order("o_cls", "SUBMITTED", ref)
            close.action = "CLOSE"
            close.position_id = "pos_c2"
            close.limit_price = -0.30
            close.encumbered_risk = 0.0
            session.add(close)
            await session.commit()
        broker = FakeBroker()
        broker.ref_states[ref] = RefState.FILLED
        broker.execution_rows = [
            FillInfo(
                exec_id="x_close_short",
                con_id=1,
                side="BOT",
                quantity=1.0,
                price=0.20,
                order_ref=ref,
                commission=None,
                exec_time="2026-08-22T20:00:00+00:00",
            ),
            FillInfo(
                exec_id="x_close_long_partial",
                con_id=2,
                side="SLD",
                quantity=0.5,  # short of the order's 1-contract size
                price=0.05,
                order_ref=ref,
                commission=None,
                exec_time="2026-08-22T20:00:00+00:00",
            ),
        ]
        await _run(session_maker, broker)
        async with session_maker() as session:
            pos = await session.get(PositionModel, "pos_c2")
            book = await session.get(BookModel, "B01")
        assert pos.current_value_per_share == 0.30  # limit-price fallback, NOT the partial-fill-derived 0.15
        assert book.cash_balance == 10000.0 - 30.0
        fallback_audits = await _audits(session_maker, "FILL_PRICE_UNAVAILABLE_LIMIT_FALLBACK")
        assert len(fallback_audits) == 1
        assert fallback_audits[0].payload["action"] == "CLOSE"

    @pytest.mark.asyncio
    async def test_filled_close_on_a_ratio_expanded_bwb_leg_is_not_wrongly_treated_as_short_a_leg(self, session_maker):
        # #693 fix-forward (#132 interaction): a BWB body stores its ratio
        # expanded into duplicate leg dicts in both PositionModel.legs and a
        # CLOSE order's combo_legs["legs"] ([dict(l) for l in pos.legs]) —
        # 3 real legs (upper, body, lower) show up as 4 raw dicts. IBKR
        # combos carry the body's ratio on ONE conId, not two, so the fills
        # ledger only ever reports 3 distinct con_ids. Counting raw leg
        # dicts as "expected legs" would make this combo permanently look
        # one leg short and force every BWB close onto the limit-price
        # fallback — this asserts the fill-derived net is used instead.
        ref = "basis:B01:o_bwb:close"
        bwb_legs = [
            {
                "option_type": "PUT",
                "direction": "LONG",
                "strike": 620.0,
                "expiration": "2026-12-18",
                "delta": -0.10,
                "theta": 0.02,
                "vega": 0.1,
                "gamma": 0.01,
            },
            {
                "option_type": "PUT",
                "direction": "SHORT",
                "strike": 610.0,
                "expiration": "2026-12-18",
                "delta": -0.30,
                "theta": 0.02,
                "vega": 0.1,
                "gamma": 0.01,
            },
            {
                "option_type": "PUT",
                "direction": "SHORT",
                "strike": 610.0,
                "expiration": "2026-12-18",
                "delta": -0.30,
                "theta": 0.02,
                "vega": 0.1,
                "gamma": 0.01,
            },
            {
                "option_type": "PUT",
                "direction": "LONG",
                "strike": 600.0,
                "expiration": "2026-12-18",
                "delta": -0.05,
                "theta": 0.02,
                "vega": 0.1,
                "gamma": 0.01,
            },
        ]
        async with session_maker() as session:
            session.add(
                PositionModel(
                    id="pos_bwb",
                    underlying="XSP",
                    strategy_type="BROKEN_WING_BUTTERFLY",
                    execution_mode="PAPER",
                    legs=bwb_legs,
                    entry_date="2026-08-01",
                    expiration_date="2026-12-18",
                    entry_premium=2.50,
                    premium_direction="CREDIT",
                    current_value_per_share=0.50,
                    contracts=1,
                    max_profit=2.50,
                    max_loss=7.50,
                    notes="",
                    rolls=0,
                    status="OPEN",
                    journal={
                        "core_thesis_rationale": "t",
                        "structural_invalidation": "t",
                        "expected_underlying_move_pct": 1.0,
                        "pre_trade_emotional_state": "Calm",
                        "pre_trade_confidence_rating": 3,
                    },
                    book_id="B01",
                )
            )
            close = _order("o_bwb", "SUBMITTED", ref)
            close.action = "CLOSE"
            close.position_id = "pos_bwb"
            close.limit_price = -0.60
            close.encumbered_risk = 0.0
            close.combo_legs = {"legs": bwb_legs, "quantity": 1, "exit_trigger": "PROFIT_TARGET"}
            session.add(close)
            await session.commit()
        broker = FakeBroker()
        broker.ref_states[ref] = RefState.FILLED
        broker.execution_rows = [
            FillInfo(
                exec_id="x_upper",
                con_id=1,
                side="SLD",
                quantity=1.0,
                price=0.05,
                order_ref=ref,
                commission=None,
                exec_time="2026-08-22T20:00:00+00:00",
            ),
            FillInfo(
                exec_id="x_body",
                con_id=2,
                side="BOT",
                quantity=2.0,  # the body's ratio-2 fill lands on ONE conId
                price=0.30,
                order_ref=ref,
                commission=None,
                exec_time="2026-08-22T20:00:00+00:00",
            ),
            FillInfo(
                exec_id="x_lower",
                con_id=3,
                side="SLD",
                quantity=1.0,
                price=0.05,
                order_ref=ref,
                commission=None,
                exec_time="2026-08-22T20:00:00+00:00",
            ),
        ]
        await _run(session_maker, broker)
        async with session_maker() as session:
            pos = await session.get(PositionModel, "pos_bwb")
        # fill-derived net = -0.05 (upper SLD) + 0.30*2 (body BOT, ratio 2) - 0.05 (lower SLD) = 0.50,
        # negated for CLOSE's signed-cash-flow convention then abs()'d — same 0.50 either way here.
        assert pos.current_value_per_share == pytest.approx(0.50)
        fallback_audits = await _audits(session_maker, "FILL_PRICE_UNAVAILABLE_LIMIT_FALLBACK")
        assert not fallback_audits  # NOT the permanent-fallback regression this test guards against

    @pytest.mark.asyncio
    async def test_filled_close_with_a_ratio_leg_short_on_quantity_still_falls_back(self, session_maker):
        # #693: a ratio-2 leg (the BWB body) can fill on its single conId
        # without filling its FULL ratio-scaled size — the per-conId floor
        # (q >= contracts) alone would pass a body that only filled 1 of
        # its 2 expected contracts, understating the fill-derived net and
        # booking it as measured. This must fall back instead, same as an
        # ordinary leg short on quantity.
        ref = "basis:B01:o_bwb2:close"
        bwb_legs = [
            {
                "option_type": "PUT",
                "direction": "LONG",
                "strike": 620.0,
                "expiration": "2026-12-18",
                "delta": -0.10,
                "theta": 0.02,
                "vega": 0.1,
                "gamma": 0.01,
            },
            {
                "option_type": "PUT",
                "direction": "SHORT",
                "strike": 610.0,
                "expiration": "2026-12-18",
                "delta": -0.30,
                "theta": 0.02,
                "vega": 0.1,
                "gamma": 0.01,
            },
            {
                "option_type": "PUT",
                "direction": "SHORT",
                "strike": 610.0,
                "expiration": "2026-12-18",
                "delta": -0.30,
                "theta": 0.02,
                "vega": 0.1,
                "gamma": 0.01,
            },
            {
                "option_type": "PUT",
                "direction": "LONG",
                "strike": 600.0,
                "expiration": "2026-12-18",
                "delta": -0.05,
                "theta": 0.02,
                "vega": 0.1,
                "gamma": 0.01,
            },
        ]
        async with session_maker() as session:
            session.add(
                PositionModel(
                    id="pos_bwb2",
                    underlying="XSP",
                    strategy_type="BROKEN_WING_BUTTERFLY",
                    execution_mode="PAPER",
                    legs=bwb_legs,
                    entry_date="2026-08-01",
                    expiration_date="2026-12-18",
                    entry_premium=2.50,
                    premium_direction="CREDIT",
                    current_value_per_share=0.50,
                    contracts=1,
                    max_profit=2.50,
                    max_loss=7.50,
                    notes="",
                    rolls=0,
                    status="OPEN",
                    journal={
                        "core_thesis_rationale": "t",
                        "structural_invalidation": "t",
                        "expected_underlying_move_pct": 1.0,
                        "pre_trade_emotional_state": "Calm",
                        "pre_trade_confidence_rating": 3,
                    },
                    book_id="B01",
                )
            )
            close = _order("o_bwb2", "SUBMITTED", ref)
            close.action = "CLOSE"
            close.position_id = "pos_bwb2"
            close.limit_price = -0.60
            close.encumbered_risk = 0.0
            close.combo_legs = {"legs": bwb_legs, "quantity": 1, "exit_trigger": "PROFIT_TARGET"}
            session.add(close)
            await session.commit()
        broker = FakeBroker()
        broker.ref_states[ref] = RefState.FILLED
        broker.execution_rows = [
            FillInfo(
                exec_id="x_upper2",
                con_id=1,
                side="SLD",
                quantity=1.0,
                price=0.05,
                order_ref=ref,
                commission=None,
                exec_time="2026-08-22T20:00:00+00:00",
            ),
            FillInfo(
                exec_id="x_body2",
                con_id=2,
                side="BOT",
                quantity=1.0,  # only 1 of the body's 2 expected contracts filled
                price=0.30,
                order_ref=ref,
                commission=None,
                exec_time="2026-08-22T20:00:00+00:00",
            ),
            FillInfo(
                exec_id="x_lower2",
                con_id=3,
                side="SLD",
                quantity=1.0,
                price=0.05,
                order_ref=ref,
                commission=None,
                exec_time="2026-08-22T20:00:00+00:00",
            ),
        ]
        await _run(session_maker, broker)
        async with session_maker() as session:
            pos = await session.get(PositionModel, "pos_bwb2")
        assert pos.current_value_per_share == 0.60  # limit-price fallback, NOT the understated fill-derived net
        fallback_audits = await _audits(session_maker, "FILL_PRICE_UNAVAILABLE_LIMIT_FALLBACK")
        assert len(fallback_audits) == 1
        assert fallback_audits[0].payload["action"] == "CLOSE"

    @pytest.mark.asyncio
    async def test_filled_close_credits_price_improvement_from_actual_fills(self, session_maker):
        # #666: buying back the credit spread at a BETTER (cheaper) price
        # than the limit asked for must book the CHEAPER real cost, not the
        # limit's more conservative one.
        ref = "basis:B01:o_cls:close"
        async with session_maker() as session:
            session.add(
                PositionModel(
                    id="pos_c",
                    underlying="XSP",
                    strategy_type="BULL_PUT_SPREAD",
                    execution_mode="PAPER",
                    legs=[],
                    entry_date="2026-08-01",
                    expiration_date="2026-12-18",
                    entry_premium=1.20,
                    premium_direction="CREDIT",
                    current_value_per_share=0.30,
                    contracts=1,
                    max_profit=1.20,
                    max_loss=3.80,
                    notes="",
                    rolls=0,
                    status="OPEN",
                    journal={
                        "core_thesis_rationale": "t",
                        "structural_invalidation": "t",
                        "expected_underlying_move_pct": 1.0,
                        "pre_trade_emotional_state": "Calm",
                        "pre_trade_confidence_rating": 3,
                    },
                    book_id="B01",
                )
            )
            close = _order("o_cls", "SUBMITTED", ref)
            close.action = "CLOSE"
            close.position_id = "pos_c"
            close.limit_price = -0.30  # asked to pay up to 0.30/share
            close.encumbered_risk = 0.0
            session.add(close)
            await session.commit()
        broker = FakeBroker()
        broker.ref_states[ref] = RefState.FILLED
        # Closing the bag SELLS the short leg back and BUYS the long leg
        # back — the mirror of the entry's own sides. Filled cheaper than
        # asked: buy back the short for 0.20 (BOT), sell the long for 0.05
        # (SLD) -> raw fill-derived net (BOT-positive) = 0.20-0.05 = 0.15,
        # negated (#347, close reverses sides) -> -0.15, i.e. paid 0.15/share
        # to close, better than the 0.30 the limit allowed.
        broker.execution_rows = [
            FillInfo(
                exec_id="x_close_short",
                con_id=1,
                side="BOT",
                quantity=1.0,
                price=0.20,
                order_ref=ref,
                commission=None,
                exec_time="2026-08-22T20:00:00+00:00",
            ),
            FillInfo(
                exec_id="x_close_long",
                con_id=2,
                side="SLD",
                quantity=1.0,
                price=0.05,
                order_ref=ref,
                commission=None,
                exec_time="2026-08-22T20:00:00+00:00",
            ),
        ]
        await _run(session_maker, broker)
        async with session_maker() as session:
            pos = await session.get(PositionModel, "pos_c")
            book = await session.get(BookModel, "B01")
        assert pos.current_value_per_share == pytest.approx(0.15)  # fill-derived exit, not the 0.30 limit
        assert book.cash_balance == pytest.approx(10000.0 - 15.0)  # cheaper buy-back debits less
        assert not await _audits(session_maker, "FILL_PRICE_UNAVAILABLE_LIMIT_FALLBACK")

    @pytest.mark.asyncio
    async def test_close_fill_on_already_closed_position_applies_no_cash(self, session_maker):
        # Audit II (#342): the cash adjustment sat OUTSIDE the OPEN guard — if
        # an operator external-close resolution booked the exit first, the
        # broker fill arriving later re-applied the same cash flow.
        ref = "basis:B01:o_dbl:close"
        async with session_maker() as session:
            session.add(
                PositionModel(
                    id="pos_dbl",
                    underlying="XSP",
                    strategy_type="BULL_PUT_SPREAD",
                    execution_mode="PAPER",
                    legs=[],
                    entry_date="2026-08-01",
                    expiration_date="2026-12-18",
                    entry_premium=1.20,
                    premium_direction="CREDIT",
                    current_value_per_share=0.30,
                    contracts=1,
                    max_profit=1.20,
                    max_loss=3.80,
                    notes="",
                    rolls=0,
                    status="CLOSED",  # a resolution already closed it (and moved the cash)
                    journal={
                        "core_thesis_rationale": "t",
                        "structural_invalidation": "t",
                        "expected_underlying_move_pct": 1.0,
                        "pre_trade_emotional_state": "Calm",
                        "pre_trade_confidence_rating": 3,
                    },
                    book_id="B01",
                )
            )
            close = _order("o_dbl", "SUBMITTED", ref)
            close.action = "CLOSE"
            close.position_id = "pos_dbl"
            close.limit_price = -0.30
            close.encumbered_risk = 0.0
            session.add(close)
            await session.commit()
        broker = FakeBroker()
        broker.ref_states[ref] = RefState.FILLED
        summary = await _run(session_maker, broker)
        async with session_maker() as session:
            order = await session.get(OrderModel, "o_dbl")
            book = await session.get(BookModel, "B01")
            pms = (
                (await session.execute(select(ClosurePostMortemModel).filter_by(position_id="pos_dbl"))).scalars().all()
            )
        assert order.status == "FILLED"  # the order itself still settles
        assert book.cash_balance == 10000.0  # cash NOT applied a second time
        assert pms == []  # no duplicate expectancy row either
        assert await _audits(session_maker, "CLOSE_FILL_ON_NON_OPEN")
        assert any("CLOSE FILL ON NON-OPEN" in n for n in summary.notes)

    @pytest.mark.asyncio
    async def test_close_fill_race_with_a_concurrent_external_close_applies_no_cash(self, session_maker, monkeypatch):
        # #463 (Audit II R3 F3): the `pos.status == "OPEN"` check here reads
        # the (possibly stale) identity map — an operator's external-close
        # resolution landing via a DIFFERENT session in the gap between this
        # fetch and the write must not also get this fill's cash applied.
        # Simulate the gap deterministically: intercept the FIRST read this
        # call makes (the book fetch, before #466's order-status stamp opens
        # a write transaction on this session — racing a second SQLite
        # writer after that point deadlocks rather than interleaving) and,
        # from inside it, close the position via a second session before
        # returning control. The conditional UPDATE, not the fetched
        # pos.status, must be what stops the double-book.
        ref = "basis:B01:o_race:close"
        async with session_maker() as session:
            session.add(
                PositionModel(
                    id="pos_race",
                    underlying="XSP",
                    strategy_type="BULL_PUT_SPREAD",
                    execution_mode="PAPER",
                    legs=[],
                    entry_date="2026-08-01",
                    expiration_date="2026-12-18",
                    entry_premium=1.20,
                    premium_direction="CREDIT",
                    current_value_per_share=0.30,
                    contracts=1,
                    max_profit=1.20,
                    max_loss=3.80,
                    notes="",
                    rolls=0,
                    status="OPEN",
                    journal={
                        "core_thesis_rationale": "t",
                        "structural_invalidation": "t",
                        "expected_underlying_move_pct": 1.0,
                        "pre_trade_emotional_state": "Calm",
                        "pre_trade_confidence_rating": 3,
                    },
                    book_id="B01",
                )
            )
            close = _order("o_race", "SUBMITTED", ref)
            close.action = "CLOSE"
            close.position_id = "pos_race"
            close.limit_price = -0.30
            close.encumbered_risk = 0.0
            session.add(close)
            await session.commit()

        from backend.executor import ExecutorRunSummary, _order_to_position

        original_get = AsyncSession.get
        triggered = False

        async def racing_get(self_session, model, ident, *a, **kw):
            nonlocal triggered
            if not triggered and model is BookModel:
                triggered = True
                monkeypatch.setattr(AsyncSession, "get", original_get)
                async with session_maker() as other:
                    other_pos = await other.get(PositionModel, "pos_race")
                    other_pos.status = "CLOSED"
                    await other.commit()
            return await original_get(self_session, model, ident, *a, **kw)

        monkeypatch.setattr(AsyncSession, "get", racing_get)
        summary = ExecutorRunSummary(run_started_at="2026-08-20T00:00:00+00:00", run_date="2026-08-20")
        async with session_maker() as session:
            order = await session.get(OrderModel, "o_race")
            await _order_to_position(session, order, summary)
            await session.commit()

        async with session_maker() as session:
            order = await session.get(OrderModel, "o_race")
            book = await session.get(BookModel, "B01")
            pms = (
                (await session.execute(select(ClosurePostMortemModel).filter_by(position_id="pos_race")))
                .scalars()
                .all()
            )
        assert order.status == "FILLED"  # the order itself still settles
        assert book.cash_balance == 10000.0  # cash NOT applied — the race lost
        assert pms == []  # no duplicate expectancy row
        assert await _audits(session_maker, "CLOSE_FILL_ON_NON_OPEN")

    @pytest.mark.asyncio
    async def test_sync_skips_a_verdict_when_a_console_terminalization_wins_the_race(self, session_maker, monkeypatch):
        # #466 (Audit II R3 F7): the sync loads its pending snapshot, computes
        # a verdict from a single broker report, and used to stamp that
        # verdict onto the row unconditionally. An operator's
        # acknowledge_cancelled terminalization (record_external_close)
        # landing on THIS row via a DIFFERENT session, in the gap between the
        # snapshot and the sync's own write, must win — not be silently
        # overwritten by the sync's own (now stale) verdict, which would
        # resurrect a pending latch on an already-terminalized order and
        # contradict the terminalization's own audit row. Intercept the
        # sync's first order-status UPDATE and, from inside it, terminalize
        # the row via a second session before the real UPDATE runs.
        from sqlalchemy.sql.dml import Update

        ref = "basis:B01:o_stale:open"
        async with session_maker() as session:
            session.add(_order("o_stale", "STAGED", ref))
            # #650: a real, same-day reconciliation baseline — without one,
            # the missing-baseline case holds this row instead of ever
            # reaching the status UPDATE this test intercepts.
            session.add(
                ReconciliationRunModel(
                    run_at=f"{_FROZEN_TODAY.isoformat()}T22:50:00+00:00",
                    broker_snapshot={},
                    books_expected={},
                    result="CLEAN",
                    drift_details=None,
                )
            )
            await session.commit()

        original_execute = AsyncSession.execute
        triggered = False

        async def racing_execute(self_session, statement, *a, **kw):
            nonlocal triggered
            if not triggered and isinstance(statement, Update) and statement.table.name == "orders":
                triggered = True
                monkeypatch.setattr(AsyncSession, "execute", original_execute)
                async with session_maker() as other:
                    other_order = await other.get(OrderModel, "o_stale")
                    other_order.status = "CANCELLED"
                    other_order.completed_at = "2026-08-20T00:00:00+00:00"
                    await other.commit()
            return await original_execute(self_session, statement, *a, **kw)

        monkeypatch.setattr(AsyncSession, "execute", racing_execute)
        broker = FakeBroker()  # ref UNKNOWN at broker
        summary = await _run(session_maker, broker)

        assert ref not in summary.intents_expired  # the sync's own verdict never landed
        async with session_maker() as session:
            order = await session.get(OrderModel, "o_stale")
        assert order.status == "CANCELLED"  # exactly as the concurrent terminalization left it
        assert order.completed_at == "2026-08-20T00:00:00+00:00"
        assert await _audits(session_maker, "ORDER_SYNC_SKIPPED_CONCURRENT_WRITE")

    @pytest.mark.asyncio
    async def test_profit_taker_fill_settles_even_same_day_as_entry(self, session_maker):
        # C1 (#258): the GTC child fills at the broker with no human in the
        # loop. Hardest ordering: entry AND profit-taker fill the same day —
        # the sync must create the position from the entry first, then settle
        # the child's close against it. Cash: +credit at entry, -buyback at TP.
        ref = "basis:B01:o_ft:open"
        async with session_maker() as session:
            session.add(_order("o_ft", "SUBMITTED", ref))
            tp = _order("o_ft_tp", "SUBMITTED", f"{ref}:tp")
            tp.action = "CLOSE"
            tp.combo_legs = {**ORDER_META, "exit_trigger": "PROFIT_TARGET"}
            tp.limit_price = -0.60  # buy back at half the 1.20 credit
            tp.encumbered_risk = 0.0
            session.add(tp)
            await session.commit()
        broker = FakeBroker()
        broker.ref_states[ref] = RefState.FILLED
        broker.ref_states[f"{ref}:tp"] = RefState.FILLED
        summary = await _run(session_maker, broker)
        async with session_maker() as session:
            pos = await session.get(PositionModel, "pos_o_ft")
            tp_row = await session.get(OrderModel, "o_ft_tp")
            book = await session.get(BookModel, "B01")
        assert pos.status == "CLOSED"
        assert tp_row.status == "FILLED"
        assert tp_row.position_id == "pos_o_ft"
        assert book.cash_balance == 10000.0 + 120.0 - 60.0
        assert summary.reconciliation == "CLEAN"  # opened and closed → flat at broker
        # The closure wrote its expectancy row (#261): 1.20 in, 0.60 out.
        async with session_maker() as session:
            pm = (
                (await session.execute(select(ClosurePostMortemModel).filter_by(position_id="pos_o_ft")))
                .scalars()
                .one()
            )
        assert pm.exit_trigger == "PROFIT_TARGET"
        assert pm.outcome == "WIN"
        assert pm.realized_pnl == 60.0

    @pytest.mark.asyncio
    async def test_partial_fill_latches_and_halts_the_book(self, session_maker):
        # M1 (#283): a cancelled order that executed SOMETHING first must not
        # book at full size or vanish quietly — latch PARTIAL, halt the book,
        # leave the correction to a human.
        ref = "basis:B01:o_part:open"
        async with session_maker() as session:
            session.add(_order("o_part", "SUBMITTED", ref))
            await session.commit()
        broker = FakeBroker()
        broker.ref_states[ref] = RefState.CANCELLED
        broker.execution_rows = [
            FillInfo(
                exec_id="e_part1",
                con_id=1,
                side="SLD",
                quantity=1.0,
                price=1.85,
                order_ref=ref,
                commission=1.0,
                exec_time="2024-01-01T00:00:00+00:00",
            )
        ]
        await _run(session_maker, broker)
        async with session_maker() as session:
            order = await session.get(OrderModel, "o_part")
            control = await session.get(TradingControlModel, "B01")
        assert order.status == "PARTIAL"
        assert control.state == "HALT_ENTRIES"
        assert await _audits(session_maker, "PARTIAL_FILL")
        # The latch is one-shot: the next run must not re-alert.
        broker2 = FakeBroker()
        broker2.ref_states[ref] = RefState.CANCELLED
        await _run(session_maker, broker2)
        assert len(await _audits(session_maker, "PARTIAL_FILL")) == 1

    @pytest.mark.asyncio
    async def test_missed_night_gap_is_announced(self, session_maker):
        # M2 (#283): a skipped night's fills are unrecoverable by the nightly
        # APIs — the run must say so, not pretend continuity.
        async with session_maker() as session:
            session.add(
                ReconciliationRunModel(
                    run_at="2026-08-12T22:50:00+00:00",  # a week ago
                    broker_snapshot={},
                    books_expected={},
                    result="CLEAN",
                    drift_details=None,
                )
            )
            await session.commit()
        broker = FakeBroker()
        summary = await _run(session_maker, broker)
        assert any("MISSED NIGHT" in n for n in summary.notes)
        assert await _audits(session_maker, "MISSED_NIGHT_GAP")

    @pytest.mark.asyncio
    async def test_stale_staged_intent_expires(self, session_maker):
        ref = "basis:B01:o_stale:open"
        async with session_maker() as session:
            session.add(_order("o_stale", "STAGED", ref))
            # #650: a real, same-day reconciliation baseline — otherwise the
            # missing-baseline case (its own test below) holds this instead
            # of terminalizing it.
            session.add(
                ReconciliationRunModel(
                    run_at=f"{_FROZEN_TODAY.isoformat()}T22:50:00+00:00",
                    broker_snapshot={},
                    books_expected={},
                    result="CLEAN",
                    drift_details=None,
                )
            )
            await session.commit()
        broker = FakeBroker()  # ref UNKNOWN at broker
        summary = await _run(session_maker, broker)
        assert ref in summary.intents_expired
        assert await _audits(session_maker, "INTENT_EXPIRED")
        async with session_maker() as session:
            order = await session.get(OrderModel, "o_stale")
        assert order.status == "CANCELLED"

    @pytest.mark.asyncio
    async def test_expired_day_order_releases_encumbrance(self, session_maker):
        ref = "basis:B01:o_exp:open"
        async with session_maker() as session:
            session.add(_order("o_exp", "SUBMITTED", ref))
            await session.commit()
        broker = FakeBroker()
        broker.ref_states[ref] = RefState.CANCELLED
        await _run(session_maker, broker)
        async with session_maker() as session:
            order = await session.get(OrderModel, "o_exp")
        assert order.status == "CANCELLED"
        assert await _audits(session_maker, "ORDER_EXPIRED_AT_BROKER")

    @pytest.mark.asyncio
    async def test_broker_rejection_is_stamped_rejected_not_cancelled(self, session_maker):
        # #627: the sync used to collapse every non-filled terminal order to
        # CANCELLED regardless of WHY — a genuine broker rejection (the
        # sign-inverted incident's own shape) is now distinguishable, using
        # the completedStatus text the reconcile()-level capture shim
        # recovers.
        ref = "basis:B01:o_rej:open"
        async with session_maker() as session:
            session.add(_order("o_rej", "SUBMITTED", ref))
            await session.commit()
        broker = FakeBroker()
        broker.ref_states[ref] = RefState.CANCELLED
        broker.rejection_reasons[ref] = "Rejected by System: Guaranteed-to-Lose combination orders are not allowed"
        await _run(session_maker, broker)
        async with session_maker() as session:
            order = await session.get(OrderModel, "o_rej")
        assert order.status == "REJECTED"
        (event,) = await _audits(session_maker, "ORDER_REJECTED")
        assert event.payload["reason"] == "Rejected by System: Guaranteed-to-Lose combination orders are not allowed"
        assert event.payload["order_ref"] == ref
        # A genuine rejection is urgent — unlike routine expiry, it must
        # reach the operator via the nightly urgent push, not just the trail.
        assert not await _audits(session_maker, "ORDER_EXPIRED_AT_BROKER")

    @pytest.mark.asyncio
    async def test_restore_gap_holds_unknown_staged_intent_instead_of_expiring(self, session_maker):
        # #542: after restoring a backup ≥2 market days old,
        # reqCompletedOrders/reqExecutions cannot see a fill from the gap —
        # a restored pending row that actually filled in the gap reads
        # UNKNOWN with no local FillModel evidence either (the restore lost
        # it too). Terminalizing (INTENT_EXPIRED) would bury real broker
        # state on evidence the restore destroyed.
        async with session_maker() as session:
            session.add(
                ReconciliationRunModel(
                    run_at="2026-08-10T22:50:00+00:00",  # well over a week ago
                    broker_snapshot={},
                    books_expected={},
                    result="CLEAN",
                    drift_details=None,
                )
            )
            ref = "basis:B01:o_gap_staged:open"
            session.add(_order("o_gap_staged", "STAGED", ref))
            await session.commit()
        broker = FakeBroker()  # ref UNKNOWN at broker
        summary = await _run(session_maker, broker)
        assert ref not in summary.intents_expired
        assert ref in summary.restore_gap_held
        assert not await _audits(session_maker, "INTENT_EXPIRED")
        assert await _audits(session_maker, "RESTORE_GAP_UNKNOWN_HELD")
        async with session_maker() as session:
            order = await session.get(OrderModel, "o_gap_staged")
        assert order.status == "STAGED"  # untouched, not CANCELLED
        assert any("RESTORE GAP" in n for n in summary.notes)

    @pytest.mark.asyncio
    async def test_restore_gap_holds_unknown_submitted_order_instead_of_losing_it(self, session_maker):
        # #542: the general UNKNOWN arm (not just the STAGED intent one) has
        # the same restore-gap blind spot — an entry that actually filled at
        # the broker during the gap must not be stamped ORDER_LOST_AT_BROKER
        # and have its encumbrance released while the position never got
        # booked.
        ref = "basis:B01:o_gap_submitted:open"
        async with session_maker() as session:
            session.add(
                ReconciliationRunModel(
                    run_at="2026-08-10T22:50:00+00:00",
                    broker_snapshot={},
                    books_expected={},
                    result="CLEAN",
                    drift_details=None,
                )
            )
            session.add(_order("o_gap_submitted", "SUBMITTED", ref))
            await session.commit()
        broker = FakeBroker()  # ref UNKNOWN at broker, no fills recorded
        summary = await _run(session_maker, broker)
        assert ref in summary.restore_gap_held
        assert not await _audits(session_maker, "ORDER_LOST_AT_BROKER")
        assert await _audits(session_maker, "RESTORE_GAP_UNKNOWN_HELD")
        async with session_maker() as session:
            order = await session.get(OrderModel, "o_gap_submitted")
        assert order.status == "SUBMITTED"  # untouched
        assert order.encumbered_risk == 380.0  # encumbrance never released

    @pytest.mark.asyncio
    async def test_never_reconciled_database_holds_unknowns_instead_of_reading_as_zero_gap(self, session_maker):
        # #650: no prior ReconciliationRunModel row at all (an empty/fresh
        # database, or a restore of a pre-reconciliation backup) used to
        # compute gap_trading_days=0 — "no gap," the most-dangerous-possible
        # default — and terminalize UNKNOWN verdicts on the exact run where
        # trust in the ledger is lowest. It must hold exactly like a real
        # multi-day gap does, not behave like a clean same-day run.
        ref = "basis:B01:o_never_reconciled:open"
        async with session_maker() as session:
            session.add(_order("o_never_reconciled", "STAGED", ref))
            await session.commit()
        broker = FakeBroker()  # ref UNKNOWN at broker
        summary = await _run(session_maker, broker)
        assert ref not in summary.intents_expired
        assert ref in summary.restore_gap_held
        assert not await _audits(session_maker, "INTENT_EXPIRED")
        assert await _audits(session_maker, "RESTORE_GAP_UNKNOWN_HELD")
        assert await _audits(session_maker, "NO_RECONCILIATION_BASELINE")
        async with session_maker() as session:
            order = await session.get(OrderModel, "o_never_reconciled")
        assert order.status == "STAGED"  # untouched, not CANCELLED
        assert any("NO RECONCILIATION BASELINE" in n for n in summary.notes)

    @pytest.mark.asyncio
    async def test_small_gap_still_terminalizes_unknowns_as_before(self, session_maker):
        # #542: the hold is gap-gated — a 1-trading-day gap (an ordinary
        # single missed night, not a restore) must behave exactly as before.
        ref = "basis:B01:o_small_gap:open"
        async with session_maker() as session:
            session.add(
                ReconciliationRunModel(
                    run_at=(market_today() - datetime.timedelta(days=1)).isoformat() + "T22:50:00+00:00",
                    broker_snapshot={},
                    books_expected={},
                    result="CLEAN",
                    drift_details=None,
                )
            )
            session.add(_order("o_small_gap", "STAGED", ref))
            await session.commit()
        broker = FakeBroker()  # ref UNKNOWN at broker
        summary = await _run(session_maker, broker)
        assert ref in summary.intents_expired
        assert ref not in summary.restore_gap_held
        assert await _audits(session_maker, "INTENT_EXPIRED")
        assert not await _audits(session_maker, "RESTORE_GAP_UNKNOWN_HELD")
        async with session_maker() as session:
            order = await session.get(OrderModel, "o_small_gap")
        assert order.status == "CANCELLED"

    @pytest.mark.asyncio
    async def test_held_row_resolves_normally_once_a_run_lands_in_window(self, session_maker):
        # #542: terminalization resumes once a run occurs within the
        # 1-trading-day window — the held row isn't stuck forever, it just
        # waits for a run whose gap is small enough to trust an UNKNOWN
        # verdict again.
        ref = "basis:B01:o_gap_resolve:open"
        async with session_maker() as session:
            session.add(
                ReconciliationRunModel(
                    run_at="2026-08-10T22:50:00+00:00",
                    broker_snapshot={},
                    books_expected={},
                    result="CLEAN",
                    drift_details=None,
                )
            )
            session.add(_order("o_gap_resolve", "STAGED", ref))
            await session.commit()
        broker1 = FakeBroker()  # ref UNKNOWN — first run holds it
        summary1 = await _run(session_maker, broker1)
        assert ref in summary1.restore_gap_held
        async with session_maker() as session:
            order = await session.get(OrderModel, "o_gap_resolve")
        assert order.status == "STAGED"  # still held

        # The first run wrote a fresh ReconciliationRunModel row (today), so
        # the next run's gap collapses back under the 1-trading-day window —
        # the held row is now eligible for a normal verdict again.
        broker2 = FakeBroker()  # still UNKNOWN, no fills — genuinely dead
        summary2 = await _run(session_maker, broker2)
        assert ref not in summary2.restore_gap_held
        assert ref in summary2.intents_expired
        async with session_maker() as session:
            order = await session.get(OrderModel, "o_gap_resolve")
        assert order.status == "CANCELLED"

    @pytest.mark.asyncio
    async def test_day_expired_close_reports_day_expired_not_lost(self, session_maker, monkeypatch):
        # #959/#965: tonight's shape — a DAY close submitted 22:45Z the
        # previous day (after that day's 16:00 ET close, so IBKR queued it
        # for today's session), absent from open+completed orders on
        # run_date, position still open. This is the expected, routine case
        # that used to read as ORDER_LOST_AT_BROKER. The classification now
        # gates on the session's close having actually passed relative to
        # the run's own now (#965), not just calendar-date coincidence — so
        # _now() is pinned to a real post-close evening timestamp instead of
        # whatever wall-clock hour this test happens to run at.
        monkeypatch.setattr(executor_mod, "_now", lambda: f"{_FROZEN_TODAY.isoformat()}T22:50:00+00:00")
        prior = _nearest_trading_day_on_or_before(_FROZEN_TODAY - datetime.timedelta(days=1))
        ref = "basis:B01:o_day_exp:close"
        async with session_maker() as session:
            session.add(
                ReconciliationRunModel(
                    run_at=f"{_FROZEN_TODAY.isoformat()}T22:50:00+00:00",
                    broker_snapshot={},
                    books_expected={},
                    result="CLEAN",
                    drift_details=None,
                )
            )
            far_expiry = (_FROZEN_TODAY + datetime.timedelta(days=30)).isoformat()
            session.add(_expired_pos("pos_day_exp", far_expiry))
            order = _order("o_day_exp", "SUBMITTED", ref)
            order.action = "CLOSE"
            order.position_id = "pos_day_exp"
            order.submitted_at = _evening_submit(prior)
            order.encumbered_risk = 0.0
            session.add(order)
            await session.commit()
        broker = FakeBroker()  # ref UNKNOWN at broker — never registered
        summary = await _run(session_maker, broker)
        assert await _audits(session_maker, "ORDER_DAY_EXPIRED")
        assert not await _audits(session_maker, "ORDER_LOST_AT_BROKER")
        assert not await _audits(session_maker, "ORDER_EXPIRED_AT_BROKER")
        assert ref in [e.order_ref for e in summary.day_expired]
        async with session_maker() as session:
            order = await session.get(OrderModel, "o_day_exp")
            pos = await session.get(PositionModel, "pos_day_exp")
        assert order.status == "CANCELLED"
        assert pos.status == "OPEN"  # untouched — this is the "re-issue" case

    @pytest.mark.asyncio
    async def test_mid_session_absence_reads_lost_not_day_expired(self, session_maker, monkeypatch):
        # #965 (F1): the mirror of restore_drill's own new test — proves
        # both readers share the day_order_session_closed gate, not just
        # the drill. A DAY close submitted 09:50 ET THIS SAME morning is
        # absent when the run happens at 11:00 ET: the session obviously
        # hasn't closed yet, so this must stay ORDER_LOST_AT_BROKER, not be
        # quieted to ORDER_DAY_EXPIRED on same-calendar-day coincidence.
        # (In production _sync_order_states only ever runs at 18:45 ET —
        # this pins the gate itself, not a reachable production scenario.)
        monkeypatch.setattr(executor_mod, "_now", lambda: _evening_submit(_FROZEN_TODAY, hour=11, minute=0))
        ref = "basis:B01:o_midsession:close"
        async with session_maker() as session:
            session.add(
                ReconciliationRunModel(
                    run_at=f"{_FROZEN_TODAY.isoformat()}T13:00:00+00:00",
                    broker_snapshot={},
                    books_expected={},
                    result="CLEAN",
                    drift_details=None,
                )
            )
            far_expiry = (_FROZEN_TODAY + datetime.timedelta(days=30)).isoformat()
            session.add(_expired_pos("pos_midsession", far_expiry))
            order = _order("o_midsession", "SUBMITTED", ref)
            order.action = "CLOSE"
            order.position_id = "pos_midsession"
            order.submitted_at = _evening_submit(_FROZEN_TODAY, hour=9, minute=50)
            order.encumbered_risk = 0.0
            session.add(order)
            await session.commit()
        broker = FakeBroker()  # ref UNKNOWN at broker — never registered
        await _run(session_maker, broker)
        assert await _audits(session_maker, "ORDER_LOST_AT_BROKER")
        assert not await _audits(session_maker, "ORDER_DAY_EXPIRED")

    @pytest.mark.asyncio
    async def test_expired_position_wins_over_day_expired(self, session_maker):
        # #959: priority — a DAY order absent because its POSITION expired
        # (IB purges both together, #261) must stay ORDER_EXPIRED_AT_BROKER
        # even though it's ALSO past its own DAY session; that combination
        # is the routine every-evening-expiry case, not a new "day expired"
        # bucket.
        prior = _nearest_trading_day_on_or_before(_FROZEN_TODAY - datetime.timedelta(days=1))
        ref = "basis:B01:o_pos_exp:close"
        async with session_maker() as session:
            session.add(
                ReconciliationRunModel(
                    run_at=f"{_FROZEN_TODAY.isoformat()}T22:50:00+00:00",
                    broker_snapshot={},
                    books_expected={},
                    result="CLEAN",
                    drift_details=None,
                )
            )
            session.add(_expired_pos("pos_pos_exp", _FROZEN_TODAY.isoformat()))
            order = _order("o_pos_exp", "SUBMITTED", ref)
            order.action = "CLOSE"
            order.position_id = "pos_pos_exp"
            order.submitted_at = _evening_submit(prior)
            order.encumbered_risk = 0.0
            session.add(order)
            await session.commit()
        broker = FakeBroker()  # ref UNKNOWN at broker
        summary = await _run(session_maker, broker)
        assert await _audits(session_maker, "ORDER_EXPIRED_AT_BROKER")
        assert not await _audits(session_maker, "ORDER_DAY_EXPIRED")
        assert not await _audits(session_maker, "ORDER_LOST_AT_BROKER")
        assert ref not in [e.order_ref for e in summary.day_expired]

    @pytest.mark.asyncio
    async def test_vanished_gtc_profit_taker_still_reports_lost(self, session_maker):
        # #959: GTC belongs to profit-taker children only (":tp") — it has no
        # session to run out, so its absence stays exactly as unexplained as
        # before the DAY/session distinction existed.
        prior = _nearest_trading_day_on_or_before(_FROZEN_TODAY - datetime.timedelta(days=1))
        ref = "basis:B01:o_gtc_lost:open:tp"
        async with session_maker() as session:
            session.add(
                ReconciliationRunModel(
                    run_at=f"{_FROZEN_TODAY.isoformat()}T22:50:00+00:00",
                    broker_snapshot={},
                    books_expected={},
                    result="CLEAN",
                    drift_details=None,
                )
            )
            far_expiry = (_FROZEN_TODAY + datetime.timedelta(days=30)).isoformat()
            session.add(_expired_pos("pos_gtc_lost", far_expiry))
            order = _order("o_gtc_lost", "SUBMITTED", ref)
            order.action = "CLOSE"
            order.position_id = "pos_gtc_lost"
            order.submitted_at = _evening_submit(prior)
            order.encumbered_risk = 0.0
            session.add(order)
            await session.commit()
        broker = FakeBroker()  # ref UNKNOWN at broker
        summary = await _run(session_maker, broker)
        assert await _audits(session_maker, "ORDER_LOST_AT_BROKER")
        assert not await _audits(session_maker, "ORDER_DAY_EXPIRED")
        assert ref not in [e.order_ref for e in summary.day_expired]

    @pytest.mark.asyncio
    async def test_tp_child_of_unfilled_entry_is_expected_not_lost(self, session_maker, monkeypatch):
        # #1158: the broker cancels a bracket's GTC child together with its
        # DAY parent — a ":tp" whose entry never filled (no fills on either
        # leg, no position ever created) vanishing alongside it is expected,
        # not a lost order, even though the child itself is GTC and never
        # matches the DAY-session arm.
        monkeypatch.setattr(executor_mod, "_now", lambda: f"{_FROZEN_TODAY.isoformat()}T22:50:00+00:00")
        prior = _nearest_trading_day_on_or_before(_FROZEN_TODAY - datetime.timedelta(days=1))
        parent_ref = "basis:B01:o_tp_unfilled:open"
        child_ref = f"{parent_ref}:tp"
        async with session_maker() as session:
            session.add(
                ReconciliationRunModel(
                    run_at=f"{_FROZEN_TODAY.isoformat()}T22:50:00+00:00",
                    broker_snapshot={},
                    books_expected={},
                    result="CLEAN",
                    drift_details=None,
                )
            )
            parent = _order("o_tp_unfilled", "SUBMITTED", parent_ref)
            parent.submitted_at = _evening_submit(prior)
            session.add(parent)
            child = _order("o_tp_unfilled_tp", "SUBMITTED", child_ref)
            child.action = "CLOSE"
            child.limit_price = -0.60
            child.encumbered_risk = 0.0
            child.submitted_at = _evening_submit(prior)
            session.add(child)
            await session.commit()
        broker = FakeBroker()  # both refs UNKNOWN at broker — never registered
        summary = await _run(session_maker, broker)
        lost = await _audits(session_maker, "ORDER_LOST_AT_BROKER")
        assert child_ref not in [row.payload.get("order_ref") for row in lost]
        day_expired_audits = await _audits(session_maker, "ORDER_DAY_EXPIRED")
        child_audits = [row for row in day_expired_audits if row.payload.get("order_ref") == child_ref]
        assert len(child_audits) == 1
        assert child_audits[0].payload.get("reason") == "tp_child_of_unfilled_entry"
        # Not a re-issuable exit — there's no position to re-issue a close
        # for, so the child never joins the day_expired digest list.
        assert child_ref not in [e.order_ref for e in summary.day_expired]

    @pytest.mark.asyncio
    async def test_tp_child_of_filled_entry_still_reports_lost(self, session_maker, monkeypatch):
        # #1158 fail-closed arm: once the parent entry filled (position
        # created), its ":tp" child vanishing stays urgent even though the
        # PARENT row — not the child — carries that evidence, and even
        # though this run happens to sync the child before it syncs the
        # parent's own (already-terminal) row.
        monkeypatch.setattr(executor_mod, "_now", lambda: f"{_FROZEN_TODAY.isoformat()}T22:50:00+00:00")
        prior = _nearest_trading_day_on_or_before(_FROZEN_TODAY - datetime.timedelta(days=1))
        parent_ref = "basis:B01:o_tp_filled:open"
        child_ref = f"{parent_ref}:tp"
        async with session_maker() as session:
            session.add(
                ReconciliationRunModel(
                    run_at=f"{_FROZEN_TODAY.isoformat()}T22:50:00+00:00",
                    broker_snapshot={},
                    books_expected={},
                    result="CLEAN",
                    drift_details=None,
                )
            )
            far_expiry = (_FROZEN_TODAY + datetime.timedelta(days=30)).isoformat()
            session.add(_expired_pos("pos_tp_filled", far_expiry))
            # The parent's own row is already terminal (e.g. a prior run
            # already stamped it FILLED) — the child's classification must
            # come from this durable row, not from processing it again now.
            parent = _order("o_tp_filled", "FILLED", parent_ref)
            parent.position_id = "pos_tp_filled"
            parent.submitted_at = _evening_submit(prior)
            parent.completed_at = _evening_submit(prior)
            session.add(parent)
            child = _order("o_tp_filled_tp", "SUBMITTED", child_ref)
            child.action = "CLOSE"
            child.position_id = "pos_tp_filled"
            child.limit_price = -0.60
            child.encumbered_risk = 0.0
            child.submitted_at = _evening_submit(prior)
            session.add(child)
            await session.commit()
        broker = FakeBroker()  # child ref UNKNOWN at broker — never registered
        summary = await _run(session_maker, broker)
        lost = await _audits(session_maker, "ORDER_LOST_AT_BROKER")
        assert child_ref in [row.payload.get("order_ref") for row in lost]
        day_expired_audits = await _audits(session_maker, "ORDER_DAY_EXPIRED")
        assert child_ref not in [row.payload.get("order_ref") for row in day_expired_audits]
        assert child_ref not in [e.order_ref for e in summary.day_expired]


def _expired_pos(pos_id: str, expiry_iso: str, value: float = 0.10) -> PositionModel:
    return PositionModel(
        id=pos_id,
        underlying="XSP",
        strategy_type="BULL_PUT_SPREAD",
        execution_mode="PAPER",
        # Fresh mark by default (#415): settlement and closes both guard on
        # mark age now; tests exercising staleness override this to None.
        last_priced_at=datetime.datetime.now(datetime.UTC).isoformat(),
        legs=[
            {
                "option_type": "PUT",
                "direction": "SHORT",
                "strike": 610.0,
                "expiration": expiry_iso,
                "delta": -0.3,
                "theta": 0.02,
                "vega": 0.1,
                "gamma": 0.01,
            }
        ],
        entry_date="2026-07-01",
        expiration_date=expiry_iso,
        entry_premium=1.20,
        premium_direction="CREDIT",
        current_value_per_share=value,
        contracts=1,
        max_profit=1.20,
        max_loss=3.80,
        notes="",
        rolls=0,
        status="OPEN",
        journal={
            "core_thesis_rationale": "t",
            "structural_invalidation": "t",
            "expected_underlying_move_pct": 1.0,
            "pre_trade_emotional_state": "Calm",
            "pre_trade_confidence_rating": 3,
        },
        book_id="B01",
    )


def _expired_calendar_pos(pos_id: str, front_expiry_iso: str, back_expiry_iso: str) -> PositionModel:
    """A B21-style calendar spread (#691): same strike/option_type, front
    leg SHORT expiring today, back leg LONG expiring later — pos.expiration_date
    is documented as the FRONT leg's date only."""
    return PositionModel(
        id=pos_id,
        underlying="XSP",
        strategy_type="CALENDAR_SPREAD",
        execution_mode="PAPER",
        last_priced_at=datetime.datetime.now(datetime.UTC).isoformat(),
        legs=[
            {
                "option_type": "CALL",
                "direction": "SHORT",
                "strike": 610.0,
                "expiration": front_expiry_iso,
                "delta": -0.5,
                "theta": 0.02,
                "vega": 0.1,
                "gamma": 0.01,
            },
            {
                "option_type": "CALL",
                "direction": "LONG",
                "strike": 610.0,
                "expiration": back_expiry_iso,
                "delta": 0.5,
                "theta": 0.02,
                "vega": 0.1,
                "gamma": 0.01,
            },
        ],
        entry_date="2026-07-01",
        expiration_date=front_expiry_iso,
        entry_premium=-1.20,
        premium_direction="DEBIT",
        current_value_per_share=1.30,
        contracts=1,
        max_profit=5.0,
        max_loss=1.20,
        notes="",
        rolls=0,
        status="OPEN",
        journal={
            "core_thesis_rationale": "t",
            "structural_invalidation": "t",
            "expected_underlying_move_pct": 1.0,
            "pre_trade_emotional_state": "Calm",
            "pre_trade_confidence_rating": 3,
        },
        book_id="B01",
    )


class TestExpirySettlement:
    @pytest.mark.asyncio
    async def test_calendar_spread_with_a_live_back_leg_is_blocked_not_settled_at_zero(self, session_maker):
        # #691: pos.expiration_date is the FRONT leg's date only — a
        # calendar reaching _settle_expired on its front expiration still
        # has a real, live back-leg contract at the broker.
        # _intrinsic_settlement_value used to price BOTH same-strike legs
        # off the front leg's underlying close, collapsing long/short
        # intrinsic to exactly $0 regardless of the true value and silently
        # discarding the back leg's real remaining worth. It must instead
        # refuse automated settlement and leave the position OPEN for the
        # resolution panel.
        front = (market_today() - datetime.timedelta(days=1)).isoformat()
        back = (market_today() + datetime.timedelta(days=27)).isoformat()
        async with session_maker() as session:
            session.add(_expired_calendar_pos("pos_cal", front, back))
            # Even with a close on record for the front date, the leg
            # mismatch must block BEFORE any intrinsic lookup is attempted.
            session.add(IndexHistoryModel(date=front, symbol="SPY", close=620.0))
            await session.commit()
        broker = FakeBroker()
        summary = await _run(session_maker, broker)
        async with session_maker() as session:
            pos = await session.get(PositionModel, "pos_cal")
            book = await session.get(BookModel, "B01")
            pms = (
                (await session.execute(select(ClosurePostMortemModel).filter_by(position_id="pos_cal"))).scalars().all()
            )
        assert pos.status == "OPEN"  # not settled — the back leg is still live
        assert pos.current_value_per_share == 1.30  # untouched
        assert book.cash_balance == 10000.0  # no cash moved
        assert pms == []  # no post-mortem for a position that never closed
        assert not await _audits(session_maker, "POSITION_EXPIRED")
        events = await _audits(session_maker, "EXPIRY_SETTLEMENT_BLOCKED_MULTI_EXPIRATION")
        assert len(events) == 1
        assert events[0].payload["position_expiration"] == front
        assert events[0].payload["leg_expirations"] == sorted([front, back])
        assert any("different expiration" in n for n in summary.notes)
        # #761: _settle_expired's block must not be undermined by Layer A
        # staging a close on the same position later in the SAME run — the
        # front leg's already-past pos.expiration_date always reads as an
        # unconditional P1_TIME_EXIT trigger unless Layer A also knows about
        # the mismatch. No CLOSE order for this position, at all.
        async with session_maker() as session:
            close_orders = (
                (await session.execute(select(OrderModel).filter_by(position_id="pos_cal", action="CLOSE")))
                .scalars()
                .all()
            )
        assert close_orders == []
        skip_events = await _audits(session_maker, "CLOSE_SKIPPED_MISMATCHED_EXPIRATION")
        assert len(skip_events) == 1
        assert skip_events[0].payload["position_id"] == "pos_cal"
        # _mismatched_leg_expirations returns only the differing dates —
        # the front leg equals pos.expiration_date, so only the back leg's
        # date is reported here (mirrors the predicate's own contract, not
        # _settle_expired's separate "every leg" audit payload).
        assert skip_events[0].payload["leg_expirations"] == [back]

    @pytest.mark.asyncio
    async def test_layer_a_skips_a_mismatched_expiration_position_even_off_a_non_dte_p1(self, session_maker):
        # #761's fix is a blanket skip, not a DTE-specific patch: a
        # mismatched-expiration position that reaches P1 through some OTHER
        # trigger (here: loss limit, computed by run_lifecycle_scan itself,
        # nothing to do with the DTE false-positive) must ALSO be skipped —
        # the leg picture is unreliable for ANY automated close while the
        # mismatch stands, same "ask a human" answer _settle_expired gives.
        front = (market_today() + datetime.timedelta(days=30)).isoformat()  # not yet expired
        back = (market_today() + datetime.timedelta(days=60)).isoformat()
        async with session_maker() as session:
            pos = _expired_calendar_pos("pos_cal2", front, back)
            # Loss-limit P1: current value blown well past the stop.
            pos.current_value_per_share = 999.0
            session.add(pos)
            await session.commit()
        broker = FakeBroker()
        await _run(session_maker, broker)
        async with session_maker() as session:
            pos = await session.get(PositionModel, "pos_cal2")
            close_orders = (
                (await session.execute(select(OrderModel).filter_by(position_id="pos_cal2", action="CLOSE")))
                .scalars()
                .all()
            )
        assert pos.status == "OPEN"  # untouched — not settled (front leg hasn't expired) and not closed
        assert close_orders == []
        skip_events = await _audits(session_maker, "CLOSE_SKIPPED_MISMATCHED_EXPIRATION")
        assert len(skip_events) == 1
        assert skip_events[0].payload["position_id"] == "pos_cal2"

    @pytest.mark.asyncio
    async def test_expired_position_settles_at_last_mark(self, session_maker):
        # C4 (#261): expiry is a settlement event, not a drift. IB purged the
        # legs and the resting TP overnight; the run cash-settles at the last
        # mark, writes the EXPIRY post-mortem, and stays CLEAN.
        expiry = (market_today() - datetime.timedelta(days=1)).isoformat()
        async with session_maker() as session:
            session.add(_expired_pos("pos_exp", expiry))
            tp = _order("o_exp_tp", "SUBMITTED", "basis:B01:o_exp:open:tp")
            tp.action = "CLOSE"
            tp.position_id = "pos_exp"
            tp.limit_price = -0.60
            tp.encumbered_risk = 0.0
            session.add(tp)
            await session.commit()
        broker = FakeBroker()  # nothing at the broker: legs and TP purged
        summary = await _run(session_maker, broker)
        async with session_maker() as session:
            pos = await session.get(PositionModel, "pos_exp")
            tp_row = await session.get(OrderModel, "o_exp_tp")
            book = await session.get(BookModel, "B01")
            pm = (
                (await session.execute(select(ClosurePostMortemModel).filter_by(position_id="pos_exp"))).scalars().one()
            )
        assert pos.status == "EXPIRED"
        assert book.cash_balance == 10000.0 - 10.0  # buy back the 0.10 mark
        assert pm.exit_trigger == "EXPIRY"
        assert pm.outcome == "WIN"
        assert pm.realized_pnl == 110.0  # 1.20 collected, 0.10 paid
        assert tp_row.status == "CANCELLED"
        assert summary.reconciliation == "CLEAN"
        # The vanished TP is expected at expiry — never an urgent LOST alert.
        assert not await _audits(session_maker, "ORDER_LOST_AT_BROKER")
        assert await _audits(session_maker, "ORDER_EXPIRED_AT_BROKER")
        assert await _audits(session_maker, "POSITION_EXPIRED")
        assert any("cash-settled at expiry" in n for n in summary.notes)

    @pytest.mark.asyncio
    async def test_worthless_expiry_settles_at_zero_not_the_residual_mark(self, session_maker):
        # #667: a short 610 put with the underlying closing at 620 on expiry
        # day is OTM — worthless, intrinsic 0 — even though its last evening
        # mark (0.10, the fixture default) still carried residual time
        # value. Settling at the mark instead of 0 would book a small
        # systematic loss on every worthless expiry.
        expiry = (market_today() - datetime.timedelta(days=1)).isoformat()
        async with session_maker() as session:
            session.add(_expired_pos("pos_worthless", expiry))
            session.add(IndexHistoryModel(date=expiry, symbol="SPY", close=620.0))  # XSP proxies SPY (#139/#190)
            await session.commit()
        broker = FakeBroker()
        await _run(session_maker, broker)
        async with session_maker() as session:
            pos = await session.get(PositionModel, "pos_worthless")
            book = await session.get(BookModel, "B01")
            pm = (
                (await session.execute(select(ClosurePostMortemModel).filter_by(position_id="pos_worthless")))
                .scalars()
                .one()
            )
        assert pos.status == "EXPIRED"
        assert pos.current_value_per_share == 0.0
        assert book.cash_balance == 10000.0  # settling at 0 moves no cash, unlike the residual 0.10 mark would
        assert pm.realized_pnl == 120.0  # the full 1.20 credit realized, nothing paid back
        assert not await _audits(session_maker, "EXPIRY_SETTLED_AT_MARK_FALLBACK")
        settled_event = (await _audits(session_maker, "POSITION_EXPIRED"))[0]
        assert settled_event.payload["settled_at"] == "intrinsic"

    @pytest.mark.asyncio
    async def test_itm_expiry_settles_at_computed_intrinsic(self, session_maker):
        # Underlying closes at 600 against the short 610 put -> ITM by 10.
        expiry = (market_today() - datetime.timedelta(days=1)).isoformat()
        async with session_maker() as session:
            session.add(_expired_pos("pos_itm", expiry))
            session.add(IndexHistoryModel(date=expiry, symbol="SPY", close=600.0))
            await session.commit()
        broker = FakeBroker()
        await _run(session_maker, broker)
        async with session_maker() as session:
            pos = await session.get(PositionModel, "pos_itm")
            book = await session.get(BookModel, "B01")
            pm = (
                (await session.execute(select(ClosurePostMortemModel).filter_by(position_id="pos_itm"))).scalars().one()
            )
        assert pos.current_value_per_share == 10.0  # intrinsic, not the 0.10 fixture mark
        assert book.cash_balance == 10000.0 - 1000.0  # buy back the 10.0 intrinsic value
        assert pm.outcome == "LOSS"
        assert pm.realized_pnl == -880.0  # (1.20 collected - 10.0 paid) * 100

    @pytest.mark.asyncio
    async def test_expiry_falls_back_to_mark_when_the_underlying_close_is_unavailable(self, session_maker):
        # AAPL is outside the ten index_history-tracked symbols — no proxy,
        # no row for this date. Falls back to the last mark, audited.
        expiry = (market_today() - datetime.timedelta(days=1)).isoformat()
        async with session_maker() as session:
            pos = _expired_pos("pos_noidx", expiry)
            pos.underlying = "AAPL"
            session.add(pos)
            await session.commit()
        broker = FakeBroker()
        summary = await _run(session_maker, broker)
        async with session_maker() as session:
            pos2 = await session.get(PositionModel, "pos_noidx")
            book = await session.get(BookModel, "B01")
        assert pos2.status == "EXPIRED"
        assert pos2.current_value_per_share == 0.10  # the fixture's last mark, unchanged fallback behavior
        assert book.cash_balance == 10000.0 - 10.0
        assert await _audits(session_maker, "EXPIRY_SETTLED_AT_MARK_FALLBACK")
        settled_event = (await _audits(session_maker, "POSITION_EXPIRED"))[0]
        assert settled_event.payload["settled_at"] == "mark_fallback"
        assert any("1 at last-mark fallback" in n for n in summary.notes)

    @pytest.mark.asyncio
    async def test_same_night_expiry_settles_at_intrinsic_using_the_just_persisted_close(self, session_maker):
        # #692/#683: the ROUTINE case is a position expiring TODAY — the
        # executor runs the evening of expiration day. Nothing pre-seeds
        # IndexHistoryModel here (unlike the worthless/ITM tests above,
        # which use expiration_date = yesterday and pre-seed directly,
        # sidestepping the real call-order dependency entirely). Instead
        # this drives persist_index_history's OWN fetch through the real
        # pipeline — proving _settle_expired sees today's close that the
        # SAME run just wrote, not a stale/missing row.
        # _FROZEN_TODAY directly, not market_today() — this needs the EXACT
        # date the pinned clock returns (not merely same-or-before like the
        # yesterday-relative fixtures elsewhere in this class), and reading
        # the constant the sweep pins everything to says that dependency
        # plainly instead of routing it through a patched call.
        today_iso = _FROZEN_TODAY.isoformat()
        async with session_maker() as session:
            session.add(_expired_pos("pos_sameday", today_iso))  # short 610 put
            await session.commit()

        def _index_closes(symbol, days):
            return [(today_iso, 620.0)] if symbol == "SPY" else None

        broker = FakeBroker()
        await _run(session_maker, broker, index_closes=_index_closes)
        async with session_maker() as session:
            pos = await session.get(PositionModel, "pos_sameday")
            book = await session.get(BookModel, "B01")
        assert pos.status == "EXPIRED"
        assert pos.current_value_per_share == 0.0  # intrinsic (OTM put), not the 0.10 fixture mark
        assert book.cash_balance == 10000.0  # settling at 0 moves no cash
        assert not await _audits(session_maker, "EXPIRY_SETTLED_AT_MARK_FALLBACK")
        settled_event = (await _audits(session_maker, "POSITION_EXPIRED"))[0]
        assert settled_event.payload["settled_at"] == "intrinsic"
        async with session_maker() as session:
            row = await session.get(IndexHistoryModel, (today_iso, "SPY"))
        assert row is not None and row.close == 620.0  # persist_index_history really ran first

    @pytest.mark.asyncio
    async def test_expiry_settlement_blocked_while_a_partial_is_latched(self, session_maker):
        # Audit II (#348): a PARTIAL order means the true filled size is
        # unknown — settling full size fabricates cash, and cancelling the
        # latch erases the flag the human resolves by (#283).
        expiry = (market_today() - datetime.timedelta(days=1)).isoformat()
        async with session_maker() as session:
            pos = _expired_pos("pos_pexp", expiry)
            session.add(pos)
            part = _order("o_pexp", "PARTIAL", "basis:B01:o_pexp:close")
            part.action = "CLOSE"
            part.position_id = "pos_pexp"
            part.limit_price = -0.10
            part.encumbered_risk = 0.0
            session.add(part)
            await session.commit()
        broker = FakeBroker()
        summary = await _run(session_maker, broker)
        async with session_maker() as session:
            pos2 = await session.get(PositionModel, "pos_pexp")
            part2 = await session.get(OrderModel, "o_pexp")
            book = await session.get(BookModel, "B01")
            pms = (
                (await session.execute(select(ClosurePostMortemModel).filter_by(position_id="pos_pexp")))
                .scalars()
                .all()
            )
        assert pos2.status == "OPEN"  # NOT settled
        assert part2.status == "PARTIAL"  # latch intact
        assert book.cash_balance == 10000.0  # no fabricated cash
        assert pms == []
        assert await _audits(session_maker, "EXPIRY_SETTLEMENT_BLOCKED_PARTIAL")
        assert any("EXPIRY SETTLEMENT BLOCKED" in n for n in summary.notes)

    @pytest.mark.asyncio
    async def test_expiry_settlement_blocked_after_a_resolved_partial(self, session_maker):
        # Audit II R3 (#469): a PARTIAL row terminalized via the resolution
        # panel no longer trips the PARTIAL-row guard — but the true filled
        # size is STILL unknown, and this is exactly the night the
        # PARTIAL_DRIFT halt goes reconciliation-neutral. The audit trail of
        # the resolution must keep blocking full-size settlement.
        expiry = (market_today() - datetime.timedelta(days=1)).isoformat()
        async with session_maker() as session:
            pos = _expired_pos("pos_rpexp", expiry)
            session.add(pos)
            part = _order("o_rpexp", "CANCELLED", "basis:B01:o_rpexp:close")
            part.action = "CLOSE"
            part.position_id = "pos_rpexp"
            part.limit_price = -0.10
            part.encumbered_risk = 0.0
            session.add(part)
            session.add(
                AuditEventModel(
                    run_at="t0",
                    book_id="B01",
                    event_type="RESOLUTION_PARTIAL_TERMINALIZED",
                    actor="resolution",
                    payload={"order_ref": "basis:B01:o_rpexp:close", "released_encumbrance": 0.0, "reason": "r"},
                )
            )
            await session.commit()
        broker = FakeBroker()
        summary = await _run(session_maker, broker)
        async with session_maker() as session:
            pos2 = await session.get(PositionModel, "pos_rpexp")
            book = await session.get(BookModel, "B01")
        assert pos2.status == "OPEN"  # NOT settled — external close is the only path
        assert book.cash_balance == 10000.0  # no fabricated cash
        assert await _audits(session_maker, "EXPIRY_SETTLEMENT_BLOCKED_PARTIAL_HISTORY")
        assert any("resolved-PARTIAL history" in n for n in summary.notes)

    @pytest.mark.asyncio
    async def test_expiry_settlement_blocked_on_a_stale_mark(self, session_maker):
        # Audit II R2 (#415): after a missed night the "last mark" can be
        # days old — booking it fabricates cash off a price the market left
        # long ago. Block; the human settles via the resolution panel.
        #
        # #974: the mark's age is measured in TRADING days back from the RUN
        # DATE (`_market_days_between(last_priced_at, summary.run_date) <= 1`,
        # executor.py) — never in calendar days, and never against the
        # expiration date. Derive the fixture from the same calendar, and
        # assert the production function agrees, so this stays stale on every
        # date rather than only the ones where sessions and calendar days
        # happen to line up.
        expiry = (market_today() - datetime.timedelta(days=1)).isoformat()
        stale_mark = _evening_submit(_trading_days_back(market_today(), 2))
        assert _market_days_between(stale_mark, market_today().isoformat()) == 2
        async with session_maker() as session:
            pos = _expired_pos("pos_stale_exp", expiry)
            pos.last_priced_at = stale_mark
            session.add(pos)
            await session.commit()
        broker = FakeBroker()
        summary = await _run(session_maker, broker)
        async with session_maker() as session:
            pos2 = await session.get(PositionModel, "pos_stale_exp")
            book = await session.get(BookModel, "B01")
        assert pos2.status == "OPEN"  # NOT settled
        assert book.cash_balance == 10000.0  # no fabricated cash
        assert await _audits(session_maker, "EXPIRY_SETTLEMENT_BLOCKED_STALE_MARK")
        assert any("mark is stale" in n for n in summary.notes)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("wall_clock", _STALENESS_CLOCK_DAYS)
    async def test_two_session_old_mark_blocks_on_every_wall_clock_day(self, session_maker, monkeypatch, wall_clock):
        # #974: the wall clock and the run date are DIFFERENT clocks — over a
        # long weekend the run date rolls back to Friday while `now` keeps
        # counting calendar days, and a calendar-day fixture silently stops
        # being stale. Pin both arms of the guard against a frozen wall clock
        # on the Sunday, the Labor Day Monday and a mid-week day (whose own
        # two-session lookback spans that same holiday), so the block is a
        # property of the mark's age, not of the day CI happens to run.
        from backend.executor import ExecutorRunSummary, _settle_expired

        run_day = _nearest_trading_day_on_or_before(wall_clock)
        mark = _evening_submit(_trading_days_back(run_day, 2))
        assert _market_days_between(mark, run_day.isoformat()) == 2
        _freeze_executor_clock(monkeypatch, wall_clock)

        async with session_maker() as session:
            pos = _expired_pos("pos_stale_frozen", run_day.isoformat())
            pos.last_priced_at = mark
            session.add(pos)
            await session.commit()

        summary = ExecutorRunSummary(run_started_at=_evening_submit(wall_clock, hour=22), run_date=run_day.isoformat())
        async with session_maker() as session:
            await _settle_expired(session, summary)

        async with session_maker() as session:
            pos2 = await session.get(PositionModel, "pos_stale_frozen")
            book = await session.get(BookModel, "B01")
        assert pos2.status == "OPEN"  # NOT settled
        assert book.cash_balance == 10000.0  # no fabricated cash
        assert await _audits(session_maker, "EXPIRY_SETTLEMENT_BLOCKED_STALE_MARK")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("wall_clock", _STALENESS_CLOCK_DAYS)
    async def test_one_session_old_mark_settles_on_every_wall_clock_day(self, session_maker, monkeypatch, wall_clock):
        # The discriminating control for the arm above: identical fixture,
        # one session younger. `<=1 trading day before the RUN DATE` is the
        # whole rule, so this must SETTLE — otherwise the block above proves
        # only that the guard is on, not that it measures what it claims.
        # Asserting the mark-fallback audit matters (executor.py): a position
        # whose intrinsic IS computable settles without ever consulting the
        # staleness guard, which would make this control vacuous.
        from backend.executor import ExecutorRunSummary, _settle_expired

        run_day = _nearest_trading_day_on_or_before(wall_clock)
        mark = _evening_submit(_trading_days_back(run_day, 1))
        assert _market_days_between(mark, run_day.isoformat()) == 1
        _freeze_executor_clock(monkeypatch, wall_clock)

        async with session_maker() as session:
            pos = _expired_pos("pos_fresh_frozen", run_day.isoformat())
            pos.last_priced_at = mark
            session.add(pos)
            await session.commit()

        summary = ExecutorRunSummary(run_started_at=_evening_submit(wall_clock, hour=22), run_date=run_day.isoformat())
        async with session_maker() as session:
            await _settle_expired(session, summary)

        async with session_maker() as session:
            pos2 = await session.get(PositionModel, "pos_fresh_frozen")
            book = await session.get(BookModel, "B01")
        assert pos2.status == "EXPIRED"  # settled, not false-blocked
        assert book.cash_balance != 10000.0  # cash actually moved
        assert await _audits(session_maker, "EXPIRY_SETTLED_AT_MARK_FALLBACK")  # via the guarded path
        assert not await _audits(session_maker, "EXPIRY_SETTLEMENT_BLOCKED_STALE_MARK")

    @pytest.mark.asyncio
    async def test_expiry_settlement_blocked_on_a_naive_mark_timestamp_not_crashed(self, session_maker):
        # #545 L4: a naive (tz-less) last_priced_at makes the aware-minus-
        # naive subtraction raise TypeError, not ValueError — uncaught, that
        # crashed the whole run over one bad row (fail-loud, but a whole
        # night lost). It must read as stale instead, exactly like an
        # unparseable timestamp.
        expiry = (market_today() - datetime.timedelta(days=1)).isoformat()
        async with session_maker() as session:
            pos = _expired_pos("pos_naive_mark", expiry)
            pos.last_priced_at = "2026-08-14T12:00:00"  # no tzinfo
            session.add(pos)
            await session.commit()
        broker = FakeBroker()
        await _run(session_maker, broker)
        async with session_maker() as session:
            pos2 = await session.get(PositionModel, "pos_naive_mark")
            book = await session.get(BookModel, "B01")
        assert pos2.status == "OPEN"  # NOT settled, run did not crash
        assert book.cash_balance == 10000.0

    @pytest.mark.asyncio
    async def test_thanksgiving_friday_mark_settles_not_stale(self, session_maker, monkeypatch):
        # #535: Thanksgiving Thu 2026-11-26 is a holiday (heartbeat-only, no
        # pricing run). A position expiring Fri 2026-11-27 settles off
        # Wednesday evening's mark — the last TRADING evening, legitimately
        # 2 calendar days but only 1 TRADING day old. The wall-clock 30h
        # guard used to false-block this every time; the session-aware guard
        # must not.
        #
        # #976: the guard's two arms read DIFFERENT clocks — the session
        # count runs off summary.run_date (hardcoded here), but the absolute
        # STALE_MARK_ABS_CEILING_HOURS backstop runs off the WALL clock. With
        # the wall clock unfrozen this fixture's 2026-11-25 mark ages past
        # that ceiling on 2026-11-30 and the case flips permanently red — a
        # dated time bomb, not a flake. Freeze "now" to the Friday evening
        # this case actually models, so the ceiling is judged at the instant
        # the run_started_at already claims.
        from backend.executor import ExecutorRunSummary, _settle_expired

        _freeze_executor_clock(monkeypatch, datetime.date(2026, 11, 27), hour=17, minute=45)

        async with session_maker() as session:
            pos = _expired_pos("pos_thanksgiving", "2026-11-27")
            pos.last_priced_at = "2026-11-25T22:45:00+00:00"  # Wednesday evening
            session.add(pos)
            await session.commit()

        summary = ExecutorRunSummary(run_started_at="2026-11-27T22:45:00+00:00", run_date="2026-11-27")
        async with session_maker() as session:
            await _settle_expired(session, summary)

        async with session_maker() as session:
            pos2 = await session.get(PositionModel, "pos_thanksgiving")
            book = await session.get(BookModel, "B01")
        assert pos2.status == "EXPIRED"  # settled, not false-blocked
        assert book.cash_balance != 10000.0  # cash actually moved
        assert not await _audits(session_maker, "EXPIRY_SETTLEMENT_BLOCKED_STALE_MARK")

    @pytest.mark.asyncio
    async def test_two_trading_days_old_mark_still_blocks(self, session_maker, monkeypatch):
        # #535: session-awareness fixes the false positive around holidays —
        # it must not defang the real guard. A mark 2 trading days old (a
        # genuinely missed pricing night) still blocks settlement.
        #
        # #976: same freeze as the sibling above, for the opposite reason.
        # Unfrozen, this arm never goes red — it goes VACUOUS: once real
        # "now" passes the absolute ceiling the block comes from the wall
        # clock, and the test stops proving the session count is what
        # blocked. Frozen to the Friday evening, the mark is 73h old against
        # a 120h ceiling, so within_ceiling is True and only the 2-session
        # count can block.
        from backend.executor import ExecutorRunSummary, _settle_expired

        _freeze_executor_clock(monkeypatch, datetime.date(2026, 11, 27), hour=17, minute=45)

        async with session_maker() as session:
            pos = _expired_pos("pos_genuinely_stale", "2026-11-27")
            # Tuesday evening: Wed and Fri are both trading days (Thu is the
            # Thanksgiving holiday) — 2 trading days back from Friday.
            pos.last_priced_at = "2026-11-24T21:45:00+00:00"
            session.add(pos)
            await session.commit()

        summary = ExecutorRunSummary(run_started_at="2026-11-27T22:45:00+00:00", run_date="2026-11-27")
        async with session_maker() as session:
            await _settle_expired(session, summary)

        async with session_maker() as session:
            pos2 = await session.get(PositionModel, "pos_genuinely_stale")
            book = await session.get(BookModel, "B01")
        assert pos2.status == "OPEN"  # NOT settled
        assert book.cash_balance == 10000.0  # no fabricated cash
        assert await _audits(session_maker, "EXPIRY_SETTLEMENT_BLOCKED_STALE_MARK")

    @pytest.mark.asyncio
    async def test_unpurged_expired_legs_do_not_drift(self, session_maker):
        # IB's purge timing is its own: legs still visible the evening AFTER
        # expiry must not read as an orphan (#261).
        expiry = market_today() - datetime.timedelta(days=1)
        async with session_maker() as session:
            session.add(_expired_pos("pos_exp2", expiry.isoformat()))
            await session.commit()
        broker = FakeBroker()
        occ = f"XSP{expiry:%y%m%d}P00610000"
        broker.position_rows = [
            LegPosition(con_id=1, symbol="XSP", sec_type="OPT", position=-1.0, avg_cost=0, occ_symbol=occ),
        ]
        summary = await _run(session_maker, broker)
        assert summary.reconciliation == "CLEAN"
        async with session_maker() as session:
            pos = await session.get(PositionModel, "pos_exp2")
        assert pos.status == "EXPIRED"

    @pytest.mark.asyncio
    async def test_settlement_skips_a_position_closed_concurrently(self, session_maker, monkeypatch):
        # #463 (Audit II R3 F3): `rows` below is a run-start OPEN snapshot —
        # a position an operator external-closes (a different session, e.g.
        # the console) in the gap before this loop reaches it must not also
        # settle here. Simulate that gap deterministically: intercept the
        # first query this call makes (the OPEN snapshot itself) and, from
        # inside it, close the position via a second session before this
        # function ever looks at it. The conditional UPDATE, not the
        # in-memory pos.status, must be what stops the double-book.
        from backend.executor import ExecutorRunSummary, _settle_expired

        expiry = (market_today() - datetime.timedelta(days=1)).isoformat()
        async with session_maker() as session:
            session.add(_expired_pos("pos_exp_race", expiry))
            await session.commit()

        original_execute = AsyncSession.execute
        triggered = False

        async def racing_execute(self_session, statement, *a, **kw):
            nonlocal triggered
            result = await original_execute(self_session, statement, *a, **kw)
            if not triggered:
                triggered = True
                monkeypatch.setattr(AsyncSession, "execute", original_execute)
                async with session_maker() as other:
                    other_pos = await other.get(PositionModel, "pos_exp_race")
                    other_pos.status = "CLOSED"
                    await other.commit()
            return result

        monkeypatch.setattr(AsyncSession, "execute", racing_execute)
        summary = ExecutorRunSummary(run_started_at="2026-08-20T00:00:00+00:00", run_date=market_today().isoformat())
        async with session_maker() as session:
            await _settle_expired(session, summary)

        async with session_maker() as session:
            pos = await session.get(PositionModel, "pos_exp_race")
            book = await session.get(BookModel, "B01")
            pms = (
                (await session.execute(select(ClosurePostMortemModel).filter_by(position_id="pos_exp_race")))
                .scalars()
                .all()
            )
        assert pos.status == "CLOSED"  # left exactly as the concurrent closer set it
        assert book.cash_balance == 10000.0  # no expiry cash stacked on top
        assert pms == []  # no duplicate expectancy row
        assert any("EXPIRY SETTLEMENT SKIPPED" in n for n in summary.notes)
        assert await _audits(session_maker, "EXPIRY_SETTLEMENT_SKIPPED_CONCURRENT_CLOSE")


class TestLayerACloses:
    @pytest.mark.asyncio
    async def test_regime_flip_closes_flagged_book_only(self, session_maker: async_sessionmaker[AsyncSession]) -> None:
        # B28 (#254): entered under HIGH_VOL_NEUTRAL, tonight reads CALM_BULL
        # → close. The same situation on a non-flagged book (B01) rides.
        # Follow the rig's market clock so the independent 21-DTE exit never
        # turns the non-flagged book into a close candidate as time passes.
        expiration = market_today() + datetime.timedelta(days=45)

        def _pos(pos_id: str, book_id: str) -> PositionModel:
            return PositionModel(
                id=pos_id,
                underlying="XSP",
                strategy_type="BULL_PUT_SPREAD",
                execution_mode="PAPER",
                legs=[
                    {
                        "option_type": "PUT",
                        "direction": "SHORT",
                        "strike": 610.0,
                        "expiration": expiration.isoformat(),
                        "delta": -0.3,
                        "theta": 0.02,
                        "vega": 0.1,
                        "gamma": 0.01,
                    }
                ],
                entry_date="2026-08-01",
                expiration_date=expiration.isoformat(),
                entry_premium=2.0,
                premium_direction="CREDIT",
                current_value_per_share=1.9,  # 5% profit — no lifecycle P1
                contracts=1,
                max_profit=2.0,
                max_loss=3.0,
                notes="",
                rolls=0,
                status="OPEN",
                journal={
                    "core_thesis_rationale": "t",
                    "structural_invalidation": "t",
                    "expected_underlying_move_pct": 1.0,
                    "pre_trade_emotional_state": "Calm",
                    "pre_trade_confidence_rating": 3,
                    "entry_regime": "HIGH_VOL_NEUTRAL",
                },
                last_priced_at=datetime.datetime.now(datetime.UTC).isoformat(),  # fresh mark (#280)
                book_id=book_id,
            )

        async with session_maker() as session:
            session.add(_pos("pos_flip", "B28"))
            session.add(_pos("pos_ride", "B01"))
            await session.commit()
        broker = FakeBroker()
        broker.position_rows = [
            LegPosition(
                con_id=1,
                symbol="XSP",
                sec_type="OPT",
                position=-2.0,
                avg_cost=0,
                occ_symbol=f"XSP{expiration:%y%m%d}P00610000",
            ),
        ]
        summary = await _run(session_maker, broker)
        flip_closes = [ref for ref in summary.closes_placed if ":close" in ref and "B28" in ref]
        ride_closes = [ref for ref in summary.closes_placed if "B01" in ref]
        assert len(flip_closes) == 1
        assert ride_closes == []
        async with session_maker() as session:
            close_order = (
                (await session.execute(select(OrderModel).filter_by(position_id="pos_flip", action="CLOSE")))
                .scalars()
                .one()
            )
        assert close_order.status == "SUBMITTED"

    @pytest.mark.asyncio
    async def test_roll_arm_stages_close_and_roll_entry_for_losers(self, session_maker):
        # B31 (#318): a LOSING position leaving on the time exit gets a
        # roll-out entry staged alongside its close — same strikes, next
        # cycle, lineage in the order meta.
        expiry = market_today() + datetime.timedelta(days=12)
        pos = _roll_pos("pos_roll", expiry, current_value=2.6)  # entry 2.0 credit → losing
        async with session_maker() as session:
            session.add(pos)
            await session.commit()
        broker = FakeBroker()
        broker.position_rows = [_roll_leg_at_broker(expiry)]
        summary = await _run(session_maker, broker)
        assert any("B31" in ref and ref.endswith(":close") for ref in summary.closes_placed)
        assert any(r.startswith("basis:B31:") and r.endswith(":open") for _, r, _ in broker.placed)
        async with session_maker() as session:
            b31_entries = (
                (await session.execute(select(OrderModel).filter_by(book_id="B31", action="OPEN"))).scalars().all()
            )
        # Layer C may also stage B31's ordinary nightly entry — the roll is
        # the one carrying lineage.
        (roll_entry,) = [o for o in b31_entries if o.combo_legs.get("rolled_from")]
        meta = roll_entry.combo_legs
        assert meta["rolled_from"] == "pos_roll"
        assert meta["rolls"] == 1
        assert meta["expiration_date"] > expiry.isoformat()  # next cycle, not the dying one
        assert {(leg["option_type"], leg["direction"], leg["strike"]) for leg in meta["legs"]} == {
            ("PUT", "SHORT", 610.0)
        }
        assert (await _audits(session_maker, "ROLL_STAGED"))[0].payload["roll_number"] == 1
        # The roll entry gets its own GTC profit-taker child like any entry.
        async with session_maker() as session:
            tp = (
                (await session.execute(select(OrderModel).filter_by(order_ref=f"{roll_entry.order_ref}:tp")))
                .scalars()
                .one_or_none()
            )
        assert tp is not None

    @pytest.mark.asyncio
    async def test_roll_skipped_on_a_stale_telemetry_night(self, session_maker):
        # Audit II (#350): the roll is an ENTRY. On a stale night Layer C
        # blocks every ordinary entry — the roll must not place off
        # possibly-garbage quotes either. The close still goes out.
        expiry = market_today() + datetime.timedelta(days=12)
        pos = _roll_pos("pos_stale_roll", expiry, current_value=2.6)  # loser
        async with session_maker() as session:
            session.add(pos)
            await session.commit()
        broker = FakeBroker()
        broker.position_rows = [_roll_leg_at_broker(expiry)]
        with (
            patch.object(operator_mod, "fetch_market_telemetry", return_value=None),  # stale
            patch.object(operator_mod, "fetch_options_latest_quotes", return_value={}),
            patch.object(operator_mod, "fetch_index_daily_closes", return_value=None),
            patch.object(
                executor_mod, "fetch_options_quote_detail", side_effect=lambda syms: _quote_details(_priced(syms))
            ),
        ):
            summary = await run_executor_evening(session_maker=session_maker, broker_factory=lambda: broker)
        assert any("B31" in ref and ref.endswith(":close") for ref in summary.closes_placed)
        assert broker.placed == []  # no entries at all — roll included
        assert not await _audits(session_maker, "ROLL_STAGED")
        (skip,) = await _audits(session_maker, "ROLL_SKIPPED")
        assert skip.payload["reason"] == "stale telemetry"

    @pytest.mark.asyncio
    async def test_roll_never_stamps_insufficient_data_as_a_regime(self, session_maker):
        # Audit II (#350): a non-reading is not a regime — stamping it would
        # poison the regime-flip exit and the hit-rate analysis.
        from backend.regime_variants import INSUFFICIENT_DATA

        expiry = market_today() + datetime.timedelta(days=12)
        pos = _roll_pos("pos_nodata", expiry, current_value=2.6)
        async with session_maker() as session:
            session.add(pos)
            await session.commit()
        broker = FakeBroker()
        broker.position_rows = [_roll_leg_at_broker(expiry)]
        p1, p2, p3, p4, p5 = _patches()
        with (
            p1,
            p2,
            p3,
            p4,
            p5,
            patch.object(executor_mod, "persist_regime_readings", return_value={"V0": INSUFFICIENT_DATA}),
        ):
            await run_executor_evening(session_maker=session_maker, broker_factory=lambda: broker)
        async with session_maker() as session:
            entries = (
                (await session.execute(select(OrderModel).filter_by(book_id="B31", action="OPEN"))).scalars().all()
            )
        (roll_entry,) = [o for o in entries if o.combo_legs.get("rolled_from")]
        assert roll_entry.combo_legs["entry_regime"] == ""

    @pytest.mark.asyncio
    async def test_roll_stages_only_once_while_the_close_rests(self, session_maker):
        # Audit II (#344): the close can rest for several evenings on the
        # escalation ladder, and the trigger re-fired nightly while pos.rolls
        # still counted the ORIGINAL's rolls — a fresh roll entry every night.
        expiry = market_today() + datetime.timedelta(days=12)
        pos = _roll_pos("pos_once", expiry, current_value=2.6)
        async with session_maker() as session:
            session.add(pos)
            await session.commit()
        broker = FakeBroker()
        broker.position_rows = [_roll_leg_at_broker(expiry)]
        await _run(session_maker, broker)
        # Night 2: the close is still working at the broker, the position is
        # still OPEN, the time exit fires again.
        async with session_maker() as session:
            close = (
                (await session.execute(select(OrderModel).filter_by(position_id="pos_once", action="CLOSE")))
                .scalars()
                .one()
            )
        broker.ref_states[close.order_ref] = RefState.OPEN
        await _run(session_maker, broker)
        async with session_maker() as session:
            all_entries = (
                (await session.execute(select(OrderModel).filter_by(book_id="B31", action="OPEN"))).scalars().all()
            )
            stamped = await session.get(PositionModel, "pos_once")
        rolls = [o for o in all_entries if o.combo_legs.get("rolled_from") == "pos_once"]
        assert len(rolls) == 1  # night 2 did NOT stage a second roll
        assert stamped.journal["rolled_to_ref"] == rolls[0].order_ref
        assert len(await _audits(session_maker, "ROLL_STAGED")) == 1

    @pytest.mark.asyncio
    async def test_roll_broker_error_aborts_layer_c_entries(self, session_maker):
        # Audit II R2 (#421): a roll is an ENTRY on the order path. Its
        # BrokerError used to be swallowed while Layer C placed ordinary
        # entries against the same broker minutes later — design §3.2 says
        # the first order-path error ends the submission phase.
        from backend.broker import BrokerError

        expiry = market_today() + datetime.timedelta(days=12)
        pos = _roll_pos("pos_rbe", expiry, current_value=2.6)  # losing → roll fires
        async with session_maker() as session:
            session.add(pos)
            await session.commit()
        broker = FakeBroker()
        broker.position_rows = [_roll_leg_at_broker(expiry)]
        broker.fail_place = BrokerError("simulated competing-session 162")
        summary = await _run(session_maker, broker)
        assert summary.closes_placed  # the exit itself still went out
        assert summary.entries_placed == []
        rejected = await _audits(session_maker, "ORDER_REJECTED")
        assert len(rejected) == 1  # the roll's rejection only — Layer C never ran
        (aborted,) = await _audits(session_maker, "ENTRY_PHASE_ABORTED")
        assert "roll" in aborted.payload["reason"]

    @pytest.mark.asyncio
    async def test_roll_arm_lets_winners_leave_and_respects_the_cap(self, session_maker):
        expiry = market_today() + datetime.timedelta(days=12)
        winner = _roll_pos("pos_win", expiry, current_value=1.0)  # entry 2.0 credit → winning
        capped = _roll_pos("pos_cap", expiry, current_value=2.6, rolls=2)
        async with session_maker() as session:
            session.add(winner)
            session.add(capped)
            await session.commit()
        broker = FakeBroker()
        leg = _roll_leg_at_broker(expiry)
        broker.position_rows = [
            LegPosition(con_id=1, symbol="XSP", sec_type="OPT", position=-2.0, avg_cost=0, occ_symbol=leg.occ_symbol)
        ]
        summary = await _run(session_maker, broker)
        # Both still close on the time exit…
        assert sum(1 for ref in summary.closes_placed if "B31" in ref) == 2
        # …but neither rolls: winners have nothing to repair, the cap is the
        # cap. (Layer C's ordinary nightly entry for B31 may still exist —
        # rolls are the orders carrying lineage.)
        async with session_maker() as session:
            b31_entries = (
                (await session.execute(select(OrderModel).filter_by(book_id="B31", action="OPEN"))).scalars().all()
            )
        assert not [o for o in b31_entries if o.combo_legs.get("rolled_from")]
        assert not await _audits(session_maker, "ROLL_STAGED")

    @pytest.mark.asyncio
    async def test_rolled_fill_creates_position_with_lineage(self, session_maker):
        # The roll entry's fill carries rolls and rolled_from into the new
        # position via the normal order→position path.
        order = _order("o_rolled", "SUBMITTED", "basis:B31:o_rolled:open")
        order.book_id = "B31"
        order.combo_legs = {**ORDER_META, "rolls": 1, "rolled_from": "pos_old"}
        async with session_maker() as session:
            session.add(order)
            await session.commit()
        broker = FakeBroker()
        broker.ref_states["basis:B31:o_rolled:open"] = RefState.FILLED
        await _run(session_maker, broker)
        async with session_maker() as session:
            pos = await session.get(PositionModel, "pos_o_rolled")
        assert pos is not None
        assert pos.rolls == 1
        assert pos.journal["rolled_from"] == "pos_old"

    @pytest.mark.asyncio
    async def test_rolled_fill_latches_the_source_position_even_without_the_atomic_stamp(self, session_maker):
        # #483: rolled_to_ref is normally stamped atomically with the roll
        # order's own SUBMITTED commit (#421) — but a crash between
        # placeOrder and that commit leaves the source position's journal
        # unstamped even though the order genuinely rests at the broker. This
        # simulates exactly that: the source position has NO rolled_to_ref
        # yet, and the roll order's OWN row never went through
        # _try_place_entry (it's inserted directly, STAGED, as if the crash
        # happened right after placeOrder). The sync discovering its FILL
        # must stamp the latch itself — otherwise the source's still-pending
        # close would keep laddering on later nights with no latch in sight,
        # staging a second roll.
        source = PositionModel(
            id="pos_old",
            underlying="XSP",
            strategy_type="BULL_PUT_SPREAD",
            execution_mode="PAPER",
            legs=[],
            entry_date="2026-08-01",
            expiration_date="2026-09-01",
            entry_premium=2.0,
            premium_direction="CREDIT",
            current_value_per_share=2.0,
            contracts=1,
            max_profit=2.0,
            max_loss=3.0,
            notes="",
            rolls=0,
            status="OPEN",  # its own close is still pending, unrelated to this fill
            journal={
                "core_thesis_rationale": "t",
                "structural_invalidation": "t",
                "expected_underlying_move_pct": 1.0,
                "pre_trade_emotional_state": "Calm",
                "pre_trade_confidence_rating": 3,
            },
            book_id="B31",
        )
        order = _order("o_rolled2", "STAGED", "basis:B31:o_rolled2:open")  # never reached SUBMITTED — the crash
        order.book_id = "B31"
        order.combo_legs = {**ORDER_META, "rolls": 1, "rolled_from": "pos_old"}
        async with session_maker() as session:
            session.add(source)
            session.add(order)
            await session.commit()
        broker = FakeBroker()
        broker.ref_states["basis:B31:o_rolled2:open"] = RefState.FILLED
        await _run(session_maker, broker)
        async with session_maker() as session:
            refreshed_source = await session.get(PositionModel, "pos_old")
        assert refreshed_source.journal.get("rolled_to_ref") == "basis:B31:o_rolled2:open"

    @pytest.mark.asyncio
    async def test_time_exit_honors_the_positions_own_snapshot(self, session_maker):
        # C3 (#260): the DTE rule is "mandatory" — the executor CLOSES, it
        # doesn't warn. And the threshold is each position's frozen playbook
        # snapshot: at 12 DTE, a default (21) position closes while a
        # 7-DTE-override position from the same book rides.
        expiry = market_today() + datetime.timedelta(days=12)
        occ = f"XSP{expiry:%y%m%d}P00610000"

        def _pos(pos_id, snapshot):
            return PositionModel(
                id=pos_id,
                underlying="XSP",
                strategy_type="BULL_PUT_SPREAD",
                execution_mode="PAPER",
                legs=[
                    {
                        "option_type": "PUT",
                        "direction": "SHORT",
                        "strike": 610.0,
                        "expiration": expiry.isoformat(),
                        "delta": -0.3,
                        "theta": 0.02,
                        "vega": 0.1,
                        "gamma": 0.01,
                    }
                ],
                entry_date="2026-08-01",
                expiration_date=expiry.isoformat(),
                entry_premium=2.0,
                premium_direction="CREDIT",
                current_value_per_share=1.9,  # 5% profit — no lifecycle P1
                contracts=1,
                max_profit=2.0,
                max_loss=3.0,
                notes="",
                rolls=0,
                status="OPEN",
                journal={
                    "core_thesis_rationale": "t",
                    "structural_invalidation": "t",
                    "expected_underlying_move_pct": 1.0,
                    "pre_trade_emotional_state": "Calm",
                    "pre_trade_confidence_rating": 3,
                },
                playbook_snapshot=snapshot,
                last_priced_at=datetime.datetime.now(datetime.UTC).isoformat(),  # fresh mark (#280)
                book_id="B01",
            )

        async with session_maker() as session:
            session.add(_pos("pos_due", _snapshot()))
            session.add(_pos("pos_tight", _snapshot(mandatory_exit_dte=7)))
            # pos_due's resting GTC profit-taker: must come down before the
            # manual close goes up, and must NOT count as an escalation rung.
            tp = _order("o_due_tp", "SUBMITTED", "basis:B01:o_due:open:tp")
            tp.action = "CLOSE"
            tp.position_id = "pos_due"
            tp.limit_price = -1.00
            tp.encumbered_risk = 0.0
            session.add(tp)
            await session.commit()
        broker = FakeBroker()
        broker.ref_states["basis:B01:o_due:open:tp"] = RefState.OPEN
        broker.position_rows = [
            LegPosition(con_id=1, symbol="XSP", sec_type="OPT", position=-2.0, avg_cost=0, occ_symbol=occ),
        ]
        summary = await _run(session_maker, broker)
        async with session_maker() as session:
            due_closes = (
                (await session.execute(select(OrderModel).filter_by(position_id="pos_due", action="CLOSE")))
                .scalars()
                .all()
            )
            tight_closes = (
                (await session.execute(select(OrderModel).filter_by(position_id="pos_tight", action="CLOSE")))
                .scalars()
                .all()
            )
        due_manual = [o for o in due_closes if not o.order_ref.endswith(":tp")]
        due_tp = [o for o in due_closes if o.order_ref.endswith(":tp")]
        assert len(due_manual) == 1
        assert tight_closes == []
        assert any(":close" in ref for ref in summary.closes_placed)
        # The profit-taker came down first and didn't inflate the ladder rung:
        # rung 0 closes at the marked value, no concession.
        assert "basis:B01:o_due:open:tp" in broker.cancelled_refs
        assert due_tp[0].status == "CANCELLED"
        assert due_manual[0].limit_price == -1.90
        assert due_manual[0].combo_legs["exit_trigger"] == "TIME_RULE"  # rides to the post-mortem (#261)

    @pytest.mark.asyncio
    async def test_skips_staging_a_close_on_a_position_closed_concurrently(self, session_maker, monkeypatch):
        # #465 (Audit II R3 F4): `open_positions` at the top of this function
        # is a run-start snapshot. An operator flattening at the broker and
        # recording the external close (a DIFFERENT session) in the gap
        # between that snapshot and this candidate's staging must not still
        # get a full-size SELL of the bag submitted — that is a real naked
        # short at the broker, not just a books discrepancy. Simulate the gap
        # deterministically: intercept the fresh populate_existing re-read
        # this fix adds and, from inside it, close the position via a second
        # session before the real re-read runs.
        expiry = market_today() + datetime.timedelta(days=12)  # P1_TIME_EXIT: due at 21 DTE default
        occ = f"XSP{expiry:%y%m%d}P00610000"
        pos = PositionModel(
            id="pos_race_close",
            underlying="XSP",
            strategy_type="BULL_PUT_SPREAD",
            execution_mode="PAPER",
            legs=[
                {
                    "option_type": "PUT",
                    "direction": "SHORT",
                    "strike": 610.0,
                    "expiration": expiry.isoformat(),
                    "delta": -0.3,
                    "theta": 0.02,
                    "vega": 0.1,
                    "gamma": 0.01,
                }
            ],
            entry_date="2026-08-01",
            expiration_date=expiry.isoformat(),
            entry_premium=2.0,
            premium_direction="CREDIT",
            current_value_per_share=1.9,
            contracts=1,
            max_profit=2.0,
            max_loss=3.0,
            notes="",
            rolls=0,
            status="OPEN",
            journal={
                "core_thesis_rationale": "t",
                "structural_invalidation": "t",
                "expected_underlying_move_pct": 1.0,
                "pre_trade_emotional_state": "Calm",
                "pre_trade_confidence_rating": 3,
            },
            playbook_snapshot=_snapshot(),
            last_priced_at=datetime.datetime.now(datetime.UTC).isoformat(),
            book_id="B01",
        )
        async with session_maker() as session:
            session.add(pos)
            await session.commit()

        original_get = AsyncSession.get
        triggered = False

        async def racing_get(self_session, model, ident, *a, **kw):
            nonlocal triggered
            if not triggered and model is PositionModel and kw.get("populate_existing"):
                triggered = True
                monkeypatch.setattr(AsyncSession, "get", original_get)
                async with session_maker() as other:
                    other_pos = await other.get(PositionModel, ident)
                    other_pos.status = "CLOSED"
                    await other.commit()
            return await original_get(self_session, model, ident, *a, **kw)

        monkeypatch.setattr(AsyncSession, "get", racing_get)
        broker = FakeBroker()
        broker.position_rows = [
            LegPosition(con_id=1, symbol="XSP", sec_type="OPT", position=-1.0, avg_cost=0, occ_symbol=occ),
        ]
        summary = await _run(session_maker, broker)

        assert broker.closed == []  # no SELL ever reached the broker
        assert summary.closes_placed == []
        async with session_maker() as session:
            closes = (
                (await session.execute(select(OrderModel).filter_by(position_id="pos_race_close", action="CLOSE")))
                .scalars()
                .all()
            )
        assert closes == []  # no staged order at all — not even REJECTED
        assert await _audits(session_maker, "CLOSE_SKIPPED_NOT_OPEN")

    @pytest.mark.asyncio
    async def test_layer_a_control_read_forces_a_fresh_row(self, session_maker, monkeypatch):
        # #546 F8: _layer_a_closes read every control row via a plain select
        # — a row already in this session's identity map (e.g. this run's
        # own sync latching HALT_ENTRIES on a book earlier tonight) could
        # shadow a console FLATTEN_REQUESTED posted mid-run on that same
        # scope, missing the flatten. Fix: execution_options(populate_existing=True),
        # matching #464's own fix on the per-order choke-point read
        # (trading_control.get_control_state). Pinned at the statement
        # level, since it's the option itself — not a downstream symptom —
        # that this fix adds.
        far = (market_today() + datetime.timedelta(days=90)).isoformat()
        pos = _expired_pos("pos_control_read", far, value=1.15)
        pos.last_priced_at = datetime.datetime.now(datetime.UTC).isoformat()
        async with session_maker() as session:
            session.add(pos)
            await session.commit()

        original_execute = AsyncSession.execute
        seen: list[bool] = []

        async def spying_execute(self_session, statement, *a, **kw):
            if "trading_control" in str(statement):
                seen.append(statement.get_execution_options().get("populate_existing") is True)
            return await original_execute(self_session, statement, *a, **kw)

        monkeypatch.setattr(AsyncSession, "execute", spying_execute)
        broker = FakeBroker()
        occ = f"XSP{market_today() + datetime.timedelta(days=90):%y%m%d}P00610000"
        broker.position_rows = [
            LegPosition(con_id=1, symbol="XSP", sec_type="OPT", position=-1.0, avg_cost=0, occ_symbol=occ)
        ]
        await _run(session_maker, broker)
        assert seen, "the Layer A control select never ran — test setup invalid"
        assert all(seen)

    @pytest.mark.asyncio
    async def test_flatten_requested_closes_every_position_in_scope(self, session_maker):
        # ADR-0011 (#281): the kill switch's third state closes everything in
        # the flattened scope tonight; other books' healthy positions ride.
        far = (market_today() + datetime.timedelta(days=90)).isoformat()
        flat_pos = _expired_pos("pos_flat", far, value=1.15)  # ~4% profit — no P1 of its own
        flat_pos.last_priced_at = datetime.datetime.now(datetime.UTC).isoformat()
        ride_pos = _expired_pos("pos_ride2", far, value=1.15)
        ride_pos.book_id = "B04"
        ride_pos.last_priced_at = datetime.datetime.now(datetime.UTC).isoformat()
        async with session_maker() as session:
            session.add(flat_pos)
            session.add(ride_pos)
            row = await session.get(TradingControlModel, "B01")
            row.state = "FLATTEN_REQUESTED"
            await session.commit()
        broker = FakeBroker()
        occ = f"XSP{market_today() + datetime.timedelta(days=90):%y%m%d}P00610000"
        broker.position_rows = [
            LegPosition(con_id=1, symbol="XSP", sec_type="OPT", position=-2.0, avg_cost=0, occ_symbol=occ)
        ]
        summary = await _run(session_maker, broker)
        async with session_maker() as session:
            flat_closes = (
                (await session.execute(select(OrderModel).filter_by(position_id="pos_flat", action="CLOSE")))
                .scalars()
                .all()
            )
            ride_closes = (
                (await session.execute(select(OrderModel).filter_by(position_id="pos_ride2", action="CLOSE")))
                .scalars()
                .all()
            )
        assert len(flat_closes) == 1
        assert flat_closes[0].combo_legs["exit_trigger"] == "MANUAL"
        # #953: each close-order leg carries its own occ, stamped from the
        # position's underlying — the #840 preflight carve-out keys on it.
        assert flat_closes[0].combo_legs["legs"][0]["occ"] == occ
        assert ride_closes == []
        assert any("B01" in ref for ref in summary.closes_placed)

    @pytest.mark.asyncio
    async def test_stale_mark_skips_the_close_and_alerts(self, session_maker):
        # M3 (#280): a close limit derived from a mark of unknown age chases
        # the market with garbage — skip, alert, retry once repricing works.
        stale = _expired_pos("pos_stale", (market_today() + datetime.timedelta(days=90)).isoformat(), value=0.30)
        stale.last_priced_at = None  # never live-priced (and tonight's reprice is patched to fail)
        stale.current_value_per_share = 0.30  # would be a P1 profit target
        async with session_maker() as session:
            session.add(stale)
            await session.commit()
        broker = FakeBroker()
        occ = f"XSP{market_today() + datetime.timedelta(days=90):%y%m%d}P00610000"
        broker.position_rows = [
            LegPosition(con_id=1, symbol="XSP", sec_type="OPT", position=-1.0, avg_cost=0, occ_symbol=occ)
        ]
        await _run(session_maker, broker)
        async with session_maker() as session:
            closes = (
                (await session.execute(select(OrderModel).filter_by(position_id="pos_stale", action="CLOSE")))
                .scalars()
                .all()
            )
            pos = await session.get(PositionModel, "pos_stale")
        assert closes == []
        assert pos.status == "OPEN"
        assert await _audits(session_maker, "STALE_MARK_CLOSE_SKIPPED")

    @pytest.mark.asyncio
    async def test_stale_mark_skips_the_close_on_a_naive_timestamp_not_crashed(self, session_maker):
        # #545 L4: same TypeError-vs-ValueError gap as the expiry-settlement
        # guard, on the close-path's own stale-mark check — a naive
        # last_priced_at must skip the close, not crash the run.
        stale = _expired_pos("pos_stale_naive", (market_today() + datetime.timedelta(days=90)).isoformat(), value=0.30)
        stale.last_priced_at = "2026-08-14T12:00:00"  # no tzinfo
        stale.current_value_per_share = 0.30  # would be a P1 profit target
        async with session_maker() as session:
            session.add(stale)
            await session.commit()
        broker = FakeBroker()
        occ = f"XSP{market_today() + datetime.timedelta(days=90):%y%m%d}P00610000"
        broker.position_rows = [
            LegPosition(con_id=1, symbol="XSP", sec_type="OPT", position=-1.0, avg_cost=0, occ_symbol=occ)
        ]
        await _run(session_maker, broker)
        async with session_maker() as session:
            closes = (
                (await session.execute(select(OrderModel).filter_by(position_id="pos_stale_naive", action="CLOSE")))
                .scalars()
                .all()
            )
            pos = await session.get(PositionModel, "pos_stale_naive")
        assert closes == []
        assert pos.status == "OPEN"
        assert await _audits(session_maker, "STALE_MARK_CLOSE_SKIPPED")

    @pytest.mark.asyncio
    async def test_exhausted_ladder_stops_conceding_and_escalates(self, session_maker):
        # M3 (#280): five unfilled evenings means the concession isn't the
        # problem — stop chasing, tell the human.
        pos = _expired_pos("pos_ladder", (market_today() + datetime.timedelta(days=90)).isoformat(), value=0.30)
        pos.last_priced_at = datetime.datetime.now(datetime.UTC).isoformat()
        pos.current_value_per_share = 0.30  # P1 profit target every night
        async with session_maker() as session:
            session.add(pos)
            for i in range(5):
                prior = _order(f"o_lad{i}", "CANCELLED", f"basis:B01:o_lad{i}:close")
                prior.action = "CLOSE"
                prior.position_id = "pos_ladder"
                prior.encumbered_risk = 0.0
                session.add(prior)
            await session.commit()
        broker = FakeBroker()
        occ = f"XSP{market_today() + datetime.timedelta(days=90):%y%m%d}P00610000"
        broker.position_rows = [
            LegPosition(con_id=1, symbol="XSP", sec_type="OPT", position=-1.0, avg_cost=0, occ_symbol=occ)
        ]
        await _run(session_maker, broker)
        async with session_maker() as session:
            closes = (
                (await session.execute(select(OrderModel).filter_by(position_id="pos_ladder", action="CLOSE")))
                .scalars()
                .all()
            )
        assert len(closes) == 5  # the priors only — no sixth attempt
        assert await _audits(session_maker, "CLOSE_LADDER_EXHAUSTED")

    @pytest.mark.asyncio
    async def test_rejected_and_crash_expired_attempts_are_not_rungs(self, session_maker):
        # Audit II R2 (#420): a REJECTED row never reached the broker and a
        # crash-expired intent never rested — neither is a market attempt,
        # so neither may advance the concession or exhaust the ladder.
        pos = _expired_pos("pos_rungs", (market_today() + datetime.timedelta(days=90)).isoformat(), value=0.30)
        pos.current_value_per_share = 0.30  # P1 profit target
        async with session_maker() as session:
            session.add(pos)
            rejected = _order("o_rej", "REJECTED", "basis:B01:o_rej:close")
            rejected.action = "CLOSE"
            rejected.position_id = "pos_rungs"
            rejected.encumbered_risk = 0.0
            crash_expired = _order("o_crash", "CANCELLED", "basis:B01:o_crash:close")
            crash_expired.action = "CLOSE"
            crash_expired.position_id = "pos_rungs"
            crash_expired.submitted_at = None  # STAGED intent expired after a crash
            crash_expired.encumbered_risk = 0.0
            genuine = _order("o_real", "CANCELLED", "basis:B01:o_real:close")
            genuine.action = "CLOSE"
            genuine.position_id = "pos_rungs"
            genuine.encumbered_risk = 0.0
            session.add_all([rejected, crash_expired, genuine])
            await session.commit()
        broker = FakeBroker()
        occ = f"XSP{market_today() + datetime.timedelta(days=90):%y%m%d}P00610000"
        broker.position_rows = [
            LegPosition(con_id=1, symbol="XSP", sec_type="OPT", position=-1.0, avg_cost=0, occ_symbol=occ)
        ]
        await _run(session_maker, broker)
        (event,) = await _audits(session_maker, "CLOSE_SUBMITTED")
        assert event.payload["rung"] == 1  # only the genuine market attempt counts

    @pytest.mark.asyncio
    async def test_rerun_with_resting_close_does_not_stage_a_duplicate(self, session_maker):
        # Audit II R2 (#405): every pass mints a fresh uuid ref, so neither
        # duplicate guard catches a same-evening re-run — two live closes on
        # the same legs, both able to fill next session.
        pos = _expired_pos("pos_dup", (market_today() + datetime.timedelta(days=90)).isoformat(), value=0.30)
        pos.last_priced_at = datetime.datetime.now(datetime.UTC).isoformat()
        pos.current_value_per_share = 0.30  # P1 profit target every run
        async with session_maker() as session:
            session.add(pos)
            await session.commit()
        broker = FakeBroker()
        occ = f"XSP{market_today() + datetime.timedelta(days=90):%y%m%d}P00610000"
        broker.position_rows = [
            LegPosition(con_id=1, symbol="XSP", sec_type="OPT", position=-1.0, avg_cost=0, occ_symbol=occ)
        ]
        await _run(session_maker, broker)
        async with session_maker() as session:
            close = (
                (await session.execute(select(OrderModel).filter_by(position_id="pos_dup", action="CLOSE")))
                .scalars()
                .one()
            )
        # Same-evening catch-up run: the first close is still working.
        broker.ref_states[close.order_ref] = RefState.OPEN
        await _run(session_maker, broker)
        async with session_maker() as session:
            closes = (
                (await session.execute(select(OrderModel).filter_by(position_id="pos_dup", action="CLOSE")))
                .scalars()
                .all()
            )
        assert len(closes) == 1  # the re-run staged nothing
        assert await _audits(session_maker, "CLOSE_ALREADY_PENDING")

    @pytest.mark.asyncio
    async def test_externally_closed_legs_are_not_re_sold(self, session_maker):
        # Audit II R2 (#407): reconciliation says the broker no longer holds
        # these legs (EXTERNAL_CLOSE drift), but marks come from market data,
        # so the P1 still fires and Layer A would sell a bag the account
        # doesn't hold — a naked short if it fills.
        pos = _expired_pos("pos_ext", (market_today() + datetime.timedelta(days=90)).isoformat(), value=0.30)
        pos.last_priced_at = datetime.datetime.now(datetime.UTC).isoformat()
        pos.current_value_per_share = 0.30  # P1 profit target
        async with session_maker() as session:
            session.add(pos)
            await session.commit()
        broker = FakeBroker()  # no position_rows: the legs are gone at the broker
        await _run(session_maker, broker)
        async with session_maker() as session:
            closes = (
                (await session.execute(select(OrderModel).filter_by(position_id="pos_ext", action="CLOSE")))
                .scalars()
                .all()
            )
        assert closes == []
        assert await _audits(session_maker, "CLOSE_SKIPPED_DRIFTED_LEGS")

    @pytest.mark.asyncio
    async def test_leg_bought_back_after_reconciliation_still_blocks_the_close(self, session_maker):
        # #684: reconciliation's drift snapshot is a run-start read — an
        # operator buying back a short leg directly at the broker AFTER that
        # read (but before Layer A reaches this position) used to sail
        # straight past both the #407 drift skip (computed too early to see
        # it) and the #465 fresh-read guard (DB-only; reconciliation never
        # writes PositionModel.status). The leg is present for the FIRST
        # broker.positions() read (reconciliation stays CLEAN) and gone by
        # the SECOND (the fresh re-check right before Layer A) — the fresh
        # re-check must still catch it.
        pos = _expired_pos("pos_lateext", (market_today() + datetime.timedelta(days=90)).isoformat(), value=0.30)
        pos.last_priced_at = datetime.datetime.now(datetime.UTC).isoformat()
        pos.current_value_per_share = 0.30  # P1 profit target — would stage a close
        async with session_maker() as session:
            session.add(pos)
            await session.commit()
        broker = FakeBroker()
        occ = f"XSP{market_today() + datetime.timedelta(days=90):%y%m%d}P00610000"
        broker.position_rows = [
            LegPosition(con_id=1, symbol="XSP", sec_type="OPT", position=-1.0, avg_cost=0, occ_symbol=occ)
        ]
        broker.position_rows_after_reconciliation = []  # bought back between the two reads
        summary = await _run(session_maker, broker)
        assert summary.reconciliation == "CLEAN"  # the FIRST read saw nothing wrong
        async with session_maker() as session:
            closes = (
                (await session.execute(select(OrderModel).filter_by(position_id="pos_lateext", action="CLOSE")))
                .scalars()
                .all()
            )
        assert closes == []  # the SECOND read caught it before staging
        assert await _audits(session_maker, "CLOSE_SKIPPED_DRIFTED_LEGS")

    @pytest.mark.asyncio
    async def test_ghost_order_drift_blocks_close_staging_same_run(self, session_maker):
        # #559: the exact incident shape (2026-08-20 18:45 evening run) — an
        # unresolved GHOST_ORDER on a position's own entry (a legacy GTC
        # take-profit live at the broker with no DB row) in the SAME run
        # that would otherwise stage a fresh close on that position. Both
        # live is a double-exit window: if both fill, the account ends up
        # short the spread. The position id (pos_o_ghost1a2b) is derived
        # from the ghost ref's order id exactly like _order_to_position
        # would key it on a real fill.
        pos = _expired_pos("pos_o_ghost1a2b", (market_today() + datetime.timedelta(days=90)).isoformat(), value=0.30)
        pos.last_priced_at = datetime.datetime.now(datetime.UTC).isoformat()
        pos.current_value_per_share = 0.30  # P1 profit target — would stage a close
        async with session_maker() as session:
            session.add(pos)
            await session.commit()
        broker = FakeBroker()
        occ = f"XSP{market_today() + datetime.timedelta(days=90):%y%m%d}P00610000"
        broker.position_rows = [
            LegPosition(con_id=1, symbol="XSP", sec_type="OPT", position=-1.0, avg_cost=0, occ_symbol=occ)
        ]
        # Ghost TP: live at the broker, no DB row anywhere for this ref —
        # exactly the "legacy order placed before its DB row existed" shape.
        ghost_ref = "basis:B01:o_ghost1a2b:open:tp"
        broker.open_order_rows = [OpenOrderInfo(order_ref=ghost_ref, order_id=99, perm_id=None, status="Submitted")]
        summary = await _run(session_maker, broker)
        assert summary.reconciliation == "DRIFT"
        async with session_maker() as session:
            closes = (
                (await session.execute(select(OrderModel).filter_by(position_id="pos_o_ghost1a2b", action="CLOSE")))
                .scalars()
                .all()
            )
        assert closes == []  # no close staged — the double-exit window never opens
        events = await _audits(session_maker, "CLOSE_SKIPPED_GHOST_ORDER_DRIFT")
        assert len(events) == 1
        assert events[0].payload["position_id"] == "pos_o_ghost1a2b"

    @pytest.mark.asyncio
    async def test_ghost_order_drift_on_a_different_position_does_not_block_this_one(self, session_maker):
        # #559: the skip must be scoped to the position the ghost ref
        # actually belongs to — an unresolved ghost elsewhere must not
        # blanket-block every close tonight (that's what the pre-existing
        # global HALT_ENTRIES already does for entries; Layer A closes are
        # deliberately still evaluated per-position).
        pos = _expired_pos("pos_o_clean9z8y", (market_today() + datetime.timedelta(days=90)).isoformat(), value=0.30)
        pos.last_priced_at = datetime.datetime.now(datetime.UTC).isoformat()
        pos.current_value_per_share = 0.30  # P1 profit target
        async with session_maker() as session:
            session.add(pos)
            await session.commit()
        broker = FakeBroker()
        occ = f"XSP{market_today() + datetime.timedelta(days=90):%y%m%d}P00610000"
        broker.position_rows = [
            LegPosition(con_id=1, symbol="XSP", sec_type="OPT", position=-1.0, avg_cost=0, occ_symbol=occ)
        ]
        # A ghost belonging to an entirely different (nonexistent) position.
        ghost_ref = "basis:B01:o_unrelated1:open:tp"
        broker.open_order_rows = [OpenOrderInfo(order_ref=ghost_ref, order_id=99, perm_id=None, status="Submitted")]
        await _run(session_maker, broker)
        async with session_maker() as session:
            closes = (
                (await session.execute(select(OrderModel).filter_by(position_id="pos_o_clean9z8y", action="CLOSE")))
                .scalars()
                .all()
            )
        assert len(closes) == 1  # this position's close still staged normally
        assert not await _audits(session_maker, "CLOSE_SKIPPED_GHOST_ORDER_DRIFT")

    @pytest.mark.asyncio
    async def test_partial_tp_blocks_close_staging(self, session_maker):
        # Audit II R2 (#413): a PARTIAL order means the true filled size is
        # UNKNOWN (#348) — a full-size close would over-close into naked
        # exposure, and the latch is a human's to resolve, not ours to
        # cancel over.
        pos = _expired_pos("pos_ptp", (market_today() + datetime.timedelta(days=90)).isoformat(), value=0.30)
        pos.last_priced_at = datetime.datetime.now(datetime.UTC).isoformat()
        pos.current_value_per_share = 0.30  # P1 profit target
        tp = _order("o_ptp_tp", "PARTIAL", "basis:B01:o_ptp:open:tp")
        tp.action = "CLOSE"
        tp.position_id = "pos_ptp"
        tp.encumbered_risk = 0.0
        async with session_maker() as session:
            session.add(pos)
            session.add(tp)
            await session.commit()
        broker = FakeBroker()
        occ = f"XSP{market_today() + datetime.timedelta(days=90):%y%m%d}P00610000"
        broker.position_rows = [
            LegPosition(con_id=1, symbol="XSP", sec_type="OPT", position=-1.0, avg_cost=0, occ_symbol=occ)
        ]
        await _run(session_maker, broker)
        async with session_maker() as session:
            closes = (
                (await session.execute(select(OrderModel).filter_by(position_id="pos_ptp", action="CLOSE")))
                .scalars()
                .all()
            )
            tp_after = await session.get(OrderModel, "o_ptp_tp")
        assert [o.id for o in closes] == ["o_ptp_tp"]  # nothing new staged
        assert tp_after.status == "PARTIAL"  # the latch survives untouched
        assert await _audits(session_maker, "CLOSE_SKIPPED_PARTIAL_TP")

    @pytest.mark.asyncio
    async def test_tp_cancel_with_same_day_fills_latches_partial(self, session_maker):
        # Audit II R2 (#413): the GTC TP can execute part of the position in
        # the morning and still be resting at cancel time — stamping
        # CANCELLED would bury the partial. Latch it like the sync does.
        pos = _expired_pos("pos_tpf", (market_today() + datetime.timedelta(days=90)).isoformat(), value=0.30)
        pos.last_priced_at = datetime.datetime.now(datetime.UTC).isoformat()
        pos.current_value_per_share = 0.30  # P1 profit target → cancel-first
        tp = _order("o_tpf_tp", "SUBMITTED", "basis:B01:o_tpf:open:tp")
        tp.action = "CLOSE"
        tp.position_id = "pos_tpf"
        tp.encumbered_risk = 0.0
        async with session_maker() as session:
            session.add(pos)
            session.add(tp)
            session.add(
                FillModel(
                    exec_id="x_tpf_1",
                    order_id="o_tpf_tp",
                    book_id="B01",
                    con_id=1,
                    side="BOT",
                    quantity=1.0,
                    price=0.30,
                    commission=1.1,
                    fill_time="2026-08-20T13:31:00+00:00",
                )
            )
            await session.commit()
        broker = FakeBroker()
        occ = f"XSP{market_today() + datetime.timedelta(days=90):%y%m%d}P00610000"
        broker.position_rows = [
            LegPosition(con_id=1, symbol="XSP", sec_type="OPT", position=-1.0, avg_cost=0, occ_symbol=occ)
        ]
        broker.ref_states["basis:B01:o_tpf:open:tp"] = RefState.OPEN  # still resting at sync
        await _run(session_maker, broker)
        async with session_maker() as session:
            tp_after = await session.get(OrderModel, "o_tpf_tp")
            new_closes = (
                (
                    await session.execute(
                        select(OrderModel).filter(
                            OrderModel.position_id == "pos_tpf",
                            OrderModel.action == "CLOSE",
                            OrderModel.id != "o_tpf_tp",
                        )
                    )
                )
                .scalars()
                .all()
            )
            control = await session.get(TradingControlModel, "B01")
        assert tp_after.status == "PARTIAL"
        assert new_closes == []  # unknown size — no close staged
        assert control.state == "HALT_ENTRIES"
        assert await _audits(session_maker, "PARTIAL_FILL")

    @pytest.mark.asyncio
    async def test_unconfirmed_tp_cancel_stages_no_close_and_stays_submitted(self, session_maker, monkeypatch):
        # Audit II R3 (#467): cancelOrder is fire-and-return and IBKR rejects
        # a cancel racing a fill. If the order is still on the broker's book
        # after the confirm checks, stamping CANCELLED would make the row
        # terminal (the sync never re-reads it) — and staging the replacement
        # close would put two live exits on the same legs.
        monkeypatch.setattr(executor_mod, "TP_CANCEL_CONFIRM_DELAY_S", 0.0)
        pos = _expired_pos("pos_utp", (market_today() + datetime.timedelta(days=90)).isoformat(), value=0.30)
        pos.last_priced_at = datetime.datetime.now(datetime.UTC).isoformat()
        pos.current_value_per_share = 0.30  # P1 profit target → cancel-first
        tp = _order("o_utp_tp", "SUBMITTED", "basis:B01:o_utp:open:tp")
        tp.action = "CLOSE"
        tp.position_id = "pos_utp"
        tp.encumbered_risk = 0.0
        async with session_maker() as session:
            session.add(pos)
            session.add(tp)
            await session.commit()
        broker = FakeBroker()
        occ = f"XSP{market_today() + datetime.timedelta(days=90):%y%m%d}P00610000"
        broker.position_rows = [
            LegPosition(con_id=1, symbol="XSP", sec_type="OPT", position=-1.0, avg_cost=0, occ_symbol=occ)
        ]
        broker.ref_states["basis:B01:o_utp:open:tp"] = RefState.OPEN
        # The cancel never takes: the order sits in PendingCancel forever.
        broker.open_order_rows = [
            OpenOrderInfo(order_ref="basis:B01:o_utp:open:tp", order_id=7, perm_id=None, status="PendingCancel")
        ]
        summary = await _run(session_maker, broker)
        async with session_maker() as session:
            tp_after = await session.get(OrderModel, "o_utp_tp")
            new_closes = (
                (
                    await session.execute(
                        select(OrderModel).filter(
                            OrderModel.position_id == "pos_utp",
                            OrderModel.action == "CLOSE",
                            OrderModel.id != "o_utp_tp",
                        )
                    )
                )
                .scalars()
                .all()
            )
        assert tp_after.status == "SUBMITTED"  # NOT stamped terminal on faith
        assert new_closes == []  # no second live exit
        assert await _audits(session_maker, "TP_CANCEL_UNCONFIRMED")
        assert any("TP CANCEL UNCONFIRMED" in n for n in summary.notes)

    @pytest.mark.asyncio
    async def test_unconfirmed_tp_cancel_escalates_after_three_consecutive_nights(self, session_maker, monkeypatch):
        # #546 liveness: if a TP cancel is persistently unconfirmed, Layer A
        # skips the close nightly with only a digest note — no rung
        # consumed, no escalation ever, so a stuck close could skip silently
        # forever. Three consecutive unconfirmed nights on the same ref must
        # escalate urgently (TP_CANCEL_STUCK), directing manual cancellation.
        monkeypatch.setattr(executor_mod, "TP_CANCEL_CONFIRM_DELAY_S", 0.0)
        pos = _expired_pos("pos_stuck_tp", (market_today() + datetime.timedelta(days=90)).isoformat(), value=0.30)
        pos.last_priced_at = datetime.datetime.now(datetime.UTC).isoformat()
        pos.current_value_per_share = 0.30  # P1 profit target → cancel-first
        tp = _order("o_stuck_tp", "SUBMITTED", "basis:B01:o_stuck:open:tp")
        tp.action = "CLOSE"
        tp.position_id = "pos_stuck_tp"
        tp.encumbered_risk = 0.0
        async with session_maker() as session:
            session.add(pos)
            session.add(tp)
            await session.commit()
        broker = FakeBroker()
        occ = f"XSP{market_today() + datetime.timedelta(days=90):%y%m%d}P00610000"
        broker.position_rows = [
            LegPosition(con_id=1, symbol="XSP", sec_type="OPT", position=-1.0, avg_cost=0, occ_symbol=occ)
        ]
        broker.ref_states["basis:B01:o_stuck:open:tp"] = RefState.OPEN
        # The cancel never takes, every single night.
        broker.open_order_rows = [
            OpenOrderInfo(order_ref="basis:B01:o_stuck:open:tp", order_id=7, perm_id=None, status="PendingCancel")
        ]
        summary1 = await _run(session_maker, broker)
        summary2 = await _run(session_maker, broker)
        summary3 = await _run(session_maker, broker)
        assert not any("TP CANCEL STUCK" in n for n in summary1.notes)
        assert not any("TP CANCEL STUCK" in n for n in summary2.notes)
        assert any("TP CANCEL STUCK" in n for n in summary3.notes)
        stuck_events = await _audits(session_maker, "TP_CANCEL_STUCK")
        assert len(stuck_events) == 1
        assert stuck_events[0].payload["consecutive_unconfirmed"] == 3
        assert stuck_events[0].payload["order_ref"] == "basis:B01:o_stuck:open:tp"

    @pytest.mark.asyncio
    async def test_tp_that_filled_during_cancel_latches_partial(self, session_maker):
        # Audit II R3 (#467): the order leaving the open-order book is
        # ambiguous — Filled orders leave it too. Executions on the ref that
        # the sync hadn't backfilled yet are the tell; latch PARTIAL for a
        # human instead of stamping CANCELLED over moved contracts.
        pos = _expired_pos("pos_rtp", (market_today() + datetime.timedelta(days=90)).isoformat(), value=0.30)
        pos.last_priced_at = datetime.datetime.now(datetime.UTC).isoformat()
        pos.current_value_per_share = 0.30  # P1 profit target → cancel-first
        tp = _order("o_rtp_tp", "SUBMITTED", "basis:B01:o_rtp:open:tp")
        tp.action = "CLOSE"
        tp.position_id = "pos_rtp"
        tp.encumbered_risk = 0.0
        async with session_maker() as session:
            session.add(pos)
            session.add(tp)
            await session.commit()

        class RacingBroker(FakeBroker):
            # The fill lands exactly as the cancel goes up: no executions at
            # sync time, one on the ref by the time Layer A re-checks.
            def cancel_by_ref(self, ref):
                result = super().cancel_by_ref(ref)
                self.execution_rows.append(
                    FillInfo(
                        exec_id="x_race",
                        con_id=1,
                        side="BOT",
                        quantity=1.0,
                        price=0.30,
                        order_ref=ref,
                        commission=None,
                        exec_time="2024-01-01T00:00:00+00:00",
                    )
                )
                return result

        broker = RacingBroker()
        occ = f"XSP{market_today() + datetime.timedelta(days=90):%y%m%d}P00610000"
        broker.position_rows = [
            LegPosition(con_id=1, symbol="XSP", sec_type="OPT", position=-1.0, avg_cost=0, occ_symbol=occ)
        ]
        broker.ref_states["basis:B01:o_rtp:open:tp"] = RefState.OPEN
        await _run(session_maker, broker)
        async with session_maker() as session:
            tp_after = await session.get(OrderModel, "o_rtp_tp")
            new_closes = (
                (
                    await session.execute(
                        select(OrderModel).filter(
                            OrderModel.position_id == "pos_rtp",
                            OrderModel.action == "CLOSE",
                            OrderModel.id != "o_rtp_tp",
                        )
                    )
                )
                .scalars()
                .all()
            )
            control = await session.get(TradingControlModel, "B01")
        assert tp_after.status == "PARTIAL"  # moved contracts latched for a human
        assert new_closes == []  # unknown size — no close staged
        assert control.state == "HALT_ENTRIES"
        assert await _audits(session_maker, "PARTIAL_FILL")

    @pytest.mark.asyncio
    async def test_tp_cancel_race_execution_is_ledgered_not_just_latched(self, session_maker):
        # #898: the SAME race as test_tp_that_filled_during_cancel_latches_
        # partial above, but this asserts the missing side effect — the
        # rediscovered execution used to reach _latch_partial as a raw
        # FillInfo, latching PARTIAL correctly while never becoming a
        # FillModel row and never debiting its commission (the ONE
        # fills-discovered branch that bypassed _backfill_missed_fills, the
        # sole FillModel writer/commission-debiter). A same-day exec on a
        # current-day-only reqExecutions window means the ordinary
        # incremental sync can never recover it after the calendar rolls.
        pos = _expired_pos("pos_ledger", (market_today() + datetime.timedelta(days=90)).isoformat(), value=0.30)
        pos.last_priced_at = datetime.datetime.now(datetime.UTC).isoformat()
        pos.current_value_per_share = 0.30  # P1 profit target → cancel-first
        tp = _order("o_ledger_tp", "SUBMITTED", "basis:B01:o_ledger:open:tp")
        tp.action = "CLOSE"
        tp.position_id = "pos_ledger"
        tp.encumbered_risk = 0.0
        async with session_maker() as session:
            session.add(pos)
            session.add(tp)
            await session.commit()

        class RacingBroker(FakeBroker):
            # Same shape as the sibling test's RacingBroker: the fill only
            # exists from cancel_by_ref onward, so the run's FIRST
            # executions() sweep (top-of-pipeline sync) misses it, and only
            # Layer A's re-query (after cancel_by_ref) sees it — the exact
            # propagation-lag race #898 describes.
            def cancel_by_ref(self, ref):
                result = super().cancel_by_ref(ref)
                self.execution_rows.append(
                    FillInfo(
                        exec_id="x_ledger_race",
                        con_id=1,
                        side="BOT",
                        quantity=1.0,
                        price=0.30,
                        order_ref=ref,
                        commission=1.15,
                        exec_time="2024-01-01T00:00:00+00:00",
                    )
                )
                return result

        broker = RacingBroker()
        occ = f"XSP{market_today() + datetime.timedelta(days=90):%y%m%d}P00610000"
        broker.position_rows = [
            LegPosition(con_id=1, symbol="XSP", sec_type="OPT", position=-1.0, avg_cost=0, occ_symbol=occ)
        ]
        broker.ref_states["basis:B01:o_ledger:open:tp"] = RefState.OPEN
        await _run(session_maker, broker)
        async with session_maker() as session:
            tp_after = await session.get(OrderModel, "o_ledger_tp")
            fills = (await session.execute(select(FillModel).filter_by(order_id="o_ledger_tp"))).scalars().all()
            book = await session.get(BookModel, "B01")
            new_closes = (
                (
                    await session.execute(
                        select(OrderModel).filter(
                            OrderModel.position_id == "pos_ledger",
                            OrderModel.action == "CLOSE",
                            OrderModel.id != "o_ledger_tp",
                        )
                    )
                )
                .scalars()
                .all()
            )
        assert tp_after.status == "PARTIAL"  # halt latch intact
        assert [f.exec_id for f in fills] == ["x_ledger_race"]  # ledgered, not just latched
        assert book.cash_balance == 10000.0 - 1.15  # commission debited in-transaction
        assert new_closes == []  # unknown size — still no close staged
        assert await _audits(session_maker, "COMMISSION_DEBITED")

        # Idempotence: rerun the same broker/session — the fill is now
        # visible to BOTH the top-of-run sync sweep AND Layer A's re-query
        # (Layer A itself never re-reaches the cancel loop: the PARTIAL
        # tp_row trips CLOSE_SKIPPED_PARTIAL_TP first). exec_id dedupe in
        # _backfill_missed_fills must hold either way — no double FillModel
        # row, no double commission debit.
        await _run(session_maker, broker)
        async with session_maker() as session:
            fills_after_rerun = (
                (await session.execute(select(FillModel).filter_by(order_id="o_ledger_tp"))).scalars().all()
            )
            book_after_rerun = await session.get(BookModel, "B01")
        assert len(fills_after_rerun) == 1  # no double-ledger
        assert book_after_rerun.cash_balance == 10000.0 - 1.15  # no double-debit

    @pytest.mark.asyncio
    async def test_unknown_ref_with_fills_latches_partial_instead_of_terminalizing(self, session_maker):
        # Audit II R3 (#470, fix-attacker F4): a GTC order that partially
        # fills Monday and falls out of Tuesday's reqCompletedOrders window
        # reads UNKNOWN — the sync's UNKNOWN branch used to terminalize it
        # with no fills check, the one route around the PARTIAL latch that
        # left no halt and no human in the loop.
        async with session_maker() as session:
            session.add(_order("o_unkf", "SUBMITTED", "basis:B01:o_unkf:open"))
            session.add(
                FillModel(
                    exec_id="x_unkf_1",
                    order_id="o_unkf",
                    book_id="B01",
                    con_id=1,
                    side="SLD",
                    quantity=1.0,
                    price=1.20,
                    commission=1.1,
                    fill_time="2026-08-20T13:31:00+00:00",
                )
            )
            await session.commit()
        broker = FakeBroker()  # ref absent from ref_states → UNKNOWN verdict
        await _run(session_maker, broker)
        async with session_maker() as session:
            row = await session.get(OrderModel, "o_unkf")
            control = await session.get(TradingControlModel, "B01")
        assert row.status == "PARTIAL"  # latched, not buried as CANCELLED
        assert control.state == "HALT_ENTRIES"
        assert await _audits(session_maker, "PARTIAL_FILL")
        assert not await _audits(session_maker, "ORDER_LOST_AT_BROKER")
        # 1 of 2 intended units filled — this is NOT the full-fill case.
        assert not await _audits(session_maker, "PARTIAL_LATCH_FULL_FILL")

    @pytest.mark.asyncio
    async def test_full_fill_with_wrong_verdict_is_marked_for_the_operator(self, session_maker):
        # Audit II R3 (#470, fix-attacker F3): with #406 a fully-filled entry
        # whose completed-orders verdict was wrongly non-Filled dead-ends in
        # the PARTIAL latch with no in-band recovery — no position exists to
        # externally close. The marker tells the operator which case this is.
        async with session_maker() as session:
            session.add(_order("o_ffvd", "SUBMITTED", "basis:B01:o_ffvd:open"))
            for i, side in enumerate(("SLD", "BOT")):  # both legs, full quantity
                session.add(
                    FillModel(
                        exec_id=f"x_ffvd_{i}",
                        order_id="o_ffvd",
                        book_id="B01",
                        con_id=i + 1,
                        side=side,
                        quantity=1.0,
                        price=1.20,
                        commission=1.1,
                        fill_time="2026-08-20T13:31:00+00:00",
                    )
                )
            await session.commit()
        broker = FakeBroker()
        broker.ref_states["basis:B01:o_ffvd:open"] = RefState.CANCELLED  # wrong verdict, fills say otherwise
        await _run(session_maker, broker)
        async with session_maker() as session:
            row = await session.get(OrderModel, "o_ffvd")
        assert row.status == "PARTIAL"
        (marker,) = await _audits(session_maker, "PARTIAL_LATCH_FULL_FILL")
        assert marker.payload["filled_units"] == 2.0
        assert marker.payload["intended_units"] == 2

    @pytest.mark.asyncio
    async def test_resting_order_with_fills_latches_and_blocks_expiry_settlement(self, session_maker):
        # Audit II R4 (#531 F1): a partially-filled order STILL RESTING for
        # its remainder reads OPEN — the one verdict arm with no fills check.
        # On an expiry night _settle_expired then saw no PARTIAL row and
        # booked a FULL-size settlement over contracts the broker traded.
        expiry = (market_today() - datetime.timedelta(days=1)).isoformat()
        async with session_maker() as session:
            pos = _expired_pos("pos_of", expiry)  # fresh mark by default
            session.add(pos)
            tp = _order("o_of_tp", "SUBMITTED", "basis:B01:o_of:open:tp")
            tp.action = "CLOSE"
            tp.position_id = "pos_of"
            tp.encumbered_risk = 0.0
            session.add(tp)
            session.add(
                FillModel(
                    exec_id="x_of_1",
                    order_id="o_of_tp",
                    book_id="B01",
                    con_id=1,
                    side="BOT",
                    quantity=1.0,
                    price=0.30,
                    commission=1.1,
                    fill_time="2026-08-20T13:31:00+00:00",
                )
            )
            await session.commit()
        broker = FakeBroker()
        broker.ref_states["basis:B01:o_of:open:tp"] = RefState.OPEN  # resting for the remainder
        await _run(session_maker, broker)
        async with session_maker() as session:
            row = await session.get(OrderModel, "o_of_tp")
            pos2 = await session.get(PositionModel, "pos_of")
            book = await session.get(BookModel, "B01")
            control = await session.get(TradingControlModel, "B01")
        assert row.status == "PARTIAL"  # latched, not left SUBMITTED
        assert pos2.status == "OPEN"  # NOT settled at full size
        assert book.cash_balance == 10000.0  # no fabricated settlement cash
        assert control.state == "HALT_ENTRIES"
        assert await _audits(session_maker, "EXPIRY_SETTLEMENT_BLOCKED_PARTIAL")

    @pytest.mark.asyncio
    async def test_staged_unknown_with_fills_latches_instead_of_expiring_the_intent(self, session_maker):
        # Audit II R4 (#531 F3): "crash before submission" is only a
        # hypothesis — a crash AFTER placement leaves STAGED too, and a
        # feed blip can read the placed order UNKNOWN. Fills are the tell.
        async with session_maker() as session:
            order = _order("o_su", "STAGED", "basis:B01:o_su:open")
            session.add(order)
            session.add(
                FillModel(
                    exec_id="x_su_1",
                    order_id="o_su",
                    book_id="B01",
                    con_id=1,
                    side="SLD",
                    quantity=1.0,
                    price=1.20,
                    commission=1.1,
                    fill_time="2026-08-20T13:31:00+00:00",
                )
            )
            await session.commit()
        broker = FakeBroker()  # ref absent → UNKNOWN
        summary = await _run(session_maker, broker)
        async with session_maker() as session:
            row = await session.get(OrderModel, "o_su")
        assert row.status == "PARTIAL"  # latched, not INTENT_EXPIRED over fills
        assert "basis:B01:o_su:open" not in summary.intents_expired
        assert await _audits(session_maker, "PARTIAL_FILL")

    @pytest.mark.asyncio
    async def test_tp_that_fully_filled_during_cancel_gets_the_disagreement_marker(self, session_maker):
        # Audit II R4 (#531 F4): a TP that FULLY filled during the cancel
        # race is a healthy exit wearing the latch — Layer A now routes
        # through the shared _latch_partial, so the operator gets the
        # full-fill breadcrumb instead of a lockout labeled "partial".
        pos = _expired_pos("pos_ftp", (market_today() + datetime.timedelta(days=90)).isoformat(), value=0.30)
        pos.last_priced_at = datetime.datetime.now(datetime.UTC).isoformat()
        pos.current_value_per_share = 0.30  # P1 profit target → cancel-first
        tp = _order("o_ftp_tp", "SUBMITTED", "basis:B01:o_ftp:open:tp")
        tp.action = "CLOSE"
        tp.position_id = "pos_ftp"
        tp.encumbered_risk = 0.0
        async with session_maker() as session:
            session.add(pos)
            session.add(tp)
            await session.commit()

        class FullFillRacingBroker(FakeBroker):
            def cancel_by_ref(self, ref):
                result = super().cancel_by_ref(ref)
                for i, side in enumerate(("BOT", "SLD")):  # both legs, full quantity
                    self.execution_rows.append(
                        FillInfo(
                            exec_id=f"x_ftp_{i}",
                            con_id=i + 1,
                            side=side,
                            quantity=1.0,
                            price=0.30,
                            order_ref=ref,
                            commission=None,
                            exec_time="2024-01-01T00:00:00+00:00",
                        )
                    )
                return result

        broker = FullFillRacingBroker()
        occ = f"XSP{market_today() + datetime.timedelta(days=90):%y%m%d}P00610000"
        broker.position_rows = [
            LegPosition(con_id=1, symbol="XSP", sec_type="OPT", position=-1.0, avg_cost=0, occ_symbol=occ)
        ]
        broker.ref_states["basis:B01:o_ftp:open:tp"] = RefState.OPEN
        await _run(session_maker, broker)
        async with session_maker() as session:
            tp_after = await session.get(OrderModel, "o_ftp_tp")
        assert tp_after.status == "PARTIAL"
        (marker,) = await _audits(session_maker, "PARTIAL_LATCH_FULL_FILL")
        assert marker.payload["filled_units"] == 2.0

    @pytest.mark.asyncio
    async def test_position_inherits_the_orders_decision_time_config_hash(self, session_maker):
        # #534 (Audit II R4): the position's era fingerprint is the hash the
        # ORDER was decided under, not whatever the book carries at
        # fill-sync time — a seed-sync between stage and fill (any process
        # start runs init_db) must not re-attribute the trade.
        async with session_maker() as session:
            order = _order("o_hash", "SUBMITTED", "basis:B01:o_hash:open")
            order.config_hash = "decided123"  # stamped at stage time
            session.add(order)
            await session.commit()
        broker = FakeBroker()
        broker.ref_states["basis:B01:o_hash:open"] = RefState.FILLED
        broker.position_rows = [
            LegPosition(
                con_id=1, symbol="XSP", sec_type="OPT", position=-1.0, avg_cost=0, occ_symbol="XSP261218P00610000"
            ),
            LegPosition(
                con_id=2, symbol="XSP", sec_type="OPT", position=1.0, avg_cost=0, occ_symbol="XSP261218P00605000"
            ),
        ]
        await _run(session_maker, broker)
        async with session_maker() as session:
            pos = await session.get(PositionModel, "pos_o_hash")
            book = await session.get(BookModel, "B01")
        assert pos is not None
        assert pos.config_hash == "decided123"
        assert pos.config_hash != book.config_hash  # NOT the fill-time book hash

    @pytest.mark.asyncio
    async def test_staged_but_resting_order_is_promoted_to_submitted(self, session_maker):
        # Audit II R3 (#481 F10): a crash between placeOrder and the
        # SUBMITTED commit leaves a genuinely-resting order STAGED. The
        # pending skip already prevents duplicates, but the rung counter
        # (#420) never counts it and its fill lands with a null
        # analysis timestamp. Promote with a best-effort stamp.
        async with session_maker() as session:
            order = _order("o_rest", "STAGED", "basis:B01:o_rest:open")
            order.submitted_at = None  # the crash beat the stamp
            session.add(order)
            await session.commit()
        broker = FakeBroker()
        broker.ref_states["basis:B01:o_rest:open"] = RefState.OPEN  # genuinely resting
        await _run(session_maker, broker)
        async with session_maker() as session:
            row = await session.get(OrderModel, "o_rest")
        assert row.status == "SUBMITTED"
        assert row.submitted_at is not None  # best-effort, no longer null for analysis
        assert await _audits(session_maker, "STAGED_ORDER_FOUND_RESTING")

    @pytest.mark.asyncio
    async def test_replayed_entry_fill_is_audited_not_silent(self, session_maker):
        # Audit II R3 (#481 F11): the idempotent replay (position already
        # exists from a run that crashed before the FILLED commit) correctly
        # moves no cash and mints no duplicate — but it used to leave no
        # audit trace at all.
        async with session_maker() as session:
            order = _order("o_replay", "SUBMITTED", "basis:B01:o_replay:open")
            session.add(order)
            pos = _expired_pos("pos_o_replay", (market_today() + datetime.timedelta(days=90)).isoformat())
            pos.last_priced_at = datetime.datetime.now(datetime.UTC).isoformat()
            session.add(pos)
            book_cash_before = 10000.0
            await session.commit()
        broker = FakeBroker()
        broker.ref_states["basis:B01:o_replay:open"] = RefState.FILLED
        occ = f"XSP{market_today() + datetime.timedelta(days=90):%y%m%d}P00610000"
        broker.position_rows = [
            LegPosition(con_id=1, symbol="XSP", sec_type="OPT", position=-1.0, avg_cost=0, occ_symbol=occ)
        ]
        await _run(session_maker, broker)
        async with session_maker() as session:
            row = await session.get(OrderModel, "o_replay")
            book = await session.get(BookModel, "B01")
        assert row.status == "FILLED"
        assert book.cash_balance == book_cash_before  # replay books nothing twice
        (event,) = await _audits(session_maker, "ENTRY_FILL_REPLAYED")
        assert event.payload["position_id"] == "pos_o_replay"

    @pytest.mark.asyncio
    async def test_p1_profit_target_gets_closing_sell_combo(self, session_maker):
        async with session_maker() as session:
            session.add(
                PositionModel(
                    id="pos_p1",
                    underlying="XSP",
                    strategy_type="BULL_PUT_SPREAD",
                    execution_mode="PAPER",
                    legs=[
                        {
                            "option_type": "PUT",
                            "direction": "SHORT",
                            "strike": 610.0,
                            "expiration": "2026-12-18",
                            "delta": -0.3,
                            "theta": 0.02,
                            "vega": 0.1,
                            "gamma": 0.01,
                        },
                        {
                            "option_type": "PUT",
                            "direction": "LONG",
                            "strike": 605.0,
                            "expiration": "2026-12-18",
                            "delta": -0.15,
                            "theta": 0.01,
                            "vega": 0.05,
                            "gamma": 0.01,
                        },
                    ],
                    entry_date="2026-08-01",
                    expiration_date="2026-12-18",
                    entry_premium=2.0,
                    premium_direction="CREDIT",
                    current_value_per_share=1.0,  # 50% of max profit → P1 CLOSE NOW
                    contracts=1,
                    max_profit=2.0,
                    max_loss=3.0,
                    notes="",
                    rolls=0,
                    status="OPEN",
                    journal={
                        "core_thesis_rationale": "t",
                        "structural_invalidation": "t",
                        "expected_underlying_move_pct": 1.0,
                        "pre_trade_emotional_state": "Calm",
                        "pre_trade_confidence_rating": 3,
                    },
                    last_priced_at=datetime.datetime.now(datetime.UTC).isoformat(),  # fresh mark (#280)
                    book_id="B01",
                )
            )
            await session.commit()
        broker = FakeBroker()
        broker.position_rows = [
            LegPosition(
                con_id=1, symbol="XSP", sec_type="OPT", position=-1.0, avg_cost=0, occ_symbol="XSP261218P00610000"
            ),
            LegPosition(
                con_id=2, symbol="XSP", sec_type="OPT", position=1.0, avg_cost=0, occ_symbol="XSP261218P00605000"
            ),
        ]
        summary = await _run(session_maker, broker)
        assert summary.closes_placed
        (spread, ref) = broker.closed[0]
        assert ref.endswith(":close")
        assert spread.net_limit_price == -1.0  # pay the buy-back cost, rung 0 = mid
        # The closing bag mirrors the entry bag; the SELL order action reverses it
        actions = {occ: action for occ, action, _ in spread.legs}
        assert actions["XSP261218P00610000"] == "SELL"
        assert actions["XSP261218P00605000"] == "BUY"
        async with session_maker() as session:
            close_orders = (await session.execute(select(OrderModel).filter_by(action="CLOSE"))).scalars().all()
        # Entries placed tonight each carry a :tp child row (#258) — the
        # manual Layer A close is the only non-TP close.
        close_orders = [o for o in close_orders if not o.order_ref.endswith(":tp")]
        assert len(close_orders) == 1
        assert close_orders[0].status == "SUBMITTED"
        assert close_orders[0].encumbered_risk == 0.0


class TestPortfolioProvenance:
    def test_scan_nav_is_the_books_basis_not_the_manual_lanes(self):
        # #860: account.total_nav in the stored config is the MANUAL lane's
        # capital; a book's scan gates must divide by the book's own basis,
        # or editing the manual-lane number rescales every book's caps.
        from backend.book_gates import Envelope

        model = PortfolioConfigModel(
            id=1,
            account=SEED_PORTFOLIO_CONFIG["account"],
            risk_profile=SEED_PORTFOLIO_CONFIG["risk_profile"],
            portfolio_greek_limits=SEED_PORTFOLIO_CONFIG["portfolio_greek_limits"],
        )
        cfg = executor_mod._book_scan_config(model, Envelope(basis=25_000.0))
        assert cfg.account.total_nav == 25_000.0

    @pytest.mark.asyncio
    async def test_run_persists_broker_net_liquidation_snapshot(self, session_maker):
        broker = FakeBroker()
        await _run(session_maker, broker)
        async with session_maker() as session:
            row = await session.get(BrokerSnapshotModel, 1)
        assert row is not None
        assert row.net_liquidation == 1_000_123.45
        assert row.captured_at

    @pytest.mark.asyncio
    async def test_run_survives_a_broker_without_the_telemetry_method(self, session_maker):
        broker = FakeBroker()
        broker.account_net_liquidation = None  # simulate a broker lacking the capability
        summary = await _run(session_maker, broker)
        assert summary.broker_ok is True
        async with session_maker() as session:
            assert (await session.get(BrokerSnapshotModel, 1)) is None


# ---------------------------------------------------------------------------
# #1088: a RETIRED book opens no new risk, but what it holds runs off exactly
# as before. Fail-closed side first (no entry, no roll), then the run-off side
# (exits, reconciliation, flatten).
# ---------------------------------------------------------------------------


async def _retire(maker, *book_ids: str) -> None:
    from backend.states import BOOK_RETIRED_STATUS

    async with maker() as session:
        for book_id in book_ids:
            (await session.get(BookModel, book_id)).status = BOOK_RETIRED_STATUS
        await session.commit()


def _leg_at_broker(expiry: datetime.date) -> LegPosition:
    return LegPosition(
        con_id=1, symbol="XSP", sec_type="OPT", position=-1.0, avg_cost=0, occ_symbol=f"XSP{expiry:%y%m%d}P00610000"
    )


class TestRetiredBookRunsOff:
    @pytest.mark.asyncio
    async def test_retired_book_stages_no_entry_while_its_entry_twins_do(self, session_maker):
        # B15/B17/B26/B28/B31 differ from B01 only on the EXIT side, so their
        # entry candidates are B01's. One of them placing proves the candidate
        # qualified tonight; B01, retired, must still place nothing.
        await _retire(session_maker, "B01")
        broker = FakeBroker()
        with _no_collisions():
            summary = await _run(session_maker, broker)
        async with session_maker() as session:
            opens = (await session.execute(select(OrderModel).filter_by(action="OPEN"))).scalars().all()
        assert not [o for o in opens if o.book_id == "B01"]
        assert not [ref for _, ref, _ in broker.placed if ref.startswith("basis:B01:")]
        assert not [ref for ref in summary.entries_placed if ref.startswith("basis:B01:")]
        assert {o.book_id for o in opens} & {"B15", "B17", "B26", "B28", "B31"}

    @pytest.mark.asyncio
    async def test_retired_book_time_exit_closes_but_never_rolls(self, session_maker):
        # B31's roll opens a NEW position, so a retired B31 closes its losing
        # time-exit position and skips the roll — before ROLL_STAGED, so a
        # resting close can't re-stage and re-block a roll every evening.
        await _retire(session_maker, "B31")
        expiry = market_today() + datetime.timedelta(days=12)
        async with session_maker() as session:
            session.add(_roll_pos("pos_retired_roll", expiry, current_value=2.6))  # loser
            await session.commit()
        broker = FakeBroker()
        broker.position_rows = [_roll_leg_at_broker(expiry)]
        summary = await _run(session_maker, broker)
        # Reconciliation still expects the retired book's legs: no false drift.
        assert summary.reconciliation == "CLEAN"
        assert any("B31" in ref and ref.endswith(":close") for ref in summary.closes_placed)
        assert not [ref for _, ref, _ in broker.placed if ref.startswith("basis:B31:")]
        assert not await _audits(session_maker, "ROLL_STAGED")
        (skip,) = await _audits(session_maker, "ROLL_SKIPPED")
        assert skip.payload["position_id"] == "pos_retired_roll"
        assert "RETIRED" in skip.payload["reason"]

    @pytest.mark.asyncio
    async def test_retired_book_profit_target_still_closes(self, session_maker):
        # B12 retires holding open positions; they exit on their own rules.
        await _retire(session_maker, "B12")
        far = market_today() + datetime.timedelta(days=90)
        pos = _expired_pos("pos_b12_pt", far.isoformat(), value=0.30)  # 75% of a 1.20 credit kept
        pos.book_id = "B12"
        async with session_maker() as session:
            session.add(pos)
            await session.commit()
        broker = FakeBroker()
        broker.position_rows = [_leg_at_broker(far)]
        summary = await _run(session_maker, broker)
        assert summary.reconciliation == "CLEAN"
        async with session_maker() as session:
            closes = (
                (await session.execute(select(OrderModel).filter_by(position_id="pos_b12_pt", action="CLOSE")))
                .scalars()
                .all()
            )
            b12_opens = (
                (await session.execute(select(OrderModel).filter_by(book_id="B12", action="OPEN"))).scalars().all()
            )
        assert len(closes) == 1
        assert b12_opens == []

    @pytest.mark.asyncio
    async def test_flatten_still_covers_a_retired_book(self, session_maker):
        await _retire(session_maker, "B12")
        far = market_today() + datetime.timedelta(days=90)
        pos = _expired_pos("pos_b12_flat", far.isoformat(), value=1.15)  # no P1 of its own
        pos.book_id = "B12"
        async with session_maker() as session:
            session.add(pos)
            (await session.get(TradingControlModel, "B12")).state = "FLATTEN_REQUESTED"
            await session.commit()
        broker = FakeBroker()
        broker.position_rows = [_leg_at_broker(far)]
        await _run(session_maker, broker)
        async with session_maker() as session:
            (close,) = (
                (await session.execute(select(OrderModel).filter_by(position_id="pos_b12_flat", action="CLOSE")))
                .scalars()
                .all()
            )
        assert close.combo_legs["exit_trigger"] == "MANUAL"
