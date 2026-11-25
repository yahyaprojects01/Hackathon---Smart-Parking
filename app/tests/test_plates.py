"""Шаблоны ГРНЗ РК (ARCHITECTURE 2.3, п. 3–4) на номерах выборки Wikimedia Commons."""

import pytest

from core.plates import KZ_LEGAL, KZ_OLD, KZ_PERSON, check, format_plate, normalize

# Правильные номера из labels.csv выборки Commons (hackathon-kit/testsets/commons_kz)
KZ_NEW = [
    "191AVO02", "880APE01", "429HUA12", "798AGT03", "015ADM02", "416AEP02", "013ATJ17", "666ALD02",
    "666ALD02", "187ALS01", "960AVK02", "639APU02", "267SZA05", "056AF11", "704FA02", "777NDZ02",
]
KZ_OLD_PLATES = [
    "A553ZYM", "K542BB", "A175EHO", "R575KMM", "H797BVM", "M796BPN", "P022SHM", "E419KLM",
    "A882ADP", "A204AK", "B253YON", "N803BB", "X763CD", "Z313ZZ", "N019AA",
]
OTHER = [
    "D001618", "D001618", "0007AA", "H783497", "H130110", "42GHA10", "3245AN", "J66002", "8621MK",
    "T339401", "T339401", "34PT227", "455AST", "KPA025", "KPA025", "72SK", "190AV", "009ADM",
    "UN091", "K003011", "M042266", "H783497", "4330AV", "A262KP", "K095KP", "CMD0572",
]


def test_sample_sizes():
    assert (len(KZ_NEW), len(KZ_OLD_PLATES), len(OTHER)) == (16, 15, 26)


@pytest.mark.parametrize("plate", KZ_NEW)
def test_kz_new_exact(plate):
    result = check(plate)
    assert result.kind in (KZ_PERSON, KZ_LEGAL)
    assert (result.text, result.corrected) == (plate, False)


@pytest.mark.parametrize("plate", KZ_OLD_PLATES)
def test_kz_old_exact(plate):
    result = check(plate)
    assert (result.text, result.kind, result.corrected) == (plate, KZ_OLD, False)


@pytest.mark.parametrize("plate", OTHER)
def test_other_not_changed(plate):
    # A262KP и K095KP точно совпадают со старым образцом, поэтому проверяется только неизменность текста
    assert check(plate).text == plate
    assert check(plate).corrected is False


@pytest.mark.parametrize("plate", sorted(set(OTHER) - {"A262KP", "K095KP"}))
def test_other_not_valid(plate):
    assert not check(plate).valid


@pytest.mark.parametrize(
    "read,expected,kind",
    [
        ("191AV002", "191AVO02", KZ_PERSON),  # ошибочные прочтения из теста OCR
        ("704FAO2", "704FA02", KZ_LEGAL),
        ("I9IAVO02", "191AVO02", KZ_PERSON),
        ("O56AF11", "056AF11", KZ_LEGAL),
        ("267528A05", None, None),  # 9 символов: не номер
        ("2675ZA05", "267SZA05", KZ_PERSON),
        ("88OAPE0I", "880APE01", KZ_PERSON),
    ],
)
def test_correction(read, expected, kind):
    result = check(read)
    if expected is None:
        assert not result.valid
    else:
        assert (result.text, result.kind, result.corrected) == (expected, kind, True)


def test_old_format_wins_over_correction():
    # точное совпадение со старым образцом раньше исправления в валидный 812OA10
    result = check("B120AIO")
    assert (result.text, result.kind, result.corrected) == ("B120AIO", KZ_OLD, False)


def test_old_format_is_never_corrected():
    # спецномера не превращаются в ложные номера старого образца
    assert not check("H130110").valid
    assert check("0007AA").text == "0007AA"
    assert not check("0007AA").valid


def test_region_range():
    assert check("191AVO20").valid
    assert not check("191AVO21").valid
    assert not check("191AVO00").valid
    assert not check("056AF99").valid


def test_normalize():
    assert normalize(" 191 avo_02__ ") == "191AVO02"
    assert normalize("") == ""
    assert normalize(None) == ""
    assert check("191 avo 02").text == "191AVO02"


@pytest.mark.parametrize(
    "text,shown",
    [
        ("191AVO02", "191 AVO 02"),
        ("056AF11", "056 AF 11"),
        ("A553ZYM", "A 553 ZYM"),
        ("K542BB", "K 542 BB"),
        ("D001618", "D001618"),
        ("PO12345", "PO12345"),
    ],
)
def test_format(text, shown):
    assert format_plate(text) == shown
