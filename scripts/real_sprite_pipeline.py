#!/usr/bin/env python3
"""
Briefcase Real Sprite Pipeline.

Reads job JSON from stdin, generates an animated pixel-art sprite using
Gemini 2.5 Flash Image via Vertex AI, post-processes it into clean game-ready
pixel art, assembles a breathing-loop GIF, runs algorithmic quality gates,
and writes a result JSON to stdout matching the briefcase command-pipeline
contract (see lib/pipeline/commandPipeline.js).

Required environment variables:
    GEMINI_OAUTH_CLIENT_ID
    GEMINI_OAUTH_CLIENT_SECRET
    GEMINI_OAUTH_REFRESH_TOKEN
    GEMINI_VERTEX_PROJECT

Optional environment variables:
    GEMINI_VERTEX_LOCATION   default: us-central1
    SPRITE_TARGET_PX         default: 96 (final sprite resolution per side)
    SPRITE_PALETTE_COLORS    default: 16
    SPRITE_FRAMES            default: 4
    SPRITE_FRAME_MS          default: 200
    SPRITE_RETRY_BUDGET      default: 3
    SPRITE_DEBUG             default: 0  (set to 1 for stderr debug logs)

The script writes its outputs into the output_dir provided in the stdin
payload. It prints exactly one JSON object to stdout on success, or one
error JSON object on hard failure (and exits non-zero).

Self-test mode:
    python3 real_sprite_pipeline.py --self-test [path/to/test_input.png]

In self-test mode, the Gemini call is skipped and the post-processing
pipeline is exercised on a local test image. Useful for verifying the
pipeline before wiring it into the Node app.
"""

import argparse
import base64
import io
import json
import math
import os
import random
import re
import sys
import time
import traceback
import urllib.error
import urllib.request
from collections import deque
from pathlib import Path

# Hard dependencies — installed everywhere the user would run this
from PIL import Image, ImageDraw  # noqa: F401
import numpy as np


# ─────────────────────────────────────────────────────────────────────
# Configuration
# ─────────────────────────────────────────────────────────────────────

DEBUG = os.environ.get("SPRITE_DEBUG", "0") == "1"

# Frozen contract identity — Node consumers can gate on this if they need to
PIPELINE_BACKEND = "vertex-ai-oauth"
PIPELINE_CONTRACT_VERSION = "sprite-pipeline.v1"
PIPELINE_VERSION = "v1.2-robust"

VERTEX_LOCATION = os.environ.get("GEMINI_VERTEX_LOCATION", "us-central1")
GEMINI_MODEL = os.environ.get("SPRITE_GEMINI_MODEL", "gemini-2.5-flash-image")

# Semantic gate uses a separate model and location — configurable so tests
# and fallbacks don't require code edits
SEMANTIC_VLM_MODEL = os.environ.get("SPRITE_VLM_MODEL", "gemini-2.5-flash")
SEMANTIC_VLM_LOCATION = os.environ.get("SPRITE_VLM_LOCATION", VERTEX_LOCATION)

TARGET_PX = int(os.environ.get("SPRITE_TARGET_PX", "96"))
PALETTE_COLORS = int(os.environ.get("SPRITE_PALETTE_COLORS", "16"))
FRAMES = int(os.environ.get("SPRITE_FRAMES", "4"))
FRAME_MS = int(os.environ.get("SPRITE_FRAME_MS", "200"))
RETRY_BUDGET = int(os.environ.get("SPRITE_RETRY_BUDGET", "3"))

CHROMA_KEY = (255, 0, 255)  # magenta — fallback only; auto-detect is default
CHROMA_TOLERANCE = 90  # generous; flood-fill containment protects the character

# Display upscaling for the canvas thumbnail. The cleaned sprite is
# nearest-neighbor upscaled so it shows crisp pixels in the browser.
THUMB_UPSCALE = 4


class PipelineError(Exception):
    """
    Structured exception for pipeline errors. Replaces stringly error handling
    in the retry loop — retry decisions key on the `kind` field and the
    `retryable` flag, not on substring matching over error messages.
    """
    def __init__(self, kind: str, detail: str, retryable: bool = False):
        super().__init__(f"{kind}: {detail}")
        self.kind = kind
        self.detail = detail
        self.retryable = retryable

    def to_dict(self) -> dict:
        return {
            "kind": self.kind,
            "message": self.detail,
            "retryable": self.retryable,
        }


# ─────────────────────────────────────────────────────────────────────
# Logging (stderr only — stdout is reserved for the JSON contract)
# ─────────────────────────────────────────────────────────────────────

def log(msg):
    if DEBUG:
        print(f"[sprite] {msg}", file=sys.stderr, flush=True)


def log_always(msg):
    print(f"[sprite] {msg}", file=sys.stderr, flush=True)


# ─────────────────────────────────────────────────────────────────────
# Vertex AI auth
# ─────────────────────────────────────────────────────────────────────

_token_cache = {"access_token": None, "expires_at": 0.0}


def get_access_token():
    """Refresh-token → access-token, cached for ~50 minutes."""
    now = time.time()
    if _token_cache["access_token"] and now < _token_cache["expires_at"] - 60:
        return _token_cache["access_token"]

    client_id = os.environ.get("GEMINI_OAUTH_CLIENT_ID")
    client_secret = os.environ.get("GEMINI_OAUTH_CLIENT_SECRET")
    refresh_token = os.environ.get("GEMINI_OAUTH_REFRESH_TOKEN")
    if not all([client_id, client_secret, refresh_token]):
        raise PipelineError(
            "missing_oauth_env",
            "need GEMINI_OAUTH_CLIENT_ID, GEMINI_OAUTH_CLIENT_SECRET, GEMINI_OAUTH_REFRESH_TOKEN",
            retryable=False,
        )

    body = (
        f"client_id={client_id}&client_secret={client_secret}"
        f"&refresh_token={refresh_token}&grant_type=refresh_token"
    ).encode()
    req = urllib.request.Request(
        "https://oauth2.googleapis.com/token",
        data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read())
    except urllib.error.HTTPError as e:
        raise PipelineError(
            "oauth_refresh_failed",
            f"{e.code} {e.read().decode()[:200]}",
            retryable=(500 <= e.code < 600),
        )
    except urllib.error.URLError as e:
        raise PipelineError("oauth_network_error", str(e), retryable=True)

    _token_cache["access_token"] = data["access_token"]
    _token_cache["expires_at"] = now + int(data.get("expires_in", 3600))
    return _token_cache["access_token"]


# ─────────────────────────────────────────────────────────────────────
# Gemini 2.5 Flash Image client
# ─────────────────────────────────────────────────────────────────────

def gemini_generate_image(prompt: str, timeout: int = 60) -> tuple[Image.Image | None, str]:
    """
    Call Gemini 2.5 Flash Image. Returns (PIL.Image | None, finish_reason).
    Image is None on filter blocks or empty responses.
    Raises PipelineError for transport-level problems.
    """
    project = os.environ.get("GEMINI_VERTEX_PROJECT")
    if not project:
        raise PipelineError("missing_oauth_env",
                            "GEMINI_VERTEX_PROJECT is not set",
                            retryable=False)

    token = get_access_token()
    # Host and location must match — changing only one is the bug GPT review #1 caught.
    url = (
        f"https://{VERTEX_LOCATION}-aiplatform.googleapis.com/v1/projects/{project}"
        f"/locations/{VERTEX_LOCATION}/publishers/google/models/{GEMINI_MODEL}:generateContent"
    )

    body = json.dumps({
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {"responseModalities": ["IMAGE", "TEXT"]},
    }).encode()

    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read())
    except urllib.error.HTTPError as e:
        body_text = e.read().decode()[:300]
        if e.code == 429:
            raise PipelineError("rate_limited", body_text, retryable=True)
        if e.code in (401, 403):
            raise PipelineError("auth_error", f"{e.code} {body_text}", retryable=False)
        if 500 <= e.code < 600:
            raise PipelineError("gemini_server_error", f"{e.code} {body_text}", retryable=True)
        raise PipelineError(f"gemini_http_{e.code}", body_text, retryable=False)
    except urllib.error.URLError as e:
        raise PipelineError("network_error", str(e), retryable=True)
    except TimeoutError as e:
        raise PipelineError("timeout", str(e), retryable=True)

    candidates = data.get("candidates", [])
    if not candidates:
        return None, "no_candidates"

    finish_reason = candidates[0].get("finishReason", "UNKNOWN")
    parts = candidates[0].get("content", {}).get("parts", [])

    for p in parts:
        d = p.get("inlineData") or p.get("inline_data")
        if d and d.get("data"):
            img_bytes = base64.b64decode(d["data"])
            img = Image.open(io.BytesIO(img_bytes)).convert("RGBA")
            return img, finish_reason

    return None, finish_reason


# ─────────────────────────────────────────────────────────────────────
# Prompt builder
# ─────────────────────────────────────────────────────────────────────

PIXEL_ART_DIRECTIVE = (
    "STRICT 16-bit pixel art style. Each visible pixel is one solid flat color "
    "with NO anti-aliasing, NO gradients, NO blending, NO smooth shading, "
    "NO sub-pixel rendering, NO outlines smoothed. Limited palette of about "
    "{n_colors} distinct flat colors. Hard pixel edges only."
)

CHROMA_DIRECTIVE = (
    "The background must be a SOLID uniform color of bright pink or magenta "
    "(close to #FF00FF). The background must be completely flat with no "
    "patterns, no shading, no gradients. The character must NOT contain any "
    "pink or magenta pixels anywhere on its body. The character is centered "
    "in the image, full body visible, facing the camera, idle standing pose, "
    "flat lighting, no perspective, no shadow on the ground. The character "
    "must NOT touch the edges of the image."
)

