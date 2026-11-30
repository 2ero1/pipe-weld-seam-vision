"""焊缝定位与测角入口。坐标约定：图像正上方 0°、顺时针为增。

判据是与纹理无关的成对边缘检测（见 detection.seam_edge）：真焊缝是「横跨环带、
两侧反向阶跃、多数半径都成立的暗带」。1.1.9 起彻底移除 1.1.5 的纹理模板匹配，
不再加载任何模板或参考纹理。
"""
import dataclasses
from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np

import detection.seam_edge as edge


@dataclass(frozen=True)
class SeamConfig:
    mode: str = 'coarse'
    ring_inner: float = .50
    ring_outer: float = .97
    radial_samples: int = 96
    angular_samples: int = 1440
    # 新判据门限（分数单位是灰度，与纹理无关）
    min_edge_score: float = .12
    min_score_margin: float = .30      # 1.1.5 遗留：绝对余量，不再参与判决
    min_relative_margin: float = .025  # 与次优候选的相对差距（差/首选）；低于此值判歧义
    low_margin_hint: float = .10       # 低于此值只在结果里提示「余量偏低」，不拒判
    # 复核支路（1.1.34）：主判定门限不过时，换 4 组带参数重跑，看首选角度是否稳定复现。
    # 只「确认首选」不「重选」：换候选会把 162145 这类现在判对的帧翻掉（实测 288.94→8.32）。
    recheck_on: tuple = ('evidence', 'ambiguous')
    recheck_votes: int = 3             # 4 组扰动里至少 3 组首选仍是它
    recheck_min_depth: float = 12.0    # 几何证据下限（灰度），不随对焦衰减
    recheck_min_pair: float = .45
    recheck_min_continuity: float = .50
    recheck_max_angle_spread: float = 2.0   # 四组角度散差上限（度）
    recheck_max_width_spread: float = 2.0   # 四组角宽散差上限（度）
    min_radial_continuity: float = .35
    min_edge_pair: float = .35         # 逐行成对阶跃支持率
    max_width_iqr: float = 5.0         # 逐行带宽四分位差上限（列）
    min_width_deg: float = 4.5
    max_width_deg: float = 14.0
    measure_radius: float = .86
    # 以下为 1.1.5 及更早的配置字段，保留以兼容现场 config.json，不再参与计算
    refine_inner: float = .80
    min_match_score: float = .65
    min_match_margin: float = .15
    min_edge_gradient: float = 1.5
    min_edge_support: float = .65
    max_edge_residual_deg: float = .65


def unwrap_ring(gray, circle, config):
    cx, cy, radius = circle
    strip = edge.unwrap(gray, cx, cy, radius,
                        config.ring_inner, config.ring_outer,
                        config.radial_samples, config.angular_samples)
    return strip, np.linspace(config.ring_inner, config.ring_outer, config.radial_samples)


def angle_from_point(cx, cy, sx, sy):
    return float(np.degrees(np.arctan2(sx - cx, cy - sy)) % 360)


def circle_point(circle, fraction, angle):
    cx, cy, radius = circle
    a = np.deg2rad(angle)
    return np.array([cx + fraction * radius * np.sin(a), cy - fraction * radius * np.cos(a)])


