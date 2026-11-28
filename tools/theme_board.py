"""Build a static theme board: all five VYBE palettes side by side.

Pulls the live stylesheet from the running app so the board is judged against
production CSS, not a copy.
"""

import os
import sys
import urllib.request

OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "board.html")
CSS_SRC = "http://localhost:8099/static/style.css"

HEAD = """<!DOCTYPE html>
<html lang="en" data-theme="sage">
<head>
<meta charset="UTF-8">
<title>VYBE theme board</title>
<link rel="stylesheet" href="board.css">
<style>
  body {{ background:#fff; margin:0; padding:16px; font-family:ui-monospace,monospace; }}
  .grid {{ display:grid; grid-template-columns:repeat(3,1fr); gap:14px; }}
  .board {{ background:var(--paper); color:var(--ink); padding:16px 16px 0; border-radius:6px;
            border:1px solid #e8e8e8; overflow:hidden; }}
  .board__label {{ font-size:10px; letter-spacing:.22em; text-transform:uppercase; color:#999;
                   margin-bottom:12px; }}
  .board .ledger__rows {{ mask-image:none; -webkit-mask-image:none; max-height:none;
                          overflow:visible; margin-right:0; padding-right:0; }}
  .board .ledger {{ margin-bottom:0; }}
  .board .footbar {{ position:static; margin:0 -16px; }}
  .board .masthead {{ margin-bottom:0; }}
  .board .standfirst {{ display:none; }}
</style>
</head>
<body>
<div class="grid">
"""

TAIL = """</div>
</body></html>
"""

ARROW = ('<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" '
         'aria-hidden="true"><path d="M12 4v12M6.5 10.5 12 16l5.5-5.5M5 20h14"/></svg>')
GEAR = ('<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" '
        'stroke-linejoin="round" aria-hidden="true"><path d="M10.3 2.6a1.6 1.6 0 0 1 3.4 0l.2 1.3a7.5 '
        '7.5 0 0 1 1.8.75l1.05-.78a1.6 1.6 0 0 1 2.4 2.4l-.78 1.05c.34.55.6 1.16.75 1.8l1.3.2a1.6 '
        '1.6 0 0 1 0 3.4l-1.3.2a7.5 7.5 0 0 1-.75 1.8l.78 1.05a1.6 1.6 0 0 1-2.4 2.4l-1.05-.78a7.5 '
        '7.5 0 0 1-1.8.75l-.2 1.3a1.6 1.6 0 0 1-3.4 0l-.2-1.3a7.5 7.5 0 0 1-1.8-.75l-1.05.78a1.6 '
        '1.6 0 0 1-2.4-2.4l.78-1.05a7.5 7.5 0 0 1-.75-1.8l-1.3-.2a1.6 1.6 0 0 1 0-3.4l1.3-.2c.15-.64'
        '.41-1.25.75-1.8l-.78-1.05a1.6 1.6 0 0 1 2.4-2.4l1.05.78a7.5 7.5 0 0 1 1.8-.75z"/>'
        '<circle cx="12" cy="12" r="2.9"/></svg>')
GO = ('<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" '
      'aria-hidden="true"><path d="M4 12h14M12.5 5.5 19 12l-6.5 6.5"/></svg>')

ROWS = [
    ("1", "3:18", "Like Real People Do", "Hozier", 100, "is-done"),
    ("2", "3:21", "Autumn Leaves", "Ed Sheeran", 46, ""),
    ("3", "3:32", "Sleep On The Floor", "The Lumineers", 0, ""),
    ("4", "1:51", "Ophelia", "The Lumineers", 0, "is-failed"),
]


def board(theme):
    rows = "".join(
        f'<li class="row {cls}" style="--fill:{pct}%">'
        f'<span class="col-idx">{n}</span><span class="col-len">{ln}</span>'
        f'<span class="col-name">{t}</span><span class="col-artist">{a}</span>'
        f'<span class="col-act"><button class="entry" type="button">{ARROW}</button></span>'
        f'</li>'
        for n, ln, t, a, pct, cls in ROWS
    )
    return f'''<div class="board" data-theme="{theme}">
  <div class="board__label">{theme}</div>
  <div class="masthead"><h1 class="wordmark">VYBE</h1>
    <button class="gear" type="button">{GEAR}</button></div>
  <form class="intake" onsubmit="return false">
    <label class="field"><span class="caret">&gt;</span>
      <input type="text" placeholder="open.spotify.com/track/…" readonly></label>
    <button class="go" type="button">{GO}</button>
  </form>
  <div class="ledger">
    <div class="ledger__head"><span class="col-idx">#</span><span class="col-len">len</span>
      <span class="col-name">track</span><span class="col-artist">artist</span>
      <span class="col-act"></span></div>
    <ol class="ledger__rows">{rows}</ol>
  </div>
  <div class="footbar">
    <div class="meter"><div class="meter__fill" style="width:25%"></div></div>
    <div class="tally"><span>1 / 4</span>
      <button class="act act--main" type="button">download all</button>
      <a class="act" href="#">donate</a></div>
  </div>
</div>'''


def main():
    themes = ["sage", "lilac", "butter", "blush", "slate"]
    here = os.path.dirname(OUT)
    try:
        css = urllib.request.urlopen(CSS_SRC, timeout=10).read().decode()
        with open(os.path.join(here, "board.css"), "w", encoding="utf-8") as fh:
            fh.write(css)
        print(f"style.css pulled from {CSS_SRC}")
    except Exception as e:
        print(f"could not fetch live css ({e}); falling back to local copy")
        local = os.path.join(os.path.dirname(here), "src", "static", "style.css")
        with open(local, encoding="utf-8") as src, \
                open(os.path.join(here, "board.css"), "w", encoding="utf-8") as dst:
            dst.write(src.read())

    html = HEAD.format() + "".join(board(t) for t in themes) + TAIL
    with open(OUT, "w", encoding="utf-8") as fh:
        fh.write(html)
    print(f"wrote {OUT}")


if __name__ == "__main__":
    sys.exit(main())