GENERIC_FALLBACK_PATTERNS = [
    # Map common copyrighted character refs to generic descriptions
    (r"\bspider[\s-]?man\b", "an anthropomorphic hero in a red and black spandex costume with a stylized web pattern and white eye-lens mask"),
    (r"\bcaptain america\b", "a heroic figure in a blue, red and white patriotic costume with a round shield"),
    (r"\biron man\b", "a robotic armored hero in red and gold metallic plating with a glowing chest piece"),
    (r"\bbatman\b", "a brooding caped vigilante in a dark grey and black bat-themed suit with a pointed cowl"),
    (r"\bthor\b", "a muscular Norse warrior with long blond hair, a flowing red cape and a hammer"),
    (r"\bhulk\b", "a huge muscular green-skinned creature in torn purple shorts"),
    (r"\bsuperman\b", "a heroic figure in a blue suit with a red cape and yellow chest emblem"),
    (r"\bwonder woman\b", "a warrior princess in red, blue and gold armor with a tiara"),
    (r"\bdeadpool\b", "a wisecracking mercenary in a red and black mask and suit with two katanas"),
    (r"\bwolverine\b", "a gruff hero with bone claws extending from his fists, in a yellow and black suit"),
    (r"\bharry potter\b", "a young wizard with round glasses, a lightning scar and a school robe"),
    (r"\bmickey mouse\b", "a cartoon mouse with large round black ears, white gloves and red shorts"),
    (r"\bpikachu\b", "a small yellow electric rodent creature with red cheeks and a lightning-bolt tail"),
    (r"\bmario\b", "a chubby plumber in red overalls with a red cap and big mustache"),
]


def make_generic(prompt: str) -> str:
    """Replace known IP names with generic descriptors. Used on filter retries."""
    out = prompt
    for pat, replacement in GENERIC_FALLBACK_PATTERNS:
        out = re.sub(pat, replacement, out, flags=re.IGNORECASE)
    return out


def detect_trademark_terms(prompt: str) -> list[str]:
    """
    Return a list of trademark-adjacent terms found in the prompt, using the
    same pattern set as make_generic. Used for pre-flight scrubbing so the
    first generation attempt is already clean, saving ~10 seconds compared
    to letting the model trip the filter and retrying.
    """
    hits = []
    for pat, _replacement in GENERIC_FALLBACK_PATTERNS:
        m = re.search(pat, prompt, flags=re.IGNORECASE)
        if m:
            # Report the actual matched text (as found in the prompt), which is
            # always human-readable, unlike stripping escape chars from the pattern.
            hits.append(m.group(0))
    return hits


def build_prompt(user_prompt: str, style_lock: dict, generic: bool = False,
                 reinforce: str | None = None) -> str:
    """
    Compose the full generation prompt from user prompt + session style lock.

    Parameters:
      generic: if True, replace trademark terms with generic descriptions
      reinforce: optional string to inject as emphatic re-specification,
                 used when the VLM semantic gate catches a missing element
                 and we want to retry with explicit emphasis on what was missed
    """
    if generic:
        user_prompt = make_generic(user_prompt)
    else:
        # Pre-flight scrub: if trademark terms are detected, auto-apply generic
        # substitution without waiting for the filter to trip. Saves a round-trip.
        trademark_hits = detect_trademark_terms(user_prompt)
        if trademark_hits:
            log(f"pre-flight trademark scrub: found {trademark_hits}")
            user_prompt = make_generic(user_prompt)

    art_style = style_lock.get("artStyle", "muted pixel art")
    palette_desc = style_lock.get("palette", "rich limited palette")

    parts = [
        f"Pixel art game sprite: {user_prompt}.",
        PIXEL_ART_DIRECTIVE.format(n_colors=PALETTE_COLORS),
        f"Art style: {art_style}. Color mood: {palette_desc}.",
        CHROMA_DIRECTIVE,
        "The character occupies most of the frame vertically. "
        "Cute chibi proportions with large head are acceptable.",
    ]
    if reinforce:
        parts.append(f"CRITICAL: {reinforce}")
    return " ".join(parts)


# ─────────────────────────────────────────────────────────────────────
# Post-processing: chroma key removal
# ─────────────────────────────────────────────────────────────────────

