"""Render outputs -> the files the website and READMEs use.

Run from this folder after `./render.sh`:  python3 export.py
"""
import glob, os, subprocess
from PIL import Image

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
IMAGES = os.path.join(ROOT, "docs", "images")
PROMO = os.path.join(ROOT, "promo")
FFMPEG = "ffmpeg"

for theme in ("light", "dark"):
    master = os.path.join(PROMO, f"openprogram-tour-{theme}.mp4")
    # website hero: 1280x720 H.264
    subprocess.run([FFMPEG, "-loglevel", "error", "-y", "-i", master, "-vf", "scale=1280:720:flags=lanczos",
                    "-c:v", "libx264", "-profile:v", "high", "-pix_fmt", "yuv420p", "-crf", "27", "-preset", "veryslow",
                    "-tune", "animation", "-movflags", "+faststart", "-an",
                    os.path.join(IMAGES, f"openprogram-tour-{theme}.mp4")], check=True)
    frames = sorted(glob.glob(os.path.join(HERE, f"out_{theme}", "*.jpg")))
    # poster: the finished title card (2.6 s)
    Image.open(frames[77]).convert("RGB").resize((1280, 720), Image.LANCZOS).save(
        os.path.join(IMAGES, f"openprogram-tour-{theme}.jpg"), quality=86, optimize=True, progressive=True)
    # README: animated WebP, 880 wide, 15 fps
    ims = [Image.open(f).convert("RGB").resize((880, 495), Image.LANCZOS) for f in frames[::2]]
    ims[0].save(os.path.join(IMAGES, f"openprogram-tour-{theme}.webp"), save_all=True, append_images=ims[1:],
                duration=1000 * 2 // 30, loop=0, quality=60, method=4)
