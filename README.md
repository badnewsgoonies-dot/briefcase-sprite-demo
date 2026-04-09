# Briefcase Sprite Workstation

A chat-and-canvas demo: type a character idea, get back an animated pixel-art sprite. Single character per request, breathing idle loop, schema-locked session, mechanical verification gates.

> **What this is:** A working integration of two pieces — GPT's Express + chat UI + canvas + reel + pipeline interface (the app body), and a real Python sprite generator that calls Gemini 2.5 Flash Image via Vertex AI and post-processes the output into clean game-ready pixel art (the missing piece).

---

## What you get

- **UI**: single-page web app with chat, large current sprite canvas, persistent reel of prior sprites, session lock editor. Built by GPT.
- **Backend**: Express server, file-persisted store, job runner with schema-lock enforcement, generation guarding. Built by GPT.
- **Real generator**: 700-line Python script that calls Gemini 2.5 Flash Image, runs variance-aware grid snapping, palette extraction + lock, alpha binarization, and synthesizes a 4-frame breathing GIF. Built fresh, in this drop.
- **Mock generator**: still included as fallback. Set `PIPELINE_MODE=mock` for placeholder GIFs, `PIPELINE_MODE=command` for the real one.
- **Quality gates**: four algorithmic checks (subject present, alpha purity, palette size, framing) baked into every result.

---

## Quick start

### Option A — Mock pipeline (no auth, instant)

```bash
cd briefcase-sprite-demo
npm install
PIPELINE_MODE=mock npm start
```

Open <http://localhost:3000>, type "Spider-Man as a fox", get a placeholder GIF in ~1 second. Use this to verify the UI shape feels right.

### Option B — Real pipeline (Gemini 2.5 Flash Image via Vertex AI)

```bash
cd briefcase-sprite-demo
npm install
cp .env.example .env
# Edit .env to set SPRITE_PIPELINE_COMMAND to the absolute path of
# scripts/real_sprite_pipeline.py
chmod +x scripts/real_sprite_pipeline.py

# Verify the pipeline works standalone (no Gemini call, exercises post-processing)
python3 scripts/real_sprite_pipeline.py --self-test

# Verify a real Gemini call (this hits the API, takes ~25 seconds)
GEMINI_OAUTH_CLIENT_ID=... \
GEMINI_OAUTH_CLIENT_SECRET=... \
GEMINI_OAUTH_REFRESH_TOKEN=... \
GEMINI_VERTEX_PROJECT=... \
SPRITE_DEBUG=1 \
echo '{"prompt":"a chibi fox knight","style_lock":{"artStyle":"muted pixel art","palette":"autumn dusk"},"session_lock":{"schemaHash":"sha256:test"},"current_sprite":null,"history":[],"output_dir":"/tmp/sprite_out","job_id":"test"}' \
| python3 scripts/real_sprite_pipeline.py

# Start the server with all env vars exported
source .env && export $(grep -v '^#' .env | xargs) && npm start
```

Open <http://localhost:3000>, type a character description, watch a real animated pixel sprite appear in ~25 seconds.

---

## Architecture in three sentences

1. **The Node app** (`server.js`, `lib/`, `public/`) is a stateless deterministic switchboard. It accepts chat input, resolves it against current focus, captures the schema lock and generation counter, kicks off a background job, and commits the result atomically — but only if the lock and generation haven't moved since the job started. This is the briefcase architecture in miniature.
2. **The pipeline interface** (`lib/pipeline/commandPipeline.js`) is a thin process-spawn boundary. The Node side sends a JSON job payload on stdin, the Python side prints a JSON result on stdout. No SDK coupling, no shared state, no network. The contract is the API.
3. **The real pipeline** (`scripts/real_sprite_pipeline.py`) is one self-contained Python file. It hits Gemini 2.5 Flash Image via Vertex AI for the raw image, runs a deterministic post-processing chain (chroma key removal with auto-detected corner color → variance-aware grid snap → mode-color downsample → palette extract via PIL MEDIANCUT → palette lock via nearest-RGB → alpha binarization → 4-frame breathing synthesis via vertical sine-wave shifts → P-mode GIF assembly with magenta transparency index → algorithmic quality gates), and prints the result paths.

---

## The pipeline contract

The Node side calls the Python script with a JSON payload on **stdin**:

