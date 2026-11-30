"""Render outputs -> the files the website and READMEs use.

Run from this folder after `./render.sh`:  python3 export.py
(`--masters DIR --frames DIR_PATTERN --out DIR` write somewhere else, for a review.)

The website video is 1920x1080, scaled down from the 4K master with Lanczos
at 60 fps and CRF 20; a file over MAX_MB is encoded again at CRF 21, so the app
footage's small text stays readable while the page stays light.
"""
import argparse, glob, os, subprocess
from PIL import Image

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
FFMPEG = "ffmpeg"
FPS = 60  # the frames render.py wrote
MAX_MB = 22

ap = argparse.ArgumentParser()
ap.add_argument("--masters", default=os.path.join(ROOT, "promo"))
ap.add_argument("--frames", default=os.path.join(HERE, "out_{theme}"))
ap.add_argument("--out", default=os.path.join(ROOT, "docs", "images"))
args = ap.parse_args()


def site_video(master: str, out: str) -> int:
    for crf in (20, 21):
        subprocess.run([FFMPEG, "-loglevel", "error", "-y", "-i", master, "-vf", "scale=1920:1080:flags=lanczos",
                        "-c:v", "libx264", "-profile:v", "high", "-pix_fmt", "yuv420p", "-crf", str(crf),
                        "-preset", "veryslow", "-tune", "animation", "-movflags", "+faststart", "-an", out], check=True)
        if os.path.getsize(out) <= MAX_MB * 1024 * 1024:
            return crf
    return crf


for theme in ("light", "dark"):
    master = os.path.join(args.masters, f"openprogram-tour-{theme}.mp4")
    crf = site_video(master, os.path.join(args.out, f"openprogram-tour-{theme}.mp4"))
    print(theme, "site video at CRF", crf)
    frames = sorted(glob.glob(os.path.join(args.frames.format(theme=theme), "*.jpg")))
    # poster: the finished title card (2.6 s), at the video's size
    Image.open(frames[round(2.6 * FPS)]).convert("RGB").resize((1920, 1080), Image.LANCZOS).save(
        os.path.join(args.out, f"openprogram-tour-{theme}.jpg"), quality=88, optimize=True, progressive=True)
    # README: animated WebP, 880 wide, 15 fps
    ims = [Image.open(f).convert("RGB").resize((880, 495), Image.LANCZOS) for f in frames[::FPS // 15]]
    ims[0].save(os.path.join(args.out, f"openprogram-tour-{theme}.webp"), save_all=True, append_images=ims[1:],
                duration=1000 // 15, loop=0, quality=60, method=4)
