import argparse
import socket
import threading
import time
from collections import deque
from datetime import datetime

from protocol import (
    DEFAULT_PORT,
    HISTORY_SIZE,
    IDLE_TIMEOUT,
    MAX_NICK_LEN,
    PING_INTERVAL,
    PROBE_WAIT,
    ProtocolError,
    pack_frame,
    read_frame,
    send_frame,
)

MAX_CLIENTS = 25
FILE_TYPES = {"fstart", "fchunk", "fend"}
PING_FRAME = pack_frame({"t": "ping"})


def log(text):
    print(f"{datetime.now():%H:%M:%S} {text}", flush=True)


class Client:
    def __init__(self, sock, address):
        self.sock = sock
        self.address = address
        self.nick = None
        self.lock = threading.Lock()
        self.last_seen = time.monotonic()
        self.evicted = False

    def touch(self):
        self.last_seen = time.monotonic()

    def ping(self):
        """Не блокируемся на зависшем клиенте: если сокет занят, пропускаем этот раунд."""
        if not self.lock.acquire(blocking=False):
            return
        try:
            data = PING_FRAME
            sent = self.sock.send(data, getattr(socket, "MSG_DONTWAIT", 0))
            if sent < len(data):
                self.sock.sendall(data[sent:])
        except (BlockingIOError, InterruptedError):
            pass
        except OSError:
            pass
        finally:
            self.lock.release()

    def send(self, data):
        with self.lock:
            try:
                self.sock.sendall(data)
                return True
            except OSError:
                return False

    def info(self, text, kind="info"):
        self.send(pack_frame({"t": "sys", "kind": kind}, text.encode("utf-8")))

    def close(self):
        # shutdown будит поток, который висит в recv() на этом сокете
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


class ChatServer:
    def __init__(self, host, port):
        self.clients = {}
        self.history = deque(maxlen=HISTORY_SIZE)
        self.lock = threading.Lock()
        self.port = port
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind((host, port))
        self.sock.listen(MAX_CLIENTS)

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
            return sorted(self.clients)

    @staticmethod
    def check_nick(nick):
        if not isinstance(nick, str) or not nick.strip():
            return "Ник не может быть пустым."
        if len(nick) > MAX_NICK_LEN:
            return f"Ник слишком длинный (максимум {MAX_NICK_LEN})."
        if any(ch.isspace() or not ch.isprintable() for ch in nick):
            return "В нике нельзя пробелы и странные символы."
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
            if other.nick and self.clients.get(other.nick) is other:
                del self.clients[other.nick]
        log(f"[x] {other.nick}: нет ответа, ник освобождён")
        other.close()

    def claim_nick(self, client, nick):
        """None, если ник занят за client, иначе текст ошибки. Для переполнения вернёт 'full'."""
        for _ in range(2):
            with self.lock:
                holder = self.clients.get(nick)
                if holder is None:
                    if len(self.clients) >= MAX_CLIENTS:
                        return "full"
                    client.nick = nick
                    self.clients[nick] = client
                    return None
            if self.is_alive(holder):
                return "Этот ник уже занят."
            self.evict(holder)
        return "Этот ник уже занят."

    def handshake(self, client):
        while True:
            frame = read_frame(client.sock)
            if frame is None or frame[0].get("t") != "hello":
                return False
            client.touch()
            nick = frame[0].get("nick")
            error = self.check_nick(nick)
            if error is None:
                error = self.claim_nick(client, nick)
                if error == "full":
                    send_frame(client.sock, {"t": "full"})
                    return False
            if error is None:
                client.send(pack_frame({"t": "hello_ok", "nick": nick, "users": self.user_list()}))
                for old in list(self.history):
                    client.send(old)
                return True
            client.send(pack_frame({"t": "hello_err", "reason": error}))

    def on_message(self, client, header, payload):
        kind = header.get("k") if header.get("k") in ("msg", "me") else "msg"
        out = {"t": "msg", "k": kind, "from": client.nick, "ts": int(time.time())}
        target_nick = header.get("to")
        if target_nick:
            with self.lock:
                target = self.clients.get(target_nick)
            if target is None or target is client:
                client.info(f"Нет такого пользователя: {target_nick}", "error")
                return
            target.send(pack_frame({**out, "pm": 1}, payload))
            return
        self.history.append(pack_frame({**out, "h": 1}, payload))
        self.broadcast(pack_frame(out, payload), skip=client)

    def on_nick(self, client, new):
        old = client.nick
        error = self.check_nick(new)
        with self.lock:
            if error is None and new != old:
                if new in self.clients:
                    error = "Этот ник уже занят."
                else:
                    del self.clients[old]
                    client.nick = new
                    self.clients[new] = client
        if error:
            client.info(error, "error")
            return
        client.send(pack_frame({"t": "nick_ok", "nick": new}))
        if new != old:
            log(f"[~] {old} теперь {new}")
            self.system(f"{old} теперь известен как {new}.", "rename")

    def handle(self, client):
        try:
            if not self.handshake(client):
                return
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
                if kind == "bye":
                    break
                if kind == "msg":
                    self.on_message(client, header, payload)
                elif kind in FILE_TYPES:
                    transfer_id = str(header.get("id", ""))[:32]
                    if transfer_id:
                        out = {"t": kind, "from": client.nick, "id": transfer_id}
                        self.broadcast(pack_frame(out, payload), skip=client)
                elif kind == "nick":
                    self.on_nick(client, header.get("nick"))
                elif kind == "users":
                    client.info("Онлайн: " + ", ".join(self.user_list()))
        except ProtocolError as exc:
            client.info(f"Ошибка протокола: {exc}", "error")
        except OSError:
            pass
        finally:
            self.remove(client)

    def remove(self, client):
        nick = client.nick
        with self.lock:
            if nick and self.clients.get(nick) is client:
                del self.clients[nick]
            else:
                nick = None
        client.close()
        if nick and not client.evicted:
            log(f"[-] {nick} отключился")
            self.system(f"{nick} покинул чат.", "leave", nick=nick)

    def watchdog(self):
        """Раз в PING_INTERVAL пингует всех и выкидывает тех, кто молчит дольше IDLE_TIMEOUT."""
        while True:
            time.sleep(PING_INTERVAL)
            now = time.monotonic()
            with self.lock:
                clients = list(self.clients.values())
            for c in clients:
                if now - c.last_seen > IDLE_TIMEOUT:
                    log(f"[!] {c.nick}: тишина больше {IDLE_TIMEOUT} с, отключаю")
                    c.close()
                else:
                    c.ping()

    def serve(self):
        threading.Thread(target=self.watchdog, daemon=True).start()
        log(f"Сервер запущен на порту {self.port}. Максимум клиентов: {MAX_CLIENTS}")
        while True:
            sock, address = self.sock.accept()
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            for name, value in (("TCP_KEEPIDLE", 30), ("TCP_KEEPINTVL", 10), ("TCP_KEEPCNT", 3)):
                if hasattr(socket, name):
                    sock.setsockopt(socket.IPPROTO_TCP, getattr(socket, name), value)
            client = Client(sock, address)
            threading.Thread(target=self.handle, args=(client,), daemon=True).start()


def main():
    parser = argparse.ArgumentParser(description="Сервер Console_chat")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("-p", "--port", type=int, default=DEFAULT_PORT)
    args = parser.parse_args()
    try:
        ChatServer(args.host, args.port).serve()
    except KeyboardInterrupt:
        log("Сервер остановлен.")
    except OSError as exc:
        log(f"Не удалось запустить сервер: {exc}")


if __name__ == "__main__":
    main()
