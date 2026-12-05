"""Курсы Банка России на дату: запрос, повторы и локальный кэш.

Курс нужен за каждый день недели. В выходные ЦБ не публикует новый курс:
на запрос за воскресенье приходит субботний, а в праздники — курс
последнего рабочего дня. Поэтому в кэше хранятся две даты: день запроса
и дата курса из атрибута ``Date`` ответа.

Правила повторов из задания:

* на дату — до трёх попыток, включая первую;
* повторяем только то, что имеет смысл повторять: сеть, тайм-аут,
  429 и 5xx; делаем паузу между попытками;
* 403 — отказ в доступе, повтор не поможет: один запрос и всё.
"""

from __future__ import annotations

import logging
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Callable, Iterable
from xml.etree import ElementTree as ET

import requests

log = logging.getLogger("prime.cbr")

URL = "https://www.cbr.ru/scripts/XML_daily.asp"
RETRY_STATUSES = {429, 500, 502, 503, 504}
HEADERS = {"User-Agent": "prime-monitor/0.1 (student project)"}
# Дробная часть в XML ЦБ отделена запятой.
DECIMAL_SEPARATOR = ","


class RateUnavailable(Exception):
    """Курс не получен. Причина сохраняется в журнале и попадает в отчёт."""

    def __init__(self, day: date, reason: str, attempts: int) -> None:
        super().__init__(f"{day.isoformat()}: {reason}")
        self.day = day
        self.reason = reason
        self.attempts = attempts


@dataclass(frozen=True)
class RateRecord:
    on_date: date       # день, за который запрашивали
    currency: str
    cbr_date: date      # дата курса из ответа ЦБ (может быть раньше)
    rate: Decimal       # рублей за одну единицу валюты


def _decimal(raw: str | None) -> Decimal:
    if raw is None or not raw.strip():
        raise ValueError("пустое значение курса в ответе ЦБ")
    try:
        value = Decimal(raw.strip().replace(DECIMAL_SEPARATOR, "."))
    except InvalidOperation as exc:
        raise ValueError(f"не число в ответе ЦБ: {raw!r}") from exc
    if not value.is_finite() or value <= 0:
        raise ValueError(f"неположительный курс в ответе ЦБ: {raw!r}")
    return value


def parse_rate(content: bytes, currency: str) -> tuple[date, Decimal]:
    """Достать дату курса и рублей за одну единицу валюты из XML ЦБ.

    ``VunitRate`` — уже «за одну единицу». Если поля нет, считаем
    ``Value / Nominal``. Парсеру отдаём байты: кодировку windows-1251
    он прочитает из объявления в первой строке.
    """
    root = ET.fromstring(content)

    raw_date = root.get("Date")
    if not raw_date:
        raise ValueError("в ответе ЦБ нет даты курса")
    cbr_date = datetime.strptime(raw_date, "%d.%m.%Y").date()

    for valute in root.iter("Valute"):
        if (valute.findtext("CharCode") or "").strip() != currency:
            continue
        unit_rate = (valute.findtext("VunitRate") or "").strip()
        if unit_rate:
            rate = _decimal(unit_rate)
        else:
            nominal = _decimal(valute.findtext("Nominal"))
            rate = _decimal(valute.findtext("Value")) / nominal
        return cbr_date, rate

    raise ValueError(f"в ответе ЦБ нет валюты {currency}")


def fetch_rate(
    day: date,
    currency: str,
    *,
    session=requests,
    timeout: float = 5.0,
    attempts: int = 3,
    backoff: float = 1.0,
    sleep: Callable[[float], None] = time.sleep,
) -> RateRecord:
    """Запросить курс на день с тайм-аутом и ограниченным числом повторов.

    ``session`` и ``sleep`` подменяются в тестах: так проверяются
    сценарии 503, 403 и отсутствия сети без настоящих пауз.
    """
    if timeout <= 0:
        raise ValueError("тайм-аут должен быть больше нуля")
    if attempts < 1:
        raise ValueError("число попыток должно быть не меньше одной")

    reason = "неизвестная ошибка"
    for attempt in range(1, attempts + 1):
        try:
            response = session.get(
                URL,
                params={"date_req": day.strftime("%d/%m/%Y")},
                headers=HEADERS,
                timeout=timeout,
            )
        except (requests.ConnectionError, requests.Timeout) as exc:
            reason = f"сеть: {type(exc).__name__}"
        except requests.RequestException as exc:
            reason = f"запрос: {type(exc).__name__}"
        else:
            if response.status_code == 200:
                try:
                    cbr_date, rate = parse_rate(response.content, currency)
                except (ValueError, ET.ParseError) as exc:
                    raise RateUnavailable(day, f"ответ ЦБ: {exc}", attempt) from exc
                return RateRecord(day, currency, cbr_date, rate)

            if response.status_code == 403:
                # Отказ в доступе: повтор не поможет, делаем один запрос.
                raise RateUnavailable(day, "HTTP 403: доступ запрещён", attempt)

            if response.status_code not in RETRY_STATUSES:
                raise RateUnavailable(
                    day, f"HTTP {response.status_code}: повтор не поможет", attempt
                )

            reason = f"HTTP {response.status_code}"
            retry_after = response.headers.get("Retry-After", "").strip()
            if retry_after.isdigit() and attempt < attempts:
                sleep(int(retry_after))
                continue

        log.warning(
            "курс %s %s: попытка %d из %d — %s",
            day.isoformat(), currency, attempt, attempts, reason,
        )
        if attempt < attempts:
            sleep(backoff * (2 ** (attempt - 1)))

    raise RateUnavailable(day, f"{reason} после {attempts} попыток", attempts)