```json
{
  "job_id": "uuid",
  "prompt": "Spider-Man as a fox",
  "style_lock": {
    "artStyle": "muted pixel art",
    "palette": "autumn dusk",
    "resolution": "96x96",
    "animation": "4 frame breathing idle",
    "outputFormat": "gif"
  },
  "session_lock": {
    "schemaHash": "sha256:...",
    "allowedOps": ["generate_sprite", "revise_sprite", "focus_reel_item"],
    "invariants": ["output_must_be_gif", "result_must_include_thumbnail"]
  },
  "current_sprite": null,
  "history": [],
  "output_dir": "/abs/path/to/data/generated"
}
```

The Python script prints exactly one JSON object on **stdout**:

```json
{
  "title": "Spider-Man as a Fox",
  "chat_text": "Here's Spider-Man as a Fox.",
  "asset_path": "/abs/path/to/data/generated/1775609548286-job-spider-man.gif",
  "thumbnail_path": "/abs/path/to/data/generated/1775609548286-job-spider-man-thumb.png",
  "checks": [
    {"name": "subject", "pass": true, "detail": "23.4% opaque pixels"},
    {"name": "alpha", "pass": true, "detail": "0.00% halo (max 2%)"},
    {"name": "palette", "pass": true, "detail": "16 unique colors (max 64)"},
    {"name": "framing", "pass": true, "detail": "centroid drift 0.04 (max 0.30)"}
  ],
  "metadata": {
    "provider": "gemini-2.5-flash-image-vertex",
    "model": "gemini-2.5-flash-image",
    "target_px": 96,
    "palette_colors": 16,
    "frames": 4,
    "frame_ms": 200
  }
}
```

On unrecoverable failure the script prints `{"error": "...", "traceback": "..."}` and exits non-zero. The Node side surfaces the error in chat.

---

## How the post-processing works

1. **Chroma key removal**: Sample the four corners (8×8 patches), average them to detect the actual background color (Gemini often produces "pinkish-magenta" instead of pure `#FF00FF`), then flood-fill from the corners with a generous tolerance. Flood-fill containment means even with wide tolerance, only pixels *connected* to the corners are removed — disconnected character pixels of the same color survive.
2. **Variance-aware grid detection**: Sweep candidate block sizes (4, 8, 12, 16, 20, 24, 32, 40, 48, 64). For each, compute the mean intra-cell color variance over opaque blocks. Block size with the lowest variance is the model's effective "logical pixel" size — that's what we snap to.
3. **Mode-color downsample**: For each block in the snapped grid, take the most common color (binned to nearest 8 levels per channel for speed). Result is a clean small image where each output pixel is one solid flat color.
4. **Crop + pad**: Bounding-box crop around the opaque region, then pad to square with transparent pixels.
5. **Palette extract**: PIL's `quantize` with `MEDIANCUT` and no dither, drop the sentinel transparency color, take up to 16 colors.
6. **Palette lock**: Map every opaque pixel to nearest palette color in RGB space. Eliminates any post-quantization drift.
7. **Alpha binarize**: Force every alpha value to 0 or 255. No semi-transparency, no halos.
8. **Breathing animation**: Generate 4 frames by shifting the character pixels vertically along a sine wave (sway of 1 pixel). Pad first so nothing clips. This is bulletproof — same pixels, just shifted, so consistency across frames is guaranteed.
9. **GIF assembly**: Convert frames to P mode with shared palette, mark magenta as the transparency index, save with `disposal=2` so each frame replaces the last cleanly.
10. **Quality gates**: Four algorithmic checks return their results in the JSON. None of them block the output — they're informational, surfaced in the UI as confidence signals.

---

## Key files

| File | LOC | What it is |
|---|---|---|
| `server.js` | 171 | Express app, routes, state shipping |
| `lib/defaults.js` | 195 | `buildSessionLock` with sha256 hash, store init, prompt resolver |
| `lib/jobs.js` | 150 | Job runner with schema-lock + generation guards |
| `lib/persistence.js` | 24 | Single JSON file at `data/store.json` |
| `lib/pipeline/commandPipeline.js` | 94 | External command adapter (the contract boundary) |
| `lib/pipeline/mockPipeline.js` | 100 | Built-in placeholder generator |
| `lib/pipeline/index.js` | 10 | Factory: PIPELINE_MODE switch |
| `public/index.html` | 130 | Chat + canvas + reel + lock dialog |
| `public/styles.css` | 373 | UI styling |
| `public/app.js` | 269 | Client-side fetch, render, polling |
| `scripts/mock_sprite_generator.py` | 166 | PIL chibi placeholder generator |
| `scripts/real_sprite_pipeline.py` | ~700 | Gemini 2.5 Flash Image + post-processing |

