# 05 — Text-to-speech (TTS) with streaming playback

## Objective
Convert `llm.chunk`-derived sentences to audio and play them through the default output device with low latency. Support a local (Piper) and cloud (ElevenLabs) backend.

## Tech stack
- `piper-tts` (local, fast, free) — default
- `elevenlabs` Python SDK (cloud, higher quality) — optional
- `sounddevice` for playback; `numpy` buffers

## Prerequisites
- 04-llm complete, sentence chunker working

## Tasks (do in order)

1. **Install** (local path):
   ```bash
   pip install piper-tts
   # Grab a voice once
   mkdir -p ~/.cache/piper
   curl -L -o ~/.cache/piper/en_US-amy-medium.onnx \
     https://huggingface.co/rhasspy/piper-voices/resolve/main/en/en_US/amy/medium/en_US-amy-medium.onnx
   curl -L -o ~/.cache/piper/en_US-amy-medium.onnx.json \
     https://huggingface.co/rhasspy/piper-voices/resolve/main/en/en_US/amy/medium/en_US-amy-medium.onnx.json
   ```

2. **Piper wrapper** — `src/{PROJECT_NAME}/tts/piper_tts.py`:
   ```python
   from piper import PiperVoice
   import numpy as np
   class PiperTTS:
       def __init__(self, model_path: str) -> None:
           self.voice = PiperVoice.load(model_path)
           self.sample_rate = self.voice.config.sample_rate
       def synthesize(self, text: str) -> np.ndarray:
           pcm = b""
           for chunk in self.voice.synthesize_stream_raw(text):
               pcm += chunk
           return np.frombuffer(pcm, dtype=np.int16)
   ```

3. **Playback queue** — `src/{PROJECT_NAME}/tts/player.py`:
   ```python
   import sounddevice as sd
   from asyncio import Queue
   class Player:
       def __init__(self, sample_rate: int) -> None:
           self.q: Queue = Queue()
           self.sr = sample_rate
       async def run(self):
           while True:
               pcm = await self.q.get()
               if pcm is None: break
               sd.play(pcm, self.sr); sd.wait()
       async def enqueue(self, pcm): await self.q.put(pcm)
   ```
   One task consumes the queue; the main pipeline just calls `enqueue`.

4. **Pipeline wiring**:
   - Feed `llm.chunk` deltas through the sentence chunker (from 04)
   - For each sentence, `player.enqueue(tts.synthesize(sentence))`
   - Publish `tts.playing { sentence }` and `tts.done` after `sd.wait` finishes
   - On new `wake.detected`, call `sd.stop()` + drain the queue so the user can barge in

5. **Cloud fallback** — `src/{PROJECT_NAME}/tts/elevenlabs_tts.py`. Select backend from config (`tts.backend = "piper" | "elevenlabs"`). ElevenLabs streams PCM via HTTP; same `Player` consumer.

## Files to create (explicit)
- `src/{PROJECT_NAME}/tts/__init__.py`, `piper_tts.py`, `elevenlabs_tts.py`, `player.py`
- (Update) `pipeline/orchestrator.py`
- (Update) `cli.py` — `{PROJECT_NAME} say "..."` now uses real TTS

## Success criteria
```bash
. .venv/bin/activate
ruff check src
# Piper voice loads
python -c "
from {PROJECT_NAME}.tts.piper_tts import PiperTTS
import os
p = PiperTTS(os.path.expanduser('~/.cache/piper/en_US-amy-medium.onnx'))
pcm = p.synthesize('hello world')
print('pcm-samples:', len(pcm))
assert len(pcm) > 1000
" && echo "piper: PASS" || echo "piper: FAIL"
# Player starts + stops without audio device crash (silent mode)
python -c "
import asyncio, numpy as np
from {PROJECT_NAME}.tts.player import Player
async def run():
    pl = Player(16000)
    await pl.enqueue(np.zeros(1600, dtype=np.int16))
    await pl.enqueue(None)
    await pl.run()
asyncio.run(run()); print('player-ok')
" | grep -q player-ok && echo "player: PASS" || echo "player: FAIL"
```
Both `PASS` lines required. Manual: `{PROJECT_NAME} say "hello, this is {PROJECT_NAME}"` — you should hear it.

## Git
```bash
git add -A && git commit -m "feat(05): piper TTS + streaming playback queue"
```
