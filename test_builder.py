import datetime
import contextlib
import io
import json
import os
import tempfile
import unittest
import urllib.parse
from unittest import mock

import builder


class EiaOilFetchTest(unittest.TestCase):
    def setUp(self):
        self.cache_dir = tempfile.TemporaryDirectory()
        self.previous_key = builder.EIA_KEY
        self.previous_cache_dir = builder.EIA_CACHE_DIR
        self.previous_refresh = builder.EIA_MIN_REFRESH_SECONDS
        self.previous_meta = dict(builder.EIA_FETCH_META)
        builder.EIA_KEY = "test-eia-secret"
        builder.EIA_CACHE_DIR = self.cache_dir.name
        builder.EIA_MIN_REFRESH_SECONDS = 14400
        builder.EIA_FETCH_META.clear()

    def tearDown(self):
        builder.EIA_KEY = self.previous_key
        builder.EIA_CACHE_DIR = self.previous_cache_dir
        builder.EIA_MIN_REFRESH_SECONDS = self.previous_refresh
        builder.EIA_FETCH_META.clear()
        builder.EIA_FETCH_META.update(self.previous_meta)
        self.cache_dir.cleanup()

    @staticmethod
    def payload(series="RBRTE", frequency="daily"):
        return {
            "response": {
                "frequency": frequency,
                "data": [
                    {
                        "period": "2026-07-27",
                        "series": series,
                        "units": "$/BBL",
                        "value": "91.82",
                    },
                    {
                        "period": "2026-07-24",
                        "series": series,
                        "units": "$/BBL",
                        "value": "100.31",
                    },
                    {
                        "period": "2026-07-28",
                        "series": "AUTRE",
                        "units": "$/BBL",
                        "value": "999",
                    },
                    {
                        "period": "2026-07-28",
                        "series": series,
                        "units": "EUR/BBL",
                        "value": "999",
                    },
                ],
            },
        }

    def test_native_route_validates_series_frequency_and_units(self):
        with mock.patch.object(builder, "http_json", return_value=self.payload()) as get:
            pairs = builder.fetch_eia_oil_spot("RBRTE", length=2)

        self.assertEqual(
            pairs,
            [
                (datetime.date(2026, 7, 24), 100.31),
                (datetime.date(2026, 7, 27), 91.82),
            ],
        )
        url = get.call_args.args[0]
        parsed = urllib.parse.urlparse(url)
        query = urllib.parse.parse_qs(parsed.query)
        self.assertEqual(parsed.path, "/v2/petroleum/pri/spt/data/")
        self.assertEqual(query["frequency"], ["daily"])
        self.assertEqual(query["facets[series][]"], ["RBRTE"])
        self.assertEqual(query["data[0]"], ["value"])
        self.assertEqual(query["length"], ["2"])

    def test_cache_caps_network_calls_and_contains_no_key(self):
        with mock.patch.object(builder, "http_json", return_value=self.payload()) as get:
            first = builder.fetch_eia_oil_spot("RBRTE")
            self.assertEqual(builder.EIA_FETCH_META["RBRTE"]["refresh_mode"], "network")
            second = builder.fetch_eia_oil_spot("RBRTE")

        self.assertEqual(first, second)
        self.assertEqual(get.call_count, 1)
        self.assertEqual(builder.EIA_FETCH_META["RBRTE"]["refresh_mode"], "cache")
        cache_path = os.path.join(self.cache_dir.name, "RBRTE.json")
        with open(cache_path, "r", encoding="utf-8") as handle:
            raw = handle.read()
        self.assertNotIn(builder.EIA_KEY, raw)
        self.assertNotIn("api_key", raw)
        self.assertEqual(json.loads(raw)["schema"], builder.EIA_CACHE_SCHEMA)

    def test_failed_request_is_not_retried(self):
        with mock.patch.object(
                builder, "http_json", side_effect=RuntimeError("EIA unavailable")) as get:
            with self.assertRaisesRegex(RuntimeError, "EIA unavailable"):
                builder.fetch_eia_oil_spot("RWTC")
        self.assertEqual(get.call_count, 1)

    def test_eia_timeout_retries_once_and_caches_the_official_response(self):
        timeout = builder.urllib.error.URLError(TimeoutError("timed out"))
        with mock.patch.object(builder, "http_json", side_effect=[timeout, self.payload()]) as get:
            points = builder.fetch_eia_oil_spot("RBRTE")
            self.assertEqual(points, builder.fetch_eia_oil_spot("RBRTE"))
        self.assertEqual(get.call_count, 2)
        self.assertEqual(get.call_args.kwargs, {"timeout": min(5, builder.HTTP_TIMEOUT)})

    def test_persistent_eia_timeout_does_not_create_a_cache(self):
        with mock.patch.object(builder, "http_json", side_effect=TimeoutError("timed out")) as get:
            with self.assertRaises(TimeoutError):
                builder.fetch_eia_oil_spot("RWTC")
        self.assertEqual(get.call_count, 2)
        self.assertIsNone(builder._read_eia_cache("RWTC"))

    def test_rejects_non_daily_payload(self):
        with mock.patch.object(
                builder, "http_json", return_value=self.payload(frequency="weekly")):
            with self.assertRaisesRegex(RuntimeError, "fréquence"):
                builder.fetch_eia_oil_spot("RBRTE")

    def test_official_extremes_survive_collection_cache_and_scoring(self):
        # Historique synthétique de test + points EIA de septembre 2026 ayant
        # déclenché l'incident : le filtre MAD supprimait les derniers points.
        start = datetime.date(2026, 7, 1)
        pairs = [(start + datetime.timedelta(days=i), 75.0 + i % 5) for i in range(40)]
        pairs += [(datetime.date(2026, 9, day), value) for day, value in (
            (9, 109.51), (10, 120.98), (11, 118.06), (14, 121.25), (15, 130.80),
        )]
        payload = self.payload()
        payload["response"]["data"] = [
            {"period": day.isoformat(), "series": "RBRTE", "units": "$/BBL", "value": str(value)}
            for day, value in reversed(pairs)
        ]
        with mock.patch.object(builder, "http_json", return_value=payload) as get:
            fetched = builder.fetch_eia_oil_spot("RBRTE")
            cached = builder.fetch_eia_oil_spot("RBRTE")
        self.assertEqual(get.call_count, 1)
        self.assertEqual(fetched, pairs)
        self.assertEqual(cached, pairs)
        row = builder.build_series(cached, "$/bbl", 1.0, "Brent")
        self.assertEqual(row["date"], "2026-09-15")
        self.assertEqual(row["value"], 130.80)
        self.assertEqual(row["spark"][-2:], [121.25, 130.80])
        self.assertIsNotNone(row["score"])

    def test_valid_negative_prices_are_kept_but_nonfinite_values_are_not(self):
        payload = self.payload(series="RWTC")
        for i, value in enumerate(("-37.63", "NaN", "Infinity", "-Infinity", None)):
            payload["response"]["data"].append({
                "period": f"2026-07-{28 + i:02d}", "series": "RWTC",
                "units": "$/BBL", "value": value,
            })
        with mock.patch.object(builder, "http_json", return_value=payload):
            pairs = builder.fetch_eia_oil_spot("RWTC")
        self.assertEqual(pairs[-1], (datetime.date(2026, 7, 28), -37.63))
        self.assertEqual(len(pairs), 3)

    def test_other_eia_series_keep_extremes_and_reject_nonfinite_values(self):
        rows = [{"period": f"2026-07-{i + 1:02d}", "value": 2.0 + i % 3} for i in range(20)]
        rows += [
            {"period": "2026-07-21", "value": 30.0},
            {"period": "2026-07-22", "value": "NaN"},
            {"period": "2026-07-23", "value": "Infinity"},
        ]
        with mock.patch.object(builder, "http_json", return_value={"response": {"data": rows}}):
            pairs = builder.fetch_eia_series("NG.RNGWHHD.D")
        self.assertEqual(len(pairs), 21)
        self.assertEqual(pairs[-1], (datetime.date(2026, 7, 21), 30.0))

    def write_legacy_cache(self):
        path = builder._eia_cache_path("RBRTE")
        with open(path, "w", encoding="utf-8") as handle:
            json.dump({
                "schema": "l0g-energie/eia-cache/v1", "series": "RBRTE",
                "checked_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                "pairs": [["2026-07-24", 100.31]],
            }, handle)
        return path

    def test_recent_legacy_cache_is_refetched_instead_of_relabelled(self):
        path = self.write_legacy_cache()
        with mock.patch.object(builder, "http_json", return_value=self.payload()) as get:
            pairs = builder.fetch_eia_oil_spot("RBRTE")
        self.assertEqual(get.call_count, 1)
        self.assertEqual(pairs[-1][0], datetime.date(2026, 7, 27))
        with open(path, encoding="utf-8") as handle:
            self.assertEqual(json.load(handle)["schema"], builder.EIA_CACHE_SCHEMA)

    def test_failed_migration_never_returns_the_legacy_cache(self):
        self.write_legacy_cache()
        with mock.patch.object(builder, "http_json", side_effect=RuntimeError("EIA unavailable")):
            with self.assertRaisesRegex(RuntimeError, "EIA unavailable"):
                builder.fetch_eia_oil_spot("RBRTE")


