# 01 — Scaffold: {PROJECT_NAME} voice assistant

## Objective
A Python package with a clean event-loop backbone, config via env/TOML, structured logging, and an audio capture sanity check. Ready for wake-word + STT + LLM + TTS to slot in.

## Tech stack
- Python 3.11+
- `sounddevice` + `numpy` for audio I/O
- `structlog` for JSON logs
- Pydantic settings for config

## Prerequisites
- macOS or Linux with a working microphone
- `brew install portaudio` (macOS) or `apt install libportaudio2` (Linux)

## Tasks (do in order)

1. **Venv + install**:
   ```bash
   python3 -m venv .venv && . .venv/bin/activate
   pip install sounddevice numpy structlog pydantic pydantic-settings typer rich
   ```

2. **Layout** — `src/{PROJECT_NAME}/`:
   ```
   audio/input.py         # mic capture → numpy frames
   audio/output.py        # play WAV/PCM from bytes
   core/config.py         # Settings
   core/logging.py        # structlog setup
   core/bus.py            # in-process pub/sub between stages
   pipeline/orchestrator.py  # ties wake → stt → llm → tts
   cli.py                 # typer app: run, mic-check, say, version
   ```

3. **Central event bus** — `bus.py`:
   ```python
   from asyncio import Queue
   from typing import Literal, Any
   Event = dict[str, Any]  # keys: type, payload, ts
   class Bus:
       def __init__(self) -> None: self.q: Queue[Event] = Queue(maxsize=1024)
       async def publish(self, type_: str, payload: Any) -> None:
           await self.q.put({"type": type_, "payload": payload})
       async def subscribe(self): 
           while True: yield await self.q.get()
   ```
   Event types will include: `audio.frame`, `wake.detected`, `stt.partial`, `stt.final`, `llm.chunk`, `llm.done`, `tts.playing`, `tts.done`.

4. **Mic-check command** — `{PROJECT_NAME} mic-check`:
   - Opens default input at 16kHz mono, 20ms frames
   - Prints RMS every 200ms for 5 seconds
   - Fails with a clean error if no device / PortAudio can't init
   Audio stays in-process; nothing is written to disk yet.

5. **Say command** — `{PROJECT_NAME} say "hello"`:
   - For now, pipes to the OS `say` (macOS) or `espeak` (Linux) as a stub
   - Will be replaced by Piper/ElevenLabs in 05

## Files to create (explicit)
- `pyproject.toml`
- `src/{PROJECT_NAME}/__init__.py`, `cli.py`
- `audio/input.py`, `audio/output.py`
- `core/config.py`, `core/logging.py`, `core/bus.py`
- `pipeline/orchestrator.py` (stub `async def run()`)
- `tests/test_smoke.py`, `README.md`, `.gitignore`

## Success criteria
```bash
. .venv/bin/activate
pip install -e . >/dev/null
ruff check src || true  # ok if ruff not installed yet
python -c "import {PROJECT_NAME}; print({PROJECT_NAME}.__version__)" | grep -qE "^[0-9]+\.[0-9]+" && echo "import: PASS" || echo "import: FAIL"
# Mic-check must run without throwing even if silent; it should print RMS lines.
timeout 6 {PROJECT_NAME} mic-check 2>&1 | grep -qE "rms" && echo "mic: PASS" || echo "mic: FAIL"
# Say command works on this OS (fallback is fine if no TTS binary)
{PROJECT_NAME} say "hello" && echo "say: PASS" || echo "say: FAIL"
```
All three `PASS` lines required.

## Git
```bash
git add -A && git commit -m "feat(01): scaffold with audio I/O + event bus"
```
