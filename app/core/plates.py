"""Госномера РК: нормализация, шаблоны, исправление похожих символов, показ."""

import re
from dataclasses import dataclass

KZ_PERSON = "kz_person"  # физ. лицо, новый образец: 191AVO02
KZ_LEGAL = "kz_legal"  # юр. лицо, новый образец: 056AF11
KZ_OLD = "kz_old"  # старый образец: A553ZYM

_REGION = r"(0[1-9]|1\d|20)"
PATTERNS = {
    KZ_PERSON: re.compile(rf"^\d{{3}}[A-Z]{{3}}{_REGION}$"),
    KZ_LEGAL: re.compile(rf"^\d{{3}}[A-Z]{{2}}{_REGION}$"),
    KZ_OLD: re.compile(r"^[A-Z]\d{3}[A-Z]{2,3}$"),
}

# Позиции нового образца: D — цифра, L — буква. Старый образец исправлениям не подлежит.
_LAYOUTS = {KZ_PERSON: "DDDLLLDD", KZ_LEGAL: "DDDLLDD"}
_TO_DIGIT = {"O": "0", "I": "1", "B": "8", "S": "5", "Z": "2"}
_TO_LETTER = {digit: letter for letter, digit in _TO_DIGIT.items()}

_SPACES = re.compile(r"[\s_]+")
_NEW_TAIL = re.compile(rf"^[A-Z]{{2,3}}{_REGION}$")


@dataclass(frozen=True)
class PlateCheck:
    text: str  # нормализованный текст; после исправления — исправленный
    kind: str | None  # KZ_PERSON, KZ_LEGAL, KZ_OLD или None (не номер РК)
    corrected: bool = False

    @property
    def valid(self) -> bool:
        return self.kind is not None


def region_tail(text: str) -> bool:
    """Текст похож на хвост номера нового образца — буквы и код региона без цифр (`AMX09`): цифры не попали в кадр."""
    return bool(_NEW_TAIL.match(text))


def normalize(raw: str) -> str:
    """Верхний регистр, без пробелов и символа заполнения `_`."""
    return _SPACES.sub("", raw or "").upper()


def match_kind(text: str) -> str | None:
    for kind, pattern in PATTERNS.items():
        if pattern.match(text):
            return kind
    return None


def _correct_to(text: str, layout: str) -> str | None:
    if len(text) != len(layout):
        return None
    out = []
    for ch, slot in zip(text, layout):
        if slot == "D":
            ch = _TO_DIGIT.get(ch, ch)
            if not ("0" <= ch <= "9"):
                return None
        else:
            ch = _TO_LETTER.get(ch, ch)
            if not ("A" <= ch <= "Z"):
                return None
        out.append(ch)
    return "".join(out)


def check(raw: str) -> PlateCheck:
    """Точное совпадение с любым шаблоном; иначе исправление по позиции — только для нового образца."""
    text = normalize(raw)
    kind = match_kind(text)
    if kind:
        return PlateCheck(text, kind)
    for kind, layout in _LAYOUTS.items():
        fixed = _correct_to(text, layout)
        if fixed and PATTERNS[kind].match(fixed):
            return PlateCheck(fixed, kind, corrected=True)
    return PlateCheck(text, None)


def format_plate(text: str) -> str:
    """Для показа: `191 AVO 02`, `056 AF 11`, `A 553 ZYM`; остальные — как прочитаны."""
    kind = match_kind(text)
    if kind == KZ_PERSON:
        return f"{text[:3]} {text[3:6]} {text[6:]}"
    if kind == KZ_LEGAL:
        return f"{text[:3]} {text[3:5]} {text[5:]}"
    if kind == KZ_OLD:
        return f"{text[0]} {text[1:4]} {text[4:]}"
    return text


# Ввод номера человеком (фильтр журнала, исправление номера)
_INPUT_SEPARATORS = re.compile(r"[\s\-._]+")
_CYRILLIC_LOOKALIKE = str.maketrans("АВЕКМНОРСТУХ", "ABEKMHOPCTYX")
CORRECTED_PLATE = re.compile(r"^[A-Z0-9]{1,10}$")


def normalize_input(raw: str | None) -> str:
    """Верхний регистр, без пробелов, дефисов, точек и `_`; кириллица, похожая на латиницу, — латиницей."""
    return _INPUT_SEPARATORS.sub("", raw or "").upper().translate(_CYRILLIC_LOOKALIKE)
