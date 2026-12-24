"""
Reading number wheel counters from straightened counter pictures (used by stage4_counter.py).

The counter is read as a whole number in every picture:
  * every white wheel is compared with known digit shapes (the meter model's digit library, adapted to the
    footage being read), allowing a small shift, which gives how likely each digit is;
  * the lowest wheels are decoded together (Viterbi) under the meter's rules: the reading never goes down, goes
    up one count at a time, and cannot rise faster than the meter's maximum flow. Across gaps in the video it can
    rise by at most what the maximum flow allows in that time;
  * a misread picture therefore cannot shift the readings after it, unlike counting steps.
"""
from pathlib import Path

import cv2
import numpy as np

CW_, CH_ = 10, 16          # size of one digit picture after resizing
M_ = 2                     # margin around it, for the shift search
NSH = (2 * M_ + 1) ** 2
CEN = M_ * (2 * M_ + 1) + M_
D_ = CW_ * CH_


def cells(strips, lay, w):
    """Picture of white wheel w (with margin) in every strip: (n, CH_+2M_, CW_+2M_) float16."""
    r0, r1, cs, p = lay[:4]
    sx = p / CW_ * 0.95
    sy = (r1 - r0) / CH_
    Mt = np.float32([[sx, 0, cs[w] - (CW_ / 2 + M_) * sx], [0, sy, r0 - M_ * sy]])
    out = np.empty((len(strips), CH_ + 2 * M_, CW_ + 2 * M_), np.float16)
    for i, a in enumerate(strips):
        out[i] = cv2.warpAffine(a, Mt, (CW_ + 2 * M_, CH_ + 2 * M_),
                                flags=cv2.INTER_AREA | cv2.WARP_INVERSE_MAP, borderMode=cv2.BORDER_REPLICATE)
    return out


def win(C, k, idx=None):
    """Normalised digit picture at shift k: (n, D_) float32."""
    dy, dx = divmod(k, 2 * M_ + 1)
    Cc = C if idx is None else C[idx]
    w = Cc[:, dy:dy + CH_, dx:dx + CW_].reshape(len(Cc), -1).astype(np.float32)
    w -= w.mean(1, keepdims=True)
    w /= np.linalg.norm(w, axis=1, keepdims=True) + 1e-3
    return w


def scores(C, tmpl, chunk=20000):
    """Best match (correlation) of every picture with every digit, over shifts and the digit's shape variants:
    (N, 10), and the best shift per digit (N, 10). Digits without shapes score -1."""
    N = len(C)
    out = np.full((N, 10), -1.0, np.float32)
    arg = np.full((N, 10), CEN, np.int8)
    digs = [d for d in range(10) if d in tmpl and len(tmpl[d])]
    if not digs:
        return out, arg
    allT = np.concatenate([tmpl[d] for d in digs]).T
    offs = np.cumsum([0] + [len(tmpl[d]) for d in digs])
    dg = np.array(digs)
    for a0 in range(0, N, chunk):
        idx = np.arange(a0, min(N, a0 + chunk))
        best = np.full((len(idx), len(digs)), -2.0, np.float32)
        bk = np.zeros((len(idx), len(digs)), np.int8)
        for k in range(NSH):
            sc = win(C, k, idx) @ allT
            m = np.stack([sc[:, offs[j]:offs[j + 1]].max(1) for j in range(len(digs))], 1)
            b = m > best
            best = np.where(b, m, best)
            bk = np.where(b, k, bk)
        out[idx[:, None], dg[None, :]] = best
        arg[idx[:, None], dg[None, :]] = bk
    return out, arg