def _candidate_view(cands):
    """把内部候选整理成界面对话框用的结构（字段名沿用 1.1.5）。

    说明列的措辞按「谁赢、为什么、差多少」写：
      首选 / 备选·排序分低 x% / 已排除：原因
    1.1.35 及以前写的是「首选 · 成对阶跃 3/4 段」，结果帧 307 出现
    「首选 3/4 段」输给「备选 4/4 段」的观感——成对阶跃是**门限指标**
    （4 个半径段里几段成立），不决定名次；决定名次的是排序分。
    """
    names = dict(score_too_low='综合分不足', edge_too_weak='边缘太弱',
                 radial_support_insufficient='径向支持不足',
                 dark_band_missing='暗带不成立', edge_pair_insufficient='仅单侧边缘',
                 width_unstable='角宽不稳定')
    top = (cands[0].get('rank_score', cands[0].get('score', 0.0)) or 0.0) if cands else 0.0
    view = []
    for i, c in enumerate(cands):
        base = float(c.get('base', 0.0))
        depth = float(c.get('dark_depth', 0.0))
        fwhm = float(c.get('fwhm_deg', 0.0))
        if not c['accepted']:
            # 被排除的也把三项带上：现场要能对比「首选 基1.86 深43 宽4.8」和
            # 「排除 基1.01 深37 宽6.5」，才知道是弱在边缘还是败在宽度。
            label = ('已排除：' + '、'.join(names.get(r, r) for r in c['reasons'])
                     + f' · 基{base:.2f} 深{depth:.0f} 宽{fwhm:.1f}')
        elif i == 0:
            # 现场要能一眼看出「它凭什么赢」：排序分由这三项乘出来（1.1.40）。
            # 基=两侧阶跃幅度，深=带内比槽外暗多少，宽=半高全宽。
            label = (f"首选 · 基{base:.2f} 深{depth:.0f} 宽{fwhm:.1f}")
        else:
            cur = c.get('rank_score', c.get('score', 0.0)) or 0.0
            gap = (top - cur) / top if top > 0 else 1.0
            label = f'备选 · 排序分低 {gap * 100:.1f}%'
        view.append(dict(rank=i + 1, angle_deg=round(c['angle_deg'], 3),
                         score=round(c['score'], 4),
                         # base 是排序分的第一项，必须一起发到界面与存证，
                         # 否则现场只能看到「排序分 0.897」却不知道为什么赢。
                         base=round(base, 3),
                         selection_score=round(c.get('rank_score', c['score']), 4),
                         label=label, accepted=c['accepted'],
                         width_passed=c['accepted'],
                         passed_bands=c['passed_bands'],
                         edge_width_deg=round(c['width_deg'], 3),
                         dark_width_deg=round(c['width_deg'], 3),
                         continuity=round(c['continuity'], 3),
                         edge_pair=round(c['pair'], 3),
                         width_iqr_cols=round(c['width_iqr'], 2),
                         dark_depth=round(c['dark_depth'], 2),
                         depth_factor=round(c.get('q_depth', 0.0), 3),
                         lift_factor=round(c.get('q_lift', 0.0), 3),
                         lift_ratio=round(c.get('lift_n', 0.0), 3),
                         rim=round(c.get('rim', 0.0), 3),
                         rim_factor=round(c.get('rim_factor', 1.0), 3),
                         rim_ok=bool(c.get('rim_ok', True)),
                         band_fwhm_deg=round(c.get('fwhm_deg', 0.0), 2),
                         rank_score_2dp=round(c.get('rank_score', 0.0), 2),
                         bands=f"{c['passed_bands']}/4",
                         jitter_deg=round(c.get('jitter', 0.0), 3),
                         texture=round(c.get('tex', 0.0), 5),
                         reasons=c['reasons']))
    return view


def _gate_failure(chosen, out, config):
    """按固定顺序检查硬门限，返回 (代码, 原文) 或 (None, None)。

    代码会写进异常案例，现场不必再靠猜：evidence=证据不足、continuity=径向不连续、
    pair=仅单侧边缘、width=角宽不稳、ambiguous=候选歧义。
    """
    if chosen['base'] < edge.MIN_BASE:
        # 拆开写：base 不过多半是成像问题（虚焦/欠曝/被挡），score 不过往往是只有单侧边。
        # 合成一句「证据不足」现场会一直去调算法参数。
        return 'evidence', (f"焊缝边缘太弱：{chosen['base']:.2f} < {edge.MIN_BASE:.2f}"
                            f"（两侧阶跃的绝对幅度，先查对焦、光源和遮挡）")
    if chosen['score'] < config.min_edge_score:
        return 'evidence', (f"焊缝综合分不足：{chosen['score']:.3f} < "
                            f"{config.min_edge_score:.2f}（边缘 {chosen['base']:.2f}、"
                            f"深度 {chosen['dark_depth']:.0f}、成对 {chosen['pair']:.2f}）")
    if chosen['continuity'] < config.min_radial_continuity:
        return 'continuity', (f"焊缝暗带径向不连续：{chosen['continuity']:.2f} < "
                              f"{config.min_radial_continuity:.2f}")
    # 宽焊道（实测带 ≥ 8°）单独用更低的下限：槽越宽，一侧壁越容易落到配对搜索窗外。
    # 154900 的真焊缝宽 10.5°、成对 0.31，就是被统一的 0.35 挡掉的。
    pair_need = (edge.MIN_PAIR_WIDE if chosen['width_deg'] >= edge.WIDE_DEG
                 else config.min_edge_pair)
    if chosen['pair'] < pair_need:
        return 'pair', (f"焊缝只有单侧边缘：成对阶跃支持率 {chosen['pair']:.2f} < "
                        f"{pair_need:.2f}（带宽 {chosen['width_deg']:.1f}°）")
    if chosen['width_iqr'] > config.max_width_iqr:
        return 'width', (f"焊缝角宽沿半径不稳定：四分位差 {chosen['width_iqr']:.1f} 列 > "
                         f"{config.max_width_iqr:.1f} 列")
    rel = out['relative_margin']
    if rel is not None and rel < config.min_relative_margin:
        second = out['distinct'][1]
        return 'ambiguous', (f"焊缝候选存在歧义：{chosen['angle_deg']:.2f}° 分数 "
                             f"{chosen['score']:.3f}，{second['angle_deg']:.2f}° 分数 "
                             f"{second['score']:.3f}，相对差 {rel:.3f} < "
                             f"{config.min_relative_margin:.3f}")
    return None, None


