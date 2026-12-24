"""
Test hooks: deliberately degrade the cached measurements to see how the readings hold up (tools/stress_test.py).
Set GM_PERTURB, e.g. "noise:0.15", "contrast:0.5", "shift:5", "blur:1.3", "scale:0.93", "rotate:3",
"dropview:bottom", "drop:0.1". Not used in normal runs.
"""
import os

import cv2
import numpy as np

SPEC = os.environ.get("GM_PERTURB", "")
_RNG = np.random.default_rng(7)


def active():
    return bool(SPEC)


def _parse():
    if not SPEC:
        return None, None
    k, _, v = SPEC.partition(":")
    return k, v


def drop_clip():
    """True if this clip should be left out (simulated missing files)."""
    k, v = _parse()
    return k == "drop" and _RNG.random() < float(v)


def strips(A):
    """Counter pictures (n, h, w) uint8."""
    k, v = _parse()
    if k is None or not len(A):
        return A
    H, W = A.shape[1:]
    if k == "noise":
        return np.clip(A.astype(np.int16) + _RNG.normal(0, 255 * float(v), A.shape).astype(np.int16), 0, 255).astype(np.uint8)
    if k == "contrast":
        f = float(v)
        return (A.astype(np.float32) * f + 128 * (1 - f)).astype(np.uint8)
    if k == "blur":
        return np.stack([cv2.GaussianBlur(a, (0, 0), float(v)) for a in A])
    if k == "shift":
        M = np.float32([[1, 0, float(v)], [0, 1, float(v) / 2]])
    elif k == "scale":
        M = cv2.getRotationMatrix2D((W / 2, H / 2), 2.0, float(v))
    else:
        return A
    return np.stack([cv2.warpAffine(a, M, (W, H), borderMode=cv2.BORDER_REPLICATE) for a in A])


def profiles(P, view):
    """Dial ray profiles (n, 720), brightness along rays around the hub."""
    k, v = _parse()
    if k is None or not len(P):
        return P
    P = P.astype(np.float32)
    if k == "noise":
        return P + _RNG.normal(0, float(v), P.shape).astype(np.float32) * np.median(P)
    if k == "contrast":
        m = np.median(P, axis=-1, keepdims=True)
        return m + (P - m) * float(v)
    if k == "blur":
        n = max(1, int(round(float(v) * 4)))
        ker = np.ones(2 * n + 1) / (2 * n + 1)
        pad = np.concatenate([P[..., -n:], P, P[..., :n]], axis=-1)
        return np.apply_along_axis(lambda r: np.convolve(r, ker, "valid"), -1, pad)
    if k == "rotate":
        return np.roll(P, int(round(float(v) * P.shape[-1] / 360.0)), axis=-1)
    if k == "dropview" and view == v:
        return np.full_like(P, np.median(P))
    return P
