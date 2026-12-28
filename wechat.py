"""微信 iLink 机器人接口的客户端：扫码绑定、收消息、发文字和图片、下载图片和文件。

协议以腾讯的插件仓为准：https://github.com/Tencent/openclaw-weixin 的 docs/protocol_zh_CN.md 与 src/。
这里只有协议，不知道打印的事；要打什么、问什么在 bot.py。

- 每个绑定的微信各有一个 bot_token，只能单聊。收消息是长轮询，由这边主动连出去，不开入站端口。
- 媒体放在腾讯的 CDN 上，用 AES-128-ECB 加密，密钥随消息给。
- 服务端回 -14 表示这个绑定失效（Expired）。官方插件遇到它停一小时再试，bot.py 照做。
- 发消息成功时服务端常常不带 ret（2026-12-28 三次实测都没有），所以只有非零的 ret 才算失败。
- channel_version 的前三段必须是官方插件的版本号，自己的名字写在后缀里（协议文档「插件版本号」一节）。

异常里不带 URL：下载地址和二维码地址里有凭据，不能进日志。
"""

from __future__ import annotations

import base64
import hashlib
import secrets
import uuid
from urllib.parse import quote

import requests
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

LOGIN = "https://ilinkai.weixin.qq.com"
CDN = "https://novac2c.cdn.weixin.qq.com/c2c"
BASE_INFO = {"channel_version": "2.4.10/sku-print-bot-1.0", "bot_agent": "SkuPrintBot/1.0"}
APP = {"iLink-App-Id": "bot", "iLink-App-ClientVersion": str(0x0002040A)}
TEXT, IMAGE, VOICE, FILE, VIDEO = 1, 2, 3, 4, 5
STALE = -14


class WeChatError(Exception):
    """微信那边没办成。文字可以进日志。"""


class Expired(WeChatError):
    """这个绑定失效了，要本人重新扫码。"""


def _headers(token: str | None = None) -> dict:
    uin = base64.b64encode(str(secrets.randbits(32)).encode()).decode()
    h = {**APP, "AuthorizationType": "ilink_bot_token", "X-WECHAT-UIN": uin}
    if token:
        h["Authorization"] = f"Bearer {token}"
    return h


def _call(what: str, method: str, url: str, **kw) -> requests.Response:
    try:
        r = requests.request(method, url, **kw)
    except requests.RequestException as exc:
        raise WeChatError(f"{what}: {type(exc).__name__}") from None
    if r.status_code != 200:
        raise WeChatError(f"{what}: HTTP {r.status_code}")
    return r


def _json(what: str, r: requests.Response) -> dict:
    try:
        return r.json() if r.content else {}
    except ValueError:
        raise WeChatError(f"{what}: 回的不是 JSON") from None


def encrypt(data: bytes, key: bytes) -> bytes:
    p = padding.PKCS7(128).padder()
    e = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    return e.update(p.update(data) + p.finalize()) + e.finalize()


def decrypt(data: bytes, key: bytes) -> bytes:
    d = Cipher(algorithms.AES(key), modes.ECB()).decryptor()
    u = padding.PKCS7(128).unpadder()
    try:
        return u.update(d.update(data) + d.finalize()) + u.finalize()
    except ValueError:
        raise WeChatError("解密失败") from None


def media_key(item: dict) -> bytes | None:
    """image_item / file_item 的 AES 密钥。三种写法：十六进制的 aeskey；base64 的 16 字节；base64 的十六进制串。"""
    if item.get("aeskey"):
        return bytes.fromhex(item["aeskey"])
    encoded = (item.get("media") or {}).get("aes_key")
    if not encoded:
        return None
    raw = base64.b64decode(encoded)
    return raw if len(raw) == 16 else bytes.fromhex(raw.decode("ascii"))


def start_login(tokens: list[str]) -> dict:
    """要一张绑定二维码，回 {"qrcode": 轮询用, "content": 画成二维码的内容}。tokens 是已有的绑定，最多取 10 个。"""
    r = _json("取二维码", _call("取二维码", "POST", f"{LOGIN}/ilink/bot/get_bot_qrcode?bot_type=3",
                             json={"local_token_list": tokens[:10]}, headers=_headers(), timeout=20))
    if not r.get("qrcode") or not r.get("qrcode_img_content"):
        raise WeChatError("取二维码: 回包里没有二维码")
    return {"qrcode": r["qrcode"], "content": r["qrcode_img_content"]}


