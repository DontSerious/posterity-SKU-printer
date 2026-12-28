"""微信打印机器人：在微信里发截图、SKU 清单或 PDF，回复「打印」才出纸。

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
HEAD_MM = 104.0
SNAP_MM = 1.0
EXPIRE_SECONDS = 30 * 60
PREVIEW_PAGES = 20
PER_PICTURE = 4
MAX_BYTES = 30 * 1024 * 1024
MAX_COPIES = 50
TEXT_CHUNK = 1500
RETRY_EXPIRED_SECONDS = 3600
CODE_SECONDS = 180

HELP = ("发给我这三样之一：\n· 订单截图\n· SKU 清单，一行一个，比如 US-PRO-06 X2\n· PDF\n"
        "我会先把要打的内容发给你看，你回复「打印」才出纸。")

_PRINT = re.compile(r"^打印\s*#?(?:(\d+)(?!\d|\s*份))?\s*(?:(\d+)\s*份)?$")
_CANCEL = re.compile(r"^取消\s*#?(\d+)?$")
_A4 = re.compile(r"^A4\s*#?(\d+)?$", re.I)
_CHANGED = re.compile(r"^已换\s*#?(\d+)?$")
_DROP = re.compile(r"^删\s*(\d+)$")
_EDIT = re.compile(r"^改\s*(\d+)\s+(.+)$", re.S)


class Refused(Exception):
    """打印服务不肯办，文字可以原样给人看。"""


class Offline(Exception):
    """打印服务连不上，这一单没有交出去。"""


class Unknown(Exception):
    """打印请求发出去了，没等到回话。"""


def label_size(w: float, h: float) -> tuple[float, float] | None:
    """PDF 页面打在哪种标签纸上；None = 太大，归 A4 打印机。

    差 1 mm 以内归到菜单里的标签纸：打印服务比对尺寸精确到 0.1 mm，99.8 × 99.8 的 PDF 会被当成换了纸。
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


def contact_sheets(pages: list[bytes]) -> list[bytes]:
    """把每页的图拼成给人看的图，一张最多 PER_PICTURE 页，每页带框和页码。"""
    from PIL import Image, ImageDraw, ImageFont

    font = ImageFont.load_default(36)
    out = []
    for start in range(0, len(pages), PER_PICTURE):
        group = [Image.open(io.BytesIO(p)).convert("RGB") for p in pages[start:start + PER_PICTURE]]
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
    copies: int = 1
    change_paper: bool = False

    def count(self) -> int:
        return sum(r["qty"] for r in self.rows)


