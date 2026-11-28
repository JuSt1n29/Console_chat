import argparse
import getpass
import json
import os
import random
import shutil
import signal
import socket
import sys
import threading
import unicodedata
import uuid
from datetime import datetime

from cryptography.fernet import InvalidToken

from protocol import (
    CHUNK_SIZE,
    DEFAULT_PORT,
    MAX_FILE_SIZE,
    MAX_NICK_LEN,
    MAX_TEXT_BYTES,
    SALT_LEN,
    ProtocolError,
    auth_proof,
    derive_keys,
    read_frame,
    send_frame,
)

try:
    import readline
except ImportError:
    readline = None

if os.name == "nt":
    os.system("")

DOWNLOAD_DIR = "downloads"
MAX_INCOMING = 3  # одновременных входящих файлов
MIN_FREE_SPACE = 200 * 1024 * 1024  # не принимаем файл, если после него останется меньше
KEEP_FORMAT = {"\u200c", "\u200d"}  # нужны для склейки эмодзи и в персидском
WINDOWS_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}
USE_COLOR = sys.stdout.isatty()
FAKE_SCREEN = """\
$ python -m pytest -q
.................................................. [ 52%]
............................................... [100%]
97 passed in 6.82s
"""
NICK_COLORS = [31, 32, 33, 34, 35, 36, 91, 92, 93, 94, 95, 96]
print_lock = threading.Lock()


class BossKey(Exception):
    """Ctrl+\\ нажат: переключить режим босса."""


class State:
    stealth = False
    hidden = False
    missed = []


def colors_on():
    return USE_COLOR and not State.stealth


def sym(fancy, plain):
    return plain if State.stealth else fancy


def prompt():
    return "$ " if State.stealth or State.hidden else "> "


def set_title(text):
    if USE_COLOR:
        sys.stdout.write(f"\033]0;{text}\007")
        sys.stdout.flush()


def set_stealth(on):
    State.stealth = on
    set_title("bash" if on else "Console Chat")

HELP = """\
/file <путь> - отправить файл всем
/w <ник> <текст> - личка
/me <текст> - действие, как в IRC
/roll [N] - бросить кубик, по умолчанию d6
/nick <ник> - сменить ник
/users - кто онлайн
/clear - очистить экран
/b - режим босса: экран заменяется фейковым выводом (то же на Ctrl+\\)
/stealth - вкл/выкл скрытный режим: без цветов, значков и писка
/exit - выйти (Ctrl+C и Ctrl+D тоже)
@ник в тексте подсветит сообщение у адресата
//текст - сообщение, которое начинается со слеша"""


def paint(text, code):
    return f"\033[{code}m{text}\033[0m" if colors_on() else text


def nick_color(nick):
    return NICK_COLORS[sum(nick.encode("utf-8")) % len(NICK_COLORS)]


def stamp(ts=None):
    moment = datetime.fromtimestamp(ts) if ts else datetime.now()
    return paint(moment.strftime("%H:%M:%S" if State.stealth else "%H:%M"), 90)


def out(text, bell=False):
    with print_lock:
        if State.hidden:
            State.missed.append(text)
            return
        buf = readline.get_line_buffer() if readline and USE_COLOR else ""
        clear = "\r\033[K" if USE_COLOR else ""
        sound = chr(7) if bell and colors_on() else ""
        sys.stdout.write(f"{clear}{text}{sound}\n")
        if USE_COLOR:
            sys.stdout.write(prompt() + buf)
        sys.stdout.flush()


def human_size(size):
    for unit in ("Б", "КБ", "МБ", "ГБ"):
        if size < 1024 or unit == "ГБ":
            return f"{size:.0f} {unit}" if unit == "Б" else f"{size:.1f} {unit}"
        size /= 1024


def clean(value):
    """Убираем из чужого текста управляющие символы.

    Иначе любой участник мог бы прислать ESC-последовательности: очистить экран,
    нарисовать фальшивые строки от чужого имени, поменять заголовок окна.
    """
    result = []
    for ch in str(value):
        category = unicodedata.category(ch)
        if ch == "\t":
            result.append(" ")
        elif category in ("Cc", "Cs", "Zl", "Zp") or (category == "Cf" and ch not in KEEP_FORMAT):
            continue
        else:
            result.append(ch)
    return "".join(result)


def sanitize_filename(name):
    name = clean(name).replace("\\", "/").split("/")[-1]
    name = "".join("_" if ch in '<>:"|?*' else ch for ch in name).strip(" .")[:100]
    if not name:
        return "file"
    if name.split(".")[0].upper() in WINDOWS_RESERVED:
        name = "_" + name
    return name


