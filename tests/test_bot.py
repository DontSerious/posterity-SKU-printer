"""The WeChat print bot (bot.py), end to end: a fake WeChat, the real print service over HTTP, a fake label printer.

Expected behaviour comes from the numbered list in DontSerious/posterity-SKU-printer#6, not from the code;
the tests follow its order. The fake device records every write, so "nothing printed" means no byte
reached the printer. OCR is replaced by rows given in the test: reading a picture is tests/test_packing_list.py.

Run: uv run pytest tests/test_bot.py
"""

import base64
import io
import json
import re
import threading
import time

import pytest
from PIL import Image, ImageDraw
from werkzeug.serving import make_server

import app as service
import bot
import learned
import ocr
import print_tasks
import printing
import wechat

ME, SOMEBODY_ELSE = "me@im.wechat", "other@im.wechat"
LOGIN = {"ilink_bot_id": "bot-1", "ilink_user_id": ME, "bot_token": "secret-token", "baseurl": "https://example.invalid"}


class FakeDevice:
    def __init__(self):
        self.written = []
        self.stall = threading.Event()

    def open(self, printer):
        return object()

    def write(self, handle, data, stop):
        while self.stall.is_set():
            if stop():
                return False
            time.sleep(0.01)
        self.written.append(data)
        return True

    def close(self, handle):
        pass

    def labels(self):
        return [b for b in self.written if b"PRINT 1,1" in b]


class FakeWeChat:
    """Stands in for wechat.Client. sent: every text and picture the person sees, in order."""

    def __init__(self):
        self.sent, self.files, self.pictures_fail = [], {}, False
        self.incoming, self.stale = [], False

    def __call__(self, token, baseurl):
        assert token == LOGIN["bot_token"]
        return self

    def updates(self, cursor):
        if self.stale:
            raise wechat.Expired("stale")
        time.sleep(0.01)
        msgs, self.incoming = self.incoming, []
        return msgs, cursor

    def send_text(self, to, context, text):
        assert to == ME
        self.sent.append(text)

    def send_image(self, to, context, data):
        assert to == ME
        if self.pictures_fail:
            raise wechat.WeChatError("upload failed")
        self.sent.append(data)

    def download(self, item):
        return self.files[item["id"]]

    def texts(self):
        return [s for s in self.sent if isinstance(s, str)]

    def pictures(self):
        return [s for s in self.sent if isinstance(s, bytes)]


class Chat:
    """The person with the phone."""

    def __init__(self, bots, store, wx):
        self.bots, self.store, self.wx = bots, store, wx
        self.count = 0

    def _message(self, item, sender=ME, mid=None, at=None):
        self.count += 1
        self.bots.receive(self.store.account("bot-1"), {
            "message_type": 1, "message_id": mid or f"m{self.count}", "from_user_id": sender, "context_token": "ctx",
            "create_time_ms": int((at or time.time() + 0.01) * 1000), "item_list": [item]})

    def say(self, text, **kw):
        """Send a text, return what the bot answered right away."""
        before = len(self.wx.sent)
        self._message({"type": wechat.TEXT, "text_item": {"text": text}}, **kw)
        return "\n".join(s for s in self.wx.sent[before:] if isinstance(s, str))

    def send_file(self, name, data):
        self.wx.files[name] = data
        before = len(self.wx.sent)
        self._message({"type": wechat.FILE, "file_item": {"id": name, "file_name": name}})
        return "\n".join(s for s in self.wx.sent[before:] if isinstance(s, str))

    def send_screenshot(self, data=b"picture"):
        self.wx.files["shot"] = data
        before = len(self.wx.sent)
        self._message({"type": wechat.IMAGE, "image_item": {"id": "shot"}})
        return "\n".join(s for s in self.wx.sent[before:] if isinstance(s, str))

    def hears(self, part):
        wait_for(lambda: any(part in t for t in self.wx.texts()), f"no reply with {part!r}; got {self.wx.texts()}")


def wait_for(cond, why="condition never became true", timeout=5.0):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return
        time.sleep(0.01)
    raise AssertionError(why)


@pytest.fixture
def dev():
    return FakeDevice()


@pytest.fixture
def a4(monkeypatch):
    """Everything handed to the A4 printer: (what, bytes, copies)."""
    out = []
    monkeypatch.setattr(printing._cups, "is_queue", lambda p: p == "OFFICE")
    monkeypatch.setattr(printing._cups, "print_file",
                        lambda p, data, name, copies, job: out.append(("file", data, copies)) or "req-1")
    monkeypatch.setattr(printing._cups, "print_sheet",
                        lambda p, data, copies, job: out.append(("sheet", data, copies)) or "req-2")
    return out


