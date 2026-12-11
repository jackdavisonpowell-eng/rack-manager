#!/usr/bin/env python3
"""rack-manager: the voice at Jack's server rack (pascal's GTX 1660 monitor and its speakers).

Jack, 2026-12-10: "it's supposed to just be like a manager for my whole setup ... I'm supposed to ask how's my farm
doing ... I don't want it to be able to really touch anything, just tell me how everything's doing."

Hold space and talk, or just talk after rackeye says hi to whoever walked in. Kyutai (:11470) turns speech into words,
status.py takes a live snapshot, pascal's Qwen4 (copy B, :11464) answers, and Kokoro (:11472) says each sentence as
soon as it is written while the screen shows the words. After an answer the mic stays open for a follow-up.

The brain is called straight on the engine, never through the pool: the pool pins AUTOGOD's system prompt on each
pascal engine (one pin per engine), and a direct request leaves that pin alone (tested 2026-12-10: 13 tokens read
after, not 3,562). This app has no tools at all, so it can't change anything.

    rack_manager.py              the screen (rack-manager.service runs it inside kitty)
    rack_manager.py status       print the snapshot the brain would get
    rack_manager.py ask "..."    one question: print the answer and say it (--quiet: don't say it)
"""
from __future__ import annotations

import base64
import glob
import json
import os
import queue
import re
import select
import shutil
import socket
import struct
import sys
import textwrap
import threading
import time
import urllib.request

import status

HERE = os.path.dirname(os.path.abspath(__file__))
BRAIN = os.environ.get("RM_BRAIN", "http://127.0.0.1:11464/v1/chat/completions")
# pascal's brain is down while farm-whisper borrows its card (~5 min, ~15x a day): then volta answers (Jack, 2026-12-10)
BACKUP = os.environ.get("RM_BACKUP", "http://volta:11460/v1/chat/completions")
STT = os.environ.get("RM_STT", "127.0.0.1:11470")
TTS = os.environ.get("RM_TTS", "http://127.0.0.1:11472/v1/audio/speech")
VOICE = os.environ.get("RM_VOICE", "af_heart")
MIC = os.environ.get("RM_MIC", "rack_mic")                  # named ALSA devices from ~/.asoundrc
SPEAKER = os.environ.get("RM_SPEAKER", "rack_speaker")
KEYBOARDS = os.environ.get("RM_KEYBOARDS", "/dev/input/by-id/*-event-kbd")
EVENTS = os.environ.get("RM_EVENTS", "/run/rackeye/events.jsonl")

LISTEN = 30.0        # hands-free: seconds the mic waits for someone to start talking
END_QUIET = 1.3      # hands-free: this much quiet after their words = they're done
MIN_WORDS = 2        # hands-free: fewer is a cough or the TV
MAX_TALK = 60.0      # nobody talks longer than this in one go
FORGET = 300         # this long with nobody talking = the next person starts a fresh conversation
MIC_RATE = 16000
TTS_RATE = 24000
CHUNK = 4800         # 0.1 s of speech
BUFFER = 0.4         # seconds the speaker holds; 35 ms ran dry and dropped words (2026-12-10)
SILENCE = b"\0" * CHUNK
KEY_ESC, KEY_SPACE, EV_KEY = 1, 57, 1
INPUT_EVENT = struct.Struct("llHHi")   # struct input_event on 64-bit Linux

SOUL = open(os.path.join(HERE, "soul.md"), encoding="utf-8").read().strip()


def clock() -> str:
    return time.strftime("%I:%M %p").lstrip("0")


def spoken(text: str) -> str:
    """The words worth saying: no markdown marks, no links."""
    t = re.sub(r"https?://\S+", "the link on screen", text)
    t = re.sub(r"[*_`#>|]+", "", t)
    return re.sub(r"\s+", " ", t).strip()


# ---------------------------------------------------------------- hearing