def open_unique(name):
    """Создаёт файл в downloads, ничего не перезаписывая (режим "x" не следует за симлинками)."""
    name = sanitize_filename(name)
    os.makedirs(DOWNLOAD_DIR, exist_ok=True)
    base, ext = os.path.splitext(name)
    n = 0
    while True:
        path = os.path.join(DOWNLOAD_DIR, name if n == 0 else f"{base} ({n}){ext}")
        try:
            return path, open(path, "xb")
        except FileExistsError:
            n += 1


class ChatClient:
    def __init__(self, sock, cipher, nick):
        self.sock = sock
        self.cipher = cipher
        self.nick = nick
        self.incoming = {}
        self.send_lock = threading.Lock()
        self.closing = False

    def send(self, header, payload=b""):
        with self.send_lock:
            send_frame(self.sock, header, payload)

    def receive_loop(self):
        try:
            while True:
                frame = read_frame(self.sock)
                if frame is None:
                    break
                self.dispatch(*frame)
        except (ProtocolError, OSError):
            pass
        if self.closing:
            return
        out(paint("[!] Соединение с сервером потеряно.", 91))
        os._exit(1)

    def dispatch(self, header, payload):
        kind = header.get("t")
        if kind == "sys":
            self.on_system(header, payload)
        elif kind == "msg":
            self.on_message(header, payload)
        elif kind == "ping":
            try:
                self.send({"t": "pong"})
            except (OSError, ProtocolError):
                pass
        elif kind == "nick_ok":
            self.nick = clean(header.get("nick", self.nick))
        elif kind in ("fstart", "fchunk", "fend"):
            self.on_file(kind, clean(header.get("from", "?")), clean(header.get("id"))[:32], payload)

    def on_system(self, header, payload):
        text = clean(payload.decode("utf-8", "replace"))
        colors = {"join": 92, "leave": 91, "error": 91, "rename": 93}
        out(f"{stamp()} {paint(sym('•', '-') + ' ' + text, colors.get(header.get('kind'), 90))}")
        if header.get("kind") == "leave":
            self.drop_incoming(clean(header.get("nick")))

    def on_message(self, header, payload):
        sender = clean(header.get("from", "?"))
        try:
            text = clean(self.cipher.decrypt(payload).decode("utf-8"))
        except (InvalidToken, UnicodeDecodeError):
            out(paint(f"[!] Не удалось расшифровать сообщение от {sender}. Пароль точно тот же?", 91))
            return
        who = paint(sender, nick_color(sender))
        when = stamp(header.get("ts"))
        mention = f"@{self.nick}".lower() in text.lower()
        if header.get("pm"):
            out(f"{when} {paint('[лс]', 95)} {who}: {text}", bell=True)
        elif header.get("k") == "me":
            out(f"{when} {paint('*', 93)} {who} {text}", bell=mention)
        elif header.get("h"):
            out(paint(f"{when} {sender}: {text}", 90))
        elif mention:
            out(f"{when} {who}: {paint(text, '1;93')}", bell=True)
        else:
            out(f"{when} {who}: {text}")

    def on_file(self, kind, sender, tid, payload):
        key = (sender, tid)
        try:
            if kind == "fstart":
                if key in self.incoming:
                    return
                if len(self.incoming) >= MAX_INCOMING:
                    out(paint(f"[!] Файл от {sender} отклонён: уже идёт {MAX_INCOMING} передачи.", 91))
                    return
                meta = json.loads(self.cipher.decrypt(payload))
                size = int(meta["size"])
                if not 0 <= size <= MAX_FILE_SIZE:
                    raise ValueError("недопустимый размер файла")
                os.makedirs(DOWNLOAD_DIR, exist_ok=True)
                if shutil.disk_usage(DOWNLOAD_DIR).free < size + MIN_FREE_SPACE:
                    raise ValueError("не хватает места на диске")
                path, fh = open_unique(meta["name"])
                self.incoming[key] = {"from": sender, "path": path, "size": size, "got": 0, "fh": fh}
                who = paint(sender, nick_color(sender))
                out(f"{stamp()} {paint(sym('⇩', '<'), 96)} {who} шлёт {os.path.basename(path)} ({human_size(size)})")
            elif kind == "fchunk" and key in self.incoming:
                state = self.incoming[key]
                data = self.cipher.decrypt(payload)
                state["got"] += len(data)
                if state["got"] > state["size"]:
                    raise ValueError("пришло больше, чем заявлено")
                state["fh"].write(data)
            elif kind == "fend" and key in self.incoming:
                state = self.incoming[key]
                if state["got"] != state["size"]:
                    raise ValueError("файл пришёл не целиком")
                self.incoming.pop(key)
                state["fh"].close()
                out(f"{stamp()} {paint(sym('✔', 'ok'), 92)} Сохранено: {paint(state['path'], 96)}", bell=True)
        except Exception as exc:
            self.drop_incoming(sender, tid)
            out(paint(f"[!] Ошибка приёма файла от {sender}: {clean(exc)}", 91))

    def drop_incoming(self, sender=None, tid=None):
        for key in list(self.incoming):
            state = self.incoming[key]
            if key == (sender, tid) or (tid is None and state["from"] == sender):
                state["fh"].close()
                try:
                    os.remove(state["path"])
                except OSError:
                    pass
                del self.incoming[key]

    def close(self):
        """Сообщаем серверу, что уходим, и закрываем сокет, чтобы ник сразу освободился."""
        if self.closing:
            return
        self.closing = True
        try:
            self.send({"t": "bye"})
        except (OSError, ProtocolError):
            pass
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.sock.close()

    def send_text(self, text, kind="msg", to=None):
        raw = text.encode("utf-8")
        if len(raw) > MAX_TEXT_BYTES:
            raise ProtocolError(
                f"сообщение слишком большое ({human_size(len(raw))}), максимум {human_size(MAX_TEXT_BYTES)}. "
                "Для больших данных используй /file"
            )
        header = {"t": "msg", "k": kind}
        if to:
            header["to"] = to
        self.send(header, self.cipher.encrypt(raw))

    def send_file(self, path):
        path = os.path.expanduser(path.strip().strip('"'))
        if not os.path.isfile(path):
            out(paint(f"[!] Файл не найден: {path}", 91))
            return
        size = os.path.getsize(path)
        if size > MAX_FILE_SIZE:
            out(paint(f"[!] Файл слишком большой, максимум {human_size(MAX_FILE_SIZE)}.", 91))
            return
        name, tid = os.path.basename(path), uuid.uuid4().hex[:16]
        meta = json.dumps({"name": name, "size": size}).encode("utf-8")
        self.send({"t": "fstart", "id": tid}, self.cipher.encrypt(meta))
        sent = 0
        with open(path, "rb") as fh:
            while chunk := fh.read(CHUNK_SIZE):
                self.send({"t": "fchunk", "id": tid}, self.cipher.encrypt(chunk))
                sent += len(chunk)
                if USE_COLOR and size and not State.hidden:
                    with print_lock:
                        sys.stdout.write(f"\r\033[K{name}: {sent * 100 // size}%")
                        sys.stdout.flush()
        self.send({"t": "fend", "id": tid})
        out(f"{stamp()} {paint(sym('⇧', '>'), 96)} {paint(name, 96)} ({human_size(size)}) отправлен")

    def command(self, cmd, arg):
        if cmd == "/help":
            out(HELP)
        elif cmd == "/users":
            self.send({"t": "users"})
        elif cmd == "/clear":
            sys.stdout.write("\033[2J\033[H" if USE_COLOR else "")
        elif cmd in ("/b", "/boss"):
            self.toggle_hidden()
        elif cmd == "/stealth":
            set_stealth(not State.stealth)
        elif cmd == "/file":
            if arg:
                self.send_file(arg)
            else:
                out("Использование: /file <путь>")
        elif cmd == "/nick":
            if arg:
                self.send({"t": "nick", "nick": arg})
            else:
                out("Использование: /nick <ник>")
        elif cmd == "/me":
            if not arg:
                return out("Использование: /me <текст>")
            self.send_text(arg, "me")
            out(f"{stamp()} {paint('*', 93)} {paint(self.nick, nick_color(self.nick))} {arg}")
        elif cmd == "/roll":
            sides = int(arg) if arg.isdigit() and 2 <= int(arg) <= 1000 else 6
            text = f"бросает d{sides} и выбивает {random.randint(1, sides)}"
            self.send_text(text, "me")
            out(f"{stamp()} {paint('*', 93)} {paint(self.nick, nick_color(self.nick))} {text}")
        elif cmd == "/w":
            to, _, text = arg.partition(" ")
            if not to or not text.strip():
                return out("Использование: /w <ник> <текст>")
            self.send_text(text.strip(), to=to)
            out(f"{stamp()} {paint('[лс → ' + to + ']', 95)} {text.strip()}")
        else:
            out(paint(f"[!] Неизвестная команда {cmd}, список: /help", 91))

    def toggle_hidden(self):
        with print_lock:
            if State.hidden:
                State.hidden = False
                sys.stdout.write("\033[3J\033[2J\033[H")
                for text in State.missed:
                    sys.stdout.write(text + "\n")
                State.missed.clear()
            else:
                State.hidden = True
                sys.stdout.write("\033[3J\033[2J\033[H" + FAKE_SCREEN)
            sys.stdout.flush()

    def input_loop(self):
        while True:
            try:
                line = input(prompt() if USE_COLOR else "").strip()
                if not line:
                    continue
                if State.hidden:
                    if line.lower() in ("/b", "/boss"):
                        self.toggle_hidden()
                    else:
                        sys.stdout.write(f"bash: {line.split()[0]}: command not found\n")
                    continue
                if USE_COLOR:
                    sys.stdout.write("\033[F\033[K")
                cmd, _, arg = line.partition(" ")
                if cmd.lower() == "/exit":
                    break
                if line.startswith("/") and not line.startswith("//"):
                    self.command(cmd.lower(), arg.strip())
                else:
                    text = line[1:] if line.startswith("//") else line
                    self.send_text(text)
                    out(f"{stamp()} {paint('Вы', 1)}: {text}")
            except (EOFError, KeyboardInterrupt):
                break
            except BossKey:
                sys.stdout.write("\n")
                self.toggle_hidden()
            except ProtocolError as exc:
                out(paint(f"[!] Не отправлено: {exc}", 91))
            except OSError:
                out(paint("[!] Не удалось отправить, соединение потеряно.", 91))
                break
        self.close()


