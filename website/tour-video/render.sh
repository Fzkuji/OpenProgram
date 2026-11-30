#!/bin/bash
# Render both themes frame by frame (needs Playwright's Chromium), then encode
# the 4K (3840x2160) 60 fps masters into promo/. The source footage is in fx/.
set -e
cd "$(dirname "$0")"
mkdir -p ../../promo
for theme in light dark; do
  mkdir -p out_$theme
  THEME=$theme python3 render.py out_$theme
  ffmpeg -loglevel error -y -framerate 60 -i out_$theme/%05d.jpg -c:v libx264 -pix_fmt yuv420p -crf 18 \
    -preset slow -movflags +faststart ../../promo/openprogram-tour-$theme.mp4
done