@pytest.fixture
def url(dev, a4, tmp_path, monkeypatch):
    """The real print service on a free port, with its files in tmp_path."""
    monkeypatch.setattr(service, "CONFIG_PATH", str(tmp_path / "config.json"))
    monkeypatch.setattr(learned, "STORE_PATH", str(tmp_path / "learned.json"))
    monkeypatch.setattr(printing, "QUEUE", print_tasks.TaskQueue(dev, str(tmp_path / "last_paper.json")))
    monkeypatch.setattr(printing, "list_printers", lambda: [
        {"name": "LABEL", "kind": "label"}, {"name": "OFFICE", "kind": "office"}])
    monkeypatch.setattr(printing, "get_default_printer", lambda: "LABEL")
    monkeypatch.setattr(printing, "printer_resolution", lambda p: {})
    server = make_server("127.0.0.1", 0, service.app, threaded=True)
    threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
    yield f"http://127.0.0.1:{server.port}"
    dev.stall.clear()
    server.shutdown()


@pytest.fixture
def store(tmp_path):
    s = bot.Store(str(tmp_path / "bot.db"))
    s.bind("Tester", LOGIN)
    return s


@pytest.fixture
def wx():
    return FakeWeChat()


@pytest.fixture
def chat(url, store, wx):
    return Chat(bot.Bots(store, bot.Printer(url), wx), store, wx)


