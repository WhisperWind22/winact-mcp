"""Two-frame, template-free looming estimates. Image expansion is not a depth measurement."""
from __future__ import annotations

import math
from typing import Any

from winact_mcp.extensions.gw2_state import delta, heading


def expansion(before: Any, after: Any) -> dict[str, Any]:
    """Compare textured patches under radial scaling about the view centre.

    Search away from the avatar and UI. Only report a sector if independent
    patches prefer a similar scale over stationary and competing matches.
    """
    import numpy as np
    from PIL import Image

    def thumbnail(pixels: Any) -> Any:
        return np.asarray(Image.fromarray(pixels).convert('L').resize((256, 144), Image.Resampling.BILINEAR))

    first, last = thumbnail(before), thumbnail(after)
    # 3 sectors × 2 columns × 3 rows. Sample the upper world view, not the mount.
    y, x = np.meshgrid([31, 46, 61], [48, 78, 108, 147, 177, 207], indexing='ij')
    offsets = np.arange(-6, 7)
    x = (x.ravel()[:, None] + np.tile(offsets, 13))
    y = (y.ravel()[:, None] + np.repeat(offsets, 13))
    base = first[y, x].astype(np.float32)
    base -= base.mean(axis=1, keepdims=True)
    textured = base.std(axis=1) >= 8
    if not textured.any():
        return {'status': 'unknown', 'reason': 'insufficient_texture'}
    # At most 21 * 18 * 169 samples, independent of desktop size. Include
    # negative scales so receding patterns are not forced into a positive match.
    scales = np.arange(-4, 17, dtype=np.float32)[:, None, None] / 50
    xx = np.rint(x + (x - 127.5) * scales).astype(np.intp)
    yy = np.rint(y + (y - 71.5) * scales).astype(np.intp)
    candidates = last[yy, xx].astype(np.float32)
    candidates -= candidates.mean(axis=2, keepdims=True)
    norm = np.linalg.norm(candidates, axis=2) * np.linalg.norm(base, axis=1)
    score = np.einsum('ijk,jk->ij', candidates, base) / np.maximum(norm, 1.)
    best = score.argmax(axis=0)
    peak = score.max(axis=0)
    score[np.abs(np.arange(len(scales))[:, None] - best) <= 1] = -1
    usable = textured & (peak >= .82) & (peak - score.max(axis=0) >= .08) & (best < len(scales) - 1)
    estimates = {}
    for i, sector in enumerate(('left', 'center', 'right')):
        matches = usable & (np.arange(len(best)) % 6 // 2 == i)
        if matches.sum() < 3:
            continue
        values = best[matches]
        median = np.median(values)
        agreement = int((np.abs(values - median) <= 1).sum())
        if agreement >= 3 and agreement * 3 >= len(values) * 2:
            estimates[sector] = {'expansion_pct': int(round((median - 4) * 2)), 'patches': agreement}
    if not estimates:
        return {'status': 'unknown', 'reason': 'ambiguous_motion'}
    return {'status': 'measured', 'sectors': estimates,
            'rapid_expansion': [key for key, value in estimates.items() if value['expansion_pct'] >= 10]}


def motion_reason(before: dict[str, Any], after: dict[str, Any]) -> str | None:
    """Reject turns, sideways travel and climbs: the scale model assumes forward motion."""
    if math.dist(before['camera_front'], after['camera_front']) > .01:
        return 'camera_changed'
    dx, dy, dz = (b - a for a, b in zip(before['position'], after['position']))
    horizontal = math.hypot(dx, dz)
    if horizontal < .2:
        return 'insufficient_translation'
    offset = delta(after['camera_heading'], heading(dx, dz))
    if offset is None or abs(offset) > 12 or abs(dy) > horizontal * .35:
        return 'not_forward_motion'
    return None