RECHECK_VARIANTS = (dict(ring_inner=.44), dict(ring_inner=.56),
                    dict(ring_outer=.94), dict(radial_samples=128))


def _recheck(gray, circle, config, chosen):
    """门限不过时的复核支路：换 4 组带参数重跑，看首选角度是否稳定复现。

    原理：焊缝是管壁上一整条几何凹槽，环带往外挪、往里挪、采样密度变一变，
    它的角度和宽度都该在原位；而阴影边界、弥散暗楔、反光斑会随参数漂走
    （a133 的假候选在照度变化下角宽在 4.5/5.5/7.5° 之间跳，真候选稳在 4.5°）。

    为什么只确认不重选：投票在 162145 上会把现在判对的 288.94° 翻成 8.32°，
    所以它没有资格替代主判定，只在主判定已经说不出话时给一个「可信/不可信」的旁证。

    返回 None 表示复核也不成立，仍按原门限拒判。
    """
    target = float(chosen['angle_deg'])
    votes = 0
    angles = []
    widths = []
    for patch in RECHECK_VARIANTS:
        cfg = dataclasses.replace(config, **patch)
        try:
            strip, _ = unwrap_ring(gray, circle, cfg)
            out = edge.detect(strip, cfg.min_width_deg, cfg.max_width_deg)
        except Exception:                                  # noqa: BLE001
            continue
        ordered = out.get('ordered') or []
        if not ordered:
            continue
        best = min(ordered, key=lambda c: abs((c['angle_deg'] - target + 180) % 360 - 180))
        if abs((best['angle_deg'] - target + 180) % 360 - 180) > 4.0:
            continue
        angles.append(float(best['angle_deg']))
        widths.append(float(best['width_deg']))
        if ordered.index(best) == 0 and best['accepted']:
            votes += 1
    n = len(angles)
    if n < 3 or votes < config.recheck_votes:
        return None
    # 几何证据必须有：score/base 是锐度量，缓焦时会塌，深度/成对/连续不会。
    if float(chosen['dark_depth']) < config.recheck_min_depth:
        return None
    if float(chosen['pair']) < config.recheck_min_pair:
        return None
    if float(chosen['continuity']) < config.recheck_min_continuity:
        return None
    spread = max(angles) - min(angles)
    if spread > config.recheck_max_angle_spread:
        return None
    width_spread = max(widths) - min(widths)
    if width_spread > config.recheck_max_width_spread:
        return None
    return dict(votes=votes, n=n, angle_spread=spread, width_spread=width_spread)


