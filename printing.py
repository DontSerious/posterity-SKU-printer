"""打印机枚举与打印。

只有 print_labels() / print_images() 会真正出纸；其余函数都是只读查询。

两个后端，按平台选，对外接口相同：
- Windows：GDI + 厂商驱动（本文件里的 win32 代码）。
- 其余（gw 那台 Debian）：printing_tspl.py，把同一张位图包成 TSPL 直写 /dev/usb/lpN。
  每个公开函数开头那句 `if not WINDOWS` 就是分岔点，Windows 那条路一行没动。

QUEUE 是标签机前面的打印任务队列和上次出纸尺寸（print_tasks.py，issue #5）。
Windows 上不排队（spooler 排），只用它比对尺寸、记上次出纸尺寸。
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass

import print_tasks
from label import DPI as LABEL_DPI
from label import Layout, mm_to_px, render_label

WINDOWS = sys.platform == "win32"

if WINDOWS:
    from PIL import ImageWin

    import win32con
    import win32gui
    import win32print
    import win32ui
else:
    import printing_cups as _cups
    import printing_tspl as _tspl

DMPAPER_USER = 256

QUEUE = print_tasks.TaskQueue(
    None if WINDOWS else _tspl.UsblpDevice(),
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "last_paper.json"),
)


def _title(skus: list[str]) -> str:
    return ", ".join(skus[:3]) + (f" …（共 {len(skus)} 种）" if len(skus) > 3 else "")

# ADR-0002


def _is_cups(printer: str) -> bool:
    return not WINDOWS and _cups.is_queue(printer)


@dataclass
class PaperSpec:
    """一次打印用的纸张定义。paper_id=256 表示自定义尺寸。"""

    width_mm: float = 60.0
    height_mm: float = 30.0
    paper_id: int = DMPAPER_USER


# --------------------------------------------------------------------------- #
# 只读查询
# --------------------------------------------------------------------------- #

def list_printers() -> list[dict]:
    if not WINDOWS:
        # 标签机在前：第一台就是默认打印机，不能让 A4 那台抢了默认
        labels = [dict(p, kind="label") for p in _tspl.list_printers()]
        office = [dict(q, kind="office", is_default=False) for q in _cups.queues()]
        return labels + office
    flags = win32print.PRINTER_ENUM_LOCAL | win32print.PRINTER_ENUM_CONNECTIONS
    default = get_default_printer()
    out = []
    for p in win32print.EnumPrinters(flags, None, 2):
        name = p["pPrinterName"]
        out.append(
            {
                "name": name,
                "port": p.get("pPortName") or "",
                "driver": p.get("pDriverName") or "",
                "is_default": name == default,
            }
        )
    out.sort(key=lambda x: (not x["is_default"], x["name"].lower()))
    return out


def get_default_printer() -> str:
    if not WINDOWS:
        return _tspl.get_default_printer()
    try:
        return win32print.GetDefaultPrinter()
    except Exception:
        return ""


def list_papers(printer: str) -> list[dict]:
    """从驱动读该打印机支持的纸张（名称 / DMPAPER id / 尺寸）。"""
    if not WINDOWS:
        return _tspl.list_papers(printer)
    port = _port_of(printer)
    try:
        names = win32print.DeviceCapabilities(printer, port, win32con.DC_PAPERNAMES)
        ids = win32print.DeviceCapabilities(printer, port, win32con.DC_PAPERS)
        sizes = win32print.DeviceCapabilities(printer, port, win32con.DC_PAPERSIZE)
    except Exception:
        return []

    papers = []
    for i, name in enumerate(names or []):
        pid = ids[i] if ids and i < len(ids) else 0
        w_mm = h_mm = 0.0
        if sizes and i < len(sizes):
            # pywin32 把 DC_PAPERSIZE 的每项返回成 {'x':…, 'y':…}，单位 0.1mm
            sz = sizes[i]
            sx, sy = (sz["x"], sz["y"]) if isinstance(sz, dict) else (sz[0], sz[1])
            w_mm = round(sx / 10.0, 1)
            h_mm = round(sy / 10.0, 1)
        papers.append(
            {
                "name": str(name).strip("\x00").strip(),
                "id": int(pid),
                "width_mm": w_mm,
                "height_mm": h_mm,
            }
        )
    return papers


def printer_resolution(printer: str) -> dict:
    """返回打印机 dpi 与可打印区域点数，用于诊断。"""
    if _is_cups(printer):
        return {}  # A4 打印机没有"纸比打印头宽"这回事，前端拿不到 horz_res 就不警告
    if not WINDOWS:
        return _tspl.printer_resolution(printer)
    try:
        hdc = win32gui.CreateDC("WINSPOOL", printer, None)
        dc = win32ui.CreateDCFromHandle(hdc)
        info = {
            "dpi_x": dc.GetDeviceCaps(win32con.LOGPIXELSX),
            "dpi_y": dc.GetDeviceCaps(win32con.LOGPIXELSY),
            "horz_res": dc.GetDeviceCaps(win32con.HORZRES),
            "vert_res": dc.GetDeviceCaps(win32con.VERTRES),
        }
        dc.DeleteDC()
        return info
    except Exception as exc:
        return {"error": str(exc)}


def _port_of(printer: str) -> str:
    flags = win32print.PRINTER_ENUM_LOCAL | win32print.PRINTER_ENUM_CONNECTIONS
    for p in win32print.EnumPrinters(flags, None, 2):
        if p["pPrinterName"] == printer:
            return p.get("pPortName") or ""
    return ""


# --------------------------------------------------------------------------- #
# 打印
# --------------------------------------------------------------------------- #

def _make_dc(printer: str, paper: PaperSpec):
    """按指定纸张尺寸建打印 DC。60×30 不在驱动预设里，走 DMPAPER_USER。"""
    h = win32print.OpenPrinter(printer)
    try:
        dm = win32print.GetPrinter(h, 2)["pDevMode"]
    finally:
        win32print.ClosePrinter(h)

    if dm is None:
        raise RuntimeError(f"打印机 {printer} 未返回 DEVMODE，无法设置纸张尺寸")

    dm.Orientation = win32con.DMORIENT_PORTRAIT
    dm.PaperSize = int(paper.paper_id)
    fields = dm.Fields | win32con.DM_ORIENTATION | win32con.DM_PAPERSIZE

    if int(paper.paper_id) == DMPAPER_USER:
        # DEVMODE 里长度单位是 0.1mm
        dm.PaperWidth = int(round(paper.width_mm * 10))
        dm.PaperLength = int(round(paper.height_mm * 10))
        fields |= win32con.DM_PAPERWIDTH | win32con.DM_PAPERLENGTH

    dm.Fields = fields

    hdc = win32gui.CreateDC("WINSPOOL", printer, dm)
    return win32ui.CreateDCFromHandle(hdc)


def print_labels(
    printer: str,
    rows: list[dict],
    paper: PaperSpec,
    layout: Layout | dict | None = None,
    job_name: str = "SKU Labels",
    confirmed=None,
    source: str = "sku",
) -> dict:
    """rows: [{"sku": "EU-PRO-01", "qty": 3}, ...]，每行按 qty 出 qty 张相同标签。

    标签机这条路先比对尺寸：不符时回 {"ok": False, "mismatch": …}，不出纸。
    confirmed 是打印的人确认过「机器里已经换成」的尺寸 (宽, 高)。"""
    if isinstance(layout, dict) or layout is None:
        layout = Layout.from_dict(layout)

    jobs = [(r["sku"], max(1, int(r.get("qty", 1)))) for r in rows if r.get("sku")]
    if not jobs:
        return {"ok": False, "error": "没有可打印的行", "printed": 0}

    if not WINDOWS:
        cups = _is_cups(printer)
        if cups:  # A4 打印机：标签按 203dpi 出图、按实际尺寸印，不受标签机打印头宽度限制
            w_px, h_px = mm_to_px(paper.width_mm), mm_to_px(paper.height_mm)
        else:
            w_px, h_px = _tspl.canvas_px(paper.width_mm, paper.height_mm)
        pages = [
            (render_label(sku, paper.width_mm, paper.height_mm, layout, canvas_px=(w_px, h_px)), qty)
            for sku, qty in jobs
        ]
        skus = [s for s, _ in jobs]
        if cups:
            printed = _cups.print_images(printer, pages, LABEL_DPI, job_name)
            return {"ok": True, "printed": printed, "canvas_px": [w_px, h_px], "skus": skus}
        header, blobs = _tspl.encode_parts(pages, paper.width_mm, paper.height_mm)
        res = QUEUE.submit(printer, (paper.width_mm, paper.height_mm), header, blobs,
                           source=source, title=_title(skus), confirmed=confirmed)
        return dict(res, canvas_px=[w_px, h_px], skus=skus)

    bad = QUEUE.check((paper.width_mm, paper.height_mm), confirmed)
    if bad:
        return print_tasks.refused(bad)
    dc = _make_dc(printer, paper)
    try:
        w_px = dc.GetDeviceCaps(win32con.HORZRES)
        h_px = dc.GetDeviceCaps(win32con.VERTRES)

        dc.StartDoc(job_name)
        printed = 0
        try:
            for sku, qty in jobs:
                img = render_label(
                    sku, paper.width_mm, paper.height_mm, layout, canvas_px=(w_px, h_px)
                )
                dib = ImageWin.Dib(img.convert("RGB"))
                for _ in range(qty):
                    # 逐页出，不用 DEVMODE.Copies —— 热敏驱动经常忽略该字段
                    dc.StartPage()
                    dib.draw(dc.GetHandleOutput(), (0, 0, w_px, h_px))
                    dc.EndPage()
                    printed += 1
        finally:
            dc.EndDoc()
    finally:
        dc.DeleteDC()

    QUEUE.record((paper.width_mm, paper.height_mm), source)
    return {
        "ok": True,
        "printed": printed,
        "canvas_px": [w_px, h_px],
        "skus": [s for s, _ in jobs],
    }


def fit_to_canvas(img, w_px: int, h_px: int):
    """把一页放到 w_px × h_px 的白底画布上：方向不一致先转 90°，再等比缩放居中。

    等比而不是拉伸，是因为纸张可以和页面不同形状（正方形的快递面单打到
    60 × 30 的纸上），拉伸会把条码的模块宽度压歪。页面和纸张同比例时结果
    就是铺满整页，和以前一样。
    """
    from PIL import Image

    if (img.width >= img.height) != (w_px >= h_px):
        img = img.rotate(90, expand=True)
    scale = min(w_px / img.width, h_px / img.height)
    tw = max(1, int(round(img.width * scale)))
    th = max(1, int(round(img.height * scale)))
    page = img.convert("RGB").resize((tw, th), Image.LANCZOS)
    canvas = Image.new("RGB", (w_px, h_px), "white")
    canvas.paste(page, ((w_px - tw) // 2, (h_px - th) // 2))
    return canvas


def as_printed(img, paper: PaperSpec):
    """一页印在这张标签纸上的样子：和真打同一个 fit_to_canvas，再按同一个阈值变成纯黑白。

    热敏头没有灰度，浅灰、浅色的字会整个消失（printing_tspl._bitmap）。预览要让人看见这一点。"""
    w_px, h_px = mm_to_px(paper.width_mm), mm_to_px(paper.height_mm)
    if not WINDOWS:
        w_px, h_px = _tspl.canvas_px(paper.width_mm, paper.height_mm)
    grey = fit_to_canvas(img, w_px, h_px).convert("L")
    return grey.point(lambda v: 255 if v >= 128 else 0)


def print_images(
    printer: str,
    images: list,
    paper: PaperSpec,
    copies: int = 1,
    job_name: str = "Label file",
    source: str = "file",
    confirmed=None,
) -> dict:
    """打印现成的图片（PDF 每页一张 / 上传的 PNG），等比缩放居中到整页。

    与 print_labels 的区别：不渲染条码，图片是外部生成的（比如 ERP 导出的
    二维码标签 PDF）。页面方向与纸张不一致时自动旋转 90°，所以横版 PDF
    打竖装的纸也不会被压扁；纸张比例和页面不同时留白，不拉伸。
    """
    if not images:
        return {"ok": False, "error": "没有可打印的页面", "printed": 0}

    if _is_cups(printer):
        # ADR-0002
        raise RuntimeError(f"{printer} 是普通打印机，文件要原样交给它（print_file）")
    if not WINDOWS:
        w_px, h_px = _tspl.canvas_px(paper.width_mm, paper.height_mm)
        n = max(1, int(copies))
        pages = [(fit_to_canvas(img, w_px, h_px), n) for img in images]
        header, blobs = _tspl.encode_parts(pages, paper.width_mm, paper.height_mm)
        res = QUEUE.submit(printer, (paper.width_mm, paper.height_mm), header, blobs,
                           source=source, title=job_name, confirmed=confirmed)
        return dict(res, canvas_px=[w_px, h_px])

    bad = QUEUE.check((paper.width_mm, paper.height_mm), confirmed, source)
    if bad:
        return print_tasks.refused(bad)
    dc = _make_dc(printer, paper)
    try:
        w_px = dc.GetDeviceCaps(win32con.HORZRES)
        h_px = dc.GetDeviceCaps(win32con.VERTRES)

        dc.StartDoc(job_name)
        printed = 0
        try:
            for img in images:
                dib = ImageWin.Dib(fit_to_canvas(img, w_px, h_px))
                for _ in range(max(1, int(copies))):
                    dc.StartPage()
                    dib.draw(dc.GetHandleOutput(), (0, 0, w_px, h_px))
                    dc.EndPage()
                    printed += 1
        finally:
            dc.EndDoc()
    finally:
        dc.DeleteDC()

    QUEUE.record((paper.width_mm, paper.height_mm), source)
    return {"ok": True, "printed": printed, "canvas_px": [w_px, h_px]}


def is_office_printer(printer: str) -> bool:
    """A4 普通打印机（CUPS 队列）？是的话「打印文件」走 print_file，把原文件交给它。"""
    return _is_cups(printer)


def print_file(printer: str, data: bytes, filename: str, copies: int = 1,
               job_name: str = "Label file") -> dict:
    """上传的 PDF / 图片原样交给 A4 打印机，纸张用打印机默认（A4）。"""
    if not _is_cups(printer):
        raise RuntimeError(f"{printer} 不是 CUPS 队列")
    receipt = _cups.print_file(printer, data, filename, copies, job_name)
    return {"ok": True, "receipt": receipt, "copies": max(1, int(copies))}


def office_printer() -> str:
    """第一台 A4 普通打印机（gw 上就是 EPSON L1350）的名字，没有就是空串。

    「A4 打印截图」按钮不看下拉里选的是谁：下拉在打 SKU 标签时一直停在标签机上。
    Windows 上没有这条路（那台已经没有 A4 打印机接在服务上），回空串。"""
    return next((p["name"] for p in list_printers() if p.get("kind") == "office"), "")


def print_sheet(printer: str, data: bytes) -> dict:
    """订单截图缩放到一页 A4 交给 A4 打印机，一份，见 printing_cups.a4_fit_page。"""
    if not _is_cups(printer):
        raise RuntimeError(f"{printer} 不是 CUPS 队列")
    receipt = _cups.print_sheet(printer, data, 1, "Order sheet")
    return {"ok": True, "receipt": receipt, "printer": printer}


def backfeed(printer: str, paper: PaperSpec, confirmed=None) -> dict:
    """往回退一张纸（标签高 + 间隙），收回装纸时多走出去的那张空白。不出纸。

    只有 TSPL 直写那条路能做：Windows 上中间隔着驱动，GDI 没有"退纸"这个动作。
    退多远按标签纸算，所以也要比对尺寸；回退不出纸，不改上次出纸尺寸。
    """
    if WINDOWS:
        raise RuntimeError("回退纸只在 gw（Linux，TSPL 直写）上支持")
    if _is_cups(printer):
        raise RuntimeError(f"{printer} 是普通打印机，回退纸只对标签机有用")
    data, dots = _tspl.encode_backfeed(paper.width_mm, paper.height_mm)
    res = QUEUE.backfeed(printer, (paper.width_mm, paper.height_mm), data, confirmed)
    if not res["ok"]:
        return res
    return {"ok": True, "dots": dots, "mm": round(dots / _tspl.DPI * 25.4, 1)}


def dry_run_images(
    images: list,
    copies: int = 1,
    out_dir: str = "output",
    stem: str = "file",
    paper: PaperSpec | None = None,
    dpi: int = 203,
) -> dict:
    """干跑：把每页存成 PNG，不出纸。

    给了 paper 就先按纸张尺寸合成（和真打一样等比缩放居中），PNG 看到的就是
    出纸的样子；不给则原样存页面。
    """
    os.makedirs(out_dir, exist_ok=True)
    safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in stem) or "file"
    if paper is not None:
        w_px = max(1, int(round(paper.width_mm / 25.4 * dpi)))
        h_px = max(1, int(round(paper.height_mm / 25.4 * dpi)))
        images = [fit_to_canvas(img, w_px, h_px) for img in images]
    files = []
    for i, img in enumerate(images, 1):
        path = os.path.join(out_dir, f"{safe}_p{i}.png")
        img.convert("L").save(path)
        files.append(os.path.abspath(path))
    return {"ok": True, "printed": 0, "dry_run": True,
            "total_labels": len(images) * max(1, int(copies)), "files": files}


def dry_run_labels(
    rows: list[dict],
    paper: PaperSpec,
    layout: Layout | dict | None = None,
    out_dir: str = "output",
) -> dict:
    """干跑：只把标签存成 PNG，不出纸。用来核对版式，省标签纸。"""
    os.makedirs(out_dir, exist_ok=True)
    files = []
    total = 0
    for r in rows:
        sku = r.get("sku")
        if not sku:
            continue
        qty = max(1, int(r.get("qty", 1)))
        img = render_label(sku, paper.width_mm, paper.height_mm, layout)
        safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in sku)
        path = os.path.join(out_dir, f"{safe}_x{qty}.png")
        img.convert("L").save(path)
        files.append(os.path.abspath(path))
        total += qty
    return {"ok": True, "printed": 0, "dry_run": True, "total_labels": total, "files": files}


def tasks() -> dict:
    """任务列表区块读的那一份：排队中 + 打印中、刚发完的、上次出纸尺寸、暂停没有。"""
    return dict(QUEUE.snapshot(), queue=not WINDOWS)