class OilProvenanceTest(unittest.TestCase):
    def setUp(self):
        self.previous_meta = dict(builder.EIA_FETCH_META)
        builder.EIA_FETCH_META.clear()

    def tearDown(self):
        builder.EIA_FETCH_META.clear()
        builder.EIA_FETCH_META.update(self.previous_meta)

    def test_eia_delayed_point_is_visible_in_snapshot(self):
        today = datetime.datetime.now(datetime.timezone.utc).date()
        point = (today - datetime.timedelta(days=4)).isoformat()
        builder.EIA_FETCH_META["RBRTE"] = {
            "checked_at": "2026-08-03T08:00:00Z",
            "refresh_mode": "network",
        }
        series = {
            "brent": {"date": point, "stale": False},
            "wti": {"date": point, "stale": False},
        }
        notes = []
        builder.annotate_oil_provenance(series, notes)

        self.assertEqual(series["brent"]["quality_status"], "official-delayed")
        self.assertIn("source EIA quotidienne officielle différée", series["wti"]["source_warning"])
        self.assertEqual(series["brent"]["tip_source"], "eia")
        self.assertEqual(series["brent"]["source_series"], "RBRTE")
        self.assertEqual(series["brent"]["source_refresh_mode"], "network")
        self.assertFalse(series["brent"]["stale"])
        self.assertEqual(len(notes), 2)

    def test_recent_eia_point_is_nominal(self):
        today = datetime.datetime.now(datetime.timezone.utc).date()
        point = (today - datetime.timedelta(days=2)).isoformat()
        series = {"brent": {"date": point, "stale": False}}
        builder.annotate_oil_provenance(series, [])

        self.assertEqual(series["brent"]["quality_status"], "nominal")
        self.assertIsNone(series["brent"]["source_warning"])

    def test_cached_current_error_is_not_masked(self):
        today = datetime.datetime.now(datetime.timezone.utc).date().isoformat()
        warning = "brent indisponible: timeout"
        series = {
            "brent": {
                "date": today,
                "stale": False,
                "quality_status": "cached-current",
                "source_warning": warning,
            },
        }
        builder.annotate_oil_provenance(series, [])

        self.assertEqual(series["brent"]["quality_status"], "cached-current")
        self.assertEqual(series["brent"]["source_warning"], warning)
        self.assertEqual(series["brent"]["tip_source"], "eia")