SCHEMA = """
CREATE TABLE IF NOT EXISTS fx_rates (
    on_date    TEXT NOT NULL,               -- день, за который запрашивали
    currency   TEXT NOT NULL,
    cbr_date   TEXT NOT NULL,               -- дата курса из ответа ЦБ
    rate       TEXT NOT NULL,               -- рублей за единицу, Decimal как текст
    fetched_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (on_date, currency)
)
"""


class RatesStore:
    """Локальная база курсов. Ключ — день запроса и валюта.

    Повторная запись того же дня не добавляет строку: ON CONFLICT
    обновляет курс. Поэтому повторный запуск не плодит дублей,
    а команда обновления может исправить вчерашний курс.
    """

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)

    def _connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.path)
        connection.executescript(SCHEMA)
        return connection

    @contextmanager
    def _open(self):
        """Соединение с коммитом и явным закрытием.

        ``with sqlite3.connect(...)`` коммитит, но не закрывает файл;
        на Windows незакрытый файл нельзя удалить, пока живёт процесс.
        """
        connection = self._connect()
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def save(self, record: RateRecord) -> None:
        with self._open() as connection:
            connection.execute(
                """
                INSERT INTO fx_rates (on_date, currency, cbr_date, rate)
                VALUES (?, ?, ?, ?)
                ON CONFLICT (on_date, currency) DO UPDATE SET
                    cbr_date = excluded.cbr_date,
                    rate = excluded.rate,
                    fetched_at = CURRENT_TIMESTAMP
                """,
                (
                    record.on_date.isoformat(),
                    record.currency,
                    record.cbr_date.isoformat(),
                    str(record.rate),
                ),
            )

    def get(self, day: date, currency: str) -> RateRecord | None:
        with self._open() as connection:
            row = connection.execute(
                "SELECT cbr_date, rate FROM fx_rates WHERE on_date = ? AND currency = ?",
                (day.isoformat(), currency),
            ).fetchone()
        if row is None:
            return None
        return RateRecord(day, currency, date.fromisoformat(row[0]), Decimal(row[1]))

    def days(self, currency: str, start: date, end: date) -> set[date]:
        """Дни в полуинтервале [start, end), для которых курс уже есть."""
        with self._open() as connection:
            rows = connection.execute(
                """
                SELECT on_date FROM fx_rates
                WHERE currency = ? AND on_date >= ? AND on_date < ?
                """,
                (currency, start.isoformat(), end.isoformat()),
            ).fetchall()
        return {date.fromisoformat(row[0]) for row in rows}

    def for_days(self, currency: str, days: Iterable[date]) -> dict[date, RateRecord]:
        result = {}
        for day in days:
            record = self.get(day, currency)
            if record is not None:
                result[day] = record
        return result

    def count(self, currency: str | None = None) -> int:
        with self._open() as connection:
            if currency is None:
                row = connection.execute("SELECT COUNT(*) FROM fx_rates").fetchone()
            else:
                row = connection.execute(
                    "SELECT COUNT(*) FROM fx_rates WHERE currency = ?", (currency,)
                ).fetchone()
        return int(row[0])


def collect_rates(
    store: RatesStore,
    days: Iterable[date],
    currency: str,
    *,
    session=requests,
    timeout: float = 5.0,
    attempts: int = 3,
    backoff: float = 1.0,
    sleep: Callable[[float], None] = time.sleep,
    refresh: Iterable[date] = (),
) -> tuple[dict[date, RateRecord], dict[date, RateUnavailable], int]:
    """Догрузить только недостающие дни и вернуть курсы за всю неделю.

    Возвращает словарь курсов, словарь сбоев и число дней, за которые
    пришлось идти в сеть. Дни, уже лежащие в базе, запросов не вызывают.
    ``refresh`` — дни, которые нужно перезапросить (обновление курса).
    """
    week = list(days)
    if not week:
        return {}, {}, 0

    refresh_days = set(refresh)
    existing = store.for_days(currency, week)
    for day in refresh_days:
        existing.pop(day, None)

    missing = [day for day in week if day not in existing]
    failures: dict[date, RateUnavailable] = {}

    for day in missing:
        try:
            record = fetch_rate(
                day,
                currency,
                session=session,
                timeout=timeout,
                attempts=attempts,
                backoff=backoff,
                sleep=sleep,
            )
        except RateUnavailable as exc:
            failures[day] = exc
            log.error("курс %s %s не получен: %s", day.isoformat(), currency, exc.reason)
            continue
        store.save(record)
        existing[day] = record
        log.info(
            "курс %s %s: %.6f ₽ (курс ЦБ от %s)",
            day.isoformat(), currency, record.rate, record.cbr_date.isoformat(),
        )

    return existing, failures, len(missing)
