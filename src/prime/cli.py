"""Командная строка prime-monitor: отчёт за неделю и сравнение баз.

    uv run prime report --variant 21
    uv run prime bench  --variant 21 --repeat 3

Команды не печатают пароли: настройки читаются из .env, в журнал
попадают только дни, причины сбоев и число запросов.
"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import sys
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

from . import bench as bench_module
from .cbr import RatesStore, collect_rates
from .clickhouse import ch_table, get_client
from .config import (
    ROOT,
    cbr_attempts,
    cbr_backoff,
    cbr_timeout,
    default_currency,
    get_engine,
    rates_db_path,
    variant_week,
)
from .log import setup_logging
from .weekly import (
    WeekMismatch,
    build_report,
    compare_weeks,
    fetch_clickhouse,
    fetch_postgres,
    fill_week,
    money,
    rub,
    week_days,
)

REPORT_COLUMNS = [
    "day", "attempts", "successful", "revenue_kopecks", "revenue_rub",
    "currency", "cbr_date", "rate_per_unit", "revenue_currency", "rate_note",
]


def _group(value: int) -> str:
    """4271 -> '4 271'."""
    return f"{value:,}".replace(",", " ")


def _rate(value) -> str:
    """Курс в русской записи: 0.578006 -> '0,578006'."""
    return "—" if value is None else str(value).replace(".", ",")


def _period(args, parser: argparse.ArgumentParser) -> tuple[date, date, str]:
    """Начало недели, конец (не включая) и валюта из аргументов или варианта."""
    currency = ""
    if args.variant is not None:
        start, _last_day, variant_currency = variant_week(args.variant)
        currency = variant_currency
    elif args.week_start:
        start = date.fromisoformat(args.week_start)
    else:
        parser.error("Укажите --variant или --week-start")

    if args.week_start:
        start = date.fromisoformat(args.week_start)

    currency = (args.currency or currency or default_currency()).upper()
    if not currency:
        parser.error("Укажите --currency или PRIME_CURRENCY в .env")

    return start, start + timedelta(days=7), currency


def _print_report(rows, start: date, currency: str, requested: int, stored: int) -> None:
    last = start + timedelta(days=6)
    print(f"ПРАЙМ — выручка за неделю {start:%d.%m.%Y}–{last:%d.%m.%Y} (7 дней, UTC)")
    print(f"Валюта: {currency}. Выручка в копейках, рубли и валюта — до двух знаков.")
    print()
    print(
        "| День | Попытки | Успешные | Выручка, коп. | Выручка, ₽ | "
        "Валюта | Дата курса | ₽ за единицу | Выручка в валюте |"
    )
    print("|---|---:|---:|---:|---:|---|---|---:|---:|")
    total_kopecks = 0
    total_currency = Decimal(0)
    missing_rates = 0
    notes = []
    for row in rows:
        total_kopecks += row.revenue_kopecks
        if row.revenue_currency is not None:
            total_currency += row.revenue_currency
        else:
            missing_rates += 1
            notes.append(f"{row.day.isoformat()}: курс недоступен — {row.rate_note}")
        print(
            f"| {row.day.isoformat()} | {_group(row.attempts)} | {_group(row.successful)} | "
            f"{_group(row.revenue_kopecks)} | {rub(row.revenue_kopecks)} | {row.currency} | "
            f"{row.cbr_date.isoformat() if row.cbr_date else '—'} | "
            f"{_rate(row.rate)} | "
            f"{money(row.revenue_currency)} |"
        )
    currency_total = "—" if missing_rates else money(total_currency)
    print(
        f"| **Итого** | | | **{_group(total_kopecks)}** | **{rub(total_kopecks)}** | "
        f"{currency} | | | **{currency_total}** |"
    )
    print()
    if notes:
        print("Пропуски курса (рублёвые показатели сохранены):")
        for note in notes:
            print(f"  - {note}")
        print()
    print(f"Запросов к ЦБ: {requested} дн. Записей в базе курсов: {stored}.")


def _write_csv(rows, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(REPORT_COLUMNS)
        for row in rows:
            writer.writerow([
                row.day.isoformat(),
                row.attempts,
                row.successful,
                row.revenue_kopecks,
                rub(row.revenue_kopecks),
                row.currency,
                row.cbr_date.isoformat() if row.cbr_date else "",
                str(row.rate) if row.rate is not None else "",
                money(row.revenue_currency),
                row.rate_note,
            ])


def command_report(args, parser: argparse.ArgumentParser) -> int:
    start, stop, currency = _period(args, parser)
    setup_logging()

    engine = get_engine() if args.source in ("both", "postgres") else None
    client = get_client() if args.source in ("both", "clickhouse") else None

    if args.source == "postgres":
        rows = fill_week(fetch_postgres(engine, start, stop), start)
    elif args.source == "clickhouse":
        rows = fill_week(fetch_clickhouse(client, start, stop, ch_table()), start)
    else:
        postgres_rows = fill_week(fetch_postgres(engine, start, stop), start)
        clickhouse_rows = fill_week(fetch_clickhouse(client, start, stop, ch_table()), start)
        try:
            compare_weeks(postgres_rows, clickhouse_rows)
        except WeekMismatch as exc:
            print(exc, file=sys.stderr)
            return 2
        print("Сверка PostgreSQL и ClickHouse по каждому дню: совпало.")
        rows = postgres_rows

    store = RatesStore(args.rates_db or rates_db_path())
    rates, failures, requested = collect_rates(
        store,
        week_days(start),
        currency,
        timeout=cbr_timeout(),
        attempts=cbr_attempts(),
        backoff=cbr_backoff(),
    )
    report = build_report(rows, rates, failures, currency)
    _print_report(report, start, currency, requested, store.count(currency))

    if args.csv:
        _write_csv(report, args.csv)
        print(f"CSV сохранён: {args.csv}")
    return 0


def command_bench(args, parser: argparse.ArgumentParser) -> int:
    start, stop, _currency = _period(args, parser)
    setup_logging()
    results = bench_module.run_bench(start, stop, args.repeat)
    print(bench_module.format_results(results))

    path = args.json or ROOT / "output" / f"bench_{start.isoformat()}_{args.repeat}x.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\nЗамер сохранён: {path}")
    return 0


def command_rates(args, parser: argparse.ArgumentParser) -> int:
    currency = (args.currency or default_currency()).upper()
    if not currency:
        parser.error("Укажите --currency или PRIME_CURRENCY в .env")

    setup_logging()
    store = RatesStore(args.rates_db or rates_db_path())
    before = store.get(args.date, currency)
    count_before = store.count(currency)
    _, failures, requested = collect_rates(
        store,
        [args.date],
        currency,
        timeout=cbr_timeout(),
        attempts=cbr_attempts(),
        backoff=cbr_backoff(),
        refresh=[args.date],
    )
    if args.date in failures:
        print(f"Курс не обновлён: {failures[args.date].reason}", file=sys.stderr)
        return 1

    after = store.get(args.date, currency)
    print(f"Курс {args.date.isoformat()} {currency}, запросов к ЦБ: {requested}")
    print(f"  до обновления:    {before.rate if before else '—'}")
    print(f"  после обновления: {after.rate} (курс ЦБ от {after.cbr_date.isoformat()})")
    print(f"  записей в базе: {count_before} -> {store.count(currency)}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="prime", description="Мониторинг подписки ПРАЙМ")
    commands = parser.add_subparsers(dest="command", required=True)

    def add_period(target: argparse.ArgumentParser) -> None:
        target.add_argument("--variant", type=int, help="номер варианта: задаёт неделю и валюту")
        target.add_argument("--week-start", help="начало недели, ГГГГ-ММ-ДД")
        target.add_argument("--currency", help="валюта отчёта, например JPY")

    report = commands.add_parser("report", help="отчёт за неделю: платежи, курсы ЦБ, сверка баз")
    add_period(report)
    report.add_argument("--source", choices=("both", "postgres", "clickhouse"), default="both")
    report.add_argument("--rates-db", type=Path, help="путь к локальной базе курсов")
    report.add_argument("--csv", type=Path, help="куда сохранить отчёт в CSV")

    bench = commands.add_parser("bench", help="сравнить PostgreSQL и ClickHouse по времени и памяти")
    add_period(bench)
    bench.add_argument("--repeat", type=int, default=3, help="повторов на базу, минимум 3")
    bench.add_argument("--json", type=Path, help="куда сохранить замер в JSON")

    rates = commands.add_parser("rates", help="перезапросить курс ЦБ за один день")
    rates.add_argument("--date", type=date.fromisoformat, required=True)
    rates.add_argument("--currency", help="валюта, например JPY")
    rates.add_argument("--rates-db", type=Path, help="путь к локальной базе курсов")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    dispatch = {
        "report": command_report,
        "bench": command_bench,
        "rates": command_rates,
    }
    try:
        return dispatch[args.command](args, parser)
    except Exception as exc:
        # Сбой базы или сети: пишем время и причину в журнал и на экран,
        # но вычищаем пароли, если драйвер всё-таки вставил их в текст.
        message = bench_module._sanitize(f"{type(exc).__name__}: {exc}")
        logging.getLogger("prime").error("сбой: %s", message)
        print(f"Ошибка: {message}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
