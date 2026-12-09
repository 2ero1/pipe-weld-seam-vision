"""焊缝检测：成对反向边缘 × 暗带深度 × 外侧亮回。

为什么不用纹理模板 NCC：
    旧做法取 3 根管的人工纹理模板做掩膜 NCC，分数由表面纹理决定。实测真实焊缝
    153.5° 得分 0.7867、虚假候选 97.0° 得分 0.8136，仅差 0.007；对未参与训练的
    管件（03/07/10）直接失效。纹理不是焊缝的物理定义。

真实焊缝与纹理无关的特征：
    1. 左右各一条反向阶跃（亮→暗、暗→亮），同一半径上两条边同时存在；
       这条暗带在多数半径上都成立（划痕只出现在局部半径）。
    2. 暗带足够深 —— 焊缝是端面上的加工槽，实测中位深度 34 灰度；
       阴影、反光、划痕只有 17 灰度。
    3. 焊缝外侧亮度回升 —— 凹槽的暗影响一直拖到 1.6~2.5 倍半宽处，
       比更远处（3~4.5 倍半宽）还暗；大范围明暗过渡恰好相反，越往外越暗。

分数：
    score = min(左阶跃, 右阶跃) × 成对阶跃支持率
            × 深度因子 × 外侧亮回因子
深度因子   = d / (d + 15)          单位灰度，d 为暗带中位深度
外侧亮回因子 = sigmoid(-2.5 (lift/d - 0.1))
分数单位仍是灰度，与表面纹理无关，可设绝对门限。

排序分（1.1.40）：
    base  = 两侧反向阶跃的绝对幅度（灰度）—— 要求两边都在、且这条带足够暗
    depth = 带内比槽外（≥16°）暗多少 —— 基线必须落在焊缝槽外
    fwhm  = 半高全宽 —— 「有多粗」
    rank_score = (base/base_max)^0.75 × (depth/depth_max) × (fwhm/fwhm_max)   帧内归一
    刀纹折扣：score ≥ 0.85 且 亮边比 < 0.08 时 ×0.50（极锐、无高光=机加工划痕）
    成对门限：实测带 ≥ 8° 时用 0.28，否则 0.35 —— 槽越宽，一侧壁越容易落到配对窗口外。
              154900 的真焊缝（宽 10.5°、成对 0.31）就是被 0.35 挡掉的。

    【已作废】1.1.30~1.1.39 用的是 (base/base_max)^0.25 × (groove/groove_max)^0.75，
    其中 base=(带内深度×FWHM)²、groove=宽基线凹陷截面^1.5×成对支持^1.35。
    作废原因：这两项用到的肩部/基线窗口都按半宽缩放，宽焊道时窗口落进焊缝自己的
    肩部平台，深度与半高宽同时被压低（154059 真值 82.8 灰度 / 7.2°，旧判据量成
    27.4 / 5.25°），越宽的焊缝越吃亏，与物理相反。
    也试过加「陡度 = 锐度/深度^0.35」：能救 154059/154251，但立刻翻错 144717，
    按「翻错一帧即废」处理。score / jitter / texture 同样不进排序——它们随对焦与
    入射角变化，是成像条件的函数；base 例外，它量的是阶跃幅度，与几何相关。
    括号里是这条暗带的「截面」（多深 × 多宽），平方后主导排序：焊缝是端面上一整条
    又宽又深的凹槽，划痕、接缝阴影、阴影边缘要么窄而浅、要么宽而极浅，截面小一个
    量级。亮边比 rim 降级为诊断字段——8 个现场帧里有两帧真焊缝的 rim 反而低于假
    候选，当权重会把判决打反。
1.1.30 把 score 从 base 里也拿掉了：它只量边缘锐度，是成像条件的函数而非焊缝的
物理属性（同一道焊缝换视角，score 从 0.465 掉到 0.208，fwhm 却稳定在 4.25~4.50）。
1.1.28 曾单列 score^0.12，那是为了迁就 144717 的错误标注，已全部撤销。

左右阶跃只与各自所在角度列有关，因此给定带宽 w 时
    score(θ) = min(EG[θ-w/2], NG[θ+w/2]) × …
不同 w 之间只差一次循环平移，计算量与 w 的个数成线性。
"""
from __future__ import annotations

import cv2
import numpy as np

ROWS = 96
COLS = 1440
DEG_PER_COL = 360.0 / COLS
MIN_WIDTH_DEG = 4.5
MAX_WIDTH_DEG = 14.0
MIN_CONTINUITY = 0.35
MIN_BASE = 0.45           # 边缘响应下限（灰度）
MIN_PAIR = 0.35           # 逐行配对阶跃支持率下限（划痕只有一条边）
MIN_PAIR_WIDE = 0.28      # 宽焊道专用下限：槽越宽，一侧壁越容易落到配对搜索窗外
WIDE_DEG = 8.0            # 判为「宽焊道」的实测带宽（度）
MAX_WIDTH_IQR = 5.0       # 逐行带宽四分位差上限（单位：列，1 列 = 0.25°）
MIN_SCORE = 0.12          # 综合分数下限（真候选实测最低 0.188）
BAND_WIN_COLS = 8         # 定角质心窗口：候选列两侧各放宽 8 列
BAND_FLOOR_PCT = 60       # 只统计暗度超过该分位的像素，压掉平底噪声

DEPTH_SATURATION = 15.0   # 暗带深度饱和点（灰度）
LIFT_SLOPE = 2.5          # 外侧亮回因子的 logistic 斜率
LIFT_CENTER = 0.10        # 外侧亮回判定中心（lift / depth）

# 亮边判据（1.1.22 新增）：焊道是凸起的金属，光线从一侧打过来必然在暗带旁边
# 留一条镜面高光。划痕、接缝阴影、遮挡边缘只有暗带，没有亮边。
# 实测（48 帧人工标注 + 现场帧）：真焊缝 rim = 亮边超出基线的高度 / 暗带深度，
# 52 条标注实例 min=0.131、p05=0.154、中位 0.303；把焊缝认错的窄锐线 rim=0.073。
# 门限取 0.10（两侧余量对称：假 0.073 之下、真 0.131 之上）。
RIM_CUT = 0.10            # 低于此值视为「没有亮边」
RIM_PENALTY = 0.50        # 没有亮边的候选，排序分打折（不否决，证据够强仍可选中）
RIM_SPAN_HALF = 4.5       # 剖面取样范围（倍半宽）
RIM_SPAN_MAX_COLS = 130   # 剖面取样上限（列），防止宽带候选取值过远
RIM_BASE_HALF = 2.2       # 基线只用 |偏移| ≥ 该倍半宽的肩部，避开亮边本身

# 排序分（1.1.23）：暗带质量 = 深度 × 半高全宽 × 搜索带宽 × 成对阶跃。
# 旧分本质是「边缘锐度」，缓焦下宽焊道两条边变缓、锐度掉一半，细划痕反而赢
# （现场 150003：真焊道 274.85°/宽 9.0° 只得 0.260，细线 192.61°/宽 4.5° 得 1.012）。
# 换成物理量：暗带有多深、多宽，才是「这里缺了一块金属」。
MIN_FWHM_DEG = 1.0        # 半高全宽下限，避免亚度级噪声带把排序分打到 0

# 基线/肩部窗口必须有下限，不能按半宽缩放（1.1.40）。
#
# 现场 154059 的人工多边形标注（45.2 px 宽 × 211 px 长，跨 0.44R~0.97R，
# 质心 170.9°）把问题钉死了：真焊缝在 ±26~34° 基线下深 82.8、半高宽
# 7.0~7.2°（= 45 px @0.86R，与标注完全吻合）。
# 而 1.1.39 的 continuity 肩部取在 ±(half+gap)=±5°、rim_factor 基线取在
# ±5.5~11.25°，两处都落在焊缝自己的肩部平台上（剖面在该段稳定在 0.45 深），
# 于是：深度量成 27.4（真值 82.8，低 67%）、半高宽量成 5.25（真值 7.2，低 27%）、
# dark_curve 的 4.5° 高斯背景被焊缝填满（9.5 vs 窄槽 31.6，权重 0.61 vs 0.84）。
# 三项同向压低宽焊道 —— 越宽越吃亏，与物理相反。这才是宽焊缝输给窄划痕的根因，
# 也是此前「光源调暗 18%」三帧误判的真因（光弱只是让对比度降低、暴露得更明显）。
BASE_MIN_DEG = 16.0       # 肩部/基线至少离谷底 16°
SPAN_MIN_DEG = 30.0       # 剖面取样跨度至少 ±30°

