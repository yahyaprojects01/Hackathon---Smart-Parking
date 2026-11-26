"""Выборка кропов номеров для разметки (ARCHITECTURE 10, п. 1–2).

Запуск: docker compose run --rm web python -m tools.label_set /data/testsets/kz_video --camera 1

Берёт записи распознаваний камеры, у которых есть кроп номера, и раскладывает их в папку выборки:
`plate_crops/` — кропы, `labels.csv` (`crop,plate,category`) — предзаполнение итогом голосования системы,
`review.html` — локальная страница проверки: участник исправляет номер, категорию и исключает кропы,
которые человек прочитать не может, и дубли одной машины. Кнопка «Сохранить labels.csv» скачивает
проверенную разметку, ею заменяется `labels.csv` в папке выборки — это эталон для `tools.eval_ocr`.
Папка лежит на томе /data и в репозиторий не попадает.
"""

import argparse
import csv
import html
import json
import shutil
import sys
from pathlib import Path

import cv2
from sqlalchemy import select

from core import plates
from core.config import data_dir
from core.db import session as db_session
from core.models import Recognition

CATEGORY = {plates.KZ_PERSON: "kz_new", plates.KZ_LEGAL: "kz_new", plates.KZ_OLD: "kz_old"}
CATEGORIES = ("kz_new", "kz_old", "other")
MIN_CROP_WIDTH = 40  # уже — номер не читает и человек (ARCHITECTURE 10, п. 2)


def category(plate: str | None) -> str:
    return CATEGORY.get(plates.match_kind(plate or ""), "other")


def collect(camera_id: int) -> list[Recognition]:
    with db_session() as s:
        rows = s.scalars(select(Recognition).where(Recognition.camera_id == camera_id,
                                                   Recognition.plate_crop_path.is_not(None),
                                                   Recognition.plate_crop_path != "")
                         .order_by(Recognition.id)).all()
    return [r for r in rows if (data_dir() / r.plate_crop_path).is_file()]


def wide_enough(r: Recognition) -> bool:
    image = cv2.imread(str(data_dir() / r.plate_crop_path))
    return image is not None and image.shape[1] >= MIN_CROP_WIDTH


def build(folder: Path, rows: list[Recognition]) -> list[dict]:
    crops = folder / "plate_crops"
    crops.mkdir(parents=True, exist_ok=True)
    items = []
    for r in rows:
        name = f"r{r.id:06d}.jpg"
        shutil.copyfile(data_dir() / r.plate_crop_path, crops / name)
        items.append({"crop": name, "plate": r.plate or "", "category": category(r.plate), "reads": r.reads_count})
    with open(folder / "labels.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["crop", "plate", "category"])
        for it in items:
            w.writerow([it["crop"], it["plate"], it["category"]])
    (folder / "review.html").write_text(review_page(items), encoding="utf-8")
    return items


def review_page(items: list[dict]) -> str:
    """Страница проверки разметки: открывается в браузере как файл, без сервера."""
    options = "".join(f'<option value="{c}">{c}</option>' for c in CATEGORIES)
    cards = []
    for i, it in enumerate(items):
        cards.append(
            f'<div class="card" data-i="{i}"><img src="plate_crops/{html.escape(it["crop"])}" alt="">'
            f'<div class="meta">{html.escape(it["crop"])} · прочтений {it["reads"]}</div>'
            f'<input class="plate" value="{html.escape(it["plate"])}" placeholder="номер без пробелов">'
            f'<select class="cat">{options}</select>'
            f'<label><input type="checkbox" class="skip"> исключить</label></div>')
    data = json.dumps(items, ensure_ascii=False)
    return f"""<!doctype html>
<html lang="ru"><head><meta charset="utf-8"><title>Разметка номеров</title>
<style>
body{{font-family:system-ui,sans-serif;margin:16px;background:#f4f5f7}}
.grid{{display:grid;grid-template-columns:repeat(auto-fill,minmax(230px,1fr));gap:12px}}
.card{{background:#fff;border-radius:8px;padding:10px;display:flex;flex-direction:column;gap:6px}}
.card img{{width:100%;height:80px;object-fit:contain;background:#222;image-rendering:auto}}
.card.off{{opacity:.35}} .meta{{font-size:12px;color:#666}}
.plate{{font:600 18px monospace;text-transform:uppercase;padding:4px}}
.bar{{position:sticky;top:0;background:#f4f5f7;padding:8px 0;display:flex;gap:16px;align-items:center}}
button{{font-size:16px;padding:8px 16px}}
</style></head><body>
<div class="bar"><button id="save">Сохранить labels.csv</button><span id="count"></span></div>
<p>Впишите номер так, как он написан на номерном знаке, без пробелов (латиница и цифры). Отметьте «исключить»,
если человек не может прочитать номер на кропе или это та же машина, что на предыдущем кропе.</p>
<div class="grid">{''.join(cards)}</div>
<script>
const items = {data};
const KEY = "label_set:" + location.pathname;
let saved = {{}};
try {{ saved = JSON.parse(localStorage.getItem(KEY) || "{{}}"); }} catch (e) {{}}
document.querySelectorAll(".card").forEach(card => {{
  const it = items[card.dataset.i], s = saved[it.crop] || {{}};
  const plate = card.querySelector(".plate"), cat = card.querySelector(".cat"), skip = card.querySelector(".skip");
  plate.value = s.plate ?? it.plate; cat.value = s.category ?? it.category; skip.checked = s.skip ?? false;
  card.classList.toggle("off", skip.checked);
  const store = () => {{
    saved[it.crop] = {{plate: plate.value.toUpperCase().replace(/\\s+/g, ""), category: cat.value, skip: skip.checked}};
    card.classList.toggle("off", skip.checked);
    try {{ localStorage.setItem(KEY, JSON.stringify(saved)); }} catch (e) {{}}
    count();
  }};
  [plate, cat, skip].forEach(el => el.addEventListener("change", store));
}});
function rows() {{
  return [...document.querySelectorAll(".card")].filter(c => !c.querySelector(".skip").checked).map(c => [
    items[c.dataset.i].crop, c.querySelector(".plate").value.toUpperCase().replace(/\\s+/g, ""), c.querySelector(".cat").value]);
}}
function count() {{ document.getElementById("count").textContent = "В выборке: " + rows().length + " из " + items.length; }}
count();
document.getElementById("save").onclick = () => {{
  const empty = rows().filter(r => !r[1]).length;
  if (empty) {{ alert("Без номера: " + empty + ". Впишите номер или отметьте «исключить»."); return; }}
  const csv = "crop,plate,category\\n" + rows().map(r => r.join(",")).join("\\n") + "\\n";
  const a = document.createElement("a");
  a.href = URL.createObjectURL(new Blob([csv], {{type: "text/csv"}}));
  a.download = "labels.csv"; a.click();
}};
</script></body></html>
"""


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Кропы номеров камеры → папка выборки для разметки")
    parser.add_argument("folder", type=Path, help="папка выборки, например /data/testsets/kz_video")
    parser.add_argument("--camera", type=int, required=True, help="ID камеры, по которой собраны распознавания")
    args = parser.parse_args(argv)
    if (args.folder / "labels.csv").exists():
        print(f"{args.folder / 'labels.csv'} уже есть: разметка не перезаписывается", file=sys.stderr)
        return 2
    rows = collect(args.camera)
    wide = [r for r in rows if wide_enough(r)]
    items = build(args.folder, wide)
    print(f"{len(items)} кропов → {args.folder} (уже {MIN_CROP_WIDTH} пикселей не взято: {len(rows) - len(wide)}); "
          f"проверка разметки — {args.folder / 'review.html'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