def connect_and_login(host, port, nick, password):
    try:
        sock = socket.create_connection((host, port), timeout=10)
        sock.settimeout(20)
        frame = read_frame(sock)
        header = frame[0] if frame else {}
        if header.get("t") != "challenge":
            sys.exit("[!] Это не сервер Console_chat (или у него старая версия).")
        salt, nonce = bytes.fromhex(header["salt"]), bytes.fromhex(header["nonce"])
        if len(salt) != SALT_LEN:
            sys.exit("[!] Сервер прислал некорректные данные для входа.")
    except (OSError, ProtocolError, KeyError, ValueError, TypeError) as exc:
        sys.exit(f"[!] Не удалось подключиться к {host}:{port}: {clean(exc)}")
    cipher, auth_key = derive_keys(password, salt)
    try:
        while True:
            if not nick:
                nick = input("Ваш ник: ").strip()
            send_frame(sock, {"t": "hello", "nick": nick, "proof": auth_proof(auth_key, nonce, nick)})
            while True:  # пропускаем всё лишнее, ждём ответ на вход
                frame = read_frame(sock)
                if frame is None:
                    sys.exit("[!] Сервер закрыл соединение.")
                header = frame[0]
                if header.get("t") in ("hello_ok", "hello_err", "full", "auth_fail"):
                    break
            kind = header.get("t")
            if kind == "hello_ok":
                sock.settimeout(None)
                users = [clean(u) for u in header.get("users", []) if isinstance(u, str)]
                return sock, nick, users, cipher
            if kind == "auth_fail":
                sys.exit("[!] Неверный пароль чата.")
            if kind == "full":
                sys.exit("[!] Чат заполнен.")
            print(paint(f"[!] {clean(header.get('reason', 'Ник не принят.'))}", 91))
            nick = None
    except (OSError, ProtocolError) as exc:
        sys.exit(f"[!] Соединение прервано: {clean(exc)}")


