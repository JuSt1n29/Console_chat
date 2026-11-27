# Console_chat

![logo](images/5BEF9730-C540-43A6-BF39-1342B8281EF5.png)

A chat that lives in your terminal. One server, as many clients as you want, no accounts, no websites. Start the server, send your friends the IP, and you're talking.

Messages and files are encrypted with a shared password, so the server only sees random bytes.

## What it can do

* group chat with colored nicks and timestamps
* private messages: `/w Bob hey`
* IRC-style actions: `/me is typing furiously`
* dice: `/roll` or `/roll 20`
* file transfer up to 500 MB: `/file ~/cat.png`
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

Server:

```bash
python server.py
```

Client:

```bash
python client.py 192.168.1.10 -n Alice
```

It asks for the chat password. Everyone must use the same one, otherwise you'll just see "could not decrypt". To skip the prompt: `CHAT_PASSWORD=secret python client.py ...`

Default port is 5000, change it with `-p`. Works on a local network or over Tailscale.

## Commands

| Command | What it does |
|---|---|
| `/file <path>` | send a file to everyone |
| `/w <nick> <text>` | private message |
| `/me <text>` | action |
| `/roll [N]` | roll a die, d6 by default |
| `/nick <nick>` | change nick |
| `/users` | who's online |
| `/clear` | clear the screen |
| `/b` | boss mode |
| `/stealth` | toggle stealth mode |
| `/exit` | leave |

Want to send a message that starts with `/`? Use two: `//hello`.
Received files go to `downloads/`. Existing files are never overwritten.

## Stealth mode

For when the screen shouldn't look like a chat.

```bash
python client.py 192.168.1.10 -n Alice --stealth
```

* no colors, no symbols, no beeps
* the prompt looks like a plain shell (`$ `)
* the terminal title is set to `bash`
* the startup output is a single word: `connected`

**Boss mode.** Press `Ctrl+\` (or type `/b`) and the screen is wiped, scrollback included, and replaced with a fake test run. Anything you type there gets `command not found`. Messages that arrive meanwhile are held back silently. Press `Ctrl+\` or type `/b` again to get everything back. `Ctrl+\` doesn't exist on Windows, use `/b` there.

`Ctrl+C`, `Ctrl+D` and `/exit` quit the chat.

You can also switch stealth on and off during a chat with `/stealth`.

It's a screen disguise, not hiding from the network. Traffic is still visible as a connection to your server.

## How it works

* `server.py` accepts clients (one thread each), checks nicks and relays frames. The server sets the sender's name, so nobody can pretend to be someone else.
* `client.py` listens to the server in one thread and reads your input in another.
* `protocol.py` has the frame format and the key derivation (PBKDF2 + Fernet).

History lives in the server's memory and is encrypted too. Restart the server and it's gone.

* The server pings every client every 10 s and drops anyone silent for 35 s (closed laptop, dead network, `Ctrl+Z`). A nick held by a dead connection is freed when someone tries to take it.
* A text message is limited to 1 MiB. Anything bigger: use `/file`, which streams in chunks up to 500 MB.

## License

MIT
