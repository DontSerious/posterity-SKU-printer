"""打印任务队列：标签机前面的那一道（issue #5）。

标签机的四条入口（SKU 标签、打印文件、ERP 打印桥、回退一张纸）都从 submit() 进来，
一次只有一个打印任务在写设备，其余排队。每个打印任务的提交线程自己写设备、写完才返回，
所以网页的打印请求照旧是同步的。用词见 GLOSSARY.md（打印任务、上次出纸尺寸）。

设备是注入的：真的那个在 printing_tspl（usblp），测试里是假设备。设备要提供
open(printer) / write(handle, data, stop) / close(handle)；write 在 stop() 为真时尽快
返回 False，标签机暂停或掀盖、写入卡住时删除也要能生效。

上次出纸尺寸「不确定」记成 {"size": None, "unknown": True}：删掉打印中的任务、或写到一半设备
没了之后就是它，直到下一个打印任务开始写设备。

全部发给标签机之后，打印任务在 snapshot()["recent"] 里再挂 RECENT_SECONDS 秒，
页面据此提示「机器里剩下的还会出纸」。
"""

from __future__ import annotations

import itertools
import json
import os
import threading
import time

RECENT_SECONDS = 8


class _Task:
    def __init__(self, tid, source, title, size, total):
        self.id = tid
        self.source = source
        self.title = title
        self.size = size
        self.total = total
        self.sent = 0
        self.state = "queued"
        self.stop = False
        self.deleted = False

    def view(self) -> dict:
        return {"id": self.id, "source": self.source, "title": self.title, "size": self.size,
                "total": self.total, "sent": self.sent, "state": self.state}


