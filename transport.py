"""Транспорт: TLS 1.3 + ячейки фиксированного размера + фоновый поток.

Что видит тот, кто смотрит трафик (Wireshark, провайдер, роутер):
  * TLS 1.3: ников, типов сообщений, имён файлов и адресатов личек не видно.
  * Все данные нарезаются на ячейки одного размера: длина сообщения не видна.
  * Раз в `tick` секунд уходит ровно одна ячейка: с текстом или пустая. Сообщения короче
    ячейки неотличимы от фонового шума, не видно, когда ты пишешь и пишешь ли вообще.
Что остаётся видно: IP-адрес сервера, сам факт соединения, общий объём и крупные передачи
(файлы, сообщения длиннее ~1 КБ).
"""
import hashlib
import json
import os
import random
import select
import socket
import ssl
import struct
import sys
import threading
import time
from datetime import datetime, timedelta, timezone

CELL_SIZE = 1024
CELL_PAYLOAD = CELL_SIZE - 2  # 2 байта на длину настоящих данных в ячейке
MAX_OUTBUF = 48 * 1024 * 1024  # сервер: получатель с такой очередью считается безнадёжно медленным
SOFT_OUTBUF = 2 * 1024 * 1024  # клиент: при такой очереди send() ждёт, как обычный блокирующий сокет
MAX_INBUF = 64 * 1024 * 1024
WBUF_LIMIT = 256 * 1024
POLL = 0.02
KNOWN_HOSTS = os.path.join(os.path.expanduser("~"), ".console_chat_known_hosts")


class TrustError(Exception):
    pass


