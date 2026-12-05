"""Тесты ДЗ-4: курсы ЦБ, повторы, кэш и недельный отчёт.

Запуск:

    uv run python -m unittest discover -s tests -p "test_hw4.py" -v

Сеть не нужна: ответы ЦБ и «сон» между повторами подменяются.
"""

import unittest
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

import requests

from prime.cbr import (
    RateRecord,
    RateUnavailable,
    RatesStore,
    collect_rates,
    fetch_rate,
    parse_rate,
)
from prime.config import variant_week
from prime.weekly import (
    DayMetrics,
    WeekMismatch,
    build_report,
    compare_weeks,
    currency_amount,
    fill_week,
    week_days,
)

XML = """<?xml version="1.0" encoding="windows-1251"?>
<ValCurs Date="26.04.2025" name="Foreign Currency Market">
  <Valute ID="R01820">
    <NumCode>392</NumCode><CharCode>JPY</CharCode><Nominal>100</Nominal>
    <Name>Японских иен</Name><Value>57,8006</Value><VunitRate>0,578006</VunitRate>
  </Valute>
</ValCurs>""".encode("windows-1251")

XML_WITHOUT_UNIT_RATE = XML.replace(b"<VunitRate>0,578006</VunitRate>", b"")


class FakeResponse:
    def __init__(self, status_code: int, content: bytes = b"", headers=None):
        self.status_code = status_code
        self.content = content
        self.headers = headers or {}


class FakeSession:
    """Отдаёт заранее заданные ответы по очереди и считает запросы."""

    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.calls = 0

    def get(self, *args, **kwargs):
        self.calls += 1
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


class ParseRateTests(unittest.TestCase):
    def test_jpy_unit_rate_and_cbr_date(self):
        cbr_date, rate = parse_rate(XML, "JPY")
        self.assertEqual(cbr_date, date(2025, 4, 26))
        self.assertEqual(rate, Decimal("0.578006"))

    def test_falls_back_to_value_over_nominal(self):
        cbr_date, rate = parse_rate(XML_WITHOUT_UNIT_RATE, "JPY")
        self.assertEqual(cbr_date, date(2025, 4, 26))
        self.assertEqual(rate, Decimal("57.8006") / Decimal(100))

    def test_missing_currency_is_an_error(self):
        with self.assertRaises(ValueError):
            parse_rate(XML, "USD")


