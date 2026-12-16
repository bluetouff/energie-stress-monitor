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
        clock = mock.patch.object(builder, "datetime", wraps=datetime.datetime)
        self.clock = clock.start()
        self.addCleanup(clock.stop)
        self.now = datetime.datetime(2026, 7, 28, 12, tzinfo=datetime.timezone.utc)
        self.clock.now.return_value = self.now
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

    @staticmethod
    def history(series="RBRTE", age=1, count=900, end=datetime.date(2026, 7, 28)):
        weekly = series == "WCESTUS1"
        units = {"WCESTUS1": "MBBL", "RNGWHHD": "$/MMBTU"}.get(series, "$/BBL")
        return {"response": {
            "frequency": "weekly" if weekly else "daily",
            "data": [
                {"period": (end - datetime.timedelta(days=age + i * (7 if weekly else 1))).isoformat(),
                 "series": series, "units": units, "value": str(75 + i % 5)}
                for i in range(count)
            ],
        }}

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
        self.assertEqual(query["end"], ["2026-07-28"])

    def test_cache_caps_network_calls_and_contains_no_key(self):
        with mock.patch.object(builder, "http_json", return_value=self.history()) as get:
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

    def test_eia_timeout_is_retried_on_next_collection_only(self):
        timeout = builder.urllib.error.URLError(TimeoutError("timed out"))
        first, calls = self._brent_snapshot({}, [timeout])
        self.assertEqual(calls.call_count, 1)
        self.assertEqual(calls.call_args.kwargs, {"timeout": min(25, builder.HTTP_TIMEOUT)})
        self.assertTrue(first["brent"]["source_retry_pending"])
        self.assertEqual(first["brent"]["source_check_failures"], 1)
        self.clock.now.return_value += datetime.timedelta(minutes=30)
        current, calls = self._brent_snapshot(first, [self.history()])
        self.assertEqual(calls.call_count, 1)
        self.assertEqual(current["brent"]["source_check_failures"], 0)
        self.assertFalse(current["brent"]["source_retry_pending"])

    def test_persistent_eia_timeout_does_not_create_a_cache(self):
        with mock.patch.object(builder, "http_json", side_effect=TimeoutError("timed out")) as get:
            with self.assertRaises(TimeoutError):
                builder.fetch_eia_oil_spot("RWTC")
        self.assertEqual(get.call_count, 1)
        self.assertIsNone(builder._read_eia_cache("RWTC"))

    def test_rejects_non_daily_payload(self):
        with mock.patch.object(
                builder, "http_json", return_value=self.payload(frequency="weekly")):
            with self.assertRaisesRegex(RuntimeError, "invalid-frequency"):
                builder.fetch_eia_oil_spot("RBRTE")

    def test_official_extremes_survive_collection_cache_and_scoring(self):
        # Historique synthétique de test + points EIA de septembre 2026 ayant
        # déclenché l'incident : le filtre MAD supprimait les derniers points.
        self.clock.now.return_value = self.now.replace(month=9, day=16)
        start = datetime.date(2026, 7, 1)
        pairs = [(start + datetime.timedelta(days=i), 75.0 + i % 5) for i in range(-250, 40)]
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
            pairs = builder.fetch_eia_oil_spot("RWTC", length=10)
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
            pairs = builder.fetch_eia_series("NG.RNGWHHD.D", length=23)
        self.assertEqual(len(pairs), 21)
        self.assertEqual(pairs[-1], (datetime.date(2026, 7, 21), 30.0))

    def _brent_snapshot(self, previous, replies):
        # Exécuter le chemin réel pétrole + cache sans aucun accès réseau.
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(builder, "load_previous", return_value={"series": previous}))
            for name in ("fetch_wti", "fetch_eia_series", "fetch_gie_eu_storage", "fetch_entsoe_dayahead",
                         "fetch_cftc_net", "fetch_odre_france"):
                stack.enter_context(mock.patch.object(builder, name, side_effect=RuntimeError(
                    "private detail https://example.invalid/?access=private")))
            calls = stack.enter_context(mock.patch.object(builder, "http_json", side_effect=replies))
            log = stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
            series, notes = builder.collect()
        self.diagnostic = log.getvalue()
        output = json.dumps([series, notes]) + self.diagnostic
        self.assertNotIn("private", output)
        self.assertNotIn("https:", output)
        self.assertNotIn(builder.EIA_KEY, output)
        return series, calls

    def test_v2_without_query_proof_checked_once_then_cached_for_four_hours(self):
        path = builder._eia_cache_path("RBRTE")
        old_pairs = [(row["period"], row["value"]) for row in self.history(age=8)["response"]["data"]]
        with open(path, "w", encoding="utf-8") as handle:
            json.dump({"schema": builder.EIA_CACHE_SCHEMA, "series": "RBRTE",
                       "checked_at": self.now.isoformat(), "pairs": old_pairs}, handle)
        current, calls = self._brent_snapshot({}, [self.history()])
        self.assertEqual(calls.call_count, 1)
        self.assertEqual(current["brent"]["date"], "2026-07-27")
        self.assertEqual(current["brent"]["source_check_status"], "not-required")
        self.clock.now.return_value = self.now + datetime.timedelta(hours=3, minutes=59)
        cached, calls = self._brent_snapshot(current, [])
        self.assertEqual(calls.call_count, 0)
        self.assertEqual(cached["brent"]["source_refresh_mode"], "cache")
        self.assertEqual(cached["brent"]["source_checked_at"], current["brent"]["source_checked_at"])
        self.assertFalse(cached["brent"]["fallback_used"])
        self.clock.now.return_value = self.now + datetime.timedelta(hours=4)
        updated, calls = self._brent_snapshot(cached, [self.history()])
        self.assertEqual(calls.call_count, 1)
        self.assertEqual(updated["brent"]["source_refresh_mode"], "network")

    def test_slow_publication_confirmed_without_extending_observation_age(self):
        current, calls = self._brent_snapshot({}, [self.history(age=8), self.history(age=8, count=30)])
        checks = [urllib.parse.parse_qs(urllib.parse.urlsplit(c.args[0]).query) for c in calls.call_args_list]
        self.assertEqual([q["length"][0] for q in checks], ["900", "30"])
        self.assertEqual([q["end"][0] for q in checks], ["2026-07-28", "2026-07-28"])
        self.clock.now.return_value = self.now + datetime.timedelta(hours=2)
        cached, calls = self._brent_snapshot(current, [])
        self.assertEqual(calls.call_count, 0)
        for row in [current["brent"], cached["brent"]]:
            self.assertEqual(row["source_check_status"], "confirmed")
            self.assertEqual(row["source_history_date"], "2026-07-20")
            self.assertEqual(row["source_recent_date"], row["source_history_date"])
            self.assertEqual(row["quality_status"], "official-delayed")
            self.assertFalse(row["fallback_used"])
            self.assertEqual(row["age_days"], 8)

    def test_one_unavailable_probe_does_not_invalidate_complete_verified_history(self):
        current, calls = self._brent_snapshot({}, [self.history(age=4), TimeoutError("private detail")])
        self.assertEqual(calls.call_count, 2)
        self.assertEqual(calls.call_args.kwargs["timeout"], min(builder.HTTP_TIMEOUT, 5))
        cached, calls = self._brent_snapshot(current, [])
        self.assertEqual(calls.call_count, 0)
        for row in [current["brent"], cached["brent"]]:
            self.assertEqual(row["source_check_status"], "unavailable")
            self.assertIsNone(row["source_recent_date"])
            self.assertEqual(row["quality_status"], "official-delayed")
            self.assertFalse(row["fallback_used"])

    def test_disagreeing_windows_never_join_or_replace_an_existing_cache(self):
        current, _ = self._brent_snapshot({}, [self.history(age=7), self.history(age=7, count=30)])
        path = builder._eia_cache_path("RBRTE")
        with open(path, "rb") as handle:
            before = handle.read()
        self.clock.now.return_value = self.now + datetime.timedelta(hours=5)
        conflict, calls = self._brent_snapshot(current, [self.history(age=6), self.history(age=1, count=30)])
        self.assertEqual(calls.call_count, 2)
        repeated, calls = self._brent_snapshot(conflict, [])
        self.assertEqual(calls.call_count, 0)
        for row in [conflict["brent"], repeated["brent"]]:
            self.assertEqual(row["date"], "2026-07-21")
            self.assertEqual(row["source_history_date"], "2026-07-22")
            self.assertEqual(row["source_recent_date"], "2026-07-27")
            self.assertEqual(row["source_checked_at"], current["brent"]["source_checked_at"])
            self.assertEqual(row["source_check_status"], "divergent")
            self.assertEqual(row["quality_status"], "cached-current")
            self.assertTrue(row["fallback_used"])
        with open(path, "rb") as handle:
            self.assertEqual(handle.read(), before)
        self.clock.now.return_value += datetime.timedelta(hours=4)
        restored, calls = self._brent_snapshot(repeated, [self.history()])
        self.assertEqual(calls.call_count, 1)
        self.assertEqual(restored["brent"]["quality_status"], "nominal")
        self.assertFalse(restored["brent"]["fallback_used"])

    def test_same_tip_but_different_vintage_without_prior_history_is_unavailable(self):
        conflicting = self.history(age=6, count=30)
        conflicting["response"]["data"][4]["value"] = "23"
        current, calls = self._brent_snapshot({}, [self.history(age=6), conflicting])
        self.assertEqual(calls.call_count, 2)
        row = current["brent"]
        self.assertEqual(row["quality_status"], "unavailable")
        self.assertEqual(row["source_check_status"], "divergent")
        self.assertIsNone(row["score"])
        self.assertIsNone(builder._read_eia_cache("RBRTE"))

    def test_cache_and_snapshot_are_independent_guards_against_regression(self):
        current, _ = self._brent_snapshot({}, [self.history(age=2)])
        newest = dict(current["brent"], date="2026-07-27")
        cached, calls = self._brent_snapshot({"brent": newest}, [])
        self.assertEqual(calls.call_count, 0)
        self.assertEqual(cached["brent"]["date"], newest["date"])
        self.assertEqual(cached["brent"]["source_check_status"], "regressed")
        self.clock.now.return_value += datetime.timedelta(hours=4)
        for prev, expected in [({}, "2026-07-26"), (cached, "2026-07-27")]:
            result, calls = self._brent_snapshot(prev, [self.history(age=3), self.history(age=3, count=30)])
            self.assertEqual(calls.call_count, 2)
            self.assertEqual(result["brent"]["source_check_status"], "regressed")
            self.assertEqual(result["brent"]["date"], expected)
            self.assertTrue(result["brent"]["fallback_used"])
        self.assertEqual(builder._read_eia_cache("RBRTE")[1][-1][0].isoformat(), "2026-07-26")

    def test_failed_refresh_uses_verified_cache_and_sanitises_exception_text(self):
        first, _ = self._brent_snapshot({}, [self.history()])
        first.update({"co2_fr": {"date": "2026-07-28", "source_warning": "private text"}})
        self.clock.now.return_value += datetime.timedelta(hours=5)
        result, calls = self._brent_snapshot(first, [RuntimeError("https://example.invalid/?access=private")])
        self.assertEqual(calls.call_count, 1)
        self.assertEqual(result["brent"]["quality_status"], "cached-current")
        self.assertEqual(result["brent"]["source_checked_at"], first["brent"]["source_checked_at"])
        self.assertTrue(result["co2_fr"]["fallback_used"])

    def test_incident_ttl_starts_at_failure_and_never_renews_success(self):
        first, _ = self._brent_snapshot({}, [self.history()])
        self.clock.now.return_value += datetime.timedelta(hours=5)
        incident, calls = self._brent_snapshot(first, [TimeoutError("private")])
        self.assertEqual(calls.call_count, 1)
        self.assertEqual(calls.call_args.kwargs["timeout"], min(25, builder.HTTP_TIMEOUT))
        self.assertIn("history timeout", self.diagnostic)
        self.assertNotIn("timeout", json.dumps(incident))
        self.assertEqual(incident["brent"]["source_check_failures"], 1)
        self.assertTrue(incident["brent"]["source_retry_pending"])
        self.clock.now.return_value += datetime.timedelta(minutes=30)
        failure, calls = self._brent_snapshot(incident, [ConnectionResetError("private")])
        self.assertEqual(calls.call_count, 1)
        self.assertEqual(failure["brent"]["source_check_status"], "unavailable")
        self.assertEqual(failure["brent"]["source_check_failures"], 2)
        self.assertFalse(failure["brent"]["source_retry_pending"])
        self.assertEqual(failure["brent"]["source_check_at"], "2026-07-28T17:30:00Z")
        self.clock.now.return_value += datetime.timedelta(hours=3, minutes=59)
        cached, calls = self._brent_snapshot(failure, [])
        self.assertEqual(calls.call_count, 0)
        self.assertEqual(cached["brent"]["source_check_at"], failure["brent"]["source_check_at"])
        self.assertEqual(cached["brent"]["source_check_failures"], 2)
        self.assertFalse(cached["brent"]["source_retry_pending"])
        self.assertEqual(cached["brent"]["source_checked_at"], first["brent"]["source_checked_at"])
        self.assertTrue(cached["brent"]["fallback_used"])
        self.clock.now.return_value += datetime.timedelta(minutes=1)
        recovered, calls = self._brent_snapshot(cached, [self.history()])
        self.assertEqual(calls.call_count, 1)
        self.assertFalse(recovered["brent"]["fallback_used"])

    def test_retry_next_cycle_if_missing_or_fallback_expires_during_incident(self):
        missing, _ = self._brent_snapshot({}, [TimeoutError()])
        self.clock.now.return_value += datetime.timedelta(minutes=30)
        current, calls = self._brent_snapshot(missing, [self.history(age=10), self.history(age=10, count=30)])
        self.assertEqual(calls.call_count, 2)
        self.clock.now.return_value += datetime.timedelta(hours=11)
        failure, calls = self._brent_snapshot(current, [TimeoutError()])
        self.assertEqual(calls.call_count, 1)
        self.assertEqual(failure["brent"]["quality_status"], "cached-current")
        self.clock.now.return_value += datetime.timedelta(minutes=30)
        recovered, calls = self._brent_snapshot(failure, [self.history()])
        self.assertEqual(calls.call_count, 1)
        self.assertEqual(recovered["brent"]["quality_status"], "nominal")

    def test_first_activation_retries_unclassified_failure_only_once(self):
        current, _ = self._brent_snapshot({}, [self.history()])
        self.clock.now.return_value += datetime.timedelta(hours=5)
        previous, _ = self._brent_snapshot(current, [TimeoutError()])
        for field in ("source_check_failures", "source_retry_pending"):
            previous["brent"].pop(field)
        failed, calls = self._brent_snapshot(previous, [TimeoutError()])
        self.assertEqual(calls.call_count, 1)
        self.assertEqual(failed["brent"]["source_check_failures"], 2)
        self.assertFalse(failed["brent"]["source_retry_pending"])
        self.clock.now.return_value += datetime.timedelta(minutes=30)
        cached, calls = self._brent_snapshot(failed, [])
        self.assertEqual(calls.call_count, 0)
        self.assertEqual(cached["brent"]["date"], current["brent"]["date"])
        self.assertEqual(cached["brent"]["source_checked_at"], current["brent"]["source_checked_at"])

    def test_no_early_retry_on_rate_limit_even_without_prior_cache(self):
        error = builder.urllib.error.HTTPError("https://example.invalid/private", 429, "private", {}, None)
        first, calls = self._brent_snapshot({}, [error])
        self.assertEqual(calls.call_count, 1)
        self.assertIn("history http-429", self.diagnostic)
        self.assertNotIn("429", json.dumps(first))
        self.assertEqual(first["brent"]["source_check_failures"], 1)
        self.assertFalse(first["brent"]["source_retry_pending"])
        self.clock.now.return_value += datetime.timedelta(minutes=30)
        second, calls = self._brent_snapshot(first, [])
        self.assertEqual(calls.call_count, 0)
        self.assertEqual(second["brent"]["quality_status"], "unavailable")
        self.clock.now.return_value += datetime.timedelta(hours=3, minutes=30)
        restored, calls = self._brent_snapshot(second, [self.history()])
        self.assertEqual(calls.call_count, 1)
        self.assertEqual(restored["brent"]["source_check_failures"], 0)

    def test_server_error_allows_one_early_retry_but_rate_limit_cancels_it(self):
        current, _ = self._brent_snapshot({}, [self.history()])
        self.clock.now.return_value += datetime.timedelta(hours=4)
        for code, retry in [(503, True), (429, False)]:
            error = builder.urllib.error.HTTPError("https://example.invalid/private", code, "private", {}, None)
            current, calls = self._brent_snapshot(current, [error])
            self.assertEqual(calls.call_count, 1)
            self.assertEqual(current["brent"]["source_retry_pending"], retry)
            self.assertEqual(current["brent"]["quality_status"], "cached-current")
            self.assertNotIn("http-", json.dumps(current))
            self.clock.now.return_value += datetime.timedelta(minutes=30)
        cached, calls = self._brent_snapshot(current, [])
        self.assertEqual(calls.call_count, 0)
        self.assertEqual(cached["brent"]["source_check_failures"], 2)

    def test_diagnostics_follow_a_closed_list(self):
        with contextlib.redirect_stderr(io.StringIO()) as log:
            builder._eia_diagnostic("private", builder._EiaContractError("private"))
            builder._eia_diagnostic("RBRTE", builder._EiaContractError("invalid-unit"))
        self.assertEqual(log.getvalue().splitlines(), [
            "[warn] EIA unknown history invalid-history", "[warn] EIA RBRTE history invalid-unit",
        ])

    def test_repeated_transport_failure_without_a_valid_fallback_retries_next_cycle(self):
        previous = {}
        for step in (1, 2, 3):
            previous, calls = self._brent_snapshot(previous, [TimeoutError()])
            self.assertEqual(calls.call_count, 1)
            self.assertEqual(previous["brent"]["source_check_failures"], step)
            self.assertTrue(previous["brent"]["source_retry_pending"])
            self.clock.now.return_value += datetime.timedelta(minutes=30)

    def _timed_collection(self, previous, slow=False):
        elapsed = 0.0
        requests, following = [], []

        def eia(url, timeout):
            nonlocal elapsed
            parsed = urllib.parse.urlsplit(url)
            query = urllib.parse.parse_qs(parsed.query)
            code = (query["facets[series][]"][0] if "facets[series][]" in query
                    else parsed.path.split(".")[1])
            requests.append(code)
            elapsed += 25.6 if slow else 1.5
            if slow:
                raise TimeoutError()
            return self.history(code)

        def following_source(name):
            def fetch(*args):
                following.append((name, builder._HTTP_DEADLINE - elapsed))
                if name != "fetch_odre_france":
                    return [(self.now.date() - datetime.timedelta(days=i), 10 + i % 5)
                            for i in reversed(range(40))]
            return fetch

        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(builder, "monotonic", side_effect=lambda: elapsed))
            stack.enter_context(mock.patch.object(builder, "load_previous", return_value={"series": previous}))
            stack.enter_context(mock.patch.object(builder, "http_json", side_effect=eia))
            for name in ("fetch_gie_eu_storage", "fetch_entsoe_dayahead", "fetch_cftc_net", "fetch_odre_france"):
                stack.enter_context(mock.patch.object(builder, name, side_effect=following_source(name)))
            stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
            series, notes = builder.collect()
        return series, requests, following

    def test_two_timeouts_reserve_budget_for_scores_and_rotate_without_altering_cache(self):
        initial, calls, _ = self._timed_collection({})
        self.assertEqual(calls, ["RBRTE", "RWTC", "WCESTUS1", "RNGWHHD"])
        path = builder._eia_cache_path("PET.WCESTUS1.W")
        with open(path, "rb") as handle:
            before = handle.read()
        self.clock.now.return_value += datetime.timedelta(hours=4)
        delayed, calls, following = self._timed_collection(initial, slow=True)
        self.assertEqual(calls, ["RBRTE", "RWTC"])
        self.assertEqual([name for name, _ in following], [
            "fetch_gie_eu_storage", "fetch_entsoe_dayahead", "fetch_entsoe_dayahead",
            "fetch_cftc_net", "fetch_cftc_net", "fetch_odre_france",
        ])
        self.assertAlmostEqual(following[0][1], 98.8)
        self.assertEqual(builder.composite(delayed)[1]["positionnement"]["included"],
                         ["cftc_wti_net", "cftc_natgas_net"])
        for name in ["crude_stocks_us", "henry_hub"]:
            self.assertTrue(delayed[name]["source_check_deferred"])
            self.assertTrue(delayed[name]["source_retry_pending"])
            self.assertTrue(delayed[name]["fallback_used"])
            self.assertEqual(delayed[name]["quality_status"], "cached-current")
            self.assertEqual(delayed[name]["source_check_status"], "unavailable")
            for field in ("source_check_at", "source_checked_at", "source_check_failures", "date", "score"):
                self.assertEqual(delayed[name][field], initial[name][field])
        with open(path, "rb") as handle:
            self.assertEqual(before, handle.read())

        self.clock.now.return_value += datetime.timedelta(minutes=30)
        rotated, calls, _ = self._timed_collection(delayed, slow=True)
        self.assertEqual(calls, ["WCESTUS1", "RNGWHHD"])
        self.assertTrue(rotated["brent"]["source_check_deferred"])
        self.assertEqual(rotated["brent"]["source_check_failures"], 1)
        self.assertEqual(rotated["brent"]["source_check_at"], delayed["brent"]["source_check_at"])
        self.assertEqual(rotated["brent_wti_spread"]["quality_status"], "cached-current")
        self.clock.now.return_value += datetime.timedelta(minutes=30)
        resumed, calls, _ = self._timed_collection(rotated)
        self.assertEqual(calls, ["RBRTE", "RWTC", "WCESTUS1", "RNGWHHD"])
        for name in ["brent", "wti", "crude_stocks_us", "henry_hub"]:
            self.assertNotIn("source_check_deferred", resumed[name])
            self.assertEqual(resumed[name]["source_check_failures"], 0)
            self.assertFalse(resumed[name]["fallback_used"])

    def test_deferred_cold_start_has_no_control_date_and_runs_first_next_cycle(self):
        delayed, calls, _ = self._timed_collection({}, slow=True)
        self.assertEqual(calls, ["RBRTE", "RWTC"])
        row = delayed["henry_hub"]
        self.assertIsNone(row["source_check_at"])
        self.assertEqual(row["source_check_failures"], 0)
        self.assertEqual(row["quality_status"], "unavailable")
        self.assertTrue(row["source_check_deferred"])
        self.assertIsNone(row["score"])
        self.clock.now.return_value += datetime.timedelta(minutes=30)
        restored, calls, _ = self._timed_collection(delayed)
        self.assertEqual(calls, ["WCESTUS1", "RNGWHHD", "RBRTE", "RWTC"])
        self.assertNotIn("source_check_deferred", restored["henry_hub"])

    def test_short_remaining_phase_skips_only_the_secondary_control(self):
        with mock.patch.object(builder, "monotonic", side_effect=[100, 130, 157]):
            series, calls = self._brent_snapshot({}, [self.history(age=8)])
        self.assertEqual(calls.call_count, 1)
        row = series["brent"]
        self.assertEqual(row["source_check_status"], "unavailable")
        self.assertEqual(row["quality_status"], "official-delayed")
        self.assertNotIn("source_check_deferred", row)
        self.assertFalse(row["fallback_used"])
        self.assertEqual(row["source_check_failures"], 0)

    def test_budget_reduces_timeout_then_stops_new_connections_and_keeps_fallback(self):
        first, _ = self._brent_snapshot({}, [self.history()])
        self.clock.now.return_value += datetime.timedelta(hours=5)
        # Les quatre historiques sont reportés, la première autre source
        # reçoit la demi-seconde restante du budget global.
        times = iter([100] + [249.5] * 5)
        with mock.patch.object(builder, "monotonic", side_effect=lambda: next(times, 250)), \
                mock.patch.object(builder._OPENER, "open", side_effect=TimeoutError()) as request, \
                mock.patch.object(builder, "load_previous", return_value={"series": first}), \
                contextlib.redirect_stderr(io.StringIO()):
            series, notes = builder.collect()
        self.assertEqual(request.call_count, 1)
        self.assertEqual(request.call_args.kwargs["timeout"], 0.5)
        self.assertEqual(series["brent"]["quality_status"], "cached-current")
        self.assertTrue(notes)
        self.assertIsNone(builder._HTTP_DEADLINE)
        self.assertIsNone(builder._EIA_DEADLINE)

    def test_seriesid_stocks_and_henry_hub_observation_age_not_retrieval_date(self):
        for name, code, limit in [("henry_hub", "RNGWHHD", 7), ("crude_stocks_us", "WCESTUS1", 10)]:
            series_id = builder.EIA_SERIES[name]
            with self.subTest(name=name):
                with mock.patch.object(builder, "http_json", return_value=self.history(code, limit)) as get:
                    pairs = builder.fetch_eia_series(series_id)
                    self.assertEqual(get.call_count, 1)
                row = {name: {"date": pairs[-1][0].isoformat(), "score": 55}}
                builder.annotate_eia_provenance(row, [])
                self.assertEqual(row[name]["age_days"], limit)
                self.assertFalse(row[name]["stale"])
                self.assertEqual(row[name]["quality_status"], "nominal")
                self.assertEqual(row[name]["source_check_status"], "not-required")
                # Le lendemain, l'EIA confirme le même historique officiel.
                self.clock.now.return_value = self.now + datetime.timedelta(days=1)
                replies = [self.history(code, limit), self.history(code, limit, count=30)]
                with mock.patch.object(builder, "http_json", side_effect=replies) as get:
                    pairs = builder.fetch_eia_series(series_id)
                self.assertEqual(get.call_count, 2)
                for call, count in zip(get.call_args_list, ["900", "30"]):
                    url = urllib.parse.urlsplit(call.args[0])
                    self.assertTrue(url.path.endswith("/seriesid/" + series_id))
                    query = urllib.parse.parse_qs(url.query)
                    self.assertEqual(query["length"], [count])
                    self.assertEqual(query["end"], ["2026-07-29"])
                row = {name: {"date": pairs[-1][0].isoformat(), "score": 55}}
                builder.annotate_eia_provenance(row, [])
                self.assertEqual(row[name]["age_days"], limit + 1)
                self.assertEqual(row[name]["quality_status"], "stale")
                self.assertTrue(row[name]["stale"])
                self.assertFalse(row[name]["fallback_used"])
                self.assertEqual(row[name]["source_check_status"], "confirmed")
                self.assertIsNone(builder.composite(row)[0]["score"])
                self.clock.now.return_value = self.now

    def test_seriesid_optional_descriptors_do_not_prevent_collection(self):
        for series, code, unit, frequency in [
            ("PET.WCESTUS1.W", "WCESTUS1", "Thousand Barrels", "W"),
            ("NG.RNGWHHD.D", "RNGWHHD", "Dollars per Million Btu", "D"),
        ]:
            response = self.history(code)["response"]
            response["frequency"] = frequency
            response["data"][0]["units"] = unit
            response["data"][1].pop("series")
            response["data"][2].pop("units")
            with mock.patch.object(builder, "http_json", return_value={"response": response}):
                self.assertEqual(len(builder.fetch_eia_series(series)), 900)

    def test_rejects_bad_eia_responses_and_request_sizes_before_caching(self):
        bad = self.history()
        bad["response"]["data"][0]["period"] = "2026-07-29"
        conflict = self.history()
        conflict["response"]["data"][0]["period"] = conflict["response"]["data"][1]["period"]
        for payload in [bad, conflict, self.history(count=20), self.history(count=901)]:
            with mock.patch.object(builder, "http_json", return_value=payload):
                with self.assertRaises(ValueError):
                    builder.fetch_brent()
        self.assertIsNone(builder._read_eia_cache("RBRTE"))
        for field in ("frequency", "series", "units"):
            payload = self.history("RNGWHHD")
            target = payload["response"] if field == "frequency" else payload["response"]["data"][0]
            target[field] = "unexpected"
            with mock.patch.object(builder, "http_json", return_value=payload):
                with self.assertRaises((ValueError, RuntimeError)):
                    builder.fetch_eia_series("NG.RNGWHHD.D")
        with mock.patch.object(builder, "http_json") as get:
            for length in (0, 901, True, 2.5):
                with self.assertRaises(ValueError):
                    builder.fetch_eia_oil_spot("RBRTE", length)
            with self.assertRaises(ValueError):
                builder.fetch_eia_series("UNKNOWN")
            get.assert_not_called()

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
        with mock.patch.object(builder, "http_json", return_value=self.history()) as get:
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
        builder.annotate_eia_provenance(series, notes)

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
        builder.annotate_eia_provenance(series, [])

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
        builder.annotate_eia_provenance(series, [])

        self.assertEqual(series["brent"]["quality_status"], "cached-current")
        self.assertEqual(series["brent"]["source_warning"], warning)
        self.assertEqual(series["brent"]["tip_source"], "eia")


