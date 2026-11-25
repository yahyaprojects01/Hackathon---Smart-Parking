"""Расчёт оплаты: все случаи ARCHITECTURE 3.2 и варианты параметров."""

from datetime import datetime, timedelta

import pytest

from core.tariff import Charge, calculate, calculate_seconds, real_duration_sec

# (секунды, платное_с, сумма) — тариф 100 ₸/ч, бесплатно 15 мин, time_scale = 1
BASE_CASES = [
    (0, 0, 0),
    (899, 0, 0),
    (900, 0, 0),
    (901, 1, 100),
    (960, 60, 100),
    (4500, 3600, 100),
    (4501, 3601, 200),
    (4560, 3660, 200),
    (8100, 7200, 200),
    (11100, 10200, 300),
    (86400, 85500, 2400),
]


@pytest.mark.parametrize("seconds,paid,amount", BASE_CASES)
def test_base_cases(seconds, paid, amount):
    assert calculate_seconds(seconds, 100, 15) == Charge(seconds, paid, amount)


@pytest.mark.parametrize("seconds,paid,amount", [(s, p, a * 2) for s, p, a in BASE_CASES])
def test_tariff_200(seconds, paid, amount):
    assert calculate_seconds(seconds, 200, 15) == Charge(seconds, paid, amount)


@pytest.mark.parametrize(
    "seconds,paid,amount",
    [(0, 0, 0), (1, 1, 100), (900, 900, 100), (3600, 3600, 100), (3601, 3601, 200), (86400, 86400, 2400)],
)
def test_free_0(seconds, paid, amount):
    assert calculate_seconds(seconds, 100, 0) == Charge(seconds, paid, amount)


@pytest.mark.parametrize(
    "seconds,paid,amount",
    [(900, 0, 0), (1800, 0, 0), (1801, 1, 100), (5400, 3600, 100), (5401, 3601, 200), (86400, 84600, 2400)],
)
def test_free_30(seconds, paid, amount):
    assert calculate_seconds(seconds, 100, 30) == Charge(seconds, paid, amount)


def test_time_scale_60():
    # 30 с реального времени = 30 мин учётных → 100 ₸
    assert calculate_seconds(30, 100, 15, time_scale=60) == Charge(1800, 900, 100)
    # 15 с = 15 мин → 0 ₸
    assert calculate_seconds(15, 100, 15, time_scale=60) == Charge(900, 0, 0)
    # 76 с = 1 ч 16 мин → 200 ₸
    assert calculate_seconds(76, 100, 15, time_scale=60) == Charge(4560, 3660, 200)


def test_datetimes_drop_fraction():
    entry = datetime(2026, 12, 5, 9, 0, 0)
    assert real_duration_sec(entry, entry + timedelta(seconds=900, milliseconds=999)) == 900
    assert calculate(entry, entry + timedelta(seconds=900, milliseconds=999), 100, 15) == Charge(900, 0, 0)
    assert calculate(entry, entry + timedelta(hours=3, minutes=5), 100, 15) == Charge(11100, 10200, 300)
    assert calculate(entry, entry + timedelta(seconds=30, microseconds=500), 100, 15, 60).amount == 100


def test_exit_before_entry_is_zero():
    entry = datetime(2026, 12, 5, 9, 0, 0)
    assert real_duration_sec(entry, entry - timedelta(seconds=5)) == 0


@pytest.mark.parametrize("args", [(-1, 100, 15, 1), (10, -1, 15, 1), (10, 100, -1, 1), (10, 100, 15, 0)])
def test_invalid_params(args):
    with pytest.raises(ValueError):
        calculate_seconds(*args)