def make_tmpl(by_digit, K=4, min_per=15):
    """Shape variants per digit (k-means centres of normalised pictures, e.g. daylight and infrared)."""
    tm = {}
    crit = (cv2.TERM_CRITERIA_EPS + cv2.TERM_CRITERIA_MAX_ITER, 30, 1e-3)
    for d, X in by_digit.items():
        if len(X) == 0:
            continue
        if len(X) > 6000:
            X = X[np.random.default_rng(d).choice(len(X), 6000, replace=False)]
        k = min(K, max(1, len(X) // min_per))
        if k == 1:
            Cn = X.mean(0, keepdims=True)
        else:
            _, _, Cn = cv2.kmeans(X.astype(np.float32), k, None, crit, 3, cv2.KMEANS_PP_CENTERS)
        Cn = Cn - Cn.mean(1, keepdims=True)
        Cn /= np.linalg.norm(Cn, axis=1, keepdims=True) + 1e-6
        tm[int(d)] = Cn.astype(np.float32)
    return tm


def load_library(path):
    path = Path(path)
    if not path.exists():
        return None
    z = np.load(path)
    return {int(k): z[k].astype(np.float32) for k in z.files if k.isdigit()}


def save_library(path, tm):
    np.savez(path, **{str(d): v for d, v in tm.items()}, geometry=np.array([CW_, CH_, M_]))


def loglik(sc, beta=20.0, eps=0.2):
    """log probability of each digit; mixed with a little of 'no idea' (eps), so that one wheel that is
    confidently wrong for a while (glare, blur) cannot outvote the other wheels and the meter's rules."""
    l = sc * beta
    l = l - l.max(1, keepdims=True)
    p = np.exp(l)
    p /= p.sum(1, keepdims=True)
    return np.log((1 - eps) * p + eps / 10.0).astype(np.float32)


def decode(L, T, nw, dwell, max_counts_per_s, q=0.01, gap_s=30.0, prior=None):
    """Whole-number decoding of the lowest nw wheels (L: list of (N,10) log likelihoods, highest wheel first).
    States: count mod 10**nw, and whether the count went up less than `dwell` pictures ago. A count goes up by one
    at a time and stays at least `dwell` pictures; across a gap (pictures more than gap_s apart) it may rise by at
    most what max_counts_per_s allows. prior: {picture index: (10**nw,) log bonus}.
    Returns (count mod 10**nw per picture, counts gone up since the first picture)."""
    N = len(T)
    S = 10 ** nw
    D = max(1, int(dwell))
    dig = np.array([[(s // 10 ** (nw - 1 - j)) % 10 for j in range(nw)] for s in range(S)])
    NEG = np.float32(-1e9)
    ls, lm = np.float32(np.log(1 - q)), np.float32(np.log(q))
    prior = prior or {}

    def E(n):
        e = np.zeros(S, np.float32)
        for j in range(nw):
            e += L[j][n, dig[:, j]]
        if n in prior:
            e += prior[n]
        return e
    W = np.full((D, S), NEG, np.float32)
    R = E(0)
    rb = np.zeros((N, S), bool)
    gapjump = {}
    head = 0
    for n in range(1, N):
        e = E(n)
        dt = T[n] - T[n - 1]
        if dt > gap_s:
            best = np.maximum(R, W.max(0))
            K = int(min(S - 1, np.ceil(max_counts_per_s * dt) + 1))
            acc = best.copy()
            arg = np.zeros(S, np.int16)
            for k in range(1, K + 1):
                c = np.roll(best, k)
                b = c > acc
                acc = np.where(b, c, acc)
                arg = np.where(b, k, arg)
            gapjump[n] = arg
            R = acc - np.float32(np.log(K + 1)) + e
            W[:] = NEG
            R -= R.max()
            continue
        last = (head + D - 1) % D
        frm_w = W[last] + ls
        stay = R + ls
        rb[n] = frm_w > stay
        newR = np.maximum(frm_w, stay)
        moved = np.roll(R, 1) + lm
        head = (head - 1) % D
        W[head] = moved
        W += e[None, :]
        R = newR + e
        m = max(R.max(), W.max())
        R -= m
        W -= m
    wmax = W.max(0)
    s = int(np.argmax(np.maximum(R, wmax)))
    k_wait = None
    if wmax[s] > R[s]:
        k_wait = max((W[(head + k) % D][s], k) for k in range(D))[1]
    path = np.zeros(N, np.int64)
    moves = np.zeros(N, np.int64)
    for n in range(N - 1, -1, -1):
        path[n] = s
        if n == 0:
            break
        if n in gapjump:
            j = int(gapjump[n][s])
            moves[n] = j
            s = (s - j) % S
            k_wait = None
            continue
        if k_wait is None:
            if rb[n, s]:
                k_wait = D - 1
        elif k_wait == 0:
            moves[n] = 1
            s = (s - 1) % S
            k_wait = None
        else:
            k_wait -= 1
    return path, np.cumsum(moves)


def tenths_within_counts(C, T, count, intervals, iters=2, accept=0.8):
    """Time the steps of the first decimal wheel inside each whole count (where it can be read, i.e. in daylight).
    C: cells of that wheel; intervals: [(a, b)] picture ranges between two count changes. Its digit shapes are
    learned from the footage (starting from evenly spread steps), each interval is decoded as 0 -> 9 in order,
    and an interval is used only if its pictures clearly show that sequence (share >= accept).
    Returns {(a, b): [9 step times]}."""
    if not intervals:
        return {}
    by = {d: [] for d in range(10)}
    for a, b in intervals:
        f = (T[a:b] - T[a]) / max(T[b] - T[a], 1e-6)
        lab = np.minimum(9, (f * 10).astype(int))
        for d in range(10):
            m = np.arange(a, b)[lab == d]
            if len(m):
                by[d].append(win(C, CEN, m))
    tm = make_tmpl({d: np.concatenate(v) for d, v in by.items() if v}, K=2)
    out = {}
    for it in range(iters + 1):
        sc, ag = scores(C, tm)
        L = loglik(sc, eps=0.1)
        paths = {}
        for a, b in intervals:
            n = b - a
            l = L[a:b]
            Dp = np.full((n, 10), -1e9)
            bk = np.zeros((n, 10), bool)
            Dp[0, 0] = l[0, 0]
            for i in range(1, n):
                mv = np.concatenate([[-1e9], Dp[i - 1, :-1]])
                bk[i] = mv > Dp[i - 1]
                Dp[i] = np.maximum(Dp[i - 1], mv) + l[i]
            s, p = 9, np.zeros(n, int)
            for i in range(n - 1, -1, -1):
                p[i] = s
                if i and bk[i, s]:
                    s -= 1
            paths[(a, b)] = p
        if it == iters:
            break
        by = {d: [] for d in range(10)}
        for (a, b), p in paths.items():
            for d in range(10):
                m = np.arange(a, b)[p == d]
                if len(m):
                    ks = ag[m, d]
                    for k in np.unique(ks):
                        by[d].append(win(C, int(k), m[ks == k]))
        tm = make_tmpl({d: np.concatenate(v) for d, v in by.items() if v}, K=3)
    for (a, b), p in paths.items():
        if np.mean(sc[a:b].argmax(1) == p) < accept:
            continue
        idx = np.where(np.diff(p) != 0)[0] + 1
        if len(idx) == 9:
            out[(a, b)] = [0.5 * (T[a + i - 1] + T[a + i]) for i in idx]
    return out