def pdf(w_mm, h_mm, pages=1, grey=0):
    """Pages with a filled square in the top left quarter, so a turned or stretched page shows."""
    out = []
    for _ in range(pages):
        img = Image.new("RGB", (round(w_mm * 10), round(h_mm * 10)), "white")
        ImageDraw.Draw(img).rectangle((50, 50, img.width // 2, img.height // 2), fill=(grey,) * 3)
        out.append(img)
    buf = io.BytesIO()
    out[0].save(buf, "PDF", resolution=254, save_all=True, append_images=out[1:])
    return buf.getvalue()


def row(sku, qty, **kw):
    return {"sku": sku, "qty": qty, "selected": True, "qty_detected": True, **kw}


def read(monkeypatch, *rows, total=None):
    monkeypatch.setattr(ocr, "recognize", lambda *a, **kw: {"rows": list(rows), "sheet_total": total, "raw_count": 0, "raw_texts": []})


def last_size():
    return printing.QUEUE.snapshot()["last"]["size"]


def printed_picture(blob):
    """What the TSPL bytes of one label put on paper, as an image."""
    parts, width, at = [], 0, 0
    while (m := re.compile(rb"BITMAP 0,\d+,(\d+),(\d+),1,").search(blob, at)):
        width, n = int(m[1]), int(m[2])
        parts.append(blob[m.end():m.end() + width * n])
        at = m.end() + width * n
    data = b"".join(parts)
    return Image.frombytes("1", (width * 8, len(data) // width), data)


def test_text_list_is_shown_first_and_printed_only_after_the_confirmation(chat, dev):
    reply = chat.say("US-PRO-06 X2\nEU-PRO-01 x1")
    assert "US-PRO-06 ×2" in reply and "EU-PRO-01 ×1" in reply
    assert "共 3 张" in reply and "60×30" in reply
    time.sleep(0.1)
    assert dev.written == []
    chat.say("打印")
    chat.hears("3 张标签已发给标签机")
    assert len(dev.labels()) == 3


def test_a_confirmation_sent_before_the_answer_does_not_count(chat, dev):
    early = time.time()
    time.sleep(0.02)
    chat.say("US-PRO-06 X1")
    assert "看过之后再回复一次" in chat.say("打印", at=early)
    assert "看过之后再回复一次" in chat.say("全部打印", at=early)
    assert dev.written == []
    chat.say("打印")
    chat.hears("1 张标签已发给标签机")


def test_cancelled_things_cannot_be_printed(chat, dev):
    chat.say("US-PRO-06 X2")
    assert "不打了" in chat.say("取消")
    assert "没有等着确认" in chat.say("打印")
    assert dev.written == []


def test_a_question_older_than_30_minutes_no_longer_counts(chat, dev, monkeypatch):
    chat.say("US-PRO-06 X2")
    later = time.time() + 31 * 60
    monkeypatch.setattr(bot.time, "time", lambda: later)
    assert "没有等着确认" in chat.say("打印", at=later)
    assert dev.written == []


def test_with_several_waiting_the_bot_asks_which(chat, dev):
    chat.say("US-PRO-06 X2")
    chat.say("EU-PRO-01 X1")
    assert "[1] 文字清单 不打了" in pick(chat, chat.say("取消"), "[1]")
    chat.say("A3-DW-AUR X4")
    reply = chat.say("打印")
    assert "[2]" in reply and "[3]" in reply and dev.written == []
    pick(chat, reply, "[2]")
    chat.hears("1 张标签已发给标签机")
    assert len(dev.labels()) == 1


def test_print_all(chat, dev):
    chat.say("US-PRO-06 X2")
    chat.say("EU-PRO-01 X1")
    pick(chat, chat.say("打印"), "全部打印")
    wait_for(lambda: len(dev.labels()) == 3)


def test_small_talk_gets_the_help_and_prints_nothing(chat, dev):
    assert "SKU 清单" in chat.say("你好")
    assert dev.written == []


def test_screenshot_rows_are_marked_and_checked_against_the_total(chat, monkeypatch):
    read(monkeypatch, row("US-PRO-06", 2), row("EU-PRO-01", 1, low_confidence=True), row("EU-PRO-02", 1, qty_detected=False),
         row("A3-DW-AUR", 3, suggestion="A3-DW-AVR"), row("AIR-SEA", 1, selected=False), total=7)
    lines = chat.send_screenshot().split("\n")
    line = dict(enumerate((t for t in lines if t.startswith("· ")), 1))
    assert "⚠" not in line[1]
    assert all("⚠" in line[n] for n in (2, 3, 4))
    assert "A3-DW-AVR" in line[4]
    assert any("AIR-SEA" in t and "没算进来" in t for t in lines)
    assert any("合计一致" in t and "7" in t for t in lines)


def test_screenshot_that_does_not_add_up_says_so(chat, monkeypatch):
    read(monkeypatch, row("US-PRO-06", 2), total=9)
    reply = chat.send_screenshot()
    assert "合计是 9" in reply and "加起来是 2" in reply


def test_every_picture_and_file_is_acknowledged_before_the_slow_work(chat, store, wx, monkeypatch):
    """The developer, 2026-12-28: when a conversion takes time, send some feedback first."""
    reading = threading.Event()
    monkeypatch.setattr(ocr, "recognize", lambda *a, **kw: reading.wait(5) and {"rows": [row("US-PRO-06", 1)]})
    wx.files = {"shot": b"picture", "labels.pdf": pdf(60, 30)}
    items = [{"type": wechat.IMAGE, "image_item": {"id": "shot"}}] * 2
    items.append({"type": wechat.FILE, "file_item": {"id": "labels.pdf", "file_name": "labels.pdf"}})
    chat.bots.start("bot-1")
    for i, item in enumerate(items):
        wx.incoming = [{"message_type": 1, "message_id": f"p{i}", "from_user_id": ME, "context_token": "c", "item_list": [item]}]
        wait_for(lambda: len(wx.sent) == i + 1)
    assert [t[:4] for t in wx.texts()] == ["收到截图", "收到截图", "收到「l"]
    reading.set()
    chat.hears("[3] labels.pdf")
    store.unbind("bot-1")


def test_correct_and_drop_a_row(chat, dev, monkeypatch):
    read(monkeypatch, row("US-PRO-O6", 2), row("EU-PRO-01", 5), row("EU-PRO-02", 1))
    chat.send_screenshot()
    assert "· US-PRO-06 ×4" in chat.say("改 1 US-PRO-06 X4")
    reply = chat.say("删 2")
    assert "EU-PRO-01" not in reply and "2 行，共 5 张" in reply
    assert learned.snapshot()["fixes"]
    chat.say("打印")
    chat.hears("5 张标签已发给标签机")


def test_correcting_only_the_sku_keeps_the_quantity(chat, monkeypatch):
    read(monkeypatch, row("US-PRO-O6", 3))
    chat.send_screenshot()
    assert "· US-PRO-06 ×3" in chat.say("改 1 US-PRO-06")


def test_a4_prints_the_screenshot_once_and_no_labels(chat, dev, a4, monkeypatch):
    read(monkeypatch)
    chat.send_screenshot(b"the picture")
    chat.say("A4")
    chat.hears("截图已交给 A4 打印机")
    assert a4 == [("sheet", b"the picture", 1)] and dev.written == []
    assert "没有等着的截图" in chat.say("A4")
    assert len(a4) == 1


@pytest.mark.parametrize("page, size", [
    ((99.8, 99.8), (100, 100)), ((100, 150), (100, 150)), ((150, 100), (100, 150)), ((60, 30), (60, 30)),
    ((89.5, 50.4), (90, 50)), ((98, 98), (98, 98)), ((104, 200), (104, 200)),
    ((210, 297), None), ((105, 148), None),
])
def test_which_label_paper_a_size_means(page, size):
    assert bot.label_size(*page) == size


def test_pdf_is_shown_as_a_picture_before_the_question(chat, wx, dev):
    """The developer, 2026-12-28: a PDF is printed on 100×150 unless told otherwise."""
    reply = chat.send_file("labels.pdf", pdf(99.8, 99.8, pages=2))
    assert "收到「labels.pdf」" in wx.sent[0] and isinstance(wx.sent[1], bytes) and "1 打印" in wx.sent[2]
    assert "2 页" in reply and "标签纸 100×150" in reply and "99.8×99.8" in reply
    time.sleep(0.1)
    assert dev.written == []
    chat.say("打印")
    chat.hears("2 张标签已发给标签机")
    assert last_size() == [100.0, 150.0]


@pytest.mark.parametrize("page, grey", [((60, 30), 0), ((30, 60), 0), ((60, 30), 100), ((60, 30), 200)])
def test_the_picture_is_what_the_printer_gets(url, dev, page, grey):
    data, size = pdf(*page, grey=grey), (60, 30)
    printer = bot.Printer(url)
    shown = printer.pages("a.pdf", data, size)["previews"]
    assert printer.print_pdf("LABEL", "a.pdf", data, 1, size, None)["ok"]
    picture = Image.open(io.BytesIO(base64.b64decode(shown[0].split(",")[1]))).convert("1")
    paper = printed_picture(dev.labels()[0]).crop((0, 0, *picture.size))
    assert picture.tobytes() == paper.tobytes()
    assert (picture.convert("L").getextrema()[0] == 0) == (grey < 128)


@pytest.mark.parametrize("grey, black", [(100, True), (200, False)])
def test_the_picture_in_the_chat_is_the_black_and_white_one(chat, wx, grey, black):
    chat.send_file("labels.pdf", pdf(60, 30, grey=grey))
    seen = Image.open(io.BytesIO(wx.pictures()[0])).convert("L")
    assert (seen.getextrema()[0] == 0) == black


def test_pdf_whose_picture_cannot_be_sent_cannot_be_confirmed(chat, wx, dev):
    wx.pictures_fail = True
    assert "预览图发不出来" in chat.send_file("labels.pdf", pdf(60, 30))
    assert "没有等着确认" in chat.say("打印")
    assert dev.written == []


@pytest.mark.parametrize("copies", [0, 51, 1000])
def test_absurd_copies_print_nothing_and_keep_the_question(chat, dev, copies):
    chat.send_file("labels.pdf", pdf(60, 30))
    assert "没有打" in chat.say(f"打印 {copies}份")
    assert dev.written == []
    chat.say("打印")
    chat.hears("1 张标签已发给标签机")


def test_pdf_goes_to_the_a4_printer_as_the_original_file_when_asked(chat, dev, a4, wx):
    data = pdf(210, 297)
    reply = pick(chat, chat.send_file("list.pdf", data), "A4 打印机")
    assert "打在 A4 打印机上" in reply and len(wx.pictures()) == 2 and a4 == []
    chat.say("打印 2份")
    chat.hears("已交给 A4 打印机")
    assert a4 == [("file", data, 2)] and dev.written == []


def test_long_pdf_says_which_pages_were_not_shown(chat, wx):
    reply = chat.send_file("labels.pdf", pdf(60, 30, pages=23))
    assert "前 20 页" in reply and "3 页没有给你看" in reply
    assert len(wx.pictures()) == 5


def test_other_files_are_refused(chat, dev):
    assert "打不了" in chat.send_file("orders.xlsx", b"PK..")
    assert "没有等着确认" in chat.say("打印")


def test_changed_paper_needs_its_own_confirmation(chat, dev):
    chat.say("US-PRO-06 X1")
    chat.say("打印")
    chat.hears("1 张标签已发给标签机")
    chat.send_file("labels.pdf", pdf(100, 150))
    chat.say("打印 2份")
    chat.hears("机器里现在应该是 60×30")
    assert len(dev.labels()) == 1
    chat.wx.sent.clear()
    chat.say("打印")
    chat.hears("纸已经装对了")
    assert len(dev.labels()) == 1
    chat.say("已换")
    chat.hears("2 张标签已发给标签机")
    assert len(dev.labels()) == 3 and last_size() == [100.0, 150.0]


def test_a_list_on_changed_paper_is_asked_too(chat, dev):
    chat.send_file("labels.pdf", pdf(100, 150))
    chat.say("打印")
    chat.hears("1 张标签已发给标签机")
    chat.say("US-PRO-06 X2")
    chat.say("打印")
    chat.hears("机器里现在应该是 100×150")
    assert len(dev.labels()) == 1
    chat.say("已换")
    chat.hears("2 张标签已发给标签机")
    assert last_size() == [60.0, 30.0]


def test_the_web_pages_settings_stay_as_they_were(chat, url, dev, tmp_path):
    before = {"printer": "LABEL", "paper": {"mode": "custom", "paper_id": 256, "width_mm": 60.0, "height_mm": 30.0},
              "layout": {"text_only": True}}
    (tmp_path / "config.json").write_text(json.dumps(before))
    assert "mm，条码加文字" in chat.say("US-PRO-06 X1")
    chat.say("打印")
    chat.hears("1 张标签已发给标签机")
    chat.send_file("labels.pdf", pdf(100, 100))
    chat.say("打印")
    chat.hears("纸已经装对了")
    chat.say("已换")
    wait_for(lambda: len(dev.labels()) == 2)
    assert json.loads((tmp_path / "config.json").read_text()) == before


def pick(chat, reply, label):
    """Answer with the number that stands before the option the way a person reads it off the list."""
    number = next(line.split(" ")[0] for line in reply.split("\n") if re.match(r"\d+ ", line) and label in line)
    return chat.say(number)


def test_changing_the_paper_goes_by_numbers(chat, dev):
    """The developer, 2026-12-28: nothing to remember; I say 换纸, you list them, I pick 1, 2 or 3."""
    chat.say("US-PRO-06 X1")
    chat.say("打印")
    chat.hears("1 张标签已发给标签机")
    chat.say("EU-PRO-01 X1")
    menu = chat.say("换纸")
    assert re.search(r"^1 60×30.*机器里现在应该是这种", menu, re.M)
    assert [t in menu for t in ("2 90×50", "3 100×100", "4 100×150")] == [True] * 3
    assert "标签纸 90×50" in chat.say("2")
    assert len(dev.labels()) == 1
    chat.say("打印")
    chat.hears("纸已经装对了")
    chat.say("已换")
    wait_for(lambda: len(dev.labels()) == 2)
    assert last_size() == [90.0, 50.0]
    assert "标签纸 60×30" in chat.say("EU-PRO-01 X1")


def test_preview_of_a_list_is_what_the_printer_gets(chat, url, wx, dev, monkeypatch):
    """The developer, 2026-12-28: add a reply that makes you send a preview picture."""
    drawn, real = [], bot.Printer.label
    monkeypatch.setattr(bot.Printer, "label", lambda *a: drawn.append(real(*a)) or drawn[-1])
    reply = chat.say("US-PRO-06 X1\nEU-PRO-01 X1")
    reply = pick(chat, reply, "看预览图")
    assert len(wx.pictures()) == 1 and "正在画预览图" in reply and "1 打印" in reply
    assert dev.written == []
    chat.say("打印")
    chat.hears("2 张标签已发给标签机")
    for picture, label in zip(drawn, dev.labels(), strict=True):
        shown = Image.open(io.BytesIO(picture)).convert("1")
        assert shown.tobytes() == printed_picture(label).crop((0, 0, *shown.size)).tobytes()


def test_asking_for_a_preview_by_word_also_works_for_a_pdf(chat, wx):
    assert "先把要打的" in chat.say("预览")
    chat.send_file("labels.pdf", pdf(60, 30))
    assert "1 打印" in chat.say("预览")
    assert len(wx.pictures()) == 2 and wx.pictures()[0] == wx.pictures()[1]


def test_text_only_and_barcode_by_number(chat, monkeypatch):
    """The developer, 2026-12-28: put text only into the list of numbers."""
    layouts, real = [], printing.print_labels
    monkeypatch.setattr(printing, "print_labels", lambda *a, **kw: layouts.append(a[3]) or real(*a, **kw))
    reply = chat.say("US-PRO-06 X1")
    assert "标签纸 60×30 mm，条码加文字" in reply and "打印条码" not in reply
    reply = pick(chat, reply, "只打文字")
    assert "标签纸 60×30 mm，只打文字" in reply
    reply = pick(chat, reply, "打印条码")
    assert "标签纸 60×30 mm，条码加文字" in reply
    assert "mm，只打文字" in chat.say("只打印文字")
    chat.say("打印")
    chat.hears("1 张标签已发给标签机")
    assert layouts[0]["text_only"] is True


def test_change_a_row_by_number(chat):
    reply = chat.say("US-PRO-06 X2\nEU-PRO-01 X1")
    rows = pick(chat, reply, "改 SKU 或张数")
    assert "1 US-PRO-06 ×2" in rows and "2 EU-PRO-01 ×1" in rows
    assert "EU-PRO-01 ×1" in chat.say("2")
    reply = chat.say("5")
    assert "· EU-PRO-01 ×5" in reply and "共 7 张" in reply
    pick(chat, reply, "改 SKU 或张数")
    chat.say("1")
    assert "· US-PRO-07 ×2" in chat.say("US-PRO-07")


def test_drop_a_row_by_number_or_leave_it(chat):
    reply = chat.say("US-PRO-06 X2\nEU-PRO-01 X1")
    pick(chat, reply, "去掉一行")
    reply = chat.say("0")
    assert "2 行，共 3 张" in reply
    pick(chat, reply, "去掉一行")
    assert "1 行，共 1 张" in chat.say("1")


def test_no_other_number_prints(chat, dev):
    for number in "023456":
        chat.say("US-PRO-06 X1")
        chat.say(number)
        chat.say("取消")
    time.sleep(0.1)
    assert dev.written == []


def test_one_prints_the_list_it_was_shown_with_and_only_once(chat, dev):
    """The developer, 2026-12-28: use 1 to print; cancelling has no point."""
    chat.say("US-PRO-06 X5")
    reply = chat.say("EU-PRO-01 X1")
    assert re.search("^1 打印$", reply, re.M) and "取消" not in reply
    assert dev.written == []
    chat.say("1")
    chat.hears("[2] 文字清单：1 张标签已发给标签机")
    chat.say("1")
    time.sleep(0.1)
    assert len(dev.labels()) == 1


def test_paper_change_and_a_picture_without_sku_by_number(chat, dev, a4, monkeypatch):
    chat.say("US-PRO-06 X1")
    chat.say("1")
    chat.hears("1 张标签已发给标签机")
    chat.send_file("labels.pdf", pdf(100, 150))
    chat.say("1")
    chat.hears("1 纸已经装对了，打印")
    chat.say("1")
    wait_for(lambda: len(dev.labels()) == 2)
    read(monkeypatch)
    pick(chat, chat.send_screenshot(b"no sku in it"), "A4")
    wait_for(lambda: a4 == [("sheet", b"no sku in it", 1)])
    assert len(dev.labels()) == 2


def test_labels_and_the_a4_sheet_together(chat, dev, a4, monkeypatch):
    """The developer, 2026-12-28: drop the A4-only entry, add one that prints the A4 sheet at the same time."""
    chat.send_file("labels.pdf", pdf(100, 150))
    chat.say("1")
    chat.hears("1 张标签已发给标签机")
    read(monkeypatch, row("US-PRO-06", 2))
    reply = chat.send_screenshot(b"the picture")
    assert reply.count("A4") == 1
    pick(chat, reply, "打印，同时打印 A4 纸")
    chat.hears("纸已经装对了")
    chat.say("1")
    chat.hears("2 张标签已发给标签机")
    assert len(dev.labels()) == 3 and a4 == [("sheet", b"the picture", 1)]
    assert "没有等着确认" in chat.say("打印")


def test_a_number_sent_before_the_list_does_not_count(chat, dev):
    early = time.time()
    time.sleep(0.02)
    chat.say("US-PRO-06 X1")
    chat.say("换纸")
    assert "不算数" in chat.say("2", at=early)
    assert "标签纸 90×50" in chat.say("2")
    assert "不算数" in chat.say("1", at=early)
    assert dev.written == []


@pytest.mark.parametrize("words, size", [("80×40", "80×40"), ("100x100", "100×100"), ("100*150mm", "100×150"), ("50 X 90", "90×50")])
def test_another_paper_size_can_be_typed(chat, words, size):
    chat.say("US-PRO-06 X1")
    pick(chat, chat.say("换纸"), "别的尺寸")
    assert f"标签纸 {size} mm" in chat.say(words)


@pytest.mark.parametrize("words", ["210×297", "3×3", "100×900"])
def test_paper_the_label_printer_cannot_take_is_asked_again(chat, words):
    chat.say("US-PRO-06 X1")
    pick(chat, chat.say("换纸"), "别的尺寸")
    assert "打不了" in chat.say(words)
    assert "标签纸 80×40" in chat.say("80×40")


def test_other_paper_for_a_pdf_is_shown_again(chat, wx, dev, a4):
    chat.send_file("list.pdf", pdf(210, 297))
    before = len(wx.pictures())
    reply = pick(chat, chat.say("换纸"), "90×50")
    assert len(wx.pictures()) == before + 1 and "重出样张" in reply and "打在标签纸 90×50" in reply
    assert dev.written == []
    chat.say("打印")
    chat.hears("1 张标签已发给标签机")
    assert last_size() == [90.0, 50.0] and a4 == []


def test_pdf_copies_by_number(chat, dev):
    pick(chat, chat.send_file("labels.pdf", pdf(60, 30, pages=2)), "改份数")
    assert "太多了" in chat.say("51")
    assert "2 页，每页 3 份" in chat.say("3")
    chat.say("打印")
    chat.hears("6 张标签已发给标签机")


def test_the_task_list_names_the_bot_as_the_source(chat):
    chat.say("US-PRO-06 X1")
    chat.say("打印")
    chat.hears("1 张标签已发给标签机")
    assert printing.QUEUE.snapshot()["last"]["source"] == "bot"


def test_nobody_can_pass_as_the_erp_and_skip_the_size_check(url):
    client = service.app.test_client()
    body = {"printer": "LABEL", "rows": [{"sku": "US-PRO-06", "qty": 1}], "source": "erp",
            "paper": {"width_mm": 60, "height_mm": 30}}
    assert client.post("/api/print", json=body).status_code == 200
    body["paper"] = {"width_mm": 90, "height_mm": 50}
    assert client.post("/api/print", json=body).status_code == 409


def test_the_web_page_still_saves_its_settings(url, tmp_path):
    body = {"printer": "LABEL", "rows": [{"sku": "US-PRO-06", "qty": 1}], "paper": {"width_mm": 90, "height_mm": 50}}
    assert service.app.test_client().post("/api/print", json=body).status_code == 200
    assert json.loads((tmp_path / "config.json").read_text())["paper"]["width_mm"] == 90


def test_only_the_person_who_scanned_is_answered(chat, wx, dev):
    chat.say("US-PRO-06 X1")
    before = len(wx.sent)
    chat.say("打印", sender=SOMEBODY_ELSE)
    time.sleep(0.1)
    assert len(wx.sent) == before and dev.written == []


def test_scanning_again_replaces_the_old_binding(store):
    store.bind("Tester", {**LOGIN, "ilink_bot_id": "bot-2", "bot_token": "new"})
    assert [(a["bot_id"], a["token"]) for a in store.accounts()] == [("bot-2", "new")]


def test_the_database_is_private(store, tmp_path):
    assert (tmp_path / "bot.db").stat().st_mode & 0o077 == 0


class FakeLogin:
    def __init__(self, *answers):
        self.answers, self.codes, self.pictures = list(answers), [], 0

    def start_login(self, tokens):
        self.pictures += 1
        return {"qrcode": f"q{self.pictures}", "content": f"https://example.invalid/{self.pictures}"}

    def poll_login(self, qrcode, host, code):
        if code:
            self.codes.append(code)
        return self.answers.pop(0) if self.answers else {"status": "wait"}


def test_bind_page_from_the_code_to_a_working_bot(url, tmp_path, wx, monkeypatch):
    monkeypatch.setattr(bot, "BASE_DIR", str(tmp_path))
    store = bot.Store(str(tmp_path / "new.db"))
    bots = bot.Bots(store, bot.Printer(url), wx)
    login = FakeLogin({"status": "expired"}, {"status": "scaned"}, {"status": "need_verifycode"}, {"status": "confirmed", **LOGIN})
    web = bot.create_web(store, bot.Binder(store, bots, login)).test_client()
    assert web.get("/").status_code == 200
    assert web.post("/api/bind", json={"name": " "}).status_code == 400
    sid = web.post("/api/bind", json={"name": "Tester"}).get_json()["id"]
    state = lambda: web.get(f"/api/bind/{sid}").get_json()["status"]
    wait_for(lambda: state() == "code")
    assert web.post(f"/api/bind/{sid}/code", json={"code": "42"}).get_json()["ok"]
    wait_for(lambda: state() == "done")
    assert login.codes == ["42"] and login.pictures == 2
    wx.incoming.append({"message_type": 1, "message_id": "x", "from_user_id": ME, "context_token": "c",
                        "item_list": [{"type": wechat.TEXT, "text_item": {"text": "US-PRO-06 X1"}}]})
    wait_for(lambda: any("US-PRO-06 ×1" in t for t in wx.texts()))
    listed = web.get("/api/accounts")
    assert listed.get_json()[0]["name"] == "Tester" and "secret-token" not in listed.get_data(as_text=True)
    assert web.post("/api/unbind", json={"id": "bot-1"}).get_json()["ok"]
    assert web.get("/api/accounts").get_json() == []


def test_a_colleague_is_bound_by_a_code_sent_into_the_chat(chat, store, wx, monkeypatch):
    """The developer, 2026-12-28: let the bot make a QR code that copies the bot."""
    started = []
    monkeypatch.setattr(chat.bots, "start", started.append)
    colleague = {**LOGIN, "ilink_bot_id": "bot-2", "ilink_user_id": SOMEBODY_ELSE, "bot_token": "other-token"}
    login = FakeLogin({"status": "expired"}, {"status": "need_verifycode"}, {"status": "scaned"}, {"status": "confirmed", **colleague})
    bot.Binder(store, chat.bots, login)
    assert "叫什么" in chat.say("二维码")
    assert wx.pictures() == []
    chat.say("小李")
    chat.hears("二维码过期了")
    assert len(wx.pictures()) == 1
    chat.say("1")
    chat.hears("把数字发给我")
    chat.say("4207")
    chat.hears("「小李」绑定好了")
    assert login.codes == ["4207"] and started == ["bot-2"]
    assert [(a["name"], a["user_id"]) for a in store.accounts()] == [("Tester", ME), ("小李", SOMEBODY_ELSE)]
    assert not any("token" in t for t in wx.texts())


def test_a_stale_binding_is_shown_as_expired(store, url, wx):
    wx.stale = True
    bot.Bots(store, bot.Printer(url), wx).start_all()
    wait_for(lambda: store.account("bot-1")["expired"])
    store.unbind("bot-1")


def test_a_message_delivered_twice_counts_once_also_across_a_restart(chat, url, store, wx, dev):
    chat.say("US-PRO-06 X1", mid="a")
    before = len(wx.sent)
    chat.say("US-PRO-06 X1", mid="a")
    again = Chat(bot.Bots(store, bot.Printer(url), wx), store, wx)
    again.say("US-PRO-06 X1", mid="a")
    assert len(wx.sent) == before


def test_a_print_cut_off_by_a_restart_is_reported_once_and_not_repeated(store, url, wx, dev):
    store.job_start("bot-1", "文字清单 [1]")
    bots = bot.Bots(store, bot.Printer(url), wx)
    bots.desk.report_interrupted()
    bots.desk.report_interrupted()
    assert len(wx.texts()) == 1 and "文字清单 [1]" in wx.texts()[0] and "不清楚" in wx.texts()[0]
    assert dev.written == []


def test_a_lost_connection_after_sending_is_unknown_and_not_repeated(chat, dev, monkeypatch):
    calls = []

    def lost(url, **kw):
        calls.append(url)
        raise bot.requests.ConnectionError

    chat.say("US-PRO-06 X1")
    monkeypatch.setattr(bot.requests, "post", lost)
    chat.say("打印")
    chat.hears("打没打完不清楚")
    assert len(calls) == 1
    assert "没有等着确认" in chat.say("打印")


def test_print_service_down_keeps_the_question(store, wx, chat, dev, monkeypatch):
    chat.say("US-PRO-06 X1")
    real = chat.bots.desk._printer._url
    chat.bots.desk._printer._url = "http://127.0.0.1:9"
    assert "没有交出去" in chat.say("打印")
    chat.bots.desk._printer._url = real
    chat.say("打印")
    chat.hears("1 张标签已发给标签机")
    assert len(dev.labels()) == 1


def test_a_task_deleted_on_the_web_page_is_reported(chat, dev):
    dev.stall.set()
    chat.say("US-PRO-06 X2")
    chat.say("打印")
    wait_for(lambda: printing.QUEUE.snapshot()["tasks"])
    printing.QUEUE.delete(printing.QUEUE.snapshot()["tasks"][0]["id"])
    chat.hears("被删除")
    chat.say("EU-PRO-01 X1")
    assert "队列暂停着" in chat.say("打印")
    dev.stall.clear()