class Ear:
    """One go of talking: the mic streams to Kyutai and the words come back as they're said.
    hands_free ends itself after END_QUIET of quiet (or LISTEN with nothing said); otherwise release() ends it."""

    def __init__(self, hands_free: bool, on_words, on_done):
        self.hands_free, self.on_words, self.on_done = hands_free, on_words, on_done
        self.text, self.changed, self.started = "", time.monotonic(), time.monotonic()
        self.closed = self.dead = False
        self.q: queue.Queue = queue.Queue()
        self.mic = None
        self.sock: socket.socket | None = None

    def start(self) -> None:
        import sounddevice as sd
        host, port = STT.rsplit(":", 1)
        self.sock = socket.create_connection((host, int(port)), timeout=3)
        self.sock.settimeout(30)
        self.mic = sd.RawInputStream(samplerate=MIC_RATE, channels=1, dtype="int16", device=MIC,
                                     callback=lambda data, frames, when, st: self.q.put(bytes(data)))
        self.mic.start()
        for job in (self._send, self._read, self._watch):
            threading.Thread(target=job, daemon=True).start()

    def release(self) -> None:
        """Done talking: what's left goes to Kyutai, then the final words come back through on_done."""
        if self.closed:
            return
        self.closed = True
        try:
            self.mic.stop()
            self.mic.close()
        except Exception:
            pass
        self.q.put(None)

    def cancel(self) -> None:
        self.dead = True
        self.release()
        try:
            self.sock.close()
        except Exception:
            pass

    def _send(self) -> None:
        try:
            while (b := self.q.get()) is not None:
                self.sock.sendall(b)
            self.sock.shutdown(socket.SHUT_WR)
        except OSError:
            pass

    def _read(self) -> None:
        buf, final = b"", False
        try:
            while not final and (d := self.sock.recv(4096)):
                buf += d
                while b"\n" in buf and not final:
                    line, buf = buf.split(b"\n", 1)
                    msg = json.loads(line)
                    if msg.get("text", "") != self.text:
                        self.text, self.changed = msg.get("text", ""), time.monotonic()
                        if not self.dead:
                            self.on_words(self.text)
                    final = bool(msg.get("final"))
        except (OSError, ValueError):
            pass
        finally:
            try:
                self.sock.close()
            except Exception:
                pass
        if not self.dead:
            self.on_done(self.text.strip())

    def _watch(self) -> None:
        while not self.closed:
            time.sleep(0.1)
            now = time.monotonic()
            said = len(self.text.split())
            if now - self.started > MAX_TALK:
                self.release()
            elif self.hands_free and said >= MIN_WORDS and now - self.changed > END_QUIET:
                self.release()
            elif self.hands_free and said == 0 and now - self.started > LISTEN:
                self.release()


# ---------------------------------------------------------------- talking

class Mouth:
    """Says sentences in order through one speaker stream per answer. Quiet filler keeps the speaker fed while the
    next sentence is still being written, so the HDMI speaker never runs dry and drops a word."""

    def __init__(self, on_idle=lambda: None):
        self.on_idle = on_idle
        self.q: queue.Queue = queue.Queue()
        self.cut = threading.Event()
        threading.Thread(target=self._run, daemon=True).start()

    def say(self, sentence: str) -> None:
        if sentence:
            self.q.put(sentence)

    def end(self) -> None:
        """The answer is all written: on_idle fires once the last of it has played."""
        self.q.put(None)

    def stop(self) -> None:
        self.cut.set()

    def _fetch(self, sentence: str) -> bytes:
        body = json.dumps({"input": sentence, "voice": VOICE, "response_format": "pcm"}).encode()
        req = urllib.request.Request(TTS, data=body, headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=15) as r:
            data = r.read()
        return data[:len(data) - len(data) % 2]

    def _run(self) -> None:
        import sounddevice as sd
        out, ends = None, 0.0
        while True:
            try:
                item = self.q.get(timeout=0.05)
            except queue.Empty:
                item = False
            if self.cut.is_set():                        # stopped: drop what's buffered and anything still queued
                if out is not None:
                    out.abort()
                    out.close()
                    out = None
                while not self.q.empty():
                    self.q.get_nowait()
                self.cut.clear()
                continue
            if item is False:
                if out is not None and ends - time.monotonic() < 0.15:
                    out.write(SILENCE)
                    ends = max(ends, time.monotonic()) + CHUNK / 2 / TTS_RATE
                continue
            if item is None:                             # end of the answer: let it finish, then go quiet
                if out is not None:
                    while time.monotonic() < ends and not self.cut.is_set():
                        time.sleep(0.03)
                    out.stop() if not self.cut.is_set() else out.abort()
                    out.close()
                    out = None
                if not self.cut.is_set():
                    self.on_idle()
                continue
            try:
                pcm = self._fetch(item)
            except Exception as e:
                print(f"voice failed: {e}", file=sys.stderr)
                continue
            if out is None:
                out = sd.RawOutputStream(samplerate=TTS_RATE, channels=1, dtype="int16", device=SPEAKER,
                                         latency=BUFFER)
                out.start()
                ends = time.monotonic()
            for i in range(0, len(pcm), CHUNK):
                if self.cut.is_set():
                    break
                out.write(pcm[i:i + CHUNK])
                ends = max(ends, time.monotonic()) + len(pcm[i:i + CHUNK]) / 2 / TTS_RATE


