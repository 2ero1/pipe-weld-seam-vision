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
    # 只「确认首选」不「重选」，且与主判定走同一套三连几何约束（见 seam_edge.trio_pick）。
    recheck_on: tuple = ('evidence', 'ambiguous')
    recheck_votes: int = 3             # 4 组扰动里至少 3 组首选仍是它
    recheck_min_depth: float = 12.0    # 几何证据下限（灰度），不随对焦衰减
    recheck_min_continuity: float = .50
    recheck_max_angle_spread: float = 2.0   # 四组角度散差上限（度）
    recheck_max_width_spread: float = 2.0   # 四组角宽散差上限（度）
    min_radial_continuity: float = .35
    min_edge_pair: float = .35         # 逐行成对阶跃支持率
    max_width_iqr: float = 5.0         # 逐行带宽四分位差上限（列）
    min_width_deg: float = 4.5
    max_width_deg: float = 14.0
    measure_radius: float = .86
    # 1.1.45：焊缝在图像上可能是亮的（光打进槽底反光）。暗带方向判不出时，
    # 把展开图取反再判一次；只在暗带完全失败时才启用，不影响任何已判对的帧。
    allow_bright: bool = True
    # 1.1.46：形态路由。普通管的内壁上有成组的干扰条，三连能锁住焊缝；
    # 白焊缝的管内壁干净，暗带往往只有一个「勉强够到门限」的弱候选。
    # 判据放在 dark 自己的 base 上，而不是去数条纹：
    #   暗带三连命中、或 base 自己过门限 → 暗带站得住，直接采信；
    #   否则（靠复核支路硬撑出来的 LOCATED）→ 让亮带参与，且亮带必须更强。
    # 实测：白焊缝 170133 暗带 base 0.44（门限 0.45，靠复核硬撑 226.68°），
    # 亮带 0.52 → 改判 148.26°，人工标注 148.38°；而语料里 4 帧干扰少但 base
    # 高达 0.91~2.12 的暗焊缝不会被误切。
    #
    # 1.1.47 起这一条被「刀纹判据」取代（见 bright_knurl_hc），字段保留只为兼容
    # 现场已下发的 config.json，不再参与判断。
    bright_route_min_gain: float = 1.0
    # 1.1.47：刀纹判据。暗带站不住（三连没命中且 base 不过门限）时，不再比两个
    # 极性的 base 大小，而是直接问候选「有没有刀纹」——白焊缝两侧有成排横向细纹，
    # 黑焊缝与各类干扰条都没有。见 seam_edge.knurl_hc 的实测分布。
    # 1.1.48 阈值 3.2 → 2.95，取值点从候选角移到**刀纹峰**：
    #   白3 峰 6.03、白4 峰 3.03（真值 119°，人工确认）；暗带/亮带黑焊缝候选最高 2.80。
    #   改判只发生在「暗带站不住」的帧（全量 124 帧中 4 帧），站得住的帧根本不进这里。
    bright_knurl_hc: float = edge.KNURL_HC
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


def _gate_failure(chosen, out, config, min_score=None):
    """按固定顺序检查硬门限，返回 (代码, 原文) 或 (None, None)。

    代码会写进异常案例，现场不必再靠猜：evidence=证据不足、continuity=径向不连续、
    pair=仅单侧边缘、width=角宽不稳、ambiguous=候选歧义。

    min_score 只在亮带模式传 0：白焊缝是镜面高光，边缘天然是缓边，
    综合分（本质是锐度）恒为 0，用 0.12 去卡等于永远拒判。
    """
    need_score = config.min_edge_score if min_score is None else min_score
    if chosen['base'] < edge.MIN_BASE:
        # 拆开写：base 不过多半是成像问题（虚焦/欠曝/被挡），score 不过往往是只有单侧边。
        # 合成一句「证据不足」现场会一直去调算法参数。
        return 'evidence', (f"焊缝边缘太弱：{chosen['base']:.2f} < {edge.MIN_BASE:.2f}"
                            f"（两侧阶跃的绝对幅度，先查对焦、光源和遮挡）")
    if chosen['score'] < need_score:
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
        # 这里必须写 rank_score（排序分），不能写 score（锐度）：
        # 判定用的是排序分的相对差，锐度只做门限。写错会让现场看到
        # 「锐度差 55% 却判歧义」这种自相矛盾的读数。
        return 'ambiguous', (f"焊缝候选存在歧义：{chosen['angle_deg']:.2f}° 排序分 "
                             f"{chosen['rank_score']:.3f}，{second['angle_deg']:.2f}° 排序分 "
                             f"{second['rank_score']:.3f}，相对差 {rel:.3f} < "
                             f"{config.min_relative_margin:.3f}")
    return None, None


