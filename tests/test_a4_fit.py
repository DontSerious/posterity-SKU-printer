# -*- coding: utf-8 -*-
"""printing_cups.a4_fit_page: an order-table screenshot laid out on one A4 page, turned when that prints it larger.

Expected numbers are worked by hand from A4 = 210 x 297 mm and a 5 mm margin
(at 100 dpi: page 827 x 1169 px, margin 20 px, usable 787 x 1129 px), not by
calling the code. The page is always portrait; a turned table lies on its side on it.

Run: uv run pytest
"""

from PIL import Image

import printing_cups


def black(w, h):
    return Image.new("L", (w, h), 0)


def bbox(page):
    # Ink box on the white page: invert so black content becomes non-zero
    return Image.eval(page.convert("L"), lambda v: 255 - v).getbbox()


def test_page_is_a4_portrait_at_given_dpi():
    page = printing_cups.a4_fit_page(black(100, 50), dpi=100)
    assert page.size == (827, 1169)


def test_wide_screenshot_is_turned_and_fills_the_page():
    """1000 x 500, turned: scale min(1129/1000, 787/500) = 1.129 -> 1129 x 564.5 on its side; upright it is only 787 x 393."""
    page = printing_cups.a4_fit_page(black(1000, 500), dpi=100)
    x0, y0, x1, y1 = bbox(page)
    assert (x0, y0, y1) == (20, 20, 20 + 1129)
    assert abs((x1 - x0) - 564.5) <= 1


def test_a_turned_page_reads_from_the_left_edge():
    """The first row of the table is at the left edge, so that a clockwise turn of the paper reads normally."""
    img = Image.new("L", (1000, 500), 255)
    img.paste(200, (10, 10, 990, 490))
    img.paste(0, (10, 10, 990, 110))
    page = printing_cups.a4_fit_page(img, dpi=100).convert("L")
    assert page.getpixel((40, 584)) < 50 and page.getpixel((500, 584)) > 150


def test_tall_screenshot_stays_upright():
    """500 x 2000 -> scale 1129/2000 -> 282.25 x 1129, centred horizontally."""
    page = printing_cups.a4_fit_page(black(500, 2000), dpi=100)
    x0, y0, x1, y1 = bbox(page)
    assert (y0, y1) == (20, 20 + 1129)
    assert abs((x1 - x0) - 282.25) <= 1
    assert abs((x0 + x1) / 2 - 827 / 2) <= 1


def test_blank_edges_are_cut_off():
    """A 1000 x 500 table in the middle of a 3000 x 3000 white picture prints nearly as large as the bare table."""
    img = Image.new("L", (3000, 3000), 255)
    img.paste(0, (1000, 1200, 2000, 1700))
    x0, y0, x1, y1 = bbox(printing_cups.a4_fit_page(img, dpi=100))
    assert y1 - y0 > 1129 * 0.95


def test_transparent_png_prints_white_not_black():
    img = Image.new("RGBA", (100, 50), (0, 0, 0, 0))   # fully transparent, RGB underneath is black
    page = printing_cups.a4_fit_page(img, dpi=100)
    assert page.convert("L").getextrema() == (255, 255)


def test_small_screenshot_is_enlarged():
    """A 300 px phone crop must not print stamp-sized: it is scaled up to the long side of the paper too."""
    page = printing_cups.a4_fit_page(black(300, 100), dpi=100)
    _, y0, _, y1 = bbox(page)
    assert (y0, y1) == (20, 20 + 1129)
