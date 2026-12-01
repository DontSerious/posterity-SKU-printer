"""printing_tspl.UsblpDevice: what it writes after a write that was stopped half-way.

A delete can stop a label in the middle of a BITMAP. The printer then reads whatever comes
next as bitmap bytes, so the next print task must start by filling that bitmap and
clearing it. Observed on the CT-428D 2026-12-01 (DontSerious/posterity-SKU-printer#5): a
truncated BITMAP left the printer silent to ~HS until 20000 bytes of 0xFF plus CLS arrived.
A pipe stands in for /dev/usb/lp0: it takes os.write and select the same way.

Run: uv run pytest tests/test_usblp_device.py
"""

import os

import printing_tspl


def _drain(fd):
    out = b""
    os.set_blocking(fd, False)
    try:
        while chunk := os.read(fd, 65536):
            out += chunk
    except BlockingIOError:
        pass
    return out


def test_a_write_after_a_stopped_one_starts_with_the_resync():
    r, w = os.pipe()
    dev = printing_tspl.UsblpDevice()
    assert dev.write(w, b"BITMAP 0,0,60,240,1,", lambda: True) is False
    assert dev.write(w, b"NEXT", lambda: False) is True
    got = _drain(r)
    assert got == b"\xff" * 25600 + b"\r\nCLS\r\n" + b"NEXT"


def test_writes_that_finished_are_not_padded():
    r, w = os.pipe()
    dev = printing_tspl.UsblpDevice()
    assert dev.write(w, b"ONE", lambda: False) is True
    assert dev.write(w, b"TWO", lambda: False) is True
    assert _drain(r) == b"ONETWO"
