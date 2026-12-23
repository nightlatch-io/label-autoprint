"""Read the ship-to name and address off a shipping label PDF.

Uses the PDF's own text where there is some, otherwise reads the picture with
Tesseract (OCR), entirely on this computer. Returns None for a label rather than
guess: the block must end in a valid "CITY ST 12345" line, must be the ship-to
and not the return address, and every OCR word must be read with confidence.
"""
import csv
import io
import logging
import re
import subprocess
import tempfile
import time
from collections import namedtuple
from pathlib import Path

from PIL import Image

log = logging.getLogger("label-autoprint")

MAX_PAGES = 10
MIN_CONFIDENCE = 60     # Tesseract's 0-100 score, for every word of the address
TIME_LIMIT = 90         # seconds of OCR per PDF; reading an address must not hold up printing

STATES = set("AL AK AZ AR CA CO CT DE DC FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM "
             "NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY PR VI GU AS MP AA AE AP".split())
CITY_LINE = re.compile(r"[A-Za-z][A-Za-z .'\-]*,?\s+([A-Z]{2}),?\s+\d{5}(-\d{4})?")
MARKER = re.compile(r"SHIP\s*TO:?|TO:", re.I)

Word = namedtuple("Word", "x y w h text conf")
Segment = namedtuple("Segment", "x y w h text conf")      # words that sit together on one line


def segments(lines):
    """Split lines of words where there's a wide gap, and after a "SHIP TO" marker."""
    out = []
    for words in lines:
        run = []
        for w in sorted(words, key=lambda w: w.x):
            if run:
                gap = w.x - (run[-1].x + run[-1].w)
                marker = re.fullmatch(r"(SHIP\s*)?TO:?", " ".join(r.text for r in run), re.I)
                if gap > 1.5 * max(w.h, run[-1].h) or (marker and w.text.upper().rstrip(":") != "TO"):
                    out.append(run)
                    run = []
            run.append(w)
        if run:
            out.append(run)
    return [Segment(r[0].x, min(w.y for w in r), r[-1].x + r[-1].w - r[0].x, max(w.h for w in r), " ".join(w.text for w in r),
                    min(w.conf for w in r)) for r in out]


def address_blocks(segs):
    """Every group of left-aligned lines ending in a city/state/ZIP line, as lists of segments."""
    blocks = []
    for city in segs:
        m = CITY_LINE.fullmatch(city.text)
        if not m or m.group(1) not in STATES:
            continue
        block = [city]
        while len(block) < 5:
            top = block[0]
            above = [s for s in segs if abs(s.x - top.x) <= top.h and 0 < top.y - s.y <= 2.2 * top.h
                     and not CITY_LINE.fullmatch(s.text) and not MARKER.fullmatch(s.text)]
            if not above:
                break
            block.insert(0, max(above, key=lambda s: s.y))
        if len(block) >= 3:     # name, street, city
            blocks.append(block)
    return blocks


def ship_to(segs):
    """The ship-to address as a list of lines, or None if it isn't certain which one it is."""
    blocks = address_blocks(segs)
    markers = [s for s in segs if MARKER.fullmatch(s.text)]
    if len(markers) == 1:
        m = markers[0]
        near = [b for b in blocks if b[0].x >= m.x - m.h and -m.h <= b[0].y - m.y <= 4 * m.h]
        if len(near) != 1:
            return None
        block = near[0]
    elif not markers and len(blocks) == 2:
        # No "SHIP TO" printed (USPS's own labels): the return address is always the upper one.
        block = max(blocks, key=lambda b: b[0].y)
    else:
        return None
    if min(s.conf for s in block) < MIN_CONFIDENCE:
        return None
    return [s.text for s in block]


def pdf_words(pdf, page):
    """Lines of words from the PDF's own text. Text printed sideways is turned upright by -layout."""
    out = subprocess.run(["pdftotext", "-layout", "-f", str(page), "-l", str(page), str(pdf), "-"],
                         check=True, capture_output=True, text=True, timeout=30).stdout
    # One character cell = 1 wide; a line = 2 tall, so a gap of 4+ spaces starts a new column.
    return [[Word(m.start(), 2 * row, len(m.group()), 2, m.group(), 100) for m in re.finditer(r"\S+", line)]
            for row, line in enumerate(out.replace("\f", "").splitlines())]


def ocr_words(img, timeout):
    with tempfile.TemporaryDirectory() as td:
        png = Path(td) / "label.png"
        img.save(png, dpi=(300, 300))
        out = subprocess.run(["tesseract", str(png), "-", "--dpi", "300", "--psm", "11", "tsv"],
                             check=True, capture_output=True, text=True, timeout=timeout).stdout
    lines = {}
    for r in csv.DictReader(io.StringIO(out), delimiter="\t", quoting=csv.QUOTE_NONE):
        if r["level"] == "5" and r["text"].strip():
            lines.setdefault((r["block_num"], r["par_num"], r["line_num"]), []).append(
                Word(int(r["left"]), int(r["top"]), int(r["width"]), int(r["height"]), r["text"].strip(),
                     float(r["conf"])))
    return list(lines.values())


def ocr_ship_to(img, deadline):
    """Read the whole label to find "SHIP TO:", then only the address beside it, away from the
    barcodes, which otherwise get mixed into the text."""
    left = lambda: max(deadline - time.monotonic(), 1)
    segs = segments(ocr_words(img, left()))
    markers = [s for s in segs if MARKER.fullmatch(s.text)]
    if len(markers) == 1:
        m = markers[0]
        box = (m.x + m.w + m.h // 4, max(m.y - m.h, 0), img.width, min(m.y + 9 * m.h, img.height))
        if box[2] - box[0] > 4 * m.h:
            blocks = address_blocks(segments(ocr_words(img.crop(box), left())))
            if len(blocks) == 1 and blocks[0][0].y < 8 * m.h and min(s.conf for s in blocks[0]) >= MIN_CONFIDENCE:
                return [s.text for s in blocks[0]]
    return ship_to(segs)


def content(png):
    """The page cropped to what's printed on it, or None if it's blank (same rule as printing)."""
    img = Image.open(png).convert("L")
    bbox = img.point(lambda v: 255 if v < 200 else 0).getbbox()
    return img.crop(bbox) if bbox else None


def read_addresses(pdf):
    """One entry per printed label in the PDF: a list of address lines, or None if it can't be read."""
    deadline = time.monotonic() + TIME_LIMIT
    found = []
    with tempfile.TemporaryDirectory() as td:
        subprocess.run(["pdftoppm", "-gray", "-r", "300", "-l", str(MAX_PAGES), "-png", str(pdf), f"{td}/page"],
                       check=True, timeout=120)
        for png in sorted(Path(td).glob("page*.png")):
            img = content(png)
            if img is None:
                continue
            result = None
            try:
                result = ship_to(segments(pdf_words(pdf, int(png.stem.split("-")[-1]))))
                # Labels are taller than wide, so a wide one is lying on its side.
                turns = (90, 270, 0, 180) if img.width > img.height else (0, 180, 90, 270)
                for turn in turns:
                    if result or time.monotonic() >= deadline:
                        break
                    result = ocr_ship_to(img.rotate(turn, expand=True), deadline)
            except FileNotFoundError as e:
                log.warning("Can't read addresses from picture labels: %s is not installed", e.filename)
            except (subprocess.SubprocessError, ValueError, KeyError) as e:
                log.warning("Could not read an address: %r", e)
            found.append(result)
    return found