# 刀纹判据（1.1.47）：去趋势横向性 Hc_dt。
#
# 白焊缝（内壁干净时焊缝本体反光成一条亮带）左右两侧有成排的横向刀纹，
# 黑焊缝与各类干扰条都没有。判据是「沿角度方向的梯度 / 沿半径方向的梯度」的均值比，
# 但必须先去掉沿半径的低频台阶 —— 否则一条粗大的径向明暗分界也会让比值很高。
#
# 实测（136 独立帧、1281 条候选）：
#   · 不去趋势：暗焊缝 132934215 得 1.75，白2 得 1.80，只差 2.6% —— 不可用
#   · 去趋势后：白 4.59、白2 3.72；亮带 base≥0.45 的其余 126 条候选最高 3.04，
#     且那一条（120900）暗基 1.98 且三连命中，压根不进这条支路
#   · 暗带候选去趋势后 p50=1.89 / max=4.10 —— 暗带本身径向梯度就大，单靠 Hc_dt
#     在暗带上没有判别力，所以这个量只对亮带候选求值
KNURL_HALF_DEG = 4.0      # 取样半宽（度），与人工标注的刀纹宽度一致
KNURL_R_LO = 0.66         # 取样半径下限：刀纹落在环带中段
KNURL_R_HI = 0.95         # 取样半径上限
KNURL_WIN = 21            # 去趋势窗口（行，约 0.10R）
KNURL_HC = 2.95           # 判为「有刀纹」的下限（按峰处取值，见下）
KNURL_BASE_FLOOR = 0.35   # 参与刀纹判定的候选最低 base（低于主判据的 0.45）
KNURL_PEAK_SPAN = 10.0    # 峰位搜索半径（度）：候选角来自 base 的峰，刀纹峰可能偏几度
KNURL_PEAK_STEP = 0.1     # 峰位搜索步长（度）

# 为什么 KNURL_HC 从 3.2 收到 2.95（1.1.48）：
#   白4 的候选 120.68°/base 0.376、候选处 Hc 2.962，刀纹峰 119.38° 处 Hc 3.025，
#   人工确认真值 119°。它比白3（6.03）弱一档，但比「暗带候选」的分布仍高出
#   一截：83 帧暗焊缝的亮带候选最高 2.80。取 2.95 → 对白4 余量 2.5%、
#   对暗带最高值余量 5.4%。判据按**峰处**取值，因为最终定位落在峰上。
#   适用范围没有变：只有「暗带三连不命中且暗带 base<0.45」的帧才会走到这里，
#   全量 124 帧中仅 4 帧（白3、白4、raw7、raw8）。
KNURL_BASE_FLOOR_NOTE = '刀纹是独立证据，不要求候选带自己也过 0.45'

# 刀纹线条判据（1.1.49）—— 这才是现场口述的形态：
#   「竖直排列的、很长连续的黑色线段，而且按规则排列，上下间距差不多」
#   即展开图上**一叠等间距的水平暗线**（原图里焊缝两侧的同心圆弧状车削刀纹）。
# Hc_dt 只量了两个方向的梯度总量，一条粗大的暗带台阶也能把比值顶上去；
# 线条判据要求「多条 + 等间距 + 局部集中」，两者就分开了（全量实测见下）。
KNURL_LINES_MIN = 4          # 至少几条平行暗线（0.83~0.96R 口径下白/白2/白3/白5 都是 4 条、白4 5 条）
KNURL_CV_MAX = 0.45          # 间距变异系数上限；白1~白5 0.08~0.27、白6 0.415、拉丝纹 0.03~0.29
KNURL_STRONG_MIN = 15.0      # 最强响应；白1~白5 20.9~30.0、白6 16.5（最弱）、拉丝纹 25~34
KNURL_WIDE_MAX = 0.30        # 强响应占角度宽度；白1~白6 0.15~0.29、拉丝纹 0.41~0.50（唯一分开两类）
KNURL_BASE_MIN = 0.10        # 参与线条判定的候选最低 base（白5 的候选最低只有 0.12）
KNURL_LINE_HALF_DEG = 22.0   # 线条判定的角度窗口半宽
# 半径取样区间（1.1.49 修订）：镜头清晰成像只在一圈窄环内。
# 实测五帧白焊缝的径向锐度峰值都在 0.88~0.90R，半高区间 0.83~0.96R；
# 旧的 0.62~1.02R 有七成采到模糊区，横线被糊掉，判据自然不稳。
KNURL_LINE_R_LO = 0.83       # 半径下限（清晰环带下沿）
KNURL_LINE_R_HI = 0.96       # 半径上限（清晰环带上沿）
KNURL_LINE_SMOOTH_DEG = 3.0  # 角度方向平滑：让连续横线显出来、压掉斑点

# 刀纹优先判据（1.1.52）：整圈径向纹理能量的「峰显著性」= r_ring × sharp。
#
# 为什么不再用「数线条」：原图内孔半径只有 391 px，条纹间距 5~6 px，
# 边界定位误差已超过间距的 20%，条数/间距 cv/宽度/连通域/Hough/自相关/栅栏拟合
# 全部试过，真条纹与麻点的分布完全重叠（麻点甚至更"工整"）。
#
# 1.1.51 只用「峰 / 整圈中位」，白6 余量仅 2.7%（2.67 对 2.60），太薄。
# 1.1.52 把「局部性」拆成两个互相独立的量，因为两者对干扰的压制机理不同：
#   r_ring = 峰 / 峰两侧 25~50° 环带的中位  → 峰比四周高多少
#            （整圈拉丝纹处处有纹理，环带中位也被抬高，r_ring 压不住它）
#   sharp  = (峰 − 中位) / (p75 − p25)     → 峰相对整圈起伏有多显著
#            （宽缓鼓包的 p75−p25 大，sharp 低）
# 单独任何一项都分不干净（r_ring 21.6%、sharp 19.4%），相乘后余量翻倍：
#   真焊缝最小 8.29（20261203_120900）、白6 9.50、白4 15.35
#   干扰最大   4.83（04/133014311）、拉丝纹 1.55~3.24
# 门限 6.33 → 两侧余量 +31% / −24%（1.1.51 是 +2.7% / −3.5%）。
# 纹理峰自身精度 1~1.5°，所以还要用 knurl_peak 扫 Hc 精修（六帧实测 0.02~0.88°）。
TEX_R_LO = 0.74              # 展开半径下限
TEX_R_HI = 0.96              # 展开半径上限
TEX_BAND = (0.76, 0.94)      # 参与统计的半径带（条纹主体所在）
TEX_RING = (25.0, 50.0)      # 环境环带：距峰的角度区间，量「峰比周围高多少」
TEX_NROW = 280               # 径向采样行数（纹理只需相对量，不必用 96 行的判据图）
TEX_NCOL = 1440              # 整圈角度采样
TEX_HALF_DEG = 7.0           # 角度滑动窗半宽
TEX_BG = 41                  # 径向高通核（奇数），去掉低频照度
TEX_MIN = 6.33               # 峰显著性门限：真 min 8.29（+31%）、假 max 4.83（−24%）

# 形态判据（1.1.48）：中心比两侧亮多少。实测黑焊缝 -87.5~-41.5、白焊缝 -11~+1。
FORM_HALF_DEG = 1.5          # 焊缝中心取样半宽（度）
FORM_SIDE_DEG = (12.0, 22.0)  # 两侧基线取样区间（距中心的角度）
FORM_R_LO = 0.70             # 中心取样半径下限
FORM_R_HI = 0.92             # 中心取样半径上限
FORM_CONTRAST_MIN = -25.0    # 高于此值判白焊缝（中心比两侧暗不到 25 灰度）

