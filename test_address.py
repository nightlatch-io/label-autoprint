"""Address reading with made-up addresses. Run: python3 -m unittest -v"""
import shutil
import tempfile
import unittest
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

import address
from address import Word, segments, ship_to

RETURN = [(66, 300, "PAT SELLER"), (66, 330, "PO BOX 1"), (66, 360, "ANYTOWN KS 66002")]
TO = [(260, 700, "SAM BUYER"), (260, 740, "123 W SAMPLE RD # 7"), (260, 780, "EXAMPLE CITY FL 32001-0001")]


def words(rows, conf=95):
    """(x, y, text) rows -> OCR-like lines, 16 px per character, 28 px tall."""
    lines = {}
    for x, y, text in rows:
        for t in text.split(" "):
            lines.setdefault(y, []).append(Word(x, y, 16 * len(t), 28, t, conf))
            x += 16 * (len(t) + 1)
    return list(lines.values())


def read(rows, **k):
    return ship_to(segments(words(rows, **k)))


class ShipTo(unittest.TestCase):
    want = [t for _, _, t in TO]

    def test_marker_beside_the_name(self):
        noise = [(900, 300, "0001"), (800, 380, "H001"), (400, 900, "ID: #abc"), (300, 1000, "USPS TRACKING #")]
        self.assertEqual(read(RETURN + [(100, 700, "SHIP TO:")] + TO + noise), self.want)

    def test_marker_above(self):
        self.assertEqual(read(RETURN + [(260, 650, "SHIP TO:")] + TO), self.want)

    def test_no_marker_takes_the_lower_of_two(self):
        self.assertEqual(read(RETURN + TO), self.want)

    def test_apartment_line_is_kept(self):
        rows = [(260, 660, "SAM BUYER"), (260, 700, "APT 4")] + TO[1:]
        self.assertEqual(read(RETURN + rows), ["SAM BUYER", "APT 4"] + self.want[1:])

    def test_does_not_guess(self):
        self.assertIsNone(read(RETURN))                                         # maybe only the return address
        self.assertIsNone(read([(100, 700, "SHIP TO:")] + RETURN))              # nothing near the marker
        self.assertIsNone(read(RETURN + TO + [(260, 1000, "A B"), (260, 1040, "1 C ST"), (260, 1080, "D KS 66002")]))
        self.assertIsNone(read(RETURN + TO, conf=30))                           # OCR unsure
        self.assertIsNone(read(RETURN + TO[:2] + [(260, 780, "EXAMPLE CITY FL 32O01")]))    # misread ZIP
        self.assertIsNone(read(RETURN + TO[:2] + [(260, 780, "EXAMPLE CITY XQ 32001")]))    # no such state


@unittest.skipUnless(shutil.which("tesseract"), "tesseract is not installed")
class Picture(unittest.TestCase):
    """A drawn label with no text layer, read by the real OCR in every orientation."""
    def test_all_orientations(self):
        font = ImageFont.truetype("/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf", 40)
        img = Image.new("L", (1200, 1800), 255)
        d = ImageDraw.Draw(img)
        d.rectangle((10, 10, 1190, 1790), outline=0, width=4)
        for x, y, t in RETURN + [(66, 700, "SHIP TO:")] + TO:
            d.text((x, y * 1.3), t, font=font, fill=0)
        for turn in (0, 90, 180, 270):
            with self.subTest(turn), tempfile.TemporaryDirectory() as td:
                pdf = Path(td) / "l.pdf"
                img.rotate(turn, expand=True).save(pdf, "PDF", resolution=300)
                got = [[t.replace("# 7", "#7") for t in a or []] for a in address.read_addresses(pdf)]
                self.assertEqual(got, [[t.replace("# 7", "#7") for _, _, t in TO]])


if __name__ == "__main__":
    unittest.main()
