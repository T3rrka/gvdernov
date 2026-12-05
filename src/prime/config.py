"""Подключение к учебной базе ПРАЙМ и настройки из .env.

Строка подключения живёт в файле .env, а не в коде. Причина простая:
ноутбук вы покажете преподавателю, выложите на GitHub, отправите
однокурснику — и пароль поедет вместе с ним. Файл .env закрыт
в .gitignore и не уедет никуда.

Здесь же собраны настройки ДЗ-4: путь к локальной базе курсов ЦБ,
валюта отчёта и параметры повторов. Пароли в коде не появляются.
"""

import os
from datetime import date, timedelta
from pathlib import Path

from dotenv import find_dotenv, load_dotenv
from sqlalchemy import Engine, create_engine

# Корень проекта: .../prime-monitor/src/prime/config.py -> .../prime-monitor
ROOT = Path(__file__).resolve().parents[2]


def load_env() -> None:
    """Прочитать .env из корня проекта и вверх от текущей папки.

    Два вызова нужны, чтобы одинаково работать из корня, из notebooks/
    и из подпроцесса замера, который может стартовать с другим cwd.
    """
    load_dotenv(find_dotenv(usecwd=True))
    load_dotenv(ROOT / ".env")


def get_engine() -> Engine:
    """Вернуть движок SQLAlchemy к базе ПРАЙМ.

    Файл .env ищется вверх по дереву от текущей папки, поэтому функция
    работает и из корня проекта, и из notebooks/.
    """
    load_env()

    dsn = os.environ.get("PRIME_DSN")
    if not dsn:
        raise RuntimeError(
            "Не найдена переменная PRIME_DSN. "
            "Скопируйте .env.example в .env и впишите строку, "
            "которую выдал бот курса по команде /db."
        )

    # Тайм-аут соединения: без него недоступный сервер подвешивает отчёт.
    return create_engine(dsn, connect_args={"connect_timeout": 10})


def _number(name: str, default: str, cast):
    raw = os.environ.get(name, default).strip()
    try:
        return cast(raw)
    except ValueError as exc:
        raise ValueError(f"{name} должна быть числом, получено: {raw!r}") from exc


def rates_db_path() -> Path:
    """Локальная база курсов ЦБ (SQLite)."""
    load_env()
    raw = os.environ.get("PRIME_RATES_DB", "data/cbr_rates.sqlite3").strip()
    path = Path(raw)
    return path if path.is_absolute() else ROOT / path


def default_currency() -> str:
    """Валюта по умолчанию, если её не задали командой."""
    load_env()
    return os.environ.get("PRIME_CURRENCY", "").strip().upper()


def cbr_timeout() -> float:
    load_env()
    return _number("CBR_TIMEOUT", "5", float)


def cbr_attempts() -> int:
    load_env()
    attempts = _number("CBR_ATTEMPTS", "3", int)
    if attempts < 1:
        raise ValueError("CBR_ATTEMPTS должна быть не меньше 1")
    return attempts


def cbr_backoff() -> float:
    load_env()
    return _number("CBR_BACKOFF", "1", float)


def variant_week(variant: int) -> tuple[date, date, str]:
    """Неделя и валюта варианта: вариант 1 — 7 апреля 2025, USD.

    Формула из задания: начало сдвигается на variant-1 день,
    валюты USD, CNY, JPY чередуются.
    """
    if variant < 1:
        raise ValueError("Номер варианта должен быть положительным")
    start = date(2025, 4, 7) + timedelta(days=variant - 1)
    currency = ("USD", "CNY", "JPY")[(variant - 1) % 3]
    return start, start + timedelta(days=6), currency
