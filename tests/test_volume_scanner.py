import json
import tempfile
import unittest
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from app.config import DEFAULT_UNIVERSE, MARKET_INDEX_SYMBOLS, Settings, Thresholds, load_settings
from app.discord import DiscordNotifier
from app.levels import add_level_context, crossed_round_number, premarket_range
from app.market_hours import is_market_open, is_premarket, market_session_close
from app.models import Candle, MovementFeatures, Severity, StockSnapshot, VolumeAlert
from app.outcomes import AlertOutcomeStore
from app.profiles import build_intraday_fallback_profile, build_profile, minute_index
from app.quality import delivery_decision
from app.rules import evaluate, evaluate_lanes
from app.scanner import VolumeScanner, alert_batches
from app.sectors import SECTOR_BENCHMARKS, add_sector_context, context_symbols
from app.state import AlertState, CandidateBook, RollingStockState

from app.schwab import SchwabClient

TZ = ZoneInfo("America/New_York")


def historical_candles(days=20):
    output = []
    start = date(2026, 8, 3)
    for day_offset in range(days):
        day = start + timedelta(days=day_offset)
        if day.weekday() >= 5:
            continue
        price = 300 + day_offset
        for minute in range(20):
            stamp = datetime(day.year, day.month, day.day, 9, 30, tzinfo=TZ) + timedelta(minutes=minute)
            output.append(Candle(stamp, price, price + 0.3, price - 0.2, price + 0.1, 100_000 if minute < 5 else 20_000))
            price += 0.1
    return output


