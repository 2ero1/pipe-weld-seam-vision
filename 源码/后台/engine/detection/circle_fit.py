"""外圆拟合：以「内侧亮、外侧暗」的极性为判据的最外亮→暗径向阶跃。

现场成像固定（背光、管端面亮、四周暗，上方常有白色光源板），外圆就是
亮盘最外那条亮→暗边界。旧实现假设「暗管壁→亮背景」找正梯度，方向相反，
实测只靠 Hough 偶然命中：同一根管两帧分别给出 R=315.6 与 R=435.2（差 120px），
而正确值约 393~395。

本实现三步：
1. 粗搜索：在 1/4 图上对圆心×半径做极性网格搜索。极性判据在小半径上恒为 1
   （整圈都在亮盘内部），因此取「极性达标的候选中半径最大者」，这才对应最外侧边界。
2. 精定位：在粗圆附近逐射线取最外侧亮→暗阶跃，抛物线插值到亚像素。
3. 稳健拟合：加权最小二乘 + 残差迭代剔除。

判决量 polarity（整圈满足内侧亮、外侧暗的角度占比）是外圆的物理定义，
实测 56 帧全部落在 0.89~1.00，而错误圆（光源板边缘、内部纹理）只有 0.04~0.34。
"""
from __future__ import annotations

import math

import cv2
import numpy as np

# 极性判据：内侧取 [r-20, r-8] 带均值，外侧取 [r+8, r+20]
POLARITY_GAP = (8, 20)
POLARITY_MIN_RATIO = 0.50     # 外侧 ≤ 内侧的 50%
POLARITY_MIN_DROP = 15.0      # 且至少暗 15 个灰度
POLARITY_TARGET = 0.88        # 粗搜索的达标线

# 1.1.23：固定 ±8~20 px 的取样带只适用于锐利边缘。现场这组图外缘是一条
# 50~60 px 的缓坡（介于清晰与虚焦之间），±8~20 px 正好落在坡上，真实圆也会被
# 判成「外侧不够暗」，实测极性从 1.00 掉到 0.37~0.75。改用按半径比例的取样带
# （内 -6%~-3%、外 +5%~+9%，390 px 半径即 -23~-12 / +20~+35 px），
# 84 帧历史样本极性最低 0.89（门限 0.80 照过），5 个现场帧回到 0.81~1.00。
WIDE_IN = (0.03, 0.06)       # 内侧取样：r-6%R ~ r-3%R
WIDE_OUT = (0.05, 0.09)      # 外侧取样：r+5%R ~ r+9%R
WIDE_SAT = 240.0             # 背景被背光打爆时不算「不够暗」
WIDE_FACE_MAX = 200.0        # 但只有管端面本身没爆（≤200）才算数


def polarity_support(img, cx, cy, radii, n_ang=180):
    """整圈「内侧亮、外侧暗」的角度占比。

    内侧 / 外侧各 3 条采样带合并为**一次** remap 提交。采样点坐标、插值方式、
    累加顺序与逐带调用完全一致，仅省掉 OpenCV 的调用开销（原实现每次
    polarity_support 要 6 次 remap，粗搜索全程 1212 次）。
    """
    lo, hi = POLARITY_GAP
    cx = np.asarray(cx, dtype=np.float32).ravel()
    cy = np.asarray(cy, dtype=np.float32).ravel()
    radii = np.asarray(radii, dtype=np.float32).ravel()
    n = max(len(cx), len(cy), len(radii))
    cx = np.full(n, cx[0], np.float32) if len(cx) == 1 else cx
    cy = np.full(n, cy[0], np.float32) if len(cy) == 1 else cy
    radii = np.full(n, radii[0], np.float32) if len(radii) == 1 else radii
    ang = np.linspace(0, 2 * math.pi, n_ang, endpoint=False, dtype=np.float32)
    ca, sa = np.cos(ang), np.sin(ang)
    # 偏移顺序：内侧 -hi→-lo 三条，外侧 lo→hi 三条
    ks = np.array([-hi, -(lo + hi) * 0.5, -lo, lo, (lo + hi) * 0.5, hi], np.float32)
    rr = radii[:, None, None] + ks[None, :, None]
    # remap 的 map 保留二维形状 (n, 6*n_ang)：拉成一维会让行数超过 SHRT_MAX
    xs = (cx[:, None, None] + rr * ca[None, None, :]).astype(np.float32).reshape(n, -1)
    ys = (cy[:, None, None] + rr * sa[None, None, :]).astype(np.float32).reshape(n, -1)
    v = cv2.remap(img, xs, ys, cv2.INTER_LINEAR,
                  borderMode=cv2.BORDER_REPLICATE).reshape(n, 6, n_ang).astype(np.float32)
    inside = (v[:, 0] + v[:, 1] + v[:, 2]) / 3.0
    outside = (v[:, 3] + v[:, 4] + v[:, 5]) / 3.0
    good = (outside <= POLARITY_MIN_RATIO * np.maximum(inside, 1.0)) & \
           ((inside - outside) >= POLARITY_MIN_DROP)
    return good.mean(axis=1)


