import argparse
import getpass
import json
import os
import random
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import uuid
from datetime import datetime, timedelta

from cryptography.fernet import InvalidToken

import transport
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

APP_DIR = os.path.dirname(os.path.abspath(__file__))
DOWNLOAD_DIR = os.path.join(APP_DIR, "downloads")  # всегда рядом с клиентом, а не там, откуда запустили
# Что удаляет /nuke yes. Только эти имена, а не вся папка целиком: если клиент лежит
# в домашней папке, остальное твоё останется нетронутым.
NUKE_ITEMS = (
    "client.py", "protocol.py", "transport.py", "server.py", "setup-service.sh", "README.md", "LICENSE",
    "requirements.txt", ".gitignore", "images", "downloads", "__pycache__", ".git", ".venv",
)
MAX_BACKLOG = 100  # сколько сообщений истории держим в памяти до /history
MAX_INCOMING = 3  # одновременных входящих файлов
MAX_OFFERS = 10  # предложений файлов, ожидающих ответа
OFFER_TTL = 60  # через столько секунд неотвеченное предложение устаревает
OFFER_WAIT = 75  # столько отправитель ждёт ответов получателей
MAX_MISSED = 500  # сколько сообщений копим, пока чат спрятан
MIN_FREE_SPACE = 200 * 1024 * 1024  # не принимаем файл, если после него останется меньше
KEEP_FORMAT = {"\u200c", "\u200d"}  # нужны для склейки эмодзи и в персидском
WINDOWS_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}
USE_COLOR = sys.stdout.isatty()
NICK_COLORS = [31, 32, 33, 34, 35, 36, 91, 92, 93, 94, 95, 96]
print_lock = threading.Lock()


class BossKey(Exception):
    """Ctrl+\\ нажат: спрятать чат."""


class State:
    stealth = False
    hidden = False
    missed = []
    hidden_prompt = "$ "
    unknown = staticmethod(lambda cmd: f"bash: {cmd}: command not found")


def colors_on():
    return USE_COLOR and not State.stealth


def sym(fancy, plain):
    return plain if State.stealth else fancy


def prompt():
    if State.hidden:
        return State.hidden_prompt
    return "$ " if State.stealth else "> "


def set_title(text):
    if USE_COLOR:
        sys.stdout.write(f"\033]0;{text}\007")
        sys.stdout.flush()


def set_stealth(on):
    State.stealth = on
    set_title("bash" if on else "Console Chat")

HELP = """\
/file <путь> - предложить файл: каждый сам решает, принимать ли
/accept [N] - принять предложенный файл (/y), /deny [N] - отклонить (/n)
/flag <текст> - отправить флаг: не пишется в историю сервера, без звука
/w <ник> <текст> - личка
/me <текст> - действие, как в IRC
/roll [N] - бросить кубик, по умолчанию d6
/nick <ник> - сменить ник
/users - кто онлайн
/clear - очистить экран
/history - показать прошлые сообщения (сами при входе не показываются)
/panic (/p) - экстренно стереть чат у себя: экран, прокрутку и историю в памяти; другие ничего не видят
/nuke yes - удалить клиент с этого компьютера (папку с файлами чата, downloads, .git) и выйти
/b - спрятать чат и открыть настоящий шелл; в нём работает команда flag <текст>, выход из шелла: exit
Ctrl+C - спрятать чат за экраном "решаю CTF" (5 вариантов), Ctrl+C ещё раз - вернуть
/stealth - вкл/выкл скрытный режим: без цветов, значков и писка
/exit или Ctrl+D - выйти
@ник в тексте подсветит сообщение у адресата
//текст - сообщение, которое начинается со слеша"""


def _hex(n):
    return "".join(random.choice("0123456789abcdef") for _ in range(n))


def _ip():
    return f"10.10.{random.randint(10, 250)}.{random.randint(2, 250)}"


def _addr():
    return f"0x{random.randint(0x7F0000000000, 0x7FFFFFFFFFFF) & ~0xFFF:x}"