class VolumeScannerTests(unittest.TestCase):
    def setUp(self):
        self.today = date(2026, 9, 18)
        self.profile = build_profile("COIN", historical_candles(), 10, self.today)

    def test_market_calendar_closes_for_thanksgiving(self):
        thanksgiving = datetime(2026, 11, 26, 10, 0, tzinfo=TZ)
        self.assertIsNone(market_session_close(thanksgiving.date()))
        self.assertFalse(is_premarket(now=thanksgiving.replace(hour=8)))
        self.assertFalse(is_market_open(now=thanksgiving))

    def test_market_calendar_honors_black_friday_early_close(self):
        before_close = datetime(2026, 11, 27, 12, 59, tzinfo=TZ)
        at_close = datetime(2026, 11, 27, 13, 0, tzinfo=TZ)
        self.assertEqual(market_session_close(before_close.date()), time(13, 0))
        self.assertTrue(is_market_open(now=before_close))
        self.assertFalse(is_market_open(now=at_close))

    def test_market_calendar_honors_christmas_eve_early_close(self):
        self.assertEqual(market_session_close(date(2026, 12, 24)), time(13, 0))

    def test_market_calendar_keeps_normal_session_hours(self):
        normal = datetime(2026, 11, 30, 15, 59, tzinfo=TZ)
        self.assertEqual(market_session_close(normal.date()), time(16, 0))
        self.assertTrue(is_market_open(now=normal))
        self.assertFalse(is_market_open(now=normal.replace(hour=16, minute=0)))

    def test_profile_accounts_for_heavy_open(self):
        first_five = self.profile.expected_window(4)
        later_five = self.profile.expected_window(14)
        self.assertGreater(first_five, later_five * 4)

    def test_new_listing_fallback_is_self_relative(self):
        stamp = datetime(2026, 10, 2, 10, 0, 30, tzinfo=TZ)
        snapshot = StockSnapshot("SPCX", 155, 20_000_000, stamp, 150, None, 156, 149)

        profile = build_intraday_fallback_profile(snapshot)
        idx = minute_index(stamp)

        self.assertEqual(profile.sessions, 0)
        self.assertEqual(profile.as_of, "intraday-fallback")
        self.assertGreaterEqual(profile.atr14, snapshot.price * .03)
        self.assertAlmostEqual(snapshot.volume / profile.expected_cumulative(idx, .5), 1.0)

    def test_spcx_opening_trend_alerts_without_historical_sessions(self):
        prices = [
            150.10, 150.6787, 151.7328, 151.23, 151.25,
            151.965, 151.89, 151.8541, 151.84, 152.045,
            152.18, 152.63, 153.055, 153.20, 153.4499,
        ]
        rolling = RollingStockState()
        thresholds = Thresholds()

        with tempfile.TemporaryDirectory() as directory:
            book = CandidateBook(f"{directory}/candidates.json")
            ready = []
            high = 0.0
            low = float("inf")
            for offset, price in enumerate(prices):
                stamp = datetime(2026, 10, 2, 9, 30, tzinfo=TZ) + timedelta(minutes=offset)
                high = max(high, price)
                low = min(low, price)
                snapshot = StockSnapshot(
                    "SPCX", price, 2_000_000 + offset * 1_000_000, stamp,
                    prices[0], 148.30, high, low,
                )
                profile = build_intraday_fallback_profile(snapshot)
                features = rolling.features(snapshot, profile)
                proposals = evaluate_lanes(snapshot, profile, features, thresholds)
                ready.extend(book.observe(snapshot, proposals, features, profile.atr14, thresholds))
                rolling.record(snapshot)

        self.assertTrue(ready)
        self.assertLessEqual(ready[0].snapshot.timestamp.time(), datetime(2026, 10, 2, 9, 44).time())

    def test_true_time_of_day_rvol(self):
        stamp = datetime(2026, 9, 18, 9, 34, 59, tzinfo=TZ)
        normal = self.profile.expected_cumulative(4, 59 / 60)
        snapshot = StockSnapshot("COIN", 307, int(normal * 3), stamp, 300, 299, 308, 299)
        alert = evaluate(snapshot, self.profile, int(self.profile.expected_window(4) * 3), 1.0, Thresholds(min_5m_dollar_volume=1))
        self.assertIsNotNone(alert)
        self.assertAlmostEqual(alert.tod_rvol, 3.0, places=1)
        self.assertEqual(alert.setup, "OPENING DRIVE")

    def test_high_priced_opening_drive_is_not_filtered_out(self):
        stamp = datetime(2026, 9, 22, 9, 34, 59, tzinfo=TZ)
        normal = self.profile.expected_cumulative(4, 59 / 60)
        snapshot = StockSnapshot("SNDK", 1_800, int(normal * 3), stamp, 1_750, 1_740, 1_805, 1_750)
        alert = evaluate(snapshot, self.profile, int(self.profile.expected_window(4) * 3), 1.0, Thresholds(min_5m_dollar_volume=1))
        self.assertIsNotNone(alert)
        self.assertEqual(alert.setup, "OPENING DRIVE")

    def test_skhy_is_in_default_universe(self):
        self.assertIn("SKHY", DEFAULT_UNIVERSE)

    def test_spcx_is_in_default_universe(self):
        self.assertIn("SPCX", DEFAULT_UNIVERSE)

    def test_spx_is_in_default_universe(self):
        self.assertIn("SPX", DEFAULT_UNIVERSE)

    def test_dis_is_in_default_universe_with_communication_sector_context(self):
        self.assertIn("DIS", DEFAULT_UNIVERSE)
        self.assertEqual(SECTOR_BENCHMARKS["DIS"], "XLC")

    def test_ant_is_in_default_universe_with_technology_sector_context(self):
        self.assertIn("ANT", DEFAULT_UNIVERSE)
        self.assertEqual(SECTOR_BENCHMARKS["ANT"], "XLK")

    def test_requested_movers_are_in_default_universe_with_sector_context(self):
        self.assertTrue({"CRWV", "APP", "RKLB", "ASTS", "BABA"}.issubset(DEFAULT_UNIVERSE))
        self.assertEqual(SECTOR_BENCHMARKS["CRWV"], "XLK")
        self.assertEqual(SECTOR_BENCHMARKS["APP"], "XLC")
        self.assertEqual(SECTOR_BENCHMARKS["ASTS"], "XLC")
        self.assertEqual(SECTOR_BENCHMARKS["RKLB"], "XLI")
        self.assertEqual(SECTOR_BENCHMARKS["BABA"], "KWEB")

    def test_market_index_route_covers_only_primary_trading_products(self):
        self.assertEqual(MARKET_INDEX_SYMBOLS, {"SPY", "SPX", "IWM", "QQQ"})

    def test_spx_quote_uses_index_price_and_spy_share_volume(self):
        now = datetime(2026, 10, 8, 10, 0, tzinfo=TZ)
        with tempfile.TemporaryDirectory() as directory, patch.dict("os.environ", {}, clear=True):
            client = SchwabClient(Settings(data_dir=directory))
            client.get = Mock(return_value={
                "$SPX": {"quote": {"lastPrice": 7800, "regularMarketOpenPrice": 7790,
                                    "regularMarketPreviousClose": 7780, "regularMarketDayHigh": 7805,
                                    "regularMarketDayLow": 7775}},
                "SPY": {"quote": {"lastPrice": 780, "regularMarketTotalVolume": 1_500_000}},
            })
            snapshots = client.stock_snapshots(["SPX"])

        self.assertEqual(len(snapshots), 1)
        self.assertEqual((snapshots[0].price, snapshots[0].volume), (7800, 1_500_000))
        self.assertEqual((snapshots[0].volume_source, snapshots[0].volume_price), ("SPY", 780))
        self.assertIn("$SPX", client.get.call_args.args[1]["symbols"])
        self.assertIn("SPY", client.get.call_args.args[1]["symbols"])

    def test_spx_quote_skips_when_spy_proxy_missing(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict("os.environ", {}, clear=True):
            client = SchwabClient(Settings(data_dir=directory))
            client.get = Mock(return_value={"$SPX": {"quote": {"lastPrice": 7800}}})
            self.assertEqual(client.stock_snapshots(["SPX"]), [])

    def test_spx_history_aligns_index_prices_with_spy_volume(self):
        stamp = datetime(2026, 10, 8, 10, 0, tzinfo=TZ)
        epoch = int(stamp.timestamp() * 1000)
        with tempfile.TemporaryDirectory() as directory, patch.dict("os.environ", {}, clear=True):
            client = SchwabClient(Settings(data_dir=directory))
            client.get = Mock(side_effect=[
                {"candles": [{"datetime": epoch, "open": 7790, "high": 7801, "low": 7789,
                              "close": 7800, "volume": 0}]},
                {"candles": [{"datetime": epoch, "open": 779, "high": 780.2, "low": 778.8,
                              "close": 780, "volume": 120_000}]},
            ])
            candles = client.price_history("SPX")

        self.assertEqual((candles[0].close, candles[0].volume), (7800, 120_000))
        self.assertEqual([call.args[1]["symbol"] for call in client.get.call_args_list], ["$SPX", "SPY"])

    def test_spx_dollar_liquidity_uses_spy_price(self):
        stamp = datetime(2026, 9, 18, 9, 34, 59, tzinfo=TZ)
        normal = self.profile.expected_cumulative(4, 59 / 60)
        snapshot = StockSnapshot("SPX", 7800, int(normal * 3), stamp, 7780, 7770, 7810, 7770,
                                 "SPY", 780)
        alert = evaluate(snapshot, self.profile, 100_000, 1.0, Thresholds(min_5m_dollar_volume=1))

        self.assertIsNotNone(alert)
        self.assertEqual(alert.dollar_volume_5m, 78_000_000)
        fields = DiscordNotifier("").embed(alert)["fields"]
        self.assertIn("SPY shares", next(field["value"] for field in fields if field["name"] == "Volume Source"))

    def test_only_googl_share_class_is_in_default_universe(self):
        self.assertIn("GOOGL", DEFAULT_UNIVERSE)
        self.assertNotIn("GOOG", DEFAULT_UNIVERSE)

    def test_selected_bank_names_in_default_universe(self):
        self.assertTrue({"JPM", "BAC"}.issubset(DEFAULT_UNIVERSE))
        self.assertTrue({"C", "GS", "MS", "SCHW", "AXP"}.isdisjoint(DEFAULT_UNIVERSE))

    def test_global_notification_interval_is_disabled(self):
        stamp = datetime(2026, 9, 22, 10, 0, tzinfo=TZ)
        state = AlertState("/path/that/does/not/exist")
        interval = Settings().min_alert_interval_seconds
        self.assertEqual(interval, 0)
        self.assertTrue(state.notification_ready(stamp, interval))
        state.sent["COIN"] = {"sent_at": stamp.timestamp(), "severity": "HIGH"}
        self.assertTrue(state.notification_ready(stamp, interval))

    def test_alert_batch_is_unlimited_by_default(self):
        self.assertEqual(Settings().max_alerts_per_scan, 0)

    def test_large_cap_sector_benchmarks_are_available_as_context(self):
        self.assertEqual(SECTOR_BENCHMARKS["MU"], "SOXX")
        self.assertEqual(SECTOR_BENCHMARKS["WDC"], "SOXX")
        self.assertEqual(SECTOR_BENCHMARKS["SNDK"], "SOXX")
        self.assertEqual(SECTOR_BENCHMARKS["GEV"], "XLI")
        self.assertEqual(SECTOR_BENCHMARKS["BE"], "ICLN")
        self.assertEqual(SECTOR_BENCHMARKS["FCEL"], "ICLN")
        self.assertTrue({"SPY", "SOXX", "XLE", "XLI", "ICLN"}.issubset(context_symbols()))

    def test_selected_clean_energy_and_power_names_are_in_default_universe(self):
        self.assertTrue({
            "BE", "GEV", "FCEL", "ENPH", "FSLR",
        }.issubset(DEFAULT_UNIVERSE))

    def test_isrg_and_nrg_are_removed_from_default_universe(self):
        self.assertTrue({"ISRG", "NRG"}.isdisjoint(DEFAULT_UNIVERSE))

    def test_requested_symbols_are_removed_from_default_universe(self):
        self.assertTrue({
            "ANET", "ASML", "CAT", "CMG", "DE", "DIA", "EOSE", "FLNC", "GOOG",
            "LMT", "LOW", "LRCX", "LULU", "MA", "MDB", "MSTR", "MTUM", "PLUG",
            "RBLX", "REGN", "RUN", "SMH", "SOXX", "TGT", "UNH", "UPST", "V",
            "XLE", "XLF", "XLK",
        }.isdisjoint(DEFAULT_UNIVERSE))
        self.assertIn("COIN", DEFAULT_UNIVERSE)
        self.assertIn("GOOGL", DEFAULT_UNIVERSE)

    def test_sector_leadership_boosts_priority_without_filtering(self):
        stamp = datetime(2026, 10, 6, 10, 0, tzinfo=TZ)
        snapshot = StockSnapshot("MU", 205, 5_000_000, stamp, 200, 199, 205, 199)
        alert = VolumeAlert(
            snapshot, Severity.HIGH, "BULLISH", "DIRECTIONAL EXPANSION", (),
            1.8, 2.1, 400_000, 82_000_000, .80, 3.0, .20, .30, .40,
            lane="DIRECTIONAL_EXPANSION", score=80,
        )

        enriched = add_sector_context(alert, .80, .45, .20, .10)

        self.assertEqual(enriched.sector_symbol, "SOXX")
        self.assertEqual(enriched.sector_context, "SECTOR LEADING / STOCK LEADING")
        self.assertEqual(enriched.score, 99)
        self.assertAlmostEqual(enriched.sector_relative_spy_5m_pct, .25)

    def test_sector_divergence_does_not_remove_a_valid_alert(self):
        stamp = datetime(2026, 10, 6, 10, 0, tzinfo=TZ)
        snapshot = StockSnapshot("MU", 205, 5_000_000, stamp, 200, 199, 205, 199)
        alert = VolumeAlert(
            snapshot, Severity.HIGH, "BULLISH", "DIRECTIONAL EXPANSION", (),
            1.8, 2.1, 400_000, 82_000_000, .80, 3.0, .20, .30, .40,
            lane="DIRECTIONAL_EXPANSION", score=80,
        )

        enriched = add_sector_context(alert, .80, -.20, .10, .10)

        self.assertEqual(enriched.sector_context, "SECTOR DIVERGENCE / STOCK LEADING")
        self.assertEqual(enriched.score, 84)

    def test_discord_shows_sector_context_only_when_available(self):
        stamp = datetime(2026, 10, 6, 10, 0, tzinfo=TZ)
        snapshot = StockSnapshot("MU", 205, 5_000_000, stamp, 200, 199, 205, 199)
        alert = VolumeAlert(
            snapshot, Severity.HIGH, "BULLISH", "DIRECTIONAL EXPANSION", (),
            1.8, 2.1, 400_000, 82_000_000, .80, 3.0, .20, .30, .40,
            sector_symbol="SOXX", sector_relative_spy_5m_pct=.25,
            sector_context="SECTOR LEADING",
        )

        names = {item["name"] for item in DiscordNotifier("").payload(alert)["embeds"][0]["fields"]}

        self.assertIn("Sector Context", names)

    def test_key_level_confluence_boosts_but_does_not_create_alert(self):
        stamp = datetime(2026, 10, 6, 10, 0, tzinfo=TZ)
        snapshot = StockSnapshot("MU", 205.25, 5_000_000, stamp, 201, 199, 205.25, 200)
        profile = replace(
            self.profile, previous_day_high=204.80, five_day_high=205.00,
            twenty_day_high=210.00,
        )
        features = MovementFeatures(
            400_000, 1.0, 1.2, 1.4, .20, .24, .28,
            .80, .75, 4, .80, 203, True, False, 0, True,
        )
        alert = VolumeAlert(
            snapshot, Severity.HIGH, "BULLISH", "DIRECTIONAL EXPANSION", (),
            1.8, 2.1, 400_000, 82_000_000, 1.0, 3.0, .20, .30, .40,
            lane="DIRECTIONAL_EXPANSION", score=80,
        )

        enriched = add_level_context(alert, profile, features, (205.10, 198), 204.90, 200)

        self.assertEqual(enriched.level_tier, 1)
        self.assertTrue(any("Previous-Day High" in item for item in enriched.crossed_levels))
        self.assertTrue(any("Premarket High" in item for item in enriched.crossed_levels))
        self.assertGreater(enriched.score, alert.score)

    def test_non_level_mover_remains_unchanged(self):
        stamp = datetime(2026, 10, 6, 10, 0, tzinfo=TZ)
        snapshot = StockSnapshot("MU", 203.40, 5_000_000, stamp, 201, 199, 204, 200)
        features = MovementFeatures(
            400_000, .10, .20, .30, .03, .06, .08,
            .80, .75, 4, .80, 203, True, False, 0, False,
        )
        alert = VolumeAlert(
            snapshot, Severity.HIGH, "BULLISH", "DIRECTIONAL EXPANSION", (),
            1.8, 2.1, 400_000, 82_000_000, .10, 3.0, .03, .20, .30,
            score=80,
        )

        enriched = add_level_context(alert, self.profile, features, (206, 198), 204, 200)

        self.assertEqual(enriched, alert)

    def test_premarket_range_uses_only_current_day_extended_bars(self):
        today = date(2026, 10, 6)
        candles = [
            Candle(datetime(2026, 10, 6, 8, 0, tzinfo=TZ), 200, 202, 199, 201, 10_000),
            Candle(datetime(2026, 10, 6, 9, 0, tzinfo=TZ), 201, 203, 200, 202, 12_000),
            Candle(datetime(2026, 10, 6, 9, 30, tzinfo=TZ), 202, 204, 201, 203, 50_000),
        ]

        self.assertEqual(premarket_range(candles, today), (203, 199))

    def test_major_round_number_takes_precedence_over_minor_whole_number(self):
        self.assertEqual(crossed_round_number(210.30, 207.70, -1), 210.0)

    def test_discord_names_the_crossed_levels(self):
        stamp = datetime(2026, 10, 6, 10, 0, tzinfo=TZ)
        snapshot = StockSnapshot("MU", 205.25, 5_000_000, stamp, 201, 199, 205.25, 200)
        alert = VolumeAlert(
            snapshot, Severity.HIGH, "BULLISH", "DIRECTIONAL EXPANSION", (),
            1.8, 2.1, 400_000, 82_000_000, 1.0, 3.0, .20, .30, .40,
            crossed_levels=("Previous-Day High $204.80", "Premarket High $205.10"),
            level_tier=1,
        )

        fields = DiscordNotifier("").payload(alert)["embeds"][0]["fields"]
        level = next(item for item in fields if item["name"] == "Level Confluence")

        self.assertIn("Previous-Day High $204.80", level["value"])
        self.assertIn("Premarket High $205.10", level["value"])

    def test_same_cycle_alerts_are_grouped_three_at_a_time_without_a_cap(self):
        groups = alert_batches(list(range(8)))

        self.assertEqual([len(group) for group in groups], [3, 3, 2])
        self.assertEqual([item for group in groups for item in group], list(range(8)))

    def test_discord_batch_contains_three_complete_alert_embeds(self):
        stamp = datetime(2026, 10, 7, 10, 0, tzinfo=TZ)
        alerts = []
        for symbol in ("MU", "AMD", "NVDA"):
            snapshot = StockSnapshot(symbol, 205, 5_000_000, stamp, 200, 199, 205, 199)
            alerts.append(VolumeAlert(
                snapshot, Severity.HIGH, "BULLISH", "DIRECTIONAL EXPANSION", (),
                1.8, 2.1, 400_000, 82_000_000, .80, 3.0, .20, .30, .40,
            ))

        payload = DiscordNotifier("").batch_payload(alerts)

        self.assertEqual(len(payload["embeds"]), 3)
        self.assertEqual([embed["title"].split()[0] for embed in payload["embeds"]], ["MU", "AMD", "NVDA"])
        self.assertEqual(payload["content"], "**MU, AMD, NVDA | 3 qualified movers**")

    def test_single_discord_notification_preview_names_the_ticker(self):
        stamp = datetime(2026, 10, 15, 10, 0, tzinfo=TZ)
        alert = VolumeAlert(
            StockSnapshot("MU", 210, 5_000_000, stamp, 200, 198, 210, 199),
            Severity.HIGH, "BULLISH", "DIRECTIONAL EXPANSION", (),
            2.5, 3.0, 500_000, 100_000_000, 1.1, 4.0, .25, .50, .60,
        )

        self.assertEqual(
            DiscordNotifier("").payload(alert)["content"],
            "**MU | 1 qualified mover**",
        )

    def test_tiny_index_drift_is_not_actionable_for_discord(self):
        stamp = datetime(2026, 10, 15, 13, 42, tzinfo=TZ)
        alert = VolumeAlert(
            StockSnapshot("SPY", 680, 50_000_000, stamp, 679, 678, 681, 677),
            Severity.HIGH, "BULLISH", "DIRECTIONAL EXPANSION", (),
            1.6, 2.0, 1_000_000, 680_000_000, .12, 3.85, .08, .15, .30,
            lane="DIRECTIONAL_EXPANSION", score=118, confirmation_ready=True,
            efficiency=.80, directional_bars=4,
        )

        self.assertFalse(delivery_decision(alert).actionable)

    def test_spy_midday_momentum_uses_index_relative_thresholds(self):
        stamp = datetime(2026, 11, 16, 13, 28, 50, tzinfo=TZ)
        snapshot = StockSnapshot("SPY", 750, 36_000_000, stamp, 755, 754, 756, 749.90)
        profile = replace(
            self.profile, symbol="SPY", atr14=13.0,
            minute_volume=tuple([100_000] * 390),
            move_5m_pct=tuple([.05] * 390),
        )
        features = MovementFeatures(
            1_620_000, -.177, -.204, -.248, .102, .117, .142,
            .84, .659, 4, .60, 752, True, False, 30, True,
            -.30, .17, .50, -.047, 1.0,
        )

        alerts = evaluate_lanes(snapshot, profile, features, Thresholds())
        directional = [item for item in alerts if item.lane == "DIRECTIONAL_EXPANSION"]

        self.assertEqual(len(directional), 1)
        self.assertTrue(directional[0].confirmation_ready)
        self.assertIn("market-index momentum", directional[0].reasons)
        self.assertEqual(
            delivery_decision(directional[0]).reason,
            "fresh market-index momentum",
        )
        with tempfile.TemporaryDirectory() as directory:
            book = CandidateBook(f"{directory}/candidates.json")
            ready = book.observe(snapshot, directional, features, profile.atr14, Thresholds())
        self.assertEqual(ready, directional)

    def test_iwm_midday_momentum_promotes_before_stock_atr_thresholds(self):
        stamp = datetime(2026, 11, 16, 13, 30, 54, tzinfo=TZ)
        snapshot = StockSnapshot("IWM", 276, 24_000_000, stamp, 278, 277.5, 279, 275.90)
        profile = replace(
            self.profile, symbol="IWM", atr14=5.5,
            minute_volume=tuple([100_000] * 390),
            move_5m_pct=tuple([.04] * 390),
        )
        features = MovementFeatures(
            1_385_000, -.174, -.187, -.249, .087, .093, .125,
            .922, .567, 5, .60, 277, True, False, 30, True,
            -.32, .16, .50, -.06, 1.0,
        )

        alerts = evaluate_lanes(snapshot, profile, features, Thresholds())
        directional = [item for item in alerts if item.lane == "DIRECTIONAL_EXPANSION"]

        self.assertEqual(len(directional), 1)
        self.assertTrue(delivery_decision(directional[0]).actionable)

    def test_spy_afternoon_stair_step_breakdown_is_a_sustained_index_trend(self):
        stamp = datetime(2026, 11, 16, 14, 40, tzinfo=TZ)
        snapshot = StockSnapshot("SPY", 738.94, 30_000_000, stamp, 751, 754.37, 752, 738.90)
        profile = replace(
            self.profile, symbol="SPY", atr14=13.0,
            minute_volume=tuple([100_000] * 390),
            move_5m_pct=tuple([.05] * 390),
        )
        features = MovementFeatures(
            850_000, -.076, -.166, -.187, .043, .094, .106,
            .65, .66, 4, .70, 744, True, False, 30, True,
            -.230, .131, .58, -.035, 1.0,
        )

        alerts = evaluate_lanes(snapshot, profile, features, Thresholds())
        directional = [item for item in alerts if item.lane == "DIRECTIONAL_EXPANSION"]

        self.assertEqual(len(directional), 1)
        self.assertEqual(directional[0].direction, "BEARISH")
        self.assertEqual(directional[0].setup, "SUSTAINED INDEX TREND")
        self.assertTrue(directional[0].confirmation_ready)
        self.assertIn("sustained index trend", directional[0].reasons)
        self.assertEqual(
            delivery_decision(directional[0]).reason,
            "sustained market-index trend at the active range edge",
        )
        with tempfile.TemporaryDirectory() as directory:
            book = CandidateBook(f"{directory}/candidates.json")
            ready = book.observe(snapshot, directional, features, profile.atr14, Thresholds())
        self.assertEqual(ready, directional)

    def test_googl_afternoon_stair_step_breakdown_is_a_sustained_liquid_trend(self):
        stamp = datetime(2026, 11, 16, 14, 40, tzinfo=TZ)
        snapshot = StockSnapshot("GOOGL", 284.44, 18_000_000, stamp, 287, 287.50, 287.20, 284.40)
        profile = replace(
            self.profile, symbol="GOOGL", atr14=9.0,
            minute_volume=tuple([75_000] * 390),
            move_5m_pct=tuple([.10] * 390),
        )
        features = MovementFeatures(
            500_000, -.207, -.254, -.282, .065, .080, .089,
            .91, .72, 4, .67, 286, True, False, 30, True,
            -.342, .108, .58, -.072, 1.0,
        )

        alerts = evaluate_lanes(snapshot, profile, features, Thresholds())
        directional = [item for item in alerts if item.lane == "DIRECTIONAL_EXPANSION"]

        self.assertEqual(len(directional), 1)
        self.assertEqual(directional[0].direction, "BEARISH")
        self.assertEqual(directional[0].setup, "SUSTAINED LIQUID TREND")
        self.assertTrue(directional[0].confirmation_ready)
        self.assertIn("sustained liquid stock trend", directional[0].reasons)
        self.assertEqual(
            delivery_decision(directional[0]).reason,
            "sustained liquid-stock trend at the active range edge",
        )
        with tempfile.TemporaryDirectory() as directory:
            book = CandidateBook(f"{directory}/candidates.json")
            ready = book.observe(snapshot, directional, features, profile.atr14, Thresholds())
        self.assertEqual(ready, directional)

    def test_spcx_midrange_reversal_breaks_local_structure_and_alerts(self):
        stamp = datetime(2026, 11, 16, 13, 50, tzinfo=TZ)
        snapshot = StockSnapshot(
            "SPCX", 136.965, 42_000_000, stamp, 137.815, 139.10, 139.785, 135.8259,
        )
        profile = replace(
            self.profile, symbol="SPCX", sessions=0, atr14=4.11,
            minute_volume=tuple([120_000] * 390),
            move_5m_pct=tuple([.35] * 390),
        )
        features = MovementFeatures(
            900_000, .377, .547, .769, .125, .182, .256,
            .87, .72, 4, .80, 136.20, True, False, 1_800, False,
            .304, .101, .55, .062, 1.0, True,
        )

        alerts = evaluate_lanes(snapshot, profile, features, Thresholds())
        directional = [item for item in alerts if item.lane == "DIRECTIONAL_EXPANSION"]

        self.assertEqual(len(directional), 1)
        self.assertLess(snapshot.range_position or 0, .40)
        self.assertEqual(directional[0].direction, "BULLISH")
        self.assertEqual(directional[0].setup, "LOCAL STRUCTURE TREND")
        self.assertTrue(directional[0].confirmation_ready)
        self.assertIn("fresh local structure trend", directional[0].reasons)
        self.assertEqual(
            delivery_decision(directional[0]).reason,
            "fresh local-structure trend inside the daily range",
        )
        with tempfile.TemporaryDirectory() as directory:
            book = CandidateBook(f"{directory}/candidates.json")
            ready = book.observe(snapshot, directional, features, profile.atr14, Thresholds())
        self.assertEqual(ready, directional)

    def test_rolling_features_detect_a_local_break_below_the_daily_high(self):
        rolling = RollingStockState()
        start = datetime(2026, 11, 16, 13, 20, tzinfo=TZ)
        profile = replace(self.profile, symbol="SPCX", atr14=4.11)
        rolling.record(StockSnapshot(
            "SPCX", 139.50, 10_000_000, start - timedelta(minutes=50),
            137.815, 139.10, 139.785, 135.8259,
        ))
        for offset in range(30):
            price = 136.00 + offset * .025
            rolling.record(StockSnapshot(
                "SPCX", price, 20_000_000 + offset * 100_000,
                start + timedelta(minutes=offset), 137.815, 139.10, 139.785, 135.8259,
            ))
        snapshot = StockSnapshot(
            "SPCX", 136.90, 23_100_000, start + timedelta(minutes=30),
            137.815, 139.10, 139.785, 135.8259,
        )

        features = rolling.features(snapshot, profile)

        self.assertTrue(features.fresh_local_break)
        self.assertFalse(features.fresh_level_break)

    def test_local_structure_exception_requires_an_actual_rolling_break(self):
        stamp = datetime(2026, 11, 16, 13, 50, tzinfo=TZ)
        snapshot = StockSnapshot("SHOP", 149, 20_000_000, stamp, 150, 151, 152, 147)
        profile = replace(
            self.profile, symbol="SHOP", atr14=6.0,
            minute_volume=tuple([100_000] * 390),
        )
        features = MovementFeatures(
            900_000, .38, .55, .77, .095, .137, .192,
            .87, .72, 4, .80, 148.50, True, False, 1_800, False,
            .31, .078, .55, .06, 1.0, False,
        )

        alerts = evaluate_lanes(snapshot, profile, features, Thresholds())

        self.assertFalse([
            item for item in alerts
            if item.lane == "DIRECTIONAL_EXPANSION"
            and item.setup == "LOCAL STRUCTURE TREND"
        ])

    def test_stock_drift_without_clean_multi_window_path_stays_suppressed(self):
        stamp = datetime(2026, 11, 16, 14, 40, tzinfo=TZ)
        snapshot = StockSnapshot("SHOP", 149, 12_000_000, stamp, 150, 151, 151, 148.90)
        profile = replace(
            self.profile, symbol="SHOP", atr14=6.0,
            minute_volume=tuple([75_000] * 390),
            move_5m_pct=tuple([.10] * 390),
        )
        features = MovementFeatures(
            600_000, -.21, -.25, -.28, .052, .062, .070,
            .55, .48, 3, .55, 150, True, False, 30, True,
            -.34, .085, .45, -.07, 1.0,
        )

        alerts = evaluate_lanes(snapshot, profile, features, Thresholds())

        self.assertFalse([
            item for item in alerts
            if item.lane == "DIRECTIONAL_EXPANSION"
            and item.setup == "SUSTAINED LIQUID TREND"
        ])

    def test_index_drift_without_multi_window_alignment_stays_suppressed(self):
        stamp = datetime(2026, 11, 16, 14, 40, tzinfo=TZ)
        snapshot = StockSnapshot("SPY", 740, 30_000_000, stamp, 741, 754.37, 742, 739.90)
        profile = replace(
            self.profile, symbol="SPY", atr14=13.0,
            minute_volume=tuple([100_000] * 390),
            move_5m_pct=tuple([.05] * 390),
        )
        features = MovementFeatures(
            850_000, -.08, -.10, -.12, .046, .057, .068,
            .70, .65, 4, .70, 744, True, False, 30, True,
            -.14, .080, .60, -.03, 1.0,
        )

        alerts = evaluate_lanes(snapshot, profile, features, Thresholds())

        self.assertFalse([
            item for item in alerts
            if item.lane == "DIRECTIONAL_EXPANSION"
            and item.setup == "SUSTAINED INDEX TREND"
        ])

    def test_sector_confirmed_real_move_remains_actionable(self):
        stamp = datetime(2026, 10, 15, 10, 3, tzinfo=TZ)
        alert = VolumeAlert(
            StockSnapshot("MU", 210, 8_000_000, stamp, 202, 200, 211, 201),
            Severity.HIGH, "BULLISH", "DIRECTIONAL EXPANSION", (),
            2.45, 2.8, 600_000, 126_000_000, 1.34, 3.68, .24, .48, .60,
            lane="DIRECTIONAL_EXPANSION", score=124, confirmation_ready=True,
            efficiency=.80, directional_bars=4,
            sector_context="SECTOR LEADING / STOCK LEADING",
        )

        self.assertTrue(delivery_decision(alert).actionable)

    def test_sector_alignment_does_not_rescue_a_one_window_burst(self):
        stamp = datetime(2026, 10, 28, 10, 45, tzinfo=TZ)
        alert = VolumeAlert(
            StockSnapshot("SHOP", 149, 8_000_000, stamp, 148, 147, 150, 147),
            Severity.HIGH, "BULLISH", "DIRECTIONAL EXPANSION", (),
            2.2, 2.8, 500_000, 74_000_000, .44, 3.2, .16, .20, .35,
            lane="DIRECTIONAL_EXPANSION", score=110, confirmation_ready=True,
            efficiency=.76, directional_bars=3,
            sector_context="SECTOR ALIGNED",
            move_10m_atr=.12, move_15m_atr=.14,
            efficiency_10m=.45, directional_share=.55,
        )

        decision = delivery_decision(alert)

        self.assertFalse(decision.actionable)
        self.assertEqual(decision.reason, "insufficient absolute 5m movement")

    def test_orcl_style_fast_expansion_is_actionable_without_waiting_for_longer_windows(self):
        stamp = datetime(2026, 10, 28, 10, 18, tzinfo=TZ)
        alert = VolumeAlert(
            StockSnapshot("ORCL", 285, 10_000_000, stamp, 280, 279, 285, 279),
            Severity.HIGH, "BULLISH", "DIRECTIONAL EXPANSION", (),
            1.8, 2.1, 600_000, 170_000_000, .68, 2.4, .20, .35, .50,
            lane="DIRECTIONAL_EXPANSION", score=108, confirmation_ready=True,
            efficiency=.82, directional_bars=5,
            sector_context="SECTOR ALIGNED / STOCK LEADING",
        )

        decision = delivery_decision(alert)

        self.assertTrue(decision.actionable)
        self.assertEqual(
            decision.reason,
            "clean fast directional expansion",
        )

    def test_nbis_style_fast_afternoon_expansion_is_not_suppressed_by_time_of_day(self):
        stamp = datetime(2026, 10, 28, 14, 20, tzinfo=TZ)
        alert = VolumeAlert(
            StockSnapshot("NBIS", 74.80, 12_000_000, stamp, 71.90, 71.50, 75, 71.70),
            Severity.HIGH, "BULLISH", "DIRECTIONAL EXPANSION", (),
            1.7, 1.9, 700_000, 52_000_000, .55, 2.2, .19, .48, .62,
            lane="DIRECTIONAL_EXPANSION", score=106, confirmation_ready=True,
            efficiency=.80, directional_bars=6,
        )

        decision = delivery_decision(alert)

        self.assertTrue(decision.actionable)
        self.assertEqual(decision.reason, "clean fast directional expansion")

    def test_msft_style_steady_selloff_is_actionable_without_a_large_last_five_minutes(self):
        stamp = datetime(2026, 11, 13, 10, 30, tzinfo=TZ)
        alert = VolumeAlert(
            StockSnapshot("MSFT", 496, 9_000_000, stamp, 504, 505, 505, 495.80),
            Severity.HIGH, "BEARISH", "DIRECTIONAL EXPANSION", (),
            1.1, 1.2, 450_000, 225_000_000, -.18, 1.1, .08, .55, .60,
            lane="DIRECTIONAL_EXPANSION", score=96, confirmation_ready=True,
            efficiency=.84, directional_bars=8,
            price_change_10m_pct=-.52, price_change_15m_pct=-.86,
            move_10m_atr=.19, move_15m_atr=.31,
            efficiency_10m=.82, directional_share=.86,
            price_change_30m_pct=-1.35, move_30m_atr=.47,
            efficiency_30m=.85, price_change_1m_pct=-.04,
            impulse_retention=.92,
        )

        decision = delivery_decision(alert)

        self.assertTrue(decision.actionable)
        self.assertEqual(
            decision.reason,
            "sustained directional trend at the active range edge",
        )

    def test_fading_volume_spike_is_not_actionable(self):
        stamp = datetime(2026, 11, 13, 10, 30, tzinfo=TZ)
        alert = VolumeAlert(
            StockSnapshot("GEV", 890, 5_000_000, stamp, 880, 875, 900, 878),
            Severity.HIGH, "BULLISH", "VOLUME IGNITION", (),
            3.2, 4.0, 300_000, 267_000_000, .82, 3.5, .25, .40, .50,
            lane="VOLUME_IGNITION", score=100, confirmation_ready=True,
            efficiency=.82, directional_bars=4,
            price_change_1m_pct=-.18, impulse_retention=.45,
        )

        decision = delivery_decision(alert)

        self.assertFalse(decision.actionable)
        self.assertEqual(decision.reason, "movement lacks actionable confluence")

    def test_extreme_shop_volume_without_matching_price_expansion_is_not_actionable(self):
        stamp = datetime(2026, 11, 13, 10, 30, tzinfo=TZ)
        alert = VolumeAlert(
            StockSnapshot("SHOP", 149.04, 9_000_000, stamp, 148.50, 147, 150, 147),
            Severity.EXTREME, "BULLISH", "VOLUME IGNITION", (),
            5.54, 5.54, 700_000, 104_000_000, .55, 3.0, .16, .20, .35,
            lane="VOLUME_IGNITION", score=100, confirmation_ready=True,
            efficiency=.45, directional_bars=2,
            price_change_1m_pct=.01, impulse_retention=.90,
        )

        decision = delivery_decision(alert)

        self.assertFalse(decision.actionable)
        self.assertEqual(decision.reason, "extreme local volume lacks matching price expansion")

    def test_ordinary_afternoon_key_level_break_does_not_bypass_quality(self):
        stamp = datetime(2026, 11, 13, 15, 0, tzinfo=TZ)
        alert = VolumeAlert(
            StockSnapshot("GEV", 890, 7_000_000, stamp, 882, 875, 891, 878),
            Severity.HIGH, "BULLISH", "VOLUME IGNITION", (),
            2.4, 2.8, 250_000, 222_000_000, .55, 2.2, .19, .35, .45,
            lane="VOLUME_IGNITION", score=92, confirmation_ready=True,
            efficiency=.80, directional_bars=4,
            crossed_levels=("Previous-Day High $889.50",), level_tier=1,
            price_change_1m_pct=.04, impulse_retention=.90,
        )

        decision = delivery_decision(alert)

        self.assertFalse(decision.actionable)
        self.assertEqual(decision.reason, "afternoon move lacks fresh exceptional expansion")

    def test_tsla_style_late_ignition_with_real_expansion_remains_actionable(self):
        stamp = datetime(2026, 11, 13, 15, 8, tzinfo=TZ)
        alert = VolumeAlert(
            StockSnapshot("TSLA", 308, 18_000_000, stamp, 314, 315, 315, 307.80),
            Severity.EXTREME, "BEARISH", "VOLUME IGNITION", (),
            3.8, 5.47, 1_500_000, 462_000_000, -1.94, 5.2, .31, .48, .60,
            lane="VOLUME_IGNITION", score=100, confirmation_ready=True,
            efficiency=.84, directional_bars=4,
            price_change_1m_pct=-.20, impulse_retention=.92,
        )

        decision = delivery_decision(alert)

        self.assertTrue(decision.actionable)
        self.assertEqual(decision.reason, "exceptional self-relative price expansion")

    def test_meta_style_structured_break_is_not_lost_to_threshold_cliffs(self):
        stamp = datetime(2026, 11, 16, 10, 8, 25, tzinfo=TZ)
        alert = VolumeAlert(
            StockSnapshot("META", 623.81, 8_000_000, stamp, 637, 639.75, 640, 623.70),
            Severity.HIGH, "BEARISH", "DIRECTIONAL EXPANSION", (),
            .63, .88, 500_000, 312_000_000, -.70, 3.44, .21, .42, .55,
            lane="DIRECTIONAL_EXPANSION", score=158, confirmation_ready=True,
            efficiency=.661, directional_bars=6,
            sector_context="SECTOR ALIGNED / STOCK LEADING",
            crossed_levels=(
                "Previous-Day Low $624.79", "Intraday Low $624.30", "Major Round $625",
            ),
            level_tier=1, move_10m_atr=.421, move_15m_atr=.449,
            efficiency_10m=.661, directional_share=.80,
            price_change_1m_pct=-.188, impulse_retention=1.0,
        )

        decision = delivery_decision(alert)

        self.assertTrue(decision.actionable)
        self.assertEqual(decision.reason, "structured multi-window level break")

    def test_front_loaded_mrna_spike_is_not_alerted_after_the_impulse(self):
        stamp = datetime(2026, 11, 16, 9, 58, 3, tzinfo=TZ)
        alert = VolumeAlert(
            StockSnapshot("MRNA", 218.63, 6_000_000, stamp, 214, 216.35, 218.70, 213.90),
            Severity.HIGH, "BULLISH", "DIRECTIONAL EXPANSION", (),
            .68, .48, 350_000, 76_000_000, 2.31, 2.71, .26, .35, .42,
            lane="DIRECTIONAL_EXPANSION", score=106, confirmation_ready=True,
            efficiency=.74, directional_bars=5,
            sector_context="SECTOR ALIGNED / STOCK LEADING",
            move_10m_atr=.22, move_15m_atr=.20,
            efficiency_10m=.70, directional_share=.73,
            price_change_1m_pct=.21, impulse_retention=1.0,
        )

        decision = delivery_decision(alert)

        self.assertFalse(decision.actionable)
        self.assertEqual(decision.reason, "front-loaded spike lacks fresh continuation")

    def test_rolling_features_measure_impulse_retention(self):
        rolling = RollingStockState()
        profile = replace(self.profile, atr14=10)
        start = datetime(2026, 11, 13, 10, 0, tzinfo=TZ)
        prices = [100, 101, 102, 103, 104, 105, 103]
        for offset, price in enumerate(prices[:-1]):
            rolling.record(StockSnapshot(
                "GEV", price, 1_000_000 + offset * 100_000,
                start + timedelta(minutes=offset), 100, 99, max(prices[:offset + 1]), 100,
            ))
        snapshot = StockSnapshot(
            "GEV", prices[-1], 1_700_000, start + timedelta(minutes=6),
            100, 99, 105, 100,
        )

        features = rolling.features(snapshot, profile)

        self.assertAlmostEqual(features.impulse_retention or 0, .5, places=2)
        self.assertLess(features.change_1m_pct or 0, 0)

    def test_outcome_store_measures_directional_mfe_mae_and_horizons(self):
        stamp = datetime(2026, 10, 15, 10, 0, tzinfo=TZ)
        alert = VolumeAlert(
            StockSnapshot("MU", 200, 8_000_000, stamp, 195, 194, 200, 194),
            Severity.HIGH, "BULLISH", "DIRECTIONAL EXPANSION", (),
            2.5, 3.0, 600_000, 120_000_000, 1.0, 4.0, .25, .50, .60,
            lane="DIRECTIONAL_EXPANSION", score=125, efficiency=.80, directional_bars=4,
        )
        with tempfile.TemporaryDirectory() as directory:
            store = AlertOutcomeStore(f"{directory}/outcomes.sqlite3")
            store.record(alert, "DELIVERED", "test")
            store.observe([
                replace(alert.snapshot, price=202, timestamp=stamp + timedelta(minutes=5)),
                replace(alert.snapshot, price=198, timestamp=stamp + timedelta(minutes=15)),
            ])
            row = store.connection.execute("SELECT * FROM alert_outcomes").fetchone()

        self.assertAlmostEqual(row["mfe_pct"], 1.0)
        self.assertAlmostEqual(row["mae_pct"], 1.0)
        self.assertAlmostEqual(row["outcome_5m_pct"], 1.0)
        self.assertAlmostEqual(row["outcome_15m_pct"], -1.0)

    def test_outcome_store_persists_multi_window_quality(self):
        stamp = datetime(2026, 10, 28, 10, 18, tzinfo=TZ)
        alert = VolumeAlert(
            StockSnapshot("ORCL", 285, 10_000_000, stamp, 280, 279, 285, 279),
            Severity.HIGH, "BULLISH", "DIRECTIONAL EXPANSION", (),
            1.8, 2.1, 600_000, 170_000_000, .62, 2.4, .18, .35, .50,
            lane="DIRECTIONAL_EXPANSION", score=108, efficiency=.82,
            directional_bars=5, price_change_10m_pct=1.10,
            price_change_15m_pct=1.45, move_10m_atr=.26,
            move_15m_atr=.34, efficiency_10m=.86,
            directional_share=.83, price_change_30m_pct=1.80,
            move_30m_atr=.44, efficiency_30m=.88,
            price_change_1m_pct=.12, impulse_retention=.95,
        )
        with tempfile.TemporaryDirectory() as directory:
            store = AlertOutcomeStore(f"{directory}/outcomes.sqlite3")
            store.record(alert, "DELIVERED", "test")
            row = store.connection.execute("SELECT * FROM alert_outcomes").fetchone()

        self.assertAlmostEqual(row["move_10m_atr"], .26)
        self.assertAlmostEqual(row["move_15m_atr"], .34)
        self.assertAlmostEqual(row["efficiency_10m"], .86)
        self.assertAlmostEqual(row["directional_share"], .83)
        self.assertAlmostEqual(row["move_30m_atr"], .44)
        self.assertAlmostEqual(row["efficiency_30m"], .88)
        self.assertAlmostEqual(row["impulse_retention"], .95)

    def test_outcome_store_deduplicates_repeated_suppression_and_writes_review(self):
        stamp = datetime(2026, 10, 15, 10, 0, tzinfo=TZ)
        alert = VolumeAlert(
            StockSnapshot("SPY", 680, 50_000_000, stamp, 679, 678, 681, 677),
            Severity.HIGH, "BULLISH", "DIRECTIONAL EXPANSION", (),
            1.6, 2.0, 1_000_000, 680_000_000, .12, 3.85, .08, .15, .30,
            lane="DIRECTIONAL_EXPANSION", score=118, efficiency=.80, directional_bars=4,
        )
        with tempfile.TemporaryDirectory() as directory:
            store = AlertOutcomeStore(f"{directory}/outcomes.sqlite3")
            store.record(alert, "SUPPRESSED_QUALITY", "tiny move")
            store.record(replace(alert, snapshot=replace(
                alert.snapshot, timestamp=stamp + timedelta(seconds=30),
            )), "SUPPRESSED_QUALITY", "tiny move")
            count = store.connection.execute("SELECT count(*) FROM alert_outcomes").fetchone()[0]
            report = store.write_daily_report("2026-10-15", f"{directory}/reviews")

        self.assertEqual(count, 1)
        self.assertIsNotNone(report)

    def test_outcome_store_deduplicates_volume_candidates_and_reports_them(self):
        stamp = datetime(2026, 10, 15, 10, 0, tzinfo=TZ)
        alert = VolumeAlert(
            StockSnapshot("SHOP", 149, 9_000_000, stamp, 148.50, 147, 150, 147),
            Severity.WATCH, "BULLISH", "INTERESTING VOLUME", (),
            3.0, 4.0, 700_000, 104_000_000, .10, .5, .03, .10, .20,
            lane="VOLUME_INTEREST", score=55,
        )
        reason = "interesting volume awaiting price confirmation"
        with tempfile.TemporaryDirectory() as directory:
            store = AlertOutcomeStore(f"{directory}/outcomes.sqlite3")
            store.record(alert, "CANDIDATE_ONLY", reason)
            store.record(replace(alert, snapshot=replace(
                alert.snapshot, timestamp=stamp + timedelta(seconds=30),
            )), "CANDIDATE_ONLY", reason)
            count = store.connection.execute("SELECT count(*) FROM alert_outcomes").fetchone()[0]
            report_path = store.write_daily_report("2026-10-15", f"{directory}/reviews")
            with open(report_path) as handle:
                report = json.load(handle)

        self.assertEqual(count, 1)
        self.assertEqual(report["volume_candidates"]["signals"], 1)

    def test_extended_thirty_minute_trend_catches_a_steady_mu_move(self):
        stamp = datetime(2026, 10, 7, 10, 10, tzinfo=TZ)
        snapshot = StockSnapshot("MU", 1040.57, 8_000_000, stamp, 1017.42, 1045.56, 1041, 1013)
        profile = replace(
            self.profile, symbol="MU", atr14=50.0,
            minute_volume=tuple([100_000] * 390),
        )
        features = MovementFeatures(
            500_000, .13, .20, .25, .06, .10, .15,
            .80, .70, 2, .80, 1030, True, False, 30, True,
            2.10, .42, .82,
        )

        alerts = evaluate_lanes(snapshot, profile, features, Thresholds(min_5m_dollar_volume=1))
        directional = [item for item in alerts if item.lane == "DIRECTIONAL_EXPANSION"]

        self.assertEqual(len(directional), 1)
        self.assertTrue(directional[0].confirmation_ready)
        self.assertIn("30m persistent trend", directional[0].reasons)

    def test_stale_railway_variables_cannot_remove_names_or_cap_alerts(self):
        with patch.dict("os.environ", {
            "UVS_UNIVERSE": "SHOP",
            "UVS_IN_PLAY": "XYZ,SMH",
            "UVS_MAX_ALERTS_PER_SCAN": "3",
        }, clear=True):
            settings = load_settings()

        self.assertIn("QCOM", settings.universe)
        self.assertIn("XYZ", settings.universe)
        self.assertNotIn("SMH", settings.universe)
        self.assertEqual(settings.max_alerts_per_scan, 0)

    def test_unauthorized_worker_does_not_replace_newer_tokens(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict("os.environ", {}, clear=True):
            client = SchwabClient(Settings(data_dir=directory))
            client.save_tokens({"access_token": "new", "refresh_token": "refresh", "expires_in": 1800})
            client.refresh_tokens = Mock()
            client.refresh_after_unauthorized("old")
            client.refresh_tokens.assert_not_called()

    def test_broker_token_is_cached_and_refreshes_after_unauthorized(self):
        response = Mock()
        response.raise_for_status.return_value = None
        response.json.side_effect = [
            {"access_token": "broker-one", "expires_in": 240},
            {"access_token": "broker-two", "expires_in": 240},
        ]
        with tempfile.TemporaryDirectory() as directory, patch.dict("os.environ", {
            "SCHWAB_TOKEN_BROKER_URL": "https://broker.test/schwab-token",
            "SCHWAB_TOKEN_BROKER_KEY": "shared-secret",
        }, clear=True), patch("app.schwab.requests.get", return_value=response) as get:
            client = SchwabClient(Settings(data_dir=directory))
            self.assertEqual(client.access_token(), "broker-one")
            self.assertEqual(client.access_token(), "broker-one")
            client.invalidate_broker_token("broker-one")
            self.assertEqual(client.access_token(), "broker-two")
            self.assertEqual(get.call_count, 2)

    def test_high_volume_without_movement_is_rejected(self):
        stamp = datetime(2026, 9, 18, 10, 0, 30, tzinfo=TZ)
        snapshot = StockSnapshot("COIN", 300.02, 5_000_000, stamp, 300, 300, 300.05, 299.95)
        alert = evaluate(snapshot, self.profile, 1_000_000, 0.01, Thresholds(min_5m_dollar_volume=1))
        self.assertIsNone(alert)

    def test_stale_high_rvol_move_is_rejected_after_open(self):
        stamp = datetime(2026, 9, 18, 11, 0, 30, tzinfo=TZ)
        snapshot = StockSnapshot("SHOP", 330, 9_000_000, stamp, 300, 299, 331, 299)
        alert = evaluate(snapshot, self.profile, 1_000_000, 0.02, Thresholds(min_5m_dollar_volume=1))
        self.assertIsNone(alert)

    def test_small_late_day_drift_is_rejected_even_when_speed_is_relative_high(self):
        profile = replace(
            self.profile,
            atr14=6.32,
            minute_volume=tuple([20_000] * 390),
            move_5m_pct=tuple([0.10] * 390),
        )
        stamp = datetime(2026, 9, 18, 15, 44, 0, tzinfo=TZ)
        snapshot = StockSnapshot("SHOP", 149.04, 9_000_000, stamp, 144.55, 143, 150, 143)
        alert = evaluate(snapshot, profile, 1_000_000, 0.45, Thresholds(min_5m_dollar_volume=1))
        self.assertIsNone(alert)

    def test_meaningful_local_atr_move_can_qualify_after_open(self):
        profile = replace(
            self.profile,
            atr14=6.32,
            minute_volume=tuple([20_000] * 390),
            move_5m_pct=tuple([0.10] * 390),
        )
        stamp = datetime(2026, 9, 18, 15, 55, 0, tzinfo=TZ)
        snapshot = StockSnapshot("SHOP", 147.39, 9_000_000, stamp, 144.55, 143, 150, 143)
        alert = evaluate(snapshot, profile, 1_000_000, -0.70, Thresholds(min_5m_dollar_volume=1))
        self.assertIsNotNone(alert)

    def test_same_ticker_realert_requires_price_displacement(self):
        stamp = datetime(2026, 9, 18, 10, 0, 0, tzinfo=TZ)
        snapshot = StockSnapshot("SHOP", 149, 9_000_000, stamp, 145, 143, 150, 143)
        profile = replace(
            self.profile,
            atr14=1.0,
            minute_volume=tuple([20_000] * 390),
            move_5m_pct=tuple([0.10] * 390),
        )
        alert = evaluate(snapshot, profile, 1_000_000, 1.0, Thresholds(min_5m_dollar_volume=1))
        self.assertIsNotNone(alert)
        with tempfile.TemporaryDirectory() as directory:
            state = AlertState(f"{directory}/alerts.json")
            state.mark(alert)
            nearby = replace(alert, snapshot=replace(snapshot, price=149.75, timestamp=stamp + timedelta(minutes=20)))
            displaced = replace(alert, snapshot=replace(snapshot, price=150.55, timestamp=stamp + timedelta(minutes=20)))
            self.assertFalse(state.should_send(nearby, 600, 1.0))
            self.assertTrue(state.should_send(displaced, 600, 1.0))

    def test_severity_upgrade_does_not_bypass_symbol_cooldown(self):
        stamp = datetime(2026, 10, 15, 10, 0, tzinfo=TZ)
        snapshot = StockSnapshot("MU", 200, 5_000_000, stamp, 195, 194, 200, 194)
        original = VolumeAlert(
            snapshot, Severity.HIGH, "BULLISH", "DIRECTIONAL EXPANSION", (),
            2.5, 3.0, 500_000, 100_000_000, 1.0, 4.0, .25, .50, .60,
        )
        upgraded = replace(
            original,
            severity=Severity.EXTREME,
            snapshot=replace(snapshot, price=201, timestamp=stamp + timedelta(minutes=2)),
        )
        with tempfile.TemporaryDirectory() as directory:
            state = AlertState(f"{directory}/alerts.json")
            state.mark(original)

            self.assertFalse(state.should_send(upgraded, 600, 1.0))

    def test_fresh_fast_move_qualifies_after_open(self):
        stamp = datetime(2026, 9, 18, 9, 44, 30, tzinfo=TZ)
        snapshot = StockSnapshot("COIN", 307, 5_000_000, stamp, 300, 299, 308, 299)
        alert = evaluate(snapshot, self.profile, 1_000_000, 1.0, Thresholds(min_5m_dollar_volume=1))
        self.assertIsNotNone(alert)

    def test_unusual_volume_without_price_expansion_creates_only_a_backend_candidate(self):
        stamp = datetime(2026, 9, 18, 10, 0, tzinfo=TZ)
        snapshot = StockSnapshot("SHOP", 149, 3_000_000, stamp, 148.80, 148, 149.20, 148)
        profile = replace(
            self.profile,
            symbol="SHOP",
            atr14=6.0,
            minute_volume=tuple([20_000] * 390),
            move_5m_pct=tuple([.20] * 390),
        )
        features = MovementFeatures(
            500_000, .10, .12, .15, .02, .03, .04,
            .40, .42, 1, .55, 148.90, True, False, 600, False,
            change_1m_pct=.01, impulse_retention=.90,
        )

        alerts = evaluate_lanes(snapshot, profile, features, Thresholds())

        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0].lane, "VOLUME_INTEREST")
        self.assertEqual(alerts[0].setup, "INTERESTING VOLUME")
        self.assertFalse(alerts[0].confirmation_ready)
        self.assertFalse(delivery_decision(alerts[0]).actionable)

    def test_backend_volume_candidate_promotes_immediately_when_price_ignites(self):
        stamp = datetime(2026, 9, 18, 10, 0, tzinfo=TZ)
        quiet_snapshot = StockSnapshot("SHOP", 149, 3_000_000, stamp, 149.20, 148, 149.30, 148)
        interest = VolumeAlert(
            quiet_snapshot, Severity.WATCH, "BEARISH", "INTERESTING VOLUME", (),
            3.0, 4.0, 500_000, 74_000_000, -.10, .5, .02, .05, .20,
            lane="VOLUME_INTEREST", score=55,
        )
        moving_snapshot = replace(
            quiet_snapshot, price=151, volume=3_800_000,
            timestamp=stamp + timedelta(minutes=1), high_price=151,
        )
        moving = VolumeAlert(
            moving_snapshot, Severity.HIGH, "BULLISH", "DIRECTIONAL EXPANSION", (),
            3.2, 3.0, 600_000, 90_000_000, .80, 3.2, .24, .30, .40,
            lane="DIRECTIONAL_EXPANSION", score=88, confirmation_ready=True,
            efficiency=.82, directional_bars=3, directional_share=.80,
        )
        quiet_features = MovementFeatures(
            500_000, -.10, -.10, -.10, .02, .02, .02,
            .40, .40, 1, .55, 149, True, False, 600, False,
        )
        moving_features = replace(
            quiet_features, change_5m_pct=.80, move_5m_atr=.24,
            efficiency_5m=.82, directional_bars=3, directional_share=.80,
            fresh_level_break=True,
        )

        with tempfile.TemporaryDirectory() as directory:
            book = CandidateBook(f"{directory}/candidates.json")
            self.assertEqual(
                book.observe(quiet_snapshot, [interest], quiet_features, 6, Thresholds()),
                [],
            )
            ready = book.observe(
                moving_snapshot, [moving], moving_features, 6, Thresholds(),
            )

        self.assertEqual(ready, [moving])

    def test_discord_payload_is_tight(self):
        stamp = datetime(2026, 9, 18, 9, 34, 59, tzinfo=TZ)
        normal = self.profile.expected_cumulative(4, 59 / 60)
        snapshot = StockSnapshot("COIN", 307, int(normal * 3), stamp, 300, 299, 308, 299)
        alert = evaluate(snapshot, self.profile, 1_500_000, 1.0, Thresholds(min_5m_dollar_volume=1))
        payload = DiscordNotifier("").payload(alert)
        names = {item["name"] for item in payload["embeds"][0]["fields"]}
        self.assertEqual(names, {"Price", "Time-of-Day RVOL", "ATR Progress"})

    def test_directional_expansion_does_not_require_high_local_rvol(self):
        stamp = datetime(2026, 9, 23, 9, 57, tzinfo=TZ)
        snapshot = StockSnapshot("MRNA", 190.62, 2_000_000, stamp, 183.405, 182, 191.88, 182.6)
        profile = replace(self.profile, atr14=11.35, minute_volume=tuple([30_000] * 390))
        features = MovementFeatures(
            150_000, 0.23, 1.04, 2.79, 0.04, 0.18, 0.47,
            0.72, 0.78, 4, 0.75, 186.0, True, False, 60, True,
        )
        alerts = evaluate_lanes(snapshot, profile, features, Thresholds(min_5m_dollar_volume=1))
        directional = [item for item in alerts if item.lane == "DIRECTIONAL_EXPANSION"]
        self.assertEqual(len(directional), 1)
        self.assertTrue(directional[0].confirmation_ready)

    def test_opening_directional_expansion_does_not_require_rvol(self):
        stamp = datetime(2026, 9, 24, 9, 37, 59, tzinfo=TZ)
        snapshot = StockSnapshot("INTC", 123.13, 1_000_000, stamp, 120.61, 122.60, 123.20, 119.55)
        profile = replace(self.profile, atr14=6.70, minute_volume=tuple([150_000] * 390))
        features = MovementFeatures(
            500_000, 1.55, None, None, 0.28, None, None,
            0.90, None, 4, 0.80, 121.5, True, False, 30, True,
        )

        alerts = evaluate_lanes(snapshot, profile, features, Thresholds(min_5m_dollar_volume=1))

        directional = [item for item in alerts if item.lane == "DIRECTIONAL_EXPANSION"]
        self.assertEqual(len(directional), 1)
        self.assertTrue(directional[0].confirmation_ready)

    def test_meta_style_opening_percentage_drive_does_not_wait_on_inflated_atr(self):
        stamp = datetime(2026, 11, 16, 9, 35, 7, tzinfo=TZ)
        snapshot = StockSnapshot("META", 634.57, 3_000_000, stamp, 639.75, 640, 640, 634.50)
        profile = replace(
            self.profile, symbol="META", atr14=40.0,
            minute_volume=tuple([100_000] * 390),
            move_5m_pct=tuple([.25] * 390),
        )
        features = MovementFeatures(
            1_000_000, -.81, None, None, .13, None, None,
            .72, None, 4, .80, 637, True, False, 15, True,
            change_1m_pct=-.18, impulse_retention=.95,
        )

        alerts = evaluate_lanes(snapshot, profile, features, Thresholds())
        directional = [item for item in alerts if item.lane == "DIRECTIONAL_EXPANSION"]

        self.assertEqual(len(directional), 1)
        self.assertTrue(directional[0].confirmation_ready)
        self.assertIn("opening percentage expansion", directional[0].reasons)
        self.assertTrue(delivery_decision(directional[0]).actionable)
        with tempfile.TemporaryDirectory() as directory:
            book = CandidateBook(f"{directory}/candidates.json")
            ready = book.observe(snapshot, directional, features, profile.atr14, Thresholds())
        self.assertEqual(ready, directional)

    def test_opening_directional_bars_use_available_five_minute_path(self):
        profile = replace(self.profile, atr14=6.70)
        rolling = RollingStockState()
        start = datetime(2026, 9, 24, 9, 30, 59, tzinfo=TZ)
        prices = [120.16, 121.14, 121.25, 121.50, 121.80]
        for offset, price in enumerate(prices):
            rolling.record(StockSnapshot(
                "INTC", price, 1_000_000 + offset * 100_000,
                start + timedelta(minutes=offset), 120.61, 122.60, price, 119.55,
            ))
        snapshot = StockSnapshot(
            "INTC", 122.17, 1_500_000, start + timedelta(minutes=5),
            120.61, 122.60, 122.20, 119.55,
        )

        features = rolling.features(snapshot, profile)

        self.assertGreaterEqual(features.directional_bars, 3)
        self.assertGreaterEqual(features.directional_share or 0, 0.75)

    def test_directional_chop_is_rejected(self):
        stamp = datetime(2026, 9, 23, 11, 30, tzinfo=TZ)
        snapshot = StockSnapshot("SHOP", 149.04, 9_000_000, stamp, 144.55, 143, 150, 143)
        features = MovementFeatures(
            1_000_000, 0.7, 1.1, 1.4, 0.16, 0.25, 0.32,
            0.25, 0.30, 1, 0.50, 148.5, True, False, 4_000, False,
        )
        alerts = evaluate_lanes(snapshot, replace(self.profile, atr14=6.32), features, Thresholds(min_5m_dollar_volume=1))
        self.assertFalse([item for item in alerts if item.lane == "DIRECTIONAL_EXPANSION"])

    def test_persistent_trend_qualifies_without_fast_atr_burst(self):
        stamp = datetime(2026, 9, 24, 14, 58, 59, tzinfo=TZ)
        snapshot = StockSnapshot("AMD", 628.69, 8_000_000, stamp, 600.27, 614.92, 628.80, 599.24)
        profile = replace(self.profile, atr14=25.99, minute_volume=tuple([40_000] * 390))
        features = MovementFeatures(
            500_000, 0.38, 0.64, 0.82, 0.09, 0.15, 0.20,
            0.95, 1.0, 10, 1.0, 620, True, False, 30, True,
        )

        alerts = evaluate_lanes(snapshot, profile, features, Thresholds(min_5m_dollar_volume=1))

        directional = [item for item in alerts if item.lane == "DIRECTIONAL_EXPANSION"]
        self.assertEqual(len(directional), 1)
        self.assertTrue(directional[0].confirmation_ready)

    def test_nvda_noon_trend_acceleration_is_immediately_actionable(self):
        stamp = datetime(2026, 11, 16, 12, 4, 31, tzinfo=TZ)
        snapshot = StockSnapshot(
            "NVDA", 158.54, 39_215_000, stamp, 160.20, 160.80, 160.85, 158.50,
        )
        profile = replace(
            self.profile,
            symbol="NVDA",
            atr14=11.0,
            minute_volume=tuple([100_000] * 390),
            move_5m_pct=tuple([.10] * 390),
        )
        features = MovementFeatures(
            1_275_000, -.431, -.249, -.430, .062, .036, .062,
            .741, .234, 3, .50, 159.10, True, False, 30, True,
            -.773, .112, .247, -.116, 1.0,
        )

        alerts = evaluate_lanes(snapshot, profile, features, Thresholds())
        directional = [item for item in alerts if item.lane == "DIRECTIONAL_EXPANSION"]

        self.assertEqual(len(directional), 1)
        self.assertEqual(directional[0].direction, "BEARISH")
        self.assertEqual(directional[0].setup, "TREND ACCELERATION")
        self.assertTrue(directional[0].confirmation_ready)
        self.assertIn("liquid trend acceleration", directional[0].reasons)
        self.assertEqual(
            delivery_decision(directional[0]).reason,
            "liquid trend acceleration at the active range edge",
        )
        with tempfile.TemporaryDirectory() as directory:
            book = CandidateBook(f"{directory}/candidates.json")
            ready = book.observe(snapshot, directional, features, profile.atr14, Thresholds())
        self.assertEqual(ready, directional)

    def test_high_volume_without_established_trend_does_not_use_acceleration_route(self):
        stamp = datetime(2026, 11, 16, 12, 4, 31, tzinfo=TZ)
        snapshot = StockSnapshot(
            "SHOP", 149.04, 39_215_000, stamp, 148.90, 148.80, 149.10, 148.70,
        )
        profile = replace(
            self.profile,
            symbol="SHOP",
            atr14=6.3,
            minute_volume=tuple([100_000] * 390),
            move_5m_pct=tuple([.10] * 390),
        )
        features = MovementFeatures(
            1_500_000, .43, .25, .20, .10, .06, .05,
            .75, .30, 3, .50, 148.95, True, False, 30, True,
            .18, .04, .25, .12, 1.0,
        )

        alerts = evaluate_lanes(snapshot, profile, features, Thresholds())

        self.assertFalse([
            item for item in alerts
            if item.lane == "DIRECTIONAL_EXPANSION" and item.setup == "TREND ACCELERATION"
        ])

    def test_established_selloff_keeps_bearish_direction_through_a_small_pullback(self):
        stamp = datetime(2026, 11, 13, 10, 30, tzinfo=TZ)
        snapshot = StockSnapshot("MSFT", 496, 9_000_000, stamp, 504, 505, 505, 495.80)
        profile = replace(self.profile, symbol="MSFT", atr14=16.0,
                          minute_volume=tuple([50_000] * 390))
        features = MovementFeatures(
            450_000, .05, -.35, -.80, .03, .14, .30,
            .55, .82, 6, .83, 500, True, False, 30, True,
            -1.20, .45, .84, .02, .80,
        )

        alerts = evaluate_lanes(snapshot, profile, features, Thresholds())
        directional = [item for item in alerts if item.lane == "DIRECTIONAL_EXPANSION"]

        self.assertEqual(len(directional), 1)
        self.assertEqual(directional[0].direction, "BEARISH")
        self.assertEqual(directional[0].setup, "SUSTAINED TREND")

    def test_fast_liquid_impulse_does_not_require_fresh_daily_high(self):
        stamp = datetime(2026, 9, 24, 12, 17, tzinfo=TZ)
        snapshot = StockSnapshot("SMCI", 40.87, 12_000_000, stamp, 40.44, 41.43, 41.60, 39.85)
        profile = replace(self.profile, atr14=2.38, minute_volume=tuple([180_000] * 390))
        features = MovementFeatures(
            400_000, 1.73, 1.00, 1.00, 0.29, 0.17, 0.17,
            1.0, 0.40, 6, 0.89, 40.40, True, False, 3_600, False,
        )

        alerts = evaluate_lanes(snapshot, profile, features, Thresholds())

        directional = [item for item in alerts if item.lane == "DIRECTIONAL_EXPANSION"]
        self.assertEqual(len(directional), 1)
        self.assertTrue(directional[0].confirmation_ready)
        self.assertIn("fast liquid impulse", directional[0].reasons)

    def test_qcom_opening_drive_releases_an_alert(self):
        profile = replace(
            self.profile,
            symbol="QCOM",
            atr14=9.30,
            minute_volume=tuple([100_000] * 390),
            move_5m_pct=tuple([0.25] * 390),
        )
        prices = [195.42, 195.725, 195.28, 195.325, 196.25, 197.10, 198.3395, 198.5046]
        rolling = RollingStockState()
        thresholds = Thresholds()

        with tempfile.TemporaryDirectory() as directory:
            book = CandidateBook(f"{directory}/candidates.json")
            ready = []
            high = 0.0
            low = float("inf")
            for offset, price in enumerate(prices):
                stamp = datetime(2026, 9, 25, 9, 30, tzinfo=TZ) + timedelta(minutes=offset)
                high = max(high, price)
                low = min(low, price)
                snapshot = StockSnapshot(
                    "QCOM", price, 400_000 + offset * 200_000, stamp,
                    prices[0], 194.26, high, low,
                )
                features = rolling.features(snapshot, profile)
                proposals = evaluate_lanes(snapshot, profile, features, thresholds)
                ready.extend(book.observe(snapshot, proposals, features, profile.atr14, thresholds))
                rolling.record(snapshot)

        self.assertTrue(ready)
        self.assertLessEqual(ready[0].snapshot.timestamp.time(), datetime(2026, 9, 25, 9, 37).time())

    def test_mrna_opening_spike_releases_on_explosive_confirmation(self):
        profile = replace(
            self.profile,
            symbol="MRNA",
            atr14=11.40,
            minute_volume=tuple([200_000] * 390),
            move_5m_pct=tuple([0.45] * 390),
        )
        prices = [198.72, 199.3151, 198.695, 198.69, 199.61, 200.415, 201.245, 202.91]
        rolling = RollingStockState()
        thresholds = Thresholds()

        with tempfile.TemporaryDirectory() as directory:
            book = CandidateBook(f"{directory}/candidates.json")
            ready = []
            high = 0.0
            low = float("inf")
            for offset, price in enumerate(prices):
                stamp = datetime(2026, 9, 29, 9, 30, tzinfo=TZ) + timedelta(minutes=offset)
                high = max(high, price)
                low = min(low, price)
                snapshot = StockSnapshot(
                    "MRNA", price, 500_000 + offset * 250_000, stamp,
                    prices[0], 197.29, high, low,
                )
                features = rolling.features(snapshot, profile)
                proposals = evaluate_lanes(snapshot, profile, features, thresholds)
                ready.extend(book.observe(snapshot, proposals, features, profile.atr14, thresholds))
                rolling.record(snapshot)

        self.assertTrue(ready)
        self.assertLessEqual(ready[0].snapshot.timestamp.time(), datetime(2026, 9, 29, 9, 37).time())

    def test_accelerated_directional_candidate_does_not_wait_two_minutes(self):
        stamp = datetime(2026, 9, 29, 10, 17, tzinfo=TZ)
        snapshot = StockSnapshot("ORCL", 137.30, 8_000_000, stamp, 133.08, 132.60, 137.30, 132.80)
        alert = VolumeAlert(
            snapshot, Severity.HIGH, "BULLISH", "DIRECTIONAL EXPANSION", (),
            1.4, 1.8, 500_000, 68_000_000, 1.67, 5.0, .26, .35, .50,
            lane="DIRECTIONAL_EXPANSION", score=70, confirmation_ready=False,
            efficiency=.86, directional_bars=2, vwap=135.0,
        )
        features = MovementFeatures(500_000, 1.67, 2.0, 2.2, .26, .3, .35, .86, .75, 2, .60, 135, True, True, 0, True)

        with tempfile.TemporaryDirectory() as directory:
            book = CandidateBook(f"{directory}/candidates.json")
            ready = book.observe(snapshot, [alert], features, 9.0, Thresholds())

        self.assertEqual(ready, [alert])

    def test_accelerated_volume_candidate_requires_real_movement(self):
        stamp = datetime(2026, 9, 29, 10, 6, tzinfo=TZ)
        snapshot = StockSnapshot("BE", 291.87, 8_000_000, stamp, 278.44, 273, 291.87, 278)
        moving = VolumeAlert(
            snapshot, Severity.HIGH, "BULLISH", "VOLUME IGNITION", (),
            3.2, 3.4, 200_000, 58_000_000, .72, 2.1, .16, .60, .70,
            score=85, confirmation_ready=True, efficiency=.80, directional_bars=2,
        )
        stale = replace(moving, price_change_5m_pct=.05, speed_ratio=.2)
        features = MovementFeatures(200_000, .72, 1, 1.2, .16, .2, .25, .8, .75, 2, .7, 290, True, True, 0, True)

        with tempfile.TemporaryDirectory() as directory:
            fast_book = CandidateBook(f"{directory}/fast.json")
            stale_book = CandidateBook(f"{directory}/stale.json")
            self.assertEqual(fast_book.observe(snapshot, [moving], features, 20, Thresholds()), [moving])
            self.assertEqual(stale_book.observe(snapshot, [stale], features, 20, Thresholds()), [])

    def test_accelerated_reversal_releases_without_restarting_timer(self):
        stamp = datetime(2026, 9, 29, 9, 42, tzinfo=TZ)
        bearish_snapshot = StockSnapshot("MSFT", 504.05, 4_000_000, stamp, 507.50, 509.20, 508.30, 504.05)
        bearish = VolumeAlert(
            bearish_snapshot, Severity.HIGH, "BEARISH", "DIRECTIONAL EXPANSION", (),
            .8, 1.0, 300_000, 150_000_000, -.43, 1.58, .24, .28, .35,
            lane="DIRECTIONAL_EXPANSION", score=88, confirmation_ready=True,
            efficiency=.80, directional_bars=4, vwap=506,
        )
        bullish_snapshot = replace(
            bearish_snapshot,
            price=508.345,
            volume=7_000_000,
            timestamp=datetime(2026, 9, 29, 10, 23, tzinfo=TZ),
            high_price=508.345,
            low_price=502.54,
        )
        bullish = replace(
            bearish,
            snapshot=bullish_snapshot,
            direction="BULLISH",
            price_change_5m_pct=.50,
            move_5m_atr=.25,
            score=82,
            confirmation_ready=False,
            efficiency=.86,
            directional_bars=4,
        )
        features = MovementFeatures(300_000, .50, .70, .80, .25, .35, .40, .86, .80, 4, .80, 506, True, True, 0, True)

        with tempfile.TemporaryDirectory() as directory:
            book = CandidateBook(f"{directory}/candidates.json")
            book._arm(bearish)
            book.mark_alerted(bearish)
            ready = book.observe(bullish_snapshot, [bullish], features, 10, Thresholds())

        self.assertEqual(ready, [bullish])

    def test_fast_impulse_still_requires_meaningful_liquidity(self):
        stamp = datetime(2026, 9, 24, 12, 17, tzinfo=TZ)
        snapshot = StockSnapshot("SMCI", 40.87, 200_000, stamp, 40.44, 41.43, 41.60, 39.85)
        profile = replace(self.profile, atr14=2.38, minute_volume=tuple([5_000] * 390))
        features = MovementFeatures(
            20_000, 1.73, 1.80, 1.90, 0.29, 0.30, 0.34,
            1.0, 0.82, 6, 0.89, 40.40, True, False, 3_600, False,
        )

        alerts = evaluate_lanes(snapshot, profile, features, Thresholds())

        self.assertFalse([item for item in alerts if item.lane == "DIRECTIONAL_EXPANSION"])

    def test_candidate_confirms_once_and_does_not_repeat(self):
        stamp = datetime(2026, 9, 23, 9, 44, tzinfo=TZ)
        snapshot = StockSnapshot("META", 761, 2_000_000, stamp, 747, 740, 762, 739)
        alert = evaluate(snapshot, replace(self.profile, atr14=10), 500_000, 1.0, Thresholds(min_5m_dollar_volume=1))
        alert = replace(alert, lane="DIRECTIONAL_EXPANSION", score=90, confirmation_ready=True)
        features = MovementFeatures(500_000, 1, 2, 3, .2, .3, .4, .8, .8, 4, .8, 755, True, True, 30, True)
        with tempfile.TemporaryDirectory() as directory:
            book = CandidateBook(f"{directory}/candidates.json")
            thresholds = Thresholds(candidate_confirm_seconds=120)
            self.assertEqual(book.observe(snapshot, [alert], features, 10, thresholds), [])
            middle_snapshot = replace(snapshot, timestamp=stamp + timedelta(seconds=60), price=762)
            middle_alert = replace(alert, snapshot=middle_snapshot)
            self.assertEqual(book.observe(middle_snapshot, [middle_alert], features, 10, thresholds), [])
            later_snapshot = replace(snapshot, timestamp=stamp + timedelta(seconds=120), price=763)
            later_alert = replace(alert, snapshot=later_snapshot)
            ready = book.observe(later_snapshot, [later_alert], features, 10, thresholds)
            self.assertEqual(len(ready), 1)
            book.mark_alerted(ready[0])
            self.assertEqual(book.observe(replace(later_snapshot, timestamp=stamp + timedelta(seconds=180)), [later_alert], features, 10, thresholds), [])

    def test_mature_directional_candidate_alerts_immediately(self):
        stamp = datetime(2026, 9, 24, 14, 58, 59, tzinfo=TZ)
        snapshot = StockSnapshot("AMD", 628.69, 8_000_000, stamp, 600.27, 614.92, 628.80, 599.24)
        profile = replace(self.profile, atr14=25.99, minute_volume=tuple([40_000] * 390))
        features = MovementFeatures(500_000, .4, .6, .8, .1, .15, .2, .9, 1, 10, 1, 620, True, False, 30, True)
        alert = [
            item for item in evaluate_lanes(snapshot, profile, features, Thresholds(min_5m_dollar_volume=1))
            if item.lane == "DIRECTIONAL_EXPANSION"
        ][0]

        with tempfile.TemporaryDirectory() as directory:
            book = CandidateBook(f"{directory}/candidates.json")
            ready = book.observe(snapshot, [alert], features, 25.99, Thresholds())

            self.assertEqual(len(ready), 1)

    def test_armed_candidate_releases_when_directional_move_matures(self):
        stamp = datetime(2026, 9, 24, 12, 16, tzinfo=TZ)
        snapshot = StockSnapshot("SMCI", 40.81, 12_000_000, stamp, 40.44, 41.43, 41.60, 39.85)
        alert = VolumeAlert(
            snapshot, Severity.EXTREME, "BULLISH", "DIRECTIONAL EXPANSION", (),
            0.70, 1.10, 400_000, 16_000_000, 1.62, 3.0, .20, .16, .74,
            lane="DIRECTIONAL_EXPANSION", score=95, confirmation_ready=True,
            efficiency=.82, directional_bars=5, vwap=40.4,
        )
        features = MovementFeatures(400_000, 1.62, 1.75, 1.85, .27, .29, .32, 1, .82, 5, .89, 40.4, True, False, 3_600, False)

        with tempfile.TemporaryDirectory() as directory:
            book = CandidateBook(f"{directory}/candidates.json")
            self.assertEqual(book.observe(snapshot, [alert], features, 2.38, Thresholds()), [])
            mature_snapshot = replace(snapshot, timestamp=stamp + timedelta(minutes=1), price=40.87)
            mature_alert = replace(alert, snapshot=mature_snapshot, directional_bars=6)

            ready = book.observe(mature_snapshot, [mature_alert], replace(features, directional_bars=6), 2.38, Thresholds())

            self.assertEqual(len(ready), 1)

    def test_active_candidate_realerts_after_consolidation_breakout(self):
        stamp = datetime(2026, 9, 24, 9, 33, tzinfo=TZ)
        profile = replace(
            self.profile,
            atr14=15.6,
            minute_volume=tuple([20_000] * 390),
            move_5m_pct=tuple([0.10] * 390),
        )
        snapshot = StockSnapshot("NBIS", 240, 5_000_000, stamp, 230, 226, 240, 229)
        alert = evaluate(snapshot, profile, 1_000_000, 2.0, Thresholds(min_5m_dollar_volume=1))
        self.assertIsNotNone(alert)
        alert = replace(alert, lane="DIRECTIONAL_EXPANSION", score=100, confirmation_ready=True)
        moving = MovementFeatures(1_000_000, 2, 3, 4, .3, .4, .5, .8, .8, 4, .8, 238, True, True, 30, True)
        pullback = replace(moving, move_5m_atr=.10, fresh_level_break=False)
        thresholds = Thresholds(candidate_confirm_seconds=0, consolidation_retrace_atr=.15, rearm_break_atr=.10)

        with tempfile.TemporaryDirectory() as directory:
            book = CandidateBook(f"{directory}/candidates.json")
            book.observe(snapshot, [alert], moving, profile.atr14, thresholds)
            ready = book.observe(replace(snapshot, timestamp=stamp + timedelta(seconds=30)), [alert], moving, profile.atr14, thresholds)
            book.mark_alerted(ready[0])
            book.observe(replace(snapshot, price=242, timestamp=stamp + timedelta(minutes=1)), [], moving, profile.atr14, thresholds)
            book.observe(replace(snapshot, price=238.5, timestamp=stamp + timedelta(minutes=2)), [], pullback, profile.atr14, thresholds)
            breakout_snapshot = replace(snapshot, price=244, timestamp=stamp + timedelta(minutes=3))
            breakout_alert = replace(alert, snapshot=breakout_snapshot)

            breakout = book.observe(breakout_snapshot, [breakout_alert], moving, profile.atr14, thresholds)

            self.assertEqual(len(breakout), 1)
            self.assertEqual(breakout[0].snapshot.price, 244)

    def test_elevated_tod_rvol_bootstraps_transitioning_mover(self):
        scanner = VolumeScanner.__new__(VolumeScanner)
        scanner.settings = Settings()
        scanner.client = Mock()
        scanner.rolling = RollingStockState()
        scanner.bootstrapped = set()
        stamp = datetime(2026, 9, 18, 10, 12, 30, tzinfo=TZ)
        profile = replace(
            self.profile,
            atr14=27.0,
            minute_volume=tuple([100_000] * 390),
        )
        snapshot = StockSnapshot(
            "META", 750, 9_000_000, stamp, 747.6, 736.6, 764, 739,
        )
        scanner.client.price_history.return_value = [
            Candle(stamp - timedelta(minutes=15), 751, 752, 750, 751, 200_000),
            Candle(stamp - timedelta(minutes=14), 751, 752, 749, 750, 180_000),
        ]

        scanner.bootstrap_mover(snapshot, profile)

        scanner.client.price_history.assert_called_once_with("META", calendar_days=2, include_extended=True)
        self.assertIn("META", scanner.bootstrapped)
        self.assertEqual(len(scanner.rolling.snapshots["META"]), 2)

    def test_inactive_symbol_can_be_reconsidered_for_bootstrap(self):
        scanner = VolumeScanner.__new__(VolumeScanner)
        scanner.settings = Settings()
        scanner.client = Mock()
        scanner.rolling = RollingStockState()
        scanner.bootstrapped = set()
        stamp = datetime(2026, 9, 18, 10, 12, 30, tzinfo=TZ)
        profile = replace(self.profile, atr14=27.0, minute_volume=tuple([100_000] * 390))
        quiet = StockSnapshot("META", 748, 1_000_000, stamp, 747.6, 736.6, 750, 746)
        active = replace(quiet, price=741, volume=9_000_000, timestamp=stamp + timedelta(seconds=30), low_price=740)
        scanner.client.price_history.return_value = [
            Candle(stamp - timedelta(minutes=15), 751, 752, 750, 751, 200_000),
        ]

        scanner.bootstrap_mover(quiet, profile)
        scanner.bootstrap_mover(active, profile)

        scanner.client.price_history.assert_called_once_with("META", calendar_days=2, include_extended=True)
        self.assertIn("META", scanner.bootstrapped)

    def test_premarket_profile_warmup_runs_once_per_session(self):
        scanner = VolumeScanner.__new__(VolumeScanner)
        scanner.settings = Settings(universe={"QCOM", "SMCI"})
        scanner.profiles = Mock()
        scanner.profiles.fresh.return_value = False
        scanner.refresh_profile = Mock(side_effect=lambda symbol, today: object())
        scanner.prewarmed_on = None

        with patch("app.scanner.datetime") as current:
            current.now.return_value.date.return_value = self.today
            scanner.prewarm_profiles()
            scanner.prewarm_profiles()

        self.assertEqual(scanner.refresh_profile.call_count, 2)


if __name__ == "__main__":
    unittest.main()
