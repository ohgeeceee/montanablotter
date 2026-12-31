import sys
from playwright.sync_api import sync_playwright

url = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:5000/"
out = sys.argv[2] if len(sys.argv) > 2 else "/tmp/mb.png"
w = int(sys.argv[3]) if len(sys.argv) > 3 else 1440
h = int(sys.argv[4]) if len(sys.argv) > 4 else 2600

with sync_playwright() as p:
    b = p.chromium.launch(executable_path="/snap/bin/chromium", args=["--no-sandbox", "--disable-gpu"])
    pg = b.new_page(viewport={"width": w, "height": h}, device_scale_factor=1)
    pg.goto(url, wait_until="networkidle", timeout=30000)
    pg.wait_for_timeout(2500)
    pg.screenshot(path=out, full_page=True)
    print("saved", out, pg.title())
    b.close()