def detect_seam(gray, circle, config=None):
    config = config or SeamConfig()
    result = dict(seam_status='REVIEW', seam_error='', seam_angle_deg=None,
                  seam_vertical_acute_deg=None, seam_center_x_px=None,
                  seam_center_y_px=None, seam_mode=config.mode)
    debug = {}
    try:
        if config.mode not in ('coarse', 'fine'):
            raise ValueError('焊缝模式必须为 coarse 或 fine')
        strip, rs = unwrap_ring(gray, circle, config)
        inner = edge.adaptive_inner(strip, config.ring_inner)
        out = edge.detect(strip, config.min_width_deg, config.max_width_deg)
        chosen = out['chosen']
        margin = out['margin']
        if chosen is None:
            raise ValueError('没有有效焊缝候选')

        view = _candidate_view(out['ordered'][:4])
        debug.update(strip=strip, rs=rs, chosen=chosen, margin=margin,
                     relative_margin=out['relative_margin'],
                     width_candidates=view, display_candidates=view,
                     combined=out['combined'], edges=out['edges'], dark=out['dark'],
                     peaks=[(c['column'], round(c['score'], 4)) for c in out['ordered'][:4]],
                     scores=out['combined'], inner_ratio=inner,
                     score_gap_kind='EDGE_PAIR')

        result.update(seam_match_score=round(chosen['score'], 4),
                      seam_match_margin=None if margin is None else round(margin, 4),
                      seam_relative_margin=None if out['relative_margin'] is None
                      else round(out['relative_margin'], 4),
                      seam_edge_pair=round(chosen['pair'], 3),
                      seam_width_iqr_cols=round(chosen['width_iqr'], 2),
                      seam_candidate_deg=round(chosen['angle_deg'], 3),
                      seam_edge_width_deg=round(chosen['width_deg'], 3),
                      seam_dark_width_deg=round(chosen['width_deg'], 3),
                      seam_width_passed_bands=chosen['passed_bands'],
                      seam_dark_depth=round(chosen['dark_depth'], 2),
                      seam_depth_factor=round(chosen.get('q_depth', 0.0), 3),
                      seam_lift_factor=round(chosen.get('q_lift', 0.0), 3),
                      seam_rim_ratio=round(chosen.get('rim', 0.0), 3),
                      seam_rim_factor=round(chosen.get('rim_factor', 1.0), 3),
                      seam_band_fwhm_deg=round(chosen.get('fwhm_deg', 0.0), 2),
                      seam_radial_mono=round(chosen.get('mono', 0.0), 3),
                      seam_geom_cv=round(chosen.get('geom_cv', 1.0), 3),
                      seam_centroid_jitter=round(chosen.get('jitter', 0.0), 3),
                      seam_band_texture=round(chosen.get('tex', 0.0), 5),
                      seam_radial_continuity=round(chosen['continuity'], 3))

        rel = out['relative_margin']
        gate, gate_message = _gate_failure(chosen, out, config)
        if gate is not None:
            # 1.1.34 复核支路：门限不过时不再一律拒判，先问一句「这个角度稳不稳」。
            # 现场拒判的代价是 PLC 超时报警 + 人工，而这几次拒判的首选本身是对的。
            alt = _recheck(gray, circle, config, chosen) if gate in config.recheck_on else None
            if alt is None:
                raise ValueError(gate_message)
            result['seam_recheck'] = True
            result['seam_recheck_gate'] = gate
            result['seam_recheck_votes'] = f"{alt['votes']}/{alt['n']}"
            result['seam_recheck_spread_deg'] = round(alt['angle_spread'], 2)
            result['seam_low_confidence'] = True
            result['seam_note'] = (f"复核通过：主判定未过（{gate_message}），"
                                   f"{alt['votes']} 组带参数仍首选此角度，"
                                   f"角度散差 {alt['angle_spread']:.2f}°，宽度散差 "
                                   f"{alt['width_spread']:.2f}°——建议抽查，但可继续生产")
        # 余量偏低但仍可判：不拒判，只带一条提示给界面与结果记录。
        if (rel is not None and rel < config.low_margin_hint
                and not result.get('seam_recheck')):
            result['seam_low_margin'] = True
            result['seam_note'] = (f"余量偏低：次优 {out['distinct'][1]['angle_deg']:.2f}° "
                                   f"分数 {out['distinct'][1]['score']:.3f}，"
                                   f"相对差仅 {rel:.3f}，建议复核")

        angle = chosen['angle_deg']
        sx, sy = circle_point(circle, config.measure_radius, angle)
        angle = angle_from_point(*circle[:2], sx, sy)
        t = angle % 180
        result.update(seam_status='LOCATED', seam_angle_deg=round(angle, 3),
                      seam_angle_source='EDGE_PAIR',
                      seam_vertical_acute_deg=round(min(t, 180 - t), 3),
                      seam_center_x_px=round(float(sx), 3),
                      seam_center_y_px=round(float(sy), 3),
                      seam_width_deg=round(chosen['width_deg'], 3),
                      seam_width_px=round(np.deg2rad(chosen['width_deg']) *
                                          circle[2] * config.measure_radius, 3),
                      seam_edge_support=round(chosen['continuity'], 3),
                      seam_measure_radius_ratio=config.measure_radius)
    except ValueError as exc:
        result['seam_error'] = str(exc)
    return result, debug


def write_image(path, image):
    ok, encoded = cv2.imencode(path.suffix, image)
    if not ok:
        raise ValueError(f"无法保存图像：{path}")
    encoded.tofile(path)