def detect_corner_color(arr: np.ndarray, sample: int = 8) -> tuple[int, int, int]:
    """
    Detect the dominant background color using ring sampling around all four
    edges, not just the corners. This handles the edge case where a tall or
    wide sprite touches a corner directly: pure corner sampling would pick up
    character pixels and chroma key would fail.

    Strategy:
      1. Sample 8 patches per edge (8*4=32 patches total)
      2. For each patch, compute mean color + variance
      3. Filter out patches with high variance (likely contain character pixels)
      4. Return the median color across low-variance patches

    Falls back to simple corner mean if every patch is high-variance.
    """
    h, w = arr.shape[:2]
    s = min(sample, h // 4, w // 4)
    if s < 2:
        return (255, 0, 255)  # fallback

    patches = []
    # Top edge: 8 horizontally distributed patches
    for i in range(8):
        x = int(i * (w - s) / 7)
        patches.append(arr[:s, x:x + s, :3])
    # Bottom edge
    for i in range(8):
        x = int(i * (w - s) / 7)
        patches.append(arr[h - s:, x:x + s, :3])
    # Left edge: 8 vertically distributed patches (excluding corners we already have)
    for i in range(1, 7):
        y = int(i * (h - s) / 7)
        patches.append(arr[y:y + s, :s, :3])
    # Right edge
    for i in range(1, 7):
        y = int(i * (h - s) / 7)
        patches.append(arr[y:y + s, w - s:, :3])

    patch_means = []
    patch_vars = []
    for p in patches:
        flat = p.reshape(-1, 3).astype(np.float32)
        patch_means.append(flat.mean(axis=0))
        patch_vars.append(flat.var(axis=0).sum())

    patch_means = np.array(patch_means)
    patch_vars = np.array(patch_vars)

    # Low-variance patches are most likely to be pure background.
    # Threshold: bottom 50% by variance, with a floor of 8 patches kept.
    var_threshold = np.median(patch_vars)
    low_var_mask = patch_vars <= var_threshold
    if low_var_mask.sum() < 8:
        # Fall back to keeping the lowest-variance patches
        sorted_idx = np.argsort(patch_vars)
        low_var_mask = np.zeros(len(patches), dtype=bool)
        low_var_mask[sorted_idx[:8]] = True

    # Median across kept patches — robust to any single outlier
    clean_means = patch_means[low_var_mask]
    bg_color = np.median(clean_means, axis=0)
    return tuple(int(c) for c in bg_color)


def _hsv_background_mask(arr: np.ndarray, bg_rgb: tuple[int, int, int],
                         hue_tol_deg: float = 22.0, sat_min: float = 0.25,
                         val_min: float = 0.25) -> np.ndarray:
    """
    Build a background mask using HSV thresholding. More permissive than
    RGB distance because it tolerates lighting/noise variation in the
    generated background, and more restrictive than pure RGB because it
    uses the hue axis (which is what "green" or "magenta" fundamentally is).

    Returns a boolean mask: True where the pixel is background.
    """
    rgb = arr[:, :, :3].astype(np.float32) / 255.0
    r, g, b = rgb[:, :, 0], rgb[:, :, 1], rgb[:, :, 2]

    # HSV conversion (standard formulas)
    cmax = np.maximum(np.maximum(r, g), b)
    cmin = np.minimum(np.minimum(r, g), b)
    delta = cmax - cmin

    hue = np.zeros_like(cmax)
    mask_r = (cmax == r) & (delta > 0)
    mask_g = (cmax == g) & (delta > 0)
    mask_b = (cmax == b) & (delta > 0)
    hue[mask_r] = (60 * ((g[mask_r] - b[mask_r]) / np.maximum(delta[mask_r], 1e-6)) + 360) % 360
    hue[mask_g] = 60 * ((b[mask_g] - r[mask_g]) / np.maximum(delta[mask_g], 1e-6)) + 120
    hue[mask_b] = 60 * ((r[mask_b] - g[mask_b]) / np.maximum(delta[mask_b], 1e-6)) + 240
    sat = np.where(cmax > 0, delta / np.maximum(cmax, 1e-6), 0)
    val = cmax

    # Target hue from bg_rgb
    bg = np.array(bg_rgb, dtype=np.float32) / 255.0
    bcmax = bg.max()
    bcmin = bg.min()
    bdelta = bcmax - bcmin
    if bdelta < 1e-6:
        # Grayscale background — can't use hue, just use value+sat check
        bg_v = bcmax
        return (np.abs(val - bg_v) < 0.12) & (sat < 0.15)

    if bg[0] == bcmax:
        bg_hue = (60 * ((bg[1] - bg[2]) / bdelta) + 360) % 360
    elif bg[1] == bcmax:
        bg_hue = 60 * ((bg[2] - bg[0]) / bdelta) + 120
    else:
        bg_hue = 60 * ((bg[0] - bg[1]) / bdelta) + 240

    # Circular distance on the hue wheel
    hue_diff = np.abs(hue - bg_hue)
    hue_diff = np.minimum(hue_diff, 360 - hue_diff)

    return (hue_diff < hue_tol_deg) & (sat >= sat_min) & (val >= val_min)


def _find_all_components(mask: np.ndarray) -> list[list[tuple[int, int]]]:
    """
    Return every 4-connected component in a boolean mask as a list of
    (y, x) pixel lists. Used for smarter component filtering — we need
    to compare component sizes and positions, not just pick the biggest.
    """
    h, w = mask.shape
    visited = np.zeros_like(mask, dtype=bool)
    components = []

    for start_y in range(h):
        for start_x in range(w):
            if not mask[start_y, start_x] or visited[start_y, start_x]:
                continue
            component = []
            queue = deque([(start_y, start_x)])
            visited[start_y, start_x] = True
            while queue:
                y, x = queue.popleft()
                component.append((y, x))
                for dy, dx in ((-1, 0), (1, 0), (0, -1), (0, 1)):
                    ny, nx = y + dy, x + dx
                    if 0 <= ny < h and 0 <= nx < w and mask[ny, nx] and not visited[ny, nx]:
                        visited[ny, nx] = True
                        queue.append((ny, nx))
            components.append(component)

    return components


def keep_primary_and_nearby_components(mask: np.ndarray,
                                       min_area_ratio: float = 0.02,
                                       max_gap_ratio: float = 0.08) -> np.ndarray:
    """
    Keep the largest connected component AND any other components that are
    either proportionally large OR spatially close to the primary component's
    bounding box.

    This replaces the naive largest-component filter that silently deleted
    valid parts of the character like wings, staffs, capes, floating props,
    or limbs that happened to disconnect from the body at game resolution.

    Parameters:
      min_area_ratio: components smaller than this fraction of the primary's
                      pixel count are NOT kept unless they're very close.
                      Default 0.02 = 2% of primary.
      max_gap_ratio: components whose bbox is within this fraction of the
                     image diagonal from the primary's bbox ARE kept even
                     if smaller than min_area_ratio. Default 0.08 = 8% of
                     image diagonal.

    The result: big islands always kept (wings, staffs), small nearby
    islands kept (sparks, particles adjacent to the character), tiny
    far-away islands dropped (speckle, chroma key noise).
    """
    components = _find_all_components(mask)
    if not components:
        return np.zeros_like(mask, dtype=bool)

    # Find primary (largest)
    components.sort(key=len, reverse=True)
    primary = components[0]
    primary_size = len(primary)

    # Primary bbox
    ys_p = np.array([p[0] for p in primary])
    xs_p = np.array([p[1] for p in primary])
    p_rmin, p_rmax = int(ys_p.min()), int(ys_p.max())
    p_cmin, p_cmax = int(xs_p.min()), int(xs_p.max())

    h, w = mask.shape
    diag = math.hypot(h, w)
    max_gap_px = max_gap_ratio * diag

    out = np.zeros_like(mask, dtype=bool)
    out[ys_p, xs_p] = True
    kept_count = 1
    dropped_count = 0

    for comp in components[1:]:
        size = len(comp)
        # Test 1: is this component proportionally large?
        if size >= primary_size * min_area_ratio:
            ys = np.array([p[0] for p in comp])
            xs = np.array([p[1] for p in comp])
            out[ys, xs] = True
            kept_count += 1
            continue

        # Test 2: is this component spatially close to the primary's bbox?
        ys = np.array([p[0] for p in comp])
        xs = np.array([p[1] for p in comp])
        c_rmin, c_rmax = int(ys.min()), int(ys.max())
        c_cmin, c_cmax = int(xs.min()), int(xs.max())

        # Manhattan gap between bboxes (0 if they touch or overlap)
        dy = max(0, max(p_rmin - c_rmax, c_rmin - p_rmax))
        dx = max(0, max(p_cmin - c_cmax, c_cmin - p_cmax))
        gap = math.hypot(dy, dx)

        if gap <= max_gap_px:
            out[ys, xs] = True
            kept_count += 1
        else:
            dropped_count += 1

    if dropped_count:
        log(f"component filter: kept {kept_count}, dropped {dropped_count} far speckle")
    return out


# Backwards-compat alias: old call sites can still use the name, new code
# uses keep_primary_and_nearby_components directly
def _largest_connected_component(mask: np.ndarray) -> np.ndarray:
    return keep_primary_and_nearby_components(mask)


def chroma_key_remove(img: Image.Image, key=None, tolerance=CHROMA_TOLERANCE,
                      auto_detect: bool = True) -> Image.Image:
    """
    Remove the background via a multi-stage robustness pipeline:

      1. Auto-detect the actual background color via ring sampling
      2. Flood-fill from all four corners using RGB distance threshold
      3. If flood-fill left too much background (>3% of remaining pixels
         still look like background), apply HSV threshold as a global
         second pass. This catches background pockets the flood-fill
         couldn't reach — e.g., trapped green between multiple characters.
      4. Apply largest-connected-component filter to the foreground to
         remove speckle and isolate the main subject.

    This handles both the happy path (single character, connected background)
    and the failure modes v2 research surfaced (multi-character outputs,
    internal background pockets, micro-speckle artifacts).
    """
    img = img.convert("RGBA")
    arr = np.array(img)
    h, w = arr.shape[:2]

    if auto_detect:
        actual_key = detect_corner_color(arr)
        log(f"chroma key auto-detected: rgb{actual_key}")
    else:
        actual_key = key or CHROMA_KEY

    # Stage 1: RGB-distance flood-fill from corners
    diff = arr[:, :, :3].astype(np.int32) - np.array(actual_key, dtype=np.int32)
    dist = np.sqrt(np.sum(diff * diff, axis=-1))
    bg_candidate = dist < tolerance

    visited = np.zeros((h, w), dtype=bool)
    queue = deque()
    for sy, sx in [(0, 0), (0, w - 1), (h - 1, 0), (h - 1, w - 1)]:
        if bg_candidate[sy, sx]:
            queue.append((sy, sx))
            visited[sy, sx] = True
    while queue:
        y, x = queue.popleft()
        for dy, dx in [(-1, 0), (1, 0), (0, -1), (0, 1)]:
            ny, nx = y + dy, x + dx
            if 0 <= ny < h and 0 <= nx < w and not visited[ny, nx] and bg_candidate[ny, nx]:
                visited[ny, nx] = True
                queue.append((ny, nx))

    arr[visited, 3] = 0
    stage1_removed_ratio = visited.sum() / (h * w)
    log(f"chroma key stage 1 (flood): removed {stage1_removed_ratio * 100:.1f}%")

    # Stage 2: HSV fallback for any background the flood-fill missed.
    # We check the opaque remnant: if it still contains pixels that look
    # like background by HSV criteria, they are unreachable pockets and
    # we kill them globally.
    opaque_mask = arr[:, :, 3] > 0
    if opaque_mask.any():
        hsv_bg = _hsv_background_mask(arr, actual_key)
        still_bg = opaque_mask & hsv_bg
        remnant_ratio = still_bg.sum() / max(opaque_mask.sum(), 1)
        if remnant_ratio > 0.03:
            # Significant background pockets remain — apply HSV kill globally
            arr[still_bg, 3] = 0
            log(f"chroma key stage 2 (hsv): killed {remnant_ratio * 100:.1f}% of remnant")

    # Stage 3: smart component filter.
    # Keeps the primary connected component PLUS any proportionally large or
    # spatially close components. This protects valid multi-part characters
    # (wings, staffs, capes, particles) from being destroyed while still
    # eliminating the far speckle that flood-fill couldn't catch.
    final_opaque = arr[:, :, 3] > 0
    if final_opaque.any():
        if final_opaque.sum() > 50:
            largest = keep_primary_and_nearby_components(
                final_opaque,
                min_area_ratio=0.02,   # keep components >= 2% of primary
                max_gap_ratio=0.08,    # or within 8% of image diagonal
            )
            killed_islands = final_opaque & ~largest
            if killed_islands.any():
                killed_ratio = killed_islands.sum() / final_opaque.sum()
                if killed_ratio > 0.02:
                    arr[killed_islands, 3] = 0
                    log(f"chroma key stage 3 (component filter): removed "
                        f"{killed_ratio * 100:.1f}% isolated far speckle")

    final_removed = (arr[:, :, 3] == 0).sum() / (h * w)
    log(f"chroma key total removed: {final_removed * 100:.1f}%")
    return Image.fromarray(arr, "RGBA")


# ─────────────────────────────────────────────────────────────────────
# Post-processing: variance-aware grid detection + downsample
# ─────────────────────────────────────────────────────────────────────

def detect_block_size(img_rgba: Image.Image, candidates=None,
                      target_px: int = TARGET_PX) -> int:
    """
    Find the block size (effective AI 'pixel' size) that minimizes the
    average intra-cell color variance. This is the size of the model's
    aesthetic pixels, which we want to snap to.

    Skip transparent pixels — they don't contribute to variance.

    Robustness guards (GPT review #7):
      - Candidate filter: only consider block sizes that would produce a
        plausible downsampled output (0.5x–2.0x of target_px). This prevents
        picking absurdly small or large blocks on sparse sprites where the
        opaque region doesn't constrain the score well.
      - Minimum opaque-block count: require at least 12 mostly-opaque blocks
        before trusting the variance score for a given candidate. Sparse
        sprites with only a few scored blocks can produce misleading minima.
    """
    arr = np.array(img_rgba.convert("RGBA"))
    h, w = arr.shape[:2]
    rgb = arr[:, :, :3].astype(np.float32)
    alpha = arr[:, :, 3]

    if candidates is None:
        # Reasonable divisors for typical Gemini outputs (1024-ish)
        candidates = [n for n in [4, 8, 12, 16, 20, 24, 32, 40, 48, 64] if h % n == 0 and w % n == 0]
        if not candidates:
            candidates = [n for n in range(4, 65) if h % n == 0 and w % n == 0]
        if not candidates:
            candidates = [8, 16, 32]  # fallback even if not exact divisors

    # Constrain candidates to those that produce a plausible final resolution.
    # expected_scale = (long_edge / target_px). Candidate block sizes should
    # produce a downsample ratio within [0.5x, 2.0x] of target.
    long_edge = max(h, w)
    expected_scale = long_edge / max(target_px, 1)
    plausible = [n for n in candidates if 0.5 * expected_scale <= n <= 2.0 * expected_scale]
    if plausible:
        candidates = plausible
    # If no candidates pass the plausibility filter, keep the original set —
    # better to return SOMETHING than fail completely on unusual inputs.

    best_n, best_score = candidates[0], float("inf")
    for n in candidates:
        gh, gw = h // n, w // n
        if gh == 0 or gw == 0:
            continue
        usable = rgb[: gh * n, : gw * n]
        usable_alpha = alpha[: gh * n, : gw * n]
        try:
            blocks = usable.reshape(gh, n, gw, n, 3)
            block_alpha = usable_alpha.reshape(gh, n, gw, n)
        except Exception:
            continue

        # Mean opacity per block — only score blocks that are mostly opaque
        opacity = block_alpha.mean(axis=(1, 3))
        opaque_mask = opacity > 64
        # Require at least 12 opaque blocks to trust the score — fewer blocks
        # make the mean variance wildly sensitive to outliers.
        if opaque_mask.sum() < 12:
            continue

        # Variance per block per channel
        var = blocks.var(axis=(1, 3))  # (gh, gw, 3)
        score = var.mean(axis=-1)[opaque_mask].mean()

        if score < best_score:
            best_score = score
            best_n = n

    log(f"detect_block_size: best={best_n} score={best_score:.2f} "
        f"(target_px={target_px}, long_edge={long_edge})")
    return best_n


def grid_downsample_to_target(img_rgba: Image.Image, target_px: int) -> Image.Image:
    """
    Downsample the high-res chroma-keyed image down to target_px on the long
    axis, snapping to the model's effective pixel grid first to avoid
    sub-pixel artifacts.
    """
    img_rgba = img_rgba.convert("RGBA")
    block = detect_block_size(img_rgba)

    # First pass: downsample by mode color over each block, preserving alpha as max(alpha)
    arr = np.array(img_rgba)
    h, w = arr.shape[:2]
    gh, gw = h // block, w // block

    out = np.zeros((gh, gw, 4), dtype=np.uint8)
    for gy in range(gh):
        for gx in range(gw):
            cell = arr[gy * block:(gy + 1) * block, gx * block:(gx + 1) * block]
            opaque_pixels = cell[cell[:, :, 3] > 128][:, :3]
            alpha_max = cell[:, :, 3].max()
            if len(opaque_pixels) == 0:
                out[gy, gx] = (0, 0, 0, 0)
            else:
                # Mode color: bin to nearest 8 levels per channel for speed, then most common
                binned = (opaque_pixels // 8) * 8
                # Convert each 3-vector to a single int for unique counting
                packed = (binned[:, 0].astype(np.int32) << 16) | (binned[:, 1].astype(np.int32) << 8) | binned[:, 2].astype(np.int32)
                vals, counts = np.unique(packed, return_counts=True)
                top = vals[counts.argmax()]
                r = (top >> 16) & 0xFF
                g = (top >> 8) & 0xFF
                b = top & 0xFF
                out[gy, gx] = (r, g, b, 255 if alpha_max > 128 else 0)

    snapped = Image.fromarray(out, "RGBA")

    # Second pass: nearest-neighbor resize down to target_px on the long edge
    long_edge = max(snapped.size)
    if long_edge > target_px:
        scale = target_px / long_edge
        new_w = max(1, round(snapped.size[0] * scale))
        new_h = max(1, round(snapped.size[1] * scale))
        snapped = snapped.resize((new_w, new_h), Image.Resampling.NEAREST)

    return snapped


# ─────────────────────────────────────────────────────────────────────
# Post-processing: palette extract + lock
# ─────────────────────────────────────────────────────────────────────

def extract_palette(img_rgba: Image.Image, n_colors: int = PALETTE_COLORS) -> np.ndarray:
    """
    Extract a representative palette from the opaque pixels of an image.
    Uses PIL's MEDIANCUT quantize. Returns an (n,3) uint8 array.
    """
    arr = np.array(img_rgba.convert("RGBA"))
    opaque_mask = arr[:, :, 3] > 128
    if opaque_mask.sum() == 0:
        return np.array([[0, 0, 0]], dtype=np.uint8)

    rgb = arr[:, :, :3].copy()
    # Replace transparent with a sentinel color the quantizer will use, then drop it
    sentinel = (0, 0, 0)
    rgb[~opaque_mask] = sentinel

    pil_rgb = Image.fromarray(rgb, "RGB")
    quant = pil_rgb.quantize(colors=n_colors + 1, method=Image.Quantize.MEDIANCUT, dither=Image.Dither.NONE)
    pal = np.array(quant.getpalette()[: (n_colors + 1) * 3]).reshape(-1, 3).astype(np.uint8)

    # Drop the sentinel if present
    sentinel_arr = np.array(sentinel, dtype=np.uint8)
    keep = ~(pal == sentinel_arr).all(axis=1)
    if keep.sum() >= 1:
        pal = pal[keep]

    return pal[:n_colors]


def palette_lock(img_rgba: Image.Image, palette: np.ndarray) -> Image.Image:
    """Map every opaque pixel to nearest palette color in RGB space."""
    arr = np.array(img_rgba.convert("RGBA"))
    h, w = arr.shape[:2]
    rgb = arr[:, :, :3].astype(np.int32)
    alpha = arr[:, :, 3]

    pal = palette.astype(np.int32)
    # Distance from each pixel to each palette entry
    diff = rgb[:, :, None, :] - pal[None, None, :, :]
    dist = np.sum(diff * diff, axis=-1)
    indices = np.argmin(dist, axis=-1)
    locked = pal[indices].astype(np.uint8)

    out = np.zeros_like(arr)
    out[:, :, :3] = locked
    out[:, :, 3] = alpha
    return Image.fromarray(out, "RGBA")


def binarize_alpha(img_rgba: Image.Image, threshold: int = 128) -> Image.Image:
    """
    Force alpha to 0 or 255 — no semi-transparency. Also zeros out RGB
    wherever alpha=0 so the "RGB-under-transparent" channel doesn't
    leak garbage to engines or tools that ignore the alpha mask.

    Uses an ADAPTIVE threshold: if the sprite has thin details (horns,
    whiskers, antennae), a hard 128 cutoff can erase them entirely.
    We detect this case by looking at the distribution of intermediate
    alpha values and lower the threshold accordingly. Falls back to the
    passed threshold if the distribution is already well-behaved.
    """
    arr = np.array(img_rgba.convert("RGBA"))
    alpha = arr[:, :, 3]

    # Count pixels at each alpha level that would be lost at the default threshold
    intermediate = alpha[(alpha > 0) & (alpha < 255)]
    if len(intermediate) > 0:
        # If a meaningful fraction of opaque pixels are in the 32-127 range,
        # the sprite likely has thin details. Lower the threshold to preserve them.
        low_band = int(((intermediate >= 32) & (intermediate < 128)).sum())
        total_nonzero = int((alpha > 0).sum())
        if total_nonzero > 0 and low_band / total_nonzero > 0.08:
            # More than 8% of opaque pixels are in the low band — details exist here
            adaptive_threshold = 64
            log(f"adaptive alpha threshold: {adaptive_threshold} "
                f"(detected {low_band} thin-detail pixels)")
        else:
            adaptive_threshold = threshold
    else:
        adaptive_threshold = threshold

    binary = np.where(alpha > adaptive_threshold, 255, 0).astype(np.uint8)
    arr[:, :, 3] = binary
    # Zero out RGB where alpha is 0 so the file is clean under the mask
    transparent_mask = binary == 0
    arr[transparent_mask, 0] = 0
    arr[transparent_mask, 1] = 0
    arr[transparent_mask, 2] = 0
    return Image.fromarray(arr, "RGBA")


def crop_to_character(img_rgba: Image.Image, padding: int = 2) -> Image.Image:
    """Crop to bounding box of opaque pixels with a small padding."""
    arr = np.array(img_rgba.convert("RGBA"))
    alpha = arr[:, :, 3]
    rows = np.any(alpha > 0, axis=1)
    cols = np.any(alpha > 0, axis=0)
    if not rows.any() or not cols.any():
        return img_rgba

    rmin, rmax = np.where(rows)[0][[0, -1]]
    cmin, cmax = np.where(cols)[0][[0, -1]]
    h, w = arr.shape[:2]
    rmin = max(0, rmin - padding)
    rmax = min(h - 1, rmax + padding)
    cmin = max(0, cmin - padding)
    cmax = min(w - 1, cmax + padding)
    cropped = arr[rmin:rmax + 1, cmin:cmax + 1]
    return Image.fromarray(cropped, "RGBA")


def pad_to_square(img_rgba: Image.Image) -> Image.Image:
    """Pad an image with transparent pixels so it's square (no distortion)."""
    w, h = img_rgba.size
    if w == h:
        return img_rgba
    side = max(w, h)
    out = Image.new("RGBA", (side, side), (0, 0, 0, 0))
    ox = (side - w) // 2
    oy = (side - h) // 2
    out.paste(img_rgba, (ox, oy))
    return out


def align_frames_to_baseline(frames: list[Image.Image]) -> list[Image.Image]:
    """
    Align every frame so the character's feet land on the same row. After
    breathing-frame synthesis (which shifts the sprite vertically), the
    effective "baseline" — the bottom-most opaque row — varies by frame,
    which causes perceived jitter when the sprite sheet is played as
    animation.

    Strategy:
      1. For each frame, find its bottom-most opaque row
      2. Pick the max bottom row as the target baseline
      3. Shift each frame down by (target - frame_bottom) pixels
      4. Expand canvas height as needed so nothing clips at the top

    The result: every frame has its feet on the same row, so the character
    visibly breathes instead of bouncing.
    """
    if not frames:
        return frames

    # Find each frame's bottom-most opaque row
    bottoms = []
    for f in frames:
        arr = np.array(f.convert("RGBA"))
        mask = arr[:, :, 3] > 128
        if mask.any():
            rows = np.where(mask.any(axis=1))[0]
            bottoms.append(int(rows[-1]))
        else:
            bottoms.append(0)

    target_bottom = max(bottoms)
    # Canvas must be tall enough that the topmost frame (after shift) still fits
    max_h_needed = max(f.size[1] + (target_bottom - b) for f, b in zip(frames, bottoms))
    max_w = max(f.size[0] for f in frames)

    aligned = []
    for f, b in zip(frames, bottoms):
        canvas = Image.new("RGBA", (max_w, max_h_needed), (0, 0, 0, 0))
        shift_down = target_bottom - b
        ox = (max_w - f.size[0]) // 2
        canvas.paste(f, (ox, shift_down), f)
        aligned.append(canvas)
    return aligned


def lock_frames_to_shared_palette(frames: list[Image.Image],
                                  n_colors: int = PALETTE_COLORS) -> list[Image.Image]:
    """
    Extract ONE palette from a composite of all frames, then lock every frame
    to that shared palette. Guarantees byte-identical colors across frames,
    which eliminates any per-frame drift from sub-pixel operations, and
    incidentally scrubs any stray pixels introduced by animation shifts
    by snapping them to the nearest valid character color.

    This is the single biggest quality improvement for multi-frame output.
    In v1 the breathing frames are shifted copies of one base sprite, so
    they already share colors — this function makes that sharing absolute.
    In v2 (future) where pose frames come from different generations, this
    function is the difference between "similar palettes" and "identical
    palette" across frames.
    """
    if not frames:
        return frames

    # Composite all frames into one tall virtual image for palette extraction
    width = frames[0].size[0]
    total_h = sum(f.size[1] for f in frames)
    composite = Image.new("RGBA", (width, total_h), (0, 0, 0, 0))
    y = 0
    for f in frames:
        composite.paste(f, (0, y), f)
        y += f.size[1]

    shared_palette = extract_palette(composite, n_colors=n_colors)
    log(f"shared palette: {len(shared_palette)} colors across {len(frames)} frames")

    return [palette_lock(f, shared_palette) for f in frames]


# ─────────────────────────────────────────────────────────────────────
# Animation synthesis: breathing loop via subtle vertical shifts
# ─────────────────────────────────────────────────────────────────────

def synthesize_breathing_frames(base_img: Image.Image, n_frames: int = FRAMES,
                                sway_px: int = 2) -> tuple[list[Image.Image], list[int]]:
    """
    Create a breathing-loop animation from a single base sprite by shifting
    the character pixels vertically along a sine wave.

    Convention:
      - Frame 0 is the base/rest position
      - Negative sine -> character moves UP (smaller y values, "inhale")
      - Positive sine -> character moves DOWN (larger y values, "exhale")

    With n_frames=4 the cycle is: rest → up → rest → down → (back to rest)
    Frame 0 and frame 2 are at rest, so they're visually identical. To avoid
    the "hold hold move hold move" jerk, this function ALSO returns per-frame
    durations in ms: the rest frames are held longer than the motion frames,
    which makes the animation feel like "slow breath in, hold, slow breath
    out, hold" rather than uniform jerky ticks.

    sway_px defaults to 2 (up from 1 in earlier versions) because the subtle
    breathing at 1 pixel wasn't visible enough at game resolution. At display
    upscale 4x, this becomes 8 pixels of visible sway — still subtle, now
    actually perceptible.

    Returns (frames, durations_ms) — a list of PIL Images and a parallel
    list of frame durations in milliseconds. Pads each frame so nothing
    gets clipped.
    """
    arr = np.array(base_img.convert("RGBA"))
    h, w = arr.shape[:2]

    # Pad top/bottom by sway_px so shifted frames have room
    padded = np.zeros((h + 2 * sway_px, w, 4), dtype=np.uint8)
    padded[sway_px:sway_px + h] = arr
    ph = padded.shape[0]

    frames = []
    offsets = []
    for i in range(n_frames):
        raw = math.sin((i / n_frames) * 2 * math.pi)
        offset = -round(raw * sway_px)  # negative offset means shift up
        offsets.append(offset)

        shifted = np.zeros_like(padded)
        if offset == 0:
            shifted[:] = padded
        elif offset > 0:
            shifted[offset:ph] = padded[:ph - offset]
        else:
            up = -offset
            shifted[:ph - up] = padded[up:]
        frames.append(Image.fromarray(shifted, "RGBA"))

    # Per-frame durations: rest frames held longer, motion frames quicker.
    # The result reads as "breath in (quick) ... hold (slow) ... breath out (quick) ... hold (slow)".
    # For 4 frames the typical pattern is [rest, up, rest, down] so we
    # detect rest frames (offset==0) and give them 1.5x the motion duration.
    base_ms = FRAME_MS
    durations = []
    for off in offsets:
        if off == 0:
            durations.append(int(base_ms * 1.5))
        else:
            durations.append(base_ms)

    return frames, durations


# ─────────────────────────────────────────────────────────────────────
# GIF assembly + thumbnail
# ─────────────────────────────────────────────────────────────────────

def _build_shared_palette_image(frames: list[Image.Image]) -> Image.Image:
    """
    Build one shared palette across all frames so the GIF transparency works
    consistently on every frame. Returns a P-mode image whose palette
    contains every color from every frame, plus a guaranteed magenta entry
    at index 0 (which we'll use as the transparency index).
    """
    # Composite all frame pixels into one tall RGB image with magenta where transparent
    width = frames[0].size[0]
    total_h = sum(f.size[1] for f in frames)
    composite = Image.new("RGB", (width, total_h), (255, 0, 255))
    y = 0
    for f in frames:
        rgba = f.convert("RGBA")
        rgb = Image.new("RGB", rgba.size, (255, 0, 255))
        rgb.paste(rgba, mask=rgba.split()[3])
        composite.paste(rgb, (0, y))
        y += rgba.size[1]

    # Quantize the composite to get a single shared palette
    quantized = composite.quantize(
        colors=255,
        method=Image.Quantize.MEDIANCUT,
        dither=Image.Dither.NONE,
    )
    return quantized


def _frame_to_shared_palette(frame: Image.Image, palette_image: Image.Image) -> Image.Image:
    """Re-quantize a single RGBA frame against an existing shared palette."""
    rgba = frame.convert("RGBA")
    rgb = Image.new("RGB", rgba.size, (255, 0, 255))
    rgb.paste(rgba, mask=rgba.split()[3])
    return rgb.quantize(palette=palette_image, dither=Image.Dither.NONE)


def _find_magenta_index(p_image: Image.Image) -> int:
    """Find the palette index closest to magenta. Returns 0 as fallback."""
    pal = p_image.getpalette() or []
    best_idx, best_dist = 0, 10**9
    for i in range(min(256, len(pal) // 3)):
        r, g, b = pal[i * 3], pal[i * 3 + 1], pal[i * 3 + 2]
        dist = (r - 255) ** 2 + (g - 0) ** 2 + (b - 255) ** 2
        if dist < best_dist:
            best_dist = dist
            best_idx = i
    return best_idx


def assemble_gif(frames: list[Image.Image], output_path: Path,
                 frame_ms: int | list[int] = FRAME_MS,
                 upscale: int = THUMB_UPSCALE):
    """
    Save frames as an animated GIF with transparency preserved on EVERY frame.

    Builds a single shared palette across all frames so the magenta-as-transparent
    index is identical on every frame — which avoids the "frame 0 has alpha but
    frames 1-3 don't" bug that breaks animation in some browsers.

    frame_ms may be either:
      - a single int, applied to every frame (legacy behavior)
      - a list of ints matching len(frames), for variable per-frame durations
        (used by the breathing animation to hold rest frames longer)
    """
    # Upscale each frame nearest-neighbor for crisp display
    if upscale > 1:
        frames = [
            f.resize((f.size[0] * upscale, f.size[1] * upscale), Image.Resampling.NEAREST)
            for f in frames
        ]

    # Build shared palette from all frames at once
    shared_palette_img = _build_shared_palette_image(frames)
    transparent_idx = _find_magenta_index(shared_palette_img)

    # Quantize each frame against the shared palette
    pal_frames = [_frame_to_shared_palette(f, shared_palette_img) for f in frames]

    # Normalize duration to whatever PIL expects (int or list matching frame count)
    if isinstance(frame_ms, list):
        if len(frame_ms) != len(pal_frames):
            # Mismatch — pad or truncate to match
            durations = (frame_ms + [frame_ms[-1]] * len(pal_frames))[:len(pal_frames)]
        else:
            durations = frame_ms
    else:
        durations = frame_ms

    output_path.parent.mkdir(parents=True, exist_ok=True)
    pal_frames[0].save(
        str(output_path),
        save_all=True,
        append_images=pal_frames[1:],
        duration=durations,
        loop=0,
        disposal=2,
        transparency=transparent_idx,
        optimize=False,
    )


def save_thumbnail(frame: Image.Image, output_path: Path, upscale: int = THUMB_UPSCALE):
    """Save the first frame as a PNG thumbnail, upscaled with nearest-neighbor."""
    w, h = frame.size
    up = frame.resize((w * upscale, h * upscale), Image.Resampling.NEAREST)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    up.save(str(output_path), "PNG")


def save_game_resolution_sprite(frame: Image.Image, output_path: Path):
    """
    Save the sprite at its TRUE game resolution (no upscaling) as a PNG.
    This is the file you'd actually drop into a game engine.
    """
    output_path.parent.mkdir(parents=True, exist_ok=True)
    frame.convert("RGBA").save(str(output_path), "PNG")


def save_sprite_sheet(frames: list[Image.Image], output_path: Path):
    """
    Save all frames as a horizontal sprite sheet at GAME RESOLUTION (no upscale).
    This is the format an animation system in a game engine would expect:
    each frame is a uniform cell, all frames in one row.

    Cells are sized to the largest frame so any per-frame padding is preserved.
    """
    if not frames:
        return
    cell_w = max(f.size[0] for f in frames)
    cell_h = max(f.size[1] for f in frames)
    sheet = Image.new("RGBA", (cell_w * len(frames), cell_h), (0, 0, 0, 0))
    for i, f in enumerate(frames):
        rgba = f.convert("RGBA")
        # Center frame in its cell (in case of size variation)
        ox = (cell_w - rgba.size[0]) // 2
        oy = (cell_h - rgba.size[1]) // 2
        sheet.paste(rgba, (i * cell_w + ox, oy), rgba)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(str(output_path), "PNG")


# ─────────────────────────────────────────────────────────────────────
# Algorithmic quality gates
# ─────────────────────────────────────────────────────────────────────

def check_unique_colors(img: Image.Image, max_colors: int = 64) -> dict:
    arr = np.array(img.convert("RGBA"))
    opaque = arr[arr[:, :, 3] > 0][:, :3]
    if len(opaque) == 0:
        return {"name": "palette", "pass": False,
                "detail": "no opaque pixels",
                "remediation": "character did not survive chroma key removal — "
                               "the prompt may need a stronger 'solid flat chroma green background' emphasis"}
    n = int(len(np.unique(opaque.reshape(-1, 3), axis=0)))
    passed = bool(n <= max_colors)
    return {
        "name": "palette",
        "pass": passed,
        "detail": f"{n} unique colors (max {max_colors})",
        "remediation": None if passed else
                       "model produced too many colors — emphasize 'strict limited palette of 16 colors, flat colors only, no gradients'",
    }


def check_alpha_purity(img: Image.Image, halo_max: float = 0.02) -> dict:
    arr = np.array(img.convert("RGBA"))
    alpha = arr[:, :, 3]
    intermediate = int(((alpha > 0) & (alpha < 255)).sum())
    ratio = intermediate / alpha.size
    passed = bool(ratio < halo_max)
    return {
        "name": "alpha",
        "pass": passed,
        "detail": f"{ratio * 100:.2f}% halo (max {halo_max * 100:.0f}%)",
        "remediation": None if passed else
                       "anti-aliasing halo detected — emphasize 'NO anti-aliasing, hard pixel edges only'",
    }


def check_character_present(img: Image.Image, min_ratio: float = 0.05) -> dict:
    arr = np.array(img.convert("RGBA"))
    alpha = arr[:, :, 3]
    opaque_ratio = float((alpha > 0).mean())
    passed = bool(opaque_ratio >= min_ratio)
    return {
        "name": "subject",
        "pass": passed,
        "detail": f"{opaque_ratio * 100:.1f}% opaque pixels",
        "remediation": None if passed else
                       "character is too small or missing — emphasize 'the character fills most of the frame, centered'",
    }


def check_centered(img: Image.Image, drift_max: float = 0.30) -> dict:
    arr = np.array(img.convert("RGBA"))
    alpha = arr[:, :, 3]
    if int((alpha > 0).sum()) == 0:
        return {"name": "framing", "pass": False, "detail": "empty",
                "remediation": "no character pixels after processing — retry with explicit 'character centered in frame'"}
    h, w = alpha.shape
    ys, xs = np.where(alpha > 0)
    cy, cx = float(ys.mean() / h), float(xs.mean() / w)
    drift = max(abs(cy - 0.5), abs(cx - 0.5))
    passed = bool(drift <= drift_max)
    return {
        "name": "framing",
        "pass": passed,
        "detail": f"centroid drift {drift:.2f} (max {drift_max:.2f})",
        "remediation": None if passed else
                       "character is off-center — emphasize 'character centered in frame, facing forward'",
    }


def check_vlm_verdict(img: Image.Image, prompt: str, timeout: int = 30) -> dict:
    """
    Semantic quality check via Gemini Vision. Sends the cleaned sprite
    plus the user's original prompt to Gemini 2.5 Flash and asks for a
    structured JSON verdict on whether the sprite actually matches the
    prompt and is recognizable as pixel art.

    Failure modes that algorithmic checks miss but VLM catches:
    - Wrong character (asked for fox, got cat)
    - Wrong pose (asked for standing, got sitting)
    - Wrong color (asked for green, got blue)
    - Garbage / abstract (passes algo gates but doesn't look like anything)

    Returns a check dict; never raises (returns pass:false on errors so
    the gate is informational, never blocking).
    """
    try:
        project = os.environ.get("GEMINI_VERTEX_PROJECT")
        if not project:
            return {"name": "semantic", "pass": False, "detail": "vlm_unavailable: no project"}
        token = get_access_token()

        # Encode the cleaned sprite as base64 PNG
        buf = io.BytesIO()
        img.convert("RGBA").save(buf, format="PNG")
        img_b64 = base64.b64encode(buf.getvalue()).decode()

        url = (
            f"https://{SEMANTIC_VLM_LOCATION}-aiplatform.googleapis.com/v1/projects/{project}"
            f"/locations/{SEMANTIC_VLM_LOCATION}/publishers/google/models/{SEMANTIC_VLM_MODEL}:generateContent"
        )
        body = json.dumps({
            "contents": [{
                "role": "user",
                "parts": [
                    {"inlineData": {"mimeType": "image/png", "data": img_b64}},
                    {"text": (
                        f"This is a small pixel-art game sprite. The user requested: "
                        f"{prompt!r}. Analyze the image and return ONLY a JSON object "
                        f"with these exact fields:\n"
                        f"  matches_prompt: bool — does the sprite show what was asked?\n"
                        f"  is_pixel_art: bool — is it recognizable as pixel art?\n"
                        f"  is_recognizable: bool — is the subject clearly visible (not garbage)?\n"
                        f"  quality_score: number from 0 to 1\n"
                        f"  brief: string under 100 chars describing what you see\n"
                        f"Return only the JSON, no other text."
                    )}
                ]
            }],
            "generationConfig": {
                "responseModalities": ["TEXT"],
                "responseMimeType": "application/json",
                "temperature": 0.1,
            },
        }).encode()

        req = urllib.request.Request(
            url,
            data=body,
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        )

        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read())

        parts = data.get("candidates", [{}])[0].get("content", {}).get("parts", [])
        text = ""
        for p in parts:
            if "text" in p:
                text += p["text"]
        if not text:
            return {"name": "semantic", "pass": False, "detail": "vlm_empty_response"}

        verdict = json.loads(text.strip())
        passed = (
            bool(verdict.get("matches_prompt", False))
            and bool(verdict.get("is_pixel_art", False))
            and bool(verdict.get("is_recognizable", False))
            and float(verdict.get("quality_score", 0)) >= 0.5
        )
        score = float(verdict.get("quality_score", 0))
        brief = str(verdict.get("brief", ""))[:100]

        # If the gate fails, build a remediation hint from what was missed
        remediation = None
        if not passed:
            if not verdict.get("matches_prompt", False):
                remediation = f"the previous attempt did not match the description — the VLM saw: '{brief}'. Ensure every element is explicitly shown."
            elif not verdict.get("is_recognizable", False):
                remediation = "the previous attempt was not clearly recognizable — emphasize 'clear, readable silhouette with distinct character features'"
            elif not verdict.get("is_pixel_art", False):
                remediation = "the previous attempt did not read as pixel art — emphasize 'strict pixel art style with visible pixel grid, flat colors, no gradients or photorealism'"
            elif score < 0.5:
                remediation = f"low quality score — VLM notes: '{brief}'. Retry with stronger subject emphasis."

        return {
            "name": "semantic",
            "pass": bool(passed),
            "detail": f"score {score:.2f}: {brief}",
            "remediation": remediation,
        }
    except Exception as e:
        # VLM gate is informational — never block on errors
        return {"name": "semantic", "pass": False,
                "detail": f"vlm_error: {str(e)[:80]}",
                "remediation": None}


def run_quality_gates(img: Image.Image, prompt: str | None = None) -> list[dict]:
    checks = [
        check_character_present(img),
        check_alpha_purity(img),
        check_unique_colors(img),
        check_centered(img),
    ]
    # Optional VLM gate — only runs if prompt provided and VLM env is available
    if prompt and os.environ.get("SPRITE_ENABLE_VLM_GATE", "1") == "1":
        checks.append(check_vlm_verdict(img, prompt))
    return checks


# ─────────────────────────────────────────────────────────────────────
# Main pipeline (orchestrates everything)
# ─────────────────────────────────────────────────────────────────────

def slugify(value: str, max_len: int = 48) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    return s[:max_len] or "sprite"


# demo-only presentation helper (GPT review #12) — should eventually live in
# the Node/UI layer, not the pipeline. Core pipeline semantics don't need
# prettified titles; this exists for the chat canvas display.
def title_case(value: str) -> str:
    parts = value.split()
    out = []
    small = {"as", "of", "the", "a", "an", "in", "on"}
    for i, p in enumerate(parts):
        if i > 0 and p.lower() in small:
            out.append(p.lower())
        else:
            out.append(p[:1].upper() + p[1:])
    s = " ".join(out)
    s = (s
         .replace("Spider-man", "Spider-Man")
         .replace("Iron man", "Iron Man")
         .replace("Captain america", "Captain America")
         .replace("Wonder woman", "Wonder Woman"))
    return s


def process_raw_to_clean(raw_img: Image.Image) -> Image.Image:
    """Run the full post-processing pipeline on a raw generation."""
    log(f"raw size: {raw_img.size}")

    # 1. Remove chroma key background
    keyed = chroma_key_remove(raw_img)
    log("chroma key removed")

    # 2. Variance-aware grid snap + downsample to target
    downsampled = grid_downsample_to_target(keyed, TARGET_PX)
    log(f"downsampled to {downsampled.size}")

    # 3. Crop to character bbox + pad to square
    cropped = crop_to_character(downsampled, padding=2)
    log(f"cropped to {cropped.size}")
    squared = pad_to_square(cropped)
    log(f"padded to square {squared.size}")

    # 4. Extract palette and lock colors
    palette = extract_palette(squared, n_colors=PALETTE_COLORS)
    log(f"palette: {len(palette)} colors")
    locked = palette_lock(squared, palette)

    # 5. Binarize alpha
    final = binarize_alpha(locked)

    return final


def generate_with_retries(user_prompt: str, style_lock: dict,
                          reinforce: str | None = None) -> Image.Image:
    """
    Try to generate a usable raw image, retrying on filter blocks and rate limits.

    reinforce: optional remediation hint from a prior VLM failure — gets
               injected as a "CRITICAL:" instruction in the prompt so the
               model pays special attention to the previously-missed element.
    """
    last_error: PipelineError | None = None

    for attempt in range(RETRY_BUDGET):
        use_generic = attempt > 0
        prompt = build_prompt(user_prompt, style_lock,
                              generic=use_generic, reinforce=reinforce)
        log(f"attempt {attempt+1}/{RETRY_BUDGET} (generic={use_generic}, reinforce={bool(reinforce)})")
        log(f"prompt: {prompt[:200]}...")

        try:
            img, finish_reason = gemini_generate_image(prompt)
        except PipelineError as e:
            last_error = e
            if not e.retryable:
                # Permanent failure (auth, missing env, 4xx) — don't waste budget
                log_always(f"non-retryable {e.kind}: {e.detail}")
                raise
            wait = 5 * (attempt + 1) if e.kind == "rate_limited" else 2
            log_always(f"retryable {e.kind}: {e.detail} (sleeping {wait}s)")
            time.sleep(wait)
            continue

        if img is None:
            log_always(f"empty_image (finishReason={finish_reason})")
            if "PROHIBITED" in finish_reason or "FILTER" in finish_reason or "BLOCK" in finish_reason:
                # Filter trip — retry with generic wording on next iteration
                last_error = PipelineError("filter_blocked", finish_reason, retryable=True)
                continue
            last_error = PipelineError("empty_response", finish_reason, retryable=True)
            time.sleep(1)
            continue

        # Got an image — sanity check it's not absurdly small
        arr = np.array(img.convert("RGBA"))
        if arr.shape[0] < 64 or arr.shape[1] < 64:
            last_error = PipelineError("image_too_small", str(arr.shape), retryable=True)
            continue

        return img

    # Exhausted retry budget — surface the last error with structure intact
    if last_error is None:
        last_error = PipelineError("no_attempt", "retry budget was 0", retryable=False)
    raise PipelineError(
        f"generation_failed_after_{RETRY_BUDGET}_attempts",
        f"last: {last_error.kind}: {last_error.detail}",
        retryable=False,
    )


# Filename pattern the pipeline writes: {timestamp-ms}-{job-id-8}-{slug}{-suffix?}.{gif|png}
# Guard against matching unrelated files in shared directories — we only
# ever touch files that look like we wrote them.
_PIPELINE_FILENAME_RE = re.compile(
    r"^\d{10,}-[a-zA-Z0-9]{1,12}-[a-z0-9-]+(-thumb|-gameres|-sheet)?\.(gif|png)$"
)


def _prune_output_dir(output_dir: Path, max_sprites: int) -> int:
    """
    Keep only the most recent max_sprites generations in output_dir. Each
    "generation" is a set of 4 files with the same base name (gif, thumb,
    gameres, sheet). Returns the number of files deleted.

    Controlled by SPRITE_MAX_OUTPUTS env var. Default is 0 (DISABLED) — pruning
    is opt-in because accidentally deleting user outputs is worse than disk
    growth. Set SPRITE_MAX_OUTPUTS to a positive number to enable.

    Safety rails (GPT review #9):
      1. Opt-in by default (max_sprites=0 disables entirely)
      2. Filename pattern match: only files matching _PIPELINE_FILENAME_RE
         get considered — unrelated files the user dropped in the dir are
         never touched
      3. Directory sanity check: if output_dir has fewer than 2 path segments
         under root, refuse to prune (protects against accidental / or /tmp)
    """
    if max_sprites <= 0:
        return 0

    # Safety: refuse to prune suspiciously shallow paths
    try:
        resolved = output_dir.resolve()
        # Reject paths that are root, /tmp, /home, etc. — require at least
        # 2 segments below the root so we know we're in an actual project dir
        if len(resolved.parts) < 3:
            log_always(f"pruning refused: path too shallow ({resolved})")
            return 0
    except OSError:
        return 0

    # Group pipeline-owned files by base name (ignoring anything that doesn't
    # look like we wrote it)
    groups: dict[str, list[Path]] = {}
    for p in output_dir.iterdir():
        if not p.is_file():
            continue
        if not _PIPELINE_FILENAME_RE.match(p.name):
            continue  # not our file, leave it alone
        stem = p.stem
        for suf in ("-thumb", "-gameres", "-sheet"):
            if stem.endswith(suf):
                stem = stem[:-len(suf)]
                break
        groups.setdefault(stem, []).append(p)

    if len(groups) <= max_sprites:
        return 0

    # Sort groups by mtime (newest first), drop the oldest
    sorted_groups = sorted(
        groups.items(),
        key=lambda kv: max(p.stat().st_mtime for p in kv[1]),
        reverse=True,
    )
    to_delete = sorted_groups[max_sprites:]
    deleted = 0
    for _stem, files in to_delete:
        for f in files:
            try:
                f.unlink()
                deleted += 1
            except OSError:
                pass
    return deleted


def run_pipeline(payload: dict) -> dict:
    """Top-level pipeline. Takes the parsed payload, returns the result dict."""
    job_id = payload.get("job_id", f"job-{int(time.time())}")
    user_prompt = payload["prompt"]
    style_lock = payload.get("style_lock") or {}
    output_dir = Path(payload["output_dir"])
    output_dir.mkdir(parents=True, exist_ok=True)

    # Structured event log that ships with the result for debuggability.
    # Every meaningful pipeline event gets a timestamped entry.
    events: list[dict] = []
    def ev(name: str, **data):
        events.append({
            "t": time.time(),
            "event": name,
            **data,
        })

    ev("pipeline_start", job_id=job_id, prompt=user_prompt)

    # 1. Generate raw image (first pass)
    log_always(f"job {job_id}: generating from prompt: {user_prompt!r}")
    raw_img = generate_with_retries(user_prompt, style_lock)
    ev("raw_generated", size=list(raw_img.size))

    # 2. Post-process to clean pixel sprite
    log_always(f"job {job_id}: post-processing raw {raw_img.size}")
    clean = process_raw_to_clean(raw_img)
    log_always(f"job {job_id}: clean sprite {clean.size}")
    ev("post_processed", clean_size=list(clean.size))

    # 3. Run quality gates (VLM gate uses the prompt for semantic check)
    checks = run_quality_gates(clean, prompt=user_prompt)
    log_always(f"job {job_id}: checks {[(c['name'], c['pass']) for c in checks]}")
    ev("first_pass_checks", checks=[{"name": c["name"], "pass": c["pass"]} for c in checks])

    # 3b. Semantic-failure retry: if the VLM gate failed and provided a
    # remediation hint, retry ONCE with the hint injected into the prompt.
    # This generalizes the trademark-recovery pattern: any VLM-detected
    # semantic problem gets one automatic remediation attempt.
    #
    # Gate (GPT review #4): ALL algorithmic gates must already pass before
    # we're willing to burn a Gemini call on a semantic retry. If the sprite
    # is broken in ways algorithmic gates catch (wrong shape, wrong alpha,
    # too many colors), retrying won't fix it — the pipeline would be better
    # off surfacing the algorithmic failure and letting the user re-prompt.
    semantic_gate = next((c for c in checks if c["name"] == "semantic"), None)
    algo_pass = all(c["pass"] for c in checks if c["name"] != "semantic")
    if (semantic_gate
            and not semantic_gate["pass"]
            and semantic_gate.get("remediation")
            and not semantic_gate["detail"].startswith("vlm_error")
            and algo_pass
            and os.environ.get("SPRITE_SEMANTIC_RETRY", "1") == "1"):
        hint = semantic_gate["remediation"]
        log_always(f"job {job_id}: semantic gate failed (algo gates pass), retrying with hint: {hint[:100]}")
        ev("semantic_retry", hint=hint)
        try:
            raw_img = generate_with_retries(user_prompt, style_lock, reinforce=hint)
            ev("raw_regenerated", size=list(raw_img.size))
            clean = process_raw_to_clean(raw_img)
            log_always(f"job {job_id}: re-processed {clean.size}")
            # Re-run gates with the new clean sprite
            new_checks = run_quality_gates(clean, prompt=user_prompt)
            new_semantic = next((c for c in new_checks if c["name"] == "semantic"), None)
            if new_semantic and new_semantic["pass"]:
                log_always(f"job {job_id}: semantic retry succeeded")
                checks = new_checks
                ev("semantic_retry_succeeded")
            else:
                # Retry didn't fix it — keep the new attempt anyway since
                # the VLM is informational
                log_always(f"job {job_id}: semantic retry did not improve gate, keeping latest")
                checks = new_checks
                ev("semantic_retry_kept")
        except PipelineError as e:
            log_always(f"job {job_id}: semantic retry failed: {e.kind}: {e.detail}")
            ev("semantic_retry_error", error=e.kind, detail=e.detail[:200])
            # Keep the original first-pass output

    # 4. Synthesize breathing animation frames (returns frames + per-frame durations)
    frames, durations = synthesize_breathing_frames(clean, n_frames=FRAMES, sway_px=2)

    # 4b. Cross-frame palette lock — guarantees byte-identical colors across
    # every frame. Biggest quality improvement from v2 research backported to v1.
    # Even though breathing frames start as shifted copies of one base sprite,
    # this locks out any sub-pixel drift and scrubs edge artifacts.
    frames = lock_frames_to_shared_palette(frames, n_colors=PALETTE_COLORS)
    # Re-binarize alpha since palette_lock preserves original alpha values
    frames = [binarize_alpha(f) for f in frames]

    # 4c. Baseline alignment (GPT review #6): align every frame so the feet
    # land on the same row. Prevents perceived bbox jitter in the sprite sheet
    # when breathing shifts give frames slightly different effective baselines.
    frames = align_frames_to_baseline(frames)
    ev("frames_locked", count=len(frames), game_size=list(frames[0].size))

    # 5. Assemble all output files
    slug = slugify(user_prompt)
    timestamp = int(time.time() * 1000)
    base = f"{timestamp}-{job_id[:8]}-{slug}"
    gif_path = output_dir / f"{base}.gif"
    thumb_path = output_dir / f"{base}-thumb.png"
    gameres_path = output_dir / f"{base}-gameres.png"
    sheet_path = output_dir / f"{base}-sheet.png"

    # Animated GIF with per-frame variable durations for breath timing
    assemble_gif(frames, gif_path, frame_ms=durations, upscale=THUMB_UPSCALE)
    save_thumbnail(frames[0], thumb_path, upscale=THUMB_UPSCALE)
    save_game_resolution_sprite(frames[0], gameres_path)
    save_sprite_sheet(frames, sheet_path)
    ev("files_written", files=[gif_path.name, thumb_path.name, gameres_path.name, sheet_path.name])

    # 5b. Prune old outputs if opt-in via SPRITE_MAX_OUTPUTS env var.
    # Default is 0 (disabled) per GPT review #9 — accidental deletion is
    # worse than disk growth. Set SPRITE_MAX_OUTPUTS=50 to enable.
    max_sprites = int(os.environ.get("SPRITE_MAX_OUTPUTS", "0"))
    deleted = _prune_output_dir(output_dir, max_sprites)
    if deleted:
        log_always(f"pruned {deleted} old output files (max {max_sprites} sprites)")
        ev("pruned", deleted=deleted)

    # 6. Build the title and chat text (demo-only presentation helpers —
    # architecturally belong in the Node/UI layer, kept here for convenience)
    title = title_case(user_prompt.split(";")[0].strip())
    chat_text = pick_chat_response(title)
    ev("pipeline_complete")

    return {
        "contract_version": PIPELINE_CONTRACT_VERSION,
        "status": "ok",
        "backend": PIPELINE_BACKEND,
        "title": title,
        "chat_text": chat_text,
        "asset_path": str(gif_path.absolute()),
        "thumbnail_path": str(thumb_path.absolute()),
        "gameres_path": str(gameres_path.absolute()),
        "sheet_path": str(sheet_path.absolute()),
        "checks": checks,
        "events": events,
        "metadata": {
            "provider": "gemini-2.5-flash-image-vertex",
            "model": GEMINI_MODEL,
            "target_px": TARGET_PX,
            "game_resolution": list(frames[0].size),
            "display_upscale": THUMB_UPSCALE,
            "display_resolution": [frames[0].size[0] * THUMB_UPSCALE, frames[0].size[1] * THUMB_UPSCALE],
            "palette_colors": PALETTE_COLORS,
            "frames": FRAMES,
            "frame_ms": FRAME_MS,
            "sheet_layout": f"{FRAMES}x1",
            "pipeline_version": PIPELINE_VERSION,
        },
    }


def pick_chat_response(title: str) -> str:
    """Demo-only presentation helper — picks a friendly chat response. Architecturally
    belongs in the Node/UI layer; kept here for the briefcase demo convenience."""
    options = [
        f"Here's {title}.",
        f"{title}, ready on the canvas.",
        f"Done — {title}.",
        f"One {title}, fresh from the workshop.",
        f"{title} — let me know if you want adjustments.",
    ]
    return random.choice(options)


# ─────────────────────────────────────────────────────────────────────
# Self-test mode (no Gemini call, exercises post-processing only)
# ─────────────────────────────────────────────────────────────────────

def self_test(test_image_path: str | None):
    """Run the post-processing + animation + GIF assembly on a local test image."""
    log_always(f"self-test mode: input={test_image_path}")

    if test_image_path and Path(test_image_path).exists():
        raw = Image.open(test_image_path).convert("RGBA")
        log_always(f"loaded test image: {raw.size}")
    else:
        # Synthesize a fake "Gemini output": magenta background + a blob in the middle
        raw = Image.new("RGBA", (1024, 1024), (255, 0, 255, 255))
        d = ImageDraw.Draw(raw)
        # Draw a chunky character: head + body + arms + legs in 4 colors
        head_color = (220, 180, 140, 255)
        body_color = (40, 80, 200, 255)
        accent = (200, 50, 50, 255)
        boot = (60, 40, 30, 255)
        # head
        d.ellipse((400, 250, 624, 474), fill=head_color)
        # body
        d.rectangle((400, 470, 624, 750), fill=body_color)
        # chest accent
        d.rectangle((460, 530, 564, 620), fill=accent)
        # arms
        d.rectangle((310, 480, 400, 700), fill=body_color)
        d.rectangle((624, 480, 714, 700), fill=body_color)
        # legs
        d.rectangle((420, 750, 500, 920), fill=body_color)
        d.rectangle((524, 750, 604, 920), fill=body_color)
        # boots
        d.rectangle((400, 900, 510, 950), fill=boot)
        d.rectangle((514, 900, 624, 950), fill=boot)
        # eyes
        d.ellipse((445, 320, 475, 360), fill=(255, 255, 255, 255))
        d.ellipse((549, 320, 579, 360), fill=(255, 255, 255, 255))
        d.ellipse((455, 330, 470, 350), fill=(20, 20, 20, 255))
        d.ellipse((559, 330, 574, 350), fill=(20, 20, 20, 255))
        log_always(f"synthesized fake input: {raw.size}")

    out_dir = Path("/tmp/sprite_self_test")
    out_dir.mkdir(parents=True, exist_ok=True)

    # Save raw
    raw.save(out_dir / "raw.png")

    # Post-process
    clean = process_raw_to_clean(raw)
    clean.save(out_dir / "clean.png")
    log_always(f"clean: {clean.size}")

    # Quality gates — disable VLM in self-test by default to avoid Gemini calls
    os.environ.setdefault("SPRITE_ENABLE_VLM_GATE", "0")
    checks = run_quality_gates(clean, prompt="a chibi knight test sprite")
    for c in checks:
        log_always(f"  {c['name']}: {'PASS' if c['pass'] else 'FAIL'} — {c['detail']}")

    # Animation — unpack tuple (frames, durations)
    frames, durations = synthesize_breathing_frames(clean, n_frames=FRAMES, sway_px=2)
    # Cross-frame palette lock for byte-identical colors
    frames = lock_frames_to_shared_palette(frames, n_colors=PALETTE_COLORS)
    frames = [binarize_alpha(f) for f in frames]
    # Baseline alignment so feet land on the same row in every frame
    frames = align_frames_to_baseline(frames)
    for i, f in enumerate(frames):
        f.save(out_dir / f"frame_{i}.png")

    # GIF + thumb (with variable per-frame durations)
    assemble_gif(frames, out_dir / "sprite.gif", frame_ms=durations, upscale=THUMB_UPSCALE)
    save_thumbnail(frames[0], out_dir / "sprite_thumb.png", upscale=THUMB_UPSCALE)

    # Game-resolution outputs (new)
    save_game_resolution_sprite(frames[0], out_dir / "sprite_gameres.png")
    save_sprite_sheet(frames, out_dir / "sprite_sheet.png")

    log_always(f"\nself-test outputs in {out_dir}/")
    for p in sorted(out_dir.iterdir()):
        log_always(f"  {p.name}: {p.stat().st_size} bytes")


# ─────────────────────────────────────────────────────────────────────
# Main entry: stdin/stdout JSON contract
# ─────────────────────────────────────────────────────────────────────

def _error_response(kind: str, message: str, retryable: bool = False,
                    include_traceback: bool = False) -> dict:
    """Build a frozen error response envelope matching the v1 contract schema."""
    err: dict = {
        "kind": kind,
        "message": message,
        "retryable": retryable,
    }
    if include_traceback:
        err["traceback"] = traceback.format_exc()
    return {
        "contract_version": PIPELINE_CONTRACT_VERSION,
        "backend": PIPELINE_BACKEND,
        "pipeline_version": PIPELINE_VERSION,
        "status": "error",
        "error": err,
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--self-test", nargs="?", const="", default=None,
                        help="Run post-processing self-test (skips Gemini call). "
                             "Optionally pass a path to a test PNG.")
    args = parser.parse_args()

    if args.self_test is not None:
        path = args.self_test if args.self_test else None
        try:
            self_test(path)
        except Exception as e:
            log_always(f"SELF-TEST ERROR: {e}")
            log_always(traceback.format_exc())
            sys.exit(1)
        return

    # Read job payload from stdin
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw)
    except Exception as e:
        print(json.dumps(_error_response(
            "invalid_stdin_json", str(e), retryable=False)))
        sys.exit(1)

    if "prompt" not in payload or "output_dir" not in payload:
        print(json.dumps(_error_response(
            "missing_required_fields",
            "payload must include 'prompt' and 'output_dir'",
            retryable=False)))
        sys.exit(1)

    try:
        result = run_pipeline(payload)
        # run_pipeline now emits the frozen contract envelope itself
        # (contract_version, status, backend fields at top level).
        print(json.dumps(result))
    except PipelineError as e:
        log_always(f"PIPELINE ERROR: {e}")
        print(json.dumps(_error_response(
            e.kind, e.detail, retryable=e.retryable,
            include_traceback=DEBUG)))
        sys.exit(1)
    except Exception as e:
        log_always(f"UNEXPECTED ERROR: {e}")
        log_always(traceback.format_exc())
        print(json.dumps(_error_response(
            "unexpected_error", str(e), retryable=False,
            include_traceback=True)))
        sys.exit(1)


if __name__ == "__main__":
    main()
