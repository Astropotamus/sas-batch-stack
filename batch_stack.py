"""
batch_stack.py - stack many targets, one after another, in Seti Astro Suite Pro.

Uses SASpro's own Quick Stack engine (tested with SASpro 2.3.4 and 2.3.7). It reads your
light frames and never changes, moves or deletes them.

Add it to SASpro's Scripts menu, or run it from a command line with SASpro open:
    setiastrosuitepro --run-script C:\\path\\to\\batch_stack.py

Everything is set in its window and remembered for next time. The lights folder
needs one folder per target inside it.

Author:  Astropotamus <potamus@astropotamus.com>
         https://www.astropotamus.com
License: GPL-3.0-or-later, the same license family as SASpro.

Copyright (C) 2026 Astropotamus
This program is free software: you can redistribute it and/or modify it under
the terms of the GNU General Public License as published by the Free Software
Foundation, either version 3 of the License, or (at your option) any later
version. It comes with ABSOLUTELY NO WARRANTY. See
https://www.gnu.org/licenses/ for the full license.
"""
import csv
import dataclasses
import io
import json
import os
import shutil
import sys
import threading
import time
import traceback

from PyQt6.QtCore import QSettings, Qt, QThread, pyqtSignal
from PyQt6.QtWidgets import (QCheckBox, QDialog, QFileDialog, QFormLayout, QGroupBox, QHBoxLayout,
                             QLabel, QLineEdit, QPlainTextEdit, QProgressBar, QPushButton, QSpinBox,
                             QTreeWidget, QTreeWidgetItem, QVBoxLayout)

SCRIPT_NAME = "Batch Stack"             # the name in SASpro's Scripts menu
AUTHOR = "Astropotamus <potamus@astropotamus.com>"
VERSION = "1.8 (2026-12-30)"


@dataclasses.dataclass
class Settings:
    light: str = ""                     # one folder per target
    out: str = ""                       # where stacks go
    temp: str = ""                      # for temporary copies; blank: inside `out`
    darks: str = ""
    flats: str = ""
    even_sky: bool = True               # not used when darks or flats are given
    min_frames: int = 5
    skip: str = "config, script, snapshot, unknown"

    def evens_sky(self):
        return self.even_sky and not (self.darks or self.flats)

    def temp_dir(self):
        """The script's own folder: it is emptied and deleted, so never a folder the user picked."""
        return os.path.join(self.temp or self.out, "batch_stack_temp")

    def skipped(self):
        return {tidy(x).casefold() for x in self.skip.split(",") if x.strip()}

    def problem(self):
        """What is wrong with the folders, or ""."""
        if not self.light:
            return "Choose the folder with your light frames."
        if not os.path.isdir(self.light):
            return f"The lights folder does not exist: {self.light}"
        if not self.out:
            return "Choose a folder to save the stacks in."
        for what, d in (("darks", self.darks), ("flats", self.flats), ("temporary", self.temp)):
            if d and not os.path.isdir(d):
                return f"The {what} folder does not exist: {d}"
        top = os.path.normcase(os.path.abspath(self.light))
        for what, d in (("save", self.out), ("temporary", self.temp)):
            p = os.path.normcase(os.path.abspath(d)) if d else ""
            if p == top or p.startswith(top.rstrip(os.sep) + os.sep):
                return f"The {what} folder must not be inside the lights folder."
        try:
            os.makedirs(self.out, exist_ok=True)
        except OSError as e:
            return f"The save folder can't be created: {e}"
        return ""


S = Settings()


def store():
    return QSettings(QSettings.Format.IniFormat, QSettings.Scope.UserScope, "batch_stack", "batch_stack")


def load_settings():
    q = store()
    for f in dataclasses.fields(Settings):
        try:
            setattr(S, f.name, q.value("settings/" + f.name, f.default, type=type(f.default)))
        except (TypeError, ValueError):
            setattr(S, f.name, f.default)


def save_settings():
    q = store()
    for k, v in dataclasses.asdict(S).items():
        q.setValue("settings/" + k, v)
    q.sync()


CSV_NAME = "stacks.csv"
SCAN_NAME = "scan-cache.json"           # what earlier scans read; safe to delete
CSV_HEAD = ["target", "filter", "exposure_s", "frames_found", "frames_stacked", "hours_stacked", "file", "stacked_at"]
LOG_NAME = "batch_stack.log"
WAIT_NAME = "stacks-waiting.json"        # rows that could not be written to stacks.csv yet


def tidy(name):
    """'M_31' and 'M 31' are the same target."""
    return " ".join(name.replace("_", " ").split())


def safe(text):
    return "".join(c if (c.isalnum() or c in "-+._ ") else "-" for c in text).strip(" .-") or "x"


def frame_key(info):
    """The same exposure saved twice gives the same key."""
    if info.date and info.exposure >= 1:
        return (info.date, round(info.exposure, 3), info.filter.upper(), info.width, info.height)
    return (tidy(os.path.basename(info.path)).casefold(), info.width, info.height)


def out_name(target, g):
    f = g.frames[0]
    parts = [target, f.filter or "Unknown", f"{f.exposure:g}s", f"{f.width}x{f.height}"]
    if f.binning:
        parts.append(f"bin{f.binning}")
    if f.bayer:
        parts.append(f.bayer)
    if S.evens_sky():
        parts.append("evensky2")
    return safe("_".join(parts)) + ".fits"


TILES = 24                              # the sky is measured on this many tiles each way


def run_parallel(fn, n, step, stopped, msg):
    """[fn(0), ..., fn(n - 1)] on a few threads, with progress."""
    from concurrent.futures import ThreadPoolExecutor
    out = []
    with ThreadPoolExecutor(4) as ex:
        for v in ex.map(lambda k: None if stopped() else fn(k), range(n)):
            out.append(v)
            step(len(out), n, msg)
    if stopped():
        raise InterruptedError
    return out