class Desk:
    """对话。send_text(bot_id, 文字) 和 send_image(bot_id, PNG) 由外面给，测试里是假的。"""

    def __init__(self, store: Store, printer: Printer, send_text, send_image):
        self._store, self._printer = store, printer
        self._say, self._show = send_text, send_image
        self._lock = threading.RLock()
        self._waiting: dict[str, list[Waiting]] = {}
        self._next: dict[str, int] = {}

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
        elif m := _DROP.match(text):
            self._on_edit(bot, int(m[1]), None)
        elif m := _EDIT.match(text):
            self._on_edit(bot, int(m[1]), m[2])
        else:
            self._guard(bot, self._new_text, text)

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
                    rows=kept, paper=s["paper"], layout=s["layout"], sheet_total=sheet_total, data=data)
        self._add(bot, w)
        extra = [f"没认出这一行：{u}" for u in unparsed]
        extra += [f"没算进来（以前判过不是 SKU）：{r['sku']}" for r in rows if not r.get("selected", True)]
        self._say(bot, self._describe(w, extra))

    def _describe(self, w: Waiting, extra=()) -> str:
        if not w.rows:
            tail = "回复「A4」可以把整张截图打在一页 A4 上。" if w.data else "没有可打的行了。"
            return "\n".join([f"[{w.no}] {w.title}里没有 SKU。", *extra, tail])
        lines = [f"[{w.no}] {w.title}：{len(w.rows)} 行，共 {w.count()} 张"]
        for i, r in enumerate(w.rows, 1):
            notes = []
            if r.get("low_confidence"):
                notes.append("看不太清")
            if not r.get("qty_detected", True):
                notes.append("没读到数量，按 1 张算")
            if r.get("suggestion"):
                notes.append(f"也可能是 {r['suggestion']}")
            if r.get("corrected_from"):
                notes.append(f"从 {r['corrected_from']} 改正")
            lines.append(f"{i}. {r['sku']} ×{r['qty']}" + (f"  ⚠ {'；'.join(notes)}" if notes else ""))
        lines += extra
        if w.sheet_total is not None:
            lines.append(f"和表格里的合计一致（{w.sheet_total}）" if w.sheet_total == w.count()
                         else f"⚠ 表格里的合计是 {w.sheet_total}，这里加起来是 {w.count()}，请核对")
        lines.append(f"标签纸 {fmt(w.size)}，{'只印文字' if w.layout.get('text_only') else '条码加文字'}")
        first = w.rows[0]
        lines += ["", "没错就回复「打印」，不打就回复「取消」。", "有错可以先改，比如：",
                  f"「改 1 {first['sku']} X{first['qty'] + 1}」= 第 1 行改成 {first['qty'] + 1} 张", "「删 1」= 第 1 行不打"]
        if w.data:
            lines.append("只想把这张截图打在一页 A4 上，回复「A4」。")
        return "\n".join(lines)

    def _new_pdf(self, bot: str, name: str, data: bytes) -> None:
        s = self._printer.settings()
        info = self._printer.pages(name, data)
        size = label_size(info["width_mm"], info["height_mm"])
        printer = s["label"] if size else s["office"]
        if not printer:
            raise Refused("找不到标签机，USB 线插好了吗" if size else "找不到 A4 打印机")
        if size:
            info = self._printer.pages(name, data, size)
        pictures = [base64.b64decode(p.split(",", 1)[1]) for p in info["previews"]]
        try:
            for sheet in contact_sheets(pictures):
                self._show(bot, sheet)
        except wechat.WeChatError as exc:
            print(f"[bot] preview not sent: {exc}")
            self._say(bot, f"「{name}」的预览图发不出来，没法给你确认，所以没有排进来。请再发一次。")
            return
        w = Waiting(self._number(bot), "pdf", name, printer, size, data=data, pages=info["pages"])
        self._add(bot, w)
        lines = [f"[{w.no}] {name}：{w.pages} 页，每页 1 份",
                 f"打在标签纸 {fmt(size)} 上，上面的图就是印出来的样子" if size else "打在 A4 打印机上，见上面的图"]
        if w.pages > len(pictures):
            lines.append(f"⚠ 图里只有前 {len(pictures)} 页，后面 {w.pages - len(pictures)} 页没有给你看")
        lines.append("回复「打印」出纸，要 3 份就回「打印 3份」，「取消」不打")
        self._say(bot, "\n".join(lines))

    def _on_edit(self, bot: str, row: int, new: str | None) -> None:
        with self._lock:
            w = next((w for w in reversed(self._live(bot)) if w.kind == "rows"), None)
        if w is None:
            self._say(bot, "现在没有等着确认的清单。")
            return
        if not 1 <= row <= len(w.rows):
            self._say(bot, f"[{w.no}] 只有 {len(w.rows)} 行，没有第 {row} 行。")
            return
        if new is None:
            with self._lock:
                w.rows.pop(row - 1)
                w.at = time.time()
                if not w.rows and not w.data:
                    self._waiting[bot].remove(w)
            self._say(bot, self._describe(w))
            return
        self._guard(bot, self._replace, w, row, new)

    def _replace(self, bot: str, w: Waiting, row: int, new: str) -> None:
        got = self._printer.text(new)["rows"]
        if len(got) != 1:
            self._say(bot, f"没看懂第 {row} 行要改成什么。比如「改 {row} US-PRO-06 X2」= 第 {row} 行改成 US-PRO-06，2 张。")
            return
        old = w.rows[row - 1]
        fixed = dict(got[0], qty=got[0]["qty"] if got[0]["qty_detected"] else old["qty"], qty_detected=True,
                     origin=old.get("origin", ""))
        with self._lock:
            w.rows[row - 1] = fixed
            w.at = time.time()
        self._say(bot, self._describe(w))
        if fixed["origin"] and fixed["origin"] != fixed["sku"]:
            try:
                self._printer.learn_fix(fixed["origin"], fixed["sku"])
            except (Offline, Refused) as exc:
                print(f"[bot] fix not learned: {type(exc).__name__}")
            fixed["origin"] = fixed["sku"]

    def _pick(self, bot: str, no: str | None, verb: str, sent_at: float | None = None,
              ready=lambda w: True) -> Waiting | None:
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
        elif no is not None:
            self._say(bot, f"没有 [{no}]。现在等着的是：\n" + "\n".join(f"[{w.no}] {w.title}" for w in live))
        else:
            self._say(bot, "有好几件在等，要哪一件？\n" + "\n".join(f"[{w.no}] {w.title}" for w in live)
                      + f"\n回复时带上编号，比如「{verb} {live[0].no}」" + ("，或者「全部打印」。" if verb == "打印" else "。"))
        return None

    def _on_print(self, bot: str, no, copies: int | None, paper_changed: bool, sent_at: float) -> None:
        w = self._pick(bot, no, "已换" if paper_changed else "打印", sent_at,
                       (lambda w: w.change_paper) if paper_changed else (lambda w: True))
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
        if none:
            self._say(bot, "现在没有等着的截图。「A4」是把截图整张打在一页 A4 上，先发截图。")
            return
        w = self._pick(bot, no, "A4", sent_at, shot)
        if w is not None:
            self._launch(bot, f"{w.title} [{w.no}] 整张", lambda: self._printer.print_sheet(w.data),
                         lambda res: self._say(bot, f"[{w.no}] 截图整张已交给 A4 打印机，标签没有打。"), w)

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
            self._say(bot, "清单不能按份打，张数在每一行里。比如「改 1 US-PRO-06 X2」= 第 1 行改成 US-PRO-06，2 张。")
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

        self._launch(bot, f"{w.title} [{w.no}]", go, done, w)

    def _launch(self, bot: str, title: str, go, done, w: Waiting | None) -> None:
        """先看打印服务在不在，再另开线程去打。w 是没打成时要放回去等着的那件。"""
        try:
            queue = self._printer.tasks()
        except (Offline, Refused):
            if w:
                self._add(bot, w)
            self._say(bot, "打印服务连不上，这一单没有交出去。过一会儿再回复一次。")
            return
        ahead = len(queue.get("tasks") or [])
        if queue.get("paused"):
            self._say(bot, "标签机的队列暂停着，要有人在打印网页上点「继续」才会往下打。这一单先排着。")
        elif ahead:
            self._say(bot, f"收到，前面还有 {ahead} 单，轮到了就打。")
        else:
            self._say(bot, "收到，正在交给打印机。")
        job = self._store.job_start(bot, title)
        threading.Thread(target=self._work, args=(bot, title, job, go, done, w), daemon=True, name="print").start()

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
        if res.get("mismatch") and w is not None:
            self._store.job_end(job, "refused")
            w.change_paper = True
            self._add(bot, w)
            last = res["mismatch"].get("expected")
            self._say(bot, f"[{w.no}] 要用 {fmt(w.size)} 的标签纸，"
                      + (f"机器里现在应该是 {fmt(last)}。" if last else "机器里现在装的是哪种纸不确定。")
                      + "\n看过机器、确认装的是对的纸之后，回复「已换」就打；「取消」不打。")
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

    def begin(self, name: str) -> str:
        sid = uuid.uuid4().hex
        s = {"status": "loading", "qr": "", "code": "", "name": name}
        self._sessions[sid] = s
        threading.Thread(target=self._run, args=(s,), daemon=True, name="bind").start()
        return sid

    def view(self, sid: str) -> dict | None:
        s = self._sessions.get(sid)
        return s and {"status": s["status"], "qr": s["qr"]}

    def give_code(self, sid: str, code: str) -> bool:
        s = self._sessions.get(sid)
        if s is None:
            return False
        s["code"], s["status"] = code, "checking"
        return True

    def _run(self, s: dict) -> None:
        try:
            for _ in range(4):
                login = self._api.start_login([a["token"] for a in self._store.accounts() if not a["expired"]])
                s["qr"], s["status"], s["code"] = _qr_svg(login["content"]), "scan", ""
                if self._wait(s, login["qrcode"]):
                    return
            s["status"] = "timeout"
        except wechat.WeChatError as exc:
            print(f"[bot] bind: {exc}")
            s["status"] = "failed"

    def _wait(self, s: dict, qrcode: str) -> bool:
        """等这张码有结果。True = 结束了，False = 过期，要换一张。"""
        host = wechat.LOGIN
        while True:
            r = self._api.poll_login(qrcode, host, s["code"])
            status = r.get("status") or "wait"
            if "need_verifycode" in status:
                s["code"], s["status"] = "", "code"
                end = time.time() + CODE_SECONDS
                while not s["code"]:
                    if time.time() > end:
                        return False
                    time.sleep(0.3)
            elif status == "scaned":
                s["code"], s["status"] = "", "confirm"
                time.sleep(1)
            elif status == "scaned_but_redirect" and r.get("redirect_host"):
                host = f"https://{r['redirect_host']}"
            elif status == "confirmed":
                if not (r.get("bot_token") and r.get("ilink_bot_id") and r.get("ilink_user_id")):
                    raise wechat.WeChatError("绑定回包不全")
                self._bots.start(self._store.bind(s["name"], r))
                s["status"] = "done"
                return True
            elif status == "binded_redirect":
                s["status"] = "already"
                return True
            elif status in ("expired", "verify_code_blocked"):
                return False
            else:
                time.sleep(1)


def _qr_svg(content: str) -> str:
    import qrcode
    from qrcode.image.svg import SvgPathImage

    return qrcode.make(content, image_factory=SvgPathImage, border=2).to_string(encoding="unicode")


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