# ---------------------------------------------------------------- thinking

def think(messages: list, on_piece, still_wanted=lambda: True) -> None:
    """Stream an answer from the brain, or from volta when pascal's doesn't answer before its first word; each piece
    of text goes to on_piece. Raises when neither answers."""
    said = []

    def piece(p):
        said.append(p)
        on_piece(p)

    try:
        _think(BRAIN, messages, piece, still_wanted)
    except Exception as e:  # noqa: BLE001
        if said or not BACKUP:
            raise
        print(f"brain: pascal did not answer ({e!r}), asking volta", file=sys.stderr, flush=True)
        _think(BACKUP, messages, on_piece, still_wanted)


def _think(url: str, messages: list, on_piece, still_wanted) -> None:
    body = {"messages": messages, "stream": True, "max_tokens": 400, "temperature": 0.3,
            "chat_template_kwargs": {"enable_thinking": False}}
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as r:
        for raw in r:
            if not still_wanted():
                return
            line = raw.decode("utf-8", "replace").strip()
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                return
            piece = ((json.loads(data).get("choices") or [{}])[0].get("delta") or {}).get("content") or ""
            if piece:
                on_piece(piece)


def question(history: list, said: str, snap: str) -> list:
    return ([{"role": "system", "content": SOUL}] + history
            + [{"role": "user", "content": f"Live status:\n{snap}\n\nThey said: {said}"}])


class Sentences:
    """Text in as it streams, whole sentences out (a '.' inside 3.5 is not an end)."""

    def __init__(self):
        self.buf = ""

    def feed(self, piece: str) -> list:
        self.buf += piece
        out = []
        while m := re.search(r"[.!?](\s+)", self.buf):
            out.append(self.buf[:m.start() + 1].strip())
            self.buf = self.buf[m.end():]
        return out

    def rest(self) -> str:
        r, self.buf = self.buf.strip(), ""
        return r


# ---------------------------------------------------------------- the screen

LABELS = {
    "ready": "○ READY   hold space to talk",
    "listening": "● LISTENING   talk now",
    "hands-free": "● LISTENING   just talk, no button needed",
    "thinking": "◐ THINKING",
    "talking": "▶ TALKING   esc stops it, space interrupts",
}
BOLD, DIM, ITALIC, RESET = "\x1b[1m", "\x1b[2m", "\x1b[3m", "\x1b[0m"
BACKDROP = os.path.join(HERE, "backdrop.png")   # AUTOGOD's rack screen, still: logo + smoke, its chat bits painted out
LOGO_TOP = 0.13                                 # the logo's share of the screen height (132 of 1080 px)
SMOKE_SIDE = 0.12                               # each side's smoke band, as a share of the width


