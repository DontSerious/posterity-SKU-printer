"""print_tasks.TaskQueue: the print-task queue in front of the label printer (issue #5).

Expected behaviour comes from the user stories in DontSerious/posterity-SKU-printer#5,
not from the code: sizes compared, what gets written, what a delete does.
The fake device stands in for /dev/usb/lp0: it records every write and can stall
(the printer paused or its head open) or vanish (the printer switched off).

Run: uv run pytest tests/test_print_tasks.py
"""

import threading
import time

import pytest

import print_tasks


class FakeDevice:
    """written: every blob that reached the "printer", in order. stall set: writes hang until
    stopped. vanish_after n: the (n+1)th write raises, as if unplugged."""

    def __init__(self):
        self.written = []
        self.stall = threading.Event()
        self.vanish_after = None

    def open(self, printer):
        if printer != "LABEL":
            raise RuntimeError("no such printer")
        return object()

    def write(self, handle, data, stop):
        while self.stall.is_set():
            if stop():
                return False
            time.sleep(0.01)
        if self.vanish_after is not None and len(self.written) >= self.vanish_after:
            raise OSError(19, "No such device")
        self.written.append(data)
        return True

    def close(self, handle):
        pass


@pytest.fixture
def dev():
    return FakeDevice()


@pytest.fixture
def q(dev, tmp_path):
    return print_tasks.TaskQueue(dev, str(tmp_path / "last_paper.json"))


def labels(n, tag=b"L"):
    return [tag + bytes([i]) for i in range(n)]


def test_first_task_writes_header_then_every_label(q, dev):
    res = q.submit("LABEL", (60, 30), b"HDR", labels(3), source="sku")
    assert res["ok"] and res["printed"] == 3
    assert dev.written == [b"HDR", b"L\x00", b"L\x01", b"L\x02"]
    assert q.snapshot()["last"]["size"] == [60.0, 30.0]


def test_last_paper_size_survives_a_restart(dev, tmp_path):
    path = str(tmp_path / "last_paper.json")
    print_tasks.TaskQueue(dev, path).submit("LABEL", (90, 50), b"", labels(1), source="sku")
    assert print_tasks.TaskQueue(dev, path).snapshot()["last"]["size"] == [90.0, 50.0]


def test_size_different_from_last_paper_is_refused_and_nothing_is_written(q, dev):
    q.submit("LABEL", (90, 50), b"", labels(1), source="sku")
    dev.written.clear()
    res = q.submit("LABEL", (60, 30), b"HDR", labels(2), source="sku")
    assert not res["ok"]
    assert res["mismatch"]["expected"] == [90.0, 50.0]
    assert res["mismatch"]["basis"] == "last"
    assert dev.written == []
    assert q.snapshot()["last"]["size"] == [90.0, 50.0]


def test_confirming_the_new_size_prints_it(q, dev):
    q.submit("LABEL", (90, 50), b"", labels(1), source="sku")
    res = q.submit("LABEL", (60, 30), b"", labels(2), source="sku", confirmed=(60, 30))
    assert res["ok"] and res["printed"] == 2
    assert q.snapshot()["last"]["size"] == [60.0, 30.0]


def test_confirming_some_other_size_does_not_count(q, dev):
    q.submit("LABEL", (90, 50), b"", labels(1), source="sku")
    res = q.submit("LABEL", (60, 30), b"", labels(2), source="sku", confirmed=(100, 150))
    assert res.get("mismatch")


def test_same_size_within_a_tenth_of_a_millimetre_is_not_a_change(q):
    q.submit("LABEL", (60, 30), b"", labels(1), source="sku")
    assert q.submit("LABEL", (60.04, 29.96), b"", labels(1), source="sku")["ok"]


def test_erp_task_is_never_refused_and_becomes_the_last_paper_size(q, dev):
    q.submit("LABEL", (60, 30), b"", labels(1), source="sku")
    res = q.submit("LABEL", (90, 50), b"", labels(1), source="erp")
    assert res["ok"]
    assert q.snapshot()["last"]["size"] == [90.0, 50.0]
    assert q.submit("LABEL", (60, 30), b"", labels(1), source="sku")["mismatch"]["expected"] == [90.0, 50.0]


