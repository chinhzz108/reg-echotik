// Local (offline) solver for puzzle-slider captchas (TikTok, GeeTest-like).
//
// Finds the X position of the puzzle-shaped gap in the background image.
// Pure functions on ImageData-like objects { width, height, data: RGBA bytes },
// so it runs in content scripts and can be unit-tested in Node.
//
// Method
//  1. Puzzle mask from the piece image's alpha channel (exact jigsaw shape).
//  2. Sobel edge map of the background, dilated 3x3 to tolerate 1px offsets.
//  3. Slide the piece outline over the background: score = mean edge strength
//     along the outline + darkness (gap interior is darker than its ring).
//  4. Re-rank the best candidates with normalized cross-correlation between the
//     piece texture and the background inside the mask (the gap is the same
//     texture, only darkened -> NCC stays high).
//  5. Confidence = margin between the best and the runner-up candidate.
(function (root) {
  'use strict';

  function toGray(img) {
    const { width: w, height: h, data: d } = img;
    const g = new Float32Array(w * h);
    for (let i = 0, j = 0; i < g.length; i++, j += 4) {
      g[i] = (0.299 * d[j] + 0.587 * d[j + 1] + 0.114 * d[j + 2]) / 255;
    }
    return g;
  }

  function sobel(g, w, h) {
    const e = new Float32Array(w * h);
    for (let y = 1; y < h - 1; y++) {
      for (let x = 1; x < w - 1; x++) {
        const i = y * w + x;
        const tl = g[i - w - 1], tc = g[i - w], tr = g[i - w + 1];
        const ml = g[i - 1], mr = g[i + 1];
        const bl = g[i + w - 1], bc = g[i + w], br = g[i + w + 1];
        const gx = tr + 2 * mr + br - tl - 2 * ml - bl;
        const gy = bl + 2 * bc + br - tl - 2 * tc - tr;
        e[i] = Math.sqrt(gx * gx + gy * gy);
      }
    }
    return e;
  }

  function maxFilter3(src, w, h) {
    const tmp = new Float32Array(w * h);
    const out = new Float32Array(w * h);
    for (let y = 0; y < h; y++) {
      for (let x = 0; x < w; x++) {
        const i = y * w + x;
        let m = src[i];
        if (x > 0 && src[i - 1] > m) m = src[i - 1];
        if (x < w - 1 && src[i + 1] > m) m = src[i + 1];
        tmp[i] = m;
      }
    }
    for (let y = 0; y < h; y++) {
      for (let x = 0; x < w; x++) {
        const i = y * w + x;
        let m = tmp[i];
        if (y > 0 && tmp[i - w] > m) m = tmp[i - w];
        if (y < h - 1 && tmp[i + w] > m) m = tmp[i + w];
        out[i] = m;
      }
    }
    return out;
  }

  /** Bilinear RGBA resize. */
  function resize(img, nw, nh) {
    nw = Math.max(1, Math.round(nw));
    nh = Math.max(1, Math.round(nh));
    const { width: w, height: h, data: d } = img;
    if (nw === w && nh === h) return img;
    const out = new Uint8ClampedArray(nw * nh * 4);
    const sx = w / nw, sy = h / nh;
    for (let y = 0; y < nh; y++) {
      const fy = Math.min(h - 1, Math.max(0, (y + 0.5) * sy - 0.5));
      const y0 = Math.floor(fy), y1 = Math.min(h - 1, y0 + 1), ty = fy - y0;
      for (let x = 0; x < nw; x++) {
        const fx = Math.min(w - 1, Math.max(0, (x + 0.5) * sx - 0.5));
        const x0 = Math.floor(fx), x1 = Math.min(w - 1, x0 + 1), tx = fx - x0;
        const o = (y * nw + x) * 4;
        for (let c = 0; c < 4; c++) {
          const a = d[(y0 * w + x0) * 4 + c], b = d[(y0 * w + x1) * 4 + c];
          const p = d[(y1 * w + x0) * 4 + c], q = d[(y1 * w + x1) * 4 + c];
          out[o + c] = (a * (1 - tx) + b * tx) * (1 - ty) + (p * (1 - tx) + q * tx) * ty;
        }
      }
    }
    return { width: nw, height: nh, data: out };
  }

  /** Mask from alpha; null if the image is (almost) fully opaque. */
  function alphaMask(img) {
    const { width: w, height: h, data: d } = img;
    const m = new Uint8Array(w * h);
    let transparent = 0;
    for (let i = 0; i < m.length; i++) {
      if (d[i * 4 + 3] > 127) m[i] = 1;
      else transparent++;
    }
    return transparent / m.length < 0.03 ? null : m;
  }

  function erode(m, w, h, r) {
    let cur = m;
    for (let k = 0; k < r; k++) {
      const nxt = new Uint8Array(w * h);
      for (let y = 1; y < h - 1; y++) {
        for (let x = 1; x < w - 1; x++) {
          const i = y * w + x;
          nxt[i] = cur[i] & cur[i - 1] & cur[i + 1] & cur[i - w] & cur[i + w];
        }
      }
      cur = nxt;
    }
    return cur;
  }

  function dilate(m, w, h, r) {
    let cur = m;
    for (let k = 0; k < r; k++) {
      const nxt = new Uint8Array(w * h);
      for (let y = 0; y < h; y++) {
        for (let x = 0; x < w; x++) {
          const i = y * w + x;
          nxt[i] =
            cur[i] |
            (x > 0 ? cur[i - 1] : 0) |
            (x < w - 1 ? cur[i + 1] : 0) |
            (y > 0 ? cur[i - w] : 0) |
            (y < h - 1 ? cur[i + w] : 0);
        }
      }
      cur = nxt;
    }
    return cur;
  }

  /** Points (dx, dy) where mask a is set and b is not. */
  function diffPoints(a, b, w, h) {
    const xs = [], ys = [];
    for (let y = 0; y < h; y++) {
      for (let x = 0; x < w; x++) {
        const i = y * w + x;
        if (a[i] && !b[i]) {
          xs.push(x);
          ys.push(y);
        }
      }
    }
    return { xs: Int32Array.from(xs), ys: Int32Array.from(ys) };
  }

  function bbox(m, w, h) {
    let x0 = w, y0 = h, x1 = -1, y1 = -1;
    for (let y = 0; y < h; y++) {
      for (let x = 0; x < w; x++) {
        if (m[y * w + x]) {
          if (x < x0) x0 = x;
          if (x > x1) x1 = x;
          if (y < y0) y0 = y;
          if (y > y1) y1 = y;
        }
      }
    }
    return x1 < 0 ? null : { x0, y0, x1, y1 };
  }

  /** Crop the piece to its mask bounding box (plus a margin for the ring). */
  function cropToMask(img, m, pad) {
    const { width: w, height: h } = img;
    const bb = bbox(m, w, h);
    if (!bb) return null;
    const x0 = Math.max(0, bb.x0 - pad), y0 = Math.max(0, bb.y0 - pad);
    const x1 = Math.min(w - 1, bb.x1 + pad), y1 = Math.min(h - 1, bb.y1 + pad);
    const cw = x1 - x0 + 1, ch = y1 - y0 + 1;
    const data = new Uint8ClampedArray(cw * ch * 4);
    const mask = new Uint8Array(cw * ch);
    for (let y = 0; y < ch; y++) {
      for (let x = 0; x < cw; x++) {
        const si = (y + y0) * w + (x + x0), di = y * cw + x;
        mask[di] = m[si];
        for (let c = 0; c < 4; c++) data[di * 4 + c] = img.data[si * 4 + c];
      }
    }
    return { img: { width: cw, height: ch, data }, mask, offX: x0, offY: y0 };
  }

  function squareMask(size) {
    const pad = 4;
    const n = size + pad * 2;
    const mask = new Uint8Array(n * n);
    for (let y = pad; y < pad + size; y++) for (let x = pad; x < pad + size; x++) mask[y * n + x] = 1;
    return { img: null, mask, w: n, h: n, offX: 0, offY: 0 };
  }

  /**
   * @param {object} opt
   *   bg         ImageData-like background (natural size)
   *   piece      ImageData-like piece with alpha (optional)
   *   pieceScale factor mapping piece pixels -> bg pixels (default 1)
   *   yHint      piece image top in bg pixels (optional; narrows the search)
   *   yRange     +/- rows searched around yHint (default 10)
   *   xMin       ignore gap positions whose piece-image left < xMin
   * @returns {{x:number, y:number, centerX:number, confidence:number, candidates:Array}}
   *   x / y      where the piece IMAGE's top-left must go (bg pixels)
   *   centerX    x + pieceImageWidth/2 (bg pixels)
   */
  function solve(opt) {
    const bg = opt.bg;
    const W = bg.width, H = bg.height;
    const gray = toGray(bg);
    const edges = maxFilter3(sobel(gray, W, H), W, H);

    // ----- template -----
    let tpl; // { mask, w, h, offX, offY, gray? }
    let pieceImgW;
    if (opt.piece) {
      const scale = opt.pieceScale || 1;
      const p = resize(opt.piece, opt.piece.width * scale, opt.piece.height * scale);
      pieceImgW = p.width;
      const m = alphaMask(p);
      if (m) {
        const c = cropToMask(p, m, 4);
        if (c) tpl = { mask: c.mask, w: c.img.width, h: c.img.height, offX: c.offX, offY: c.offY, gray: toGray(c.img) };
      }
      if (!tpl) {
        // Opaque piece: use its full rectangle.
        const mask = new Uint8Array(p.width * p.height).fill(1);
        const er = erode(mask, p.width, p.height, 0);
        tpl = { mask: er, w: p.width, h: p.height, offX: 0, offY: 0, gray: toGray(p) };
      }
    } else {
      const s = Math.round(Math.min(W, H) * 0.2);
      const q = squareMask(s);
      tpl = { mask: q.mask, w: q.w, h: q.h, offX: 0, offY: 0, gray: null };
      pieceImgW = q.w;
    }

    const { w: tw, h: th, mask } = tpl;
    const inner1 = erode(mask, tw, th, 1);
    const outline = diffPoints(mask, inner1, tw, th); // 1px boundary
    const innerBand = diffPoints(erode(mask, tw, th, 2), erode(mask, tw, th, 5), tw, th);
    const outerBand = diffPoints(dilate(mask, tw, th, 4), dilate(mask, tw, th, 1), tw, th);
    const core = diffPoints(erode(mask, tw, th, 3), new Uint8Array(tw * th), tw, th);

    // ----- search ranges (in template coordinates) -----
    let yLo = 0, yHi = H - th;
    if (opt.yHint != null && Number.isFinite(opt.yHint)) {
      const yc = Math.round(opt.yHint + tpl.offY);
      const r = opt.yRange ?? 10;
      yLo = Math.max(0, yc - r);
      yHi = Math.min(H - th, yc + r);
    }
    const xLo = Math.max(0, Math.round((opt.xMin || 0) + tpl.offX));
    const xHi = W - tw;
    if (xHi < xLo || yHi < yLo) return null;

    const meanAt = (arr, pts, ox, oy, step = 1) => {
      const { xs, ys } = pts;
      let s = 0, n = 0;
      for (let k = 0; k < xs.length; k += step, n++) s += arr[(oy + ys[k]) * W + ox + xs[k]];
      return n ? s / n : 0;
    };

    // Normalized cross-correlation of piece texture vs background (core of mask).
    // Invariant to the gap's darkening (affine brightness change).
    const ncc = (ox, oy, step = 1) => {
      if (!tpl.gray) return 0;
      const { xs, ys } = core;
      let sp = 0, sb = 0, spp = 0, sbb = 0, spb = 0, n = 0;
      for (let k = 0; k < xs.length; k += step, n++) {
        const a = tpl.gray[ys[k] * tw + xs[k]];
        const b = gray[(oy + ys[k]) * W + ox + xs[k]];
        sp += a; sb += b; spp += a * a; sbb += b * b; spb += a * b;
      }
      if (n < 20) return 0;
      const cov = spb - (sp * sb) / n;
      const vp = spp - (sp * sp) / n;
      const vb = sbb - (sb * sb) / n;
      return vp > 1e-9 && vb > 1e-9 ? cov / Math.sqrt(vp * vb) : 0;
    };

    const hasTex = !!tpl.gray && core.xs.length >= 20;
    const pieceFlat = hasTex && (() => {
      // A flat (textureless) piece makes NCC meaningless.
      let s = 0, ss = 0;
      for (let k = 0; k < core.xs.length; k++) {
        const v = tpl.gray[core.ys[k] * tw + core.xs[k]];
        s += v; ss += v * v;
      }
      const m = s / core.xs.length;
      return ss / core.xs.length - m * m < 1e-4;
    })();
    const useTex = hasTex && !pieceFlat;

    // Score parts at a position: { e: outline edge, d: darkness, c: ncc }
    const parts = (x, y, fine) => ({
      e: meanAt(edges, outline, x, y, fine ? 1 : 2),
      d: meanAt(gray, outerBand, x, y, fine ? 1 : 3) - meanAt(gray, innerBand, x, y, fine ? 1 : 3),
      c: useTex ? ncc(x, y, fine ? 1 : Math.max(1, Math.floor(core.xs.length / 400))) : 0,
    });

    // ----- stage 1: coarse grid over the whole search area -----
    const STEP = 2;
    const grid = [];
    let eMax = 1e-6;
    for (let y = yLo; y <= yHi; y += STEP) {
      for (let x = xLo; x <= xHi; x += STEP) {
        const p = parts(x, y, false);
        if (p.e > eMax) eMax = p.e;
        grid.push({ x, y, ...p });
      }
    }
    // With a textured piece, texture match is the most reliable cue; edges and
    // darkness only break ties. Without texture they carry the whole score.
    const combine = useTex
      ? (p) => 2.0 * p.c + 0.4 * (p.e / eMax) + 0.6 * Math.max(0, p.d)
      : (p) => 1.0 * (p.e / eMax) + 1.5 * Math.max(0, p.d);

    // Best per x column, then non-maximum suppression along x.
    const nX = Math.floor((xHi - xLo) / STEP) + 1;
    const col = new Array(nX).fill(null);
    for (const g of grid) {
      g.s = combine(g);
      const k = Math.round((g.x - xLo) / STEP);
      if (!col[k] || g.s > col[k].s) col[k] = g;
    }
    const sup = Math.max(2, Math.round(tw / 3 / STEP));
    const peaks = [];
    for (let k = 0; k < nX; k++) {
      if (!col[k]) continue;
      let isMax = true;
      for (let j = Math.max(0, k - sup); j <= Math.min(nX - 1, k + sup) && isMax; j++) {
        if (col[j] && (col[j].s > col[k].s || (col[j].s === col[k].s && j < k))) isMax = false;
      }
      if (isMax) peaks.push(col[k]);
    }
    peaks.sort((a, b) => b.s - a.s);

    // ----- stage 2: full-resolution refinement around the best peaks -----
    const cands = peaks.slice(0, 8).map((pk) => {
      let best = null;
      for (let y = Math.max(yLo, pk.y - STEP); y <= Math.min(yHi, pk.y + STEP); y++) {
        for (let x = Math.max(xLo, pk.x - STEP); x <= Math.min(xHi, pk.x + STEP); x++) {
          const p = parts(x, y, true);
          const s = combine(p);
          if (!best || s > best.s) best = { x, y, s, ncc: p.c, edge: p.e / eMax, dark: p.d };
        }
      }
      return best;
    });
    cands.sort((a, b) => b.s - a.s);
    if (!cands.length) return null;

    const best = cands[0];
    const second = cands[1];
    const confidence = second ? Math.max(0, Math.min(1, (best.s - second.s) / Math.max(1e-6, best.s))) : 1;

    const imgX = best.x - tpl.offX; // piece image left
    const imgY = best.y - tpl.offY;
    return {
      x: imgX,
      y: imgY,
      centerX: imgX + pieceImgW / 2,
      confidence,
      usedTexture: useTex,
      candidates: cands.slice(0, 5).map((c) => ({ ...c, x: c.x - tpl.offX, y: c.y - tpl.offY })),
    };
  }

  const api = { solve, _internal: { toGray, sobel, resize, alphaMask } };
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
  else root.ACSSlider = api;
})(typeof globalThis !== 'undefined' ? globalThis : this);