class App:
    def __init__(self):
        self.q: queue.Queue = queue.Queue()
        self.mode = "ready"
        self.ear: Ear | None = None
        self.turn = 0
        self.heard = self.answer = self.note = ""
        self.health = "checking..."
        self.history: list = []
        self.last = time.monotonic()
        self.mouth = Mouth(on_idle=lambda: self.q.put(("spoke",)))

    # -- events come in from threads; only the main loop changes state
    def run(self) -> None:
        import termios
        import tty
        try:
            tty.setcbreak(sys.stdin.fileno())            # no echo: a held space must not type into the screen
        except termios.error:
            pass
        sys.stdout.write("\x1b[?25l\x1b[2J")
        self.backdrop()
        for job in (self._keys, self._eye, self._ticks, self._drain_stdin):
            threading.Thread(target=job, daemon=True).start()
        self.render()
        while True:
            ev = self.q.get()
            getattr(self, "on_" + ev[0])(*ev[1:])
            self.render()

    def listen(self, hands_free: bool) -> None:
        if self.ear is not None:
            self.ear.cancel()
        ear = Ear(hands_free, on_words=lambda t: self.q.put(("words", ear, t)),
                  on_done=lambda t: self.q.put(("heard", ear, t)))
        try:
            ear.start()
        except Exception as e:
            self.ear, self.mode, self.note = None, "ready", f"Can't hear: {type(e).__name__}: {e}"
            return
        self.ear, self.mode, self.heard, self.note = ear, ("hands-free" if hands_free else "listening"), "", ""

    def interrupt(self) -> None:
        self.turn += 1
        self.mouth.stop()
        if self.ear is not None:
            self.ear.cancel()
            self.ear = None
        self.mode = "ready"

    def on_key(self, what: str) -> None:
        if what == "space_down":
            if self.mode in ("thinking", "talking"):
                self.interrupt()
            if self.mode != "listening":
                self.listen(hands_free=False)
        elif what == "space_up" and self.mode == "listening" and self.ear is not None:
            self.ear.release()
        elif what == "esc":
            self.interrupt()

    def on_walkin(self) -> None:
        self.note = "Someone walked in."
        if self.mode == "ready":
            if time.monotonic() - self.last > 60:       # the last visitor's conversation is not theirs
                self.history, self.heard, self.answer = [], "", ""
            self.listen(hands_free=True)

    def on_words(self, ear: Ear, text: str) -> None:
        if ear is self.ear:
            self.heard = text

    def on_heard(self, ear: Ear, text: str) -> None:
        if ear is not self.ear:
            return
        self.ear = None
        if not text or (ear.hands_free and len(text.split()) < MIN_WORDS):
            self.mode = "ready"
            return
        self.heard, self.answer, self.mode, self.last = text, "", "thinking", time.monotonic()
        self.turn += 1
        turn = self.turn
        threading.Thread(target=self._ask, args=(turn, text, list(self.history)), daemon=True).start()

    def _ask(self, turn: int, text: str, history: list) -> None:
        try:
            snap = status.snapshot()
            think(question(history, text, snap), lambda p: self.q.put(("piece", turn, p)),
                  still_wanted=lambda: self.turn == turn)
            self.q.put(("answered", turn, text, ""))
        except Exception as e:
            self.q.put(("answered", turn, text, f"{type(e).__name__}: {e}"))

    def on_piece(self, turn: int, piece: str) -> None:
        if turn != self.turn:
            return
        if not self.answer:
            self.split = Sentences()
            self.mode = "talking"
        self.answer += piece
        for s in self.split.feed(piece):
            self.mouth.say(spoken(s))

    def on_answered(self, turn: int, text: str, error: str) -> None:
        if turn != self.turn:
            return
        if error:
            self.answer = "My brain on pascal isn't answering right now."
            self.note = error[:200]
            self.mouth.say(self.answer)
        elif self.answer:
            self.mouth.say(spoken(self.split.rest()))
            self.history += [{"role": "user", "content": text}, {"role": "assistant", "content": self.answer}]
            self.history = self.history[-12:]
        self.mode = "talking"
        self.mouth.end()
        self.last = time.monotonic()

    def on_spoke(self) -> None:
        if self.mode == "talking":                       # answer said: stay open for a follow-up, no button needed
            self.last = time.monotonic()
            self.listen(hands_free=True)

    def on_health(self, line: str) -> None:
        self.health = line

    def on_tick(self) -> None:
        if self.mode == "ready" and self.history and time.monotonic() - self.last > FORGET:
            self.history, self.heard, self.answer, self.note = [], "", "", ""

    # -- the threads that feed events in
    def _keys(self) -> None:
        """Real key down and key up from the rack keyboard (the terminal only ever sees key downs)."""
        while True:
            fds = []
            for path in glob.glob(KEYBOARDS):
                try:
                    fds.append(os.open(path, os.O_RDONLY))
                except OSError as e:
                    self.q.put(("health", f"can't read the keyboard: {e}"))
            if not fds:
                time.sleep(5)
                continue
            try:
                while True:
                    ready, _, _ = select.select(fds, [], [])
                    for fd in ready:
                        data = os.read(fd, INPUT_EVENT.size * 64)
                        for off in range(0, len(data) - INPUT_EVENT.size + 1, INPUT_EVENT.size):
                            _, _, typ, code, value = INPUT_EVENT.unpack_from(data, off)
                            if typ != EV_KEY or value == 2:      # 2 = key repeat
                                continue
                            if code == KEY_SPACE:
                                self.q.put(("key", "space_down" if value else "space_up"))
                            elif code == KEY_ESC and value:
                                self.q.put(("key", "esc"))
            except OSError:                                      # keyboard unplugged: look again
                for fd in fds:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                time.sleep(2)

    def _eye(self) -> None:
        """rackeye appends {"kind": "greeted"} after it says hi to someone who walked in."""
        pos = os.path.getsize(EVENTS) if os.path.exists(EVENTS) else 0
        while True:
            time.sleep(0.5)
            try:
                size = os.path.getsize(EVENTS)
            except OSError:
                continue
            if size < pos:
                pos = 0
            if size == pos:
                continue
            with open(EVENTS, encoding="utf-8") as f:
                f.seek(pos)
                new = f.read()
                pos = f.tell()
            for ln in new.splitlines():
                try:
                    if json.loads(ln).get("kind") == "greeted":
                        self.q.put(("walkin",))
                except ValueError:
                    pass

    def _ticks(self) -> None:
        n = 0
        while True:
            if n % 30 == 0:
                self.q.put(("health", status.quick()))
            self.q.put(("tick",))
            n += 1
            time.sleep(1)

    def _drain_stdin(self) -> None:
        """Keys also reach the terminal; read them so they never pile up or show."""
        try:
            while sys.stdin.buffer.read1(1024):
                pass
        except Exception:
            pass

    def backdrop(self) -> None:
        """The AUTOGOD logo and smoke as one still picture behind the words (kitty's graphics protocol, under the
        text). Jack, 2026-12-10: keep the logo and smoke, "but don't bring the animations"."""
        if not os.path.exists(BACKDROP):
            return
        w, h = shutil.get_terminal_size((100, 30))
        path = base64.b64encode(BACKDROP.encode()).decode()
        sys.stdout.write(f"\x1b_Ga=d,q=2\x1b\\\x1b[H\x1b_Ga=T,t=f,f=100,c={w},r={h},C=1,z=-1,q=2;{path}\x1b\\")

    def render(self) -> None:
        w, h = shutil.get_terminal_size((100, 30))
        top = int(h * LOGO_TOP) + 1                     # the logo fills the first rows of the picture
        left = " " * int(w * SMOKE_SIDE)                # and the smoke the edges: the words sit between
        tw = max(20, w - 2 * len(left))
        right = clock() + "  "
        label = left + LABELS[self.mode]
        out = [f"\x1b[{top};1H"]                        # redraw in place: no flicker, the picture stays put
        out.append(BOLD + label + RESET + " " * max(1, w - len(label) - len(right)) + right + "\x1b[K\n\x1b[K\n")
        body = []
        if self.heard:
            body += [DIM + ITALIC + left + ln + RESET for ln in textwrap.wrap(self.heard, tw)] + [""]
        if self.answer:
            body += [BOLD + left + ln + RESET for ln in textwrap.wrap(self.answer, tw)]
        room = max(1, h - top - 3)
        body = body[-room:]
        out.append("".join(ln + "\x1b[K\n" for ln in body + [""] * (room - len(body))))
        foot = (self.note + "   " if self.note else "") + self.health
        out.append(f"\x1b[{h};1H" + DIM + left + foot[:w - 2 * len(left)] + RESET)
        sys.stdout.write("".join(out))
        sys.stdout.flush()


# ---------------------------------------------------------------- command line

def ask_once(text: str, quiet: bool) -> int:
    done = threading.Event()
    mouth = None if quiet else Mouth(on_idle=done.set)
    split, answer = Sentences(), []

    def piece(p):
        answer.append(p)
        print(p, end="", flush=True)
        if mouth:
            for s in split.feed(p):
                mouth.say(spoken(s))
    t0 = time.monotonic()
    think(question([], text, status.snapshot()), piece)
    print(f"\n[{time.monotonic() - t0:.1f} s]")
    if mouth:
        mouth.say(spoken(split.rest()))
        mouth.end()
        done.wait(60)
    return 0


def main(argv: list) -> int:
    if argv[:1] == ["status"]:
        print(status.snapshot())
        return 0
    if argv[:1] == ["ask"] and len(argv) > 1:
        return ask_once(" ".join(a for a in argv[1:] if a != "--quiet"), "--quiet" in argv)
    if argv:
        print(__doc__)
        return 2
    App().run()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