def polarity_wide(img, cx, cy, r, n_ang=720):
    """按半径比例的「内亮外暗」占比，用于**质量判定**，不参与拟合。

    与 polarity_support 的区别只在取样带：这里内外都按 R 的比例取，宽度数量级
    与边缘过渡带一致，所以缓坡边缘不会被误判成「外圈不暗」。粗搜索仍用
    polarity_support（固定 8~20 px），保证历史样本的拟合结果逐像素不变。
    """
    cx, cy, r = float(cx), float(cy), float(r)
    ang = np.linspace(0, 2 * math.pi, n_ang, endpoint=False, dtype=np.float32)
    ca, sa = np.cos(ang), np.sin(ang)

    def band(f0, f1):
        off = np.linspace(f0, f1, 4, dtype=np.float32) * r
        xs = (cx + (r + off)[None, :] * ca[:, None]).astype(np.float32)
        ys = (cy + (r + off)[None, :] * sa[:, None]).astype(np.float32)
        v = cv2.remap(img, xs, ys, cv2.INTER_LINEAR,
                      borderMode=cv2.BORDER_REPLICATE).astype(np.float32)
        return np.median(v, axis=1)

    inside = band(-WIDE_IN[1], -WIDE_IN[0])
    outside = band(WIDE_OUT[0], WIDE_OUT[1])
    good = ((outside <= POLARITY_MIN_RATIO * np.maximum(inside, 1.0))
            & ((inside - outside) >= POLARITY_MIN_DROP))
    # 背景被背光打爆：外侧一片 255，但管端面本身没过曝，仍算有效边界
    good |= (outside >= WIDE_SAT) & (inside <= WIDE_FACE_MAX)
    return float(good.mean())


