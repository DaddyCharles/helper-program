# 03 — Speech-to-text (STT)

## Objective
On wake, record the user's utterance (with VAD-driven endpointing), transcribe it with `faster-whisper` locally (or Deepgram remote), publish `stt.final` with the text.

## Tech stack
- `faster-whisper` (CTranslate2) — local, CPU or GPU
- `webrtcvad` for voice-activity-based endpointing
- Optional remote path: Deepgram WebSocket

## Prerequisites
- 02-wake-word complete

## Tasks (do in order)

1. **Install**:
   ```bash
   pip install faster-whisper webrtcvad-wheels
   # faster-whisper will pull a model on first run; pick 'base.en' for 74MB / ~4x realtime on CPU
   ```

2. **Endpointing** — `src/{PROJECT_NAME}/stt/endpointer.py`:
   ```python
   import webrtcvad
   class Endpointer:
       def __init__(self, sample_rate=16000, aggressiveness=2, silence_ms=800, max_utter_ms=15000):
           self.vad = webrtcvad.Vad(aggressiveness)
           self.sr = sample_rate
           self.silence_limit = silence_ms // 30   # 30ms frames
           self.max_frames = max_utter_ms // 30
       def endpoint(self, frames_iter):
           buf, silent = [], 0
           for f in frames_iter:
               buf.append(f)
               is_speech = self.vad.is_speech(f.tobytes(), self.sr)
               silent = 0 if is_speech else silent + 1
               if silent >= self.silence_limit and len(buf) > 10: break
               if len(buf) >= self.max_frames: break
           return b"".join(fr.tobytes() for fr in buf)
   ```
   WebRTC VAD requires 10/20/30ms frames at 8/16/32/48kHz — we use 30ms @ 16kHz (480 samples).

3. **Transcriber** — `src/{PROJECT_NAME}/stt/whisper_stt.py`:
   ```python
   from faster_whisper import WhisperModel
   class WhisperSTT:
       def __init__(self, model_size="base.en", device="cpu", compute_type="int8") -> None:
           self.model = WhisperModel(model_size, device=device, compute_type=compute_type)
       def transcribe(self, pcm16_bytes: bytes) -> str:
           import numpy as np
           audio = np.frombuffer(pcm16_bytes, dtype=np.int16).astype(np.float32) / 32768.0
           segments, _ = self.model.transcribe(audio, language="en", beam_size=1, vad_filter=False)
           return "".join(s.text for s in segments).strip()
   ```

4. **Pipeline wiring** — on `wake.detected`:
   - Switch mic feed to 30ms frames (re-blocker)
   - Run endpointer until silence
   - Publish `stt.partial` with rolling buffer size so the UI can show "listening…"
   - Call `transcribe` → publish `stt.final {"text": ...}`
   - Re-enable wake detector

5. **Privacy + cost guardrails** — cap utterances at 15s. Never save audio to disk unless `debug.save_audio = true` in config. If empty transcript, publish `stt.final { text: "" }` and drop the pipeline before calling LLM.

## Files to create (explicit)
- `src/{PROJECT_NAME}/stt/__init__.py`, `endpointer.py`, `whisper_stt.py`
- (Update) `pipeline/orchestrator.py`

## Success criteria
```bash
. .venv/bin/activate
# Endpointer handles silence-only input gracefully (returns empty/short)
python -c "
import numpy as np
from {PROJECT_NAME}.stt.endpointer import Endpointer
def frames():
    for _ in range(200): yield np.zeros(480, dtype=np.int16)
ep = Endpointer()
out = ep.endpoint(frames())
assert isinstance(out, (bytes, bytearray))
print('endpoint-ok', len(out))
" | grep -q endpoint-ok && echo "endpoint: PASS" || echo "endpoint: FAIL"
# Whisper model loads without hitting prod APIs
python -c "from {PROJECT_NAME}.stt.whisper_stt import WhisperSTT; WhisperSTT(); print('loaded')" | grep -q loaded && echo "whisper: PASS" || echo "whisper: FAIL"
# Transcribing silence returns empty-ish
python -c "
from {PROJECT_NAME}.stt.whisper_stt import WhisperSTT
s = WhisperSTT(); out = s.transcribe(b'\x00' * 16000 * 2)
print('silence-text:', repr(out))
assert len(out) < 20
" && echo "silence-stt: PASS" || echo "silence-stt: FAIL"
```
All three `PASS` lines required.

## Git
```bash
git add -A && git commit -m "feat(03): faster-whisper STT + VAD endpointing"
```
