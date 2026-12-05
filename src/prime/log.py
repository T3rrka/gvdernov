"""Журнал: подробно в файл logs/prime.log, коротко на экран.

Секреты в журнал не попадают: ни строку подключения, ни пароль
ClickHouse мы не логируем. На уровне DEBUG urllib3 печатает адреса
запросов — поэтому его приглушаем.
"""

import logging
from pathlib import Path

from .config import ROOT

DEFAULT_PATH = ROOT / "logs" / "prime.log"


def setup_logging(path: Path | str = DEFAULT_PATH, level: int = logging.INFO) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)

    to_file = logging.FileHandler(path, encoding="utf-8")
    to_file.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    )

    to_screen = logging.StreamHandler()
    to_screen.setFormatter(logging.Formatter("%(levelname)s %(message)s"))

    logging.basicConfig(level=level, handlers=[to_file, to_screen], force=True)
    logging.getLogger("urllib3").setLevel(logging.WARNING)
