import argparse
import getpass
import hmac
import os
import secrets
import socket
import ssl
import sys
import threading
import time
import unicodedata
from collections import deque
from datetime import datetime

from transport import CellSocket, cert_fingerprint, default_tls_dir, ensure_cert, pretty_fp, server_context
from protocol import (
    DEFAULT_PORT,
    HISTORY_SIZE,
    IDLE_TIMEOUT,
    MAX_CHUNK_PAYLOAD,
    MAX_FSTART_PAYLOAD,
    MAX_MSG_PAYLOAD,
    MAX_NICK_LEN,
    MAX_PREAUTH_FRAME,
    MAX_RELAY_BYTES,
    PING_INTERVAL,
    PROBE_WAIT,
    SALT_LEN,
    ProtocolError,
    auth_proof,
    derive_keys,
    pack_frame,
    read_frame,
    send_frame,
)

MAX_CLIENTS = 25
MAX_PENDING = 40  # соединений, которые ещё не вошли
MAX_PER_IP = 10  # одновременных соединений с одного IP
HANDSHAKE_TIMEOUT = 15  # на вход даётся столько секунд, потом соединение рвётся
MAX_HELLO_TRIES = 5  # попыток выбрать ник за одно соединение
AUTH_FAIL_LIMIT = 5  # столько неверных паролей с одного IP...
AUTH_BAN_SECONDS = 300  # ...и IP блокируется на это время
MAX_TRANSFERS = 3  # одновременных передач файлов от одного клиента
FILE_QUEUE_SOFT = 4 * 1024 * 1024  # получатель файла с такой очередью сначала дочитывает, потом ему шлют дальше
FILE_OFFER_TIMEOUT = 60  # столько секунд получатели решают, принимать ли файл
MIN_PASSWORD_LEN = 10
BANDWIDTH = 8 * 1024 * 1024  # байт/с от одного клиента, дальше сервер притормаживает
BANDWIDTH_BURST = 4 * 1024 * 1024
CHAT_RATE = 2.0  # сообщений в секунду в среднем (пачками до CHAT_BURST)
CHAT_BURST = 10
FILE_TYPES = {"fstart", "fchunk", "fend"}
REPLY_TYPES = {"faccept", "fdeny"}
PING_FRAME = pack_frame({"t": "ping"})


def log(text):
    print(f"{datetime.now():%H:%M:%S} {text}", flush=True)


def canon(nick):
    """Ники "Admin", "admin" и "ADMIN" считаются одним и тем же."""
    return unicodedata.normalize("NFKC", nick).casefold()


class Bucket:
    """Токен-бакет: пропускает всплески, но ограничивает среднюю скорость."""

    def __init__(self, rate, burst):
        self.rate = rate
        self.burst = burst
        self.tokens = burst
        self.stamp = time.monotonic()

    def _refill(self):
        now = time.monotonic()
        self.tokens = min(self.burst, self.tokens + (now - self.stamp) * self.rate)
        self.stamp = now

    def allow(self, cost=1.0):
        self._refill()
        if self.tokens >= cost:
            self.tokens -= cost
            return True
        return False

    def delay(self, cost):
        """Списывает cost и говорит, сколько секунд надо подождать, чтобы не превысить скорость."""
        self._refill()
        self.tokens -= cost
        return 0.0 if self.tokens >= 0 else -self.tokens / self.rate


class Client:
    def __init__(self, sock, address):
        self.sock = sock
        self.address = address
        self.nick = None
        self.connected = time.monotonic()
        self.last_seen = self.connected
        self.evicted = False
        self.released = False
        self.chat = Bucket(CHAT_RATE, CHAT_BURST)
        self.bandwidth = Bucket(BANDWIDTH, BANDWIDTH_BURST)
        self.transfers = {}
        self.last_warn = 0.0

    def touch(self):
        self.last_seen = time.monotonic()

    def ping(self):
        self.send(PING_FRAME)

    def send(self, data):
        """В очередь на отправку, не блокируется. False, если получатель мёртв или не успевает читать."""
        try:
            self.sock.sendall(data)
            return True
        except OSError:
            return False

    def info(self, text, kind="info"):
        self.send(pack_frame({"t": "sys", "kind": kind}, text.encode("utf-8")))

    def close(self, flush=0.0):
        """flush: сколько секунд дать на досылку накопленного (прощальные сообщения, ответы об ошибках)."""
        sock = self.sock
        if flush and hasattr(sock, "flush"):
            try:
                sock.flush(flush)
            except Exception:
                pass
        for method in (lambda: sock.shutdown(socket.SHUT_RDWR), sock.close):
            try:
                method()
            except OSError:
                pass