class RetryTests(unittest.TestCase):
    def test_503_then_success_makes_three_calls(self):
        session = FakeSession([FakeResponse(503), FakeResponse(503), FakeResponse(200, XML)])
        pauses = []
        record = fetch_rate(
            date(2025, 4, 29), "JPY",
            session=session, attempts=3, backoff=1.0, sleep=pauses.append,
        )
        self.assertEqual(session.calls, 3)
        self.assertEqual(pauses, [1.0, 2.0])
        self.assertEqual(record.rate, Decimal("0.578006"))

    def test_403_is_not_retried(self):
        session = FakeSession([FakeResponse(403)])
        with self.assertRaises(RateUnavailable) as raised:
            fetch_rate(date(2025, 4, 29), "JPY", session=session, sleep=lambda _: None)
        self.assertEqual(session.calls, 1)
        self.assertIn("403", raised.exception.reason)
        self.assertEqual(raised.exception.attempts, 1)

    def test_timeout_is_retried(self):
        session = FakeSession([requests.Timeout("t"), FakeResponse(200, XML)])
        record = fetch_rate(
            date(2025, 4, 29), "JPY",
            session=session, attempts=3, sleep=lambda _: None,
        )
        self.assertEqual(session.calls, 2)
        self.assertEqual(record.currency, "JPY")

    def test_404_is_not_retried(self):
        session = FakeSession([FakeResponse(404)])
        with self.assertRaises(RateUnavailable):
            fetch_rate(date(2025, 4, 29), "JPY", session=session, sleep=lambda _: None)
        self.assertEqual(session.calls, 1)


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory(ignore_cleanup_errors=True)
        self.store = RatesStore(Path(self.tmp.name) / "rates.sqlite3")

    def tearDown(self):
        self.tmp.cleanup()

    def test_repeat_save_does_not_duplicate(self):
        first = RateRecord(date(2025, 4, 29), "JPY", date(2025, 4, 29), Decimal("0.57572"))
        second = RateRecord(date(2025, 4, 29), "JPY", date(2025, 4, 29), Decimal("0.6"))
        self.store.save(first)
        self.store.save(second)
        self.assertEqual(self.store.count("JPY"), 1)
        self.assertEqual(self.store.get(date(2025, 4, 29), "JPY").rate, Decimal("0.6"))

    def test_collect_asks_only_for_missing_days(self):
        days = week_days(date(2025, 4, 27))
        for day in days[:-1]:
            self.store.save(RateRecord(day, "JPY", day, Decimal("0.5")))
        session = FakeSession([FakeResponse(200, XML)])
        rates, failures, requested = collect_rates(
            self.store, days, "JPY", session=session, sleep=lambda _: None
        )
        self.assertEqual(session.calls, 1)
        self.assertEqual(requested, 1)
        self.assertEqual(len(rates), 7)
        self.assertEqual(failures, {})
        self.assertEqual(self.store.count("JPY"), 7)

    def test_failed_day_leaves_one_gap(self):
        day = date(2025, 4, 29)
        session = FakeSession([FakeResponse(503), FakeResponse(503), FakeResponse(503)])
        rates, failures, requested = collect_rates(
            self.store, [day], "JPY", session=session, attempts=3, sleep=lambda _: None
        )
        self.assertEqual(session.calls, 3)
        self.assertEqual(rates, {})
        self.assertIn(day, failures)
        self.assertEqual(self.store.count("JPY"), 0)


class ReportTests(unittest.TestCase):
    def test_variant_21_week_and_currency(self):
        start, last, currency = variant_week(21)
        self.assertEqual(start, date(2025, 4, 27))
        self.assertEqual(last, date(2025, 5, 3))
        self.assertEqual(currency, "JPY")

    def test_fill_week_puts_zeros_for_missing_days(self):
        start = date(2025, 4, 27)
        rows = fill_week([DayMetrics(start, 10, 9, 100)], start)
        self.assertEqual(len(rows), 7)
        self.assertEqual(rows[0], DayMetrics(start, 10, 9, 100))
        self.assertEqual(rows[1], DayMetrics(start + timedelta(days=1), 0, 0, 0))

    def test_compare_stops_on_first_mismatch_with_date(self):
        start = date(2025, 4, 27)
        pg = fill_week([DayMetrics(start, 10, 9, 100)], start)
        ch = fill_week([DayMetrics(start, 10, 8, 100)], start)
        with self.assertRaises(WeekMismatch) as raised:
            compare_weeks(pg, ch)
        self.assertEqual(raised.exception.day, start)
        self.assertIn("2025-04-27", str(raised.exception))
        self.assertIn("successful", str(raised.exception))

    def test_currency_amount_rounds_to_kopecks(self):
        self.assertEqual(
            currency_amount(111_634_800, Decimal("0.578006")),
            Decimal("1931377.87"),
        )

    def test_missing_rate_keeps_ruble_numbers(self):
        start = date(2025, 4, 27)
        rows = fill_week([DayMetrics(start, 4271, 4052, 111_634_800)], start)
        failure = RateUnavailable(start, "HTTP 503 после 3 попыток", 3)
        report = build_report(rows, {}, {start: failure}, "JPY")
        self.assertEqual(report[0].revenue_kopecks, 111_634_800)
        self.assertIsNone(report[0].revenue_currency)
        self.assertEqual(report[0].rate_note, "HTTP 503 после 3 попыток")
        self.assertIsNone(report[0].cbr_date)


if __name__ == "__main__":
    unittest.main()
