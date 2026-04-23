# 06 — Menubar orb UI (SwiftUI)

## Objective
A lightweight macOS menubar app that shows the assistant's state via an animated orb — idle / listening / thinking / speaking — driven by events from the Python daemon over a local Unix socket.

## Tech stack
- SwiftUI + `NSStatusItem` (menubar)
- Local IPC via Unix domain socket at `~/Library/Application Support/{PROJECT_NAME}/orb.sock`
- Newline-delimited JSON events

## Prerequisites
- 05-tts complete, end-to-end voice loop works in the CLI

## Tasks (do in order)

1. **Socket protocol** — Python side (`src/{PROJECT_NAME}/ipc/socket_broadcaster.py`):
   ```python
   import asyncio, json, os, pathlib
   class OrbBroadcaster:
       def __init__(self, path: str) -> None:
           self.path = path; self.clients: set[asyncio.StreamWriter] = set()
       async def start(self):
           pathlib.Path(self.path).unlink(missing_ok=True)
           server = await asyncio.start_unix_server(self._accept, self.path)
           os.chmod(self.path, 0o600)
           return server
       async def _accept(self, reader, writer):
           self.clients.add(writer)
           try: await reader.read()  # keep alive
           finally: self.clients.discard(writer); writer.close()
       async def publish(self, state: str, payload: dict | None = None):
           line = (json.dumps({"state": state, "payload": payload or {}}) + "\n").encode()
           for w in list(self.clients):
               try: w.write(line); await w.drain()
               except Exception: self.clients.discard(w)
   ```
   Map pipeline events → states: `idle` (default), `listening` (after wake, during STT), `thinking` (during LLM), `speaking` (during TTS).

2. **Xcode project** — `orb/{PROJECT_NAME}Orb.xcodeproj` (SwiftUI Multiplatform → macOS only). Make it an "Agent" app:
   - `Info.plist`: `LSUIElement = YES` (no Dock icon)
   - Sandboxing OFF (we need to read a Unix socket at a user-chosen path)

3. **Menubar view** — `AppDelegate.swift`:
   ```swift
   class AppDelegate: NSObject, NSApplicationDelegate {
     var statusItem: NSStatusItem!
     func applicationDidFinishLaunching(_ n: Notification) {
       statusItem = NSStatusBar.system.statusItem(withLength: 32)
       let view = NSHostingView(rootView: OrbView())
       view.frame = NSRect(x: 0, y: 0, width: 28, height: 22)
       statusItem.button?.addSubview(view)
     }
   }
   ```
   `OrbView` is a circle whose color and pulse-speed depend on `@EnvironmentObject var state: StateReader`.

4. **Socket reader** — `StateReader.swift`:
   ```swift
   @MainActor class StateReader: ObservableObject {
     @Published var state: String = "idle"
     func start(path: String) { /* open socket, read line-by-line, update state */ }
   }
   ```
   Reconnect loop with 1s backoff on disconnect. Never block the UI thread.

5. **Animation mapping**:
   - `idle` → dim grey, no motion
   - `listening` → soft blue pulse (1.5s period)
   - `thinking` → yellow shimmer (fast)
   - `speaking` → green waveform-like scale, period tied to audio

## Files to create (explicit)
- `src/{PROJECT_NAME}/ipc/__init__.py`, `socket_broadcaster.py`
- (Update) `pipeline/orchestrator.py` — map events to broadcaster calls
- `orb/{PROJECT_NAME}Orb.xcodeproj` + sources:
  - `{PROJECT_NAME}OrbApp.swift`, `AppDelegate.swift`, `OrbView.swift`, `StateReader.swift`, `Info.plist`

## Success criteria
```bash
. .venv/bin/activate
# Broadcaster starts without crashing and writes to a socket
python -c "
import asyncio, os, tempfile
from {PROJECT_NAME}.ipc.socket_broadcaster import OrbBroadcaster
async def run():
    path = os.path.join(tempfile.mkdtemp(), 'orb.sock')
    b = OrbBroadcaster(path); srv = await b.start()
    assert os.path.exists(path)
    await b.publish('idle'); srv.close()
    print('ipc-ok')
asyncio.run(run())
" | grep -q ipc-ok && echo "ipc: PASS" || echo "ipc: FAIL"
# Xcode project opens (syntax check via xcodebuild)
xcodebuild -list -project orb/{PROJECT_NAME}Orb.xcodeproj >/dev/null 2>&1 && echo "xcode: PASS" || echo "xcode: FAIL"
# Build the orb
xcodebuild -project orb/{PROJECT_NAME}Orb.xcodeproj -scheme {PROJECT_NAME}Orb -configuration Release build \
  CODE_SIGN_IDENTITY="-" CODE_SIGNING_REQUIRED=NO >/tmp/xcb.$$ 2>&1 \
  && echo "build: PASS" || { tail -20 /tmp/xcb.$$; echo "build: FAIL"; }
rm -f /tmp/xcb.$$
```
All three `PASS` lines required.

## Git
```bash
git add -A && git commit -m "feat(06): menubar orb UI + socket IPC"
```