---

## Schema lock — how it actually works

Every session carries a lock object built in `lib/defaults.js`:

```js
{
  version: 1,
  styleLock: { artStyle, palette, resolution, animation, outputFormat },
  allowedOps: ['generate_sprite', 'revise_sprite', 'focus_reel_item'],
  capabilities: { canvas: true, gallery: true, styleLockEditing: true },
  invariants: ['output_must_be_gif', 'result_must_include_thumbnail'],
  evidencePolicy: { generation: 'observed', revisions: 'derived' },
  schemaHash: 'sha256:<hex>'
}
```

The `schemaHash` is a SHA-256 of the canonicalized payload. When a job starts, the runner captures `schemaHashAtStart` and `generationAtStart`. When the pipeline returns, the runner checks:

```js
if (session.lock.schemaHash !== job.schemaHashAtStart) throw 'schema_lock_changed';
if (session.generation !== job.generationAtStart) throw 'generation_moved';
```

This is the briefcase mechanical-enforcement principle in concrete code. Edit the session lock mid-generation and the in-flight result will be rejected.

---

## Failure modes and recovery

| Failure | Detection | Recovery |
|---|---|---|
| Trademark / content filter | finishReason has PROHIBITED/FILTER/BLOCK | Retry with generic descriptor (Spider-Man → "anthropomorphic hero in red and black spandex with web pattern") |
| Auth failure | HTTP 401/403 | Print clear error, exit (no retry) |
| Rate limit | HTTP 429 | Sleep 5s × attempt, retry up to 2x |
| Network blip | URLError | Sleep 2s, retry |
| Empty image | image bytes empty after parse | Retry with adjusted prompt |
| No character after chroma removal | <5% opaque pixels | Quality gate fails, surfaced in checks |
| Schema lock changed mid-job | hash mismatch on commit | Reject result, surface in chat |

After `SPRITE_RETRY_BUDGET` (default 3) failed attempts, the script returns an error JSON and exits non-zero. The Node side surfaces this in the chat history.

---

## What's NOT in v1 (and where it would go)

- **Multi-turn chat for true variant frames** — would replace `synthesize_breathing_frames` with a Gemini chat session that asks for actual frame variants instead of post-processing shifts. The fallback path is the breathing-shift if the chat session fails, so this can be added without breaking the demo.
- **Multiple poses (idle/attack/hit)** — would extend the prompt template and the GIF would become a multi-row sheet. The grid layout would live in the session lock.
- **VLM verification** — would add a Gemini Vision call after post-processing that returns a structured JSON verdict on the cleaned sprite. Slot for this is the `checks` array; just append.
- **Real briefcase content-addressed envelopes** — the GPT app uses a single JSON store at `data/store.json`. To swap in real briefcase storage, replace `lib/persistence.js`. The contract is two functions: `loadStore()` and `saveStore(store)`.
- **Custom palette upload** — palette is currently extracted per-sprite. Would add a `palette` block to the style lock with a fixed RGB list, threaded through to the post-processor.
- **Imagen path** — the script could be swapped from Gemini to Imagen 4 by replacing the `gemini_generate_image` function. Imagen 3 capability shuts down June 24, 2026, so don't bother building a long-term dependency.

---

## Smoke tests

```bash
# Pure post-processing test (no Gemini, no auth needed)
python3 scripts/real_sprite_pipeline.py --self-test
# Outputs in /tmp/sprite_self_test/

# JSON contract test (requires Gemini auth env vars)
echo '{"prompt":"chibi fox","style_lock":{},"session_lock":{},"current_sprite":null,"history":[],"output_dir":"/tmp"}' \
  | SPRITE_DEBUG=1 python3 scripts/real_sprite_pipeline.py

# Backend smoke (requires server running)
npm run smoke
```

---

## License + provenance

Built collaboratively. App body (Express + UI + pipeline interface + mock + schema lock) by GPT in a parallel session. Real generator + post-processing pipeline + integration by Claude. Both pointed at the same target. Convergence as reliability primitive.