class ChatServer:
    def __init__(self, host, port, password, open_login=False, ctx=None, cover=0.0):
        if ctx is None:
            raise ValueError("нужен TLS-контекст (см. transport.server_context)")
        self.ctx = ctx
        self.cover = cover  # секунд между фоновыми ячейками, 0 = только выравнивание длины
        self.open_login = open_login  # вход без проверки пароля, шифрование остаётся на клиентах
        self.salt = secrets.token_bytes(SALT_LEN)
        # Пароль дальше не храним: остаётся только ключ для проверки входа.
        _, self.auth_key = derive_keys(password, self.salt)
        self.clients = {}  # canon(ник) -> Client
        self.pending = set()  # соединения, которые ещё не вошли
        self.per_ip = {}
        self.fails = {}
        self.banned = {}
        self.history = deque(maxlen=HISTORY_SIZE)
        self.lock = threading.Lock()
        self.port = port
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind((host, port))
        self.sock.listen(MAX_CLIENTS)

    # ---- рассылка ----

    def broadcast(self, data, skip=None):
        with self.lock:
            targets = [c for c in self.clients.values() if c is not skip]
        for c in targets:
            if not c.send(data):
                c.close()

    def system(self, text, kind="info", skip=None, **extra):
        header = {"t": "sys", "kind": kind, **extra}
        self.broadcast(pack_frame(header, text.encode("utf-8")), skip)

    def user_list(self):
        with self.lock:
            return sorted(c.nick for c in self.clients.values())

    # ---- ники ----

    @staticmethod
    def check_nick(nick):
        if not isinstance(nick, str) or not nick.strip():
            return "Ник не может быть пустым."
        if len(nick) > MAX_NICK_LEN:
            return f"Ник слишком длинный (максимум {MAX_NICK_LEN})."
        if not all(ch.isalnum() or ch in "_-." for ch in nick):
            return "В нике можно только буквы, цифры и _ - ."
        return None

    def is_alive(self, other):
        """Пингуем владельца ника и ждём любой кадр в ответ."""
        before = other.last_seen
        other.ping()
        deadline = time.monotonic() + PROBE_WAIT
        while time.monotonic() < deadline:
            if other.last_seen > before:
                return True
            time.sleep(0.1)
        return False

    def evict(self, other):
        other.evicted = True
        with self.lock:
            if other.nick and self.clients.get(canon(other.nick)) is other:
                del self.clients[canon(other.nick)]
        log(f"[x] {other.nick}: нет ответа, ник освобождён")
        other.close()

    def claim_nick(self, client, nick):
        """None, если ник теперь наш; иначе текст ошибки ('full', если сервер переполнен)."""
        key = canon(nick)
        for _ in range(2):
            with self.lock:
                holder = self.clients.get(key)
                if holder is None:
                    if len(self.clients) >= MAX_CLIENTS:
                        return "full"
                    client.nick = nick
                    self.clients[key] = client
                    self.pending.discard(client)
                    return None
            if self.is_alive(holder):
                return "Этот ник уже занят."
            self.evict(holder)
        return "Этот ник уже занят."

    # ---- защита от подбора пароля и флуда ----

    def admit(self, client):
        ip = client.address[0]
        now = time.monotonic()
        with self.lock:
            until = self.banned.get(ip)
            if until is not None:
                if until > now:
                    return False
                del self.banned[ip]
            if self.per_ip.get(ip, 0) >= MAX_PER_IP or len(self.pending) >= MAX_PENDING:
                return False
            self.per_ip[ip] = self.per_ip.get(ip, 0) + 1
            self.pending.add(client)
        return True

    def auth_failed(self, ip):
        now = time.monotonic()
        with self.lock:
            hits = [t for t in self.fails.get(ip, []) if now - t < AUTH_BAN_SECONDS]
            hits.append(now)
            self.fails[ip] = hits
            banned = len(hits) >= AUTH_FAIL_LIMIT
            if banned:
                self.banned[ip] = now + AUTH_BAN_SECONDS
                del self.fails[ip]
            if len(self.fails) > 5000:  # не даём словарю расти бесконечно
                self.fails = {k: v for k, v in self.fails.items() if now - v[-1] < AUTH_BAN_SECONDS}
        log(f"[!] неверный пароль от {ip}" + (f", IP заблокирован на {AUTH_BAN_SECONDS} с" if banned else ""))

    def throttle(self, client):
        now = time.monotonic()
        if now - client.last_warn > 5:
            client.last_warn = now
            client.info("Слишком часто, подожди секунду.", "error")

    # ---- вход ----

    def handshake(self, client):
        nonce = secrets.token_bytes(16)
        send_frame(client.sock, {"t": "challenge", "salt": self.salt.hex(), "nonce": nonce.hex()})
        for _ in range(MAX_HELLO_TRIES):
            frame = read_frame(client.sock, MAX_PREAUTH_FRAME)
            if frame is None or frame[0].get("t") != "hello":
                return False
            header = frame[0]
            nick, proof = header.get("nick"), header.get("proof")
            if not isinstance(nick, str) or not isinstance(proof, str):
                return False
            # Пароль проверяем раньше всего остального: чужак не узнает ничего про ники.
            expected = auth_proof(self.auth_key, nonce, nick)
            if not self.open_login and not hmac.compare_digest(expected.encode(), proof.encode("utf-8", "replace")):
                self.auth_failed(client.address[0])
                time.sleep(1)
                client.send(pack_frame({"t": "auth_fail"}))
                return False
            client.touch()
            client.connected = time.monotonic()  # на выбор ника даётся ещё HANDSHAKE_TIMEOUT
            error = self.check_nick(nick)
            if error is None:
                error = self.claim_nick(client, nick)
                if error == "full":
                    client.send(pack_frame({"t": "full"}))
                    return False
            if error is None:
                client.send(pack_frame({"t": "hello_ok", "nick": nick, "users": self.user_list()}))
                with self.lock:
                    old_messages = list(self.history)
                for old in old_messages:
                    client.send(old)
                return True
            client.send(pack_frame({"t": "hello_err", "reason": error}))
        return False

    # ---- обработка кадров ----

    def on_message(self, client, header, payload):
        kind = header.get("k") if header.get("k") in ("msg", "me", "flag") else "msg"
        out = {"t": "msg", "k": kind, "from": client.nick, "ts": int(time.time())}
        target_nick = header.get("to")
        if target_nick:
            if not isinstance(target_nick, str):
                return
            with self.lock:
                target = self.clients.get(canon(target_nick))
            if target is None or target is client:
                client.info("Нет такого пользователя.", "error")
                return
            target.send(pack_frame({**out, "pm": 1}, payload))
            return
        if kind != "flag":  # флаги нигде не оседают: ни в истории, ни в логе
            with self.lock:
                self.history.append(pack_frame({**out, "h": 1}, payload))
        self.broadcast(pack_frame(out, payload), skip=client)

    def on_nick(self, client, new):
        old = client.nick
        error = self.check_nick(new)
        if error is None:
            new_key, old_key = canon(new), canon(old)
            with self.lock:
                if self.clients.get(old_key) is not client:
                    return  # нас уже выкинули
                holder = self.clients.get(new_key)
                if holder is not None and holder is not client:
                    error = "Этот ник уже занят."
                else:
                    if new_key != old_key:
                        del self.clients[old_key]
                        self.clients[new_key] = client
                        for other in self.clients.values():
                            for tr in other.transfers.values():
                                for group in (tr["pending"], tr["accepted"]):
                                    if old_key in group:
                                        group.discard(old_key)
                                        group.add(new_key)
                    client.nick = new
        if error:
            client.info(error, "error")
            return
        client.send(pack_frame({"t": "nick_ok", "nick": new}))
        if new != old:
            log(f"[~] {old} теперь {new}")
            self.system(f"{old} теперь известен как {new}.", "rename")

    def send_to(self, keys, data, patient=False):
        with self.lock:
            targets = [self.clients[k] for k in keys if k in self.clients]
        if patient:  # данные файла: даём медленному получателю разгрести очередь, а не рвём ему связь
            deadline = time.monotonic() + 30
            for c in targets:
                while c.sock.backlog() > FILE_QUEUE_SOFT and time.monotonic() < deadline:
                    time.sleep(0.02)
        for c in targets:
            if not c.send(data):
                c.close()

    def finish_offer(self, sender, tid):
        """Все ответили (или время вышло): сообщаем отправителю, сколько человек согласилось."""
        with self.lock:
            tr = sender.transfers.get(tid)
            if tr is None or tr["go"]:
                return
            tr["go"] = True
            accepted = len(tr["accepted"])
            if accepted == 0:
                del sender.transfers[tid]
        sender.send(pack_frame({"t": "fgo", "id": tid, "n": accepted}))

    def forget_receiver(self, key):
        """Получатель ушёл: больше не ждём его ответа."""
        todo = []
        with self.lock:
            for c in self.clients.values():
                for tid, tr in c.transfers.items():
                    tr["pending"].discard(key)
                    tr["accepted"].discard(key)
                    if not tr["go"] and not tr["pending"]:
                        todo.append((c, tid))
        for c, tid in todo:
            self.finish_offer(c, tid)

    def expired_offers(self, client, now):
        with self.lock:
            return [t for t, tr in client.transfers.items() if not tr["go"] and now - tr["t0"] > FILE_OFFER_TIMEOUT]

    def relay_file(self, client, kind, header, payload):
        """Файл уходит только тем, кто его принял. Сначала предложение (fstart), потом ответы получателей."""
        tid = header.get("id")
        if not isinstance(tid, str) or not 0 < len(tid) <= 32:
            return
        if kind == "fstart":
            if len(payload) > MAX_FSTART_PAYLOAD:
                raise ProtocolError("слишком большой заголовок файла")
            with self.lock:
                busy = tid in client.transfers or len(client.transfers) >= MAX_TRANSFERS
                others = set()
                if not busy:
                    others = {k for k, c in self.clients.items() if c is not client}
                    client.transfers[tid] = {
                        "bytes": 0,
                        "pending": set(others),
                        "accepted": set(),
                        "go": False,
                        "t0": time.monotonic(),
                    }
            if busy:
                client.info("Слишком много одновременных передач.", "error")
                return
            self.broadcast(pack_frame({"t": "fstart", "from": client.nick, "id": tid}, payload), skip=client)
            if not others:
                self.finish_offer(client, tid)
            return
        with self.lock:
            tr = client.transfers.get(tid)
            if tr is None:
                return
            if kind == "fchunk":
                if not tr["go"]:
                    return  # данные до разрешения получателей не принимаем
                if len(payload) > MAX_CHUNK_PAYLOAD:
                    raise ProtocolError("слишком большой кусок файла")
                tr["bytes"] += len(payload)
                if tr["bytes"] > MAX_RELAY_BYTES:
                    raise ProtocolError("файл слишком большой")
                receivers = set(tr["accepted"])
            else:  # fend
                del client.transfers[tid]
                receivers = set(tr["accepted"]) if tr["go"] else set()
        if receivers:
            self.send_to(receivers, pack_frame({"t": kind, "from": client.nick, "id": tid}, payload), patient=True)

    def on_file_reply(self, client, kind, header):
        """Получатель принял или отклонил предложенный файл."""
        tid, to = header.get("id"), header.get("to")
        if not isinstance(tid, str) or not isinstance(to, str) or len(tid) > 32:
            return
        key = canon(client.nick)
        with self.lock:
            sender = self.clients.get(canon(to))
            tr = sender.transfers.get(tid) if sender else None
            valid = tr is not None and not tr["go"] and key in tr["pending"]
            done = False
            if valid:
                tr["pending"].discard(key)
                if kind == "faccept":
                    tr["accepted"].add(key)
                done = not tr["pending"]
        if not valid:  # поздно или передача отменена, пусть получатель не ждёт зря
            client.send(pack_frame({"t": "fgone", "id": tid, "from": to}))
            return
        sender.send(pack_frame({"t": "fack", "id": tid, "from": client.nick, "ok": kind == "faccept"}))
        if done:
            self.finish_offer(sender, tid)

    def secure(self, client):
        """TLS-рукопожатие, потом ячейки. Не TLS (сканер, браузер) молча закрываем."""
        tls = client.sock
        try:
            tls.settimeout(HANDSHAKE_TIMEOUT)
            tls.do_handshake()
            tls.settimeout(None)
        except (ssl.SSLError, OSError):
            return False
        client.sock = CellSocket(tls, 0.0)
        return True

    def handle(self, client):
        try:
            if not self.secure(client) or not self.handshake(client):
                return
            client.sock.set_cover(self.cover)  # со входа начинается ровный фоновый поток
            nick = client.nick
            log(f"[+] {nick} подключился ({client.address[0]})")
            self.system(f"{nick} присоединился к чату.", "join", skip=client, nick=nick)
            while True:
                frame = read_frame(client.sock)
                if frame is None:
                    break
                client.touch()
                header, payload = frame
                kind = header.get("t")
                wait = client.bandwidth.delay(len(payload) + 64)
                if wait > 0:
                    time.sleep(min(wait, 5))  # притормаживаем, TCP передаст это отправителю
                if kind == "bye":
                    break
                if kind in ("msg", "nick", "users", "fstart", "faccept", "fdeny") and not client.chat.allow():
                    self.throttle(client)
                    continue
                if kind == "msg":
                    if len(payload) > MAX_MSG_PAYLOAD:
                        raise ProtocolError("сообщение слишком большое")
                    self.on_message(client, header, payload)
                elif kind in FILE_TYPES:
                    self.relay_file(client, kind, header, payload)
                elif kind in REPLY_TYPES:
                    self.on_file_reply(client, kind, header)
                elif kind == "nick":
                    self.on_nick(client, header.get("nick"))
                elif kind == "users":
                    client.info("Онлайн: " + ", ".join(self.user_list()))
        except ProtocolError as exc:
            client.info(f"Ошибка протокола: {exc}", "error")
        except OSError:
            pass
        except Exception as exc:  # чужой кадр не должен ронять поток с трейсбэком
            log(f"[!] ошибка при обработке {client.address[0]}: {type(exc).__name__}: {exc}")
        finally:
            self.remove(client)

    def remove(self, client):
        nick = client.nick
        with self.lock:
            self.pending.discard(client)
            if not client.released:
                client.released = True
                ip = client.address[0]
                left = self.per_ip.get(ip, 1) - 1
                if left > 0:
                    self.per_ip[ip] = left
                else:
                    self.per_ip.pop(ip, None)
            if nick and self.clients.get(canon(nick)) is client:
                del self.clients[canon(nick)]
            else:
                nick = None
        client.close(flush=0.3)
        if nick and not client.evicted:
            self.forget_receiver(canon(nick))
            log(f"[-] {nick} отключился")
            self.system(f"{nick} покинул чат.", "leave", nick=nick)

    def watchdog(self):
        """Раз в PING_INTERVAL пингует вошедших, выкидывает молчунов и тех, кто завис на входе."""
        while True:
            time.sleep(PING_INTERVAL)
            now = time.monotonic()
            with self.lock:
                clients = list(self.clients.values())
                pending = list(self.pending)
            for c in pending:
                if now - c.connected > HANDSHAKE_TIMEOUT:
                    c.close()
            for c in clients:
                for tid in self.expired_offers(c, now):
                    self.finish_offer(c, tid)
                if now - c.last_seen > IDLE_TIMEOUT:
                    log(f"[!] {c.nick}: тишина больше {IDLE_TIMEOUT} с, отключаю")
                    c.close()
                else:
                    c.ping()

    def serve(self):
        threading.Thread(target=self.watchdog, daemon=True).start()
        log(f"Сервер запущен на порту {self.port}. Максимум клиентов: {MAX_CLIENTS}")
        while True:
            try:
                sock, address = self.sock.accept()
            except OSError as exc:  # например, кончились файловые дескрипторы
                log(f"[!] accept: {exc}")
                time.sleep(0.5)
                continue
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
                for name, value in (("TCP_KEEPIDLE", 30), ("TCP_KEEPINTVL", 10), ("TCP_KEEPCNT", 3)):
                    if hasattr(socket, name):
                        sock.setsockopt(socket.IPPROTO_TCP, getattr(socket, name), value)
                tls = self.ctx.wrap_socket(sock, server_side=True, do_handshake_on_connect=False)
            except (OSError, ssl.SSLError):
                sock.close()
                continue
            client = Client(tls, address)
            if not self.admit(client):
                client.close()
                continue
            try:
                threading.Thread(target=self.handle, args=(client,), daemon=True).start()
            except (OSError, RuntimeError):
                self.remove(client)