# 排序分（1.1.27）：凹槽截面 × 成对支持，并单独给「刀纹」打折。
# 截面 = 宽基线凹陷深度 × 半高全宽 —— 「这里一共缺了多大一块金属」。
# 指数 1.5 让截面主导；成对支持的指数 1.35 用于压掉只在个别半径成立的阴影。
GROOVE_EXP = 1.5
PAIR_EXP = 1.35
# 融合指数（1.1.30）：几何截面 0.25、凹槽体积 0.75。
# 两项各自除以本帧最大值（都 ≤1），指数和恰为 1，因此 rank_score ≤1，
# 相对余量 (s0-s1)/s0 与「几何加权平均」同量纲，换参数不会虚增余量。
#
# 为什么把 score 从排序里彻底拿掉（1.1.30）：
#   1.1.28 曾把 score 单列为 0.12 权重，理由是「144717 只有锐度能分开真假」。
#   但 144717 的标注被判明有误——真焊缝是 264.81°（宽 9.0°、score 0.465），
#   而 183.62°（宽 4.5°、score 0.952）是换视角就消失的反射/划痕。也就是说
#   1.1.28 那 0.12 的权重是在**拟合一个错标签**，方向从一开始就是反的。
#
#   更有力的证据：102259 与 144717 是同一根钢管的不同视角，焊缝是同一道。
#   同一道焊缝在两个视角下 —— fwhm 4.25 / 4.50（差 6%）、pair 0.729 / 0.719
#   （差 1.4%）稳定；而 score 0.465 / 0.208（差 2.2 倍）、搜索带宽 9.0 / 4.5
#   （差 2 倍）、带内深度 41.0 / 19.7（差 2.1 倍）全都不稳定。锐度是**成像条件**
#   的函数（对焦、入射角、表面氧化），不是焊缝的物理属性，不能当判据。
#
#   全量 43 对候选的方向一致率也印证：groove 42/43、depth 39/43、fwhm 39/43，
#   而 score 只有 32/43、pair 25/43、rim 25/43。去掉 score 后 67 帧 0 错，
#   最小相对余量从 2.85% 提到 14.3%。
# 1.1.40 排序式的指数：base^0.75 × depth^1.0 × fwhm^1.0（见 detect() 末尾）。
# 旧的 0.25 / 0.75 融合权重已删除——它们对应的两项式已作废。
# base_score / groove_score 仍逐候选计算，只作诊断字段，不参与 rank_score。
RANK_BASE_EXP = 0.75
# 划痕特征：边缘极锐（score 高）且一侧没有镜面亮边。两个条件同时成立才打折，
# 因为真焊缝也可能很锐，但一定有亮边。score 不再参与排序，但这个组合仍能
# 单独识别「极锐无高光的机加工刀纹」，所以保留为 groove 上的折扣。
# 折扣取值扫描：0.35~0.50 结果完全一致（最小余量 14.3%），0.30 降到 13.4%，
# 0.25 崩到 0.7%，0.20 判错（153030 真焊缝被折扣压掉）。取 0.50，落在平台
# 中部且与 1.1.27 原值一致，改动最小。
SCRATCH_SCORE = 0.85
SCRATCH_RIM = 0.08
SCRATCH_PENALTY = 0.50

# 三连等间隔取中间（1.1.45）
#
# 62 帧人工标注（48 帧 LAB 语料 + 14 帧 2026-12-03 现场）显示：内壁**不过曝**时，
# 端面视野里总有 3 条等间隔的径向暗带，焊缝恒为**中间那条**。实测间隔 64.7~83.9°，
# 左/右间隔几乎总是差 2~18°（不是严格的 72°），所以用区间而非定值。
#
# 物理解释：圆柱内壁近似镜面，焊缝两侧各成一个镜像，镜像是同一圈螺旋焊缝在
# 对面内壁的投影；焊缝本身是直视像，恒在两条镜像之间。
#
# 为什么必须由饱和度开关：
#   过曝（内壁饱和 ≥3%）时直视像最强、镜像被冲淡，几何关系失效 ——
#   162145（标定亮度、饱和 9.5%）真值 288.94° 在端点，若强行取中间会翻成
#   8.32° 的伪像。反过来 102259（饱和 0%）真值 75.28°，排序给 149.22°，
#   三连能修正。
#   分组实测：饱和 <0.5% 的 62 帧三连 62/62；饱和 ≥3% 的 1 帧只有排序对。
TRIO_LO = 58.0            # 允许的左/右间隔下限（度）
TRIO_HI = 90.0            # 上限
TRIO_NEAR = 20.0          # 合并近邻的阈值（度）：弱候选夹在两条干扰之间会打断三连


def unwrap(gray, cx, cy, radius, inner, outer, rows=ROWS, cols=COLS):
    """把环带展开成 (rows, cols)：行=半径，列=角度（向上 0°，顺时针）。"""
    rs = np.linspace(inner * radius, outer * radius, rows, dtype=np.float32)
    ang = np.arange(cols, dtype=np.float32) * 2 * np.pi / cols
    xs = (cx + rs[:, None] * np.sin(ang)[None, :]).astype(np.float32)
    ys = (cy - rs[:, None] * np.cos(ang)[None, :]).astype(np.float32)
    if xs.min() < 0 or ys.min() < 0 or xs.max() >= gray.shape[1] - 1 \
            or ys.max() >= gray.shape[0] - 1:
        raise ValueError("焊缝环带超出图像范围")
    return cv2.remap(gray, xs, ys, cv2.INTER_LINEAR).astype(np.float32)


def tex_profile(gray, circle):
    """整圈径向纹理能量的峰显著性：返回 (显著性, 峰角)。

    量的是「某一小片区域的径向明暗交替有多强」，用 ±7° 滑动窗聚合成 v(θ)，
    再算峰的显著性 = r_ring × sharp（定义见文件头注释）。

    两项缺一不可：
      · 只比整圈中位（1.1.51）→ 整圈拉丝纹的中位也被拉低，拿到 2.10~2.51，
        与最弱的白焊缝 2.26 重叠，余量只剩 2.7%；
      · 乘上 r_ring（峰比它自己的邻域高多少）→ 拉丝纹掉到 3.24 以下，
        真焊缝最低 8.29，余量 +31%。

    实测分布（196 帧全量）：
        真焊缝最小 8.29（20261203_120900）、白6 9.50、白4 15.35、白 101.3
        干扰最大   4.83（04/133014311）、拉丝纹 1.55 / 3.24
    门限 TEX_MIN=6.33。
    """
    cx, cy, radius = circle
    strip = unwrap(gray, cx, cy, radius, TEX_R_LO, TEX_R_HI, TEX_NROW, TEX_NCOL)
    rs = np.linspace(TEX_R_LO, TEX_R_HI, TEX_NROW)
    hp = strip - cv2.GaussianBlur(strip, (1, TEX_BG | 1), 0)
    rows = np.where((rs >= TEX_BAND[0]) & (rs <= TEX_BAND[1]))[0]
    e = hp[rows] ** 2
    deg = 360.0 / TEX_NCOL
    n = int(round(TEX_HALF_DEG / deg))
    k = 2 * n + 1
    cs = np.cumsum(np.pad(e, ((0, 0), (n + 1, n)), mode='wrap'), axis=1)
    win = (cs[:, k:k + TEX_NCOL] - cs[:, 0:TEX_NCOL]) / k
    v = np.sqrt(win.sum(axis=0) / len(rows))
    sm = np.convolve(np.r_[v[-3:], v, v[:3]], np.ones(7) / 7.0, mode='valid')

    n_ang = len(sm)
    i = int(np.argmax(sm))
    pk = float(sm[i])
    med = float(np.median(sm))
    p25, p75 = np.percentile(sm, [25, 75])

    # r_ring：峰两侧 25~50° 环带的中位。排除峰本体 ±20°，免得峰自己抬高环境。
    half = int(round(20.0 / deg))
    off = np.ones(n_ang, bool)
    for d in range(-half, half + 1):
        off[(i + d) % n_ang] = False
    ring = [sm[(i + d) % n_ang]
            for d in range(int(TEX_RING[0] / deg), int(TEX_RING[1] / deg))]
    r_ring = pk / (float(np.median(ring)) + 1e-6)

    # sharp：峰高出中位多少，用整圈四分位距标准化。
    sharp = (pk - med) / (p75 - p25 + 1e-6)

    # 峰位用邻域加权质心，不用 argmax：±5° 内取能量加权中心，p50 从 0.91° 降到 0.49°。
    # 白4 是典型例子——argmax 119.75、质心 120.56、真值 119.00，两者都要靠精修收。
    half_idx = int(round(5.0 / deg))
    idx = np.array([(i + d) % n_ang for d in range(-half_idx, half_idx + 1)])
    val = sm[idx]
    w = np.clip(val - val.min(), 0.0, None)
    center = float((i * deg + ((idx - i) * deg * w).sum() / (w.sum() + 1e-9)) % 360.0)

    return float(r_ring * sharp), center


