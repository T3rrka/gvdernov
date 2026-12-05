"""Четыре проверки ДЗ-4: курсы ЦБ и повторные запуски отчёта.

Запуск из корня проекта:

    uv run python scripts/hw4_checks.py --variant 21

Скрипт берёт выручку из PostgreSQL и настоящие курсы ЦБ, подставляя
503 и 403 только для выбранного дня собственным сеансом: остальные дни
запрашиваются у ЦБ как обычно. Дополнительные библиотеки для подмены
не нужны. Паузы между повторами сокращены до 0,2 с.

Для отладки без базы можно передать заранее посчитанные строки:

    uv run python scripts/hw4_checks.py --variant 21 --demo-rows rows.json

где rows.json — список объектов day/attempts/successful/revenue_kopecks.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from prime.cbr import RatesStore, collect_rates
from prime.config import default_currency, get_engine, variant_week
from prime.weekly import (
    DayMetrics,
    build_report,
    fetch_postgres,
    fill_week,
    money,
    week_days,
)


class FakeResponse:
    """Ответ с заданным статусом; тело для 503 и 403 не читается."""

    def __init__(self, status_code: int) -> None:
        self.status_code = status_code
        self.content = b""
        self.headers: dict[str, str] = {}


class CountingSession:
    """Считает запросы по дням; выбранный день отдаёт с нужным статусом.

    Остальные дни идут настоящим запросом к ЦБ. Так проверяются 503 и 403
    без requests-mock и без подмены транспорта requests: на Windows
    с корпоративным прокси подмена транспорта ломает SSL.
    """

    def __init__(self, fail_on: str | None = None, fail_status: int | None = None) -> None:
        self.fail_on = fail_on
        self.fail_status = fail_status
        self.days: list[str] = []

    def get(self, url, **kwargs):
        date_req = kwargs.get("params", {}).get("date_req", "")
        self.days.append(date_req)
        if self.fail_on is not None and date_req == self.fail_on:
            return FakeResponse(self.fail_status)
        return requests.get(url, **kwargs)

    def count(self, date_req: str) -> int:
        return sum(1 for day in self.days if day == date_req)

    def total(self) -> int:
        return len(self.days)


def _pause(seconds: float) -> None:
    """Пауза между повторами; в проверке она короче настоящей."""
    time.sleep(min(seconds, 0.2))


def _rows_from_demo(path: Path) -> list[DayMetrics]:
    data = json.loads(path.read_text(encoding="utf-8"))
    return [
        DayMetrics(
            date.fromisoformat(item["day"]),
            int(item["attempts"]),
            int(item["successful"]),
            int(item["revenue_kopecks"]),
        )
        for item in data
    ]


def _summary(report) -> tuple[int, Decimal, Decimal | None, int]:
    days_with_revenue = sum(1 for row in report if row.revenue_kopecks > 0)
    rub_total = Decimal(sum(row.revenue_kopecks for row in report)) / Decimal(100)
    currency_total = (
        sum((row.revenue_currency for row in report if row.revenue_currency is not None), Decimal(0))
        if all(row.revenue_currency is not None for row in report)
        else None
    )
    gaps = sum(1 for row in report if row.revenue_currency is None)
    return days_with_revenue, rub_total, currency_total, gaps


def _check(condition: bool, message: str, failures: list[str]) -> None:
    if not condition:
        failures.append(message)


def _verdict(failures: list[str], before: int) -> str:
    return "OK" if len(failures) == before else "FAIL"


def main() -> int:
    parser = argparse.ArgumentParser(description="Четыре проверки ДЗ-4")
    parser.add_argument("--variant", type=int)
    parser.add_argument("--week-start")
    parser.add_argument("--currency")
    parser.add_argument("--demo-rows", type=Path, help="JSON со строками вместо запроса к PostgreSQL")
    args = parser.parse_args()

    if args.variant is not None:
        start, _last, variant_currency = variant_week(args.variant)
        currency = variant_currency
    elif args.week_start:
        start = date.fromisoformat(args.week_start)
        currency = ""
    else:
        parser.error("Укажите --variant или --week-start")
    if args.week_start:
        start = date.fromisoformat(args.week_start)
    currency = (args.currency or currency or default_currency()).upper()
    if not currency:
        parser.error("Укажите --currency или PRIME_CURRENCY в .env")

    days = week_days(start)
    stop = start + timedelta(days=7)
    day = days[2]
    date_req = day.strftime("%d/%m/%Y")

    if args.demo_rows:
        print(f"ВНИМАНИЕ: строки платежей берутся из {args.demo_rows}, а не из PostgreSQL.\n")
        rows = fill_week(_rows_from_demo(args.demo_rows), start)
    else:
        rows = fill_week(fetch_postgres(get_engine(), start, stop), start)

    failures: list[str] = []
    results = []
    tmp = TemporaryDirectory(ignore_cleanup_errors=True)
    root = Path(tmp.name)

    # 1. Пустая база курсов, на выбранный день ЦБ отвечает 503.
    store1 = RatesStore(root / "rates_1.sqlite3")
    session1 = CountingSession(fail_on=date_req, fail_status=503)
    rates1, failed1, _ = collect_rates(
        store1, days, currency, session=session1, sleep=_pause
    )
    calls1 = session1.count(date_req)
    report1 = build_report(rows, rates1, failed1, currency)
    days_rev1, rub1, currency1, gaps1 = _summary(report1)
    before = len(failures)
    _check(calls1 == 3, f"503: ожидали 3 запроса за {day}, получили {calls1}", failures)
    _check(store1.count(currency) == 6, "503: ожидали 6 сохранённых курсов", failures)
    _check(gaps1 == 1 and day in failed1, "503: ожидали один пропуск курса", failures)
    _check(days_rev1 == 7, "503: рублёвая выручка должна быть за все 7 дней", failures)
    _check(currency1 is None, "503: итог в валюте должен быть пустым", failures)
    results.append(("1. Пустая база + 503", calls1, store1.count(currency), gaps1, f"{money(rub1)} ₽", _verdict(failures, before)))

    # 2. Возвращаем обычный ЦБ: должен запроситься только пропущенный день.
    session2 = CountingSession()
    rates2, failed2, _ = collect_rates(store1, days, currency, session=session2, sleep=_pause)
    report2 = build_report(rows, rates2, failed2, currency)
    _, rub2, currency2, gaps2 = _summary(report2)
    before = len(failures)
    _check(session2.total() == 1, f"повтор: ожидали 1 запрос, получили {session2.total()}", failures)
    _check(gaps2 == 0, "повтор: пропусков курса быть не должно", failures)
    _check(currency2 is not None, "повтор: должна появиться валютная сумма", failures)
    results.append(("2. Только пропущенный день", session2.total(), store1.count(currency), gaps2, money(currency2), _verdict(failures, before)))

    # 3. Третий запуск: запросов нет, отчёт и число записей те же.
    count_before = store1.count(currency)
    session3 = CountingSession()
    rates3, failed3, _ = collect_rates(store1, days, currency, session=session3, sleep=_pause)
    report3 = build_report(rows, rates3, failed3, currency)
    _, rub3, currency3, gaps3 = _summary(report3)
    before = len(failures)
    _check(session3.total() == 0, f"третий запуск: ожидали 0 запросов, получили {session3.total()}", failures)
    _check(store1.count(currency) == count_before, "третий запуск: число записей изменилось", failures)
    _check(rub3 == rub2 and currency3 == currency2, "третий запуск: отчёт изменился", failures)
    results.append(("3. Повтор без изменений", session3.total(), store1.count(currency), gaps3, money(currency3), _verdict(failures, before)))

    # 4. Новая база, на выбранный день 403: один запрос, рубли на месте.
    store4 = RatesStore(root / "rates_4.sqlite3")
    for other in days:
        if other == day:
            continue
        record = store1.get(other, currency)
        if record is not None:
            store4.save(record)
    session4 = CountingSession(fail_on=date_req, fail_status=403)
    rates4, failed4, _ = collect_rates(
        store4, days, currency, session=session4, sleep=_pause
    )
    calls4 = session4.count(date_req)
    report4 = build_report(rows, rates4, failed4, currency)
    days_rev4, rub4, _, gaps4 = _summary(report4)
    before = len(failures)
    _check(calls4 == 1, f"403: ожидали 1 запрос за {day}, получили {calls4}", failures)
    _check(gaps4 == 1 and day in failed4, "403: ожидали один пропуск курса", failures)
    _check(days_rev4 == 7 and rub4 == rub1, "403: рублёвая выручка должна сохраниться", failures)
    results.append(("4. Новая база + 403", calls4, store4.count(currency), gaps4, f"{money(rub4)} ₽", _verdict(failures, before)))

    tmp.cleanup()

    print(f"Проверки для недели {start:%d.%m.%Y}–{(start + timedelta(days=6)):%d.%m.%Y}, {currency}")
    print(f"День с подменой ответа: {day.isoformat()}. Пауза между повторами сокращена до 0,2 с.\n")
    print("| Проверка | Запросов за день | Записей курсов | Пропусков | Итог | Результат |")
    print("|---|---:|---:|---:|---|---|")
    for name, calls, stored, gaps, total, verdict in results:
        print(f"| {name} | {calls} | {stored} | {gaps} | {total} | {verdict} |")
    print()

    if failures:
        print("Провалено:")
        for failure in failures:
            print(f"  - {failure}")
        return 1
    print("ВСЕ ПРОВЕРКИ ПРОЙДЕНЫ")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