def load_password(args):
    if args.password_file:
        path = os.path.expanduser(args.password_file)
        if os.stat(path).st_mode & 0o077:
            log(f"[!] Файл {path} доступен другим пользователям, лучше: chmod 600 {path}")
        with open(path, encoding="utf-8") as f:
            return f.read().rstrip("\r\n")
    if os.environ.get("CHAT_PASSWORD"):
        return os.environ["CHAT_PASSWORD"]
    if sys.stdin.isatty():
        return getpass.getpass("Пароль чата: ")
    return ""


def main():
    parser = argparse.ArgumentParser(description="Сервер Console_chat")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("-p", "--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--password-file", help="файл с паролем чата (лучше с правами 600)")
    parser.add_argument("--tls-dir", default=default_tls_dir(), help="где лежит сертификат сервера (создаётся сам)")
    parser.add_argument(
        "--cover", type=float, default=1.0,
        help="раз во сколько секунд слать фоновую ячейку, чтобы нельзя было понять, когда идёт переписка "
             "(по умолчанию 1, около 90 МБ в сутки на клиента, 0 = выключить)",
    )
    parser.add_argument(
        "--no-password",
        action="store_true",
        help="не проверять пароль при входе (как в старых версиях): шифрование остаётся на клиентах",
    )
    parser.add_argument(
        "--allow-weak-password",
        action="store_true",
        help=argparse.SUPPRESS,  # оставлен для совместимости, короткие пароли теперь разрешены всегда
    )
    args = parser.parse_args()
    if args.no_password:
        password = ""
        log("[!] Вход без проверки пароля. Сообщения шифруют клиенты своим паролем, сервер его не знает.")
    else:
        try:
            password = load_password(args)
        except OSError as exc:
            sys.exit(f"Не удалось прочитать файл с паролем: {exc}")
    if not password and not args.no_password:
        sys.exit("Пароль чата не задан: --password-file ФАЙЛ, переменная CHAT_PASSWORD или ввод в терминале.")
    if password and len(password) < MIN_PASSWORD_LEN:
        log(f"[!] Пароль из {len(password)} символов: работает, но подбирается быстро.")
    try:
        crt, key = ensure_cert(args.tls_dir)
        log(f"Отпечаток TLS (SHA-256): {pretty_fp(cert_fingerprint(crt))}")
        ChatServer(
            args.host, args.port, password, open_login=args.no_password,
            ctx=server_context(crt, key), cover=max(args.cover, 0.0),
        ).serve()
    except KeyboardInterrupt:
        log("Сервер остановлен.")
    except OSError as exc:
        log(f"Не удалось запустить сервер: {exc}")


if __name__ == "__main__":
    main()