def _shift(a, k):
    return np.roll(a, k) if k else a


def _smooth(a, k=3):
    ker = np.ones(k, dtype=np.float32) / k
    pad = k // 2 + 1
    return np.convolve(np.pad(a, pad, mode="wrap"), ker, mode="same")[pad:-pad]


def edge_responses(strip):
    """亮→暗（EG）与暗→亮（NG）的径向稳健响应，单位：灰度。"""
    g = strip - _shift(strip, 1)               # >0 表示右侧更暗
    g = cv2.blur(g, (3, 1))
    eg = _smooth(np.percentile(np.maximum(g, 0.0), 30, axis=0))
    ng = _smooth(np.percentile(np.maximum(-g, 0.0), 30, axis=0))
    return eg, ng


def dark_curve(strip, sigma_cols=18.0):
    """每列相对角向宽窗背景变暗的程度（径向低分位）。"""
    cols = strip.shape[1]
    pad = int(sigma_cols * 2)
    padded = np.pad(strip, ((0, 0), (pad, pad)), mode="wrap")
    bg = cv2.GaussianBlur(padded, (0, 0), sigma_cols, sigma_cols)[:, pad:-pad]
    return np.percentile(np.maximum(bg - strip, 0.0), 35, axis=0)


def continuity(strip, col, half, gap=None):
    """径向连续性 + 四段半径复核。

    返回连续性（暗带深度超过自身 p90 的 35% 的行占比）、暗带中位深度、
    以及 4 段半径中通过的段数（供界面显示，不参与主判据）。
    """
    rows, cols = strip.shape
    # 肩部窗口：1.1.40 起至少离谷底 BASE_MIN_DEG，不再按半宽缩放（见文件头）。
    gap = gap or max(int(round(BASE_MIN_DEG / DEG_PER_COL)), 4, half)
    core = strip[:, np.arange(col - half, col + half) % cols].mean(axis=1)
    sh = 0.5 * (strip[:, np.arange(col - half - gap, col - half) % cols].mean(axis=1) +
                strip[:, np.arange(col + half, col + half + gap) % cols].mean(axis=1))
    depth = sh - core
    ref = max(0.35 * float(np.percentile(depth, 90)), 1.0)
    cont = float(np.mean(depth >= ref))
    passed = int(sum(1 for seg in np.array_split(depth, 4)
                     if float(np.median(seg)) >= ref))
    return dict(continuity=cont, depth=float(np.median(depth)),
                passed_bands=passed, ref=ref, rows=depth)


def adaptive_inner(strip, inner):
    """内圈若落在过曝的孔洞上，自动外移到第一个可用半径。"""
    row_mean = strip.mean(axis=1)
    bad = row_mean > 235.0
    if not bad.any():
        return inner
    idx = int(np.argmax(~bad)) if (~bad).any() else 0
    if idx == 0:
        return inner
    rows = strip.shape[0]
    frac = idx / (rows - 1.0)
    return inner + (1.0 - inner) * frac


def _row_edges(strip):
    """逐行（逐半径）的一阶径向差分，方向与 edge_responses 一致。

    inc[r,c] = strip[r,c] - strip[r,c-1] > 0 → 该列变亮（暗带右边界）
    dec[r,c] = 上者取反 > 0             → 该列变暗（暗带左边界）
    """
    inc = np.zeros_like(strip)
    inc[:, 1:] = strip[:, 1:] - strip[:, :-1]
    return np.maximum(inc, 0.0), np.maximum(-inc, 0.0)


def pair_support(strip, col, half, tol=2, edges=None):
    """逐行「左右两条反向阶跃同时成立」的半径占比 + 带宽离散度。

    与 continuity 的区别：continuity 只看该列是否变暗（纹理、阴影也能满足），
    这里要求每一行同时找到「变暗」和「变亮」两条边——划痕只有一条边，
    大范围明暗过渡没有成对阶跃，两类干扰都会被压掉。

    w_iqr 为该带宽（列）的四分位差：真实焊缝角宽沿半径稳定，
    干扰往往在个别半径上张开或收窄。
    """
    rows, cols = strip.shape
    inc, dec = edges if edges is not None else _row_edges(strip)
    idx = lambda c: np.arange(c - tol, c + tol + 1) % cols
    left = dec[:, idx(col - half)].max(axis=1)
    right = inc[:, idx(col + half)].max(axis=1)
    pair = np.minimum(left, right)
    ref = max(0.35 * float(np.percentile(pair, 90)), 1.0)
    ok = pair >= ref
    support = float(np.mean(ok))
    seg = [float(np.mean(s >= ref)) for s in np.array_split(pair, 4)]
    if ok.sum() >= 8:
        off = np.arange(-tol, tol + 1)
        # 用相对偏移，避免 argmax 落到窗口端点后绕圈
        cl = off[dec[:, idx(col - half)].argmax(axis=1)]
        cr = off[inc[:, idx(col + half)].argmax(axis=1)]
        widths = (2 * half + cr - cl)[ok].astype(np.float64)
        w_iqr = float(np.percentile(widths, 75) - np.percentile(widths, 25))
        w_med = float(np.median(widths))
        amp = float(np.median(pair[ok]))
    else:
        w_iqr, w_med, amp = 999.0, -1.0, 0.0
    return dict(pair=support, pair_seg=seg, w_iqr=w_iqr, w_med=w_med, amp=amp)


def quality_terms(strip, col, half, depth, prof=None):
    """暗带深度因子 + 外侧亮回因子。

    深度因子：焊缝是中位 34 灰度的加工槽，阴影/划痕只有 17 灰度。
    外侧亮回：凹槽两侧的暗影响拖到 1.6~2.5 倍半宽处，仍比 3~4.5 倍半宽处暗，
              故 lift = near - far 为负；大范围明暗过渡相反，越往外越暗，lift 为正。
              用 depth 归一化，消除绝对亮度差异。

    两个因子都是 0~1 的无量纲权重，相乘不改变分数的灰度量纲。
    prof 为跨半径中位剖面，由调用方算一次复用（逐候选重算会多花一倍时间）。
    """
    cols = strip.shape[1]
    if prof is None:
        prof = np.median(strip, axis=0)

    def band(lo, hi):
        lo, hi = int(round(lo * half)), int(round(hi * half))
        if hi <= lo:
            hi = lo + 1
        return float(np.mean(prof[np.arange(col + lo, col + hi) % cols]))

    near = 0.5 * (band(-2.5, -1.6) + band(1.6, 2.5))
    far = 0.5 * (band(-4.5, -3.0) + band(3.0, 4.5))
    lift = near - far
    lift_n = lift / max(abs(depth), 1.0)
    d = max(depth, 0.0)
    q_depth = d / (d + DEPTH_SATURATION)
    q_lift = float(1.0 / (1.0 + np.exp(LIFT_SLOPE * (lift_n - LIFT_CENTER))))
    return dict(q_depth=q_depth, lift=lift, lift_n=lift_n, q_lift=q_lift)