RECHECK_VARIANTS = (dict(ring_inner=.44), dict(ring_inner=.56),
                    dict(ring_outer=.94), dict(radial_samples=128))


def _recheck(gray, circle, config, chosen, polarity='dark'):
    """门限不过时的复核支路：换 4 组带参数重跑，看首选角度是否稳定复现。

    原理：焊缝是管壁上一整条几何凹槽，环带往外挪、往里挪、采样密度变一变，
    它的角度都该在原位；而阴影边界、弥散暗楔、反光斑会随参数漂走。

    为什么只确认不重选：投票给的是「这个角度稳不稳」的旁证，不是「换个角度」，
    所以它没有资格替代主判定，只在主判定说不出话时补一句。

    1.1.45 起修三处自相矛盾（现场 F150/F152 低对比度宽焊缝被卡死在这里）：
      1) 计票不再要求 accepted —— 被复核的正是「没能 accepted」这一项，
         要求它 accepted 才计票，等于复核永远投不出票（实测 4/4 角度复现、0 票）。
      2) 成对前置改用主门限 min_edge_pair，不再另设 0.45（比主门限 0.35 还严）。
      3) 宽焊道（fwhm≥8°）免检宽度散差 —— 它的边界落在缓变肩部，
         环带从 0.50R 挪到 0.44R，量到的宽度必然从 5.0° 变到 10.5°，那是物理事实。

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
            if polarity != 'dark':
                strip = 255.0 - strip
            out = edge.detect(strip, cfg.min_width_deg, cfg.max_width_deg,
                              min_score=0.0 if polarity != 'dark' else None)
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
        if ordered.index(best) == 0:
            votes += 1
    n = len(angles)
    if n < 3 or votes < config.recheck_votes:
        return None
    # 几何证据必须有：score/base 是锐度量，缓焦时会塌，深度/成对/连续不会。
    if float(chosen['dark_depth']) < config.recheck_min_depth:
        return None
    if float(chosen['pair']) < config.min_edge_pair:
        return None
    if float(chosen['continuity']) < config.recheck_min_continuity:
        return None
    spread = max(angles) - min(angles)
    if spread > config.recheck_max_angle_spread:
        return None
    width_spread = max(widths) - min(widths)
    if float(chosen.get('fwhm_deg') or 0) < 8.0 and width_spread > config.recheck_max_width_spread:
        return None
    return dict(votes=votes, n=n, angle_spread=spread, width_spread=width_spread)


def _set_form(result, raw_strip, rs, angle):
    """按「中心比两侧亮多少」写形态，覆盖按 polarity 的默认标签。

    标签原来取 polarity（走亮带=白焊缝），但白3/白4 是白焊缝、角度却由暗带池的
    刀纹峰给出，于是被标成「黑焊缝」——那描述的是走了哪条支路，不是焊缝长相。
    实测见 seam_edge.form_contrast：黑焊缝 -87.5~-41.5、白焊缝 -11~+1。
    """
    if angle is None or raw_strip is None or rs is None:
        return
    try:
        c = edge.form_contrast(raw_strip, rs, float(angle))
    except Exception:
        # 形态只是标签，算不出来就保留 polarity 的默认值，不能连累整帧判定
        return
    result['seam_form_contrast'] = None if c is None else round(c, 3)
    if c is None:
        return
    result['seam_form'] = '白焊缝' if c > edge.FORM_CONTRAST_MIN else '黑焊缝'


def _detect_once(gray, circle, config, polarity='dark'):
    """跑一次完整判定。polarity='bright' 时把展开图取反，用于找「比周围亮」的焊缝。

    取反在展开图上做，等价于把「中间亮、两侧向外阶跃」翻成「中间暗、两侧向内阶跃」，
    于是全部几何判据（成对边缘、深度、连续性、三连）原样复用，不必另写一套。
    """
    result = dict(seam_status='REVIEW', seam_error='', seam_angle_deg=None,
                  seam_vertical_acute_deg=None, seam_center_x_px=None,
                  seam_center_y_px=None, seam_mode=config.mode, seam_polarity=polarity,
                  seam_form='黑焊缝' if polarity == 'dark' else '白焊缝',
                  seam_knurl_hc=None, seam_knurl_used=False)
    debug = {}
    try:
        if config.mode not in ('coarse', 'fine'):
            raise ValueError('焊缝模式必须为 coarse 或 fine')
        strip, rs = unwrap_ring(gray, circle, config)
        raw_strip = strip            # 形态判据要用未取反的原始展开图
        if polarity != 'dark':
            strip = 255.0 - strip
        inner = edge.adaptive_inner(strip, config.ring_inner)
        # 亮带模式放宽锐度门限，理由见 seam_edge.detect 的 min_score 说明。
        out = edge.detect(strip, config.min_width_deg, config.max_width_deg,
                          min_score=0.0 if polarity != 'dark' else None)
        chosen = out['chosen']
        margin = out['margin']
        if chosen is None:
            raise ValueError('没有有效焊缝候选')

        view = _candidate_view(out['ordered'][:4])
        debug.update(strip=strip, rs=rs, chosen=chosen, margin=margin,
                     relative_margin=out['relative_margin'],
                     trio_hit=out.get('trio_hit'), trio_gap=out.get('trio_gap'),
                     trio_stage=out.get('trio_stage'),
                     ordered=out['ordered'],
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
        gate, gate_message = _gate_failure(chosen, out, config,
                                           0.0 if polarity != 'dark' else None)
        if gate is not None:
            # 1.1.34 复核支路：门限不过时不再一律拒判，先问一句「这个角度稳不稳」。
            # 现场拒判的代价是 PLC 超时报警 + 人工，而这几次拒判的首选本身是对的。
            alt = _recheck(gray, circle, config, chosen, polarity) if gate in config.recheck_on else None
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
        _set_form(result, raw_strip, rs, angle)
    except ValueError as exc:
        result['seam_error'] = str(exc)
    return result, debug


def _fill_knurl(result, debug, config):
    """补齐刀纹读数：界面要求每帧都能看到 Hc_dt，不能只在走亮带时才有值。

    与极性无关（取反只翻符号，梯度的绝对值不变），所以暗带 strip 上算出的
    数值与亮带 strip 上完全一致。判据的适用范围仍然是亮带，见 seam_edge.knurl_hc。
    """
    result.setdefault('seam_knurl_gate', config.bright_knurl_hc)
    if result.get('seam_knurl_hc') is not None:
        return result
    angle = result.get('seam_angle_deg')
    strip = (debug or {}).get('strip')
    rs = (debug or {}).get('rs')
    if angle is None or strip is None or rs is None:
        result['seam_knurl_hc'] = None
        return result
    result['seam_knurl_hc'] = round(edge.knurl_hc(strip, rs, float(angle)), 3)
    return result


def _knurl_best(debugs, config):
    """在候选池里找「符合刀纹线条形态」的一条。返回 (强度, 候选角, strip, rs, 指标)。

    判据是 `seam_edge.knurl_ok`：多条 + 等间距 + 局部集中 + 足够强，
    不再用 Hc_dt 门限。现场口述的刀纹是「竖直排列、很长连续、上下等间距」
    的一叠暗线；Hc_dt 只量两个方向的梯度总量，一条粗大的暗带台阶也能顶上去，
    这是之前把暗带边缘误当刀纹的根因。

    为什么把暗带池也算进来：白3 的亮带整帧 REVIEW（最高 base 0.105），
    如果只问亮带，刀纹再强也没人看；而它的刀纹线条在暗带池的
    125.58°/base 0.499 与亮带池的 129.84°/base 0.420 上是同一片。

    挑选键是 **(base, 强度)**，不是 (强度, base)——1.1.49 实测改的：
      白5 的暗带池里，base 0.421 的候选峰位正好 188.94°（真值）；
      base 0.121 的假候选强度 23.32 略高于它的 22.56，而峰位在 182.89°。
      按强度优先会挑走假的那条，白5 从 0.0° 退到 6.05°。
      「base 是这条候选有多像焊缝」比「刀纹有多强」更该当第一判据：
      车削纹本来就铺满内壁，强度大不代表位置对。全量 194 帧对比见
      资料/验证/条纹判据_20261204_v01/scan_route_ab_20261204_v01.py：
      base 优先后真值帧 p50 0.46→0.43、max 6.05→2.06、>3° 从 1 帧到 0 帧。
    """
    best = (None, None, None, None, None)
    best_key = None
    for dbg in debugs:
        if not dbg:
            continue
        strip, rs = dbg.get('strip'), dbg.get('rs')
        if strip is None or rs is None:
            continue
        for c in (dbg.get('ordered') or [])[:8]:
            b = float(c.get('base') or 0.0)
            if b < edge.KNURL_BASE_MIN:
                continue
            m = edge.knurl_lines(strip, rs, float(c['angle_deg']))
            if not edge.knurl_ok(m):
                continue
            key = (b, m['strong'])
            if best_key is None or key > best_key:
                best_key = key
                best = (m['strong'], float(c['angle_deg']), strip, rs, m)
    return best


def _knurl_refine(result, 候选, 形态源, config, circle):
    """刀纹精修：把已知结论的角度改到刀纹峰上，并同步联动字段。

    只在「已经有角度」时精修——不凭空造一个 LOCATED 出来。
    候选角是 base 的峰，刀纹峰可能偏几度（白3 偏 3.8°），人眼认的是后者。
    能不能进到这里由 `_knurl_best` 的线条判据决定，不再比 Hc_dt 门限。

    1.1.53：「③亮带刀纹」与「④双池兜底」原本各调一次 `_knurl_best`，判据是同一个
    `knurl_ok`，只是结果挂在不同外壳上，属于重复计算。改成在 `_route_seam` 里
    算一次、两处共用。参数：
      候选   = `_knurl_best` 的返回值 (强度, 角度, strip, rs, 指标)
      形态源 = 重算白/黑形态用的 (strip, rs)，固定取暗带池 —— 原实现是遍历
               debugs 取第一个有 strip 的，两池都有时就是暗带池；候选自己
               可能来自亮带池（取反图），不能拿它的 strip 定形态。
    """
    result.setdefault('seam_knurl_gate', config.bright_knurl_hc)
    if result.get('seam_status') not in ('LOCATED', 'MATCHED'):
        return result
    strong, ang, strip, rs, m = 候选
    if strong is None or strip is None:
        return result
    peak, peak_hc = edge.knurl_peak(strip, rs, ang)
    old = result.get('seam_angle_deg')
    result['seam_knurl_strong'] = round(strong, 2)
    result['seam_knurl_lines'] = m['n']
    result['seam_knurl_cv'] = m['cv']
    result['seam_knurl_wide'] = m['wide']
    result['seam_knurl_hc'] = round(peak_hc, 3)   # 保留 Hc_dt 作为对照读数
    result['seam_knurl_peak_deg'] = round(peak, 3)
    result['seam_knurl_used'] = True
    if old is not None and abs(peak - float(old)) <= 0.5:
        return result
    cx, cy, radius = circle
    sx, sy = circle_point(circle, config.measure_radius, peak)
    t = peak % 180
    result.update(seam_status='LOCATED', seam_angle_deg=round(peak, 3),
                  seam_candidate_deg=round(peak, 3),
                  seam_angle_source='KNURL_PEAK',
                  seam_vertical_acute_deg=round(min(t, 180 - t), 3),
                  seam_center_x_px=round(float(sx), 3),
                  seam_center_y_px=round(float(sy), 3))
    result['seam_note'] = ((result.get('seam_note') or '')
                           + f'；刀纹定位 {peak:.2f}°（{m["n"]} 条等间距横线，'
                             f'间距 cv {m["cv"]:.2f}，强度 {strong:.1f}）')
    # 角度换了，形态要在新位置重算（白3/白4 就是这样从「黑焊缝」纠回「白焊缝」）。
    if 形态源 is not None:
        _set_form(result, 形态源[0], 形态源[1], peak)
    return result


def detect_seam(gray, circle, config=None):
    """焊缝定位入口：暗带优先，暗带站不住时问亮带「有没有刀纹」。

    路由（1.1.48）：
      暗带三连命中，或暗带首选的 base 自己过门限 → 暗带站得住，直接采信；
      否则 → 在**暗带池与亮带池**里找 base 达标的候选，取 Hc_dt 最强的一条：
         · 过 bright_knurl_hc → 有刀纹，按它的峰位定位（白焊缝唯一的可辨识特征）
         · 不过            → 保持原判定的角度（不做任何改动）
      暗带完全没定位、亮带结构合格时仍按亮带兜底（1.1.45 起的行为）。

    为什么不再比「亮基 ≥ 暗基」（1.1.46）：
      那是相对量，两个都是噪声时比值没有意义；而 170133 的余量只有 16%
      （0.517 / 0.445）。Hc_dt 是绝对特征，且不依赖暗带那个可能根本不存在的对象。
    """
    config = config or SeamConfig()
    result, debug = _route_seam(gray, circle, config)
    result = _fill_knurl(result, debug, config)
    return result, debug


def _route_seam(gray, circle, config):
    config = config or SeamConfig()

    # 1.1.51 刀纹优先：整圈纹理能量的峰显著性够高，就直接定位，跳过下面全部判定。
    # 这是用户要的顺序——明显的刀纹就是焊缝，不必再问暗带、亮带、复核。
    # 1.1.52 把「峰/中位」换成 r_ring × sharp（定义见 seam_edge 文件头），
    # 门限 6.33：真焊缝最低 8.29（+31%）、干扰最高 4.83（−24%）；
    # 1.1.51 的 peak/median 门限 2.6 两侧只有 +2.7% / −3.5%。
    # 纹理峰自身差 1~2°，再用 knurl_peak 扫 Hc 精修；但只允许 ±2° 的微调。
    # 为什么必须限幅：Hc 曲线在「黑焊缝槽内 / 纹理平坦处」没有真峰，精修会被槽壁拽走。
    # 实测 11/110440793 78.07→75.17（Hc 全程 2.2~2.7 平坦）、11/110438361
    # 17.56→27.65（27.75 处槽壁 Hc 5.01 是搜索窗边界）。限幅后两者分别保持
    # 78.07（偏 2.23°）与 17.56（偏 2.08°），而白6 22.73→21.43（偏 0.04°）正常受益。
    纹理分, 纹理角 = edge.tex_profile(gray, circle)
    if 纹理分 >= edge.TEX_MIN:
        r, dbg = _detect_once(gray, circle, config, 'dark')
        条带, 半径 = (dbg or {}).get('strip'), (dbg or {}).get('rs')
        # 结构否决：结构自己站得住、且与纹理峰差得远时，不信纹理。
        # 依据：全量 23 个接管帧里 22 帧与原结构差 ≤2.43°（都是微调），唯一例外
        # 20261125_143835 差 47.2° —— 暗带三连命中、base 2.551，条带上是环形暗带，
        # 而纹理峰 139.86° 落在内壁一块黑色斜划痕上（核证图 核实_20261125_143835）。
        # 白3/白4/白6 之所以不被否决：它们暗带 base 0.215~0.439 且三连不命中，
        # 结构本来就站不住，没有资格否决纹理。
        _否决 = False
        if 条带 is not None:
            def _站得住(_rr, _dd):
                if not isinstance(_rr, dict) or _rr.get('seam_status') != 'LOCATED':
                    return None
                if _rr.get('seam_angle_deg') is None:
                    return None
                _硬 = bool((_dd or {}).get('trio_hit')) or \
                    float(((_dd or {}).get('chosen') or {}).get('base') or 0.0) >= edge.MIN_BASE
                return float(_rr['seam_angle_deg']) if _硬 else None

            def _差(a):
                d = abs(纹理角 - a) % 360.0
                return min(d, 360.0 - d)

            _参照 = [_站得住(r, dbg)]
            # 只有暗带站得住时才多跑一次亮带池：白2 的亮带 148.26 与纹理差 0.35°，
            # 而暗带 226.68 差 78.8°，要靠亮带把这一帧救回来。
            if _参照[0] is not None and config.allow_bright:
                _参照.append(_站得住(*_detect_once(gray, circle, config, 'bright')))
            _参照 = [x for x in _参照 if x is not None]
            if _参照 and min(_差(x) for x in _参照) > 25.0:
                _否决 = True
        if 条带 is not None and not _否决:
            峰, hc = edge.knurl_peak(条带, 半径, 纹理角, span=3.0)
            _d = abs(峰 - 纹理角) % 360.0
            if min(_d, 360.0 - _d) > 2.0:
                峰, hc = 纹理角, edge.knurl_hc(条带, 半径, 纹理角)
            res = dict(r)
            res.update(seam_status='LOCATED', seam_angle_deg=round(峰, 3),
                       seam_candidate_deg=round(峰, 3), seam_angle_source='KNURL_PEAK')
            t = 峰 % 180
            res['seam_vertical_acute_deg'] = round(min(t, 180 - t), 3)
            sx, sy = circle_point(circle, config.measure_radius, 峰)
            res['seam_center_x_px'] = round(float(sx), 3)
            res['seam_center_y_px'] = round(float(sy), 3)
            res['seam_knurl_hc'] = round(hc, 3)
            res['seam_knurl_used'] = True
            _set_form(res, 条带, 半径, 峰)
            res['seam_note'] = (f'刀纹优先：纹理峰显著性 {纹理分:.2f}（门限 {edge.TEX_MIN:.2f}），'
                                f'纹理峰 {纹理角:.2f}°，Hc 精修 {峰:.2f}°')
            return res, dbg

    result, debug = _detect_once(gray, circle, config, 'dark')
    if not config.allow_bright:
        return result, debug

    三连 = bool((debug or {}).get('trio_hit'))
    暗基 = float(((debug or {}).get('chosen') or {}).get('base') or 0.0)
    if result.get('seam_status') == 'LOCATED' and (三连 or 暗基 >= edge.MIN_BASE):
        return result, debug

    alt, alt_debug = _detect_once(gray, circle, config, 'bright')
    池 = (debug, alt_debug)

    # 1.1.53：③亮带刀纹与 ④双池兜底原本各调一次 _knurl_best，判据完全相同
    # （都是 knurl_ok），只是结果挂在不同 result 外壳上。合并成算一次。
    候选 = _knurl_best(池, config)
    强, 候选角, _cand_strip, _cand_rs, 指标 = 候选
    # 形态重算固定用暗带池的 strip：原实现「遍历 debugs 取第一个有 strip 的」，
    # 两池都有时就是暗带池；候选自己可能来自亮带池，不能拿它的 strip 定形态。
    形态源 = next(((d['strip'], d['rs']) for d in 池
                   if d and d.get('strip') is not None and d.get('rs') is not None), None)

    if alt.get('seam_status') == 'LOCATED':
        if 指标 is not None:
            alt['seam_knurl_lines'] = 指标['n']
            alt['seam_knurl_cv'] = 指标['cv']
            alt['seam_knurl_strong'] = 指标['strong']
            alt['seam_knurl_wide'] = 指标['wide']
        # 亮带 LOCATED 但没有一条符合刀纹形态：没有可换的角度，保持原结论。
        if 强 is not None:
            if result.get('seam_status') == 'LOCATED':
                # 暗带只有「复核支路硬撑」的 LOCATED：亮带必须真有刀纹才允许改判。
                # 判据已在 _knurl_best 里过 knurl_ok，这里不再比 Hc_dt 门限。
                alt['seam_note'] = (f'暗带仅靠复核支撑（base {暗基:.2f} < {edge.MIN_BASE:.2f}），'
                                    f'亮带有刀纹（{指标["n"]} 条等间距横线，'
                                    f'cv {指标["cv"]:.2f}，强度 {强:.1f}），按亮带定位')
                alt['seam_knurl_used'] = True
            else:
                alt['seam_note'] = ('暗带未定位，按亮带（极性反转）定位：'
                                    + (alt.get('seam_note') or '焊缝比周围亮'))
            角 = float(候选角)
            if abs(角 - float(alt.get('seam_angle_deg') or -999.0)) > 1e-6:
                alt['seam_angle_deg'] = round(角, 3)
                alt['seam_candidate_deg'] = round(角, 3)
                alt['seam_note'] = (alt.get('seam_note') or '') + f'（刀纹候选 {角:.2f}°）'
            return _knurl_refine(alt, 候选, 形态源, config, circle), alt_debug

    # 亮带结构不合格（REVIEW）：1.1.47 在这里直接返回暗带结论，白3 就是这么错的。
    # 但暗带自己站不住，说明它那个角度也只是复核硬撑出来的——两池都该给刀纹一次机会。
    return _knurl_refine(result, 候选, 形态源, config, circle), debug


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
