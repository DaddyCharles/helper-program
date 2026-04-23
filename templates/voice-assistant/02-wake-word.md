# 02 — Wake word detection

## Objective
Always-on mic stream with a low-CPU wake-word detector that publishes `wake.detected` events. Tuned to minimize false positives while staying responsive.

## Tech stack
- `openwakeword` (open-source, MIT, ONNX) — primary choice
- Fallback: Porcupine / Picovoice with access key
- 16kHz / 16-bit mono frames, 80ms blocks

## Prerequisites
- 01-scaffold complete, `mic-check` prints RMS

## Tasks (do in order)

1. **Install**:
   ```bash
   pip install openwakeword onnxruntime
   python -c "import openwakeword; openwakeword.utils.download_models()"
   ```
   This pulls default models into `~/.cache/openwakeword/`.

2. **Detector module** — `src/{PROJECT_NAME}/wake/openwakeword_detector.py`:
   ```python
   from openwakeword.model import Model
   import numpy as np
   class WakeWordDetector:
       def __init__(self, wake_model: str = "hey_jarvis", threshold: float = 0.5) -> None:
           self.model = Model(wakeword_models=[wake_model])
           self.threshold = threshold
           self.name = wake_model
       def step(self, frame: np.ndarray) -> bool:
           # frame: int16 mono, 1280 samples (80ms @ 16kHz)
           scores = self.model.predict(frame)
           return bool(scores.get(self.name, 0.0) >= self.threshold)
   ```
   80ms is the model's expected block size — do NOT feed arbitrary sizes.

3. **Stream task** — `pipeline/orchestrator.py`:
   ```python
   async def wake_loop(bus, det, mic):
       async for frame in mic.frames():      # yields 80ms int16 blocks
           await bus.publish("audio.frame", frame)
           if det.step(frame):
               await bus.publish("wake.detected", {"confidence": 1.0, "model": det.name})
               # brief debounce so one utterance doesn't fire twice
               await asyncio.sleep(1.0)
   ```

4. **Cooldowns + gating** — after `wake.detected`:
   - 1s post-wake debounce (above)
   - Mute detector while STT is active (subscribe to `stt.final` to re-enable)
   - Keep a rolling 0.5s pre-roll buffer so the first word of the command isn't clipped

5. **Configurable threshold** — expose in config + CLI:
   - `{PROJECT_NAME} wake-tune` prints a live meter: current score and last 10 peaks. Helps dial `threshold` per environment.
   - Persist to `~/.config/{PROJECT_NAME}/config.toml`.

## Files to create (explicit)
- `src/{PROJECT_NAME}/wake/__init__.py`, `openwakeword_detector.py`
- (Update) `pipeline/orchestrator.py` — `wake_loop`
- (Update) `cli.py` — `wake-tune`

## Success criteria
```bash
. .venv/bin/activate
ruff check src
# Model loads without network
python -c "from {PROJECT_NAME}.wake.openwakeword_detector import WakeWordDetector; d=WakeWordDetector(); print('loaded')" \
  | grep -q loaded && echo "load: PASS" || echo "load: FAIL"
# Feeding silence must NOT trigger wake
python -c "
import numpy as np
from {PROJECT_NAME}.wake.openwakeword_detector import WakeWordDetector
d = WakeWordDetector(threshold=0.5)
silence = np.zeros(1280, dtype=np.int16)
triggers = sum(d.step(silence) for _ in range(50))
print('silence-triggers:', triggers)
assert triggers == 0
" && echo "silence: PASS" || echo "silence: FAIL"
# Tuning tool runs briefly without crashing
timeout 4 {PROJECT_NAME} wake-tune 2>&1 | head -5 && echo "tune: PASS" || echo "tune: FAIL"
```
All three `PASS` lines required. Manual: run `{PROJECT_NAME} run` and say the wake word — expect a `wake.detected` log line.

## Git
```bash
git add -A && git commit -m "feat(02): openwakeword detector + cooldowns"
```