def rim_factor(prof, col, half):
    """一次基线拟合，同时给出「亮边比 rim」与「暗带半高全宽 fwhm」。

    为什么量亮边：
        现场把「管壁接缝的细窄暗线」当成了焊缝（176.8° 一次），它与真焊缝的
        区别不在暗带深浅、不在径向连续性，而在**没有亮边**——真焊道是凸起的
        金属，光从侧面来会在一侧拉出一条高光；接缝阴影/划痕不会有。

    为什么量 fwhm：
        候选带宽 w 是「哪一档成对阶跃响应最高」搜出来的，缓焦时会被虚边撑大
        （现场 141459 的 66.82° 报 10.5°，实测半高只有 5.5°）。真正描述「这条
        暗带有多宽」的是剖面本身的半高全宽，与搜索网格无关。

    怎么测：
        在跨半径中位剖面上，用两侧远端肩部（|偏移| ≥ 2.2 倍半宽）拟合一条线性
        基线，避免把亮边自己算进基线；残差的最大正值（亮边）除以最大负值（暗带
        深度）即 rim；从谷底向两侧走到残差回升到一半处，两段列数之和即 fwhm。
        用比值而不是绝对灰度，抵消整体亮度与增益差异。
    """
    cols = prof.shape[0]
    # 跨度与基线距离同样设下限：宽焊道的基线必须落在槽外，否则会被自己的肩部压平。
    span = min(max(int(round(half * RIM_SPAN_HALF)), int(round(SPAN_MIN_DEG / DEG_PER_COL))),
               RIM_SPAN_MAX_COLS)
    pos = np.arange(-span, span + 1)
    seg = prof[(col + pos) % cols].astype(np.float64)
    far = np.abs(pos) >= max(int(round(half * RIM_BASE_HALF)), half + 2,
                             int(round(BASE_MIN_DEG / DEG_PER_COL)))
    if int(far.sum()) >= 6:
        x = pos[far].astype(np.float64)
        a = np.column_stack([np.ones_like(x), x])
        coef, *_ = np.linalg.lstsq(a, seg[far], rcond=None)
        base = coef[0] + coef[1] * pos
    else:
        base = np.full_like(seg, float(np.median(seg)))
    resid = seg - base
    dip = -float(resid.min())
    if dip <= 0.5:
        return dict(rim=0.0, rim_factor=1.0, rim_ok=False, fwhm=0.0, groove=0.0)
    rim = float(resid.max()) / dip
    ok = rim >= RIM_CUT

    # 半高全宽：谷底两侧各自走到残差回升到「谷底一半」处，两段列数相加（谷底只算一次）
    trough = int(np.argmin(resid))
    level = 0.5 * float(resid[trough])
    n = len(resid)
    left = 0
    while left < n and resid[(trough - left) % n] < level:
        left += 1
    right = 0
    while right < n and resid[(trough + right) % n] < level:
        right += 1
    fwhm = float(left + right - 1) * DEG_PER_COL
    return dict(rim=rim, rim_factor=1.0 if ok else RIM_PENALTY, rim_ok=bool(ok), groove=dip,
                fwhm=fwhm)


def radial_mono(strip, col, half):
    """暗带质心随半径的线性漂移强度（度），只作诊断，不进排序。

    焊缝是管壁上的轴向槽，投影成一条过圆心的直线，展开后角度不随半径变；
    不过圆心的斜向结构（大范围阴影的边界、螺旋结构）会随半径单调漂移。
    返回 |斜率| × 行数 × R²，单位度——只有「又斜又直」的高值才算真漂移。

    为什么只作诊断：144717 的假候选 2.24°（R²=0.93，明显斜线）而真焊缝
    0.006°，差 374 倍；但 102259 的**真**焊缝也漂 1.62°（R²=0.77），说明
    焊缝本身可以不通过圆心（螺旋焊、相机不正对）。用它排序会在 102259 上翻，
    所以只写进结果供人工复核参考。
    """
    rows, cols = strip.shape
    span = half + 4
    idx = (col + np.arange(-span, span + 1)) % cols
    patch = strip[:, idx].astype(np.float64)
    base = np.median(patch, axis=1, keepdims=True)
    w = np.clip(base - patch, 0.0, None)
    s = w.sum(axis=1)
    ok = s > 3.0
    if int(ok.sum()) < 20:
        return 0.0
    c = (w[ok] * np.arange(-span, span + 1)).sum(axis=1) / s[ok] * DEG_PER_COL
    n = len(c)
    x = np.arange(n, dtype=np.float64)
    a = np.column_stack([np.ones(n), x])
    coef, *_ = np.linalg.lstsq(a, c, rcond=None)
    pred = a @ coef
    ss = float(np.sum((c - c.mean()) ** 2))
    r2 = 1.0 - float(np.sum((c - pred) ** 2)) / max(ss, 1e-12)
    return abs(float(coef[1])) * n * max(r2, 0.0)


def geom_cv(strip, col, half):
    """暗带深度与肩部亮度的比值沿半径的变异系数，只作诊断，不进排序。

    几何凹陷的暗度来自遮挡（与入射亮度成比例，乘性），阴影是加性的；
    按肩部亮度归一后，真焊缝的比值更稳（更小的变异系数）。
    实测帧内配对 38/43 帧真候选更小，但 144717 反（真 1.22 / 假 0.78）
    ——那一帧真焊缝槽底已接近饱和，乘性关系不成立。故只作诊断。
    """
    cols = strip.shape[1]
    gap = max(4, half)
    core = strip[:, (col + np.arange(-half, half + 1)) % cols].mean(axis=1).astype(np.float64)
    sh = 0.5 * (strip[:, (col + np.arange(-half - gap, -half)) % cols].mean(axis=1) +
                strip[:, (col + np.arange(half, half + gap)) % cols].mean(axis=1)).astype(np.float64)
    d = sh - core
    ok = sh > 20.0
    if int(ok.sum()) < 40 or float(np.median(d[ok])) <= 0.5:
        return 1.0
    r = d[ok] / np.maximum(sh[ok], 1.0)
    return float(np.std(r)) / max(abs(float(np.median(r))), 1e-9)


def radial_jitter(strip, col, half):
    """暗带质心沿半径的抖动（度）：去线性趋势后的残差标准差。只作诊断。

    现场描述的焊缝形态是「浓黑粗线，质心不随半径摇摆」，假候选「发虚、质心左右摇摆」。
    实测 19 帧有真值的样张：真值抖动更小的只有 13 帧（68%）——**方向不够稳**。
    反例是细划痕、镜面反射线：它们比焊缝更直、更稳，所以这一项会反过来把划痕判优。
    与 score（锐度）同源，属于「成像条件/结构锐度」族，不能进排序，只作人工复核参考。
    """
    rows, cols = strip.shape
    span = half + 6
    idx = (col + np.arange(-span, span + 1)) % cols
    patch = strip[:, idx].astype(np.float64)
    base = np.median(patch, axis=1, keepdims=True)
    w = np.clip(base - patch, 0.0, None)
    s = w.sum(axis=1)
    ok = s > 3.0
    if int(ok.sum()) < 20:
        return 0.0
    med = float(np.median(s[ok]))
    sel = ok & (s >= med * 0.5)          # 只用暗带真正成立的半径行，浅行质心是噪声
    if int(sel.sum()) < 16:
        return 0.0
    r = np.nonzero(sel)[0]
    c = (w[r] * np.arange(-span, span + 1)).sum(axis=1) / s[r]
    a = np.column_stack([np.ones(len(r)), r.astype(np.float64)])
    coef, *_ = np.linalg.lstsq(a, c, rcond=None)
    return float(np.std(c - a @ coef)) * DEG_PER_COL


def band_texture(strip, col, half):
    """带内高频能量 / 肩部亮度。只作诊断。

    现场说真焊缝「有一定的纹理」。实测 19 帧里真值纹理更强的只有 6 帧（32%）——
    **方向是反的**：细划痕与镜面反射的边缘比焊缝更锐，高频反而更高。
    所以这一项不能用「越大越像焊缝」解释，只作为看图的辅助量。
    """
    cols = strip.shape[1]
    span = half + 6
    idx = (col + np.arange(-span, span + 1)) % cols
    patch = strip[:, idx].astype(np.float32)
    core = patch[:, span - half: span + half + 1]
    hf = core - cv2.GaussianBlur(core, (0, 0), 1.0)
    left = patch[:, :max(1, span - half - 2)]
    right = patch[:, span + half + 2:]
    shoulder = float(np.median(np.concatenate([left, right], axis=1)))
    if shoulder <= 1.0:
        return 0.0
    return float(np.std(hf)) / shoulder


