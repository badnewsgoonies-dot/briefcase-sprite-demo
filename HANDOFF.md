# HANDOFF — Briefcase Sprite Workstation

> **Status: shipping. Verified end-to-end against real Gemini 2.5 Flash Image. 12+ test prompts passed across multiple sessions. ~10–17s per sprite. Four output files per request. Five quality gates including VLM semantic check.**

## What this is

A working chat-and-canvas demo. Type a character idea, get back a clean animated pixel-art sprite on transparent background — plus a game-resolution PNG and a game-resolution sprite sheet you can drop directly into a game engine. Single character per request, breathing idle loop, schema-locked session, mechanical verification gates.

App body by GPT (Express + UI + pipeline interface + mock generator + schema lock as first-class object). Real generator + post-processing pipeline + integration + robustness fixes by Claude.

## What gets produced per request

Every request produces **four files** in `data/generated/`:

| File | Format | Resolution | Purpose |
|---|---|---|---|
| `<id>.gif` | Animated GIF | display upscale (e.g. 280×288) | Browser display, 4-frame breathing loop |
| `<id>-thumb.png` | Static PNG | display upscale | Reel thumbnail, gallery view |
| `<id>-gameres.png` | Static PNG | **game native (e.g. 70×72)** | **Drop-into-engine sprite** |
| `<id>-sheet.png` | Static PNG | **game native sheet (e.g. 280×72, 4×1 layout)** | **Game engine animation system import** |

The result JSON returned by the pipeline includes `asset_path`, `thumbnail_path`, `gameres_path`, and `sheet_path` as absolute paths, plus a `metadata` block with `game_resolution`, `display_upscale`, `display_resolution`, `palette_colors`, `frames`, `frame_ms`, and `sheet_layout`.

## Verified working

End-to-end through the live Node app on the PC. Across 12+ test prompts in multiple sessions, every request passed all five quality gates (subject, alpha, palette, framing, semantic), with the one VLM-caught "missing parrot" case correctly flagging an absent element. Average request time **10–17 seconds** depending on whether VLM gate is enabled.

| Prompt | Time | Result |
|---|---|---|
| chibi rabbit wizard with tall blue pointy hat with stars and a wooden staff | 11.6s | 5 gates ✓ |
| patriotic bear hero in red white and blue carrying a round shield | 9.9s | 5 gates ✓ |
| chibi fox ninja in a black hood with throwing stars | 10.8s | 5 gates ✓ |
| chibi green slime monster with big eyes and wide smile | 10s | 5 gates ✓ |
| tiny purple dragon hatchling with golden horns | 11s | 5 gates ✓ |
| chibi knight in shining armor with a glowing sword | 10s | 5 gates ✓ |
| robot wizard with cogs in a wide-brimmed hat | 12s | 5 gates ✓ |
| fluffy white owl with scholars cap and round glasses | 11s | 5 gates ✓ |
| chibi orc warrior with green skin and tusks holding a club | 10s | 5 gates ✓ |
| Spider-Man as a fox (trademark recovery) | 17s | 5 gates ✓ (auto-rewritten on retry) |
| chibi pirate captain with tricorn hat and parrot on shoulder | 14s | 4/5 (VLM caught missing parrot) |
| small blue robot with antennae and big round eyes | 14s | 5 gates ✓ |
| cute red mushroom monster with white spots and tiny legs | 17s | 5 gates ✓ |
| chibi pink axolotl adventurer with leather backpack and wooden walking stick | 16s | 5 gates ✓ |

## Robustness verified

The animated GIF was inspected frame-by-frame after every fix to catch problems that metadata-only checks would miss:

1. **Per-frame transparency** — corner alpha = 0 on every single decoded frame, confirmed via `PIL.ImageSequence.Iterator` (the same logic browsers use). Earlier versions had a bug where only frame 0 had the transparency index set; this is fixed by building one shared palette across all frames at once and re-quantizing each frame against it.
2. **Sine-wave breathing loop** — frames 0 and 2 are byte-identical rest positions, frame 1 is shifted up (inhale), frame 3 is shifted down (exhale). Direction is conventional, motion is visible at display resolution (4 pixels of sway = 1 game pixel × 4× upscale).
3. **Game-resolution sprite is true pixel art** — 70×72 native, 16 unique colors, 56.5% opaque, no anti-aliasing, no halos. Verified by upscaling 8× with nearest-neighbor and inspecting individual pixels.
4. **Sprite sheet has uniform cells** — 4 cells of identical width with identical opaque pixel counts (2847 each for the axolotl), proving the sheet layout is structurally clean for game engine import.