def read_frame(src):
    """(planes, header, rebuild) of a FITS frame as stored. planes: float32, one per color
    (a color mosaic gives its four). rebuild(planes): the image in its own number format."""
    import numpy as np
    from astropy.io import fits
    with fits.open(src, memmap=False) as f:
        hdu = next((h for h in f if h.is_image and h.header.get("NAXIS", 0) >= 2), None)
        if hdu is None:
            raise ValueError(f"no image found in {src}")
        bits = hdu.header.get("BITPIX")
        data = np.asarray(hdu.data)
        header = hdu.header.copy()      # after reading: astropy has updated the scaling cards
    shape, kind = data.shape, data.dtype.newbyteorder("=")
    img = data.squeeze() if data.ndim == 3 and 1 in shape else data
    if img.ndim == 3 and img.shape[-1] == 3:
        views = [(Ellipsis, c) for c in range(3)]
    elif img.ndim == 3 and img.shape[0] == 3:
        views = [(c,) for c in range(3)]
    elif img.ndim == 2 and header.get("BAYERPAT"):
        views = [(slice(i, None, 2), slice(j, None, 2)) for i in (0, 1) for j in (0, 1)]
    elif img.ndim == 2:
        views = [(slice(None), slice(None))]
    else:
        raise ValueError(f"unexpected image layout {shape}, {kind} in {src}")
    if bits == 16 and data.min() >= 0 and data.max() <= 65535:
        kind = np.dtype(np.uint16)

    def rebuild(planes):
        out = np.empty(img.shape, np.float32)
        for v, pl in zip(views, planes):
            out[v] = pl
        out = out.reshape(shape)
        if kind.kind in "iu":
            lim = np.iinfo(kind)
            low = 0 if data.min() >= 0 else lim.min
            out = np.clip(np.rint(out.astype(np.float64)), low, lim.max)
        return out.astype(kind)
    return [img[v].astype(np.float32) for v in views], header, rebuild


def tile_medians(a):
    """TILES x TILES medians; 0 and non-finite pixels are "no data"."""
    import numpy as np
    h, w = a.shape
    ys, xs = np.linspace(0, h, TILES + 1).astype(int), np.linspace(0, w, TILES + 1).astype(int)
    skip = max(1, int((h * w / TILES ** 2 / 4000) ** 0.5))      # about 4,000 pixels a tile are plenty
    out = np.full((TILES, TILES), np.nan, np.float32)
    for i in range(TILES):
        for j in range(TILES):
            t = a[ys[i]:ys[i + 1]:skip, xs[j]:xs[j + 1]:skip]
            t = t[np.isfinite(t) & (t != 0)]
            if t.size > 20:
                out[i, j] = np.median(t)
    return out


def tile_axes():
    import numpy as np
    c = (np.arange(TILES) + 0.5) / TILES
    return np.tile(c, TILES), np.repeat(c, TILES)               # x, y, each 0..1


def poly_terms(x, y):
    x, y = x * 2 - 1, y * 2 - 1
    return [x, y, x * x - 1 / 3, x * y, y * y - 1 / 3]


def solve_sky(tiles, maps):
    """Split what the frames see into target, camera and sky.

    tiles: (frames, TILES^2) medians of one color. maps: each frame's 2x3 transform to the
    reference, both in 0..1 of the frame. A tile is
        target there  +  the frame's own smooth sky  +  a pattern fixed to the sensor.
    The target sits still among the stars, the pattern sits still on the sensor and the sky
    changes from frame to frame, so frames that are shifted or turned tell them apart.
    Returns (sky coefficients per frame, sensor pattern per tile, frame levels)."""
    import numpy as np
    from scipy import linalg, sparse
    n, nt = tiles.shape
    x, y = tile_axes()
    level = np.nanmedian(tiles, 1)
    rel = level / np.mean(level)
    pts = np.stack([np.stack([m[0, 0] * x + m[0, 1] * y + m[0, 2],
                              m[1, 0] * x + m[1, 1] * y + m[1, 2]]) for m in maps])    # n, 2, nt
    lo = pts.min((0, 2))
    cell = np.array([1.0 / TILES, 1.0 / TILES])
    gw, gh = (np.ceil((pts.max((0, 2)) - lo) / cell).astype(int) + 2)
    gx, gy = (pts[:, 0] - lo[0]) / cell[0], (pts[:, 1] - lo[1]) / cell[1]
    ix, iy = np.floor(gx).astype(int), np.floor(gy).astype(int)
    fx, fy = gx - ix, gy - iy
    good = np.isfinite(tiles)
    fi, ti = np.nonzero(good)
    m = fi.size
    P = np.stack(poly_terms(x, y), 1)                           # nt, 5
    n_p = P.shape[1] + 1
    ng = int(gw * gh)
    o_f, o_p = ng, ng + nt              # unknowns: target grid, sensor pattern, sky terms
    size = o_p + n * n_p
    rows = np.arange(m)
    R, C, V = [], [], []

    def put(c, v):
        R.append(rows)
        C.append(c)
        V.append(np.broadcast_to(v, (m,)))
    a, b, u, v = ix[fi, ti], iy[fi, ti], fx[fi, ti], fy[fi, ti]
    for da, db, w in ((0, 0, (1 - u) * (1 - v)), (1, 0, u * (1 - v)), (0, 1, (1 - u) * v), (1, 1, u * v)):
        put((b + db) * gw + a + da, w)
    put(o_p + fi * n_p, 1.0)
    for k in range(P.shape[1]):
        put(o_p + fi * n_p + 1 + k, P[ti, k])
    put(o_f + ti, rel[fi])
    M = sparse.csr_matrix((np.concatenate(V), (np.concatenate(R), np.concatenate(C))), (m, size))
    # Weak ties for what the frames cannot settle: small sky terms, a small sensor
    # pattern, and a smooth target where few frames reach.
    G = np.arange(ng).reshape(gh, gw)
    D = []
    for p0, p1 in ((G[:, :-1], G[:, 1:]), (G[:-1], G[1:])):
        k = p0.size
        D.append(sparse.csr_matrix((np.r_[np.ones(k), -np.ones(k)],
                                    (np.r_[np.arange(k), np.arange(k)], np.r_[p0.ravel(), p1.ravel()])), (k, size)))
    per = m / max(1, nt)                                        # frames per tile
    ridge = np.zeros(size)
    ridge[o_f:o_p] = 1e-3 * per
    ridge[o_p:] = 1e-6 * nt
    ridge[o_p::n_p] = 1e-6 * nt         # a frame's level is free
    D = sparse.vstack(D).tocsr()
    fixed = sparse.diags(ridge) + 1e-2 * (D.T @ D)
    rhs = (tiles - level[:, None])[fi, ti].astype(np.float64)
    wt = np.ones(m)
    for _ in range(8):                                          # stars and trails lose their say
        W = sparse.diags(wt)
        N = (M.T @ W @ M + fixed).tocsr()
        b = M.T @ (wt * rhs)
        # The sky terms of different frames never meet, so they are eliminated first.
        blocks = N[o_p:, o_p:].tobsr((n_p, n_p))
        inv = np.zeros((n, n_p, n_p))
        for k in range(n):
            for q in range(blocks.indptr[k], blocks.indptr[k + 1]):
                if blocks.indices[q] == k:
                    inv[k] = np.linalg.inv(blocks.data[q])
        Di = sparse.bsr_matrix((inv, np.arange(n), np.arange(n + 1)), (n * n_p, n * n_p)).tocsr()
        B = N[:o_p, o_p:]
        BD = B @ Di
        K = N[:o_p, :o_p].toarray()
        for k in range(0, n * n_p, 200 * n_p):                  # dense: it fills up anyway
            part = slice(k, k + 200 * n_p)
            K -= BD[:, part].toarray() @ B[:, part].toarray().T
        K[np.diag_indices(o_p)] += 1e-9 * per
        head = linalg.solve(K, b[:o_p] - BD @ b[o_p:], assume_a="pos")
        sol = np.r_[head, Di @ (b[o_p:] - B.T @ head)]
        res = rhs - M @ sol
        sig = 1.4826 * np.median(np.abs(res - np.median(res))) + 1e-12
        wt = 1 / (1 + (res / (2.5 * sig)) ** 2)
    # What is left in the target of a smooth gradient is taken out once, the same for every
    # frame: that leaves no seams. The fit follows the sky and not what is brighter than it.
    cx, cy = np.meshgrid(np.arange(gw) * cell[0] + lo[0], np.arange(gh) * cell[1] + lo[1])
    hits = np.asarray(M[:, :ng].sum(0)).ravel().reshape(gh, gw)
    ok = seen = (cx > 0) & (cx < 1) & (cy > 0) & (cy < 1) & (hits > 0.3 * np.median(hits[hits > 0]))
    tgt = sol[:ng].reshape(gh, gw)
    T = np.stack([np.ones_like(cx)] + poly_terms(cx, cy), -1)
    for _ in range(8):
        c = np.linalg.lstsq(T[ok], tgt[ok], rcond=None)[0]
        res = tgt - T @ c
        mid = np.median(res[ok])
        sig = 1.4826 * np.median(np.abs(res[ok] - mid)) + 1e-12
        new = seen & (res < mid + 1.5 * sig) & (res > mid - 3 * sig)
        if new.sum() < 0.25 * seen.sum() or (new == ok).all():
            break
        ok = new
    coef = sol[o_p:].reshape(n, n_p)[:, 1:].copy()
    back = np.linalg.pinv(np.c_[np.ones(nt), P])
    for k in range(n):                                          # the same surface, as frame k sees it
        coef[k] += (back @ (np.stack(poly_terms(pts[k, 0], pts[k, 1]), 1) @ c[1:]))[1:]
    return coef, sol[o_f:o_p].reshape(TILES, TILES), rel


