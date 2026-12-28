"""微信打印机器人：在微信里发截图、SKU 清单或 PDF，选了「打印」才出纸。

规格是 DontSerious/posterity-SKU-printer#6，决定在 docs/adr/0003。用法和部署在 README「微信机器人」。

单独一个进程，只经 HTTP 调打印服务（app.py），重启它不影响正在打的任务。四块：
- Store：bot.db（SQLite）。绑定的微信、收过的消息、交给打印服务的任务。
- Printer：打印服务的那几个接口。
- Desk：对话。每个人有几件「待确认」的东西，存在内存里；重启就忘，要重发，不会误打。
- Binder / create_web：办公室内网的绑定页，扫码，也能解绑。

两条不能破的规矩：
- 打印请求发出去之后，不管超时还是断线，都不重发。结果不明就照实说，让人去看打印机。
- 收到消息先记下 message_id 再处理，微信重复推送也只算一次。
"""

from __future__ import annotations

import base64
import io
import json
import os
import re
import sqlite3
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

import requests
from flask import Flask, jsonify, render_template, request

import wechat

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SIZES = ((60.0, 30.0), (90.0, 50.0), (100.0, 100.0), (100.0, 150.0))
PDF_SIZE = (100.0, 150.0)
HEAD_MM = 104.0
MIN_MM, MAX_MM = 15.0, 300.0
SNAP_MM = 1.0
EXPIRE_SECONDS = 30 * 60
PREVIEW_PAGES = 20
PREVIEW_ROWS = 40
PER_PICTURE, PER_PICTURE_SMALL, SMALL_PX = 4, 10, 420
MAX_BYTES = 30 * 1024 * 1024
MAX_COPIES = 50
MAX_QTY = 500
TEXT_CHUNK = 1500
RETRY_EXPIRED_SECONDS = 3600
CODE_SECONDS = 180

HELP = ("发给我这三样之一：\n· 订单截图\n· SKU 清单，一行一个，比如 US-PRO-06 X2\n· PDF\n"
        "我会先把要打的内容发给你看，再列出能做的事，你回数字选。选了「打印」才出纸。\n"
        "想给同事也开一个机器人，回复「二维码」。")

_PRINT = re.compile(r"^打印\s*#?(?:(\d+)(?!\d|\s*份))?\s*(?:(\d+)\s*份)?$")
_CANCEL = re.compile(r"^取消\s*#?(\d+)?$")
_A4 = re.compile(r"^A4\s*#?(\d+)?$", re.I)
_CHANGED = re.compile(r"^(?:已换|换好)纸?了?\s*#?(\d+)?$")
_DROP = re.compile(r"^删\s*(\d+)$")
_SIZE = re.compile(r"^(\d+(?:\.\d+)?)\s*(?:mm)?\s*[x×*]\s*(\d+(?:\.\d+)?)\s*(?:mm)?$", re.I)
_PAPER = re.compile(r"^换(?:标签)?纸\s*([^\n]*)$")
_INVITE = re.compile(r"^(?:(?:给我|发|要|生成)?二维码|复制(?:机器人)?|(?:加|邀请)同事|邀请)$")
_TEXT_ONLY = re.compile(r"^只(?:打印|印|打)文字$")
_BARCODE = re.compile(r"^(?:带|加|打印|印)?条码(?:[加和+]文字)?$")
_EDIT = re.compile(r"^改\s*(\d+)\s+(.+)$", re.S)


class Refused(Exception):
    """打印服务不肯办，文字可以原样给人看。"""


class Offline(Exception):
    """打印服务连不上，这一单没有交出去。"""


class Unknown(Exception):
    """打印请求发出去了，没等到回话。"""


def label_size(w: float, h: float) -> tuple[float, float] | None:
    """这个尺寸对应哪种标签纸；None = 太宽，标签机打不下。

    差 1 mm 以内归到菜单里的标签纸：打印服务比对尺寸精确到 0.1 mm，99.8 × 99.8 会被当成换了纸。
    方向不论，打印时会自动转。"""
    short, long = sorted((w, h))
    if short > HEAD_MM:
        return None
    for size in SIZES:
        a, b = sorted(size)
        if abs(a - short) <= SNAP_MM and abs(b - long) <= SNAP_MM:
            return size
    return (round(w, 1), round(h, 1)) if w <= HEAD_MM else (round(h, 1), round(w, 1))


def fmt(size) -> str:
    return f"{size[0]:g}×{size[1]:g} mm"


def _layout_name(layout: dict) -> str:
    return "只打文字" if layout.get("text_only") else "条码加文字"


def _pictures(info: dict) -> list[bytes]:
    return [base64.b64decode(p.split(",", 1)[1]) for p in info["previews"]]