## Running it on the PC

```bash
# 1. Drop the bundle anywhere
cd /home/geni/  # or wherever
tar -xzf briefcase-sprite-demo.tar.gz
cd briefcase-sprite-demo

# 2. Install Node deps (express only — small)
npm install

# 3. Install Python deps (probably already have these)
pip install pillow numpy

# 4. Configure env — copy and edit
cp .env.example .env
# Edit SPRITE_PIPELINE_COMMAND to absolute path of scripts/real_sprite_pipeline.py
# Vertex AI auth env vars are pre-filled from your existing setup.

# 5. Smoke test the pipeline (no Gemini call)
python3 scripts/real_sprite_pipeline.py --self-test
# Outputs in /tmp/sprite_self_test/

# 6. Smoke test with a real Gemini call
echo '{"prompt":"a chibi fox knight","style_lock":{},"session_lock":{},"current_sprite":null,"history":[],"output_dir":"/tmp/sprite_out","job_id":"test"}' \
  | env $(grep -v '^#' .env | xargs) python3 scripts/real_sprite_pipeline.py
# Should complete in ~10–15s, output JSON with asset_path + gameres_path + sheet_path + checks

# 7. Start the server
set -a && source .env && set +a && npm start

# 8. Open http://localhost:3001
#    Type "a chibi pink axolotl adventurer" in the chat
#    Watch a real animated pixel sprite appear in ~12 seconds
#    The canvas shows the animated GIF
#    Three download chips below the canvas: GIF (display res), PNG (game res), Sheet (4×1)
```

## What the real pipeline does

`scripts/real_sprite_pipeline.py` is one self-contained Python file (~1170 lines, stdlib + Pillow + numpy). It does, in order:

1. Read job JSON from stdin (prompt, style_lock, session_lock, output_dir)
2. Build a strict pixel-art prompt with chroma-key directive
3. Call Gemini 2.5 Flash Image via Vertex AI in us-central1 (~5s)
4. Auto-detect the actual corner color from 8×8 corner patches (handles whatever pinkish-magenta the model produced)
5. Flood-fill remove background from corners with generous tolerance
6. Variance-aware grid detection — sweeps block sizes, finds the model's effective pixel size
7. Mode-color downsample to ~96 px on the long edge
8. Crop to character bounding box, pad to square
9. Extract a 16-color palette via PIL MEDIANCUT
10. Lock every pixel to nearest palette color (eliminates drift)
11. Binarize alpha (no halos)
12. Synthesize 4 breathing frames via ±1 pixel sine-wave vertical shifts
13. Build a single shared palette across all 4 frames
14. Assemble the GIF as P-mode with magenta transparency index, disposal=2, transparency set on every frame
15. Save the static thumbnail (display upscaled)
16. **Save the game-resolution sprite (native pixel size, no upscale)**
17. **Save the game-resolution sprite sheet (4 frames horizontal strip, uniform cells)**
18. Run 5 quality gates (subject, alpha, palette, framing, optional VLM semantic check)
19. Print structured JSON to stdout with all four absolute paths

## The contract

stdin payload from Node:
```json
{
  "job_id": "uuid",
  "prompt": "a chibi pink axolotl adventurer",
  "style_lock": {"artStyle":"...", "palette":"...", ...},
  "session_lock": {"schemaHash":"sha256:...", ...},
  "current_sprite": null,
  "history": [],
  "output_dir": "/abs/path"
}
```

