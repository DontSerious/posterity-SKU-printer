"""wechat.py against a stand-in for Tencent's server.

The wire format is taken from docs/protocol_zh_CN.md and src/ of Tencent/openclaw-weixin 2.4.10:
base_info in every request, client_id and context_token on a sent message, AES-128-ECB media with the key
as base64 of its hex form, -14 for a stale binding, no `ret` on success.

Run: uv run pytest tests/test_wechat.py
"""

import base64
import json

import pytest

import wechat

KEY = bytes(range(16))


class Answer:
    def __init__(self, body=None, status=200, headers=None, content=None):
        self.status_code, self.headers = status, headers or {}
        self.content = content if content is not None else json.dumps(body or {}).encode()

    def json(self):
        return json.loads(self.content)


@pytest.fixture
def server(monkeypatch):
    """answers: what the server says next. calls: (method, url, kwargs) of every request."""
    class Server:
        answers, calls = [], []

    s = Server()
    s.answers, s.calls = [], []

    def request(method, url, **kw):
        s.calls.append((method, url, kw))
        a = s.answers.pop(0)
        if isinstance(a, Exception):
            raise a
        return a

    monkeypatch.setattr(wechat.requests, "request", request)
    return s


def client():
    return wechat.Client("the-token", "https://host.invalid/")


def test_the_aes_example_of_fips_197_appendix_c1():
    block = bytes.fromhex("00112233445566778899aabbccddeeff")
    assert wechat.encrypt(block, KEY)[:16].hex() == "69c4e0d86a7b0430d8cdb78070b4c55a"
    assert wechat.decrypt(wechat.encrypt(b"hello", KEY), KEY) == b"hello"


@pytest.mark.parametrize("item", [
    {"aeskey": KEY.hex()},
    {"media": {"aes_key": base64.b64encode(KEY).decode()}},
    {"media": {"aes_key": base64.b64encode(KEY.hex().encode()).decode()}},
])
def test_the_three_forms_of_the_media_key(item):
    assert wechat.media_key(item) == KEY


def test_sending_a_text(server):
    server.answers = [Answer({})]
    client().send_text("user", "ctx", "你好")
    method, url, kw = server.calls[0]
    assert (method, url) == ("POST", "https://host.invalid/ilink/bot/sendmessage")
    assert kw["headers"]["Authorization"] == "Bearer the-token"
    msg = kw["json"]["msg"]
    assert (msg["to_user_id"], msg["context_token"]) == ("user", "ctx") and msg["client_id"]
    assert msg["item_list"] == [{"type": 1, "text_item": {"text": "你好"}}]
    assert kw["json"]["base_info"]["channel_version"].startswith("2.4.10")


def test_sending_a_picture_uploads_it_encrypted(server):
    server.answers = [Answer({"upload_param": "a/b"}), Answer(headers={"x-encrypted-param": "P"}), Answer({})]
    client().send_image("user", "ctx", b"png")
    asked, sealed = server.calls[0][2]["json"], server.calls[1][2]["data"]
    assert wechat.decrypt(sealed, bytes.fromhex(asked["aeskey"])) == b"png"
    assert (asked["rawsize"], asked["filesize"]) == (3, 16)
    assert "encrypted_query_param=a%2Fb" in server.calls[1][1]
    media = server.calls[2][2]["json"]["msg"]["item_list"][0]["image_item"]["media"]
    assert media["encrypt_query_param"] == "P"
    assert base64.b64decode(media["aes_key"]).decode() == asked["aeskey"]


def test_downloading_decrypts(server):
    server.answers = [Answer(content=wechat.encrypt(b"%PDF-", KEY))]
    assert client().download({"aeskey": KEY.hex(), "media": {"encrypt_query_param": "x"}}) == b"%PDF-"


def test_updates_return_the_messages_and_the_next_cursor(server):
    server.answers = [Answer({"msgs": [{"message_id": 1}], "get_updates_buf": "next"}), Answer({})]
    assert client().updates("old") == ([{"message_id": 1}], "next")
    assert client().updates("next") == ([], "next")


@pytest.mark.parametrize("body, error", [
    ({"ret": -14}, wechat.Expired), ({"ret": 0, "errcode": -14}, wechat.Expired), ({"ret": -2}, wechat.WeChatError)])
def test_error_codes(server, body, error):
    server.answers = [Answer(body)]
    with pytest.raises(error) as got:
        client().send_text("user", "ctx", "x")
    assert got.type is error


def test_errors_carry_no_address_and_no_token(server):
    secret = wechat.requests.ConnectionError("https://host.invalid/?encrypted_query_param=SECRET the-token")
    server.answers = [secret, Answer(status=500)]
    for _ in range(2):
        with pytest.raises(wechat.WeChatError) as got:
            client().download({"media": {"full_url": "https://host.invalid/SECRET"}})
        assert "SECRET" not in str(got.value) and "host.invalid" not in str(got.value) and got.value.__cause__ is None
