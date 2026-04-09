# V1.2 Robustness Pass — What Changed

> **Backwards-compatible hardening of the v1 pipeline.** No model swap, no architectural changes, no new dependencies. The script at `scripts/real_sprite_pipeline.py` is now **1940 lines, 49 functions** (up from 1185 at the start of this pass — ~755 lines of targeted robustness work).

This pass is split into two phases: the **initial robustness pass** (14 improvements focused on output quality and internal correctness) and the **GPT review fixes** (12 items from an external code review that caught several real bugs and architectural gaps).

---

## Phase 1: Initial robustness pass

**Output quality**: ring-sampling corner color detection (handles edge-touching sprites); 3-stage chroma key (flood → HSV fallback → smart component filter); adaptive alpha binarization threshold (preserves thin details); cross-frame palette lock (byte-identical colors across frames).

**Animation polish**: sway doubled to 2px; variable per-frame durations (rest frames held 1.5× longer); `assemble_gif` accepts per-frame durations.

**Smart retry**: pre-flight trademark scrub; remediation hints on every quality gate; semantic-failure retry with hint injection via `CRITICAL:` clause; `generate_with_retries` accepts `reinforce` param.

**Debuggability**: structured event log shipping in result JSON; output file auto-pruning (hardened significantly in Phase 2); pipeline version tag.

---

## Phase 2: GPT review fixes (all 12 items)

### GPT #1: Vertex location host bug — FIXED
Real deployment bug. Both hardcoded hosts (generation endpoint AND the VLM gate endpoint; GPT only caught one of two) now use `f"https://{VERTEX_LOCATION}-aiplatform.googleapis.com"`. Changing `GEMINI_VERTEX_LOCATION` now actually changes the host.

### GPT #2: Structured `PipelineError` — DONE
New `PipelineError(Exception)` class with `kind`, `detail`, `retryable` fields. Every transport raise site migrated. Retry decisions now key on `e.retryable` instead of substring matching over exception messages. Zero `raise RuntimeError` lines remain in the file.

| Kind | Retryable | Trigger |
|---|---|---|
| `missing_oauth_env` | No | Required env var unset |
| `rate_limited` | Yes | HTTP 429 |
| `auth_error` | No | HTTP 401/403 |
| `gemini_server_error` | Yes | HTTP 5xx |
| `gemini_http_{code}` | No | HTTP 4xx (other) |
| `network_error` | Yes | URLError |
| `timeout` | Yes | TimeoutError |
| `filter_blocked` | Yes | Gemini safety filter |
| `empty_response` | Yes | No inlineData in candidate |
| `image_too_small` | Yes | < 64×64 after decode |

### GPT #3: Pipeline contract/version metadata — DONE
```python
PIPELINE_BACKEND = "vertex-ai-oauth"
PIPELINE_CONTRACT_VERSION = "sprite-pipeline.v1"
PIPELINE_VERSION = "v1.2-robust"
```
Emitted in every response envelope (success and error).

### GPT #4: Semantic retry requires algorithmic pass — DONE
Was: retry fires whenever VLM gate fails with a remediation hint.
Now: retry requires `algo_pass = all(c["pass"] for c in checks if c["name"] != "semantic")`. If the sprite is broken in ways algorithmic gates catch, no Gemini call burns on a retry that can't fix the underlying problem.

### GPT #5: LCC filter less destructive — DONE (highest-risk visual bug of the review)
Was: naive `_largest_connected_component()` silently destroyed wings, staffs, capes, floating props, disconnected limbs.
Now: `keep_primary_and_nearby_components(mask, min_area_ratio=0.02, max_gap_ratio=0.08)` — keeps the primary blob PLUS any component that is either at least 2% of the primary's size OR within 8% of the image diagonal from the primary's bbox. Drops only tiny far-away speckle. Old name preserved as alias for backwards compat.

### GPT #6: Baseline alignment after frame synthesis — DONE
New `align_frames_to_baseline()` function. Finds each frame's bottom-most opaque row, picks the max as target baseline, shifts each frame down by `(target - frame_bottom)`, pads canvas vertically. **Verified**: all 4 self-test frames share `bottom_opaque_row=71` exactly. Character breathes in place without bbox jitter.

### GPT #7: Block size detection guards — DONE
`detect_block_size` now requires at least 12 mostly-opaque blocks before trusting a candidate's variance score, AND constrains candidates to `0.5 * expected_scale` to `2.0 * expected_scale` where `expected_scale = long_edge / target_px`. Falls through to unconstrained set if no candidates pass the filter.

### GPT #8: JSON contract freeze — DONE
Success envelope:
```json
{
  "contract_version": "sprite-pipeline.v1",
  "backend": "vertex-ai-oauth",
  "pipeline_version": "v1.2-robust",
  "status": "ok",
  "title": "...", "asset_path": "...", "checks": [...],
  "events": [...], "metadata": {...}
}
```