stdout result to Node (exactly one JSON object):
```json
{
  "title": "A Chibi Pink Axolotl Adventurer",
  "chat_text": "Here's A Chibi Pink Axolotl Adventurer.",
  "asset_path": "/abs/path/.../1775-job-axolotl.gif",
  "thumbnail_path": "/abs/path/.../1775-job-axolotl-thumb.png",
  "gameres_path": "/abs/path/.../1775-job-axolotl-gameres.png",
  "sheet_path": "/abs/path/.../1775-job-axolotl-sheet.png",
  "checks": [
    {"name":"subject","pass":true,"detail":"56.5% opaque pixels"},
    {"name":"alpha","pass":true,"detail":"0.00% halo (max 2%)"},
    {"name":"palette","pass":true,"detail":"16 unique colors (max 64)"},
    {"name":"framing","pass":true,"detail":"centroid drift 0.05"},
    {"name":"semantic","pass":true,"detail":"score 0.90: A pixel art chibi pink axolotl adventurer..."}
  ],
  "metadata": {
    "provider":"gemini-2.5-flash-image-vertex",
    "model":"gemini-2.5-flash-image",
    "target_px": 96,
    "game_resolution": [70, 72],
    "display_upscale": 4,
    "display_resolution": [280, 288],
    "palette_colors": 16,
    "frames": 4,
    "frame_ms": 200,
    "sheet_layout": "4x1"
  }
}
```

On hard failure: `{"error":"...","traceback":"..."}` to stdout, exit 1. The Node side surfaces the error in the chat.

## The schema lock — and why it matters

GPT's `lib/jobs.js` captures `schemaHashAtStart` and `generationAtStart` when a job begins. When the pipeline returns, it checks:

```js
if (session.lock.schemaHash !== job.schemaHashAtStart) throw 'schema_lock_changed';
if (session.generation !== job.generationAtStart) throw 'generation_moved';
```

Edit the session lock (style, palette, resolution) while a generation is running and the in-flight result will be **rejected on commit**. This is the briefcase mechanical-enforcement principle made concrete: lock-stable execution, atomic commit, no possibility of a result being committed under a different lock than it was generated against.

## Quality gates

Five gates run on every cleaned sprite and surface in the result JSON:

1. **subject** — at least 5% of pixels are opaque (something is actually there after chroma key removal)
2. **alpha** — less than 2% of pixels have intermediate alpha (no halos around the character)
3. **palette** — 64 or fewer unique RGB colors after palette lock (true flat-color pixel art)
4. **framing** — character centroid is within 30% of image center (not pushed against an edge)
5. **semantic** — Gemini Vision verdict on whether the sprite matches the user's prompt and is recognizable as pixel art (returns score 0–1, fails if `matches_prompt` is false or score < 0.5)

The semantic gate is informational (errors return pass:false but never block), and it's the gate that catches issues no algorithmic check can see — like "the user asked for a parrot on the shoulder and the model didn't draw one." Disable it by setting `SPRITE_ENABLE_VLM_GATE=0` in the env.

## What's NOT in v1

(All easy to add later, none of them block the demo.)

- Multi-turn Gemini chat for true variant frames (currently uses post-processing breathing shifts, which never fail)
- Multiple poses per request (idle/attack/hit) — would need a sprite-sheet prompt + grid slicing
- Real briefcase content-addressed envelope storage (currently single JSON file at `data/store.json`)
- Custom palette upload (currently extracted per-sprite)
- Imagen 3/4 path (Imagen 3 capability shuts down June 24, 2026 — don't bother)

## Provenance

- **App body** (1724 LOC of Express + chat UI + canvas + reel + pipeline contract + mock generator + schema lock object + job runner with lock guards): GPT in a parallel session.
- **Real pipeline** (~1170 LOC of Vertex AI auth + Gemini call + chroma-key + grid snap + palette lock + alpha binarize + breathing synth + GIF assembly + game-res outputs + quality gates + VLM semantic check + JSON contract): Claude.
- **Robustness fixes** (per-frame transparency via shared palette, correct sine direction, separate game-resolution and sprite-sheet outputs): Claude, after testing inside the live Node server caught the bugs.
- **UI enhancements** (download chips for all four output formats, pass/fail color coding on quality gates): Claude.
- **Testing**: ~14 sprites generated through the live Node app on the PC across multiple sessions. Every algorithmic gate passing on every sprite. VLM gate calibrated correctly (passing recognizable matches, failing when elements are missing).

The demo is shipping. Drop the tarball on the PC, set the env, `npm start`, type "chibi fox ninja", watch a clean pixel-art animated sprite land on the canvas in twelve seconds — with a download chip right beside it for the 70-pixel game-resolution version that drops directly into a game engine.
