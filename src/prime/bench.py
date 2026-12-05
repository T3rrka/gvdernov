"""Замер PostgreSQL и ClickHouse: время и пик памяти клиента.

Каждая база меряется в отдельном процессе Python: иначе первый драйвер
влияет на пик памяти второго. В каждом процессе соединение прогревается
одним запросом, затем период запрашивается несколько раз подряд.
Время считается от отправки SQL до получения всех строк в Python.

Пик памяти — это максимальный RSS процесса Python вместе с драйвером.
По нему нельзя судить о памяти сервера базы: он показывает только
клиентскую часть.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import re
import statistics
import subprocess
import sys
import time
from datetime import date

from sqlalchemy.engine import make_url

from .clickhouse import ch_host, ch_table, get_client
from .config import get_engine, load_env
from .weekly import DayMetrics, fetch_clickhouse, fetch_postgres

BACKENDS = ("postgres", "clickhouse")


def peak_mib() -> float:
    """Пик резидентной памяти текущего процесса за всё время его работы, МиБ."""
    if sys.platform == "win32":
        import psutil

        return psutil.Process().memory_info().peak_wset / 2**20

    import resource

    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak / (2**20 if sys.platform == "darwin" else 2**10)


def _sanitize(text: str) -> str:
    """Убрать из текста пароли, если драйвер всё-таки вставил их в ошибку."""
    load_env()
    secrets = []
    dsn = os.environ.get("PRIME_DSN", "")
    if dsn:
        try:
            password = make_url(dsn).password
        except Exception:
            password = None
        if password:
            secrets.append(password)
    if os.environ.get("CH_PASSWORD"):
        secrets.append(os.environ["CH_PASSWORD"])

    for secret in secrets:
        text = text.replace(secret, "***")
    return re.sub(r"://([^:/@\s]+):([^@\s]+)@", r"://\1:***@", text)


def _fetcher(backend: str, start: date, end: date):
    if backend == "postgres":
        engine = get_engine()
        return lambda: fetch_postgres(engine, start, end)
    if backend == "clickhouse":
        client = get_client()
        table = ch_table()
        return lambda: fetch_clickhouse(client, start, end, table)
    raise ValueError(f"Неизвестная база: {backend}")


def _worker(backend: str, start: date, end: date, repeat: int) -> dict:
    rows: list[DayMetrics] = []
    try:
        fetcher = _fetcher(backend, start, end)
        rows = fetcher()  # прогрев: соединение и план запроса готовы
        times = []
        for _ in range(repeat):
            began = time.perf_counter()
            rows = fetcher()
            times.append((time.perf_counter() - began) * 1000)
    except Exception as exc:  # ошибку отдаём родителю без пароля и без traceback
        print(
            json.dumps(
                {"backend": backend, "error": _sanitize(f"{type(exc).__name__}: {exc}")},
                ensure_ascii=False,
            )
        )
        raise SystemExit(1) from None

    return {
        "backend": backend,
        "times_ms": times,
        "median_ms": statistics.median(times),
        "peak_mib": peak_mib(),
        "rows": [
            [row.day.isoformat(), row.attempts, row.successful, row.revenue_kopecks]
            for row in rows
        ],
    }


def _last_json(text: str) -> dict:
    for line in reversed(text.strip().splitlines()):
        line = line.strip()
        if line.startswith("{"):
            return json.loads(line)
    raise ValueError("процесс замера не вернул JSON")


def _host_label() -> tuple[str, str]:
    load_env()
    pg_host = "PostgreSQL"
    dsn = os.environ.get("PRIME_DSN", "")
    if dsn:
        try:
            url = make_url(dsn)
            pg_host = f"PostgreSQL {url.host}:{url.port or 5432}"
        except Exception:
            pass
    ch_port = os.environ.get("CH_PORT", "8443")
    return pg_host, f"ClickHouse {ch_host()}:{ch_port}"


def run_bench(start: date, end: date, repeat: int) -> dict:
    """Запустить оба замера в отдельных процессах и собрать таблицу."""
    if repeat < 3:
        raise ValueError("Нужно минимум три повтора: --repeat 3")
    if (end - start).days != 7:
        raise ValueError("Замер делается на неделе: end = start + 7 дней")

    results: dict[str, dict] = {}
    for backend in BACKENDS:
        command = [
            sys.executable, "-m", "prime.bench", "worker",
            "--backend", backend,
            "--start", start.isoformat(),
            "--end", end.isoformat(),
            "--repeat", str(repeat),
        ]
        process = subprocess.run(
            command, capture_output=True, text=True, timeout=900
        )
        stdout = _sanitize(process.stdout)
        stderr = _sanitize(process.stderr)
        if process.returncode != 0:
            payload = {}
            try:
                payload = _last_json(stdout)
            except ValueError:
                pass
            reason = payload.get("error") or (stderr.strip().splitlines()[-1] if stderr.strip() else "нет вывода")
            raise RuntimeError(f"{backend}: {reason}")
        results[backend] = _last_json(stdout)

    pg_rows = [tuple(row) for row in results["postgres"]["rows"]]
    ch_rows = [tuple(row) for row in results["clickhouse"]["rows"]]
    mismatch = next(
        (
            (index, left, right)
            for index, (left, right) in enumerate(zip(pg_rows, ch_rows))
            if left != right
        ),
        None,
    )
    if len(pg_rows) != len(ch_rows):
        mismatch = (min(len(pg_rows), len(ch_rows)), None, None)
    if mismatch is not None:
        index, left, right = mismatch
        raise RuntimeError(
            "Построчная сверка не прошла: "
            f"строка {index + 1}, PostgreSQL={left}, ClickHouse={right}"
        )

    pg_host, ch_name = _host_label()
    results["meta"] = {
        "python": platform.python_version(),
        "platform": platform.platform(),
        "start": start.isoformat(),
        "end": end.isoformat(),
        "repeat": repeat,
        "postgres_host": pg_host,
        "clickhouse_host": ch_name,
        "rows_match": True,
    }
    return results


def format_results(results: dict) -> str:
    meta = results["meta"]
    lines = [
        f"Период: {meta['start']} — {meta['end']} (7 дней, UTC)",
        f"Python {meta['python']} на {meta['platform']}",
        f"Базы: {meta['postgres_host']}; {meta['clickhouse_host']}",
        "",
        "| Хранилище | Время каждого повтора, мс | Медиана, мс | Пик памяти клиента, МиБ |",
        "|---|---|---:|---:|",
    ]
    names = {"postgres": "PostgreSQL", "clickhouse": "ClickHouse"}
    for backend in BACKENDS:
        item = results[backend]
        times = ", ".join(f"{value:.1f}" for value in item["times_ms"])
        lines.append(
            f"| {names[backend]} | {times} | {item['median_ms']:.1f} | {item['peak_mib']:.1f} |"
        )
    lines += [
        "",
        "Построчная сверка результатов двух баз: совпало.",
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="prime.bench", description="Замер PostgreSQL и ClickHouse")
    commands = parser.add_subparsers(dest="command", required=True)

    worker = commands.add_parser("worker", help="внутренний режим: один замер в своём процессе")
    worker.add_argument("--backend", choices=BACKENDS, required=True)
    worker.add_argument("--start", type=date.fromisoformat, required=True)
    worker.add_argument("--end", type=date.fromisoformat, required=True)
    worker.add_argument("--repeat", type=int, default=3)

    args = parser.parse_args(argv)
    if args.command == "worker":
        result = _worker(args.backend, args.start, args.end, args.repeat)
        # Родитель читает замер из stdout: единственная строка JSON.
        print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
