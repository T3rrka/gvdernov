"""Недельный отчёт: показатели по дням из PostgreSQL и ClickHouse.

Оба сервера считают одно и то же по UTC. Границы периода передаются
параметрами SQL, а не подставляются в текст запроса. Выручка считается
в копейках целым числом: так её можно сравнивать построчно без
расхождений из-за округления чисел с плавающей точкой.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Iterable

from sqlalchemy import Engine, text

from .cbr import RateRecord, RateUnavailable

DEFAULT_CH_TABLE = "prime.payments"
_TABLE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)?$")


@dataclass(frozen=True)
class DayMetrics:
    day: date
    attempts: int
    successful: int
    revenue_kopecks: int


@dataclass(frozen=True)
class ReportRow:
    day: date
    attempts: int
    successful: int
    revenue_kopecks: int
    currency: str
    cbr_date: date | None
    rate: Decimal | None
    revenue_currency: Decimal | None
    rate_note: str


class WeekMismatch(Exception):
    """Показатели PostgreSQL и ClickHouse разошлись."""

    def __init__(self, day: date, field: str, postgres: int, clickhouse: int) -> None:
        super().__init__(
            f"Расхождение за {day.isoformat()}: {field} "
            f"PostgreSQL={postgres}, ClickHouse={clickhouse}. Сравнение остановлено."
        )
        self.day = day
        self.field = field
        self.postgres = postgres
        self.clickhouse = clickhouse


def week_days(start: date) -> list[date]:
    """Семь дней недели, начиная с start включительно."""
    return [start + timedelta(days=offset) for offset in range(7)]


def _utc_bounds(start: date, end: date) -> tuple[datetime, datetime]:
    """Полуинтервал [start, end) в UTC: полночь начала — полночь после конца."""
    return (
        datetime.combine(start, datetime.min.time(), tzinfo=timezone.utc),
        datetime.combine(end, datetime.min.time(), tzinfo=timezone.utc),
    )


def fetch_postgres(engine: Engine, start: date, end: date) -> list[DayMetrics]:
    """Показатели по дням из PostgreSQL за полуинтервал [start, end)."""
    sql = text(
        """
        SELECT
            (paid_at AT TIME ZONE 'UTC')::date AS day,
            COUNT(*)::bigint AS attempts,
            COUNT(*) FILTER (WHERE status = 'success')::bigint AS successful,
            ROUND(
                COALESCE(SUM(amount) FILTER (WHERE status = 'success'), 0) * 100
            )::bigint AS revenue_kopecks
        FROM prime.payments
        WHERE paid_at >= :start_time
          AND paid_at < :end_time
        GROUP BY 1
        ORDER BY 1
        """
    )
    start_time, end_time = _utc_bounds(start, end)
    with engine.connect() as connection:
        rows = connection.execute(
            sql, {"start_time": start_time, "end_time": end_time}
        ).mappings().all()

    return [
        DayMetrics(
            day=row["day"],
            attempts=int(row["attempts"]),
            successful=int(row["successful"]),
            revenue_kopecks=int(row["revenue_kopecks"]),
        )
        for row in rows
    ]


def _check_table(table: str) -> str:
    if not _TABLE_RE.fullmatch(table):
        raise ValueError(f"Недопустимое имя таблицы ClickHouse: {table!r}")
    return table


def fetch_clickhouse(
    client,
    start: date,
    end: date,
    table: str = DEFAULT_CH_TABLE,
) -> list[DayMetrics]:
    """Показатели по дням из ClickHouse за полуинтервал [start, end).

    Дни считаются по UTC: ``toDate(paid_at, 'UTC')``. Границы тоже
    строятся в UTC через ``toDateTime(..., 'UTC')``: так они не зависят
    от таймзоны колонки и сервера. Сумма приводится к копейкам целым
    числом, чтобы сравнение с PostgreSQL было точным.
    """
    sql = f"""
        SELECT
            toDate(paid_at, 'UTC') AS day,
            count() AS attempts,
            countIf(status = 'success') AS successful,
            toInt64(round(sumIf(amount, status = 'success') * 100)) AS revenue_kopecks
        FROM {_check_table(table)}
        WHERE paid_at >= toDateTime({{start_time:String}}, 'UTC')
          AND paid_at <  toDateTime({{end_time:String}}, 'UTC')
        GROUP BY day
        ORDER BY day
    """
    start_time, end_time = _utc_bounds(start, end)
    result = client.query(
        sql,
        parameters={
            "start_time": start_time.strftime("%Y-%m-%d %H:%M:%S"),
            "end_time": end_time.strftime("%Y-%m-%d %H:%M:%S"),
        },
    )
    return [
        DayMetrics(
            day=row[0],
            attempts=int(row[1]),
            successful=int(row[2]),
            revenue_kopecks=int(row[3]),
        )
        for row in result.result_rows
    ]


def fill_week(rows: Iterable[DayMetrics], start: date) -> list[DayMetrics]:
    """Ровно семь строк по порядку: за день без платежей — нули."""
    by_day = {row.day: row for row in rows}
    return [
        by_day.get(day, DayMetrics(day, 0, 0, 0))
        for day in week_days(start)
    ]


def compare_weeks(
    postgres: list[DayMetrics],
    clickhouse: list[DayMetrics],
) -> None:
    """Сверить три показателя по каждой дате и остановиться на расхождении."""
    left = {row.day: row for row in postgres}
    right = {row.day: row for row in clickhouse}
    for day in sorted(set(left) | set(right)):
        if day not in left or day not in right:
            raise WeekMismatch(
                day,
                "строка за дату",
                left[day].attempts if day in left else -1,
                right[day].attempts if day in right else -1,
            )
        for field in ("attempts", "successful", "revenue_kopecks"):
            pg_value = getattr(left[day], field)
            ch_value = getattr(right[day], field)
            if pg_value != ch_value:
                raise WeekMismatch(day, field, pg_value, ch_value)


def currency_amount(kopecks: int, rate: Decimal) -> Decimal:
    """Выручка в валюте: копейки / 100 / курс, до двух знаков."""
    if rate <= 0:
        raise ValueError("курс должен быть положительным")
    return (Decimal(kopecks) / Decimal(100) / rate).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )


def build_report(
    rows: Iterable[DayMetrics],
    rates: dict[date, RateRecord],
    failures: dict[date, RateUnavailable],
    currency: str,
) -> list[ReportRow]:
    """Добавить к показателям курс ЦБ и выручку в валюте.

    Если курса нет, валютная сумма остаётся пустой, а причина попадает
    в ``rate_note``. Рублёвые показатели при этом не пропадают.
    """
    result = []
    for row in rows:
        record = rates.get(row.day)
        failure = failures.get(row.day)
        if record is not None:
            cbr_date = record.cbr_date
            rate = record.rate
            amount = currency_amount(row.revenue_kopecks, rate)
            note = ""
        else:
            cbr_date = None
            rate = None
            amount = None
            note = failure.reason if failure is not None else "курс не загружен"
        result.append(
            ReportRow(
                day=row.day,
                attempts=row.attempts,
                successful=row.successful,
                revenue_kopecks=row.revenue_kopecks,
                currency=currency,
                cbr_date=cbr_date,
                rate=rate,
                revenue_currency=amount,
                rate_note=note,
            )
        )
    return result


def rub(kopecks: int) -> str:
    """111634800 -> '1 116 348,00'."""
    rubles = Decimal(kopecks) / Decimal(100)
    return f"{rubles:,.2f}".replace(",", " ").replace(".", ",")


def money(value: Decimal | None) -> str:
    """Сумма в валюте с двумя знаками или прочерк."""
    if value is None:
        return "—"
    return f"{value:,.2f}".replace(",", " ").replace(".", ",")