def knurl_hc(strip, rs, angle_deg, half_deg=KNURL_HALF_DEG,
             r_lo=KNURL_R_LO, r_hi=KNURL_R_HI, win=KNURL_WIN):
    """刀纹横向性：去趋势后「沿角度梯度」与「沿半径梯度」的平均比。

    刀纹是横着排的一排细纹 —— 沿半径方向明暗交替，沿角度方向平缓，
    所以 |∂/∂行| 大、|∂/∂列| 小，比值大。而一条粗大的径向明暗分界
    （暗带的一侧壁、阴影边缘）虽然也是这个方向，但它是一个低频台阶，
    沿半径只有一次跃变，去掉大窗口中值后就没了。

    因此每列先减 21 行中值（≈0.10R），再求梯度比。这一步是判据成立的前提：
    不去趋势时暗焊缝 1.75 / 白2 1.80，完全分不开。

    只对亮带候选求值：暗带候选 p50 就有 1.89、max 4.10，因为「一条横贯环带的
    暗带」本身径向梯度就大，与刀纹无关。
    """
    rows, cols = strip.shape
    c0 = int(round(float(angle_deg) / DEG_PER_COL)) % cols
    half = max(2, int(round(half_deg / DEG_PER_COL)))
    col_idx = (c0 + np.arange(-half, half + 1)) % cols
    row_idx = np.where((rs >= r_lo) & (rs <= r_hi))[0]
    if len(row_idx) < win + 4 or len(col_idx) < 5:
        return 0.0
    sub = cv2.GaussianBlur(strip[np.ix_(row_idx, col_idx)].astype(np.float32), (3, 3), 0.8)
    pad = win // 2
    ext = np.pad(sub, ((pad, pad), (0, 0)), mode='edge')
    view = np.lib.stride_tricks.sliding_window_view(ext, win, axis=0)
    res = sub - np.median(view, axis=2)
    ix = cv2.Sobel(res, cv2.CV_32F, 1, 0, ksize=3)
    iy = cv2.Sobel(res, cv2.CV_32F, 0, 1, ksize=3)
    return float(np.mean(np.abs(iy)) / (np.mean(np.abs(ix)) + 1e-6))


def knurl_peak(strip, rs, angle_deg, span=KNURL_PEAK_SPAN, step=KNURL_PEAK_STEP):
    """在候选角附近找刀纹最密的位置。返回 (峰位角, 峰值)。

    为什么要再搜一次：候选角是 **base（两侧阶跃幅度）** 的峰，刀纹的峰不一定落在
    同一个角度上。实测白3 的候选 125.58°、Hc_dt 4.06，而刀纹峰在 129.38°、6.03——
    base 峰偏了 3.8°，人眼看到的那条纹其实在峰上。
    """
    best_a, best_v = float(angle_deg) % 360.0, -1.0
    for a in np.arange(-span, span + 1e-9, step):
        cur = (float(angle_deg) + float(a)) % 360.0
        hc = knurl_hc(strip, rs, cur)
        if hc > best_v:
            best_a, best_v = cur, hc
    return best_a, best_v


def form_contrast(strip, rs, angle_deg, half_deg=FORM_HALF_DEG,
                  side=FORM_SIDE_DEG, r_lo=FORM_R_LO, r_hi=FORM_R_HI):
    """焊缝中心相对两侧基线的灰度差。正 = 中心更亮 = 白焊缝。

    形态判据（1.1.48）。为什么不看极性标签：白3/白4 是白焊缝，但它们的角度
    由暗带池里的刀纹峰给出，polarity 是 dark，于是被标成「黑焊缝」——标签
    描述的是「走了哪条支路」，不是「焊缝长什么样」。

    实测（yz 语料 + 四帧白焊缝，中心 ±1.5°、两侧 ±12~22°、r 0.70~0.92）：
        黑焊缝 48 帧：-87.5 ~ -41.5（中心比两侧暗 40~87 灰度）
        白焊缝 4 帧 ：  -11.0 ~ +1.0
    间隔 28 灰度，门限取 -25 → 白焊缝余量 11.5、黑焊缝余量 16.5。
    """
    h, w = strip.shape
    deg = 360.0 / w
    rows = np.where((rs >= r_lo) & (rs <= r_hi))[0]
    if len(rows) < 10:
        return None

    def 取(a0, a1):
        c0 = int(round((a0 % 360.0) / deg)) % w
        n = max(1, int(round((a1 - a0) / deg)))
        idx = [(c0 + k) % w for k in range(n)]
        return float(np.median(strip[np.ix_(rows, idx)]))

    a = float(angle_deg) % 360.0
    中 = 取(a - half_deg, a + half_deg)
    左 = 取(a - side[1], a - side[0])
    右 = 取(a + side[0], a + side[1])
    return 中 - (左 + 右) / 2.0


def knurl_lines(strip, rs, angle_deg, half=KNURL_LINE_HALF_DEG,
                r_lo=KNURL_LINE_R_LO, r_hi=KNURL_LINE_R_HI,
                smooth_deg=KNURL_LINE_SMOOTH_DEG):
    """等间距横线组：刀纹的真实形态。返回 dict(n, cv, strong, wide) 或 None。

    现场口述：「竖直排列的、很长连续的黑色线段，按规则排列，上下间距差不多」。
    在极坐标展开图（行=半径、列=角度）里就是一叠**等间距的水平暗线**。

    算法：
      1. 取角度窗口 ±22°、半径 0.62~1.02，每列减中值去掉径向亮度
      2. 角度方向平滑 3° —— 连续横线被保留，零散斑点被压掉（这是关键的一步，
         不平滑时 124 帧里能找出 35 帧「像刀纹」，平滑后只剩真正成线的）
      3. 径向 DoG（3 行 vs 11 行）—— 只保留「细线」尺度的结构，粗台阶被滤掉
      4. 取暗线响应（-DoG 的正部），沿半径求最大值 → 一维剖面
      5. 数显著峰：条数 n、间距均值与 cv
      6. wide = 强响应在角度方向占多少列 —— 刀纹只在焊缝那一段，车削纹铺满全宽

    实测（取样带 0.83~0.96R，五帧白焊缝取最终选中的候选）：
        白   亮带 base0.590 条4 cv0.268 强30.0 宽0.18
        白2  暗带 base0.412 条4 cv0.272 强24.3 宽0.23
        白3  暗带 base0.499 条4 cv0.177 强22.8 宽0.23
        白4  亮带 base0.376 条5 cv0.082 强20.9 宽0.29
        白5  暗带 base0.421 条4 cv0.136 强22.6 宽0.27
        raw7 暗带 条3 cv0.200 强15.9 宽0.43   ← 强度与宽度同时不过
        raw8 暗带 条4 cv0.374 强14.9 宽0.42   ← 间距散、强度不够
    """
    h, w = strip.shape
    deg = 360.0 / w
    hf = half / deg
    cols = [int(round(float(angle_deg) / deg + k)) % w for k in np.arange(-hf, hf + 1, 1.0)]
    rows = np.where((rs >= r_lo) & (rs <= r_hi))[0]
    if len(rows) < 20 or len(cols) < 20:
        return None
    sub = strip[np.ix_(rows, cols)].astype(np.float32)
    sub = sub - np.median(sub, axis=0, keepdims=True)
    kx = max(3, int(round(smooth_deg / deg)) | 1)
    sm = cv2.GaussianBlur(sub, (kx, 1), 0)
    dog = cv2.GaussianBlur(sm, (1, 3), 0) - cv2.GaussianBlur(sm, (1, 11), 0)
    resp = np.clip(-dog, 0, None)               # 只取「暗线」
    prof = np.convolve(resp.max(axis=1), np.ones(3) / 3.0, mode='same')
    sd = float(prof.std()) + 1e-6
    peaks = []
    for i in range(1, len(prof) - 1):
        if prof[i] > sd and prof[i] >= prof[i - 1] and prof[i] >= prof[i + 1]:
            if peaks and i - peaks[-1] < 3:
                if prof[i] > prof[peaks[-1]]:
                    peaks[-1] = i
            else:
                peaks.append(i)
    gaps = np.diff(peaks) if len(peaks) >= 2 else np.array([])
    cv = float(np.std(gaps) / (np.mean(gaps) + 1e-6)) if len(gaps) else 9.99
    mx = float(resp.max()) + 1e-6
    return dict(n=len(peaks), cv=round(cv, 3), strong=round(float(prof.max()), 2),
                wide=round(float((resp > 0.45 * mx).any(axis=0).mean()), 3),
                gap=None if not len(gaps) else round(float(np.mean(gaps)), 2))


def knurl_ok(m):
    """线条判据的四条同时成立才算「有刀纹」。"""
    return (m is not None and m['n'] >= KNURL_LINES_MIN
            and m['cv'] <= KNURL_CV_MAX
            and m['strong'] >= KNURL_STRONG_MIN
            and m['wide'] <= KNURL_WIDE_MAX)


