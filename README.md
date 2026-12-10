# rack-manager

The voice at a home server rack. Ask it out loud how everything is doing and it checks live and answers out loud.
It can't change anything: it has no tools, only a read-only status snapshot taken each time you ask.

- **Hear:** Kyutai STT 1B (streaming) on a GTX 1660. Hold space, or just talk after the walk-in greeter says hi.
- **Think:** a local Qwen4 35B on Strata, called straight on the engine (never through the pool, so it leaves the
  pool's pinned system prompt alone).
- **Talk:** Kokoro 82M, each sentence said as soon as it is written.
- **Screen:** kitty full screen on X, big captions and one status line. Words and shapes for state, never color alone.

```
python rack_manager.py              # the screen
python rack_manager.py status       # the snapshot the brain gets
python rack_manager.py ask "..."    # one question, said out loud (--quiet: just print)
```

Install on the rack box: copy the folder to `~/rack-manager`, `python3 -m venv venv && venv/bin/pip install sounddevice`,
then install `rack-manager.service` (it needs `rack-x.service` for the display).