class CachedFallbackTest(unittest.TestCase):
    def test_current_cached_value_remains_eligible(self):
        today = datetime.datetime.now(datetime.timezone.utc).date().isoformat()
        fallback = builder.cached_fallback(
            {"date": today, "score": 74.0, "stale": False},
            "elec_fr indisponible: timeout",
            max_age_days=1,
        )

        self.assertFalse(fallback["stale"])
        self.assertEqual(fallback["quality_status"], "cached-current")
        self.assertEqual(fallback["age_days"], 0)
        composite, subindices = builder.composite({
            "elec_fr": fallback,
            "elec_de": {"score": 80.0, "stale": False},
        })
        self.assertEqual(subindices["electricite"]["score"], 77.0)
        self.assertEqual(composite["score"], 77.0)

    def test_expired_cached_value_is_excluded(self):
        old = (
            datetime.datetime.now(datetime.timezone.utc).date()
            - datetime.timedelta(days=3)
        ).isoformat()
        fallback = builder.cached_fallback(
            {"date": old, "score": 74.0, "stale": False},
            "elec_fr indisponible: timeout",
            max_age_days=1,
        )

        self.assertTrue(fallback["stale"])
        self.assertEqual(fallback["quality_status"], "stale")
        composite, subindices = builder.composite({
            "elec_fr": fallback,
            "elec_de": {"score": 80.0, "stale": False},
        })
        self.assertEqual(subindices["electricite"]["score"], 80.0)
        self.assertEqual(composite["score"], 80.0)


