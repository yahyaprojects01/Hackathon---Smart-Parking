"""Расчёт оплаты стоянки (ARCHITECTURE 3.1).

Параметры (тариф, бесплатное время, ускорение времени) всегда передаются
из настроек в БД: в этом модуле нет ни одного значения тарифа.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta

SECONDS_PER_HOUR = 3600


@dataclass(frozen=True)
class Charge:
    duration_sec: int  # учётная длительность: реальная × time_scale
    paid_sec: int  # учётное платное время
    amount: int  # сумма, ₸


def real_duration_sec(entry_at: datetime, exit_at: datetime) -> int:
    """Целые секунды между въездом и выездом, дробная часть отбрасывается."""
    seconds = (exit_at - entry_at) // timedelta(seconds=1)
    return max(0, seconds)


def calculate_seconds(real_sec: int, tariff_per_hour: int, free_minutes: int, time_scale: int = 1) -> Charge:
    if real_sec < 0 or tariff_per_hour < 0 or free_minutes < 0 or time_scale < 1:
        raise ValueError("недопустимые параметры расчёта")
    duration = real_sec * time_scale
    free = free_minutes * 60
    if duration <= free:
        return Charge(duration_sec=duration, paid_sec=0, amount=0)
    paid = duration - free
    hours = -(-paid // SECONDS_PER_HOUR)  # каждый начатый час
    return Charge(duration_sec=duration, paid_sec=paid, amount=hours * tariff_per_hour)


def calculate(
    entry_at: datetime, exit_at: datetime, tariff_per_hour: int, free_minutes: int, time_scale: int = 1
) -> Charge:
    return calculate_seconds(real_duration_sec(entry_at, exit_at), tariff_per_hour, free_minutes, time_scale)