class TaskQueue:
    """_tasks 是排队中 + 打印中，队头就是打印中的那个。"""

    def __init__(self, device, state_path: str):
        self._dev = device
        self._path = state_path
        self._cv = threading.Condition()
        self._last = self._load()
        self._tasks: list[_Task] = []
        self._ids = itertools.count(1)
        self._paused = False
        self._recent: list[tuple[float, dict]] = []
        self._backfeeding = False

    def _load(self):
        try:
            with open(self._path, encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return None

    def _save(self, last) -> None:
        self._last = last
        tmp = self._path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(last, f, ensure_ascii=False)
        os.replace(tmp, self._path)

    def submit(self, printer, size, header, labels, source, title="", confirmed=None) -> dict:
        """排队、轮到了自己写设备，写完才返回结果。ERP 来源不比对尺寸：那边没人能确认。"""
        size = _round_size(size)
        with self._cv:
            bad = self._mismatch(size, confirmed, source)
            if bad:
                return refused(bad)
            task = _Task(next(self._ids), source, title, size, len(labels))
            self._tasks.append(task)
            while ((self._tasks[0] is not task or self._paused or self._backfeeding)
                   and not task.deleted):
                self._cv.wait()
            if task.deleted:
                return {"ok": False, "deleted": True, "printed": 0, "error": "在 sku-printer 的任务列表里被删除"}
            task.state = "printing"
        try:
            return self._run(task, printer, header, labels)
        finally:
            with self._cv:
                self._tasks.remove(task)
                self._cv.notify_all()

    def _run(self, task, printer, header, labels) -> dict:
        """写 TSPL 设置命令和每张标签。没卡住时删除在两张标签之间生效，卡住时由设备的 stop() 生效。

        写到一半设备没了（多半是关了电源）：剩下的不重发，按删除那样收场。
        删的是打印中的这一个时，结果带 stopped：机器里已经收下的标签还会出纸。"""
        try:
            handle = self._dev.open(printer)
        except (OSError, RuntimeError) as exc:
            return {"ok": False, "printed": 0, "error": str(exc)}
        try:
            with self._cv:
                self._save({"size": task.size, "at": time.time(), "source": task.source})
            stop = lambda: task.stop  # noqa: E731
            intact = not header or self._dev.write(handle, header, stop)
            for blob in labels:
                if not intact or task.stop:
                    intact = False
                    break
                intact = self._dev.write(handle, blob, stop)
                if intact:
                    with self._cv:
                        task.sent += 1
        except OSError as exc:
            with self._cv:
                self._halt()
            return {"ok": False, "printed": task.sent, "error": f"写标签机失败：{exc}"}
        finally:
            self._dev.close(handle)
        if not intact:
            with self._cv:
                self._halt()
            return {"ok": False, "deleted": True, "stopped": True, "printed": task.sent,
                    "error": "在 sku-printer 的任务列表里被删除"}
        with self._cv:
            task.state = "sent"
            self._recent.append((time.time(), task.view()))
        return {"ok": True, "printed": task.sent}

    def backfeed(self, printer, size, data, confirmed=None) -> dict:
        """回退一张纸：比对尺寸后直接写设备。不进列表，不受暂停影响（换纸正是暂停的时候），
        也不改上次出纸尺寸；有打印任务在写设备时拒绝，免得两份字节交错。"""
        size = _round_size(size)
        with self._cv:
            bad = self._mismatch(size, confirmed)
            if bad:
                return refused(bad)
            if self._backfeeding or any(t.state == "printing" for t in self._tasks):
                return {"ok": False, "error": "标签机正在打印，打完再回退"}
            self._backfeeding = True
        try:
            handle = self._dev.open(printer)
            try:
                self._dev.write(handle, data, lambda: False)
            finally:
                self._dev.close(handle)
        except (OSError, RuntimeError) as exc:
            return {"ok": False, "error": str(exc)}
        finally:
            with self._cv:
                self._backfeeding = False
                self._cv.notify_all()
        return {"ok": True}

    def _halt(self) -> None:
        """打印中的任务没打完就结束了：机器里装的纸不再可信，队列停住等人点继续。"""
        self._paused = True
        self._save({"size": None, "unknown": True, "at": time.time()})

    def _mismatch(self, size, confirmed, source=""):
        """这次的标签纸跟机器里推测装着的纸不一样，就回 {expected, basis, at, requested}。

        推测的依据：上次出纸尺寸不确定时一律要确认；否则看队列里最后一个打印任务，
        队列空了才看上次出纸尺寸。ERP 来源不比对。"""
        if source == "erp" or (confirmed is not None and _round_size(confirmed) == size):
            return None
        exp = self._expect()
        if exp["basis"] is None or exp["size"] == size:
            return None
        return {"expected": exp["size"], "basis": exp["basis"], "at": exp["at"], "requested": size}

    def _expect(self) -> dict:
        if self._last and self._last.get("unknown"):
            return {"size": None, "basis": "unknown", "at": self._last["at"]}
        if self._tasks:
            return {"size": self._tasks[-1].size, "basis": "queued", "at": None}
        if self._last:
            return {"size": self._last["size"], "basis": "last", "at": self._last["at"]}
        return {"size": None, "basis": None, "at": None}

    def delete(self, task_id) -> bool:
        with self._cv:
            task = next((t for t in self._tasks if t.id == task_id), None)
            if task is None:
                return False
            if task.state == "sent":
                return False
            if task.state == "queued":
                task.deleted = True
                self._tasks.remove(task)
                self._cv.notify_all()
            else:
                task.stop = True
            return True

    def resume(self) -> None:
        with self._cv:
            self._paused = False
            self._cv.notify_all()

    def check(self, size, confirmed=None, source=""):
        """只比对、不排队：给 Windows 那条路用（它有 spooler）。不符时回 mismatch，否则 None。"""
        with self._cv:
            return self._mismatch(_round_size(size), confirmed, source)

    def record(self, size, source) -> None:
        """Windows 那条路真出纸之后调用，更新上次出纸尺寸。"""
        with self._cv:
            self._save({"size": _round_size(size), "at": time.time(), "source": source})

    def snapshot(self) -> dict:
        with self._cv:
            now = time.time()
            self._recent = [(t, v) for t, v in self._recent if now - t < RECENT_SECONDS]
            return {"last": self._last, "paused": self._paused, "expect": self._expect(),
                    "tasks": [t.view() for t in self._tasks], "recent": [v for _, v in self._recent]}


def refused(mismatch: dict) -> dict:
    """尺寸不符时打印入口回的那一份，Windows 那条路（printing.py）也用它。"""
    return {"ok": False, "mismatch": mismatch, "printed": 0, "error": "标签纸和上次出纸尺寸不一样"}


def _round_size(size) -> list:
    """取到 0.1 mm：TSPL 的 SIZE 只写到这一位（printing_tspl.encode_parts），更细的差别机器上不存在。"""
    return [round(float(size[0]), 1), round(float(size[1]), 1)]
