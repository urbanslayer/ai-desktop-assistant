"""TF11 gate 4 helper: extract inline <script> blocks from the hub page."""
import re
import pathlib
import sys

html = pathlib.Path("hub/static/index.html").read_text()
out = pathlib.Path(sys.argv[1])
out.mkdir(parents=True, exist_ok=True)
blocks = re.findall(r"<script[^>]*>(.*?)</script>", html, re.S)
n = 0
for i, b in enumerate(blocks):
    if not b.strip():
        continue
    (out / f"blk{i}.js").write_text(b)
    n += 1
print("blocks:", n)