def test_backfeed_is_checked_but_not_listed_and_does_not_change_the_last_paper_size(q, dev):
    q.submit("LABEL", (60, 30), b"", labels(1), source="sku")
    assert q.backfeed("LABEL", (90, 50), b"BF").get("mismatch")
    assert q.backfeed("LABEL", (90, 50), b"BF", confirmed=(90, 50))["ok"]
    assert dev.written[-1] == b"BF"
    snap = q.snapshot()
    assert snap["last"]["size"] == [60.0, 30.0]
    assert snap["tasks"] == [] and [t["source"] for t in snap["recent"]] == ["sku"]


def test_backfeed_works_while_the_queue_is_paused(q, dev):
    dev.stall.set()
    start(q, "LABEL", (60, 30), b"", labels(5, b"A"), source="sku")
    wait_for(lambda: states(q) == ["printing"])
    q.delete(q.snapshot()["tasks"][0]["id"])
    wait_for(lambda: q.snapshot()["paused"] and not q.snapshot()["tasks"])
    dev.stall.clear()
    assert q.backfeed("LABEL", (60, 30), b"BF", confirmed=(60, 30))["ok"]
    assert dev.written[-1] == b"BF" and q.snapshot()["paused"]


def test_backfeed_is_refused_while_a_task_is_printing(q, dev):
    dev.stall.set()
    start(q, "LABEL", (60, 30), b"", labels(5, b"A"), source="sku")
    wait_for(lambda: states(q) == ["printing"])
    res = q.backfeed("LABEL", (60, 30), b"BF")
    assert not res["ok"] and not res.get("mismatch")
    assert b"BF" not in dev.written
    dev.stall.clear()


def start(q, *args, **kw):
    """submit() in a thread, as the web page and the ERP bridge do; returns a box for its result."""
    box = {}
    th = threading.Thread(target=lambda: box.setdefault("res", q.submit(*args, **kw)), daemon=True)
    th.start()
    box["thread"] = th
    return box


def wait_for(cond, timeout=2.0):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return
        time.sleep(0.01)
    raise AssertionError("condition never became true")


def states(q):
    return [t["state"] for t in q.snapshot()["tasks"]]


def test_a_new_task_is_compared_with_the_last_task_in_the_queue(q, dev):
    q.submit("LABEL", (60, 30), b"", labels(1), source="sku")
    dev.stall.set()
    start(q, "LABEL", (90, 50), b"", labels(5), source="sku", confirmed=(90, 50))
    wait_for(lambda: states(q) == ["printing"])
    start(q, "LABEL", (100, 150), b"", labels(1), source="sku", confirmed=(100, 150))
    wait_for(lambda: states(q) == ["printing", "queued"])
    res = q.submit("LABEL", (60, 30), b"", labels(1), source="sku")
    assert res["mismatch"]["expected"] == [100.0, 150.0]
    assert res["mismatch"]["basis"] == "queued"
    task = q.snapshot()["tasks"][0]
    assert (task["size"], task["total"], task["sent"], task["source"]) == ([90.0, 50.0], 5, 0, "sku")
    dev.stall.clear()


def test_deleting_a_queued_task_returns_it_unprinted(q, dev):
    dev.stall.set()
    a = start(q, "LABEL", (60, 30), b"", labels(2), source="sku")
    wait_for(lambda: states(q) == ["printing"])
    b = start(q, "LABEL", (60, 30), b"", labels(3, b"B"), source="sku")
    wait_for(lambda: states(q) == ["printing", "queued"])
    assert q.delete(q.snapshot()["tasks"][1]["id"])
    b["thread"].join(2)
    assert b["res"]["deleted"] and not b["res"].get("stopped") and b["res"]["printed"] == 0
    dev.stall.clear()
    a["thread"].join(2)
    assert a["res"]["ok"]
    assert not any(blob.startswith(b"B") for blob in dev.written)
    assert not q.snapshot()["paused"]