def poll_login(qrcode: str, host: str = LOGIN, code: str = "") -> dict:
    """问一次扫码状态，服务端最多挂 35 秒。网络出错和超时都按 wait 算，接着问就行（官方插件同样处理）。"""
    url = f"{host}/ilink/bot/get_qrcode_status?qrcode={quote(qrcode, safe='')}"
    if code:
        url += f"&verify_code={quote(code, safe='')}"
    try:
        return _json("扫码状态", _call("扫码状态", "GET", url, headers=APP, timeout=40))
    except WeChatError:
        return {"status": "wait"}


class Client:
    """一个已绑定的微信。"""

    def __init__(self, token: str, baseurl: str = ""):
        self._token = token
        self._base = (baseurl or LOGIN).rstrip("/")

    def _post(self, what: str, path: str, body: dict, timeout: float = 20) -> dict:
        r = _json(what, _call(what, "POST", f"{self._base}/ilink/bot/{path}",
                              json={**body, "base_info": BASE_INFO}, headers=_headers(self._token), timeout=timeout))
        codes = (r.get("ret") or 0, r.get("errcode") or 0)
        if STALE in codes:
            raise Expired(f"{what}: {STALE}")
        if any(codes):
            raise WeChatError(f"{what}: ret={codes[0]} errcode={codes[1]}")
        return r

    def updates(self, cursor: str) -> tuple[list[dict], str]:
        """长轮询一次，回 (消息, 下次要带的游标)。没有新消息时大约 35 秒后回空。"""
        r = self._post("收消息", "getupdates", {"get_updates_buf": cursor}, timeout=60)
        return r.get("msgs") or [], r.get("get_updates_buf") or cursor

    def _send(self, to: str, context: str, item: dict) -> None:
        msg = {"from_user_id": "", "to_user_id": to, "client_id": uuid.uuid4().hex, "message_type": 2,
               "message_state": 2, "context_token": context, "item_list": [item]}
        self._post("发消息", "sendmessage", {"msg": msg})

    def send_text(self, to: str, context: str, text: str) -> None:
        self._send(to, context, {"type": TEXT, "text_item": {"text": text}})

    def send_image(self, to: str, context: str, data: bytes) -> None:
        key, filekey = secrets.token_bytes(16), secrets.token_hex(16)
        sealed = encrypt(data, key)
        up = self._post("上传图片", "getuploadurl", {
            "filekey": filekey, "media_type": 1, "to_user_id": to, "rawsize": len(data),
            "rawfilemd5": hashlib.md5(data).hexdigest(), "filesize": len(sealed), "no_need_thumb": True,
            "aeskey": key.hex()})
        url = (up.get("upload_full_url") or "").strip()
        if not url:
            if not up.get("upload_param"):
                raise WeChatError("上传图片: 没给上传地址")
            url = f"{CDN}/upload?encrypted_query_param={quote(up['upload_param'], safe='')}&filekey={filekey}"
        r = _call("上传图片", "POST", url, data=sealed, headers={"Content-Type": "application/octet-stream"}, timeout=120)
        param = r.headers.get("x-encrypted-param")
        if not param:
            raise WeChatError("上传图片: 回包里没有 x-encrypted-param")
        media = {"encrypt_query_param": param, "aes_key": base64.b64encode(key.hex().encode()).decode(), "encrypt_type": 1}
        self._send(to, context, {"type": IMAGE, "image_item": {"media": media, "mid_size": len(sealed)}})

    def download(self, item: dict) -> bytes:
        """image_item / file_item 的原始内容。"""
        media = item.get("media") or {}
        url = media.get("full_url")
        if not url:
            if not media.get("encrypt_query_param"):
                raise WeChatError("下载: 消息里没有文件地址")
            url = f"{CDN}/download?encrypted_query_param={quote(media['encrypt_query_param'], safe='')}"
        data = _call("下载", "GET", url, timeout=120).content
        key = media_key(item)
        return decrypt(data, key) if key else data
