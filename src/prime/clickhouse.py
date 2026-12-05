"""Подключение к ClickHouse с теми же платёжными данными.

Настройки берутся из .env: CH_HOST, CH_PORT, CH_USER, CH_PASSWORD,
CH_DATABASE, CH_SECURE. Пароль не печатается и не попадает в журнал.
Порт передаётся числом, TLS включается параметром secure=True.
"""

from __future__ import annotations

import os

from .config import load_env

DEFAULT_TABLE = "prime.payments"


def _flag(name: str, default: bool) -> bool:
    raw = os.environ.get(name, "1" if default else "0").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def ch_table() -> str:
    load_env()
    return os.environ.get("CH_TABLE", DEFAULT_TABLE).strip() or DEFAULT_TABLE


def ch_host() -> str:
    load_env()
    return os.environ.get("CH_HOST", "").strip()


def get_client():
    """Вернуть клиент ClickHouse. Пароль остаётся в .env и в памяти."""
    load_env()
    host = ch_host()
    if not host:
        raise RuntimeError(
            "Не задан CH_HOST. Отправьте /db боту курса, скопируйте блок CH_… "
            "в .env — имена настроек перечислены в .env.example."
        )

    try:
        import clickhouse_connect
    except ImportError as exc:
        raise RuntimeError(
            "Не установлен clickhouse-connect. Выполните: uv add clickhouse-connect"
        ) from exc

    return clickhouse_connect.get_client(
        host=host,
        port=int(os.environ.get("CH_PORT", "8443")),
        username=os.environ.get("CH_USER", "default"),
        password=os.environ.get("CH_PASSWORD", ""),
        database=os.environ.get("CH_DATABASE", "prime"),
        secure=_flag("CH_SECURE", True),
        verify=_flag("CH_VERIFY", True),
        connect_timeout=10,
        send_receive_timeout=60,
    )
