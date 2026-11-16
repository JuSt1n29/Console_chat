import argparse
import socket
import threading
import time
from collections import deque
from datetime import datetime

from protocol import (
    DEFAULT_PORT,
    HISTORY_SIZE,
    MAX_NICK_LEN,
    ProtocolError,
    pack_frame,
    read_frame,
    send_frame,
)

MAX_CLIENTS = 25
FILE_TYPES = {"fstart", "fchunk", "fend"}


def log(text):
    print(f"{datetime.now():%H:%M:%S} {text}", flush=True)


class Client:
    def __init__(self, sock, address):
        self.sock = sock
        self.address = address
        self.nick = None
        self.lock = threading.Lock()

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

    def handshake(self, client):
        while True:
            frame = read_frame(client.sock)
            if frame is None or frame[0].get("t") != "hello":
                return False
            nick = frame[0].get("nick")
            error = self.check_nick(nick)
            if error is None:
                with self.lock:
                    if len(self.clients) >= MAX_CLIENTS:
                        send_frame(client.sock, {"t": "full"})
                        return False
                    if nick in self.clients:
                        error = "Этот ник уже занят."
                    else:
                        client.nick = nick
                        self.clients[nick] = client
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
                header, payload = frame
                kind = header.get("t")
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
        except (ProtocolError, OSError):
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
        if nick:
            log(f"[-] {nick} отключился")
            self.system(f"{nick} покинул чат.", "leave", nick=nick)

    def serve(self):
        log(f"Сервер запущен на порту {self.port}. Максимум клиентов: {MAX_CLIENTS}")
        while True:
            sock, address = self.sock.accept()
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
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