def screen_recon():
    ip = _ip()
    return [
        f"$ nmap -sC -sV -p- --min-rate 5000 {ip}",
        f"Starting Nmap 7.94SVN ( https://nmap.org ) at {datetime.now():%Y-%m-%d %H:%M} EET",
        f"Nmap scan report for {ip}",
        "Host is up (0.043s latency).",
        "Not shown: 65532 closed tcp ports (reset)",
        "PORT     STATE SERVICE VERSION",
        "22/tcp   open  ssh     OpenSSH 8.9p1 Ubuntu 3ubuntu0.6 (Ubuntu Linux; protocol 2.0)",
        "80/tcp   open  http    nginx 1.18.0 (Ubuntu)",
        "|_http-title: Dev Portal - Login",
        "| http-robots.txt: 2 disallowed entries",
        "|_/backup /admin",
        "8080/tcp open  http    Werkzeug httpd 2.2.2 (Python 3.10.12)",
        "",
        f"Nmap done: 1 IP address (1 host up) scanned in {random.uniform(20, 60):.2f} seconds",
        "",
        f"$ gobuster dir -u http://{ip} -w /usr/share/wordlists/dirb/common.txt -q",
        "/admin                (Status: 302) [Size: 219] [--> /login]",
        "/backup               (Status: 200) [Size: 1843]",
        "/login                (Status: 200) [Size: 3112]",
        "/robots.txt           (Status: 200) [Size: 41]",
        "/static               (Status: 301) [Size: 169]",
    ], "$ ", lambda cmd: f"bash: {cmd}: command not found"


def screen_pwn():
    host, port = f"chall-{random.randint(1, 9)}.ctf.local", random.randint(30000, 33000)
    libc = _addr()
    return [
        "$ python3 exploit.py REMOTE",
        "[*] '/home/ctf/chall/vuln'",
        "    Arch:     amd64-64-little",
        "    RELRO:    Partial RELRO",
        "    Stack:    No canary found",
        "    NX:       NX enabled",
        "    PIE:      No PIE (0x400000)",
        f"[+] Opening connection to {host} on port {port}: Done",
        f"[*] Leaked puts@GLIBC: {_addr()}",
        f"[*] libc base: {libc}",
        "[*] Loaded 14 cached gadgets for './libc.so.6'",
        "[*] Sending stage 2 (184 bytes)",
        "[*] Switching to interactive mode",
        "$ id",
        "uid=1000(ctf) gid=1000(ctf) groups=1000(ctf)",
    ], "$ ", lambda cmd: f"/bin/sh: 1: {cmd}: not found"


