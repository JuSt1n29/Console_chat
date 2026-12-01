# Console_chat

![logo](images/5BEF9730-C540-43A6-BF39-1342B8281EF5.png)

A chat that lives in your terminal. One server, as many clients as you want, no accounts, no websites. Start the server, send your friends the IP, and you're talking.

Messages and files are encrypted with a shared password, so the server only sees random bytes.

## What it can do

* group chat with colored nicks and timestamps
* private messages: `/w Bob hey`
* IRC-style actions: `/me is typing furiously`
* dice: `/roll` or `/roll 20`
* file transfer up to 500 MB, and every recipient decides whether to take it: `/file ~/cat.png`
* change your nick on the fly: `/nick`
* `@nick` in a message highlights it and beeps for that person
* new users see the last 30 messages when they join
* incoming messages never mess up the line you're typing
* stealth mode, see below

## Quick start

You need Python 3.8+ and one package:

```bash
pip install -r requirements.txt
```

Server. It needs the chat password (at least 10 characters), otherwise it won't start. Put it in a file only you can read:

```bash
echo 'your long chat password' > ~/.chat_password && chmod 600 ~/.chat_password
python server.py --password-file ~/.chat_password
```

(`CHAT_PASSWORD=... python server.py` or typing it at the prompt work too.)

Client:

```bash
python client.py 192.168.1.10 -n Alice
```

It asks for the chat password. The server checks it when you connect and rejects wrong ones. To skip the prompt: `CHAT_PASSWORD=secret python client.py ...`

Default port is 5000, change it with `-p`. Works on a local network or over Tailscale.

## Commands

| Command | What it does |
|---|---|
| `/file <path>` | offer a file; only people who `/accept` it get it |
| `/accept [N]`, `/deny [N]` | take or refuse an offered file (`/y`, `/n`) |
| `/history` | show the previous messages (they are not shown automatically when you join) |
| `/panic` (`/p`) | emergency wipe on your side only: screen, scrollback and the history held in memory |
| `/nuke yes` | delete the client from this computer (chat files, `downloads/`, `.git`, `.venv`) and quit |
| `/flag <text>` | send a flag: not kept in the server history, no sound |
| `/w <nick> <text>` | private message |
| `/me <text>` | action |
| `/roll [N]` | roll a die, d6 by default |
| `/nick <nick>` | change nick |
| `/users` | who's online |
| `/clear` | clear the screen |
| `/b` | hide the chat and open a real shell (type `exit` to come back) |
| `Ctrl+C` | hide the chat behind a fake "solving a CTF" screen (5 variants) |
| `/stealth` | toggle stealth mode |
| `/exit` | leave |

Want to send a message that starts with `/`? Use two: `//hello`.
Nothing is written to disk until you `/accept`. Received files go to `downloads/` next to the client, existing files are never overwritten.

## Stealth mode

For when the screen shouldn't look like a chat.

```bash
python client.py 192.168.1.10 -n Alice --stealth
```

* no colors, no symbols, no beeps
* the prompt looks like a plain shell (`$ `)
* the terminal title is set to `bash`
* the startup output is a single word: `connected`

**Ctrl+C: "I'm busy".** The screen is wiped (scrollback included) and a fake CTF session starts typing itself: nmap and gobuster, a pwntools exploit, hashcat, sqlmap or radare2. It picks a random one of the five, never the same twice in a row. Whatever you type there goes nowhere (you get `command not found`), and messages that arrive meanwhile are held back silently, with no sound. Press `Ctrl+C` again (or type `/b`) and the chat comes back with everything you missed.

**`/b`: a real shell.** The chat is hidden and you get your actual shell (`$SHELL`) to work in. `exit` brings the chat back. Inside that shell there is a `flag` command that sends text to the chat without leaving the shell:

```bash
flag 'flag{some_flag}'
echo 'flag{from_a_pipe}' | flag
```

Flags are shown to the others as `[flag]`, are not stored in the server history and don't beep. (The `flag` command is Linux/macOS only; on Windows `/b` opens `cmd` without it.)

**Quitting.** `Ctrl+D` or `/exit`. `Ctrl+C` no longer quits, it hides the chat. `Ctrl+\` does the same as `Ctrl+C`.

You can also switch stealth on and off during a chat with `/stealth`.

It's a screen disguise, not hiding from the network. Traffic is still visible as a connection to your server.

## How it works

* `server.py` accepts clients (one thread each), checks nicks and relays frames. The server sets the sender's name, so nobody can pretend to be someone else.
* `client.py` listens to the server in one thread and reads your input in another.
* `protocol.py` has the frame format and the key derivation (PBKDF2 + Fernet).

History lives in the server's memory and is encrypted too. Restart the server and it's gone.

## Security

* Login is challenge-response: the client proves it knows the password with an HMAC over a one-time nonce. The password itself is never sent. The server keeps only a login key, not the key that decrypts messages, so a compromised server can't read the chat.
* Nobody gets in (or gets the history) without the password. 5 wrong passwords from one IP block that IP for 5 minutes.
* Limits: 10 connections per IP, 15 s to log in, small frames before login, rate limit on messages (about 2/s) and on bandwidth (8 MB/s), max 3 transfers at a time per client, frames and files are size-checked on the server.
* Clients strip terminal control characters from everything other people send (messages, nicks, file names), so nobody can clear your screen or fake lines with escape codes.
* Files are only sent to people who accepted them, one by one, and nothing touches the disk before `/accept`. They go to `downloads/` with a sanitized name, never overwrite anything, and are dropped if they are bigger than announced or incomplete. Unanswered offers expire after 60 s.
* The connection is TLS 1.3 with a pinned certificate (details below), so a network observer sees no nicks, message types, recipients or file names.
* Use a long password (a few random words). Anyone who records a login handshake can try to guess a weak password offline.

* The server pings every client every 10 s and drops anyone silent for 35 s (closed laptop, dead network, `Ctrl+Z`). A nick held by a dead connection is freed when someone tries to take it.
* A text message is limited to 1 MiB. Anything bigger: use `/file`, which streams in chunks up to 500 MB.

## License

MIT

## Traffic privacy

What someone watching the network (Wireshark, your ISP, a router) can and can't see.

* **TLS 1.3.** The server creates a self-signed certificate on first start (in `~/.console_chat/`, outside the repository) and prints its SHA-256 fingerprint. The client asks you to confirm that fingerprint the first time it meets a server, remembers it (like SSH, in `~/.console_chat_known_hosts`) and refuses to connect if it ever changes. `--trust-new` skips the question.
* **Fixed-size cells.** Everything is cut into 1 KB cells, so message length is not visible.
* **Constant background stream.** After login each side sends one cell every second (give or take 30%), with text or empty. A message under about 1 KB looks exactly like background noise: from the outside you can't tell when anyone writes, or whether they write at all. Cost: about 90 MB per day in each direction per client, and a message waits up to ~1.3 s for the next cell. Tune with `--cover SECONDS` on the server and on the clients (`0` turns the stream off but keeps the fixed-size cells).
* **Port.** A TLS service on 443 blends in with ordinary HTTPS. `bash setup-service.sh` accepts 443 and sets up the permission for it. Open the port in the GCP firewall.

What it does **not** hide:

* the server's IP address and the fact that you connect to it (use a VPN, Tailscale or Tor if that matters);
* total volume, and anything big: files and messages longer than ~1 KB show up as bursts;
* anything the server sees. It knows who writes to whom, because it has to route messages. Only the message text is hidden from it.

A traffic analyst who watches both your connection and the server at the same time can still correlate some things. For most threats (a curious network admin, Wireshark on the same Wi-Fi) the three layers above are enough.
