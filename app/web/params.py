"""ID записи в адресе и в форме: целое от 1 до предела INTEGER в SQLite.

Число вне диапазона (и не число) — ошибка проверки запроса, а не падение сервера:
обработчик в web.main показывает страницу `common.not_found` (ARCHITECTURE 6.1).
"""

from typing import Annotated

from fastapi import Form, Path, Query

SQLITE_MAX_INT = 2**63 - 1

PathId = Annotated[int, Path(ge=1, le=SQLITE_MAX_INT)]
QueryId = Annotated[int | None, Query(ge=1, le=SQLITE_MAX_INT)]
FormId = Annotated[int, Form(ge=1, le=SQLITE_MAX_INT)]