def screen_crack():
    total = 14344385
    done = random.randint(total // 3, total // 2)
    return [
        "$ hashcat -m 0 -a 0 hashes.txt /usr/share/wordlists/rockyou.txt -O",
        "hashcat (v6.2.6) starting",
        "",
        "OpenCL API (OpenCL 3.0 PoCL 4.0) - Platform #1 [The pocl project]",
        "* Device #1: cpu-haswell, 6821/13707 MB (2048 MB allocatable), 8MCU",
        "",
        "Dictionary cache hit:",
        "* Filename..: /usr/share/wordlists/rockyou.txt",
        f"* Passwords.: {total}",
        "",
        "5f4dcc3b5aa765d61d8327deb882cf99:password",
        "e10adc3949ba59abbe56e057f20f883e:123456",
        "",
        "Session..........: hashcat",
        "Status...........: Running",
        "Hash.Mode........: 0 (MD5)",
        "Hash.Target......: hashes.txt",
        f"Speed.#1.........: {random.uniform(900, 1800):.1f} kH/s (0.61ms) @ Accel:256 Loops:1 Thr:1 Vec:8",
        "Recovered........: 2/5 (40.00%) Digests (total), 2/5 (40.00%) Digests (new)",
        f"Progress.........: {done}/{total} ({done * 100 / total:.2f}%)",
        "Candidates.#1....: sunshine22 -> sunny4ever",
    ], "[s]tatus [p]ause [b]ypass [c]heckpoint [f]inish [q]uit => ", lambda cmd: ""


def screen_sqli():
    ip = _ip()
    t = datetime.now()
    ts = lambda n: (t + timedelta(seconds=n)).strftime("[%H:%M:%S]")
    return [
        f'$ sqlmap -u "http://{ip}/item.php?id=1" --batch --dump -T users',
        "        ___",
        "       __H__",
        " ___ ___[']_____ ___ ___  {1.7.11#stable}",
        "|_ -| . [.]     | .'| . |",
        "|___|_  [.]_|_|_|__,|  _|",
        "      |_|V...       |_|   https://sqlmap.org",
        "",
        f"[*] starting @ {t:%H:%M:%S} /{t:%Y-%m-%d}/",
        "",
        f"{ts(0)} [INFO] testing connection to the target URL",
        f"{ts(1)} [INFO] checking if the target is protected by some kind of WAF/IPS",
        f"{ts(2)} [INFO] testing if GET parameter 'id' is dynamic",
        f"{ts(2)} [INFO] GET parameter 'id' appears to be dynamic",
        f"{ts(3)} [INFO] heuristic (basic) test shows that GET parameter 'id' might be injectable (possible DBMS: 'MySQL')",
        f"{ts(5)} [INFO] testing 'AND boolean-based blind - WHERE or HAVING clause'",
        f"{ts(8)} [INFO] GET parameter 'id' appears to be 'AND boolean-based blind - WHERE or HAVING clause' injectable",
        f"{ts(9)} [INFO] the back-end DBMS is MySQL",
        f"{ts(11)} [INFO] fetching entries for table 'users' in database 'ctf'",
        "Database: ctf",
        "Table: users",
        "[3 entries]",
        "+----+----------+----------------------------------+",
        "| id | username | password                         |",
        "+----+----------+----------------------------------+",
        f"| 1  | admin    | {_hex(32)} |",
        f"| 2  | guest    | {_hex(32)} |",
        f"| 3  | dev      | {_hex(32)} |",
        "+----+----------+----------------------------------+",
    ], "$ ", lambda cmd: f"bash: {cmd}: command not found"


def screen_reverse():
    base = 0x401136
    return [
        "$ r2 -A ./crackme",
        "[x] Analyze all flags starting with sym. and entry0 (aa)",
        "[x] Analyze function calls (aac)",
        "[x] Analyze len bytes of instructions for references (aar)",
        "[x] Check for classes",
        "[x] Type matching analysis for all functions (aaft)",
        "[0x00401060]> afl",
        "0x00401060    1 42           entry0",
        "0x00401030    1 6            sym.imp.strcmp",
        "0x00401040    1 6            sym.imp.puts",
        f"0x{base:08x}    4 97           main",
        "[0x00401060]> pdf @ main",
        "            ; DATA XREF from entry0 @ 0x401075",
        "┌ 97: int main (int argc, char **argv, char **envp);",
        "│           ; var char *s2 @ rbp-0x20",
        f"│           0x{base:08x}      55             push rbp",
        f"│           0x{base + 1:08x}      4889e5         mov rbp, rsp",
        f"│           0x{base + 4:08x}      4883ec20       sub rsp, 0x20",
        f"│           0x{base + 8:08x}      488d3dd90e00.  lea rdi, str.Enter_password:",
        f"│           0x{base + 15:08x}      e8f4feffff     call sym.imp.puts",
        f"│           0x{base + 30:08x}      488d35cf0e00.  lea rsi, str.s3cr3t_k3y",
        f"│           0x{base + 37:08x}      e8f8feffff     call sym.imp.strcmp",
        f"│           0x{base + 42:08x}      85c0           test eax, eax",
        f"│       ┌─< 0x{base + 44:08x}      7511           jne 0x{base + 63:x}",
    ], f"[0x{base:08x}]> ", lambda cmd: f"Invalid command '{cmd}'"


SCREENS = [screen_recon, screen_pwn, screen_crack, screen_sqli, screen_reverse]
_last_screen = [None]


def pick_screen():
    """Случайный из 5 экранов, но не тот же, что в прошлый раз."""
    choices = [s for s in SCREENS if s is not _last_screen[0]]
    _last_screen[0] = random.choice(choices)
    return _last_screen[0]()


def play_screen(lines):
    """Печатает экран как живой вывод: команды набираются, вывод идёт с паузами."""
    index = 0
    try:
        for index, line in enumerate(lines):
            if line.startswith("$ ") or "]> " in line[:20]:
                for ch in line:
                    sys.stdout.write(ch)
                    sys.stdout.flush()
                    time.sleep(random.uniform(0.01, 0.045))
                time.sleep(0.25)
                sys.stdout.write("\n")
            else:
                sys.stdout.write(line + "\n")
                time.sleep(random.choice((0.01, 0.02, 0.04, 0.04, 0.12, 0.3)))
            sys.stdout.flush()
    except KeyboardInterrupt:  # Ctrl+C во время показа: дорисовываем остальное сразу
        sys.stdout.write("\n".join(lines[index + 1:]) + "\n")
        sys.stdout.flush()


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
            if len(State.missed) < MAX_MISSED:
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


class FlagBridge:
    """Команда `flag <текст>` для шелла из /b: отправляет флаг в чат, не вылезая из шелла.

    Работает через unix-сокет в приватной временной папке (права 700), так что
    писать в чат через него может только твой же шелл.
    """

    SHIM = """#!{python}
import os, socket, sys
text = (" ".join(sys.argv[1:]) if len(sys.argv) > 1 else sys.stdin.read()).strip()
if not text:
    sys.exit("usage: flag <text>   or   echo <text> | flag")
s = socket.socket(socket.AF_UNIX)
try:
    s.connect(os.environ["CHATFLAG_SOCK"])
except (KeyError, OSError):
    sys.exit("flag: chat is not running")
s.sendall(text.encode())
s.shutdown(socket.SHUT_WR)
print(s.recv(300).decode() or "sent")
"""

    def __init__(self, client):
        self.client = client
        self.dir = tempfile.mkdtemp(prefix="cc-")
        self.bindir = os.path.join(self.dir, "bin")
        os.mkdir(self.bindir)
        shim = os.path.join(self.bindir, "flag")
        python = sys.executable if " " not in sys.executable else "/usr/bin/env python3"
        with open(shim, "w", encoding="utf-8") as fh:
            fh.write(self.SHIM.format(python=python))
        os.chmod(shim, 0o700)
        self.path = os.path.join(self.dir, "s")
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.bind(self.path)
        self.sock.listen(4)
        threading.Thread(target=self.serve, daemon=True).start()

    def env(self, env):
        return {"CHATFLAG_SOCK": self.path, "PATH": self.bindir + os.pathsep + env.get("PATH", "")}

    def serve(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            with conn:
                conn.settimeout(5)
                try:
                    data = b""
                    while len(data) < 65536:
                        chunk = conn.recv(4096)
                        if not chunk:
                            break
                        data += chunk
                    text = data.decode("utf-8", "replace").strip()
                    self.client.send_text(text, "flag")
                    out(f"{stamp()} {paint('[flag →]', 93)} {paint(clean(text), 93)}")
                    conn.sendall(b"sent")
                except (OSError, ProtocolError) as exc:
                    try:
                        conn.sendall(f"error: {exc}".encode())
                    except OSError:
                        pass

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass
        shutil.rmtree(self.dir, ignore_errors=True)


class ChatClient:
    def __init__(self, sock, cipher, nick):
        self.sock = sock
        self.cipher = cipher
        self.nick = nick
        self.incoming = {}  # (отправитель, id) -> принимаемый файл
        self.backlog = []  # история сервера при входе: молчим, пока человек не введёт /history
        self.replaying = False
        self.offers = {}  # N -> предложение файла, на которое ещё не ответили
        self.offer_seq = 0
        self.waiting = {}  # id -> ожидание ответов получателей (когда отправляем мы)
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
        elif kind in ("fstart", "fchunk", "fend", "fgo", "fack", "fgone"):
            sender, tid = clean(header.get("from", "?")), clean(header.get("id"))[:32]
            if kind == "fstart":
                self.on_offer(sender, tid, payload)
            elif kind in ("fchunk", "fend"):
                self.on_file(kind, sender, tid, payload)
            elif kind == "fgo":
                wait = self.waiting.get(tid)
                if wait is not None:
                    wait["n"] = header.get("n") if isinstance(header.get("n"), int) else 0
                    wait["event"].set()
            elif kind == "fack":
                verdict = paint("принял", 92) if header.get("ok") else paint("отклонил", 91)
                out(f"{stamp()} {paint(sym('⇧', '>'), 96)} {paint(sender, nick_color(sender))} {verdict} файл")
            elif kind == "fgone":
                self.offers = {n: o for n, o in self.offers.items() if (o["from"], o["tid"]) != (sender, tid)}
                if (sender, tid) in self.incoming:
                    self.drop_incoming(sender, tid)
                    out(paint(f"[!] {sender} отменил передачу файла.", 91))

    def on_system(self, header, payload):
        text = clean(payload.decode("utf-8", "replace"))
        colors = {"join": 92, "leave": 91, "error": 91, "rename": 93}
        out(f"{stamp()} {paint(sym('•', '-') + ' ' + text, colors.get(header.get('kind'), 90))}")
        if header.get("kind") == "leave":
            gone = clean(header.get("nick"))
            self.drop_incoming(gone)
            self.offers = {n: o for n, o in self.offers.items() if o["from"] != gone}

    def on_message(self, header, payload):
        if header.get("h") and not self.replaying:  # прошлые сообщения не показываем сами
            if len(self.backlog) < MAX_BACKLOG:
                self.backlog.append((header, payload))
            return
        sender = clean(header.get("from", "?"))
        try:
            text = clean(self.cipher.decrypt(payload).decode("utf-8"))
        except (InvalidToken, UnicodeDecodeError):
            out(paint(f"[!] Не удалось расшифровать сообщение от {sender}. Пароль точно тот же?", 91))
            return
        who = paint(sender, nick_color(sender))
        when = stamp(header.get("ts"))
        mention = f"@{self.nick}".lower() in text.lower()
        if header.get("k") == "flag":
            out(f"{when} {paint('[flag]', 93)} {who}: {paint(text, 93)}")
        elif header.get("pm"):
            out(f"{when} {paint('[лс]', 95)} {who}: {text}", bell=True)
        elif header.get("k") == "me":
            out(f"{when} {paint('*', 93)} {who} {text}", bell=mention)
        elif header.get("h"):
            out(paint(f"{when} {sender}: {text}", 90))
        elif mention:
            out(f"{when} {who}: {paint(text, '1;93')}", bell=True)
        else:
            out(f"{when} {who}: {text}")

    def show_history(self):
        """/history: показать прошлые сообщения, которые сервер прислал при входе."""
        if not self.backlog:
            out(paint("История пуста.", 90))
            return
        self.replaying = True
        try:
            out(paint("── прошлые сообщения ──", 90))
            for header, payload in list(self.backlog):
                self.on_message(header, payload)
            out(paint("───────────────────────", 90))
        finally:
            self.replaying = False

    def panic(self):
        """/panic: экстренно стереть чат у себя (у остальных ничего не меняется)."""
        with print_lock:
            State.missed.clear()
            sys.stdout.write("\033[3J\033[2J\033[H")  # экран и прокрутка терминала
            sys.stdout.flush()
        self.backlog.clear()
        self.offers.clear()
        if readline is not None:
            try:
                readline.clear_history()  # то, что ты набирал, тоже
            except Exception:
                pass

    def nuke(self, arg):
        """/nuke yes: выйти из чата и удалить клиент с этого компьютера."""
        if arg.strip().lower() != "yes":
            out(paint("[!] /nuke удалит клиент, downloads/, .git, .venv из папки чата и список известных серверов и закроет его. "
                      "Если уверен: /nuke yes", 91))
            return
        self.close()
        sys.stdout.write("\033[3J\033[2J\033[H")
        sys.stdout.flush()
        for state in list(self.incoming.values()):
            try:
                state["fh"].close()
            except OSError:
                pass
        for name in NUKE_ITEMS:
            path = os.path.join(APP_DIR, name)
            try:
                if os.path.isdir(path) and not os.path.islink(path):
                    shutil.rmtree(path, ignore_errors=True)
                elif os.path.lexists(path):
                    os.remove(path)
            except OSError:
                pass
        try:
            os.remove(transport.KNOWN_HOSTS)  # список серверов, к которым ты подключался
        except OSError:
            pass
        try:
            os.rmdir(APP_DIR)  # удалится, только если пуста
        except OSError:
            pass
        if readline is not None:
            try:
                readline.clear_history()
            except Exception:
                pass
        os._exit(0)

    def on_offer(self, sender, tid, payload):
        """Кто-то хочет прислать файл. Ничего не пишем на диск, пока человек не согласится."""
        now = time.monotonic()
        self.offers = {n: o for n, o in self.offers.items() if now - o["time"] < OFFER_TTL}
        if len(self.offers) >= MAX_OFFERS:
            return
        try:
            meta = json.loads(self.cipher.decrypt(payload))
            size = int(meta["size"])
            name = sanitize_filename(meta["name"])
            if not 0 <= size <= MAX_FILE_SIZE:
                raise ValueError("size")
        except Exception:
            out(paint(f"[!] {sender} прислал некорректное предложение файла.", 91))
            return
        self.offer_seq += 1
        n = self.offer_seq
        self.offers[n] = {"from": sender, "tid": tid, "name": name, "size": size, "time": now}
        who = paint(sender, nick_color(sender))
        out(
            f"{stamp()} {paint(sym('⇩', '<'), 96)} {who} хочет отправить файл {paint(name, 96)} ({human_size(size)}). "
            f"{paint(f'/accept {n}', 92)} принять, {paint(f'/deny {n}', 91)} отклонить",
            bell=True,
        )

    def take_offer(self, arg, command):
        now = time.monotonic()
        self.offers = {n: o for n, o in self.offers.items() if now - o["time"] < OFFER_TTL}
        if not self.offers:
            out(paint("[!] Нет предложений файлов (или они устарели).", 91))
            return None
        if arg.isdigit():
            n = int(arg)
        elif len(self.offers) == 1:
            n = next(iter(self.offers))
        else:
            out(paint(f"[!] Предложений несколько, укажи номер: {command} N. Ждут: {', '.join(map(str, self.offers))}", 91))
            return None
        offer = self.offers.pop(n, None)
        if offer is None:
            out(paint(f"[!] Нет предложения №{n}.", 91))
        return offer

    def accept(self, arg):
        offer = self.take_offer(arg, "/accept")
        if offer is None:
            return
        sender, tid = offer["from"], offer["tid"]
        try:
            if len(self.incoming) >= MAX_INCOMING:
                raise ValueError(f"уже принимается {MAX_INCOMING} файла")
            os.makedirs(DOWNLOAD_DIR, exist_ok=True)
            if shutil.disk_usage(DOWNLOAD_DIR).free < offer["size"] + MIN_FREE_SPACE:
                raise ValueError("не хватает места на диске")
            path, fh = open_unique(offer["name"])
        except (OSError, ValueError) as exc:
            out(paint(f"[!] Не могу принять файл: {clean(exc)}", 91))
            self.send({"t": "fdeny", "to": sender, "id": tid})
            return
        self.incoming[(sender, tid)] = {"from": sender, "path": path, "size": offer["size"], "got": 0, "fh": fh}
        self.send({"t": "faccept", "to": sender, "id": tid})
        out(f"{stamp()} {paint(sym('⇩', '<'), 96)} Принято, жду {paint(os.path.basename(path), 96)} от {sender}")

    def deny(self, arg):
        offer = self.take_offer(arg, "/deny")
        if offer is None:
            return
        self.send({"t": "fdeny", "to": offer["from"], "id": offer["tid"]})
        out(f"{stamp()} Отклонено: {offer['name']} от {offer['from']}")

    def on_file(self, kind, sender, tid, payload):
        """Данные файла: приходят только если мы приняли предложение."""
        key = (sender, tid)
        state = self.incoming.get(key)
        if state is None:
            return
        try:
            if kind == "fchunk":
                data = self.cipher.decrypt(payload)
                state["got"] += len(data)
                if state["got"] > state["size"]:
                    raise ValueError("пришло больше, чем заявлено")
                state["fh"].write(data)
            else:  # fend
                if state["got"] != state["size"]:
                    raise ValueError("файл пришёл не целиком")
                del self.incoming[key]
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
            if hasattr(self.sock, "flush"):
                self.sock.flush(1.5)  # прощание должно уйти, не дожидаясь такта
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
        wait = self.waiting[tid] = {"event": threading.Event(), "n": None}
        done = False
        try:
            self.send({"t": "fstart", "id": tid}, self.cipher.encrypt(meta))
            out(f"{stamp()} {paint(sym('⇧', '>'), 96)} Жду, кто согласится принять {paint(name, 96)} ({human_size(size)})...")
            if not wait["event"].wait(OFFER_WAIT):
                out(paint("[!] Никто не ответил, файл не отправлен.", 91))
                return
            if not wait["n"]:
                out(paint("[!] Никто не принял файл.", 91))
                done = True
                return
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
            done = True
            out(f"{stamp()} {paint(sym('⇧', '>'), 96)} {paint(name, 96)} ({human_size(size)}) отправлен ({wait['n']} чел.)")
        finally:
            self.waiting.pop(tid, None)
            if not done:  # отказались, оборвали или не дождались: закрываем передачу на сервере
                try:
                    self.send({"t": "fend", "id": tid})
                except (OSError, ProtocolError):
                    pass

    def command(self, cmd, arg):
        if cmd == "/help":
            out(HELP)
        elif cmd == "/users":
            self.send({"t": "users"})
        elif cmd == "/clear":
            sys.stdout.write("\033[2J\033[H" if USE_COLOR else "")
        elif cmd in ("/b", "/boss"):
            self.run_shell()
        elif cmd == "/stealth":
            set_stealth(not State.stealth)
        elif cmd == "/history":
            self.show_history()
        elif cmd in ("/panic", "/p"):
            self.panic()
        elif cmd == "/nuke":
            self.nuke(arg)
        elif cmd in ("/accept", "/y"):
            self.accept(arg)
        elif cmd in ("/deny", "/n"):
            self.deny(arg)
        elif cmd == "/flag":
            if not arg:
                return out("Использование: /flag <текст>")
            self.send_text(arg, "flag")
            out(f"{stamp()} {paint('[flag →]', 93)} {paint(arg, 93)}")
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
        """Ctrl+C: спрятать чат за экраном "решаю CTF" или вернуть его."""
        if State.hidden:
            with print_lock:
                State.hidden = False
                sys.stdout.write("\033[3J\033[2J\033[H")
                for text in State.missed:
                    sys.stdout.write(text + "\n")
                State.missed.clear()
                sys.stdout.flush()
            return
        lines, State.hidden_prompt, State.unknown = pick_screen()
        with print_lock:
            State.hidden = True  # с этого момента out() ничего не печатает, только копит
            sys.stdout.write("\033[3J\033[2J\033[H")
            sys.stdout.flush()
        play_screen(lines)

    def run_shell(self):
        """/b: чат спрятан, открыт настоящий шелл. Выйдешь из него командой exit, и чат вернётся."""
        if os.name == "nt":
            shell = os.environ.get("COMSPEC", "cmd.exe")
        else:
            shell = os.environ.get("SHELL") or shutil.which("bash") or "/bin/sh"
        env, bridge = dict(os.environ), None
        if os.name != "nt":
            try:
                bridge = FlagBridge(self)
                env.update(bridge.env(env))
            except OSError:
                bridge = None
        State.hidden_prompt = "$ "
        with print_lock:
            State.hidden = True
            sys.stdout.write("\033[3J\033[2J\033[H")
            sys.stdout.flush()
        saved = {}
        for name in ("SIGINT", "SIGQUIT"):  # Ctrl+C и Ctrl+\\ должны достаться шеллу, а не нам
            if hasattr(signal, name):
                saved[name] = signal.signal(getattr(signal, name), lambda *args: None)
        try:
            subprocess.call([shell], env=env)
        except OSError as exc:
            State.missed.append(paint(f"[!] Не удалось запустить {shell}: {clean(exc)}", 91))
        finally:
            for name, handler in saved.items():
                signal.signal(getattr(signal, name), handler)
            if bridge:
                bridge.close()
            self.toggle_hidden()

    def input_loop(self):
        while True:
            try:
                line = input(prompt() if USE_COLOR else "").strip()
                if not line:
                    continue
                cmd, _, arg = line.partition(" ")
                if cmd.lower() == "/exit":
                    break
                if State.hidden:
                    if cmd.lower() in ("/b", "/boss"):
                        self.toggle_hidden()
                    elif cmd.lower() in ("/panic", "/p"):
                        self.panic()
                    elif cmd.lower() == "/nuke":
                        self.nuke(arg)
                    else:
                        reply = State.unknown(cmd)
                        if reply:
                            sys.stdout.write(reply + "\n")
                    continue
                if USE_COLOR:
                    sys.stdout.write("\033[F\033[K")
                if line.startswith("/") and not line.startswith("//"):
                    self.command(cmd.lower(), arg.strip())
                else:
                    text = line[1:] if line.startswith("//") else line
                    self.send_text(text)
                    out(f"{stamp()} {paint('Вы', 1)}: {text}")
            except EOFError:  # Ctrl+D
                break
            except (KeyboardInterrupt, BossKey):  # Ctrl+C или Ctrl+\\
                sys.stdout.write("\n")
                self.toggle_hidden()
            except ProtocolError as exc:
                out(paint(f"[!] Не отправлено: {exc}", 91))
            except OSError:
                out(paint("[!] Не удалось отправить, соединение потеряно.", 91))
                break
        self.close()


def connect_and_login(host, port, nick, password, cover=1.0, trust_new=False):
    try:
        sock = transport.connect(host, port, trust_new=trust_new)
        sock.settimeout(20)
        frame = read_frame(sock)
        header = frame[0] if frame else {}
        if header.get("t") != "challenge":
            sys.exit("[!] Это не сервер Console_chat (или у него старая версия).")
        salt, nonce = bytes.fromhex(header["salt"]), bytes.fromhex(header["nonce"])
        if len(salt) != SALT_LEN:
            sys.exit("[!] Сервер прислал некорректные данные для входа.")
    except transport.TrustError as exc:
        sys.exit(f"[!] {clean(exc)}")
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
                sock.set_cover(cover)  # со входа идёт ровный фоновый поток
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
    parser.add_argument(
        "--cover", type=float, default=1.0,
        help="раз во сколько секунд слать фоновую ячейку, чтобы по трафику нельзя было понять, когда ты пишешь "
             "(по умолчанию 1, около 90 МБ в сутки, 0 = выключить)",
    )
    parser.add_argument("--trust-new", action="store_true", help="запомнить отпечаток нового сервера без вопроса")
    args = parser.parse_args()
    if args.stealth:
        set_stealth(True)
    else:
        print(paint("═══ Console Chat ═══", 96))
    host = args.host or input("IP сервера: ").strip()
    password = os.environ.get("CHAT_PASSWORD") or getpass.getpass("Пароль чата: ")
    if args.nick and len(args.nick) > MAX_NICK_LEN:
        sys.exit(f"[!] Ник слишком длинный, максимум {MAX_NICK_LEN}.")
    try:
        nick = args.nick or input("Ваш ник: ").strip()
        sock, nick, users, cipher = connect_and_login(host, args.port, nick, password, max(args.cover, 0.0), args.trust_new)
    except KeyboardInterrupt:
        sys.exit(1)
    client = ChatClient(sock, cipher, nick)
    others = [u for u in users if u != nick]
    if State.stealth:
        print("connected")
    else:
        print(paint(f"[*] Вы вошли как {nick}", 92))
        print(f"[*] Онлайн: {', '.join(others) if others else 'пока никого'}")
        print("[*] /help покажет все команды, /history - прошлые сообщения. Ctrl+C прячет чат, Ctrl+D выходит\n")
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