class CachedFallbackTest(unittest.TestCase):
    def test_coverage_matches_contributors_without_information_only_series(self):
        comp, sub = builder.composite({
            "brent": {"score": 60, "stale": True},
            "crude_stocks_us": {"score": 45},
            "elec_fr": {"score": 0, "quality_status": "cached-current"},
            "elec_de": {"score": 60},
            "fossil_share_fr": {"score": None},
            "co2_fr": {"score": None},
            "henry_hub": {"score": 55, "stale": True},
            "cftc_natgas_net": {"score": None},
        })
        self.assertEqual(sub["petrole"]["included"], ["crude_stocks_us"])
        self.assertEqual(sub["petrole"]["score"], 45)
        self.assertEqual(sub["electricite"]["expected"], ["elec_fr", "elec_de"])
        self.assertEqual(sub["electricite"]["included"], ["elec_fr", "elec_de"])
        self.assertEqual(sub["electricite"]["score"], 30)
        self.assertEqual(sub["gaz"]["included"], [])
        self.assertEqual(sub["positionnement"]["included"], [])
        self.assertNotIn("included", sub["contexte"])
        self.assertEqual(sum(len(row.get("expected", [])) for row in sub.values()), 10)
        self.assertEqual(comp["score"], 39)

    def test_future_observation_never_reenters_score_as_cached_current(self):
        tomorrow = datetime.datetime.now(datetime.timezone.utc).date() + datetime.timedelta(days=1)
        fallback = builder.cached_fallback({"date": tomorrow.isoformat(), "score": 50}, "offline", 10)
        self.assertTrue(fallback["stale"])
        self.assertTrue(fallback["fallback_used"])
        self.assertIsNone(builder.composite({"brent": fallback})[0]["score"])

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
