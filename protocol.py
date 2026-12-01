import base64
import hashlib
import hmac
import json
import struct

from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

DEFAULT_PORT = 5000
MAX_FRAME = 2 * 1024 * 1024
CHUNK_SIZE = 256 * 1024
MAX_FILE_SIZE = 500 * 1024 * 1024
MAX_TEXT_BYTES = 1024 * 1024
MAX_NICK_LEN = 20
HISTORY_SIZE = 30

MAX_MSG_PAYLOAD = 1_450_000
MAX_CHUNK_PAYLOAD = 400_000
MAX_FSTART_PAYLOAD = 8192
MAX_RELAY_BYTES = int(MAX_FILE_SIZE * 1.4)
MAX_PREAUTH_FRAME = 4096

PING_INTERVAL = 10
IDLE_TIMEOUT = 35
PROBE_WAIT = 3

KDF_ITERATIONS = 600_000
SALT_LEN = 16


class ProtocolError(Exception):
    pass


def derive_keys(password, salt):
    master = PBKDF2HMAC(
        algorithm=hashes.SHA256(), length=32, salt=salt, iterations=KDF_ITERATIONS
    ).derive(password.encode("utf-8", "surrogatepass"))

    def sub(label):
        return HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=label).derive(master)

    cipher = Fernet(base64.urlsafe_b64encode(sub(b"console_chat/enc/v2")))
    return cipher, sub(b"console_chat/auth/v2")


def auth_proof(auth_key, nonce, nick):
    message = b"hello\0" + nonce + b"\0" + nick.encode("utf-8", "surrogatepass")
    return hmac.new(auth_key, message, hashlib.sha256).hexdigest()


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


def read_frame(sock, max_frame=MAX_FRAME):
    raw_len = recv_exact(sock, 4)
    if raw_len is None:
        return None
    (body_len,) = struct.unpack(">I", raw_len)
    if body_len < 2 or body_len > max_frame:
        raise ProtocolError("некорректная длина кадра")
    body = recv_exact(sock, body_len)
    if body is None:
        return None
    (head_len,) = struct.unpack(">H", body[:2])
    if head_len + 2 > body_len:
        raise ProtocolError("некорректный заголовок")
    try:
        header = json.loads(body[2:2 + head_len].decode("utf-8"))
    except (ValueError, RecursionError) as exc:
        raise ProtocolError("заголовок не JSON") from exc
    if not isinstance(header, dict):
        raise ProtocolError("заголовок не объект")
    return header, body[2 + head_len:]
