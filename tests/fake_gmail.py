"""A small IMAP server with Gmail's labels, for what imaplib does on a real
connection: half an answer and then a refusal, and connections that end.

One folder, All Mail, and only the commands of ``gmail.LabelSync``. How Gmail
itself answers is not proven here.
"""

from __future__ import annotations

import re
import socketserver
import threading
from dataclasses import dataclass


@dataclass
class Message:
    header: bytes
    labels: tuple[str, ...]
    modseq: int


class FakeGmail:
    def __init__(self) -> None:
        self.messages: dict[int, Message] = {}
        self.modseq = 1
        self.validity = 7
        self.refused: set[int] = set()  # NO to a FETCH with one of these, after the others
        self.ends_at = 0  # the connection ends at a FETCH with this message ...
        self.hangs = False  # ... or stays, and says nothing more
        self.once = False  # all of that for the first time only
        self.numbers_too = False  # both also where only UIDs are asked for
        self.deaf_to = "never"  # the same for commands that begin with this
        self.lets_in = 10**9  # so many more connections
        self.connections = 0
        self.commands: list[str] = []
        gmail = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self) -> None:
                silent = False
                if gmail.lets_in <= 0:
                    self.wfile.write(b"* BYE Too many simultaneous connections\r\n")
                    return
                gmail.lets_in -= 1
                gmail.connections += 1
                self.wfile.write(b"* OK ready\r\n")
                for line in self.rfile:
                    tag, _, command = line.decode().strip().partition(" ")
                    gmail.commands.append(command)
                    data, end = gmail.answer(command)
                    if silent or not end:
                        if not gmail.hangs:
                            return
                        silent = True
                        continue
                    self.wfile.write(data + f"{tag} {end}\r\n".encode())

        class Server(socketserver.ThreadingTCPServer):
            daemon_threads = True

        self.server = Server(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def put(self, uid: int, *labels: str, header: str = "") -> None:
        """A new message, or other labels for one that is there."""
        self.modseq += 1
        old = self.messages.get(uid)
        raw = old.header if old else (header or f"Message-ID: <m{uid}@x>").encode() + b"\r\n"
        self.messages[uid] = Message(raw, labels, self.modseq)

    def fetched(self) -> list[str]:
        """The sets asked for since the last call, those for changes marked. Without
        the question to each connection if it answers at all."""
        asked = [c.split(" ", 3)[2:] for c in self.commands if c.startswith("UID FETCH")]
        self.commands.clear()
        return [
            uids + (" changed" if "CHANGEDSINCE" in items else "")
            for uids, items in asked
            if items != "(UID)"
        ]

    def answer(self, command: str) -> tuple[bytes, str]:
        if command.startswith(self.deaf_to):
            return b"", ""
        if command.startswith("CAPABILITY"):
            return b"* CAPABILITY IMAP4rev1 X-GM-EXT-1 CONDSTORE ENABLE\r\n", "OK done"
        if command.startswith("EXAMINE"):
            codes = f"UIDVALIDITY {self.validity}|UIDNEXT {max(self.messages, default=0) + 1}|HIGHESTMODSEQ {self.modseq}"
            lines = [f"* OK [{code}] is it\r\n" for code in codes.split("|")]
            return f"* {len(self.messages)} EXISTS\r\n{''.join(lines)}".encode(), "OK done"
        if command.startswith("UID SEARCH"):
            low, high = (int(n) for n in re.findall(r"UID (\d+):(\d+)", command)[0])
            inbox = [u for u, m in self.messages.items() if "\\Inbox" in m.labels]
            found = " ".join(str(u) for u in sorted(inbox) if low <= u <= high)
            return f"* SEARCH {found}\r\n".encode(), "OK done"
        if command.startswith("UID FETCH"):
            return self._fetch(command)
        return b"", "OK done"  # LOGIN, ENABLE, LOGOUT

    def _fetch(self, command: str) -> tuple[bytes, str]:
        uid_set = command.split(" ")[2]
        low, _, high = uid_set.partition(":")
        uids = range(int(low), int(high) + 1) if high else [int(u) for u in uid_set.split(",")]
        since = re.search(r"CHANGEDSINCE (\d+)", command)
        here = {
            u: m
            for u in uids
            if (m := self.messages.get(u)) and (not since or m.modseq > int(since[1]))
        }
        odd = here.keys() & {self.ends_at, *self.refused}
        if "BODY" not in command and not (odd and self.numbers_too):
            lines = [f"* {u} FETCH (UID {u} MODSEQ ({m.modseq}))\r\n" for u, m in here.items()]
            return "".join(lines).encode(), "OK done"
        refused = self.refused & here.keys()
        if self.ends_at in here or refused:
            ends = self.ends_at in here
            if self.once:
                self.ends_at, self.refused = 0, set()
            if ends:
                return b"", ""
        out = b""
        for uid, message in here.items():
            if uid not in refused:
                labels = " ".join('"' + name.replace("\\", "\\\\") + '"' for name in message.labels)
                shown = f"X-GM-LABELS ({labels}) " if "X-GM-LABELS" in command else ""
                head = f"* {uid} FETCH ({shown}UID {uid} BODY[HEADER.FIELDS (MESSAGE-ID)] "
                text = message.header + b"\r\n"
                out += f"{head}{{{len(text)}}}\r\n".encode() + text + b")\r\n"
        if refused:
            return out, "NO Some messages could not be FETCHed (Failure)"
        return out, "OK done"
