"""Точность OCR в режиме одиночного кропа.

Запуск: docker compose run --rm web python -m tools.eval_ocr /data/testsets/commons_kz

В папке — `labels.csv` с колонками `crop,plate,category` и кропы номеров в `plate_crops/`.
Итоговый номер кропа — голосование двух OCR-моделей по тем же правилам, что в конвейере (шаблоны РК, исправление похожих символов),
без порога в 3 прочтения; текст вне шаблонов РК со средней уверенностью < 0.9 или короче 5 символов — «не распознан».
"""

import argparse
import csv
import sys
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

import cv2

from worker.detector import session_options
from worker.plate_reader import PlateReader, Votes

UNRECOGNIZED = "—"


def levenshtein(a: str, b: str) -> int:
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def char_accuracy(predicted: str | None, truth: str) -> float:
    """1 − редакционное расстояние / длина правильного номера; «не распознан» — 0."""
    if not predicted or not truth:
        return 0.0
    return max(0.0, 1.0 - levenshtein(predicted, truth) / len(truth))


@dataclass
class Row:
    crop: str
    truth: str
    category: str
    predicted: str | None
    per_model: list[str | None]  # прочтение ocr_main и ocr_second


def single_crop_result(readings) -> str | None:
    votes = Votes()
    for r in readings:
        if r is not None:
            votes.add(r)
    return votes.result(min_reads=0).plate


def evaluate(folder: Path, reader) -> list[Row]:
    rows = []
    with open(folder / "labels.csv", newline="", encoding="utf-8") as f:
        for item in csv.DictReader(f):
            image = cv2.imread(str(folder / "plate_crops" / item["crop"]))
            if image is None:
                print(f"не найден кроп: {item['crop']}", file=sys.stderr)
                continue
            readings = reader.ocr_each(image)
            rows.append(Row(item["crop"], item["plate"].strip().upper(), item.get("category", ""),
                            single_crop_result(readings), [r.text if r else None for r in readings]))
    return rows


def report(rows: list[Row]) -> str:
    groups: dict[str, list[Row]] = defaultdict(list)
    for r in rows:
        groups[r.category].append(r)
    groups["всего"] = rows
    lines = [
        "| Категория | Кропов | Номер верно | Точность ГРНЗ | Точность по символам | Не распознан | "
        "ocr_main верно | ocr_second верно |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for name, items in groups.items():
        n = len(items)
        ok = sum(r.predicted == r.truth for r in items)
        chars = sum(char_accuracy(r.predicted, r.truth) for r in items) / n if n else 0.0
        unrec = sum(r.predicted is None for r in items)
        m1 = sum(r.per_model[0] == r.truth for r in items)
        m2 = sum(r.per_model[1] == r.truth for r in items)
        lines.append(f"| {name} | {n} | {ok} из {n} | {ok / n:.1%} | {chars:.1%} | {unrec} | {m1} | {m2} |"
                     if n else f"| {name} | 0 | — | — | — | — | — | — |")
    errors = [r for r in rows if r.predicted != r.truth]
    if errors:
        lines += ["", "Ошибки (кроп: правильно → итог; прочтения обеих моделей):"]
        lines += [f"- {r.crop} [{r.category}]: {r.truth} → {r.predicted or UNRECOGNIZED}; "
                  f"{', '.join(p or UNRECOGNIZED for p in r.per_model)}" for r in errors]
    return "\n".join(lines)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Точность OCR на папке кропов с разметкой")
    parser.add_argument("folder", type=Path, help="папка с labels.csv и plate_crops/")
    args = parser.parse_args(argv)
    if not (args.folder / "labels.csv").is_file():
        print(f"нет файла {args.folder / 'labels.csv'}", file=sys.stderr)
        return 2
    rows = evaluate(args.folder, PlateReader(session_options()))
    print(report(rows))
    return 0


if __name__ == "__main__":
    sys.exit(main())