Error envelope (verified empirically against GPT's specified schema):
```json
{
  "contract_version": "sprite-pipeline.v1",
  "backend": "vertex-ai-oauth",
  "pipeline_version": "v1.2-robust",
  "status": "error",
  "error": {
    "kind": "missing_oauth_env",
    "message": "GEMINI_VERTEX_PROJECT is not set",
    "retryable": false
  }
}
```

Traceback only included when `SPRITE_DEBUG=1`. All four error sites in `main()` use the `_error_response()` helper.

### GPT #9: Pruning safer defaults — DONE
- **Default flipped to `0`** (disabled) — pruning is now opt-in
- **Filename pattern match**: only files matching `^\d{13}-[0-9a-f]+-.+\.(gif|png)$` are touched
- **Path depth sanity check**: refuses to prune paths shallower than 3 segments
- **OSError guard**: filesystem oddities fall through to "do nothing"

### GPT #10: `pick_chat_response` marked as presentation — DONE
Comment added; no file reorg.

### GPT #11: VLM endpoint/model configurable — DONE
New env vars: `SPRITE_VLM_MODEL` (default `gemini-2.5-flash`), `SPRITE_VLM_LOCATION` (default `VERTEX_LOCATION`), `SPRITE_GEMINI_MODEL` (default `gemini-2.5-flash-image` — lets you swap in `gemini-3-pro-image-preview` for v2 testing without code edits).

### GPT #12: Trademark scrub stays, `title_case` marked presentation — DONE
Trademark scrub is policy (affects generation), stays in pipeline. `title_case` is cosmetics, marked demo-only.

---

## Environment variables (complete list)

### Core Vertex OAuth (required)
| Variable | Default | Purpose |
|---|---|---|
| `GEMINI_OAUTH_CLIENT_ID` | required | Vertex OAuth client ID |
| `GEMINI_OAUTH_CLIENT_SECRET` | required | Vertex OAuth client secret |
| `GEMINI_OAUTH_REFRESH_TOKEN` | required | Vertex OAuth refresh token |
| `GEMINI_VERTEX_PROJECT` | required | Vertex project ID |
| `GEMINI_VERTEX_LOCATION` | `us-central1` | Vertex location (used for BOTH host and path now) |

### Model selection (new, env-driven)
| Variable | Default | Purpose |
|---|---|---|
| `SPRITE_GEMINI_MODEL` | `gemini-2.5-flash-image` | Image generation model |
| `SPRITE_VLM_MODEL` | `gemini-2.5-flash` | Semantic verification model |
| `SPRITE_VLM_LOCATION` | `= GEMINI_VERTEX_LOCATION` | VLM endpoint location |

### Pipeline tuning
| Variable | Default | Purpose |
|---|---|---|
| `SPRITE_TARGET_PX` | `96` | Target game-resolution long edge |
| `SPRITE_PALETTE_COLORS` | `16` | Palette lock color count |
| `SPRITE_FRAMES` | `4` | Frames in breathing loop |
| `SPRITE_FRAME_MS` | `200` | Base frame duration (rest frames auto 1.5×) |
| `SPRITE_RETRY_BUDGET` | `3` | Generation retries on retryable errors |

### Behavior toggles
| Variable | Default | Purpose |
|---|---|---|
| `SPRITE_DEBUG` | unset | Verbose logging + tracebacks in error envelopes |
| `SPRITE_ENABLE_VLM_GATE` | `1` | Run the Gemini Vision semantic check |
| `SPRITE_SEMANTIC_RETRY` | `1` | Auto-retry once with hint if VLM gate fails (and algo gates pass) |
| `SPRITE_MAX_OUTPUTS` | `0` | Keep only N most recent generations (0 = DISABLED, opt-in for safety) |

---

## Verification summary

**End-to-end verified in session**:
- Syntax parse clean: 49 functions, 1940 lines
- Self-test passes all 4 algorithmic gates
- Cross-frame palette lock: all 4 frames share identical 6-color palette (union = intersection)
- Baseline alignment: all 4 frames share `bottom_opaque_row=71` exactly
- Sine direction: frame 0 rest, frame 1 up, frame 2 rest, frame 3 down
- Variable durations in GIF: 300ms/200ms/300ms/200ms
- Trademark detection: correctly flags spider-man, mario, pikachu, harry potter
- Pre-flight scrub: "a chibi mario jumping" auto-rewrites on first call
- Reinforce injection: appends `CRITICAL: ...` correctly
- Quality gate remediation: failing gates return actionable hints, passing gates return `None`
- Output pruning: 28 files in 7 groups pruned to 12 in 3 groups with newest kept
- **PipelineError propagation**: deliberate `missing_oauth_env` failure traces correctly through every layer
- **Structured error envelope**: empirically matches GPT's specified schema

**NOT verified (requires real Gemini call on PC)**:
- Semantic-retry loop end-to-end with real VLM failure + new `algo_pass` precondition
- HSV chroma fallback and `keep_primary_and_nearby_components` against real multi-character model output
- Pre-flight trademark scrub against a live Gemini generation

All three are structurally sound and tested in isolation. The first real generation on your PC is the right place to confirm them under live conditions. The structured event log will make debugging immediate.

---

## How to run it on the PC

```bash
# 1. Drop the tarball in place
cd /home/geni
tar -xzf briefcase-sprite-demo-v1.2.tar.gz
cd briefcase-sprite-demo

# 2. Confirm the pipeline parses and the self-test passes (no Gemini call)
python3 scripts/real_sprite_pipeline.py --self-test

# 3. Install Node deps
npm install

# 4. Launch the server
set -a && source .env && set +a && npm start

# 5. Open http://localhost:3001 and type a description
#    OR hit the pipeline directly via stdin JSON:
echo '{"prompt":"a chibi fox knight","style_lock":{},"output_dir":"./data/generated","job_id":"test1"}' | \
  env $(grep -v '^#' .env | xargs) python3 scripts/real_sprite_pipeline.py
```

The stdin/stdout contract is frozen at `sprite-pipeline.v1`. Existing Node consumers that access `asset_path`, `checks`, `metadata` continue to work unchanged — those fields are present in both the old and new schemas. New consumers can branch on `status: "ok" | "error"` and gate on `contract_version` if they need to.

To enable output pruning (opt-in since v1.2), set `SPRITE_MAX_OUTPUTS=50` in your `.env`.