def band_centroid(strip, col, half, edges=None, tol=BAND_WIN_COLS, pct=BAND_FLOOR_PCT):
    """暗带质心：只用「成对阶跃成立」的半径行，按相对本行中位数的暗度加权。

    为什么不定角用综合分峰位：
        综合分是「逐带宽取最大」拼出来的，峰形与带宽切换耦合，三点抛物线
        只能消掉 0.25°/列的量化，消不掉弱对比时峰位的整体偏移。焊缝的物理
        位置就是两条反向阶跃之间那条暗带的中心，直接取质心更贴近人工标注口径。
        48 帧标注实测：中位误差 0.96°→0.43°，>1° 的帧 23→11，最大 2.71°→2.09°。
    """
    rows, cols = strip.shape
    inc, dec = edges if edges is not None else _row_edges(strip)
    win = lambda c: np.arange(c - 2, c + 3) % cols
    support = np.minimum(dec[:, win(col - half)].max(axis=1),
                         inc[:, win(col + half)].max(axis=1))
    ok = support >= max(0.35 * float(np.percentile(support, 90)), 1.0)
    if ok.sum() < 8:
        return 0.0
    span = half + tol
    patch = strip[ok][:, (col + np.arange(-span, span + 1)) % cols]
    base = np.median(patch, axis=1, keepdims=True)
    weight = np.clip(base - patch, 0, None)
    weight[weight < np.percentile(weight, pct)] = 0.0
    col_w = weight.sum(axis=0)
    if col_w.sum() <= 0:
        return 0.0
    pos = np.arange(-span, span + 1)
    return float((col_w * pos).sum() / col_w.sum())


def _trio_in(pool):
    """在按角度排好序的池里找等间隔三连，返回 (中间候选, 左间隔, 右间隔) 或 None。

    多个三连候选时取三条 rank_score 之和最大的一组（干扰越强，这组越可信）。
    """
    if len(pool) < 3:
        return None
    s = sorted(pool, key=lambda c: c['angle_deg'])
    n = len(s)
    best = None
    for i in range(n):
        a, b, c = s[i - 1], s[i], s[(i + 1) % n]
        left = (b['angle_deg'] - a['angle_deg']) % 360.0
        right = (c['angle_deg'] - b['angle_deg']) % 360.0
        if not (TRIO_LO <= left <= TRIO_HI and TRIO_LO <= right <= TRIO_HI):
            continue
        if not b['accepted']:
            continue          # 中间那条必须是合格候选
        total = a['rank_score'] + b['rank_score'] + c['rank_score']
        if best is None or total > best[0]:
            best = (total, b, left, right)
    return (best[1], best[2], best[3]) if best else None


def _merge_near(pool, near=TRIO_NEAR):
    """合并相距 < near 的近邻，保留 rank_score 高者。

    存在的理由：第 3 条干扰常常边缘弱一点，旁边 13~14° 处会挤进一个更弱的候选，
    把「干扰—焊缝—干扰」的链打断（104511、122941 就是这样漏掉三连的）。
    """
    s = sorted(pool, key=lambda c: c['angle_deg'])
    out = []
    for c in s:
        if out:
            gap = min((c['angle_deg'] - out[-1]['angle_deg']) % 360.0,
                      (out[-1]['angle_deg'] - c['angle_deg']) % 360.0)
            if gap < near:
                if c['rank_score'] > out[-1]['rank_score']:
                    out[-1] = c
                continue
        out.append(c)
    while len(out) > 2 and (out[0]['angle_deg'] - out[-1]['angle_deg']) % 360.0 < near:
        if out[0]['rank_score'] >= out[-1]['rank_score']:
            out.pop()
        else:
            out.pop(0)
    return out


def trio_pick(ordered):
    """两级三连：先用合格候选，落空再放宽到合并近邻后的池。返回 (命中, 级别)。

    二级不预先过滤 accepted —— 两端的那两条干扰常常边缘弱一点、过不了门限，
    但它们的位置有效，正是它们定义了「中间」；只有中间那条要求合格（见 _trio_in）。
    """
    hit = _trio_in([c for c in ordered if c['accepted']])
    if hit is not None:
        return hit, 'strict'
    hit = _trio_in(_merge_near(ordered))
    if hit is not None:
        return hit, 'merged'
    return None, None