def install_signals():
    def boss(signum, frame):
        raise BossKey

    def bye(signum, frame):
        raise SystemExit(0)

    if hasattr(signal, "SIGQUIT"):  # Ctrl+\\ (не на Windows)
        signal.signal(signal.SIGQUIT, boss)
    for name in ("SIGHUP", "SIGTERM"):  # закрыли окно терминала или kill
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), bye)


def main():
    parser = argparse.ArgumentParser(description="Клиент Console_chat")
    parser.add_argument("host", nargs="?")
    parser.add_argument("-p", "--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("-n", "--nick")
    parser.add_argument("-s", "--stealth", action="store_true")
    args = parser.parse_args()
    if args.stealth:
        set_stealth(True)
    else:
        print(paint("═══ Console Chat ═══", 96))
    host = args.host or input("IP сервера: ").strip()
    password = os.environ.get("CHAT_PASSWORD") or getpass.getpass("Пароль чата: ")
    if args.nick and len(args.nick) > MAX_NICK_LEN:
        sys.exit(f"[!] Ник слишком длинный, максимум {MAX_NICK_LEN}.")
    nick = args.nick or input("Ваш ник: ").strip()
    sock, nick, users, cipher = connect_and_login(host, args.port, nick, password)
    client = ChatClient(sock, cipher, nick)
    others = [u for u in users if u != nick]
    if State.stealth:
        print("connected")
    else:
        print(paint(f"[*] Вы вошли как {nick}", 92))
        print(f"[*] Онлайн: {', '.join(others) if others else 'пока никого'}")
        print("[*] /help покажет все команды\n")
    threading.Thread(target=client.receive_loop, daemon=True).start()
    install_signals()
    try:
        client.input_loop()
    except SystemExit:
        client.close()
        raise
    finally:
        client.close()
    if not State.stealth:
        print(paint("Пока!", 90))


if __name__ == "__main__":
    main()