def render_seam(gray, circle, result, debug, config):
    """只画检出方向的一条绿色直线。

    1.1.8 起结果图不再叠加外圆、十字、暗带梯形、端点圆点和角度文字，
    避免现场把辅助线误当成检出物。拒识方向不画线。
    """
    cx, cy, radius = circle
    margin = radius * 1.14
    x0, y0 = max(0, int(cx - margin)), max(0, int(cy - margin))
    x1, y1 = min(gray.shape[1], int(cx + margin)), min(gray.shape[0], int(cy + margin))
    image = cv2.cvtColor(gray[y0:y1, x0:x1], cv2.COLOR_GRAY2BGR)

    angle = None
    if isinstance(result, dict) and result.get('seam_status') in ('MATCHED', 'LOCATED'):
        angle = result.get('seam_angle_deg')
    if angle is not None:
        a = np.deg2rad(float(angle))
        start = (round(cx - x0), round(cy - y0))
        tip = (round(cx + radius * np.sin(a) - x0), round(cy - radius * np.cos(a) - y0))
        cv2.line(image, start, tip, (0, 255, 0), 3, cv2.LINE_AA)
    return cv2.resize(image, (720, 720))


def save_seam_debug(gray, circle, result, debug, output_dir, name, config=None):
    config = config or SeamConfig()
    output_dir.mkdir(parents=True, exist_ok=True)
    if 'strip' in debug:
        write_image(output_dir / '04_polar_raw.png', debug['strip'])
        norm = debug['strip'] - cv2.GaussianBlur(
            np.pad(debug['strip'], ((0, 0), (60, 60)), mode='wrap'), (0, 0), 18.0
        )[:, 60:-60]
        write_image(output_dir / '05_polar_normalized.png',
                    np.clip(128 + norm * 2, 0, 255).astype(np.uint8))
        chart = cv2.cvtColor(np.clip(128 + norm * 1.5, 0, 255).astype(np.uint8),
                             cv2.COLOR_GRAY2BGR)
        for i, (col, _) in enumerate(debug.get('peaks', [])):
            color = (0, 255, 0) if i == 0 else (0, 180, 255)
            cv2.line(chart, (col, 0), (col, chart.shape[0] - 1), color, 1)
        board = np.zeros((300, chart.shape[1], 3), np.uint8)
        board[:chart.shape[0]] = chart
        curve = debug.get('scores')
        if curve is not None:
            ys = 285 - np.clip(curve / max(1e-6, float(np.max(curve))) * 110, 0, 110)
            cv2.polylines(board, [np.column_stack([np.arange(len(ys)), ys]).astype(np.int32)],
                          False, (0, 200, 255), 1)
        cv2.putText(board, '0 UP     90 RIGHT     180 DOWN     270 LEFT     360',
                    (15, 155), 0, .6, (255, 255, 255), 1)
        write_image(output_dir / '06_candidates_scores.png', board)
    if 'edges' in debug:
        eg, ng = debug['edges']
        strip = debug['strip']
        patch = cv2.cvtColor(np.clip(strip, 0, 255).astype(np.uint8), cv2.COLOR_GRAY2BGR)
        chosen = debug.get('chosen')
        if chosen is not None:
            half = int(round(chosen['width_deg'] / edge.DEG_PER_COL / 2))
            col = chosen['column']
            for k, color in ((-half, (255, 200, 0)), (half, (0, 200, 255))):
                cv2.line(patch, ((col + k) % 1440, 0), ((col + k) % 1440, patch.shape[0] - 1),
                         color, 1)
        write_image(output_dir / '07_tight_edges.png', patch)
    preview = render_seam(gray, circle, result, debug, config)
    board = np.zeros((790, 720, 3), np.uint8)
    board[70:] = preview
    cv2.putText(board, name, (10, 24), 0, .57, (255, 255, 255), 1, cv2.LINE_AA)
    text = result['seam_status']
    if result['seam_angle_deg'] is not None:
        text += f"  CW={result['seam_angle_deg']:.2f} deg"
        if result.get('seam_width_px') is not None:
            text += f"  width={result['seam_width_px']:.1f}px"
    if result.get('seam_match_score') is not None:
        text += f"  score={result['seam_match_score']:.2f}"
    cv2.putText(board, text, (10, 53), 0, .65, (0, 220, 220), 1, cv2.LINE_AA)
    write_image(output_dir / '08_seam_angle.png', board)
    return board
