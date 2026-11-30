import asyncio, sys, os, threading, functools, http.server, socketserver
from playwright.async_api import async_playwright
HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, sys.argv[1] if len(sys.argv) > 1 else "out")
FPS = int(os.environ.get("FPS", "60"))  # the 30 fps app footage shows each frame twice
SCALE = float(os.environ.get("SCALE", "2"))  # 2: a 4K master, so the app footage's small text stays sharp
TIMES = [float(x) for x in sys.argv[2].split(",")] if len(sys.argv) > 2 else None
os.makedirs(OUT, exist_ok=True)
class Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *a): pass
H = functools.partial(Quiet, directory=HERE)
srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), H); port = srv.server_address[1]
threading.Thread(target=srv.serve_forever, daemon=True).start()
async def main():
    async with async_playwright() as p:
        b = await p.chromium.launch(args=["--force-color-profile=srgb"])
        pg = await b.new_page(viewport={"width": 1920, "height": 1080}, device_scale_factor=SCALE)  # 3840x2160 frames
        errs = []; pg.on("pageerror", lambda e: errs.append(str(e))); pg.on("console", lambda m: m.type == "error" and errs.append(m.text))
        await pg.goto(f"http://127.0.0.1:{port}/index.html?theme={os.environ.get('THEME','light')}"); await pg.wait_for_function("window.ready === true")
        await pg.evaluate("document.fonts.ready")
        dur = await pg.evaluate("window.DURATION")
        times = TIMES or [i / FPS for i in range(int(round(dur * FPS)))]
        for i, t in enumerate(times):
            await pg.evaluate(f"window.renderAt({t})")
            name = f"{i+1:05d}.jpg" if not TIMES else f"t{t:05.1f}.jpg"
            await pg.screenshot(path=os.path.join(OUT, name), type="jpeg", quality=92)
            if i % 300 == 0: print(i, len(times), flush=True)
        print("errors:", errs[:5]); await b.close()
asyncio.run(main())
