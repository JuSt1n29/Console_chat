import base64
import json
import struct

from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

DEFAULT_PORT = 5000
MAX_FRAME = 2 * 1024 * 1024
CHUNK_SIZE = 256 * 1024
MAX_FILE_SIZE = 500 * 1024 * 1024
MAX_TEXT_BYTES = 1024 * 1024  # после шифрования и base64 это ~1.4 МБ, то есть влезает в MAX_FRAME (2 МБ)
PING_INTERVAL = 10  # как часто сервер шлёт ping
IDLE_TIMEOUT = 35  # столько секунд тишины от клиента, и сервер считает его мёртвым
PROBE_WAIT = 3  # сколько ждём ответа, прежде чем отдать "занятый" ник новому клиенту
MAX_NICK_LEN = 20
HISTORY_SIZE = 30
SALT = b"console_chat_v1"


class ProtocolError(Exception):
    pass


def make_cipher(password):
    kdf = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=SALT, iterations=200_000)
    key = base64.urlsafe_b64encode(kdf.derive(password.encode("utf-8")))
    return Fernet(key)


def recv_exact(sock, size):
    buf = bytearray()
    while len(buf) < size:
        chunk = sock.recv(size - len(buf))
        if not chunk:
            return None
        buf += chunk
    return bytes(buf)


def pack_frame(header, payload=b""):
    head = json.dumps(header, ensure_ascii=False, separators=(",", ":")).encode()
    body = struct.pack(">H", len(head)) + head + payload
    if len(body) > MAX_FRAME:
        raise ProtocolError("кадр слишком большой")
    return struct.pack(">I", len(body)) + body


def send_frame(sock, header, payload=b""):
    sock.sendall(pack_frame(header, payload))


def read_frame(sock):
    raw_len = recv_exact(sock, 4)
    if raw_len is None:
        return None
    (body_len,) = struct.unpack(">I", raw_len)
    if body_len < 2 or body_len > MAX_FRAME:
        raise ProtocolError("некорректная длина кадра")
    body = recv_exact(sock, body_len)
    if body is None:
        return None
    (head_len,) = struct.unpack(">H", body[:2])
    if head_len + 2 > body_len:
        raise ProtocolError("некорректный заголовок")
    try:
        header = json.loads(body[2:2 + head_len].decode("utf-8"))
    except ValueError as exc:
        raise ProtocolError("заголовок не JSON") from exc
    if not isinstance(header, dict):
        raise ProtocolError("заголовок не объект")
    return header, body[2 + head_len:]
