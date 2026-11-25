"""Постраничный вывод по 50 записей: журнал, личный кабинет, распознавания (ARCHITECTURE 6.1)."""

from dataclasses import dataclass

from sqlalchemy import func, select

PAGE_SIZE = 50


@dataclass(frozen=True)
class Page:
    items: list
    number: int  # с 1
    total_pages: int
    total: int = 0  # записей во всём списке

    @property
    def has_prev(self) -> bool:
        return self.number > 1

    @property
    def has_next(self) -> bool:
        return self.number < self.total_pages


def page_number(raw: str | None) -> int:
    """Номер страницы из адреса: не число — первая страница (а не ответ об ошибке)."""
    try:
        return int(raw or 1)
    except ValueError:
        return 1


def paginate(s, query, page: int) -> Page:
    """query — select(...) с сортировкой. Номер страницы за пределами — ближайшая существующая."""
    total = s.scalar(select(func.count()).select_from(query.order_by(None).subquery())) or 0
    total_pages = max(1, -(-total // PAGE_SIZE))
    number = min(max(1, page), total_pages)
    items = list(s.scalars(query.limit(PAGE_SIZE).offset((number - 1) * PAGE_SIZE)))
    return Page(items, number, total_pages, total)
