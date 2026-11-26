#!/bin/sh
# Сборка демо-роликов эмулятора камеры (ARCHITECTURE 2.5, этап 11 плана) в одноразовом контейнере образа camera.
#   /videos — data/videos: ролики AGH, заготовки в build/ (размытый src18, титры), сюда пишутся результаты
#   /src    — hackathon-kit/testsets/kz_open_video/src: видео YouTube (CC BY, список — docs/LICENSES.md, раздел 5)
# Результат: /videos/demo.mp4, /videos/kz.mp4 и /videos/build/kz_eval.mp4 (видео целиком — для замера точности).
#
# Порядок (из корня проекта, PowerShell):
#   1. docker compose run --rm web python -m tools.demo_video blur /data/videos/agh_src18_hrc0.avi /data/videos/build/agh_src18_blur.avi
#   2. docker compose run --rm web python -m tools.demo_video title /data/videos/build/title_demo.png "<строка>" ...
#      и так же /data/videos/build/title_kz.png: источники записей и авторы видео
#   3. docker run --rm --entrypoint sh -v ${PWD}/camera:/camera:ro -v ${PWD}/data/videos:/videos
#        -v ${PWD}/hackathon-kit/testsets/kz_open_video/src:/src:ro bluenviron/mediamtx:1.21.4-ffmpeg /camera/build_videos.sh
#   4. docker compose restart camera
set -eu

B=/videos/build
NORM="scale=1280:720:force_original_aspect_ratio=decrease,pad=1280:720:(ow-iw)/2:(oh-ih)/2,fps=25,setsar=1,format=yuv420p"
ENC="-an -c:v libx264 -preset veryfast -crf 21 -g 50 -movflags +faststart"
IN_ZONE=80  # секунд в зоне у каждой машины: при time_scale = 60 — 80 мин, платно 65 мин → 200 ₸
LEAD=12     # секунд первого кадра перед машиной: дольше буфера потери трека (10 с), иначе трекер
            # отдаёт ID машины прошлого ролика, пропавшей на склейке, следующей машине (ARCHITECTURE 2.5)

ff() { ffmpeg -hide_banner -loglevel error -y "$@"; }

# Машина ролика AGH: LEAD с первого кадра (зона свободна), ролик до кадра TF, где машина в зоне,
# затем этот кадр повторяется, пока машина не простоит в зоне IN_ZONE секунд (въезд — ENTRY).
car() {  # car <выход> <ролик> <TF> <ENTRY>
  pad=$(awk -v t="$3" -v e="$4" -v z="$IN_ZONE" 'BEGIN { printf "%.2f", z - (t - e) }')
  ff -i "$2" -vf "trim=end_frame=1,$NORM,tpad=stop_mode=clone:stop_duration=$LEAD" $ENC "$B/lead_$1.mp4"
  ff -i "$2" -vf "trim=end=$3,setpts=PTS-STARTPTS,$NORM,tpad=stop_mode=clone:stop_duration=$pad" $ENC "$B/car_$1.mp4"
  printf "file 'lead_%s.mp4'\nfile 'car_%s.mp4'\n" "$1" "$1" >> "$B/demo.txt"
}

part() {  # part <список> <выход> <видео> <начало> <длительность>
  ff -ss "$4" -t "$5" -i "$3" -vf "$NORM" $ENC "$B/$2.mp4"
  printf "file '%s.mp4'\n" "$2" >> "$B/$1.txt"
}

title() {  # title <список> <png>
  ff -loop 1 -t 6 -i "$B/$2.png" -vf "$NORM" $ENC "$B/$2.mp4"
  printf "file '%s.mp4'\n" "$2" >> "$B/$1.txt"
}

join() {  # join <список> <результат>
  ff -f concat -safe 0 -i "$B/$1.txt" -c copy -movflags +faststart "$2.tmp.mp4"
  mv "$2.tmp.mp4" "$2"
}

# --- demo.mp4: «Демо: парковка» (въезд к шлагбауму, ролики AGH) ---
: > "$B/demo.txt"
car src1 /videos/agh_src1_hrc0.avi 20.52 2.4
car src4 /videos/agh_src4_hrc0.avi 18.0 3.4
car src18 "$B/agh_src18_blur.avi" 18.0 5.0   # номер размыт: имитация грязного номера (R4)
car src8 /videos/agh_src8_hrc0.avi 18.0 6.6
car src25 /videos/agh_src25_hrc0.avi 20.52 3.2
title demo title_demo
join demo /videos/demo.mp4

# --- kz.mp4: «Демо: номера РК» (открытые видео YouTube, CC BY) ---
: > "$B/kz.txt"
part kz kz_roadwatch /src/B3srhnEmVKY.mp4 0 125  # регистратор, Астана, номера нового образца
part kz kz_astana /src/V_1ReuhW5pE.mp4 80 32     # регистратор, Астана, пробка, номера старого образца
part kz kz_night /src/lL-ZPicNdqk.mp4 34 16      # регистратор, Астана, ночью
title kz title_kz
join kz /videos/kz.mp4

# --- kz_eval.mp4: все видео целиком — кропы номеров для замера точности (ARCHITECTURE 10) ---
# Слайд-шоу 4oAPkPiyczk не берётся: машины соседних фото стоят на одном месте кадра, и трекер склеивает их в один трек
: > "$B/eval.txt"
for v in ${EVAL_VIDEOS:-MbGFly5jPN4 INuDdfls0Cc V_1ReuhW5pE tcOWKd57pBM jlGt8qSTZgI pkyd4sWBQu0 lL-ZPicNdqk B3srhnEmVKY}; do
  ff -i "/src/$v.mp4" -vf "$NORM" $ENC "$B/eval_$v.mp4"
  printf "file 'eval_%s.mp4'\n" "$v" >> "$B/eval.txt"
done
join eval "$B/kz_eval.mp4"

ls -l /videos/demo.mp4 /videos/kz.mp4 "$B/kz_eval.mp4"