def contact_sheets(pages: list[bytes]) -> list[bytes]:
    """把每页的图拼成给人看的图，一张最多 PER_PICTURE 页（矮标签 PER_PICTURE_SMALL 页），每页带框和页码。"""
    from PIL import Image, ImageDraw, ImageFont

    font = ImageFont.load_default(36)
    out = []
    per = PER_PICTURE_SMALL if all(Image.open(io.BytesIO(p)).height <= SMALL_PX for p in pages) else PER_PICTURE
    for start in range(0, len(pages), per):
        group = [Image.open(io.BytesIO(p)).convert("RGB") for p in pages[start:start + per]]
        cols = 1 if len(group) == 1 else 2
        cell_w, cell_h = max(p.width for p in group), max(p.height for p in group)
        rows = -(-len(group) // cols)
        sheet = Image.new("RGB", (cols * (cell_w + 40), rows * (cell_h + 80)), (225, 225, 225))
        draw = ImageDraw.Draw(sheet)
        for i, page in enumerate(group):
            x, y = (i % cols) * (cell_w + 40) + 20, (i // cols) * (cell_h + 80) + 60
            draw.text((x, y - 48), str(start + i + 1), (60, 60, 60), font)
            sheet.paste(page, (x, y))
            draw.rectangle((x - 1, y - 1, x + page.width, y + page.height), outline=(120, 120, 120))
        sheet.thumbnail((1800, 1800))
        buf = io.BytesIO()
        sheet.save(buf, "PNG")
        out.append(buf.getvalue())
    return out


class Store:
    def __init__(self, path: str):
        fresh = not os.path.exists(path)
        self._db = sqlite3.connect(path, check_same_thread=False)
        if fresh:
            os.chmod(path, 0o600)
        self._lock = threading.Lock()
        with self._lock, self._db:
            self._db.executescript("""
                CREATE TABLE IF NOT EXISTS accounts (
                    bot_id TEXT PRIMARY KEY, user_id TEXT, name TEXT, token TEXT, baseurl TEXT,
                    cursor TEXT DEFAULT '', context TEXT DEFAULT '', expired INTEGER DEFAULT 0, bound_at REAL);
                CREATE TABLE IF NOT EXISTS seen (message_id TEXT PRIMARY KEY, at REAL);
                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY, bot_id TEXT, title TEXT, state TEXT, at REAL);""")

    def _run(self, sql: str, args=()) -> int:
        with self._lock, self._db:
            return self._db.execute(sql, args).rowcount

    def _all(self, sql: str, args=()) -> list[dict]:
        with self._lock:
            cur = self._db.execute(sql, args)
            names = [c[0] for c in cur.description]
            return [dict(zip(names, row)) for row in cur.fetchall()]

    def bind(self, name: str, login: dict) -> str:
        """记下一次绑定。同一个人重新扫码就换掉旧的那条。"""
        self._run("DELETE FROM accounts WHERE user_id = ? OR bot_id = ?", (login["ilink_user_id"], login["ilink_bot_id"]))
        self._run("INSERT INTO accounts (bot_id, user_id, name, token, baseurl, bound_at) VALUES (?, ?, ?, ?, ?, ?)",
                  (login["ilink_bot_id"], login["ilink_user_id"], name, login["bot_token"], login.get("baseurl") or "",
                   time.time()))
        return login["ilink_bot_id"]

    def unbind(self, bot_id: str) -> bool:
        return self._run("DELETE FROM accounts WHERE bot_id = ?", (bot_id,)) > 0

    def accounts(self) -> list[dict]:
        return self._all("SELECT * FROM accounts ORDER BY bound_at")

    def account(self, bot_id: str) -> dict | None:
        return next(iter(self._all("SELECT * FROM accounts WHERE bot_id = ?", (bot_id,))), None)

    def save_cursor(self, bot_id: str, cursor: str) -> None:
        self._run("UPDATE accounts SET cursor = ? WHERE bot_id = ?", (cursor, bot_id))

    def save_context(self, bot_id: str, context: str) -> None:
        self._run("UPDATE accounts SET context = ? WHERE bot_id = ?", (context, bot_id))

    def set_expired(self, bot_id: str, expired: bool) -> None:
        self._run("UPDATE accounts SET expired = ? WHERE bot_id = ?", (int(expired), bot_id))

    def first_time(self, message_id: str) -> bool:
        self._run("DELETE FROM seen WHERE at < ?", (time.time() - 30 * 86400,))
        return self._run("INSERT OR IGNORE INTO seen VALUES (?, ?)", (message_id, time.time())) > 0

    def job_start(self, bot_id: str, title: str) -> str:
        job = uuid.uuid4().hex
        self._run("INSERT INTO jobs VALUES (?, ?, ?, 'printing', ?)", (job, bot_id, title, time.time()))
        return job

    def job_end(self, job: str, state: str) -> None:
        self._run("UPDATE jobs SET state = ? WHERE id = ?", (state, job))

    def interrupted(self) -> list[dict]:
        """上次退出时还没回话的任务。取一次就标成 unknown，不会报第二遍。"""
        jobs = self._all("SELECT * FROM jobs WHERE state = 'printing'")
        self._run("UPDATE jobs SET state = 'unknown' WHERE state = 'printing'")
        return jobs


class Printer:
    """打印服务（app.py）的接口。"""

    def __init__(self, url: str):
        self._url = url.rstrip("/")

    def _ask(self, method: str, path: str, **kw) -> dict:
        """不出纸的请求：连不上是 Offline，服务说不行是 Refused。"""
        try:
            r = requests.request(method, self._url + path, timeout=180, **kw)
            body = r.json()
        except (requests.RequestException, ValueError):
            raise Offline from None
        if r.status_code != 200 or body.get("ok") is False:
            raise Refused(body.get("error") or f"HTTP {r.status_code}")
        return body

    def _print(self, path: str, **kw) -> dict:
        """出纸的请求。排队时服务会一直不回，所以不设读超时；发出去之后断了就是 Unknown。"""
        try:
            r = requests.post(self._url + path, timeout=(10, None), **kw)
            return r.json()
        except (requests.RequestException, ValueError):
            raise Unknown from None

    def text(self, text: str) -> dict:
        return self._ask("POST", "/api/parse-text", json={"text": text})

    def ocr(self, image: bytes) -> dict:
        return self._ask("POST", "/api/ocr", files={"image": ("wechat.jpg", image)})

    def learn_fix(self, wrong: str, right: str) -> None:
        self._ask("POST", "/api/learn", json={"kind": "fix", "wrong": wrong, "right": right})

    def settings(self) -> dict:
        """现在的标签机、A4 打印机，和网页上次保存的标签纸、版式。"""
        printers = self._ask("GET", "/api/printers")["printers"]
        cfg = self._ask("GET", "/api/config")
        def first(kind):
            return next((p["name"] for p in printers if p.get("kind", "label") == kind), "")
        return {"label": first("label"), "office": first("office"), "paper": cfg["paper"], "layout": cfg["layout"]}

    def label(self, sku: str, paper: dict, layout: dict) -> bytes:
        """一张 SKU 标签的 PNG，和真打同一个 render_label。"""
        try:
            r = requests.post(self._url + "/api/preview", json={"sku": sku, "paper": paper, "layout": layout}, timeout=60)
        except requests.RequestException:
            raise Offline from None
        if r.status_code != 200:
            raise Refused(f"{sku} 的预览图画不出来")
        return r.content

    def tasks(self) -> dict:
        return self._ask("GET", "/api/tasks")

    def pages(self, name: str, data: bytes, paper=None) -> dict:
        form = {"max_pages": str(PREVIEW_PAGES)}
        if paper:
            form["paper"] = json.dumps(_paper(paper))
        return self._ask("POST", "/api/file-info", files={"file": (name, data)}, data=form)

    def print_rows(self, printer: str, rows: list[dict], paper: dict, layout: dict, confirmed) -> dict:
        return self._print("/api/print", json={
            "printer": printer, "rows": rows, "paper": paper, "layout": layout,
            "confirmed": _paper(confirmed) if confirmed else None, "remember": False, "source": "bot"})

    def print_pdf(self, printer: str, name: str, data: bytes, copies: int, paper, confirmed) -> dict:
        form = {"printer": printer, "copies": str(copies), "remember": "0", "source": "bot"}
        if paper:
            form.update(use_paper="1", paper=json.dumps(_paper(paper)),
                        confirmed=json.dumps(_paper(confirmed) if confirmed else None))
        return self._print("/api/print-file", files={"file": (name, data)}, data=form)

    def print_sheet(self, image: bytes) -> dict:
        return self._print("/api/print-sheet", files={"image": ("wechat.jpg", image)})


def _paper(size) -> dict:
    return {"mode": "custom", "paper_id": 256, "width_mm": size[0], "height_mm": size[1]}


@dataclass
class Waiting:
    """一件待确认的东西。size 是标签纸 (宽, 高)，None 表示走 A4 打印机。"""

    no: int
    kind: str
    title: str
    printer: str
    size: tuple[float, float] | None
    at: float = field(default_factory=time.time)
    rows: list[dict] = field(default_factory=list)
    paper: dict = field(default_factory=dict)
    layout: dict = field(default_factory=dict)
    sheet_total: int | None = None
    data: bytes = b""
    pages: int = 0
    page: tuple[float, float] | None = None
    copies: int = 1
    change_paper: bool = False

    def count(self) -> int:
        return sum(r["qty"] for r in self.rows)


@dataclass
class Menu:
    """最近一次列给人选的选项，见 Desk._ask。"""

    options: list
    free: object
    back: object
    at: float = field(default_factory=time.time)


class Desk:
    """对话。send_text(bot_id, 文字) 和 send_image(bot_id, PNG) 由外面给，测试里是假的。"""

    def __init__(self, store: Store, printer: Printer, send_text, send_image):
        self._store, self._printer = store, printer
        self._say, self._show = send_text, send_image
        self._lock = threading.RLock()
        self._waiting: dict[str, list[Waiting]] = {}
        self._next: dict[str, int] = {}
        self._menu: dict[str, Menu] = {}
        self.invite = None

    def report_interrupted(self) -> None:
        for job in self._store.interrupted():
            self._say(job["bot_id"], f"机器人刚才重启了，「{job['title']}」打没打完不清楚。"
                                     "请去打印机看一眼，我不会自动重打。")

    def on_text(self, bot: str, text: str, sent_at: float | None = None) -> None:
        """sent_at 是这句话发出来的时间。比内容还早发的「打印」不算数：那时人还没看到要打什么。"""
        text = text.strip()
        sent_at = sent_at or time.time()
        if m := _PRINT.match(text):
            self._on_print(bot, m[1], int(m[2]) if m[2] else None, False, sent_at)
        elif m := _CHANGED.match(text):
            self._on_print(bot, m[1], None, True, sent_at)
        elif text == "全部打印":
            self._on_print_all(bot, sent_at)
        elif m := _CANCEL.match(text):
            self._on_cancel(bot, m[1])
        elif m := _A4.match(text):
            self._on_a4(bot, m[1], sent_at)
        elif m := _PAPER.match(text):
            size = _SIZE.match(m[1])
            self._guard(bot, self._on_paper, size and (float(size[1]), float(size[2])))
        elif _INVITE.match(text):
            self._ask_invite(bot)
        elif text in ("预览", "预览图", "看预览", "看预览图"):
            self._guard(bot, self._on_preview)
        elif _TEXT_ONLY.match(text) or _BARCODE.match(text):
            self._guard(bot, self._on_text_only, bool(_TEXT_ONLY.match(text)))
        elif m := _DROP.match(text):
            self._on_edit(bot, int(m[1]), None)
        elif m := _EDIT.match(text):
            self._on_edit(bot, int(m[1]), m[2])
        else:
            self._guard(bot, lambda _: self._choose(bot, text, sent_at) or self._new_text(bot, text))

    def on_coming(self, bot: str, name: str | None) -> None:
        """图片或文件刚到，还没下载就先回一句：下载、识别、转成图片要几秒到几十秒。name 是文件名，截图是 None。"""
        self._say(bot, "收到截图，正在识别，大约要十几秒。" if name is None
                  else f"收到「{name}」，正在处理，好了发给你确认。")

    def on_image(self, bot: str, data: bytes) -> None:
        self._guard(bot, self._new_image, data)

    def on_file(self, bot: str, name: str, data: bytes) -> None:
        if data[:5] == b"%PDF-":
            self._guard(bot, self._new_pdf, name, data)
        elif os.path.splitext(name)[1].lower() in (".png", ".jpg", ".jpeg", ".webp", ".bmp"):
            self.on_image(bot, data)
        else:
            self._say(bot, f"「{name}」不是 PDF，也不是图片，打不了。\n{HELP}")

    def on_other(self, bot: str) -> None:
        self._say(bot, HELP)

    def _guard(self, bot, fn, *args) -> None:
        try:
            fn(bot, *args)
        except Offline:
            self._say(bot, "打印服务连不上，什么都没打。过一会儿再发一次，还不行就找管打印机的同事。")
        except Refused as exc:
            self._say(bot, f"打不了：{exc}")

    def _live(self, bot: str) -> list[Waiting]:
        """还在等确认的。调用方拿着 self._lock。"""
        keep = [w for w in self._waiting.get(bot, []) if time.time() - w.at < EXPIRE_SECONDS]
        self._waiting[bot] = keep
        return keep

    def _add(self, bot: str, w: Waiting) -> None:
        with self._lock:
            w.at = time.time()
            self._live(bot).append(w)

    def _number(self, bot: str) -> int:
        with self._lock:
            self._next[bot] = self._next.get(bot, 0) + 1
            return self._next[bot]

    def _new_text(self, bot: str, text: str) -> None:
        res = self._printer.text(text)
        if not res["rows"]:
            self._say(bot, f"没认出 SKU。\n{HELP}")
            return
        self._add_rows(bot, "文字清单", res["rows"], unparsed=res.get("unparsed") or [])

    def _new_image(self, bot: str, data: bytes) -> None:
        res = self._printer.ocr(data)
        self._add_rows(bot, "截图", res["rows"], sheet_total=res.get("sheet_total"), data=data)

    def _add_rows(self, bot, title, rows, unparsed=(), sheet_total=None, data=b"") -> None:
        s = self._printer.settings()
        if not s["label"]:
            raise Refused("找不到标签机，USB 线插好了吗")
        kept = [dict(r, origin=r["sku"] if data else "") for r in rows if r.get("selected", True)]
        w = Waiting(self._number(bot), "rows", title, s["label"], (s["paper"]["width_mm"], s["paper"]["height_mm"]),
                    rows=kept, paper=s["paper"], layout=dict(s["layout"], text_only=False), sheet_total=sheet_total, data=data)
        self._add(bot, w)
        extra = [f"没认出这一行：{u}" for u in unparsed]
        extra += [f"没算进来（以前判过不是 SKU）：{r['sku']}" for r in rows if not r.get("selected", True)]
        self._ask_rows(bot, w, extra)

    def _describe(self, w: Waiting, extra=()) -> str:
        if not w.rows:
            return "\n".join([f"[{w.no}] {w.title}里没有可打的 SKU。", *extra])
        lines = [f"[{w.no}] {w.title}：{len(w.rows)} 行，共 {w.count()} 张"]
        for r in w.rows:
            notes = []
            if r.get("low_confidence"):
                notes.append("看不太清")
            if not r.get("qty_detected", True):
                notes.append("没读到数量，按 1 张算")
            if r.get("suggestion"):
                notes.append(f"也可能是 {r['suggestion']}")
            if r.get("corrected_from"):
                notes.append(f"从 {r['corrected_from']} 改正")
            lines.append(f"· {r['sku']} ×{r['qty']}" + (f"  ⚠ {'；'.join(notes)}" if notes else ""))
        lines += extra
        if w.sheet_total is not None:
            lines.append(f"和表格里的合计一致（{w.sheet_total}）" if w.sheet_total == w.count()
                         else f"⚠ 表格里的合计是 {w.sheet_total}，这里加起来是 {w.count()}，请核对")
        lines.append(f"标签纸 {fmt(w.size)}，{_layout_name(w.layout)}")
        return "\n".join(lines)

    def _ask(self, bot: str, text: str, options=(), free=None, back=None) -> None:
        """发一段话，后面列出编号的选项；人回一个数字就做那一项。只有最后一次列出的算数。

        options 是 [(文字, 函数)]。free 收下人回的一行字（问份数、尺寸时用）。back 是「0 不改了」。"""
        lines = [text, *(f"{i} {label}" for i, (label, _) in enumerate(options, 1))]
        if back:
            lines.append("0 不改了")
        self._say(bot, "\n".join(lines))
        with self._lock:
            self._menu[bot] = Menu([fn for _, fn in options], free, back)

    def _choose(self, bot: str, text: str, sent_at: float) -> bool:
        """这句话是不是在回答上一次的选项。False = 不是，按新发来的内容处理。"""
        with self._lock:
            menu = self._menu.get(bot)
        number = text.rstrip(".。、 ")
        digits = number.isdecimal()
        if menu is None or time.time() - menu.at > EXPIRE_SECONDS or not (digits or menu.free) or "\n" in text:
            return False
        if sent_at < menu.at:
            if digits:
                self._say(bot, "你这个数字是在我列出选项之前发的，不算数。看过之后再回一次。")
            return digits
        if digits and int(number) == 0 and menu.back:
            menu.back()
        elif menu.free:
            menu.free(number if digits else text)
        elif 1 <= int(number) <= len(menu.options):
            menu.options[int(number) - 1]()
        else:
            self._say(bot, f"没有第 {number} 项，请回 1 到 {len(menu.options)}。")
        return True

    def _latest(self, bot: str, kind: str = "") -> Waiting | None:
        with self._lock:
            return next((w for w in reversed(self._live(bot)) if not kind or w.kind == kind), None)

    def _change(self, bot: str, w: Waiting, **new) -> None:
        """改一件待确认的东西，再整个给人看一遍。"""
        with self._lock:
            if w not in self._live(bot):
                w = None
            else:
                for key, value in new.items():
                    setattr(w, key, value)
                w.at = time.time()
        if w is None:
            self._say(bot, "这一件已经不在等了，要打就重新发一次。")
        else:
            self._show_again(bot, w)

    def _show_again(self, bot: str, w: Waiting) -> None:
        if w.kind == "rows":
            self._ask_rows(bot, w)
        else:
            self._ask_pdf(bot, w)

    def _ask_rows(self, bot: str, w: Waiting, extra=()) -> None:
        text = self._describe(w, extra)
        if not w.rows:
            only = [("把截图打在一页 A4 纸上", lambda: self.on_text(bot, f"A4 {w.no}"))] if w.data else []
            self._ask(bot, text + ("\n\n回数字：" if only else ""), only)
            return
        a4 = [("打印，同时打印 A4 纸", lambda: self._print_with_a4(bot, w))] if w.data else []
        plain = bool(w.layout.get("text_only"))
        self._ask(bot, text + "\n\n回数字：", [
            ("打印", lambda: self.on_text(bot, f"打印 {w.no}")),
            ("看预览图", lambda: self._preview(bot, w)),
            ("换标签纸", lambda: self._ask_paper(bot, w)),
            ("打印条码" if plain else "只打文字", lambda: self._set_text_only(bot, w, not plain)),
            ("改 SKU 或张数（某一行认错了）", lambda: self._ask_which_row(bot, w, "改哪一行？回数字：", self._ask_new_row)),
            ("去掉一行，不打它", lambda: self._ask_which_row(bot, w, "去掉哪一行？回数字：", self._drop)), *a4])

    def _set_text_only(self, bot: str, w: Waiting, on: bool) -> None:
        self._change(bot, w, layout=dict(w.layout, text_only=on))

    def _ask_which_row(self, bot: str, w: Waiting, question: str, then) -> None:
        self._ask(bot, question, [(f"{r['sku']} ×{r['qty']}", lambda i=i: then(bot, w, i)) for i, r in enumerate(w.rows, 1)],
                  back=lambda: self._change(bot, w))

    def _ask_new_row(self, bot: str, w: Waiting, row: int, before: str = "") -> None:
        r = w.rows[row - 1]
        self._ask(bot, f"{before}第 {row} 行现在是 {r['sku']} ×{r['qty']}。\n只改张数，回数字，比如 5\n"
                       "SKU 不对，回正确的 SKU，比如 US-PRO-06，或者 US-PRO-06 X5",
                  free=lambda text: self._new_row(bot, w, row, text), back=lambda: self._change(bot, w))

    def _new_row(self, bot: str, w: Waiting, row: int, text: str) -> None:
        if not text.isdecimal():
            self._replace(bot, w, row, text)
        elif int(text) > MAX_QTY:
            self._ask_new_row(bot, w, row, f"一行最多 {MAX_QTY} 张。")
        else:
            rows = list(w.rows)
            rows[row - 1] = dict(rows[row - 1], qty=int(text), qty_detected=True)
            self._change(bot, w, rows=rows)

    def _drop(self, bot: str, w: Waiting, row: int) -> None:
        self._change(bot, w, rows=w.rows[:row - 1] + w.rows[row:])
        if not w.rows and not w.data:
            with self._lock:
                self._waiting[bot] = [x for x in self._live(bot) if x is not w]

    def _on_paper(self, bot: str, size: tuple[float, float] | None) -> None:
        w = self._latest(bot)
        if w is None:
            self._say(bot, "先把要打的清单、截图或 PDF 发给我，看到内容后再选标签纸。")
        elif size:
            self._set_paper(bot, w, size)
        else:
            self._ask_paper(bot, w)

    def _on_preview(self, bot: str) -> None:
        w = self._latest(bot)
        if w is None:
            self._say(bot, "先把要打的清单、截图或 PDF 发给我，我再画预览图。")
        else:
            self._preview(bot, w)

    def _preview(self, bot: str, w: Waiting) -> None:
        """把要打的标签画成图发过去，再问一遍。图上的编号就是清单的行号、PDF 的页码。"""
        self._say(bot, "正在画预览图，好了马上发给你。")
        if w.kind == "rows":
            shown = w.rows[:PREVIEW_ROWS]
            pictures = [self._printer.label(r["sku"], w.paper, w.layout) for r in shown]
            note = f"图里只有前 {PREVIEW_ROWS} 行。" if len(w.rows) > PREVIEW_ROWS else ""
        else:
            pictures, note = _pictures(self._printer.pages(w.title, w.data, w.size)), ""
        try:
            for sheet in contact_sheets(pictures):
                self._show(bot, sheet)
        except wechat.WeChatError as exc:
            print(f"[bot] preview not sent: {exc}")
            self._say(bot, "预览图发不出来。东西还在等你确认，过一会儿再回复「预览」试试。")
            return
        if note:
            self._say(bot, note)
        self._change(bot, w)

    def _ask_invite(self, bot: str) -> None:
        self._ask(bot, "给同事开一个机器人。同事叫什么？回名字：", free=lambda name: self._invite(bot, name.strip()[:30]),
                  back=lambda: self._say(bot, "好，不开了。"))

    def _invite(self, bot: str, name: str) -> None:
        """把绑定二维码发进聊天，绑定走到哪一步都告诉这个人。和绑定页是同一套过程（Binder）。"""
        def tell(status: str, content: str) -> None:
            again = [("再要一张二维码", lambda: self._invite(bot, name))]
            if status == "scan":
                try:
                    self._show(bot, _qr_png(content))
                except wechat.WeChatError as exc:
                    print(f"[bot] code not sent: {exc}")
                    self._ask(bot, "二维码发不出来。回数字：", again)
                    return
                self._say(bot, f"这是给「{name}」的二维码，让本人用微信扫，再在手机上点确认。一张码只能绑一个人，几分钟后过期。")
            elif status == "code":
                self._ask(bot, f"「{name}」的手机上显示了一串数字，把数字发给我：", free=session["answer"])
            elif status == "confirm":
                self._say(bot, f"已经扫了，等「{name}」在手机上点确认。")
            elif status == "done":
                self._say(bot, f"「{name}」绑定好了。让本人在新聊天里发一句话试试。")
            elif status == "already":
                self._say(bot, "扫码的这个微信已经绑定过，直接用就行。")
            elif status == "timeout":
                self._ask(bot, f"给「{name}」的二维码过期了。回数字：", again)
            elif status == "failed":
                self._ask(bot, "连不上微信，二维码没办成。回数字：", again)

        session = {}
        self._say(bot, "正在取二维码，马上发给你。")
        sid = uuid.uuid4().hex
        session["answer"] = lambda code: self.invite.give_code(sid, code)
        self.invite.begin(name, sid, tell, rounds=1)

    def _on_text_only(self, bot: str, on: bool) -> None:
        w = self._latest(bot, "rows")
        if w is None:
            self._say(bot, "先把 SKU 清单或截图发给我，看到内容后再选。PDF 照原样打，没有这一项。")
        else:
            self._set_text_only(bot, w, on)

    def _ask_paper(self, bot: str, w: Waiting) -> None:
        page = label_size(*w.page) if w.page else None
        inside = tuple((self._printer.tasks().get("expect") or {}).get("size") or ())
        options = []
        for size in SIZES:
            notes = [n for n, yes in (("现在选的", size == w.size), ("和 PDF 页面一样大", size == page),
                                          ("机器里现在应该是这种", size == inside)) if yes]
            options.append((f"{size[0]:g}×{size[1]:g}" + (f"（{'，'.join(notes)}）" if notes else ""),
                            lambda size=size: self._set_paper(bot, w, size)))
        options.append(("别的尺寸", lambda: self._ask_size(bot, w)))
        self._ask(bot, f"[{w.no}] 用哪种标签纸？回数字：", options, back=lambda: self._change(bot, w))

    def _ask_size(self, bot: str, w: Waiting, before: str = "") -> None:
        def got(text):
            m = _SIZE.match(text)
            if m:
                self._set_paper(bot, w, (float(m[1]), float(m[2])))
            else:
                self._ask_size(bot, w, "没看懂。")

        self._ask(bot, f"{before}标签多大？回宽×高，单位 mm，比如 80×40", free=got, back=lambda: self._change(bot, w))

    def _set_paper(self, bot: str, w: Waiting, asked: tuple[float, float]) -> None:
        size = label_size(*asked)
        if size is None or min(size) < MIN_MM or max(size) > MAX_MM:
            self._ask_size(bot, w, f"标签机打不了 {fmt(asked)}：短边 {MIN_MM:g} 到 {HEAD_MM:g} mm，长边不超过 {MAX_MM:g} mm。\n")
            return
        if w.kind == "rows":
            self._change(bot, w, size=size, paper=_paper(size), change_paper=False)
            return
        self._redraw(bot, w, size)

    def _show_pages(self, bot: str, name: str, info: dict) -> bool:
        """把每页的图发出去。False = 没发成，已经告诉人了。"""
        try:
            for sheet in contact_sheets(_pictures(info)):
                self._show(bot, sheet)
        except wechat.WeChatError as exc:
            print(f"[bot] preview not sent: {exc}")
            self._say(bot, f"「{name}」的预览图发不出来，没法给你确认，这次不算。请再发一次。")
            return False
        return True

    def _ask_pdf(self, bot: str, w: Waiting) -> None:
        lines = [f"[{w.no}] {w.title}：{w.pages} 页，每页 {w.copies} 份",
                 f"打在标签纸 {fmt(w.size)} 上，上面的图就是印出来的样子" if w.size else "打在 A4 打印机上，见上面的图",
                 f"PDF 页面原来是 {fmt(w.page)}"]
        if w.pages > PREVIEW_PAGES:
            lines.append(f"⚠ 图里只有前 {PREVIEW_PAGES} 页，后面 {w.pages - PREVIEW_PAGES} 页没有给你看")
        lines += ["", "回数字："]
        a4 = [("改用 A4 打印机", lambda: self._redraw(bot, w, None))] if w.size else []
        self._ask(bot, "\n".join(lines), [
            ("打印", lambda: self.on_text(bot, f"打印 {w.no}")),
            ("换标签纸" if w.size else "改打在标签纸上", lambda: self._ask_paper(bot, w)),
            ("改份数", lambda: self._ask_copies(bot, w)), *a4])

    def _ask_copies(self, bot: str, w: Waiting, before: str = "") -> None:
        def got(text):
            if text.isdecimal() and 1 <= int(text) <= MAX_COPIES:
                self._change(bot, w, copies=int(text))
            else:
                self._ask_copies(bot, w, "没看懂。" if not text.isdecimal() else "太多了。")

        self._ask(bot, f"{before}每页打几份？回数字，1 到 {MAX_COPIES}", free=got, back=lambda: self._change(bot, w))

    def _new_pdf(self, bot: str, name: str, data: bytes) -> None:
        """PDF 不管页面多大都先按 PDF_SIZE 排，等比缩放，人看着图再换。没有标签机才直接排到 A4 打印机。"""
        s = self._printer.settings()
        size, printer = (PDF_SIZE, s["label"]) if s["label"] else (None, s["office"])
        if not printer:
            raise Refused("找不到打印机，标签机的 USB 线插好了吗")
        info = self._printer.pages(name, data, size)
        if not self._show_pages(bot, name, info):
            return
        w = Waiting(self._number(bot), "pdf", name, printer, size, data=data, pages=info["pages"],
                    page=(info["width_mm"], info["height_mm"]))
        self._add(bot, w)
        self._ask_pdf(bot, w)

    def _redraw(self, bot: str, w: Waiting, size: tuple[float, float] | None) -> None:
        """一份 PDF 换标签纸，或者改到 A4 打印机（size = None）：重出样张，发成了才换。"""
        s = self._printer.settings()
        printer = s["label"] if size else s["office"]
        if not printer:
            raise Refused("找不到标签机，USB 线插好了吗" if size else "找不到 A4 打印机")
        self._say(bot, f"正在按 {fmt(size) if size else 'A4'} 重出样张，好了发给你确认。")
        if self._show_pages(bot, w.title, self._printer.pages(w.title, w.data, size)):
            self._change(bot, w, size=size, printer=printer, change_paper=False)

    def _on_edit(self, bot: str, row: int, new: str | None) -> None:
        w = self._latest(bot, "rows")
        if w is None:
            self._say(bot, "现在没有等着确认的清单。")
            return
        if not 1 <= row <= len(w.rows):
            self._say(bot, f"[{w.no}] 只有 {len(w.rows)} 行，没有第 {row} 行。")
            return
        if new is None:
            self._drop(bot, w, row)
        else:
            self._guard(bot, self._replace, w, row, new)

    def _replace(self, bot: str, w: Waiting, row: int, new: str) -> None:
        got = self._printer.text(new)["rows"]
        if len(got) != 1:
            self._ask_new_row(bot, w, row, "没看懂要改成什么。")
            return
        old = w.rows[row - 1]
        fixed = dict(got[0], qty=got[0]["qty"] if got[0]["qty_detected"] else old["qty"], qty_detected=True)
        wrong, fixed["origin"] = old.get("origin", ""), fixed["sku"] if old.get("origin") else ""
        self._change(bot, w, rows=w.rows[:row - 1] + [fixed] + w.rows[row:])
        if wrong and wrong != fixed["sku"]:
            try:
                self._printer.learn_fix(wrong, fixed["sku"])
            except (Offline, Refused) as exc:
                print(f"[bot] fix not learned: {type(exc).__name__}")

    def _pick(self, bot: str, no: str | None, verb: str, sent_at: float | None = None,
              ready=lambda w: True, copies: int | None = None) -> Waiting | None:
        """找出人说的是哪一件，拿走它；说不清就问，回 None。拿走之后第二句「打印」就找不到它了。"""
        with self._lock:
            live = [w for w in self._live(bot) if ready(w)]
            chosen = [w for w in live if no is None or w.no == int(no)]
            early = len(chosen) == 1 and sent_at is not None and sent_at < chosen[0].at
            if len(chosen) == 1 and not early:
                self._waiting[bot].remove(chosen[0])
                return chosen[0]
        if early:
            self._say(bot, f"你这句「{verb}」是在我发出 [{chosen[0].no}] 的内容之前发的，没有打。看过之后再回复一次「{verb}」。")
        elif not live:
            self._say(bot, "现在没有等着确认的东西。超过 30 分钟的要重新发一次。")
        else:
            again = f" {copies}份" if copies else ""
            options = [(f"{w.title}，" + (f"{w.count()} 张" if w.kind == "rows" else f"{w.pages} 页") + f" [{w.no}]",
                        lambda no=w.no: self.on_text(bot, f"{verb} {no}{again}")) for w in live]
            if verb == "打印" and not again and len(live) > 1:
                options.append(("全部打印", lambda: self.on_text(bot, "全部打印")))
            self._ask(bot, (f"没有 [{no}]。" if no else "有好几件在等，") + f"「{verb}」哪一件？回数字：", options)
        return None

    def _on_print(self, bot: str, no, copies: int | None, paper_changed: bool, sent_at: float) -> None:
        w = self._pick(bot, no, "已换" if paper_changed else "打印", sent_at,
                       (lambda w: w.change_paper) if paper_changed else (lambda w: True), copies)
        if w is not None:
            self._start(bot, w, copies, paper_changed)

    def _on_print_all(self, bot: str, sent_at: float) -> None:
        with self._lock:
            live = self._live(bot)
            early = any(sent_at < w.at for w in live)
            if not early:
                self._waiting[bot] = []
        if early:
            self._say(bot, "你这句「全部打印」之后我又发了新的内容，所以都没有打。看过之后再回复一次。")
            return
        if not live:
            self._say(bot, "现在没有等着确认的东西。")
        for w in live:
            self._start(bot, w, None, False)

    def _on_cancel(self, bot: str, no) -> None:
        w = self._pick(bot, no, "取消")
        if w is not None:
            self._say(bot, f"[{w.no}] {w.title} 不打了。")

    def _on_a4(self, bot: str, no, sent_at: float) -> None:
        def shot(w):
            return w.kind == "rows" and bool(w.data)

        with self._lock:
            none = not any(shot(w) for w in self._live(bot))
        w = self._latest(bot, "pdf")
        if none and w:
            self._guard(bot, self._redraw, w, None)
            return
        if none:
            self._say(bot, "现在没有等着的截图。「A4」是把截图整张打在一页 A4 上，先发截图。")
            return
        w = self._pick(bot, no, "A4", sent_at, shot)
        if w is not None:
            self._print_a4(bot, w)

    def _print_a4(self, bot: str, w: Waiting) -> bool:
        return self._launch(bot, f"{w.title} [{w.no}] A4", lambda: self._printer.print_sheet(w.data),
                            lambda res: self._say(bot, f"[{w.no}] 截图已交给 A4 打印机。"), w, a4=True)

    def _print_with_a4(self, bot: str, w: Waiting) -> None:
        """标签和 A4 各打各的：标签要先换纸时，A4 已经打了，不会再打第二遍。"""
        w = self._pick(bot, str(w.no), "打印")
        if w is not None and self._print_a4(bot, w):
            self._start(bot, w, None, False)

    def _start(self, bot: str, w: Waiting, copies: int | None, paper_changed: bool) -> None:
        if w.kind == "rows" and not w.rows:
            if w.data:
                self._add(bot, w)
            self._say(bot, f"[{w.no}] 里没有可打的行。")
            return
        if copies is not None and w.kind == "pdf":
            if not 1 <= copies <= MAX_COPIES:
                self._add(bot, w)
                self._say(bot, f"一次能打 1 到 {MAX_COPIES} 份，没有打。")
                return
            w.copies = copies
        elif copies is not None and copies != 1:
            self._add(bot, w)
            self._say(bot, "没有打：清单不能按份打，张数在每一行里。")
            self._show_again(bot, w)
            return
        n = w.copies
        confirmed = w.size if paper_changed else None

        def go():
            if w.kind == "pdf":
                return self._printer.print_pdf(w.printer, w.title, w.data, n, w.size, confirmed)
            rows = [{"sku": r["sku"], "qty": r["qty"], "description": r.get("description", "")} for r in w.rows]
            return self._printer.print_rows(w.printer, rows, w.paper, w.layout, confirmed)

        def done(res):
            what = f"{res['printed']} 张标签已发给标签机" if w.size else f"{w.pages} 页 × {n} 份已交给 A4 打印机"
            self._say(bot, f"[{w.no}] {w.title}：{what}。")

        self._launch(bot, f"{w.title} [{w.no}]", go, done, w, a4=not w.size)

    def _launch(self, bot: str, title: str, go, done, w: Waiting, a4: bool = False) -> bool:
        """先看打印服务在不在，再另开线程去打。w 是没打成时要放回去等着的那件。False = 没交出去。"""
        try:
            queue = self._printer.tasks()
        except (Offline, Refused):
            self._add(bot, w)
            self._say(bot, "打印服务连不上，这一单没有交出去。过一会儿再回复一次。")
            return False
        ahead = len(queue.get("tasks") or [])
        if a4:
            self._say(bot, "收到，正在交给 A4 打印机。")
        elif queue.get("paused"):
            self._say(bot, "标签机的队列暂停着，要有人在打印网页上点「继续」才会往下打。这一单先排着。")
        elif ahead:
            self._say(bot, f"收到，前面还有 {ahead} 单，轮到了就打。")
        else:
            self._say(bot, "收到，正在交给打印机。")
        job = self._store.job_start(bot, title)
        threading.Thread(target=self._work, args=(bot, title, job, go, done, w), daemon=True, name="print").start()
        return True

    def _work(self, bot, title, job, go, done, w) -> None:
        try:
            res = go()
        except Unknown:
            self._store.job_end(job, "unknown")
            self._say(bot, f"「{title}」发出去之后断线了，打没打完不清楚。请去打印机看一眼，我不会自动重打。")
            return
        except Exception as exc:
            self._store.job_end(job, "unknown")
            print(f"[bot] print failed: {type(exc).__name__}: {exc}")
            self._say(bot, f"「{title}」出错了，打没打完不清楚。请去打印机看一眼，我不会自动重打。")
            return
        if res.get("mismatch"):
            self._store.job_end(job, "refused")
            w.change_paper = True
            self._add(bot, w)
            last = res["mismatch"].get("expected")
            self._ask(bot, f"[{w.no}] 要用 {fmt(w.size)} 的标签纸，"
                      + (f"机器里现在应该是 {fmt(last)}。" if last else "机器里现在装的是哪种纸不确定。")
                      + "\n先看一眼机器里装的纸。回数字：",
                      [("纸已经装对了，打印", lambda: self.on_text(bot, f"已换 {w.no}")),
                       ("改用别的标签纸", lambda: self._ask_paper(bot, w))])
        elif res.get("ok"):
            self._store.job_end(job, "done")
            done(res)
        else:
            self._store.job_end(job, "failed")
            sent = f"已经发出 {res['printed']} 张。" if res.get("printed") else ""
            self._say(bot, f"「{title}」没打成：{res.get('error') or '原因不明'}。{sent}")


class Bots:
    """每个绑定的微信一条收消息的线程，另有一条按顺序处理的线程，识别一张图时也能马上回应下一条消息。"""

    def __init__(self, store: Store, printer: Printer, client=wechat.Client):
        self._store, self._client = store, client
        self._running: set[str] = set()
        self._lock = threading.Lock()
        self.desk = Desk(store, printer, self._send_text, self._send_image)

    def _to(self, bot: str):
        a = self._store.account(bot)
        if a is None:
            raise wechat.WeChatError("已解绑")
        return self._client(a["token"], a["baseurl"]), a["user_id"], a["context"]

    def _send_text(self, bot: str, text: str) -> None:
        """发不出去只记日志：打印的结果不能因为一句话没送到而改变。"""
        chunks, cur = [], ""
        for line in text.split("\n"):
            if cur and len(cur) + len(line) > TEXT_CHUNK:
                chunks.append(cur)
                cur = ""
            cur += ("\n" if cur else "") + line
        try:
            client, user, context = self._to(bot)
            for chunk in [*chunks, cur]:
                client.send_text(user, context, chunk)
        except wechat.WeChatError as exc:
            print(f"[bot] text not sent: {exc}")

    def _send_image(self, bot: str, data: bytes) -> None:
        client, user, context = self._to(bot)
        client.send_image(user, context, data)

    def start(self, bot: str) -> None:
        with self._lock:
            if bot in self._running:
                return
            self._running.add(bot)
        threading.Thread(target=self._loop, args=(bot,), daemon=True, name=f"wechat-{bot[:6]}").start()

    def start_all(self) -> None:
        self.desk.report_interrupted()
        for a in self._store.accounts():
            self.start(a["bot_id"])

    def _loop(self, bot: str) -> None:
        pause = 2
        work = ThreadPoolExecutor(1, thread_name_prefix=f"handle-{bot[:6]}")
        while (a := self._store.account(bot)) is not None:
            try:
                msgs, cursor = self._client(a["token"], a["baseurl"]).updates(a["cursor"])
                if a["expired"]:
                    self._store.set_expired(bot, False)
                for m in msgs:
                    if self._accept(a, m):
                        work.submit(self._handle, a, m)
                self._store.save_cursor(bot, cursor)
                pause = 2
            except wechat.Expired:
                print(f"[bot] {a['name']}: binding expired")
                self._store.set_expired(bot, True)
                self._sleep(bot, RETRY_EXPIRED_SECONDS)
            except wechat.WeChatError as exc:
                if "Timeout" not in str(exc):
                    print(f"[bot] {a['name']}: {exc}")
                self._sleep(bot, pause)
                pause = min(pause * 2, 60)
            except Exception as exc:
                print(f"[bot] {a['name']}: {type(exc).__name__}: {exc}")
                self._sleep(bot, 10)
        work.shutdown(wait=False)
        with self._lock:
            self._running.discard(bot)

    def _sleep(self, bot: str, seconds: float) -> None:
        """等的时候留意解绑和重新绑定。"""
        token = (self._store.account(bot) or {}).get("token")
        end = time.time() + seconds
        while time.time() < end and (self._store.account(bot) or {}).get("token") == token:
            time.sleep(min(2, seconds))

    def receive(self, account: dict, msg: dict) -> None:
        if self._accept(account, msg):
            self._handle(account, msg)

    def _accept(self, account: dict, msg: dict) -> bool:
        """该不该理这条消息；图片和文件在这里就先回一句。"""
        bot = account["bot_id"]
        mid = msg.get("message_id")
        if msg.get("message_type") != 1 or (mid is not None and not self._store.first_time(str(mid))):
            return False
        if msg.get("from_user_id") != account["user_id"]:
            print(f"[bot] {account['name']}: message from somebody else, ignored")
            return False
        self._store.save_context(bot, msg.get("context_token") or "")
        for item in msg.get("item_list") or []:
            if item.get("type") == wechat.IMAGE:
                self.desk.on_coming(bot, None)
            elif item.get("type") == wechat.FILE:
                self.desk.on_coming(bot, _file_name(item))
        return True

    def _handle(self, account: dict, msg: dict) -> None:
        bot = account["bot_id"]
        for item in msg.get("item_list") or []:
            kind = item.get("type")
            print(f"[bot] {account['name']}: message type {kind}")
            try:
                if kind == wechat.TEXT:
                    sent = msg.get("create_time_ms")
                    self.desk.on_text(bot, item["text_item"].get("text") or "", sent / 1000 if sent else None)
                elif kind in (wechat.IMAGE, wechat.FILE):
                    part = item["image_item"] if kind == wechat.IMAGE else item["file_item"]
                    client, _, _ = self._to(bot)
                    data = client.download(part)
                    if len(data) > MAX_BYTES:
                        self._send_text(bot, "文件超过 30 MB，打不了。")
                    elif kind == wechat.IMAGE:
                        self.desk.on_image(bot, data)
                    else:
                        self.desk.on_file(bot, _file_name(item), data)
                else:
                    self.desk.on_other(bot)
            except wechat.WeChatError as exc:
                print(f"[bot] {account['name']}: {exc}")
                self._send_text(bot, "这个文件没收下来，请再发一次。")
            except Exception as exc:
                print(f"[bot] {account['name']}: {type(exc).__name__}: {exc}")
                self._send_text(bot, "处理这条消息时出错了，请再发一次。")


def _file_name(item: dict) -> str:
    return os.path.basename((item.get("file_item") or {}).get("file_name") or "file")


class Binder:
    """绑定页背后的扫码过程，一次绑定一个 id，存在内存里。"""

    def __init__(self, store: Store, bots: Bots, api=wechat):
        self._store, self._bots, self._api = store, bots, api
        self._sessions: dict[str, dict] = {}
        bots.desk.invite = self

    def begin(self, name: str, sid: str = "", tell=None, rounds: int = 4) -> str:
        """开始一次绑定。tell(状态, 二维码内容) 在每次换状态时叫一次；rounds 是过期后一共出几张码。"""
        sid = sid or uuid.uuid4().hex
        s = {"status": "loading", "qr": "", "code": "", "name": name, "tell": tell or (lambda status, content: None)}
        self._sessions[sid] = s
        threading.Thread(target=self._run, args=(s, rounds), daemon=True, name="bind").start()
        return sid

    def _to(self, s: dict, status: str, content: str = "") -> None:
        if status != s["status"] or content:
            s["status"] = status
            s["tell"](status, content)

    def view(self, sid: str) -> dict | None:
        s = self._sessions.get(sid)
        return s and {"status": s["status"], "qr": s["qr"]}

    def give_code(self, sid: str, code: str) -> bool:
        s = self._sessions.get(sid)
        if s is None:
            return False
        s["code"], s["status"] = code, "checking"
        return True

    def _run(self, s: dict, rounds: int) -> None:
        try:
            for _ in range(rounds):
                login = self._api.start_login([a["token"] for a in self._store.accounts() if not a["expired"]])
                s["qr"], s["code"] = _qr_svg(login["content"]), ""
                self._to(s, "scan", login["content"])
                if self._wait(s, login["qrcode"]):
                    return
            self._to(s, "timeout")
        except wechat.WeChatError as exc:
            print(f"[bot] bind: {exc}")
            self._to(s, "failed")

    def _wait(self, s: dict, qrcode: str) -> bool:
        """等这张码有结果。True = 结束了，False = 过期，要换一张。"""
        host = wechat.LOGIN
        while True:
            r = self._api.poll_login(qrcode, host, s["code"])
            status = r.get("status") or "wait"
            if "need_verifycode" in status:
                s["code"] = ""
                self._to(s, "code")
                end = time.time() + CODE_SECONDS
                while not s["code"]:
                    if time.time() > end:
                        return False
                    time.sleep(0.3)
            elif status == "scaned":
                s["code"] = ""
                self._to(s, "confirm")
                time.sleep(1)
            elif status == "scaned_but_redirect" and r.get("redirect_host"):
                host = f"https://{r['redirect_host']}"
            elif status == "confirmed":
                if not (r.get("bot_token") and r.get("ilink_bot_id") and r.get("ilink_user_id")):
                    raise wechat.WeChatError("绑定回包不全")
                self._bots.start(self._store.bind(s["name"], r))
                self._to(s, "done")
                return True
            elif status == "binded_redirect":
                self._to(s, "already")
                return True
            elif status in ("expired", "verify_code_blocked"):
                return False
            else:
                time.sleep(1)


def _qr_svg(content: str) -> str:
    import qrcode
    from qrcode.image.svg import SvgPathImage

    return qrcode.make(content, image_factory=SvgPathImage, border=2).to_string(encoding="unicode")


def _qr_png(content: str) -> bytes:
    import qrcode

    buf = io.BytesIO()
    qrcode.make(content, box_size=12).save(buf, "PNG")
    return buf.getvalue()


def create_web(store: Store, binder: Binder) -> Flask:
    """绑定页。没有登录，和打印网页一样只给办公室内网用。改东西的接口只收 JSON，别的网站发不过来。"""
    web = Flask(__name__)

    @web.get("/")
    def index():
        return render_template("bot.html")

    @web.get("/api/accounts")
    def accounts():
        return jsonify([{"id": a["bot_id"], "name": a["name"], "expired": bool(a["expired"]), "bound_at": a["bound_at"]}
                        for a in store.accounts()])

    @web.post("/api/unbind")
    def unbind():
        body = request.get_json()
        return jsonify({"ok": store.unbind(str(body.get("id")))})

    @web.post("/api/bind")
    def bind():
        name = str(request.get_json().get("name") or "").strip()[:30]
        if not name:
            return jsonify({"ok": False, "error": "先写名字"}), 400
        return jsonify({"ok": True, "id": binder.begin(name)})

    @web.get("/api/bind/<sid>")
    def bind_state(sid):
        view = binder.view(sid)
        return (jsonify(view), 200) if view else (jsonify({"status": "gone"}), 404)

    @web.post("/api/bind/<sid>/code")
    def bind_code(sid):
        code = str(request.get_json().get("code") or "").strip()
        return jsonify({"ok": bool(code) and binder.give_code(sid, code)})

    return web


def main() -> None:
    store = Store(os.environ.get("BOT_DB") or os.path.join(BASE_DIR, "bot.db"))
    bots = Bots(store, Printer(os.environ.get("SKU_PRINT_URL") or "http://127.0.0.1:5000"))
    bots.start_all()
    web = create_web(store, Binder(store, bots))
    web.run(host=os.environ.get("BOT_HOST") or "0.0.0.0", port=int(os.environ.get("BOT_PORT") or 5001), threaded=True)


if __name__ == "__main__":
    main()