def detect(strip, min_width_deg=MIN_WIDTH_DEG, max_width_deg=MAX_WIDTH_DEG,
           use_trio=True, min_score=None):
    """返回 chosen / ordered / distinct / margin / combined。

    min_score 默认取 MIN_SCORE（0.12）。只有「亮带模式」会把它设为 0：
    score 量的是边缘锐度，而白焊缝是内壁镜面高光，槽壁反光本身就是缓边，
    锐度天然塌到 0.00x（实测 144630 真值 187.02° score=0.000，base=0.59 却是全场最高）。
    用暗带模式的锐度门限去卡它，会把唯一一条真有边缘台阶的候选关在门外，
    反而让 base=0.20、本就该被 edge_too_weak 拒掉的弥散亮斑当上首选。
    base / 连续性 / 成对 / 宽度稳定性 / 歧义余量全部照常生效。
    """
    if min_score is None:
        min_score = MIN_SCORE
    cols = strip.shape[1]
    eg, ng = edge_responses(strip)
    dark = dark_curve(strip)
    row_edges = _row_edges(strip)          # 逐行边缘只算一次，供全部候选复用
    prof = np.median(strip, axis=0)        # 跨半径中位剖面，供外侧亮回因子复用
    widths = np.arange(min_width_deg, max_width_deg + 1e-6, 0.5)

    curves = {}
    for wv in widths:
        half = int(round(wv / DEG_PER_COL / 2))
        left = _shift(eg, -half)
        right = _shift(ng, half)
        curves[float(wv)] = np.minimum(left, right) * (dark / np.maximum(dark + 6.0, 1e-6))

    combined = np.max(np.stack(list(curves.values())), axis=0)
    sep = int(cols * 5.0 / 360.0)
    work = combined.copy()
    peak_cols = []
    for _ in range(6):
        i = int(work.argmax())
        if work[i] <= 0:
            break
        peak_cols.append(i)
        d = np.abs(np.arange(cols) - i)
        work[np.minimum(d, cols - d) < sep] = -1e9

    candidates = []
    for i in peak_cols:
        w_best, base_best = None, -1.0
        for wv, curve in curves.items():
            if curve[i] > base_best:
                base_best, w_best = float(curve[i]), wv
        half = max(1, int(round(w_best / DEG_PER_COL / 2)))
        info = continuity(strip, i, half)
        pm = pair_support(strip, i, half, edges=row_edges)
        cont, depth, pair = info["continuity"], info["depth"], pm["pair"]
        qt = quality_terms(strip, i, half, depth, prof=prof)
        # 综合分数：边缘强度 × 成对阶跃支持率 × 深度因子 × 外侧亮回因子
        # 旧版还除了 (1 + w_iqr)，但实测真焊缝的带宽四分位差 2.0~3.2、
        # 假候选 2.0~3.0 —— 假候选是更窄更稳的细划痕，w_iqr 反而给假候选加分。
        # 该项降级为门限 MAX_WIDTH_IQR，不再参与排序。
        # 四项均为灰度或无量纲权重，乘法后仍是灰度，可设绝对门限。
        score = base_best * pair * qt["q_depth"] * qt["q_lift"]
        # 排序分（1.1.23）：边缘证据 × 凹槽截面²。
        #   score → 两条反向阶跃有多干净（原有量，含成对支持率、深度因子、亮回因子）
        #   截面  = dark_depth × fwhm，也就是这条暗带「多深 × 多宽」；平方后让它主导
        #          排序：焊缝是端面上一整条又宽又深的凹槽，而划痕、接缝阴影、阴影
        #          边缘要么「窄而浅」，要么「宽而极浅」，截面都小一个量级。
        # 为什么不只用 score：score 本质是边缘锐度。缓焦时宽焊道两条边被抹圆、
        # 锐度掉一半，细划痕反而赢——现场 150003 真焊道 274.85°/深 49.7/宽 9.0°
        # 只得 0.260，细线 192.61°/宽 4.5° 却有 1.012，判决直接反了。
        # 亮边比 rim 只留作诊断字段：8 个现场帧里有两帧真焊缝的 rim 反而低于假候选。
        rf = rim_factor(prof, i, half)
        # 截面用「宽基线凹陷深度」，不是带内峰值深度：宽而浅的凹槽后者会低估
        # （今天 102259 的真焊缝带内深 19.7、宽基线深 60.5）。
        groove = max(rf["groove"], 0.0) * max(rf["fwhm"], MIN_FWHM_DEG)
        scratch = 1.0
        if score >= SCRATCH_SCORE and rf["rim"] < SCRATCH_RIM:
            scratch = SCRATCH_PENALTY
        # 两个独立判据，各自归一后再融合（见文件头）：
        #   base_score  = (带内深度 × 半高全宽)²          —— 几何截面
        #   groove_score= 宽基线凹陷截面^1.5 × 成对支持^1.35 —— 凹槽体积
        # 两项都是纯几何量，不含边缘锐度：score 随对焦与入射角变化，同一道焊缝
        # 换视角能差 2.2 倍（144717 0.465 / 102259 0.208），不是焊缝的物理属性。
        # 归一在循环外统一做。
        base_score = (max(depth, 0.0) * max(rf["fwhm"], MIN_FWHM_DEG)) ** 2
        groove_score = (groove ** GROOVE_EXP) * (max(pair, 0.0) ** PAIR_EXP) * scratch
        # 定角：取暗带质心，而不是综合分峰位。偏移限制在半宽内，异常时退回峰位。
        off = band_centroid(strip, i, half, edges=row_edges)
        if not (-half <= off <= half):
            off = 0.0
        sub = off
        reasons = []
        if cont < MIN_CONTINUITY:
            reasons.append("radial_support_insufficient")
        if depth <= 0:
            reasons.append("dark_band_missing")
        if pair < (MIN_PAIR_WIDE if w_best >= WIDE_DEG else MIN_PAIR):
            reasons.append("edge_pair_insufficient")
        if pm["w_iqr"] > MAX_WIDTH_IQR:
            reasons.append("width_unstable")
        if base_best < MIN_BASE:
            # 拆成两条：base 是「成对边缘的绝对幅度」，score 还乘了成对率/深度/亮回。
            # 现场看到「分数不足」时无法判断是没边、没暗带、还是只有单侧边，分开写。
            reasons.append("edge_too_weak")
        elif score < min_score:
            reasons.append("score_too_low")
        accepted = not reasons
        candidates.append(dict(
            column=i, angle_deg=((i + sub) * DEG_PER_COL) % 360.0,
            base=base_best, width_deg=float(w_best), continuity=cont,
            passed_bands=info["passed_bands"],
            dark_depth=depth, pair=pair, pair_seg=pm["pair_seg"],
            width_iqr=pm["w_iqr"], width_med=pm["w_med"], score=score,
            q_depth=qt["q_depth"], q_lift=qt["q_lift"],
            lift_n=qt["lift_n"], lift=qt["lift"],
            rim=rf["rim"], rim_factor=rf["rim_factor"], rim_ok=rf["rim_ok"],
            fwhm_deg=rf["fwhm"], base_score=base_score, groove_score=groove_score,
            # rank_score 此处是占位值，归一在候选循环外统一做（见 detect() 末尾）。
            rank_score=groove_score,
            mono=radial_mono(strip, i, half), geom_cv=geom_cv(strip, i, half),
            jitter=radial_jitter(strip, i, half), tex=band_texture(strip, i, half),
            accepted=accepted, reasons=reasons))

    # 融合（1.1.40）：三项几何量各自除以本帧候选池最大值，再按 0.75 / 1.0 / 1.0 相乘。
    #
    # rank_score = (base/base_max)^0.75 × (depth/depth_max) × (fwhm/fwhm_max)
    #
    #   base  —— 成对反向阶跃的绝对幅度（灰度）。同时要求「左右两条边都在」和
    #            「这条带够暗」，纹理的缓边、单侧阴影在这里就掉下去了。实测方向
    #            一致率 53/55，是全部候选量里最高的之一。
    #   depth —— 带内（±半宽）比槽外（≥16°）暗多少。修好基线后不再被焊缝自己的
    #            肩部污染，宽焊缝才量得出真实深度（154059：27.4 → 43.3）。
    #   fwhm  —— 半高全宽。宽焊道的「粗」由它承担；只对槽外基线量，才不会被
    #            肩部平台压小（154059：5.25 → 5.75，实测 7.2）。
    #
    # 为什么把 pair 从排序里拿掉（1.1.39 还在 groove 的 1.35 次方里）：
    #   宽焊道的一侧壁会落到配对搜索窗外，真焊缝的 pair 反而低于窄而干净的假候选
    #   ——154900 真 0.312 / 假 0.677，70cf8664 真 0.344 / 假 0.781，方向是反的。
    #   pair 只保留为门限（宽焊道 0.28、窄焊道 0.35）。
    #
    # 为什么不再用 groove_dip（线性基线残差）：
    #   它与 depth 高度相关，但只取单一谷点、对噪声敏感；depth 用逐行均值，
    #   在暗光帧上更稳。groove_dip 降级为诊断字段。
    #
    # 参数选择：base 0.5~0.75、depth 1.0~1.5、fwhm 0.5~1.25 是一整片 55/55 的平台，
    # 取平台中心的 0.75/1.0/1.0。全量 55 帧真值（含 5 帧宽焊缝/暗光帧）：
    #   排序第一名=真值 55/55（1.1.39 为 50/55），最小余量 3.4%（0a39），其余 >19%。
    base_max = max((max(c["base"], 0.0) for c in candidates), default=0.0)
    depth_max = max((max(c["dark_depth"], 0.0) for c in candidates), default=0.0)
    fwhm_max = max((max(c["fwhm_deg"], MIN_FWHM_DEG) for c in candidates), default=0.0)
    for c in candidates:
        rb = max(c["base"], 0.0) / base_max if base_max > 0 else 0.0
        rd = max(c["dark_depth"], 0.0) / depth_max if depth_max > 0 else 0.0
        rw = max(c["fwhm_deg"], MIN_FWHM_DEG) / fwhm_max if fwhm_max > 0 else 0.0
        c["rank_base"] = rb
        c["rank_depth"] = rd
        c["rank_fwhm"] = rw
        c["rank_score"] = (rb ** RANK_BASE_EXP) * rd * rw

    # 未通过门限的候选不参与「首选」竞争：旧权重下它们排不上来，换成体积分后
    # 会出现「被门限拒掉的候选压过合格候选」的情况（LAB 03/10 两帧实测）。
    ordered = sorted(candidates, key=lambda c: (0 if c["accepted"] else 1, -c["rank_score"]))
    pool = [c for c in ordered if c["accepted"]] or ordered
    distinct = []
    for c in pool:
        if not any(abs((c["angle_deg"] - p["angle_deg"] + 180) % 360 - 180) < 4
                   for p in distinct):
            distinct.append(c)
    chosen = ordered[0] if ordered else None
    margin = None
    relative_margin = None
    if len(distinct) > 1:
        s0, s1 = distinct[0]["rank_score"], distinct[1]["rank_score"]
        margin = s0 - s1
        relative_margin = margin / s0 if s0 > 0 else 0.0

    # 三连命中时改用几何约束的结果，并把 relative_margin 置空：
    # 那时「首选与次优分接近」不再是疑点——三条等间隔的几何关系比分数差更有力，
    # 若不置空，F22/F299/F716 这类帧会在 _gate_failure 里被判「候选歧义」。
    trio_hit = False
    trio_gap = None
    trio_stage = None
    if use_trio and chosen is not None:
        picked, trio_stage = trio_pick(ordered)
        if picked is not None and picked[0] is not chosen:
            chosen = picked[0]
            trio_hit = True
            trio_gap = (round(picked[1], 2), round(picked[2], 2))
            relative_margin = None
        elif picked is not None:
            # 三连选中的就是排序首选：仍然算命中，只是角度不变。
            trio_hit = True
            trio_gap = (round(picked[1], 2), round(picked[2], 2))
            relative_margin = None

    return dict(chosen=chosen, ordered=ordered, distinct=distinct,
                margin=margin, relative_margin=relative_margin,
                combined=combined, curves=curves,
                edges=(eg, ng), dark=dark,
                trio_hit=trio_hit, trio_gap=trio_gap, trio_stage=trio_stage)


def band_trapezoid(cx, cy, radius, angle_deg, width_deg, inner, outer):
    """按检出带宽画显示用梯形（两底平行），不参与测角。"""
    import math
    a = math.radians(angle_deg)
    half = math.radians(width_deg / 2.0)
    pts = []
    for r in (inner * radius, outer * radius):
        for s in (-1, 1):
            t = a + s * half
            pts.append((cx + r * math.sin(t), cy - r * math.cos(t)))
    return np.array(pts, dtype=np.float64)