def even_out(plane, coef, pattern, rel):
    """The plane without its sky terms and the sensor pattern; empty pixels stay empty."""
    import cv2
    import numpy as np
    h, w = plane.shape
    x = (np.arange(w, dtype=np.float32) + 0.5) / w
    y = ((np.arange(h, dtype=np.float32) + 0.5) / h)[:, None]
    s = sum(np.float32(c) * t for c, t in zip(coef, poly_terms(x, y)))
    pat = cv2.resize(np.float32(pattern - np.median(pattern)), (w, h), interpolation=cv2.INTER_CUBIC)
    return np.where(np.isfinite(plane) & (plane != 0), plane - s - np.float32(rel) * pat, plane)


def whole_mosaic(planes):
    """A full-size gray image from a color mosaic's four planes, without its checkerboard."""
    import cv2
    import numpy as np
    h, w = planes[0].shape
    levels = [float(np.median(p[np.isfinite(p)][::11])) for p in planes]
    out = np.empty((2 * h, 2 * w), np.float32)
    for k, (p, level) in enumerate(zip(planes, levels)):
        out[k // 2::2, k % 2::2] = np.nan_to_num(p, nan=level) - level
    # A hot pixel stands alone: smoothed, it would pass for a star that never moves. A star also
    # shows in the pixels beside it or, through a narrow filter, in the next ones of its color.
    beside = np.float32([[1, 1, 1], [1, 0, 1], [1, 1, 1]]) / 8
    same = np.zeros((5, 5), np.float32)
    same[0, 2] = same[2, 0] = same[2, 4] = same[4, 2] = 0.25
    part = out[::7, ::5]
    noise = 1.4826 * float(np.median(np.abs(part - np.median(part))))
    out[(out > 8 * noise) & (cv2.filter2D(out, -1, beside) < 0.11 * out)
        & (cv2.filter2D(out, -1, same) < 0.11 * out)] = 0
    k = np.float32([0.25, 0.5, 0.25])
    return cv2.sepFilter2D(out, -1, k, k) + np.float32(np.mean(levels))


class Survey:
    """The stars in each frame of a group, and the frame the rest line up on best."""

    def __init__(self, engine, paths, log, step, stopped, shared=None, tiles=False):
        """shared: the star lists of the frame this target's other stacks are lined up on.
        It is kept unless one of this group's own frames fits clearly more of them."""
        import numpy as np
        self.engine, self.cfg = engine, engine.align_settings()
        self.sigmas = engine._sigma_ladder(self.cfg["det_sigma"])     # from strict to faint
        self.paths = paths

        def flat(planes):
            if len(planes) == 4:        # a color mosaic, at its full size as Quick Stack sees it:
                gray = whole_mosaic(planes)     # at half size a small sensor's stars are too small to find
            else:
                gray = np.nan_to_num(np.mean(planes, 0))
            return engine.downsample_gray(gray, engine.solve_downsample(*gray.shape))
        self.flat = flat

        def look(k):
            try:
                planes = read_frame(paths[k])[0]
            except Exception as e:
                return None, None, None, f"{type(e).__name__}: {e}"
            gray = flat(planes)
            # Star lists, found with SEP on the CPU as Quick Stack does. The slow part, so the
            # fainter lists are only made now if this one is short, else when a match needs them.
            pts, count = engine._detect(gray, self.sigmas[0], self.cfg)
            found = [pts]
            if len(pts) < 20:
                found += [engine._detect(gray, s, self.cfg)[0] for s in self.sigmas[1:]]
            return found, count, gray.shape, [tile_medians(p) for p in planes] if tiles else None
        seen = run_parallel(look, len(paths), step, stopped, "Finding stars")
        shapes = [x[2] for x in seen if x[0] is not None]
        if not shapes:
            raise RuntimeError(f"no frame could be read ({seen[0][3]})")
        self.shape = max(set(shapes), key=shapes.count)
        self.stars = [x[0] if x[2] == self.shape else None for x in seen]
        self.tiles = [x[3] for x in seen]

        # Try frames from the middle to the top of the star counts on a sample of the others.
        # The first frame, or the one with the most stars, can be the odd one out.
        good = sorted((k for k in range(len(paths)) if self.stars[k] and len(self.stars[k][-1]) >= 8),
                      key=lambda k: seen[k][1])
        if not good:
            raise engine.NothingAligned("no frame has enough stars to line up on")

        def spread(items, n):
            return [items[int(i)] for i in np.unique(np.linspace(0, len(items) - 1, n).round())]
        cands = spread(good[len(good) // 2:], 10)
        sample = spread(sorted(good), 40)
        lists = run_parallel(lambda j: self.all_stars(cands[j]), len(cands), step, stopped,
                             "Choosing the frame to line up on") + ([shared] if shared else [])

        def score(j):
            return sum(self.match(k, lists[j]) is not None for k in sample)
        scores = run_parallel(score, len(lists), step, stopped, "Choosing the frame to line up on")
        best = max(range(len(cands)), key=lambda j: scores[j])
        self.ref, self.lists = cands[best], lists[best]
        self.own = True
        if shared:
            if scores[-1] >= 0.8 * scores[best]:
                self.own, self.lists = False, shared
            else:
                log("    Does not match this target's other stacks well enough: lined up on its own frame.")

        def fit(k):
            return self.match(k, self.lists)
        self.maps = run_parallel(fit, len(paths), step, stopped, "Lining up")
        self.use = [k for k, T in enumerate(self.maps) if T is not None]
        lost = len(paths) - len(self.use)
        if lost:
            bad = sum(x[0] is None for x in seen)
            few = sum(x is not None and len(x[-1]) < 12 for x in self.stars)
            why = (f"{bad} unreadable, {few} with almost no stars, {max(0, lost - bad - few)} that show another "
                   "part of the sky or are too poor")
            if tiles:
                log(f"    {lost} of {len(paths)} frames do not line up and are left out: {why}")
            else:                       # here the survey only picks the reference
                log(f"    {lost} of {len(paths)} frames did not line up in a first check: {why}. "
                    "Quick Stack tries them all again and lists the ones it skips.")

    def all_stars(self, k):
        """Frame k's star lists down to the faintest."""
        have = self.stars[k]
        if len(have) < len(self.sigmas):
            gray = self.flat(read_frame(self.paths[k])[0])
            have = have + [self.engine._detect(gray, s, self.cfg)[0] for s in self.sigmas[len(have):]]
            self.stars[k] = have
        return have

    def match(self, k, lists):
        """The shift and turn from frame k to a frame with these star lists, or None."""
        if self.stars[k] is None:
            return None
        for i, theirs in enumerate(lists):
            mine = self.stars[k] if i < len(self.stars[k]) else self.all_stars(k)
            T = self.engine.solve_points(mine[i], theirs, self.shape, self.cfg)[0]
            if T is not None and 0.9 <= (T[0, 0] ** 2 + T[1, 0] ** 2) ** 0.5 <= 1.1:
                return T
        return None


def hot_pixels(paths, spots, step, stopped):
    """Where the sensor itself reads high: one True/False map per plane, or None if it can't be told.

    A hot pixel stays put while the sky drifts, and draws the drift's path across the stack.
    spots: where each frame points, in pixels of a plane. Frames are taken from several places,
    so that no star covers the same pixel in most of them."""
    import cv2
    import numpy as np
    places = {}
    for k, (x, y) in enumerate(spots):
        places.setdefault((round(x / 1.5), round(y / 1.5)), []).append(k)
    places = [places[p] for p in sorted(places)]
    if len(places) < 4:
        return None
    places = [places[int(i)] for i in np.unique(np.linspace(0, len(places) - 1, 8).round())]
    places = [[p[int(i)] for i in np.unique(np.linspace(0, len(p) - 1, 6).round())] for p in places]

    def excess(k):
        out = []
        for p in read_frame(paths[k])[0]:
            p = np.nan_to_num(p)
            d = p - cv2.medianBlur(p, 3)
            part = d[::7, ::7]
            noise = 1.4826 * np.median(np.abs(part - np.median(part)))
            out.append(np.clip(d / max(float(noise), 1e-9), -3, 3))
        return out
    total = votes = None
    done, n = 0, sum(map(len, places))
    for place in places:
        here = None
        for at in range(0, len(place), 3):      # three frames in memory at a time
            some = place[at:at + 3]
            for e in run_parallel(lambda j: excess(some[j]), len(some),
                                  lambda d, t, m: step(done + d, n, m), stopped, "Finding hot pixels"):
                here = e if here is None else [a + b for a, b in zip(here, e)]
            done += len(some)
        here = [a / len(place) for a in here]
        if total is None:
            total, votes = [np.zeros_like(a) for a in here], [np.zeros(a.shape, np.uint8) for a in here]
        for t, v, a in zip(total, votes, here):
            t += a
            v += a > 0.4
    least = len(places) * max(1, 4 / n ** 0.5)      # with few frames, noise reaches higher
    return [(t > least) & (v >= 0.7 * len(places)) for t, v in zip(total, votes)]


def flatten_group(engine, paths, folder, log, step, stopped, shared=None):
    """Copies of a group's frames without their own sky glow: (paths, reference, its stars).
    The reference is None when it is the shared one. Raises if it can't be done."""
    import numpy as np
    from astropy.io import fits
    os.makedirs(folder, exist_ok=True)
    need = 1.05 * sum(os.path.getsize(p) for p in paths)
    if shutil.disk_usage(folder).free < need + 5e9:
        raise RuntimeError(f"it needs {need / 1e9:.0f} GB of free space for temporary copies. "
                           "Choose a temporary folder on another drive")
    sv = Survey(engine, paths, log, step, stopped, shared, tiles=True)
    h, w = sv.shape
    use = [k for k in sv.use if np.isfinite(sv.tiles[k][0]).mean() > 0.5]
    # A folder can hold raw frames and copies that are in color already, under the same
    # header cards. Their pixels don't compare, so each kind is worked out on its own.
    kinds = {}
    for k in use:
        kinds.setdefault(len(sv.tiles[k]), []).append(k)
    names = {1: "single-plane", 3: "already in color", 4: "raw color"}
    if len(kinds) > 1:
        log("    These frames are of different kinds, each evened out on its own: "
            + ", ".join(f"{len(ks)} {names.get(c, c)}" for c, ks in kinds.items()))
        for c, ks in kinds.items():
            if len(ks) < 3:
                log(f"    Left out {len(ks)} {names.get(c, c)} frame(s): too few to tell sky from target")
    use = [k for k in use if len(kinds[len(sv.tiles[k])]) >= 3]
    if not use:
        raise engine.NothingAligned(f"only {len(sv.use)} of {len(paths)} frames could be lined up")
    step(0, 0, "Separating sky from target")
    S, Si = np.diag([1 / w, 1 / h]), np.diag([w, h])
    mid = np.array([w / 2, h / 2])
    todo = {}                           # frame -> (its planes' hot pixels, sky, pattern, level)
    for ks in kinds.values():
        if len(ks) < 3:
            continue
        maps = []
        for k in ks:
            T = np.asarray(sv.maps[k], float)
            # Pixel centers are whole numbers in T; tiles count from the frame's edge.
            t = T[:, 2] + 0.5 - T[:, :2] @ np.array([0.5, 0.5])
            maps.append(np.c_[S @ T[:, :2] @ Si, S @ t])
        fit = [solve_sky(np.stack([sv.tiles[k][c].ravel() for k in ks]), maps)
               for c in range(len(sv.tiles[ks[0]]))]
        ph, pw = read_frame(paths[ks[0]])[0][0].shape
        hot = hot_pixels([paths[k] for k in ks],
                         [(np.asarray(sv.maps[k])[:, :2] @ mid + np.asarray(sv.maps[k])[:, 2]) * (pw / w, ph / h)
                          for k in ks], step, stopped)
        if hot is None:
            log("    The frames hardly move against each other, so hot pixels can't be told from stars and stay.")
        else:
            log(f"    {sum(int(m.sum()) for m in hot):,} hot pixels removed from each frame")
        for j, k in enumerate(ks):
            todo[k] = [(m, co[j], pat, rel[j]) for m, (co, pat, rel) in zip(hot or [None] * len(fit), fit)]
    out = [os.path.join(folder, f"{k:05d}.fits") for k in use]

    def cool(p, m):
        import cv2
        return p if m is None else np.where(m, cv2.medianBlur(p, 3), p)

    def write(j):
        planes, header, rebuild = read_frame(paths[use[j]])
        planes = [even_out(cool(p, m), co, pat, rel) for p, (m, co, pat, rel) in zip(planes, todo[use[j]])]
        fits.PrimaryHDU(rebuild(planes), header).writeto(out[j], overwrite=True, output_verify="silentfix")
        return True
    run_parallel(write, len(use), step, stopped, "Evening out the sky")
    return out, out[use.index(sv.ref)] if sv.own and sv.ref in use else None, sv.lists


class ScanCache:
    """Frame details from earlier scans. A file is read again only if it is new, or its
    size or modified time has changed."""

    def __init__(self, engine):
        self.engine, self.old, self.new, self.reused = engine, {}, {}, 0
        self.path = os.path.join(S.out, SCAN_NAME)
        self.fields = [f.name for f in dataclasses.fields(engine.FrameInfo) if f.name != "frames"]
        try:
            with open(self.path, encoding="utf-8") as fh:
                d = json.load(fh)
            if d["fields"] == self.fields:
                self.old = d["files"]
        except (OSError, ValueError, KeyError, TypeError):
            pass

    def probe(self, path):
        try:
            st = os.stat(path)
        except OSError:
            return self.engine.probe_frame(path)
        stamp = [st.st_size, st.st_mtime_ns]
        hit = self.old.get(path)
        if hit and hit[0] == stamp:
            self.reused += 1
            self.new[path] = hit
            return self.engine.FrameInfo(**dict(zip(self.fields, hit[1])))
        info = self.engine.probe_frame(path)
        if info.width and info.height:          # an unreadable file is tried again next time
            self.new[path] = [stamp, [getattr(info, f) for f in self.fields]]
        return info

    def save(self, complete):
        files = self.new if complete else {**self.old, **self.new}
        os.makedirs(S.out, exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"fields": self.fields, "files": files}, fh)
        os.replace(tmp, self.path)


def scan(engine, collect, log, step, stopped):
    """{target: [FrameGroup, ...]}, using and updating the saved scan."""
    cache = ScanCache(engine)
    try:
        return _scan(engine, collect, log, step, stopped, cache.probe)
    finally:
        try:
            cache.save(complete=not stopped())
            log(f"{cache.reused} frames known from the last scan, {len(cache.new) - cache.reused} read now")
        except Exception as e:
            log(f"The scan could not be saved for next time: {e}")


def _scan(engine, collect, log, step, stopped, probe):
    """{target: [FrameGroup, ...]}, duplicates left out."""
    from concurrent.futures import ThreadPoolExecutor
    folders, skip = {}, S.skipped()
    for d in sorted(os.listdir(S.light)):
        full = os.path.join(S.light, d)
        name = tidy(d)
        if os.path.isdir(full) and name.casefold() not in skip:
            folders.setdefault(name.casefold(), (name, []))[1].append(full)
    targets = {}
    for i, (name, dirs) in enumerate(folders.values(), 1):
        if stopped():
            return {}
        step(i, len(folders), f"Reading {name}")
        with ThreadPoolExecutor(8) as ex:
            infos = list(ex.map(probe, collect(dirs)))
        seen, keep, dup, other = set(), [], 0, 0
        for info in infos:
            if engine.frame_kind(info) not in ("", "light") or engine.is_master(info) and info.ncombine > 1:
                other += 1
                continue
            k = frame_key(info)
            if k in seen:
                dup += 1
                continue
            seen.add(k)
            info.obj = name             # the folder names the target, not the header
            keep.append(info)
        groups = [g for g in engine.group_frames(keep) if len(g.frames) >= S.min_frames]
        if dup or other:
            log(f"{name}: left out {dup} duplicate and {other} non-light file(s)")
        if groups:
            targets[name] = groups
    return targets


def load_calibration(engine, collect, log):
    pools = {"dark": [], "flat": []}
    for kind, folder in (("dark", S.darks), ("flat", S.flats)):
        if not folder:
            continue
        if not os.path.isdir(folder):
            raise RuntimeError(f"The {kind}s folder does not exist: {folder}")
        raw = []
        for p in collect([folder]):
            info = engine.probe_frame(p)
            if engine.route_file(info, as_master=True) not in (kind, "unknown"):
                continue
            (pools[kind] if engine.is_master(info) else raw).append(info)
        pools[kind] += engine.raw_sets(raw, kind)
        log(f"{len(pools[kind])} master {kind}(s) available")
    return pools["dark"], pools["flat"]


def keep_awake(on):
    """Stop Windows going to sleep during the run."""
    if sys.platform == "win32":
        import ctypes
        ctypes.windll.kernel32.SetThreadExecutionState(0x80000001 if on else 0x80000000)


def file_time(path):
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(os.path.getmtime(path)))
    except OSError:
        return ""


def read_csv(path):
    """(rows, separator) of stacks.csv, which may have been saved again by a spreadsheet."""
    with open(path, "rb") as fh:
        raw = fh.read()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("cp1252", "replace")
    lines = text.splitlines()
    sep = max(",;\t", key=lines[0].count) if lines else ","
    return [x for x in csv.reader(lines, delimiter=sep) if x], sep


def listed():
    """The stacks that stacks.csv, or the rows waiting for it, already name."""
    names = {x["file"] for x in waiting()}
    try:
        rows, _ = read_csv(os.path.join(S.out, CSV_NAME))
        k = rows[0].index("file")
        names |= {x[k] for x in rows[1:] if len(x) > k}
    except (OSError, IndexError, ValueError):
        pass
    return names


def waiting():
    try:
        with open(os.path.join(S.out, WAIT_NAME), encoding="utf-8") as fh:
            return [dict(x, file=x["file"]) for x in json.load(fh)]
    except (OSError, ValueError, KeyError, TypeError):
        return []


def write_whole(path, text, encoding):
    with open(path + ".new", "w", newline="", encoding=encoding) as fh:
        fh.write(text)
    os.replace(path + ".new", path)


def record(row=None):
    """Add a row, and any that are waiting, to stacks.csv. A spreadsheet that has the file
    open locks it on Windows: the rows then wait in a file of their own. False if so."""
    rows = [x for x in waiting() if not row or x["file"] != row["file"]] + ([row] if row else [])
    if not rows:
        return True
    path, wait = os.path.join(S.out, CSV_NAME), os.path.join(S.out, WAIT_NAME)
    try:
        old, sep = read_csv(path) if os.path.exists(path) else ([], ",")
        head = old[0] if old else list(CSV_HEAD)
        if "file" not in head:
            head, old = list(CSV_HEAD), [CSV_HEAD] + old
        if "stacked_at" not in head:            # made by an earlier version
            k, n = head.index("file"), len(head)
            head = head + ["stacked_at"]
            old = [head] + [(x + [""] * n)[:n] + [file_time(os.path.join(S.out, x[k])) if len(x) > k else ""]
                            for x in old[1:]]
        buf = io.StringIO()
        w = csv.writer(buf, delimiter=sep)
        w.writerow(head)
        k, again = head.index("file"), {x["file"] for x in rows}      # stacked anew: one row each
        w.writerows(x for x in old[1:] if len(x) <= k or x[k] not in again)
        w.writerows([x.get(c, "") for c in head] for x in rows)
        write_whole(path, buf.getvalue(), "utf-8-sig")
    except OSError:
        try:
            os.remove(path + ".new")
        except OSError:
            pass
        write_whole(wait, json.dumps(rows, ensure_ascii=False), "utf-8")
        return False
    if os.path.exists(wait):
        os.remove(wait)
    return True


def csv_row(target, g, name, used):
    f = g.frames[0]
    return dict(zip(CSV_HEAD, [target, f.filter, f"{f.exposure:g}", len(g.frames), used,
                               f"{used * f.exposure / 3600:.2f}", name,
                               file_time(os.path.join(S.out, name))]))


def list_finished(target, g, name):
    """A finished stack that stacks.csv does not name: add it, from the stack's own header."""
    from astropy.io import fits
    used = int(fits.getheader(os.path.join(S.out, name)).get("NCOMBINE") or 0)
    if used:
        record(csv_row(target, g, name, used))


def stack_all(*args, **kw):
    try:
        return _stack_all(*args, **kw)
    finally:
        shutil.rmtree(S.temp_dir(), ignore_errors=True)


def _stack_all(engine, targets, save, log, step, stopped, session=None, darks=(), flats=()):
    """Stack every group of every target. Returns (made, already there, failed)."""
    os.makedirs(S.out, exist_ok=True)
    made = there = failed = 0
    total = sum(len(g) for g in targets.values())
    n = 0
    temp = S.temp_dir()
    names = listed()
    for target, groups in targets.items():
        shutil.rmtree(temp, ignore_errors=True)     # the last target's copies
        refs = {}                       # frame size -> (reference, its stars), so the filters line up
        for g in engine.reference_order(groups):
            if stopped():
                return made, there, failed
            n += 1
            f = g.frames[0]
            name = out_name(target, g)
            out = os.path.join(S.out, name)
            pre = f"[{n}/{total}] {name}: "
            if os.path.exists(out):
                log(pre + "already stacked, skipped")
                there += 1
                try:
                    if name not in names:
                        list_finished(target, g, name)
                except Exception as e:
                    log(f"    It could not be added to {CSV_NAME}: {e}")
                continue
            log(pre + f"{len(g.frames)} frames")

            def prog(d, t, m, p=f"[{n}/{total}] {target}: "):
                step(d, t, p + m)
            try:
                masters = None
                if darks or flats:
                    masters, notes = engine.pick_masters(f, list(darks), list(flats), None)
                    for line in notes:
                        log("    " + line)
                    if masters:
                        engine.ensure_made(masters, list(darks) + list(flats), log,
                                           progress=prog, stopped=stopped)

                paths = [i.path for i in g.frames]
                size = (f.width, f.height)
                ref, stars = refs.get(size, (None, None))
                if S.evens_sky():
                    paths, own, stars = flatten_group(engine, paths, os.path.join(temp, str(n)), log, prog,
                                                      stopped, stars)
                else:
                    sv = Survey(engine, paths, log, prog, stopped, stars)
                    own, stars = paths[sv.ref] if sv.own else None, sv.lists

                def go(on):
                    return engine.stack_frames(paths, ref_path=on, masters=masters,
                                               log=lambda s: log("    " + s), progress=prog,
                                               should_stop=stopped, session=session)
                try:
                    r = go(own or ref)
                except engine.NothingAligned:
                    if own:
                        raise
                    log("    Does not match this target's other stacks: lined up on its own frame.")
                    r = go(None)
                refs.setdefault(size, (r.ref, stars))
                if paths[0].startswith(temp):
                    r.header["HISTORY"] = f"batch_stack.py: sky glow and sensor pattern removed per frame"
                tmp = out[:-5] + ".partial.fits"
                save(r, tmp)
                if not os.path.isfile(tmp) or not os.path.getsize(tmp):
                    raise RuntimeError("SASpro did not write the stack to disk")
                os.replace(tmp, out)
                made += 1
                try:
                    record(csv_row(target, g, name, r.used))
                except OSError as e:
                    log(f"    The stack is saved, but {CSV_NAME} could not be updated: {e}")
            except InterruptedError:
                return made, there, failed
            except Exception as e:
                failed += 1
                log(f"    FAILED: {type(e).__name__}: {e}")
                if not isinstance(e, engine.NothingAligned):
                    log(traceback.format_exc())
    return made, there, failed


class Job(QThread):
    line = pyqtSignal(str)
    prog = pyqtSignal(int, int, str)
    scanned = pyqtSignal(object)
    ended = pyqtSignal(str)

    def __init__(self, engine, collect, save, targets=None):
        super().__init__()
        self.engine, self.collect, self.save, self.targets = engine, collect, save, targets
        self.stop = threading.Event()

    def run(self):
        session = None
        try:
            keep_awake(True)
            if self.targets is None:
                t = scan(self.engine, self.collect, self.line.emit, self.prog.emit, self.stop.is_set)
                if not self.stop.is_set():
                    self.scanned.emit(t)
                self.ended.emit("The scan was stopped. Click Scan for targets to carry on."
                                if self.stop.is_set() else f"{len(t)} targets found. Select the ones to stack.")
                return
            darks, flats = load_calibration(self.engine, self.collect, self.line.emit)
            try:
                from setiastro.saspro import quick_stack_gpu as gpu
                session = gpu.GpuSession()
                session.start()
            except Exception as e:
                session = None
                self.line.emit(f"GPU not available ({e}): using the CPU")
            made, there, failed = stack_all(self.engine, self.targets, self.save, self.line.emit,
                                            self.prog.emit, self.stop.is_set, session, darks, flats)
            try:
                if not record():
                    self.line.emit(f"{CSV_NAME} is open in another program, so it could not be updated. Close it: "
                                   "the missing rows are kept and added the next time you stack.")
            except OSError as e:
                self.line.emit(f"{CSV_NAME} could not be updated: {e}")
            word = "Stopped" if self.stop.is_set() else "Finished"
            self.ended.emit(f"{word}: {made} stacked, {there} already there, {failed} failed. "
                            f"Results are in {S.out}")
        except Exception as e:
            self.line.emit(traceback.format_exc())
            self.ended.emit(f"Stopped by an error: {e}")
        finally:
            if session is not None:
                session.close()
            keep_awake(False)


class Row(QTreeWidgetItem):
    """A row that sorts by value, not by text."""
    def __init__(self, texts, keys):
        super().__init__(texts)
        self.keys = keys

    def __lt__(self, other):
        c = self.treeWidget().sortColumn()
        return self.keys[c] < other.keys[c]


def make_row(name, frames):
    """Name | last image | frames | hours"""
    last = max((i.date for i in frames), default="")
    sec = sum(i.exposure for i in frames)
    return Row([name, last[:10] or "?", str(len(frames)), f"{sec / 3600:.1f}"],
               [name.casefold(), last, len(frames), sec])


class Window(QDialog):
    FOLDERS = (("light", "Light frames", "The folder that holds one folder per target."),
               ("out", "Save stacks in", "Created if it does not exist."),
               ("temp", "Temporary files", "Optional. Blank: inside the save folder. Needs about as much "
                                           "room as one target's frames; emptied afterwards."),
               ("darks", "Darks", "Optional. Leave blank if the lights are already calibrated."),
               ("flats", "Flats", "Optional. Leave blank if the lights are already calibrated."))

    def __init__(self, parent, engine, collect, save):
        super().__init__(parent)
        self.setWindowTitle(f"Batch stack {VERSION}")
        self.setWindowFlag(Qt.WindowType.WindowMinMaxButtonsHint, True)
        self.resize(950, 850)
        self.args = (engine, collect, save)
        self.job = None
        self.closing = False
        self.scanned = None             # the settings the list was made with

        self.box = QGroupBox("Settings (remembered for next time)")
        form = QFormLayout(self.box)
        self.edits = {}
        for key, label, tip in self.FOLDERS:
            e = QLineEdit(getattr(S, key))
            e.setToolTip(tip)
            e.setPlaceholderText(tip)
            b = QPushButton("Browse...")
            b.setAutoDefault(False)
            b.clicked.connect(lambda _=False, k=key: self.browse(k))
            row = QHBoxLayout()
            row.addWidget(e, 1)
            row.addWidget(b)
            form.addRow(label, row)
            self.edits[key] = e
        self.c_even = QCheckBox("Even out the sky background (not used with darks or flats)")
        self.c_even.setToolTip("Removes each frame's own sky glow and patterns fixed to the camera, which "
                               "otherwise leave wedges and bands when frames are turned against each other.")
        self.c_even.setChecked(S.even_sky)
        self.n_min = QSpinBox()
        self.n_min.setRange(2, 9999)
        self.n_min.setValue(S.min_frames)
        row = QHBoxLayout()
        row.addWidget(self.c_even, 1)
        row.addWidget(QLabel("Fewest frames per stack"))
        row.addWidget(self.n_min)
        form.addRow("", row)
        self.e_skip = QLineEdit(S.skip)
        self.e_skip.setToolTip("Folder names to leave out, separated by commas.")
        form.addRow("Skip folders", self.e_skip)

        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["Target / stack", "Last image", "Frames", "Hours"])
        for c, w in enumerate((560, 110, 80, 80)):
            self.tree.setColumnWidth(c, w)
        self.tree.header().setStretchLastSection(False)
        self.tree.header().setToolTip("Click a heading to sort. Click it again to reverse the order.")
        q = store()
        col = min(3, max(0, q.value("view/column", 3, type=int)))
        down = q.value("view/descending", True, type=bool)
        self.tree.sortByColumn(col, Qt.SortOrder.DescendingOrder if down else Qt.SortOrder.AscendingOrder)
        self.tree.setSortingEnabled(True)
        self.tree.header().sortIndicatorChanged.connect(self.sorted_by)

        self.status = QLabel("")
        self.status.setWordWrap(True)
        self.bar = QProgressBar()
        self.log = QPlainTextEdit(readOnly=True)
        self.log.setMaximumBlockCount(20000)
        self.b_scan = QPushButton("Scan for targets")
        self.b_all, self.b_none = QPushButton("Select all"), QPushButton("Select none")
        self.b_go, self.b_stop = QPushButton("Stack selected targets"), QPushButton("Stop")
        self.b_scan.clicked.connect(self.scan)
        self.b_all.clicked.connect(lambda: self.select_all(True))
        self.b_none.clicked.connect(lambda: self.select_all(False))
        self.b_go.clicked.connect(self.go)
        self.b_stop.clicked.connect(self.halt)
        row = QHBoxLayout()
        for b in (self.b_scan, self.b_all, self.b_none, self.b_go, self.b_stop):
            b.setAutoDefault(False)
            row.addWidget(b)
        v = QVBoxLayout(self)
        v.addWidget(self.box)
        v.addWidget(self.tree, 3)
        v.addLayout(row)
        v.addWidget(self.status)
        v.addWidget(self.bar)
        v.addWidget(self.log, 2)
        self.busy(False)
        self.say(f"batch_stack.py {VERSION} by {AUTHOR}")
        if S.problem():
            self.status.setText("Choose your folders above, then click Scan for targets.")
        else:
            self.scan()

    # ---- settings ----
    def browse(self, key):
        e = self.edits[key]
        d = QFileDialog.getExistingDirectory(self, "Choose a folder", e.text() or S.light)
        if d:
            e.setText(os.path.normpath(d))

    def apply(self):
        """Take over and save what the window says. False, with the reason shown, if it can't be used."""
        for key, e in self.edits.items():
            t = e.text().strip().strip('"')
            setattr(S, key, os.path.normpath(t) if t else "")
        S.even_sky, S.min_frames, S.skip = self.c_even.isChecked(), self.n_min.value(), self.e_skip.text()
        bad = S.problem()
        if bad:
            self.status.setText(bad)
            return False
        save_settings()
        return True

    def list_key(self):
        return S.light, S.min_frames, S.skip

    def sorted_by(self, col, order):
        q = store()
        q.setValue("view/column", col)
        q.setValue("view/descending", order == Qt.SortOrder.DescendingOrder)

    # ---- jobs ----
    def scan(self):
        if self.apply():
            self.keep = {it.data(0, Qt.ItemDataRole.UserRole)[0] for it in self.items() if self.is_selected(it)}
            self.tree.clear()
            self.scanned = None
            self.start(None)

    def start(self, targets):
        self.job = Job(*self.args, targets)
        self.job.line.connect(self.say)
        self.job.prog.connect(self.step)
        self.job.scanned.connect(self.fill)
        self.job.ended.connect(self.say)
        self.job.ended.connect(self.status.setText)
        self.job.finished.connect(self.idle)
        self.busy(True)
        self.job.start()

    def busy(self, on):
        for w in (self.box, self.b_scan, self.b_all, self.b_none, self.b_go, self.tree):
            w.setEnabled(not on)
        self.b_stop.setEnabled(on)

    def idle(self):
        self.busy(False)
        self.bar.setRange(0, 1)
        self.bar.setValue(1)
        if self.closing:
            self.close()

    def say(self, s):
        self.log.appendPlainText(s)
        print(s)
        try:                            # also to a file, to look back at or to send
            if os.path.isdir(S.out):
                with open(os.path.join(S.out, LOG_NAME), "a", encoding="utf-8") as fh:
                    fh.write(time.strftime("%Y-%m-%d %H:%M:%S  ") + s + "\n")
        except OSError:
            pass

    def step(self, done, total, msg):
        self.bar.setRange(0, total)
        self.bar.setValue(done)
        self.status.setText(msg)

    def fill(self, targets):
        self.scanned = self.list_key()
        self.tree.setSortingEnabled(False)
        for name, groups in targets.items():
            it = make_row(name, [i for g in groups for i in g.frames])
            it.setCheckState(0, Qt.CheckState.Checked if name in self.keep else Qt.CheckState.Unchecked)
            it.setData(0, Qt.ItemDataRole.UserRole, (name, groups))
            for g in groups:
                it.addChild(make_row(out_name(name, g), g.frames))
            self.tree.addTopLevelItem(it)
        self.tree.setSortingEnabled(True)

    def items(self):
        return [self.tree.topLevelItem(i) for i in range(self.tree.topLevelItemCount())]

    @staticmethod
    def is_selected(it):
        return it.checkState(0) == Qt.CheckState.Checked

    def select_all(self, on):
        for it in self.items():
            it.setCheckState(0, Qt.CheckState.Checked if on else Qt.CheckState.Unchecked)

    def go(self):
        if not self.apply():
            return
        if self.scanned != self.list_key():
            self.scan()
            self.say("The settings changed, so the list is being made again. "
                     "Then click Stack selected targets once more.")
            return
        # In the order shown, so the sorting also says what is stacked first.
        picked = dict(it.data(0, Qt.ItemDataRole.UserRole) for it in self.items() if self.is_selected(it))
        if picked:
            self.start(picked)
        else:
            self.status.setText("Select at least one target first.")

    def halt(self):
        if self.job is not None:
            self.job.stop.set()
            self.status.setText("Stopping...")

    def closeEvent(self, e):
        if self.job is not None and self.job.isRunning():
            self.closing = True         # closes by itself once the job has stopped
            self.halt()
            e.ignore()
        else:
            e.accept()

    def reject(self):
        self.close()


def run(ctx):
    from setiastro.saspro import quick_stack_worker as engine
    from setiastro.saspro.quick_stack import collect_frames
    missing = [n for n in ("NothingAligned", "reference_order", "pick_masters", "ensure_made", "raw_sets")
               if not hasattr(engine, n)]
    if missing:
        raise RuntimeError("This SASpro is too old for batch_stack.py. Update to 2.3.4 or later.")
    load_settings()

    def save(r, path):
        ctx.save_image(r.image, path, original_format="fits", bit_depth="32-bit floating point",
                       original_header=r.header, is_mono=r.image.ndim == 2)
    w = Window(ctx.main_window(), engine, collect_frames, save)
    ctx.main_window()._batch_stack_window = w       # keep it alive
    w.show()
