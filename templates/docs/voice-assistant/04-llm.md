# 04 — LLM brain: streaming, tools, context

## Objective
Route the transcribed utterance to an LLM, stream the response back as `llm.chunk` events so TTS can begin speaking before generation finishes. Keep conversation context bounded.

## Tech stack
- Anthropic SDK (`anthropic`) — `claude-opus-4-6` or `claude-sonnet-4-6`
- OpenAI SDK as an optional backend
- In-memory sliding-window history (N turns); no disk persistence by default

## Prerequisites
- 03-stt complete, `stt.final` carries text
- `ANTHROPIC_API_KEY` in env (or use OpenAI equivalent)

## Tasks (do in order)

1. **Install + client**:
   ```bash
   pip install anthropic
   ```
   `src/{PROJECT_NAME}/llm/anthropic_brain.py`:
   ```python
   from anthropic import AsyncAnthropic
   class AnthropicBrain:
       def __init__(self, model="claude-opus-4-6", system: str = "", max_tokens=512) -> None:
           self.client = AsyncAnthropic()
           self.model = model; self.system = system; self.max_tokens = max_tokens
           self.history: list[dict] = []
       async def stream(self, user_text: str):
           self.history.append({"role": "user", "content": user_text})
           async with self.client.messages.stream(
               model=self.model, system=self.system, max_tokens=self.max_tokens,
               messages=self._windowed(),
           ) as s:
               pieces: list[str] = []
               async for text in s.text_stream:
                   pieces.append(text); yield text
               self.history.append({"role": "assistant", "content": "".join(pieces)})
       def _windowed(self, max_turns=8):
           return self.history[-max_turns*2:]
   ```

2. **System prompt** — short, task-focused:
   ```
   You are {PROJECT_NAME}, a voice assistant. Answers are spoken aloud, so:
   - Plain sentences, no markdown, no code fences, no bullet lists.
   - One or two short sentences unless the user explicitly asks for detail.
   - If unsure, say so briefly.
   ```
   Keep this constant (no per-turn injection) so prompt caching works on Anthropic.

3. **Pipeline wiring** — on `stt.final { text: t }`:
   - If `t` is empty → drop
   - Publish `llm.started`
   - For each chunk from `brain.stream(t)`, publish `llm.chunk { delta }`
   - At end, publish `llm.done { text }`
   TTS (05) will consume `llm.chunk` and start synthesizing sentence-by-sentence.

4. **Sentence chunker** — TTS sounds bad mid-word. Add `src/{PROJECT_NAME}/llm/chunker.py` that buffers deltas and emits on sentence boundaries (`[.!?]` followed by space or EOS):
   ```python
   def sentences(stream):
       buf = ""
       for delta in stream:
           buf += delta
           while (m := _sent_end(buf)):
               yield buf[:m]; buf = buf[m:].lstrip()
       if buf.strip(): yield buf
   ```

5. **Guardrails**:
   - Rate limit: if last call was < 500ms ago, drop (debounce double-wake)
   - Cost cap: `max_tokens=512` by default, configurable
   - Telemetry: log (but don't transmit) token counts per turn to `~/.cache/{PROJECT_NAME}/usage.log`

## Files to create (explicit)
- `src/{PROJECT_NAME}/llm/__init__.py`, `anthropic_brain.py`, `chunker.py`, `system_prompt.py`
- (Update) `pipeline/orchestrator.py`

## Success criteria
```bash
. .venv/bin/activate
ruff check src
# Chunker splits sentences correctly from a streaming-like iterator
python -c "
from {PROJECT_NAME}.llm.chunker import sentences
it = iter(['Hello. ', 'How are ', 'you today? Good', '.'])
out = list(sentences(d for d in it))
print(out)
assert len(out) >= 3
" && echo "chunker: PASS" || echo "chunker: FAIL"
# Brain constructs without calling the API (lazy clients)
python -c "from {PROJECT_NAME}.llm.anthropic_brain import AnthropicBrain; AnthropicBrain(); print('ok')" | grep -q ok && echo "brain-init: PASS" || echo "brain-init: FAIL"
# Optional live probe when key is set
if [ -n "$ANTHROPIC_API_KEY" ]; then
  python -c "
import asyncio
from {PROJECT_NAME}.llm.anthropic_brain import AnthropicBrain
async def run():
    b = AnthropicBrain()
    chunks = []
    async for c in b.stream('say hi in 3 words'): chunks.append(c)
    print('live:', ''.join(chunks)[:40])
asyncio.run(run())
" && echo "live-llm: PASS" || echo "live-llm: FAIL"
fi
```
Both offline `PASS` lines required; `live-llm` required if `ANTHROPIC_API_KEY` is set.

## Git
```bash
git add -A && git commit -m "feat(04): streaming LLM brain + sentence chunker"
```