def _coarse_search(gray):
    """极性网格搜索外圆：候选集合与旧实现逐点相同，只把 remap 调用批量合并。

    旧实现对 208 个半径逐个调用 polarity_support（每次 6 次 remap），共 1212 次
    小规模 remap。这里保持半径 2 px 网格、中心 3 px 网格、72 个角向采样完全不变
    （改动任何一项都会让最终拟合落到不同像素上，实测会让 35~44 帧角度漂移），
    只按半径分块批量提交，调用次数降到 26 次。
    """
    h, w = gray.shape
    s = 4
    small = cv2.resize(gray, (w // s, h // s), interpolation=cv2.INTER_AREA)
    sm = cv2.GaussianBlur(small, (0, 0), 1.0)
    hh, ww = sm.shape
    cx0, cy0 = ww / 2.0, hh / 2.0
    radii = np.arange(25.0, min(hh, ww) * 0.47, 2.0, dtype=np.float32)

    offs = np.arange(-18, 19, 3, dtype=np.float32)
    gx, gy = np.meshgrid(cx0 + offs, cy0 + offs, indexing="ij")
    gx, gy = gx.ravel(), gy.ravel()
    ncen = len(gx)

    best_valid = None      # (r, cx, cy, pol)
    best_any = None        # (pol, cx, cy, r)
    CHUNK = 32
    for i0 in range(0, len(radii), CHUNK):
        blk = radii[i0:i0 + CHUNK]
        nb = len(blk)
        grid = polarity_support(sm, np.tile(gx, nb), np.tile(gy, nb),
                                np.repeat(blk, ncen), n_ang=72).reshape(nb, ncen)
        for b in range(nb):
            r, row = float(blk[b]), grid[b]
            ok = row >= POLARITY_TARGET
            if ok.any():
                k = np.flatnonzero(ok)
                j = int(k[np.argmax(row[k])])
                # 半径递增遍历，直接覆盖即等价于旧实现的「保留最外侧达标半径」
                best_valid = (r, float(gx[j]), float(gy[j]), float(row[j]))
            j2 = int(np.argmax(row))
            if best_any is None or row[j2] > best_any[0]:
                best_any = (float(row[j2]), float(gx[j2]), float(gy[j2]), r)

    if best_valid is not None:
        r, bcx, bcy, bpol = best_valid
    else:
        bpol, bcx, bcy, r = best_any

    offs = np.arange(-4, 5, 1, dtype=np.float32)
    fx, fy = np.meshgrid(bcx + offs, bcy + offs, indexing="ij")
    fx, fy = fx.ravel(), fy.ravel()
    for rr_ in (r * 0.94, r * 0.97, r, r * 1.03, r * 1.05):
        sc = polarity_support(sm, fx, fy, np.full(len(fx), rr_, np.float32), n_ang=144)
        ok = sc >= POLARITY_TARGET
        if not ok.any():
            continue
        if rr_ > r:
            r = float(rr_)
        k = np.flatnonzero(ok)
        j = int(k[np.argmax(sc[k])])
        bcx, bcy, bpol = float(fx[j]), float(fy[j]), float(sc[j])
    return bcx * s, bcy * s, r * s, bpol


def _step_points(img, cx, cy, r_lo, r_hi, n_angles):
    """逐射线取最外侧「亮→暗且外侧持续暗」的阶跃，返回亚像素点。"""
    radii = np.arange(r_lo, r_hi + 1.0, 1.0, dtype=np.float32)
    ang = np.linspace(0, 2 * math.pi, n_angles, endpoint=False).astype(np.float32)
    ca, sa = np.cos(ang), np.sin(ang)
    xs = (cx + radii[None, :] * ca[:, None]).astype(np.float32)
    ys = (cy + radii[None, :] * sa[:, None]).astype(np.float32)
    prof = cv2.remap(img, xs, ys, cv2.INTER_LINEAR,
                     borderMode=cv2.BORDER_REPLICATE).astype(np.float32)
    n, m = prof.shape
    der = np.empty_like(prof)
    der[:, 1:-1] = (prof[:, 2:] - prof[:, :-2]) * 0.5
    der[:, 0] = der[:, 1]
    der[:, -1] = der[:, -2]
    neg = -der
    is_peak = np.zeros_like(neg, dtype=bool)
    is_peak[:, 1:-1] = (neg[:, 1:-1] >= neg[:, :-2]) & (neg[:, 1:-1] >= neg[:, 2:])
    is_peak[:, :3] = False
    is_peak[:, -3:] = False
    peak = np.where(is_peak, neg, -1e9)
    thr = np.maximum(2.5, 0.25 * peak.max(axis=1))
    cum = np.zeros((n, m + 1), dtype=np.float64)
    cum[:, 1:] = np.cumsum(prof, axis=1)
    bright_ref = float(np.percentile(prof, 90))

    # 判据原来写在 1440 行的 Python 循环里（每次调用 ~70 ms）。区间均值只依赖
    # 采样列号和前缀和，与行无关，因此全部提升为矩阵运算，逐行结果完全相同。
    ct = np.arange(m)
    ci0 = np.clip(ct - 34, 0, m)
    ci1 = np.minimum(np.maximum(ct - 8, ci0 + 1), m)
    cj0 = np.clip(ct + 8, 0, m)
    cj1 = np.minimum(np.maximum(ct + 34, cj0 + 1), m)
    inside_all = (cum[:, ci1] - cum[:, ci0]) / np.maximum(ci1 - ci0, 1)
    span_out = cj1 - cj0
    # 射线末端可能没有「外侧」采样（j1 == j0），此时判据不成立而非除零
    outside_all = np.where(span_out[None, :] > 0,
                           (cum[:, cj1] - cum[:, cj0]) / np.maximum(span_out, 1)[None, :],
                           np.inf)
    ok_all = (outside_all <= POLARITY_MIN_RATIO * np.maximum(inside_all, 1.0)) & \
             (outside_all <= 0.5 * max(bright_ref, 1.0))
    # 「最外侧满足判据的峰」= 该行满足条件列号的最大值
    valid = ok_all & (peak >= thr[:, None])
    idx = np.where(valid, ct[None, :], -1).max(axis=1)

    r_pt = np.full(n, np.nan)
    strength = np.zeros(n)
    hit = np.flatnonzero(idx >= 0)
    if hit.size:
        c = idx[hit]
        a0, a1, a2 = peak[hit, c - 1], peak[hit, c], peak[hit, c + 1]
        den = a0 - 2 * a1 + a2
        safe = np.abs(den) > 1e-6
        d = np.where(safe, 0.5 * (a0 - a2) / np.where(safe, den, 1.0), 0.0)
        r_pt[hit] = radii[c] + np.clip(d, -0.5, 0.5)
        strength[hit] = a1
    pts = np.column_stack([cx + r_pt * ca, cy + r_pt * sa])
    return pts, r_pt, strength, ang


def _lsq(pts, w):
    sw = np.sqrt(np.maximum(w, 1e-9))
    A = np.column_stack((2 * pts[:, 0], 2 * pts[:, 1], np.ones(len(pts))))
    b = pts[:, 0] ** 2 + pts[:, 1] ** 2
    sol, *_ = np.linalg.lstsq(A * sw[:, None], b * sw, rcond=None)
    cx, cy, c = sol
    return float(cx), float(cy), float(math.sqrt(max(0.0, c + cx * cx + cy * cy)))


def bore_center(gray, max_offset_ratio=0.22):
    """内孔圆心：管端面中心那块最亮的圆形区域（背光从孔里透出来）。

    为什么用它定心：
        内孔与外圆是同一道工序车出来的，**同轴**。即使管端因视角或变形呈椭圆，
        椭圆的质心仍与圆心重合，所以这个点比「逐射线找外缘再拟合」稳得多——
        外缘一旦被内壁的黑斑、反光、倒角打断，拟合就会被拽走。

    实测：142651 那一帧外缘拟合偏了 38 px（极性 0.55），换成内孔质心后
    （2725,1830）极性立刻回到 1.00。

    返回 (x, y, r) 或 None；找不到可信的亮孔就不启用这条路径。
    """
    h, w = gray.shape
    s = 4
    small = cv2.resize(gray, (w // s, h // s), interpolation=cv2.INTER_AREA)
    thr = max(200.0, float(np.percentile(small, 99.5)) - 6.0)
    mask = (small >= thr).astype(np.uint8)
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
    n, _lab, stats, cent = cv2.connectedComponentsWithStats(mask, 8)
    cand = []
    for i in range(1, n):
        x, y, bw, bh, area = stats[i]
        if area < 300:
            continue
        r = math.sqrt(area / math.pi) * s
        if not (45.0 <= r <= 0.35 * min(h, w)):
            continue
        if not (0.60 <= bw / max(bh, 1) <= 1.70):     # 亮孔应是近似圆形
            continue
        d = math.hypot(cent[i][0] * s - w / 2.0, cent[i][1] * s - h / 2.0)
        cand.append((d, cent[i][0] * s, cent[i][1] * s, r))
    if not cand:
        return None
    cand.sort()
    d, bx, by, br = cand[0]
    if d > max_offset_ratio * min(h, w):
        return None
    return float(bx), float(by), float(br)


def ellipse_fixed_center(pts, cx, cy):
    """圆心已知时拟合椭圆：A·dx² + B·dx·dy + C·dy² = 1。

    为什么不是 cv2.fitEllipse：那个是自由拟合，椭圆中心还会动；这里圆心由
    内孔给出（物理上就是同轴），只解 3 个系数，点少、被遮挡时也不会跑。
    返回 dict(a=长半轴, b=短半轴, ratio=短/长, r_eff=等效半径, resid=中位残差px)。
    """
    if len(pts) < 40:
        return None
    dx = pts[:, 0] - cx
    dy = pts[:, 1] - cy
    A = np.column_stack([dx * dx, dx * dy, dy * dy])
    sol, *_ = np.linalg.lstsq(A, np.ones(len(pts)), rcond=None)
    a2, b2, c2 = (float(v) for v in sol)
    mat = np.array([[a2, 0.5 * b2], [0.5 * b2, c2]])
    ev = np.linalg.eigvalsh(mat)
    if np.any(ev <= 1e-9):
        return None
    semi = 1.0 / np.sqrt(ev)
    r_eff = float(semi.mean())
    # 归一化半径 u = sqrt(A·dx²+B·dx·dy+C·dy²)，|u-1|·r_eff 即近似几何残差
    q = a2 * dx * dx + b2 * dx * dy + c2 * dy * dy
    res = np.abs(np.sqrt(np.maximum(q, 0.0)) - 1.0) * r_eff
    return dict(a=float(semi.max()), b=float(semi.min()),
                ratio=float(semi.min() / semi.max()), r_eff=r_eff,
                resid=float(np.median(res)))


def _radius_by_polarity(gray, cx, cy, r_hint):
    """圆心已知时，用极性扫描定半径：取「内亮外暗」达标的最外层半径。

    为什么需要它：内壁被黑斑遮挡时，黑斑的内边缘本身也是一条亮→暗阶跃，
    逐射线取「最外侧阶跃」会把它当成外圆（实测把 R=393 拉成 177）。极性扫描
    只看整圈的明暗关系，不受单条假边影响；取最外侧达标值又保证不会停在管面内部。
    """
    best_any = (0.0, r_hint)
    hits = []
    for r in np.arange(max(60.0, r_hint * 0.72), r_hint * 1.26, 3.0):
        pw = polarity_wide(gray, cx, cy, float(r), n_ang=360)
        if pw > best_any[0]:
            best_any = (pw, float(r))
        if pw >= 0.90:
            hits.append(float(r))
    if hits:
        return max(hits), 1.0
    return best_any[1], best_any[0]


def polarity_on_points(gray, cx, cy, ang, r_pt, mask=None):
    """只在「真的找到外缘阶跃」的那些角度上判「内亮外暗」。

    为什么需要它：内壁被黑斑挡住的那一段，内外都是黑的，整圈极性会被拉低到
    0.5 以下，等于让遮挡区否决整根管。但那一段的边缘本来就没参与拟合，
    用剩下 200~300° 的干净弧段判质量才是对的。
    半径逐角度取实际阶跃位置，所以椭圆也能用。
    """
    m = np.isfinite(r_pt)
    if mask is not None:
        m = m & mask
    if int(m.sum()) < 60:
        return 0.0
    a = np.asarray(ang)[m].astype(np.float32)
    r = np.asarray(r_pt)[m].astype(np.float32)
    ca, sa = np.cos(a), np.sin(a)

    def band(f0, f1):
        off = np.linspace(f0, f1, 4, dtype=np.float32)
        rr = r[:, None] * (1.0 + off)[None, :]
        xs = (cx + rr * ca[:, None]).astype(np.float32)
        ys = (cy + rr * sa[:, None]).astype(np.float32)
        v = cv2.remap(gray, xs, ys, cv2.INTER_LINEAR,
                      borderMode=cv2.BORDER_REPLICATE).astype(np.float32)
        return np.median(v, axis=1)

    inside = band(-WIDE_IN[1], -WIDE_IN[0])
    outside = band(WIDE_OUT[0], WIDE_OUT[1])
    good = ((outside <= POLARITY_MIN_RATIO * np.maximum(inside, 1.0))
            & ((inside - outside) >= POLARITY_MIN_DROP))
    good |= (outside >= WIDE_SAT) & (inside <= WIDE_FACE_MAX)
    return float(good.mean())


def _foreground_circle(gray, cx, cy, r):
    """把圆上的点沿半径向外延伸到亮度掉到「背景」的位置，估算真实半径。

    用于兜底：黑斑遮挡时极性扫描可能在管面内部就"达标"（黑斑外沿也是暗的），
    这条按「管面亮 → 背景暗」的绝对亮度判据不受黑斑影响，用来校验半径量级。
    """
    if r <= 1:
        return r
    ang = np.linspace(0, 2 * math.pi, 180, endpoint=False, dtype=np.float32)
    radii = np.arange(0.6 * r, 1.45 * r, 2.0, dtype=np.float32)
    xs = (cx + radii[None, :] * np.cos(ang)[:, None]).astype(np.float32)
    ys = (cy + radii[None, :] * np.sin(ang)[:, None]).astype(np.float32)
    prof = cv2.remap(gray, xs, ys, cv2.INTER_LINEAR,
                     borderMode=cv2.BORDER_REPLICATE).astype(np.float32)
    face = float(np.percentile(prof, 75))
    if face < 40:
        return r
    keep = prof >= 0.45 * face
    idx = np.where(keep, np.arange(prof.shape[1])[None, :], 0).max(axis=1)
    hit = keep.any(axis=1)
    if hit.sum() < 90:
        return r
    return float(np.median(radii[idx[hit]]))


def _fit_bore_path(gray, smooth, cx0, cy0, bore, r_hint, n_angles):
    """以内孔圆心定心、拟合椭圆外缘；返回与主路径同构的结果字典或 None。"""
    bx, by, _br = bore
    r0, _pol0 = _radius_by_polarity(gray, bx, by, r_hint)
    best = None
    for tol in (0.10, 0.06):
        pts, r_pt, strength, ang = _step_points(
            smooth, bx, by, max(24.0, r0 * (1 - tol)), r0 * (1 + tol), n_angles)
        ok = np.isfinite(r_pt)
        # 半径先验已经由极性扫描给出：偏离它 >6% 的阶跃一律当假边剔掉
        ok &= np.abs(r_pt - r0) <= max(6.0, 0.06 * r0)
        if ok.sum() < n_angles * 0.10:
            continue
        keep = ok.copy()
        ell = None
        for _ in range(5):
            ell = ellipse_fixed_center(pts[keep], bx, by)
            if ell is None:
                break
            r_eff = ell["r_eff"]
            res = np.abs(np.hypot(pts[:, 0] - bx, pts[:, 1] - by) - r_eff)
            cut = max(2.5, 3.0 * 1.4826 * float(np.median(res[keep])))
            new = ok & (res <= cut)
            if new.sum() < max(60, 0.5 * keep.sum()):
                break
            keep = new
        if ell is None:
            continue
        coverage = float(len(np.unique((np.degrees(ang[keep]) % 360 // 5).astype(int))) * 5)
        pol_w = polarity_wide(gray, bx, by, ell["r_eff"], n_ang=720)
        score = (min(pol_w, 1.0), -ell["resid"])
        if best is None or score > best[0]:
            best = (score, dict(center=(bx, by), radius=ell["r_eff"],
                                coverage_deg=coverage, residual_px=ell["resid"],
                                polarity_wide=pol_w, ellipse=ell, keep=keep,
                                pts=pts, angles=ang, r_edge=r_pt, strength=strength))
    if best is None:
        return None
    out = best[1]
    out["polarity"] = float(polarity_support(
        gray, np.array([out["center"][0]], np.float32),
        np.array([out["center"][1]], np.float32),
        np.array([out["radius"]], np.float32), n_ang=720)[0])
    return out


def find_outer_circle(gray, n_angles=1440):
    """返回外圆拟合结果与全部中间量；失败抛 ValueError。"""
    import time as _time
    t0 = _time.perf_counter_ns()
    smooth = cv2.GaussianBlur(gray, (0, 0), 2.0)
    cx, cy, r, coarse_pol = _coarse_search(gray)
    t1 = _time.perf_counter_ns()

    pts = ang = r_pt = strength = keep = None
    t_edge = t1
    too_few_rays = False
    for tol in (0.14, 0.07):
        pts, r_pt, strength, ang = _step_points(
            smooth, cx, cy, max(24.0, r * (1 - tol)), r * (1 + tol), n_angles)
        t_edge = _time.perf_counter_ns()
        ok = np.isfinite(r_pt)
        if ok.sum() < n_angles * 0.2:
            too_few_rays = True
            break
        wts = np.where(ok, np.maximum(strength, 1e-3), 0.0)
        keep = ok.copy()
        for _ in range(6):
            cx, cy, r = _lsq(pts[keep], wts[keep])
            res = np.abs(np.hypot(pts[:, 0] - cx, pts[:, 1] - cy) - r)
            cut = max(1.8, 3.0 * 1.4826 * float(np.median(res[keep])))
            new = ok & (res <= cut)
            if new.sum() < max(100, 0.4 * keep.sum()):
                break
            keep = new
    t2 = _time.perf_counter_ns()

    shape, axis_ratio, fallback = "circle", 1.0, False
    if too_few_rays:
        # 一条外缘阶跃都没找到：只能用内孔定心 + 椭圆外缘。内孔也找不到才认输。
        bore = bore_center(gray)
        alt = _fit_bore_path(gray, smooth, cx, cy, bore, r, n_angles) if bore else None
        if alt is None:
            raise ValueError("外圆亮→暗阶跃射线不足")
        cx, cy = alt["center"]
        r = alt["radius"]
        pol, pol_wide = alt["polarity"], alt["polarity_wide"]
        med, coverage = alt["residual_px"], alt["coverage_deg"]
        pts, ang, r_pt = alt["pts"], alt["angles"], alt["r_edge"]
        strength, keep = alt["strength"], alt["keep"]
        axis_ratio = alt["ellipse"]["ratio"]
        shape = "ellipse" if axis_ratio < 0.985 else "circle"
        p95 = float(np.percentile(
            np.abs(np.hypot(pts[keep, 0] - cx, pts[keep, 1] - cy) - r), 95))
        pol_edge = polarity_on_points(gray, cx, cy, ang, r_pt, keep)
        fallback = True
        t_edge, t3 = t1, t2
    else:
        pol = float(polarity_support(gray, np.array([cx], np.float32),
                                     np.array([cy], np.float32),
                                     np.array([r], np.float32), n_ang=720)[0])
        pol_wide = polarity_wide(gray, cx, cy, r, n_ang=720)
        res = np.abs(np.hypot(pts[:, 0] - cx, pts[:, 1] - cy) - r)
        med = float(np.median(res[keep])) if keep.any() else 999.0
        p95 = float(np.percentile(res[keep], 95)) if keep.any() else 999.0
        coverage = float(len(np.unique((np.degrees(ang[keep]) % 360 // 5).astype(int))) * 5)
        pol_edge = polarity_on_points(gray, cx, cy, ang, r_pt, keep)
        t3 = _time.perf_counter_ns()

        # ── 兜底：主路径质量不过验收门限时，改「内孔定心 + 椭圆外缘」 ──
        # 门限与 main.CircleFitConfig 完全一致：只有原本会被拒的帧才走这条路，
        # 已经合格的帧一个像素都不动（这是 84 帧历史样本零漂移的前提）。
        # 注意：这里刻意不用 pol_edge —— 它只看「已找到阶跃」的角度，
        # 圆心整体偏掉时那些阶跃局部依然成立，用它当触发条件会漏掉偏心帧。
        weak = (max(pol, pol_wide) < 0.80 or med > 0.033 * r
                or coverage < 120.0 or keep.sum() < n_angles * 0.30)
        if weak:
            bore = bore_center(gray)
            alt = _fit_bore_path(gray, smooth, cx, cy, bore, r, n_angles) if bore else None
            if alt is not None:
                # 主路径可能被黑斑内边缘拽到管内（实测 R=393→177），所以半径差
                # 只做粗筛；判优劣靠「极性更高 / 残差更小」，半径由极性扫描保证。
                same_edge = 0.5 * r <= alt["radius"] <= 2.0 * r
                enough_arc = alt["coverage_deg"] >= 0.55 * coverage
                better = (alt["polarity_wide"] > pol_wide + 0.08
                          or alt["residual_px"] < 0.4 * med)
                if same_edge and enough_arc and better:
                    cx, cy = alt["center"]
                    r = alt["radius"]
                    pol, pol_wide = alt["polarity"], alt["polarity_wide"]
                    med, coverage = alt["residual_px"], alt["coverage_deg"]
                    pts, ang, r_pt = alt["pts"], alt["angles"], alt["r_edge"]
                    strength, keep = alt["strength"], alt["keep"]
                    pol_edge = polarity_on_points(gray, cx, cy, ang, r_pt, keep)
                    axis_ratio = alt["ellipse"]["ratio"]
                    shape = "ellipse" if axis_ratio < 0.985 else "circle"
                    p95 = float(np.percentile(
                        np.abs(np.hypot(pts[keep, 0] - cx, pts[keep, 1] - cy) - r), 95))
                    fallback = True
    t4 = _time.perf_counter_ns()
    return dict(center=(cx, cy), radius=r, polarity=pol, polarity_wide=pol_wide,
                polarity_edge=float(pol_edge),
                coarse_polarity=coarse_pol, shape=shape, axis_ratio=float(axis_ratio),
                bore_fallback=fallback,
                support_deg=max(pol, pol_wide) * 360.0, coverage_deg=coverage,
                residual_px=med, p95_residual_px=p95,
                inlier_ratio=float(keep.sum() / n_angles),
                points=pts, angles=ang, r_edge=r_pt, strength=strength, arc_mask=keep,
                timings_ms=dict(initial=(t1 - t0) / 1e6, edge=(t_edge - t1) / 1e6,
                                fit=(t2 - t_edge) / 1e6, quality=(t3 - t2) / 1e6,
                                fallback=(t4 - t3) / 1e6))