class OilSpreadTest(unittest.TestCase):
    def pairs(self, age, value=80.0):
        latest = datetime.datetime.now(datetime.timezone.utc).date() - datetime.timedelta(days=age)
        return [(latest - datetime.timedelta(days=39-i), value + i % 5) for i in range(40)]

    def test_stale_common_date_is_excluded_from_composite(self):
        spread = builder.derived_spread(self.pairs(11, 100), self.pairs(2), "$/bbl", "Spread")
        self.assertTrue(spread["stale"])
        self.assertEqual(spread["quality_status"], "stale")
        self.assertIsNotNone(spread["source_warning"])
        comp, sub = builder.composite({"brent_wti_spread": spread, "wti": {"score": 40.0}})
        self.assertEqual(sub["petrole"]["score"], 40.0)
        self.assertEqual(comp["score"], 40.0)

    def test_fresh_tips_do_not_hide_an_old_common_date(self):
        old = self.pairs(11)
        today = datetime.datetime.now(datetime.timezone.utc).date()
        a = old + [(today - datetime.timedelta(days=1), 90.0)]
        b = old + [(today, 80.0)]
        spread = builder.derived_spread(a, b, "$/bbl", "Spread")
        self.assertTrue(spread["stale"])
        self.assertEqual(spread["age_days"], 11)

    def test_ten_day_boundary_and_empty_intersection(self):
        spread = builder.derived_spread(self.pairs(10), self.pairs(10), "$/bbl", "Spread")
        self.assertFalse(spread["stale"])
        self.assertEqual(spread["quality_status"], "official-delayed")
        empty = builder.derived_spread([], self.pairs(2), "$/bbl", "Spread")
        self.assertTrue(empty["stale"])
        self.assertIsNone(empty["score"])


class EiaSnapshotMigrationTest(unittest.TestCase):
    def collect_with_failure(self, previous, oil_pairs=None):
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(builder, "load_previous", return_value={"series": previous}))
            for name in ("fetch_brent", "fetch_wti", "fetch_eia_series", "fetch_gie_eu_storage",
                         "fetch_entsoe_dayahead", "fetch_cftc_net", "fetch_odre_france"):
                stack.enter_context(mock.patch.object(builder, name, side_effect=RuntimeError("offline")))
            if oil_pairs is not None:
                stack.enter_context(mock.patch.object(builder, "fetch_brent", return_value=oil_pairs))
                stack.enter_context(mock.patch.object(builder, "fetch_wti", return_value=oil_pairs))
            stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
            return builder.collect()

    def test_successful_collection_exports_policy_and_common_date(self):
        latest = datetime.datetime.now(datetime.timezone.utc).date() - datetime.timedelta(days=2)
        pairs = [(latest - datetime.timedelta(days=39-i), 80.0 + i % 5) for i in range(40)]
        series, _ = self.collect_with_failure({}, pairs)
        for name in ("brent", "wti"):
            self.assertEqual(series[name]["source_data_policy"], builder.EIA_DATA_POLICY)
            self.assertEqual(series[name]["date"], latest.isoformat())
        self.assertEqual(series["brent_wti_spread"]["date"], latest.isoformat())
        self.assertFalse(series["brent_wti_spread"]["stale"])

    def test_old_filtered_snapshot_cannot_reenter_scoring_on_failure(self):
        today = datetime.datetime.now(datetime.timezone.utc).date().isoformat()
        previous = {name: {"date": today, "score": 80, "stale": False}
                    for name in ("brent", "wti", "henry_hub", "crude_stocks_us", "brent_wti_spread")}
        series, notes = self.collect_with_failure(previous)
        for name in previous:
            self.assertNotIn(name, series)
        self.assertTrue(any("ancien snapshot EIA filtré non réutilisable" in note for note in notes))
        self.assertIsNone(builder.composite(series)[0]["score"])

    def test_corrected_snapshot_still_has_a_bounded_fallback(self):
        today = datetime.datetime.now(datetime.timezone.utc).date()
        previous = {"brent": {
            "date": today.isoformat(), "score": 80, "stale": False,
            "source_data_policy": builder.EIA_DATA_POLICY,
        }}
        series, _ = self.collect_with_failure(previous)
        self.assertEqual(series["brent"]["quality_status"], "cached-current")
        self.assertEqual(builder.composite(series)[0]["score"], 80)
        previous["brent"]["date"] = (today - datetime.timedelta(days=11)).isoformat()
        series, _ = self.collect_with_failure(previous)
        self.assertTrue(series["brent"]["stale"])
        self.assertIsNone(builder.composite(series)[0]["score"])


class SourcePolicyTest(unittest.TestCase):
    def test_builder_contains_no_unofficial_oil_provider(self):
        with open(builder.__file__, "r", encoding="utf-8") as handle:
            source = handle.read().lower()
        forbidden = (
            "oilprice" + "api.com",
            "finance." + "yahoo.com",
            "api." + "twelvedata.com",
            "oilprice_key",
            "twelvedata_key",
            "energie_yahoo_oil",
        )
        for marker in forbidden:
            self.assertNotIn(marker, source)


if __name__ == "__main__":
    unittest.main()