class CellSocket:
    """Оборачивает (TLS-)сокет. Интерфейс как у обычного: sendall, recv, settimeout, shutdown, close."""

    def __init__(self, raw, tick=0.0, backpressure=False):
        self.raw = raw
        raw.setblocking(False)
        self.tick = float(tick)
        self.backpressure = backpressure
        self.timeout = None
        self.cond = threading.Condition()
        self.out = bytearray()  # байты от приложения, ещё не нарезанные на ячейки
        self.inb = bytearray()  # принятые настоящие байты для recv()
        self.closed = False
        self.flushing = False
        self._rx = bytearray()
        self._wbuf = bytearray()
        self._next = time.monotonic() + self._interval()
        threading.Thread(target=self._run, daemon=True).start()

    # ---- интерфейс сокета ----

    def settimeout(self, value):
        self.timeout = value

    def set_cover(self, tick):
        """Включает (tick > 0) или выключает (0) фоновый поток."""
        with self.cond:
            self.tick = float(tick)
            self._next = time.monotonic() + self._interval()

    def backlog(self):
        return len(self.out) + len(self._wbuf)

    def sendall(self, data):
        with self.cond:
            if self.backpressure:
                while len(self.out) > SOFT_OUTBUF and not self.closed:
                    self.cond.wait(0.05)
            if self.closed:
                raise OSError("соединение закрыто")
            if len(self.out) + len(data) > MAX_OUTBUF:
                raise OSError("получатель не успевает читать")
            self.out += data

    def recv(self, size):
        with self.cond:
            end = None if self.timeout is None else time.monotonic() + self.timeout
            while not self.inb:
                if self.closed:
                    return b""
                left = None if end is None else end - time.monotonic()
                if left is not None and left <= 0:
                    raise socket.timeout("timed out")
                self.cond.wait(left)
            data = bytes(self.inb[:size])
            del self.inb[:len(data)]
            return data

    def flush(self, timeout=1.0):
        """Отправить накопленное сейчас, не дожидаясь следующего такта."""
        with self.cond:
            self.flushing = True
            end = time.monotonic() + timeout
            while (self.out or self._wbuf) and not self.closed:
                left = end - time.monotonic()
                if left <= 0:
                    break
                self.cond.wait(min(left, 0.05))
            self.flushing = False

    def close(self):
        with self.cond:
            self.closed = True
            self.cond.notify_all()

    def shutdown(self, how=None):
        self.close()

    # ---- внутреннее ----

    def _interval(self):
        return self.tick * random.uniform(0.7, 1.3) if self.tick > 0 else 0.0

    def _cell(self, size):
        chunk = self.out[:size]
        del self.out[:size]
        self._wbuf += struct.pack(">H", size) + chunk + bytes(CELL_PAYLOAD - size)

    def _fill(self):
        now = time.monotonic()
        with self.cond:
            room = (WBUF_LIMIT - len(self._wbuf)) // CELL_SIZE
            full = min(len(self.out) // CELL_PAYLOAD, max(room, 0))
            if full:  # полные ячейки уходят сразу, одним куском
                chunk = bytes(self.out[:full * CELL_PAYLOAD])
                del self.out[:full * CELL_PAYLOAD]
                for i in range(full):
                    self._wbuf += struct.pack(">H", CELL_PAYLOAD) + chunk[i * CELL_PAYLOAD:(i + 1) * CELL_PAYLOAD]
                room -= full
            if room <= 0:
                return
            on_tick = self.tick > 0 and now >= self._next
            if on_tick or (self.tick <= 0 and self.out) or (self.flushing and self.out):
                self._cell(min(len(self.out), CELL_PAYLOAD))  # с текстом или пустая, снаружи не отличить
            if on_tick:
                self._next = now + self._interval()

    def _parse(self):
        pos, got = 0, bytearray()
        while len(self._rx) - pos >= CELL_SIZE:
            (size,) = struct.unpack_from(">H", self._rx, pos)
            if size > CELL_PAYLOAD:
                return False
            got += self._rx[pos + 2:pos + 2 + size]
            pos += CELL_SIZE
        if pos:
            del self._rx[:pos]
        if got:
            with self.cond:
                self.inb += got
                if len(self.inb) > MAX_INBUF:
                    return False
                self.cond.notify_all()
        return True

    def _read(self):
        while True:
            try:
                data = self.raw.recv(65536)
            except (ssl.SSLWantReadError, ssl.SSLWantWriteError, BlockingIOError, InterruptedError):
                return True
            except OSError:  # включает ssl.SSLError и сброс соединения
                return False
            if not data:
                return False
            self._rx += data
            if not self._parse():
                return False

    def _write(self):
        try:
            sent = self.raw.send(self._wbuf)
        except (ssl.SSLWantReadError, ssl.SSLWantWriteError, BlockingIOError, InterruptedError):
            return True
        except OSError:
            return False
        del self._wbuf[:sent]
        if not self._wbuf:
            with self.cond:
                self.cond.notify_all()
        return True

    def _run(self):
        try:
            while True:
                with self.cond:
                    if self.closed:
                        break
                self._fill()
                wait = POLL if self.tick <= 0 else min(0.05, max(self._next - time.monotonic(), 0.001))
                try:
                    readable, writable, _ = select.select(
                        [self.raw], [self.raw] if self._wbuf else [], [], POLL if self._wbuf else wait
                    )
                except (OSError, ValueError):
                    break
                pending = getattr(self.raw, "pending", None)
                if readable or (pending is not None and pending()):
                    if not self._read():
                        break
                if writable and not self._write():
                    break
        finally:
            with self.cond:
                self.closed = True
                self.cond.notify_all()
            try:
                self.raw.close()
            except OSError:
                pass


# ---- сертификат сервера ----

def default_tls_dir():
    return os.path.join(os.path.expanduser("~"), ".console_chat")


def ensure_cert(directory):
    """Самоподписанный сертификат сервера. Лежит вне репозитория, чтобы ключ не попал в git."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    os.makedirs(directory, mode=0o700, exist_ok=True)
    crt, key = os.path.join(directory, "tls.crt"), os.path.join(directory, "tls.key")
    if os.path.exists(crt) and os.path.exists(key):
        return crt, key
    private = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.now(timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(private.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=3650))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False)
        .sign(private, hashes.SHA256())
    )
    fd = os.open(key, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(private.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        ))
    with open(crt, "wb") as fh:
        fh.write(cert.public_bytes(serialization.Encoding.PEM))
    return crt, key


def cert_fingerprint(crt_path):
    with open(crt_path, encoding="ascii") as fh:
        der = ssl.PEM_cert_to_DER_cert(fh.read())
    return hashlib.sha256(der).hexdigest()


def pretty_fp(fp):
    return ":".join(fp[i:i + 2] for i in range(0, len(fp), 2)).upper()


def server_context(crt, key):
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3  # в TLS 1.3 даже сертификат передаётся зашифрованным
    ctx.load_cert_chain(crt, key)
    return ctx


# ---- клиентская сторона ----

def _known_load(path):
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def check_known_host(label, fp, trust_new=False, ask=input, path=None):
    """Как в SSH: первый раз запоминаем отпечаток сервера, потом сверяем."""
    path = path or KNOWN_HOSTS
    known = _known_load(path)
    if label in known:
        if known[label] != fp:
            raise TrustError(
                f"Отпечаток сервера {label} изменился! Возможна подмена. Если сервер сам переустанавливали, "
                f"удали запись про него из {path} и зайди заново."
            )
        return
    if not trust_new:
        if not sys.stdin.isatty():
            raise TrustError(f"Сервер {label} раньше не встречался. Запусти один раз вручную, чтобы подтвердить его отпечаток.")
        print(f"Новый сервер {label}\nОтпечаток TLS: {pretty_fp(fp)}")
        if ask("Совпадает с тем, что показал сервер при запуске? [y/N] ").strip().lower() not in ("y", "yes", "д", "да"):
            raise TrustError("Сервер не подтверждён.")
    known[label] = fp
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(known, fh, indent=1)


def connect(host, port, trust_new=False, ask=input, known_path=None, timeout=10):
    """TCP + TLS 1.3 + проверка отпечатка. Возвращает CellSocket (пока без фонового потока)."""
    raw = socket.create_connection((host, port), timeout=timeout)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False  # сервер самоподписанный, вместо имени сверяем отпечаток
    ctx.verify_mode = ssl.CERT_NONE
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    try:
        tls = ctx.wrap_socket(raw)  # без SNI: имя сервера в открытом виде не уходит
    except (ssl.SSLError, OSError):
        raw.close()
        raise
    try:
        fp = hashlib.sha256(tls.getpeercert(binary_form=True)).hexdigest()
        check_known_host(f"{host}:{port}", fp, trust_new, ask, known_path)
    except Exception:
        tls.close()
        raise
    return CellSocket(tls, 0.0, backpressure=True)