def test_deleting_the_printing_task_stops_it_pauses_the_queue_and_forgets_the_paper(q, dev):
    q.submit("LABEL", (90, 50), b"", labels(1), source="sku")
    dev.stall.set()
    a = start(q, "LABEL", (60, 30), b"", labels(50, b"A"), source="sku", confirmed=(60, 30))
    wait_for(lambda: states(q) == ["printing"])
    assert q.delete(q.snapshot()["tasks"][0]["id"])
    a["thread"].join(2)
    assert a["res"]["deleted"] and a["res"]["stopped"] and a["res"]["printed"] == 0
    snap = q.snapshot()
    assert snap["paused"] and snap["tasks"] == []
    assert snap["last"]["size"] is None
    dev.stall.clear()
    for size in ((90, 50), (60, 30)):
        res = q.submit("LABEL", size, b"", labels(1), source="sku")
        assert res["mismatch"]["basis"] == "unknown"


def test_tasks_behind_a_deleted_one_wait_until_someone_resumes(q, dev):
    dev.stall.set()
    start(q, "LABEL", (60, 30), b"", labels(5, b"A"), source="sku")
    wait_for(lambda: states(q) == ["printing"])
    b = start(q, "LABEL", (60, 30), b"", labels(2, b"B"), source="sku")
    wait_for(lambda: states(q) == ["printing", "queued"])
    q.delete(q.snapshot()["tasks"][0]["id"])
    dev.stall.clear()
    wait_for(lambda: states(q) == ["queued"])
    time.sleep(0.1)
    assert states(q) == ["queued"] and not any(x.startswith(b"B") for x in dev.written)
    q.resume()
    b["thread"].join(2)
    assert b["res"]["ok"] and b["res"]["printed"] == 2
    assert not q.snapshot()["paused"]


def test_printer_switched_off_mid_task_ends_it_without_resending(q, dev):
    q.submit("LABEL", (60, 30), b"", labels(1), source="sku")
    dev.vanish_after = len(dev.written) + 3
    res = q.submit("LABEL", (60, 30), b"HDR", labels(10, b"A"), source="sku")
    assert not res["ok"] and not res.get("deleted") and res["printed"] == 2
    snap = q.snapshot()
    assert snap["paused"] and snap["tasks"] == [] and snap["last"]["size"] is None
    dev.vanish_after = None
    assert q.submit("LABEL", (60, 30), b"", labels(1), source="sku")["mismatch"]["basis"] == "unknown"


def test_printer_missing_before_anything_is_written_changes_nothing(q, dev):
    q.submit("LABEL", (60, 30), b"", labels(1), source="sku")
    res = q.submit("NOPE", (60, 30), b"", labels(1), source="sku")
    assert not res["ok"] and "no such printer" in res["error"]
    snap = q.snapshot()
    assert not snap["paused"] and snap["tasks"] == [] and snap["last"]["size"] == [60.0, 30.0]


def test_a_finished_task_is_listed_as_sent_for_a_few_seconds(q, dev):
    q.submit("LABEL", (60, 30), b"", labels(4), source="file", title="labels.pdf")
    snap = q.snapshot()
    assert snap["tasks"] == []
    assert [(t["title"], t["sent"], t["state"]) for t in snap["recent"]] == [("labels.pdf", 4, "sent")]


def test_windows_path_can_check_and_record_without_the_queue(q):
    q.record((90, 50), source="sku")
    assert q.check((60, 30))["expected"] == [90.0, 50.0]
    assert q.check((60, 30), confirmed=(60, 30)) is None
    assert q.check((90, 50)) is None


def test_snapshot_says_which_size_the_next_task_is_compared_with(q, dev):
    assert q.snapshot()["expect"] == {"size": None, "basis": None, "at": None}
    q.submit("LABEL", (60, 30), b"", labels(1), source="sku")
    assert q.snapshot()["expect"]["size"] == [60.0, 30.0]
    assert q.snapshot()["expect"]["basis"] == "last"


def test_after_a_delete_even_a_task_matching_the_queue_tail_must_be_confirmed(q, dev):
    dev.stall.set()
    start(q, "LABEL", (90, 50), b"", labels(5, b"A"), source="sku")
    wait_for(lambda: states(q) == ["printing"])
    start(q, "LABEL", (60, 30), b"", labels(1, b"B"), source="sku", confirmed=(60, 30))
    wait_for(lambda: states(q) == ["printing", "queued"])
    q.delete(q.snapshot()["tasks"][0]["id"])
    wait_for(lambda: states(q) == ["queued"])
    res = q.submit("LABEL", (60, 30), b"", labels(1), source="sku")
    assert res["mismatch"]["basis"] == "unknown"
    dev.stall.clear()
