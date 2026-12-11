"""持久化算法服务。NDJSON 命令/事件；结果发布与有界后台存图独立。"""
from __future__ import annotations
import argparse
import base64
import copy
import csv
import hashlib
import json
import math
import os
from pathlib import Path
import queue
import shutil
import socket
import sys
import threading
import time
import traceback
import uuid

import cv2
import numpy as np

from runtime.paths import APP_ROOT as ROOT
from detection import main as algorithm
from detection import centering
from detection import circle_fit
from detection.seam import render_seam, SeamConfig
from control.motion import MotionConfig, CaptureTimeline, validate_config, plan_braking
from acquisition.camera import Camera, STOP_OUTPUT_NODE
from control.io_stop import (StopConfig, StopTimer, validate_stop, plan_stop,
                             block_cause, BLOCK_CAUSES)
from presentation.result_view import result_view
from presentation.image_text import draw_text_many
from storage.archive_names import new_batch, frame_name
from storage.archive_store import ArchiveStore, data_path, save_config, storage_config
from runtime.install_paths import config_root
from runtime.disk_guard import DiskGuard, settings as disk_settings


class Output:
    def __init__(self):
        self.lock = threading.Lock()

    def emit(self, event, **values):
        payload = dict(event=event, time_ns=time.perf_counter_ns(), **values)
        line = json.dumps(payload, ensure_ascii=False, allow_nan=False)
        with self.lock:
            print(line, flush=True)


class ResultServer:
    """可选 TCP JSON 结果接口；每个客户端有界队列，慢客户端不会拖住算法。"""
    def __init__(self, config, output):
        self.output = output
        self.clients = []
        self.lock = threading.Lock()
        self.socket = None
        if config['enabled']:
            self.socket = socket.socket()
            self.socket.bind((config['bind'], int(config['port'])))
            self.socket.listen(4)
            self.socket.settimeout(0.5)
            threading.Thread(target=self.accept, daemon=True).start()

    def accept(self):
        listener = self.socket
        while listener and self.socket is listener:
            try:
                client, _ = listener.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            client.settimeout(0.3)
            pending = queue.Queue(maxsize=4)
            with self.lock:
                self.clients.append(pending)
            threading.Thread(target=self.send, args=(client,pending), daemon=True).start()

    def send(self, client, pending):
        try:
            while True:
                row = pending.get()
                if row is None:
                    break
                started = time.perf_counter_ns()
                packet = dict(row, send_ns=started,
                              result_age_ms=(started-row['ready_ns'])/1e6,
                              mechanical_command_valid=False)
                motion=packet.get('motion',{})
                due=motion.get('brake_command_due_ns')
                if due is not None and motion.get('brake_status')=='PLANNED':
                    wait=(due-started)/1e6-motion['receiver_delay_ms']
                    packet['wait_ms']=wait if wait>0 else None
                    packet['mechanical_command_valid']=wait>0
                else:
                    packet['wait_ms']=None
                client.sendall((json.dumps(packet, ensure_ascii=False, allow_nan=False)+'\n').encode('utf-8'))
                self.output.emit('transmitted', id=row['id'], send_call_ms=(time.perf_counter_ns()-started)/1e6,
                                 result_age_ms=packet['result_age_ms'], note='写入 TCP，不等于机械已接收')
        except (OSError, ValueError):
            pass
        finally:
            client.close()
            with self.lock:
                if pending in self.clients:
                    self.clients.remove(pending)

    def publish(self, row):
        with self.lock:
            for pending in self.clients[:]:
                try:
                    pending.put_nowait(copy.deepcopy(row))
                except queue.Full:
                    # 过期结果不作为机械命令执行，满队列显式丢弃并报告。
                    self.output.emit('warning', message='结果客户端太慢，丢弃当前发送副本', id=row['id'])

    def close(self):
        sock, self.socket = self.socket, None
        if sock:
            sock.close()
        with self.lock:
            for pending in self.clients:
                try:
                    pending.put_nowait(None)
                except queue.Full:
                    pass


BOARD_BG = (24, 24, 26)
BOARD_PANEL = (40, 40, 43)
BOARD_GRID = (58, 58, 61)
BOARD_FRAME = (84, 84, 88)
BOARD_AXIS = (152, 152, 156)
COL_SCORE = (0, 214, 255)      # 黄：综合分数曲线
COL_CAND = (255, 60, 210)      # 洋红：候选位置
COL_EG = (0, 140, 255)         # 橙：亮→暗边缘
COL_NG = (255, 170, 60)        # 蓝：暗→亮边缘
COL_DARK = (120, 235, 130)     # 绿：角向暗带深度
COL_WIN = (205, 175, 120)      # 展开窗口标记（蓝灰，与黄色曲线明确区分）


def _ascii_width(text, scale):
    return cv2.getTextSize(text, cv2.FONT_HERSHEY_SIMPLEX, scale, 1)[0][0]


def _tick_axis(board, x0, x1, y, ticks, scale=.36, color=BOARD_AXIS):
    """角度轴：轴线 + 短刻度 + 数字。ticks 为 [(0~1 相对位置, 数字文字)]。"""
    cv2.line(board, (x0, y), (x1, y), BOARD_FRAME, 1)
    for frac, label in ticks:
        x = int(round(x0 + (x1 - x0) * frac))
        cv2.line(board, (x, y), (x, y + 5), color, 1)
        tw = _ascii_width(label, scale)
        cv2.putText(board, label, (min(max(x - tw // 2, x0 - 4), x1 - tw + 4), y + 20),
                    cv2.FONT_HERSHEY_SIMPLEX, scale, color, 1, cv2.LINE_AA)


def _panel(board, box):
    x0, y0, x1, y1 = box
    cv2.rectangle(board, (x0, y0), (x1, y1), BOARD_PANEL, -1)
    for i in range(1, 4):
        y = int(round(y1 - (y1 - y0) * i / 4.0))
        cv2.line(board, (x0, y), (x1, y), BOARD_GRID, 1)
    for frac in (.25, .5, .75):
        x = int(round(x0 + (x1 - x0) * frac))
        cv2.line(board, (x, y0), (x, y1), BOARD_GRID, 1)
    cv2.rectangle(board, (x0, y0), (x1, y1), BOARD_FRAME, 1)


def _curve_points(box, values, vmax, dy=0.0):
    x0, y0, x1, y1 = box
    a = np.asarray(values, dtype=np.float32)
    xs = np.linspace(x0, x1, a.size)
    ys = (y1 - 2) - np.clip(a / vmax, 0, 1) * (y1 - 2 - (y0 + 3)) + dy
    return np.stack([xs, ys], 1).astype(np.int32)


def _plot(board, box, values, color, thickness=1, vmax=None):
    x0, y0, x1, y1 = box
    a = np.asarray(values, dtype=np.float32)
    if a.size < 2:
        return
    # 顶部留 12% 余量：否则最高峰会顶到边框被看成「截平」。
    top = float(vmax) if vmax else max(float(a.max()) * 1.12, 1e-6)
    cv2.polylines(board, [_curve_points(box, values, top)], False, color,
                  thickness, cv2.LINE_AA)


def _plot_multi(board, box, series):
    """多条曲线画在同一面板：每条先画到独立蒙版，再按覆盖度混色合成。

    两条线各偏移约 1 px：零值长区间不会完全重合，两条都看得见；
    真交叉处按比例混色，而不是「后画的把先画的整段盖掉」。
    不用虚线 —— 虚线在零值长区间上看起来像「断连」，容易被当故障。
    """
    arrays = [np.asarray(v, dtype=np.float32) for v, _ in series]
    if any(a.size < 2 for a in arrays):
        return
    vmax = max(float(max(a.max() for a in arrays)) * 1.12, 1e-6)
    n = len(series)
    acc = np.zeros(board.shape, np.float32)
    cover = np.zeros(board.shape[:2], np.float32)
    for k, (values, color) in enumerate(series):
        mask = np.zeros(board.shape[:2], np.uint8)
        dy = (k - (n - 1) / 2.0) * 1.6
        cv2.polylines(mask, [_curve_points(box, values, vmax, dy)], False, 255, 1, cv2.LINE_AA)
        a = mask.astype(np.float32) / 255.0
        acc += a[..., None] * np.array(color, np.float32)
        cover += a
    hit = cover > 0.02
    if not hit.any():
        return
    board[hit] = np.clip(acc[hit] / cover[hit][:, None], 0, 255).astype(np.uint8)


def _candidate_rail(board, box, cands, texts):
    """候选标记轨：只在面板上方的独立轨道里打旗标，刻度精确落在角度位置，
    曲线区一条线都不画 —— 这样候选与峰位对齐，又不会因线宽/颜色盖住曲线。

    标签左边缘贴住自己的旗标向右排，两个候选太近时错到第二行并画引线，
    因此「哪根旗标对应哪个标签」永远一对一，不靠颜色也不靠线宽区分。
    """
    rx0, _, rx1, _ = box
    top, bottom = 34, 78
    cv2.rectangle(board, (rx0, top), (rx1, bottom), BOARD_PANEL, -1)
    cv2.line(board, (rx0, bottom), (rx1, bottom), BOARD_FRAME, 1)
    rows = [(40, 56), (60, 76)]
    occupied = {0: [], 1: []}
    placed = []
    for i, p in enumerate(cands):
        x = int(round(rx0 + (rx1 - rx0) * (p['angle_deg'] % 360.0) / 360.0))
        # 排序分与实际名次对应；基是排序分的第一项，标签里一起给，
        # 现场看到「#2 排分更高却被 #1 压住」时能立刻核对基/深/宽的差异。
        label = (f"#{p['rank']}  {p['angle_deg']:.1f}°  "
                 f"排={p.get('selection_score', p['score']):.3f}  "
                 f"基={p.get('base', 0):.2f}")
        width = int(len(label) * 7.8) + 10       # 估宽只用于留白，文字由 GDI 精确绘制
        left = min(x + 3, rx1 - width - 2)
        row = 0
        for r in (0, 1):
            if all(left > pr + 4 or left + width < pl - 4 for (pl, pr) in occupied[r]):
                row = r
                break
        occupied[row].append((left, left + width))
        placed.append((i, p, x, left, width, row, label))
        # 先画旗标（贯穿整条轨），再画标签把它压在下面，交叉处只有一条线。
        cv2.line(board, (x, top + 2), (x, bottom - 1),
                 COL_CAND if i == 0 else (168, 150, 200), 2 if i == 0 else 1, cv2.LINE_AA)

    for i, p, x, left, width, row, label in placed:
        y0, y1 = rows[row]
        cv2.rectangle(board, (left, y0), (left + width, y1), BOARD_BG, -1)
        cv2.rectangle(board, (left, y0), (left + width, y1), BOARD_FRAME, 1)
        texts.append((label, (left + 4, y1 - 3),
                      COL_CAND if i == 0 else (196, 156, 208), 12))


def _cand_ticks(board, box, cands):
    """在面板顶边画 6 px 小刻度，把上方候选轨的位置引到每条曲线上（不碰曲线）。"""
    rx0, y0, rx1, _ = box
    for i, p in enumerate(cands):
        x = int(round(rx0 + (rx1 - rx0) * (p['angle_deg'] % 360.0) / 360.0))
        cv2.line(board, (x, y0 + 1), (x, y0 + 6), COL_CAND if i == 0 else (150, 130, 190),
                 1, cv2.LINE_AA)


def evidence_board(result, debug):
    """焊缝证据板：展开条带 + 边缘响应曲线 + 候选三项依据 + 前三候选。

    1.1.40 起左列同时写出排序分的三个分量（基/深/宽），现场可自行复算名次；
    「锐度」「成对」标注为门限项，不再暗示它们决定排名。
    返回 BGR 图像（ndarray）；无可用数据时返回 None，由调用方决定占位图。
    """
    sd = debug.get('seam') or {}
    if 'strip' not in sd:
        return None
    strip = sd['strip']
    rows, cols = strip.shape
    width, height = 1320, 730
    board = np.full((height, width, 3), BOARD_BG, np.uint8)
    texts = []      # 中文字统一一次 GDI 会话写完，避免每行都拷整幅图

    lx0, lx1 = 16, 348                    # 左列（条带 + 数值）
    rx0, rx1 = 372, width - 16            # 右列（三条曲线）
    ch = sd.get('chosen')
    center_col = ch['column'] if ch else 0
    center_deg = float(ch['angle_deg']) if ch else 0.0
    span = cols * 40 // 360
    half_deg = span * 360.0 / cols
    # 候选列表：老结果没有 candidates 字段时用峰值表兜底，保证标记轨与缩略图不空。
    cands = list(result.get('candidates') or [])[:3]
    if not cands:
        cands = [dict(rank=i + 1, angle_deg=round(p[0] * 360.0 / cols, 3), score=round(p[1], 5))
                 for i, p in enumerate((sd.get('peaks') or [])[:3])]

    # ---- 左列：展开条带 + 角度轴 ----
    idxs = (center_col + np.arange(-span, span + 1)) % cols
    raw = np.clip(strip[:, idxs], 0, 255).astype(np.uint8)
    board[40:220, lx0:lx1] = cv2.cvtColor(
        cv2.resize(raw, (lx1 - lx0, 180), interpolation=cv2.INTER_AREA), cv2.COLOR_GRAY2BGR)
    cv2.rectangle(board, (lx0, 40), (lx1, 220), BOARD_FRAME, 1)
    texts.append(('展开条带 左右各 40°' + ('（亮带取反显示）'
                                          if result.get('seam_polarity') == 'bright' else ''),
                  (lx0, 30), (235, 235, 235), 15))
    ticks = [(.5 + k / (2 * half_deg), f'{(center_deg + k) % 360:.0f}')
             for k in range(-40, 41, 20)]
    _tick_axis(board, lx0, lx1, 225, ticks)
    cv2.line(board, ((lx0 + lx1) // 2, 220), ((lx0 + lx1) // 2, 225), (0, 230, 120), 2)
    texts.append(('角度（向上 0°，顺时针）', (lx0, 268), BOARD_AXIS, 12))

    # ---- 左列：数值 ----
    if ch:
        rel = sd.get('relative_margin')
        # 「分数」是边缘锐度，「排序分」才是决定名次的量。两个都写出来，
        # 否则现场看到「分数 0.771 对 0.397」却读到「次优差 0.022」，会以为软件算错。
        # 形态与刀纹（1.1.47）单列一行：现场第一眼要能分出这根是白焊缝还是黑焊缝，
        # Hc_dt 与门限写在一起，判据落在哪儿一目了然。
        form = result.get('seam_form') or ('白焊缝' if result.get('seam_polarity') == 'bright'
                                           else '黑焊缝')
        hc = result.get('seam_knurl_hc')
        gate = result.get('seam_knurl_gate')
        # 最终角由刀纹峰给出时，候选表这一列仍是暗带池的排名，两者差几十度（白4：54.39 vs 119.38）。
        # 不标注现场会认定软件算错，所以第一行直接写「已按刀纹峰定位」。
        改判 = result.get('seam_angle_source') == 'KNURL_PEAK'
        角标 = (f"焊缝 {ch['angle_deg']:.2f}°" if not 改判
                else f"焊缝 {float(result.get('seam_angle_deg') or 0):.2f}°（刀纹峰，候选 {ch['angle_deg']:.2f}°）")
        texts += [(角标, (lx0, 296), (0, 235, 90), 17),
                  # 排序分的三项写全：现场要能自己复算「为什么它第一」（1.1.40 起
                  # rank = 基^0.75 × 深 × 宽，三项都是帧内归一化后的相对值）。
                  (f"排序分{ch.get('rank_score', 0):.3f}  基{ch['base']:.2f} "
                   f"深{ch['dark_depth']:.0f} 宽{ch.get('fwhm_deg', 0):.1f}",
                   (lx0, 320), (225, 225, 228), 13),
                  (f"锐度{ch['score']:.3f} 成对{ch['pair']:.2f} 带宽{ch['width_deg']:.1f}°"
                   f"（门限项，不排名）",
                   (lx0, 344), (186, 188, 192), 13),
                  (f"形态 {form}   刀纹 Hc_dt " + ('—' if hc is None else f'{float(hc):.2f}')
                   + ('' if gate is None else f"（门限 {float(gate):.2f}）"),
                   (lx0, 368), (110, 220, 255), 13),
                  (f"质心摆动 {ch.get('jitter', 0):.2f}°   纹理 {ch.get('tex', 0):.4f}（仅诊断，不参与判决）",
                   (lx0, 392), (146, 166, 188), 13),
                  (f"次优差 " + ('-' if rel is None else f'{rel:.3f}') + "（按排序分，门限 0.025）",
                   (lx0, 416), (186, 188, 192), 14)]
    cv2.line(board, (lx0, 434), (lx1, 434), (66, 66, 70), 1)

    # ---- 左列：前三候选条带 ----
    texts.append(('前三候选（各自 ±15°）', (lx0, 446), (200, 200, 204), 13))
    for i, p in enumerate(cands):
        top = 478 + i * 76
        idx = round(p['angle_deg'] * cols / 360.0)
        sel = (idx + np.arange(-60, 61)) % cols
        seg = np.clip(strip[:, sel], 0, 255).astype(np.uint8)
        board[top:top + 56, lx0:lx1] = cv2.cvtColor(
            cv2.resize(seg, (lx1 - lx0, 56), interpolation=cv2.INTER_AREA), cv2.COLOR_GRAY2BGR)
        cv2.rectangle(board, (lx0, top), (lx1, top + 56), BOARD_FRAME, 1)
        texts.append((f"#{p['rank']} {p['angle_deg']:.2f}°  排{p.get('selection_score', p['score']):.3f} "
                      f"基{p.get('base', 0):.2f} 深{p.get('dark_depth', 0):.0f} "
                      f"宽{p.get('band_fwhm_deg', 0):.1f}",
                      (lx0 + 2, top - 5), (0, 235, 90) if i == 0 else COL_CAND, 12))

    if not cands:
        texts.append(('本帧无候选记录', (lx0, 470), (150, 152, 156), 14))

    # ---- 右列：候选标记轨（与下方三条曲线共用同一横轴） ----
    _candidate_rail(board, (rx0, 36, rx1, 78), cands, texts)

    # ---- 右列：综合分数曲线 ----
    box_a = (rx0, 84, rx1, 244)
    s0, s1 = (center_deg - half_deg) % 360.0, (center_deg + half_deg) % 360.0
    texts.append((f'各角度最强边缘响应（黄，诊断用；排序分按候选分别算）'
                  f'　顶栏＝展开窗口 {s0:.1f}°～{s1:.1f}°',
                  (rx0, 30), COL_SCORE, 15))
    _panel(board, box_a)
    _cand_ticks(board, box_a, cands)
    if ch:
        segs = [(center_deg - half_deg, center_deg + half_deg)]
        if center_deg - half_deg < 0:
            segs = [(center_deg - half_deg + 360, 360), (0, center_deg + half_deg)]
        elif center_deg + half_deg > 360:
            segs = [(center_deg - half_deg, 360), (0, center_deg + half_deg - 360)]
        for a0, a1 in segs:
            xa = int(round(rx0 + (rx1 - rx0) * a0 / 360.0))
            xb = int(round(rx1 - 1 if a1 >= 360 else rx0 + (rx1 - rx0) * a1 / 360.0))
            cv2.rectangle(board, (xa, box_a[1] + 1), (xb, box_a[1] + 4), COL_WIN, -1)

    combined = sd.get('combined')
    if combined is not None and len(combined):
        _plot(board, box_a, combined, COL_SCORE)
    _tick_axis(board, rx0, rx1, 248,
               [(i / 8.0, f'{i * 45}') for i in range(9)])

    # ---- 右列：边缘响应 ----
    box_b = (rx0, 292, rx1, 452)
    texts.append(('边缘响应（橙＝亮→暗　蓝＝暗→亮，交叉处混色）', (rx0, 282), (214, 214, 218), 15))
    _panel(board, box_b)
    _cand_ticks(board, box_b, cands)
    edges = sd.get('edges')
    if edges is not None:
        eg, ng = edges
        # 两条曲线共用同一刻度（否则峰高不可比），交叉处混色而不互相覆盖。
        _plot_multi(board, box_b, [(ng, COL_NG), (eg, COL_EG)])
    _tick_axis(board, rx0, rx1, 456,
               [(i / 8.0, f'{i * 45}') for i in range(9)])

    # ---- 右列：角向暗带深度 ----
    box_c = (rx0, 500, rx1, 660)
    texts.append(('角向暗带深度（绿，越暗越深）', (rx0, 490), COL_DARK, 15))
    _panel(board, box_c)
    _cand_ticks(board, box_c, cands)
    if sd.get('dark') is not None:
        _plot(board, box_c, sd['dark'], COL_DARK)
    _tick_axis(board, rx0, rx1, 664,
               [(i / 8.0, f'{i * 45}') for i in range(9)])

    # ---- 底部结论条：一眼看出这一帧到底判成了什么、卡在哪 ----
    cv2.line(board, (lx0, 676), (rx1, 676), (66, 66, 70), 1)
    gate_cn = dict(evidence='证据不足', continuity='径向不连续', pair='仅单侧边缘',
                   width='角宽不稳', ambiguous='候选歧义')
    status = result.get('seam_status')
    low = bool(result.get('seam_low_confidence'))
    if status in ('LOCATED', 'MATCHED') and not low:
        msg, tcol = '主判定通过', (0, 235, 120)
    elif status in ('LOCATED', 'MATCHED') and low:
        gate = gate_cn.get(result.get('seam_recheck_gate') or '', '门限未过')
        votes = str(result.get('seam_recheck_votes') or '')
        agreed = votes.split('/')[0] if '/' in votes else votes
        msg = (f"复核通过：主判定卡在「{gate}」，{agreed} 组带参数仍首选此角度，"
               f"角度散差 {float(result.get('seam_recheck_spread_deg') or 0):.2f}°"
               f"　→ 可继续生产，建议抽查")
        tcol = (0, 210, 245)
    else:
        err = (result.get('error') or '').strip()
        msg = '未出角度：' + (err if err else '焊缝未定位')
        tcol = (60, 140, 255)
    texts.append((msg[:110], (lx0, 708), tcol, 14))

    draw_text_many(board, texts)
    return board

class FrameTooDark(ValueError):
    """整帧几乎全黑：光源没亮、镜头被挡、或曝光没落在光源窗口。

    单独成一类，是为了让日志/案例写「光源/遮挡」而不是误导人的
    「外圆亮→暗阶跃射线不足」——后者听起来像算法参数问题。
    """

    def __init__(self, stats):
        self.stats = stats
        super().__init__(
            '画面全黑：光源未点亮或镜头被遮挡（p99=%d，最亮 %d，均值 %.2f，阈值 p99<%d）'
            % (stats['p99'], stats['peak'], stats['mean'], stats['limit']))

    def advice(self):
        return ('查光源电源/驱动/PLC给光那一路；确认镜头没被遮挡；'
                '曝光 %s us 时整帧读出约 166 ms，光源必须全程点亮' % self.stats.get('exposure_us', '?'))


class Engine:
    def __init__(self, root=ROOT):
        self.root = config_root(root)
        self.output = Output()
        self.config = self.read_config()
        self.camera = Camera()
        self.circle_config = algorithm.CircleFitConfig()
        self.clock_id = 'host-qpc:'+uuid.uuid4().hex
        self.archive_qpc_origin_ns = time.perf_counter_ns()
        self.archive_wall_origin_ns = time.time_ns()
        self.batch_lock = threading.Lock()
        self.command_seq = 0
        self.io_batch = None
        self.jobs = queue.Queue(maxsize=4)
        self.archive_store = ArchiveStore(self.output)
        self.archive = threading.Thread(target=self.archive_loop, daemon=False)
        # 一个日期一个目录：现场按天找人，不用在几十个「某时某分」里翻。
        # 每次启动的差异放进「启动记录\HHMMSS.json」，顶层各文件按天累计。
        self.run_dir = self.data_root() / time.strftime('%Y%m%d')
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self.network = ResultServer(self.config['result_tcp'], self.output)
        self.archive.start()
        self.disk_guard = DiskGuard(self)
        self.disk_guard.start()
        self.live_stop = threading.Event()
        self.live_latest_lock = threading.Lock()
        self.live_latest = None
        self.live_frame_event = threading.Event()
        self.live_capture_thread = None
        self.live_process_thread = None
        self.live_last_processed = None
        # 实时取流里由算法线程（1fps）刷新的圆心，供取流线程（5fps）复用来量内壁亮度。
        # 调光源是连续动作，1fps 的数值跟不上手，5fps 才能边调边看。
        self.live_circle = None
        # 兜底圆心：对中还没调好时精确拟合会失败，取流线程用粗定位自己算一个。
        # 粗定位 165 ms，只在没有精确圆心时每 5 秒重算一次，摊到 5fps 上可以忽略。
        self.live_circle_fallback = None
        self.live_circle_fallback_at = 0.0
        # 单帧算不出外圆不是取流故障（过曝/遮挡都会），限频上报，避免每秒刷一条。
        self.live_last_error_at = 0.0
        # 上一根检测成功的管半径，用于粗定位落到背景亮窗时的退路。
        self.last_good_radius = None
        self.io_abort = threading.Event()
        self.io_thread = None
        # 定位失败后刹车锁定中：期间保持 Line1，不响应触发，等人工复位。
        self.io_locked = False
        # 本周期结束后需要转「锁定等人工」（B 类计划被拒，manual 模式）。
        self.io_locked_after_cycle = False
        # B 类锁定时要写进 io_locked 的原因，否则报警只说「已锁定」不说为什么。
        self._pending_lock_reason = ''
        self._last_plan = None
        self._cycle_events = []
        self._stop_counts = dict(planned=0, fault=0, late=0, readback_bad=0, blocked=0,
                                 recheck=0)
        self._block_counts = {}
        self.io_log_lock = threading.Lock()
        self.stop_timer = StopTimer(self.write_output, self.emit_io)
        identity = dict(pid=os.getpid(), started_at=time.strftime('%Y-%m-%d %H:%M:%S'),
                        seam_mode=SeamConfig(**self.config.get('seam', {})).mode,
                        service_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                        config=copy.deepcopy(self.config))
        self._startup_identity = identity
        self.write_startup_identity(identity)

    def read_config(self):
        config = json.loads((self.root/'config.json').read_text(encoding='utf-8-sig'))
        config.setdefault('save_images', bool(config.get('save_raw') or config.get('debug_enabled')))
        if type(config['save_images']) is not bool:
            raise ValueError('save_images必须为布尔值')
        config['save_raw'] = True
        config.setdefault('io_stop', {})
        validate_stop(StopConfig(**config['io_stop']))
        config.setdefault('seam', {})
        if SeamConfig(**config['seam']).mode not in ('coarse', 'fine'):
            raise ValueError('焊缝模式必须为 coarse 或 fine')
        config['maintenance'] = disk_settings(config)
        return config

    def set_image_saving(self, enabled):
        """只热更新存图标志，不停止采集、重连相机或改动停车状态。"""
        if type(enabled) is not bool:
            raise ValueError('存图开关必须为布尔值')
        updated = copy.deepcopy(self.config)
        updated['save_images'] = enabled
        save_config(self.root, updated)
        self.config = updated
        self.output.emit('image_saving_changed', enabled=enabled,
                         save_raw=updated['save_raw'], debug_enabled=updated['debug_enabled'],
                         message='存图已开启，后续帧按保存选项存图' if enabled else '存图已关闭，预览和结果记录仍保留')

    def set_archive_settings(self, path, debug):
        target = data_path(self.root, path)
        changed = target != self.data_root()
        if changed and (self.io_is_running() or self.live_is_running() or not self.stop_timer.done.is_set()):
            raise RuntimeError('请先停止触发联动或实时取流，再更改存图路径；当前路径保持不变')
        updated, target = storage_config(self.root, self.config, path, debug)
        if changed:
            self.jobs.join()
            run = target/time.strftime('%Y%m%d')
            run.mkdir(parents=True, exist_ok=True)
        save_config(self.root, updated)
        self.config = updated
        if changed:
            self.run_dir = run
        self.output.emit('archive_settings_changed', data_dir=updated['data_dir'],
                         run_dir=str(self.run_dir), root=str(target), debug_enabled=debug,
                         save_raw=True, message='存图设置已生效；相机连接和停车输出保持原状态')

    def set_seam_judge(self, knurl_hc):
        """只热更新刀纹门限，不停止采集、不重连相机、不动停车状态。

        为什么单独一条命令而不走 configure：现场调这个值是在「白焊缝偶尔判错」
        的时候，频繁断相机会让产线停摆。改的是同一份 config.json 的 seam 节点，
        下次启动照旧生效。
        """
        try:
            value = float(knurl_hc)
        except (TypeError, ValueError):
            raise ValueError('刀纹门限必须是数字') from None
        if not 1.0 <= value <= 10.0:
            raise ValueError('刀纹门限应在 1.0~10.0 之间（实测白焊缝 3.03~6.03，黑焊缝候选最高 2.80）')
        value = round(value, 2)
        updated = copy.deepcopy(self.config)
        updated.setdefault('seam', {})['bright_knurl_hc'] = value
        SeamConfig(**updated['seam'])          # 字段名写错就当场报错，别等下一帧
        save_config(self.root, updated)
        self.config = updated
        self.output.emit('seam_judge_changed', bright_knurl_hc=value,
                         message=f'刀纹门限已改为 {value:.2f}；下一帧起生效，相机与停车输出保持原状态')
        return value

    def begin_batch(self, operation, count=None):
        # 1.1.54：跨天必须切目录。run_dir 原本只在启动时定一次，而 DiskGuard 用
        # 「path == current」把当前目录排除在清理范围外。程序连续运行跨过午夜后，
        # 之后所有批次仍写进启动那天，那个目录就永远是 current，磁盘写满也不会被清。
        # 放在 batch_lock 里判断，切完再发事件（事件里要读新的 run_dir）。
        rolled = None
        with self.batch_lock:
            today = self.data_root() / time.strftime('%Y%m%d')
            if today != self.run_dir:
                today.mkdir(parents=True, exist_ok=True)
                self.run_dir = today
                rolled = today
            self.command_seq += 1
            wall_ns = self.archive_wall_origin_ns + time.perf_counter_ns() - self.archive_qpc_origin_ns
            batch = new_batch(self.command_seq, self.run_dir, operation, count, wall_ns)
        if rolled is not None:
            self.output.emit('run_dir_rolled', run_dir=str(rolled),
                             data_dir=self.config['data_dir'],
                             message='已跨天，数据目录切换到 ' + rolled.name)
        self.output.emit('batch_started', **{k:v for k,v in batch.items() if k!='frame_count'})
        return batch

    def write_startup_identity(self, identity):
        """顶层 startup.json 保留「最新一次」的配置快照（下游工具都读这里）；
        每次启动另存一份到「启动记录\\HHMMSS.json」，同一天多次启动不互相覆盖。"""
        text = json.dumps(identity, ensure_ascii=False, indent=2)
        (self.run_dir/'startup.json').write_text(text, encoding='utf-8')
        log_dir = self.run_dir/'启动记录'
        log_dir.mkdir(parents=True, exist_ok=True)
        (log_dir/(time.strftime('%H%M%S')+'.json')).write_text(text, encoding='utf-8')

    def emit_io(self, event, **values):
        if event == 'io_error':
            self.io_abort.set()
        self.output.emit(event, **values)
        record = dict(event=event, host_ns=time.perf_counter_ns(), clock_id=self.clock_id, **values)
        if event == 'io_planned':
            self._last_plan = dict(values)
        # 本周期事件留一份在内存：定位失败时直接倒进「异常案例」目录，
        # 这样那一个目录拿出去就是完整证据，不用再去翻 763 KB 的全局日志。
        if event == 'io_triggered':
            self._cycle_events = []
        if len(self._cycle_events) < 400:
            self._cycle_events.append(record)
        with self.io_log_lock:
            with (self.run_dir/'io_events.jsonl').open('a', encoding='utf-8') as file:
                file.write(json.dumps(record, ensure_ascii=False, allow_nan=False)+'\n')
            # 每根一行写进「停车核对.csv」：现场说停错位置时，先看这张表就能定位偏在哪一步。
            if event == 'io_stopped':
                self._append_stop_ledger(values)

    def _append_stop_ledger(self, stop):
        """一个周期一行：成像角、计划等待、预测停点、补偿、迟到、读回、卷帘偏差、结论。"""
        plan = getattr(self, '_last_plan', None) or {}
        if stop.get('fault_stop') or stop.get('block_code'):
            # 故障急停没有计划，别把上一根的计划值抄进这一行。
            plan = {}
        motion = self.config.get('motion') or {}
        omega = float(motion.get('workpiece_angular_velocity_deg_s') or 0.0)
        deg_per_ms = abs(omega)/1000.0
        control = StopConfig(**self.config['io_stop'])
        late = stop.get('schedule_late_ms')
        late_deg = None if late is None else abs(late)*deg_per_ms
        code = stop.get('block_code')
        braked = stop.get('brake_written', True)
        if code:
            # B 类：焊缝测到了，但停车计划被拒；刹车补没补看 fault_brake。
            kind = '计划被拒急停' if braked else '计划被拒·未刹车'
            verdict = (f'计划被拒（{code}）：{stop.get("block_reason") or stop.get("reason") or "未记录"}'
                       + (' → 非计划急停，停点不受控' if braked
                          else ' → 未发刹车，工件继续转（等PLC超时）'))
        elif stop.get('fault_stop'):
            kind = '故障急停' if braked else '故障·未刹车'
            verdict = ('定位失败→非计划急停，停点不受控（该根角度未测，需人工确认）' if braked
                       else '定位失败→未发刹车，工件继续转（等PLC超时；该根未停准）')
        else:
            kind = '计划停车'
            if late is None:
                verdict = '无迟到记录'
            elif late > control.max_schedule_late_ms:
                # 迟到只会把停点往同一侧推；方向由转速符号决定，别写死「多转」。
                side = '角度更小' if omega < 0 else '角度更大'
                verdict = f'迟到 {late:.1f} ms → 停点偏 {late_deg:.1f}°（{side}）'
            else:
                verdict = f'按计划执行（迟到 {late:.1f} ms ≈ {late_deg:.1f}°）'
        row = [
            stop.get('frame_num') or plan.get('frame_num') or '',
            time.strftime('%H:%M:%S'),
            kind,
            '' if plan.get('angle_at_result_deg') is None else f"{plan['angle_at_result_deg']:.2f}",
            '' if plan.get('target_deg') is None else f"{plan['target_deg']:.1f}",
            '' if plan.get('wait_s') is None else f"{plan['wait_s']*1000:.0f}",
            '' if plan.get('predicted_stop_deg') is None else f"{plan['predicted_stop_deg']:.2f}",
            '' if plan.get('stop_shift_deg') is None else f"{plan['stop_shift_deg']:+.2f}",
            '' if late is None else f"{late:.1f}",
            '' if late_deg is None else f"{late_deg:.1f}",
            str(stop.get('output_readback')),
            stop.get('action') or '',
            '' if plan.get('timing_angle_uncertainty_deg') is None else f"{plan['timing_angle_uncertainty_deg']:.2f}",
            '' if plan.get('rolling_shutter_deg') is None else f"{plan['rolling_shutter_deg']:+.2f}",
            verdict,
        ]
        path = self.run_dir/'停车核对.csv'
        new = not path.exists()
        # 不能用 utf-8-sig 打开追加流：每次 open 都会再写一个 BOM 到行中间。
        # 只在新建文件时手写一次 BOM，让 Excel 直接双击不乱码。
        with path.open('a', encoding='utf-8', newline='') as file:
            writer = csv.writer(file)
            if new:
                file.write('\ufeff')
                writer.writerow(['帧号', '时刻', '类型', '成像角度°', '目标角°', '计划等待ms',
                                 '预测停点°', '补偿角°', '迟到ms', '迟到折算°',
                                 'Line1读回', '动作', '角度不确定度°', '卷帘偏差°', '结论'])
            writer.writerow(row)
        # 计数只用于运行摘要；单根失败/迟到都不改行为。
        if kind.startswith('计划被拒'):
            self._stop_counts['blocked'] += 1
            self._block_counts[code] = self._block_counts.get(code, 0) + 1
        elif kind.startswith('故障'):
            self._stop_counts['fault'] += 1
        else:
            self._stop_counts['planned'] += 1
            if late is not None and late > control.max_schedule_late_ms:
                self._stop_counts['late'] += 1
        if stop.get('output_readback') is False:
            self._stop_counts['readback_bad'] += 1
        self._write_run_summary()

    def _write_run_summary(self):
        """运行目录顶层放一份人看的摘要：先看它，再决定要不要发某个案例目录。"""
        startup = self._startup_identity or {}
        motion = self.config.get('motion') or {}
        control = StopConfig(**self.config['io_stop'])
        cases = []
        case_root = self.run_dir/'异常案例'
        if case_root.is_dir():
            cases = sorted(p.name for p in case_root.iterdir() if p.is_dir())
        counts = self._stop_counts
        starts = []
        log_root = self.run_dir/'启动记录'
        if log_root.is_dir():
            starts = sorted(p.stem for p in log_root.glob('*.json'))
        lines = [
            '钢管焊缝检测 · 运行摘要',
            '=' * 46,
            f"日期目录      {self.run_dir.name}（同日多次启动共用，下面的统计只算本次启动）",
            f"本次启动      {startup.get('started_at', '?')}",
            f"当天启动次数  {len(starts) or 1}"
            + (f"（{starts[0]} ~ {starts[-1]}，明细在 启动记录\\）" if starts else ''),
            f"软件版本      {self._app_version() or '未知'}",
            f"引擎指纹      {str(startup.get('service_sha256'))[:16]}",
            f"识别模式      {startup.get('seam_mode', '?')}",
            '',
            '运行参数（本次启动时的快照，事后改配置不影响这里）',
            f"  工件角速度  {motion.get('workpiece_angular_velocity_deg_s')} °/s",
            f"  目标角      {motion.get('target_angle_deg')} °",
            f"  补偿        stop_shift_ms={control.stop_shift_ms}"
            f"（≈{(motion.get('workpiece_angular_velocity_deg_s') or 0)*control.stop_shift_ms/1000:+.2f}°）",
            f"  角度容差    stop_tolerance_deg={motion.get('stop_tolerance_deg')}",
            f"  迟到上限    max_schedule_late_ms={control.max_schedule_late_ms}",
            f"  故障模式    {control.fault_mode}"
            + ('（Line2 故障位输出）' if control.fault_output else '（无故障位）'),
            f"  故障刹车    {'急刹（fault_brake=true）' if control.fault_brake else '不写Line1，只报警（PLC超时兜底）'}",
            '',
            '本次统计',
            f"  计划停车    {counts['planned']} 次",
            f"  故障        {counts['fault']} 次（定位失败，未生成计划）",
            f"  计划被拒    {counts['blocked']} 次"
            + ('（按 fault_on_blocked 计入故障处理）' if control.fault_on_blocked else '（fault_on_blocked=false）'),
            f"  迟到超限    {counts['late']} 次",
            f"  读回不一致  {counts['readback_bad']} 次",
            f"  复核出角度  {counts.get('recheck', 0)} 次"
            "（主判定门限未过、带参数复核确认，已正常生成计划，建议抽查）",
            '',
            f"异常案例    {len(cases)} 个（目录 异常案例\\）",
        ]
        if self._block_counts:
            block_lines = ['  被拒原因（看这一段就知道卡在哪一步）：']
            for code, times in sorted(self._block_counts.items(), key=lambda kv: -kv[1]):
                block_lines.append(f"    {code:<24}{times:>3} 次  {block_cause(code)[0]}")
            at = len(lines) - 2
            lines[at:at] = block_lines
        for name in cases[-8:]:
            lines.append(f'    {name}')
        if not cases:
            lines.append('    （无）')
        lines += [
            '',
            '怎么用',
            '  1) 先看 停车核对.csv：每根一行，按「类型」和「结论」分流病因。',
            '  2) 定位失败的那几根，直接压缩 异常案例\\<目录名> 整个文件夹发回，',
            '     里面有原图、异常栈、当根的全部 IO 事件和当时的配置快照。',
            '  3) 计划停车但位置不对的那根：记下 CSV 里的「帧号」，运行',
            r'     python\python.exe export_case.py <本次运行目录> --frame <帧号>',
            '     会在桌面生成一个 zip，同样可以直接发回。',
        ]
        try:
            (self.run_dir/'运行摘要.txt').write_text('\n'.join(lines)+'\n', encoding='utf-8')
        except Exception:
            pass

    def _app_version(self):
        try:
            return json.loads((ROOT/'manifest.json').read_text(encoding='utf-8')).get('version')
        except Exception:
            return None

    def write_output(self, value, action='output_write', frame_num=None):
        """所有显式Line1保持值请求均留下请求、读回或失败记录。"""
        write_id = uuid.uuid4().hex[:12]
        frame = {} if frame_num is None else dict(frame_num=frame_num)
        self.emit_io('io_write_requested', write_id=write_id, action=action, output_node=STOP_OUTPUT_NODE,
                     requested_output_value=value,
                     message=f'请求Line1 {STOP_OUTPUT_NODE}={value}；实际电压未测量', **frame)
        try:
            result = self.camera.write_stop_value(value)
        except Exception as exc:
            self.emit_io('io_write_failed', write_id=write_id, action=action, output_node=STOP_OUTPUT_NODE,
                         requested_output_value=value, message=str(exc), **frame)
            raise
        result['write_id'] = write_id
        result['action'] = action
        result.update(frame)
        self.emit_io('io_write_readback', **result,
                     message=f"Line1 SDK读回 {result['output_readback']}；实际电压未测量")
        return result

    def io_is_running(self):
        return self.io_thread is not None and self.io_thread.is_alive()

    def start_io(self):
        if self.io_is_running() or self.live_is_running():
            raise RuntimeError('采集已经运行，请先停止')
        if self.camera.trigger_source != 'Line0' or not self.camera.grabbing:
            raise RuntimeError('请先连接Line0上升沿触发相机')
        control = StopConfig(**self.config['io_stop'])
        validate_stop(control)
        if not self.stop_timer.done.is_set():
            raise RuntimeError('上个刹车计时尚未完成，不能解除刹车并开始新周期')
        if control.enabled and not self.camera.stop_output_ready:
            raise RuntimeError('Line1停车输出未配置；请核对驱动后重新连接')
        if control.enabled:
            if not control.driver_verified or control.stop_value is not True:
                raise RuntimeError('现场true为刹车，请先核对驱动并将停车值设为true')
            result = self.write_output(False, action='arm_run_ready')
            self.emit_io('io_prepared', **result, message='Line1=false已写入并读回；解除刹车，准备等待触发')
        self.io_batch = self.begin_batch('io_start')
        self.io_abort.clear()
        self.io_locked = False
        self.io_locked_after_cycle = False
        self._last_plan = None
        self.io_thread = threading.Thread(target=self.io_loop, name='line0-cycle', daemon=False)
        message = '等待Line0上升沿；仅测量，Line1自动刹车未启用'
        if control.enabled:
            message = 'Line1=false已解除刹车，等待Line0上升沿；到计算时刻写true刹车'
            if not control.timing_verified or control.exposure_offset_ms is None:
                message = 'Line1=false已解除刹车，等待Line0上升沿；成像时间轴未核对，暂不执行定时刹车'
        self.emit_io('io_started', output_enabled=control.enabled, message=message)
        try:
            self.io_thread.start()
        except Exception:
            self.io_thread = None
            self.emit_io('io_finished', message='触发等待线程启动失败')
            raise

    def io_loop(self):
        try:
            control = StopConfig(**self.config['io_stop'])
            last_accepted_ns = None
            if control.fault_output:
                self.camera.setup_fault_output(idle_value=not control.fault_value)
                self.emit_io('io_fault_setup', message=(
                    f'Line2已配为故障输出（LineMode=Output），空闲电平={not control.fault_value}；'
                    f'模式={control.fault_mode}'))
            while not self.io_abort.is_set():
                if last_accepted_ns is not None:
                    until_ns = last_accepted_ns + round(control.trigger_min_interval_ms*1e6)
                    remaining = (until_ns-time.perf_counter_ns())/1e9
                    if remaining > 0:
                        self.emit_io('io_interval', until_ns=until_ns, remaining_s=remaining,
                                     message=f'触发响应间隔限制：{remaining:.3f}秒后再次就绪；期间触发忽略')
                        if self.io_abort.wait(remaining):
                            break
                armed = self.camera.clear_hardware_frames()
                self.emit_io('io_armed', message='本周期已就绪，可以输入Line0上升沿')
                item = None
                while item is None and not self.io_abort.is_set():
                    item = self.camera.wait_hardware(armed, control)
                if item is None or self.io_abort.is_set():
                    break
                last_accepted_ns = time.perf_counter_ns()
                self.emit_io('io_triggered', frame_num=item[1]['frame_num'], timing=item[1],
                             message='已收到Line0触发新帧')
                if control.enabled:
                    output = self.write_output(False, action='trigger_run_ready',
                                               frame_num=item[1]['frame_num'])
                    self.emit_io('io_trigger_released', **output,
                                 message=f"触发帧{item[1]['frame_num']}已写false并读回；已解除刹车，开始测角")
                    # 新一根开始：清掉上一根可能留下的故障位。
                    self.set_fault(not control.fault_value)
                try:
                    self.detect(frame=item, batch=self.io_batch)
                except Exception as exc:
                    # manual：急刹后锁定等人工复位（PLC 只看 Line1，分不出正常到位和急停）。
                    # auto：急刹 + 拉高 Line2 故障位后继续，由 PLC 读 Line2 自行剔除。
                    # 注意：Line2 与模式无关 —— manual 也必须置位，否则 PLC 把「急刹」
                    # 当「旋转到位」，接着抓取、继续触发，电机还在转（现场实际发生过）。
                    auto = control.fault_mode == 'auto'
                    fault_line = control.fault_output
                    # 默认不写 Line1（fault_brake=false）：没结果就不动刹车，
                    # 只报警 + 存证，停车交给 PLC 超时。个别产线开 fault_brake 才急刹，
                    # 此时无论什么模式都要置 Line2，否则 PLC 会把急刹当「旋转到位」。
                    braked = (control.fault_brake and control.enabled
                              and control.driver_verified and control.stop_value is not None)
                    # 顺序仍是「先动输出、再存证」：开了 fault_brake 的产线上，
                    # 存 raw.bmp + overview 要几百毫秒，不能挡在刹车前面。
                    self.fault_stop(frame_num=item[1]['frame_num'], reason=str(exc))
                    if fault_line:
                        self.set_fault(control.fault_value)
                    evidence = self.save_fault(item, exc, control)
                    detail = '；' + exc.advice() if isinstance(exc, FrameTooDark) else ''
                    line2 = '；已置Line2故障位' if fault_line else '；Line2未启用，PLC 分不清故障与到位'
                    if braked:
                        tail = ('已急刹并置Line2故障位，继续下一根' if auto
                                else '已急刹并锁定刹车，等人工复位')
                    else:
                        tail = '未发刹车信号，继续等下一根（停车由PLC超时兜底）'
                    cause, advice = self.fault_cause(exc)
                    self.emit_io('io_skip', frame_num=item[1]['frame_num'],
                                 dark=isinstance(exc, FrameTooDark),
                                 brake_written=braked,
                                 cause=cause, advice=advice,
                                 evidence=None if evidence is None else str(evidence),
                                 message=(f"定位失败：{exc}；"
                                          + (f"原图与上下文已存 {evidence}；" if evidence
                                             else "异常帧存证失败；")
                                          + tail + line2 + detail),
                                 trace=traceback.format_exc())
                    if braked and not auto:
                        # 传人话原因（「外圆没拟合出来」而不是异常原文），
                        # 锁定提示里的「原因：…」才看得懂。
                        self.hold_for_manual(frame_num=item[1]['frame_num'], evidence=evidence,
                                             reason=cause)
                        break
                else:
                    # 算法/计时阶段不取帧，避免GetImageBuffer持锁导致Line1命令迟到。
                    while not self.stop_timer.done.wait(.05):
                        if self.io_abort.is_set():
                            break
                # B 类（计划被拒）在 manual 模式下与 A 类同等待遇：刹车保持等人工复位。
                # 放在 detect 返回之后才锁，是为了让这一根的结果和证据板先发出去。
                if self.io_locked_after_cycle:
                    self.io_locked_after_cycle = False
                    self.hold_for_manual(frame_num=item[1]['frame_num'],
                                         reason=self._pending_lock_reason)
                    self._pending_lock_reason = ''
                    if self.io_abort.is_set():
                        break
        except Exception as exc:
            self.emit_io('io_error', message=str(exc), trace=traceback.format_exc())
            control = StopConfig(**self.config['io_stop'])
            if control.enabled and control.driver_verified and control.stop_value is not None:
                try:
                    self.write_output(control.stop_value)
                except Exception as stop_error:
                    self.emit_io('io_error', message='故障停车保持失败：'+str(stop_error))
        finally:
            self.io_abort.set()
            self.emit_io('io_finished', message='Line0触发联动已停止')

    def hold_for_manual(self, frame_num=None, evidence=None, reason=''):
        """manual 模式：急刹后保持 Line1、丢弃触发，直到操作员点「停止」再「启动」。

        不能退出联动也不能关相机 —— 一旦关设备，Line1 输出寄存器复位就等于松开刹车。

        锁定期每 2 秒**只读回**一次 Line1：软件显示「已锁定」而寄存器已被复位，是这套
        链路唯一无法从日志发现的失效（PLC 收到 true 就以为到位，接着抓取、继续触发）。
        读回不一致就立刻重写并报 io_lock_lost，界面上转成红字报警。
        """
        control = StopConfig(**self.config['io_stop'])
        self.io_locked = True
        if control.fault_output:
            try:
                self.set_fault(control.fault_value)
            except Exception as exc:
                self.emit_io('io_error', message='锁定期间置Line2故障位失败：'+str(exc))
        self.emit_io('io_locked', frame_num=frame_num,
                     evidence=None if evidence is None else str(evidence),
                     reason=reason,
                     line2_fault=bool(control.fault_output),
                     message=('刹车已锁定（Line1 保持停车，触发被忽略）'
                              + ('，Line2 故障位已置位' if control.fault_output else '，未启用Line2')
                              + (f'；原因：{reason}' if reason else '')
                              + (f'；异常帧已存到 {evidence.name}' if evidence else '')
                              + '；人工复位：点「停止」→ 处理该根 → 点「启动」'))
        last_check = time.perf_counter_ns()
        while not self.io_abort.wait(.5):
            try:
                self.camera.clear_hardware_frames()
            except Exception:
                pass
            if time.perf_counter_ns() - last_check < 2_000_000_000:
                continue
            last_check = time.perf_counter_ns()
            if not (control.enabled and control.stop_value is not None):
                continue
            try:
                actual = self.camera.read_stop_value()
            except Exception as exc:
                self.emit_io('io_lock_lost', frame_num=frame_num,
                             message='锁定期间读不回Line1：'+str(exc)+'；刹车是否保持未知')
                continue
            if actual != control.stop_value:
                self.emit_io('io_lock_lost', frame_num=frame_num, expected=control.stop_value,
                             actual=actual,
                             message=(f'锁定期间Line1被复位（读到 {actual}，应为 {control.stop_value}）：'
                                      '刹车可能已松开，已重新写入'))
                try:
                    self.write_output(control.stop_value, action='lock_reassert', frame_num=frame_num)
                except Exception as exc:
                    self.emit_io('io_error', message='锁定重写Line1失败：'+str(exc))
        self.io_locked = False

    def set_fault(self, value):
        """写 Line2 故障位并留读回记录。未启用故障输出时静默跳过。"""
        control = StopConfig(**self.config['io_stop'])
        if not control.fault_output:
            return None
        try:
            result = self.camera.write_fault_value(value)
        except Exception as exc:
            self.emit_io('io_error', message='Line2故障位写入失败：' + str(exc))
            return None
        self.emit_io('io_fault_output', **result,
                     message=f'Line2故障位={value}；实际电压未测量')
        return result

    @staticmethod
    def fault_cause(exc):
        """把异常翻成现场看得懂的一句「原因 + 处置」。

        界面上只给「外圆亮→暗阶跃射线不足」这种原文，操作工不知道下一步做什么；
        这里按判据归类，给出「是什么」和「该查哪儿」。
        """
        if isinstance(exc, FrameTooDark):
            return ('画面几乎全黑，光源没亮或镜头被挡住',
                    '查光源电源/驱动与PLC给光那一路；确认镜头没被遮挡')
        text = str(exc)
        rules = (
            (('射线', '极性', '外圆', '残差', '覆盖'),
             '外圆没拟合出来，边缘证据不够',
             '看原图外圆是否完整入画；管端偏斜/椭圆时看残差是否只差一点'),
            (('歧义', '没有有效焊缝候选'),
             '有两个几乎一样像的候选，或一个都没有',
             '看异常案例里的「候选N_xx度.jpg」，多为表面脏污、阴影或反光'),
            (('成对', '单侧边缘'),
             '焊缝只有单侧边缘，凑不出一对阶跃',
             '看原图焊缝靠边或局部反光把暗带削掉的段'),
            (('不连续',),
             '暗带沿半径断开，不像一条连续的缝',
             '看原图上是否有油污/接刀痕把暗带切断'),
            (('角宽',),
             '暗带宽度沿半径忽宽忽窄',
             '看原图缝是否扭曲，或镜头有污点造成局部模糊'),
            (('证据不足', '边缘'),
             '焊缝分数太低，暗带不够深',
             '看原图缝是否清晰；必要时调曝光或补光'),
            (('无法读取图像', '编码'),
             '图像读写失败',
             '查磁盘空间与结果目录权限'),
        )
        for keys, cause, advice in rules:
            if any(k in text for k in keys):
                return cause, advice
        return '未归类的检测失败', '把「异常案例」目录整包发回分析'

    def fault_preview(self, gray, timing, exc, frame_num=None):
        """检测失败的这一根，也要把**它自己的画面**推到界面。

        1.1.20 之前只有成功帧才发 preview：一旦失败，界面就停在上一根的图和角度上，
        现场看到"有图"会以为这根算过了。这里把失败帧本身画出来，顶部标帧号与原因；
        全黑帧另贴一张拉伸缩略图，用来分清「镜头被挡住（拉伸后仍全黑）」和
        「只是太暗（拉伸后能看到结构）」。
        """
        try:
            h, w = gray.shape[:2]
            scale = min(1.0, 1400.0/max(h, w))
            base = gray if scale >= 1.0 else cv2.resize(
                gray, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
            vis = cv2.cvtColor(base, cv2.COLOR_GRAY2BGR)
            vh, vw = vis.shape[:2]
            message = str(exc) or type(exc).__name__
            dark = isinstance(exc, FrameTooDark)
            cause, advice = self.fault_cause(exc)
            title = '画面全黑 · 光源未点亮或镜头被遮挡' if dark else '检测失败 · 未测到焊缝'
            try:
                stamp = '%06d' % int(frame_num)
            except (TypeError, ValueError):
                stamp = str(frame_num)
            title_size, detail_size = 28, 21
            per_line = max(18, int((vw-44)/detail_size))
            rows = [(f'原因：{cause}', (217, 217, 255), detail_size),
                    (f'处置：{advice}', (170, 220, 255), detail_size)]
            detail = message if len(message) <= per_line else message[:per_line-1]+'…'
            strip = 22+title_size+10+detail_size*len(rows)+8+18+16
            cv2.rectangle(vis, (0, 0), (vw, strip), (19, 17, 74), -1)
            cv2.line(vis, (0, strip), (vw, strip), (77, 72, 229), 2)
            items = [(f'帧 {stamp} · {title}', (22, 22+title_size), (255, 217, 217), title_size)]
            y = 22+title_size+10
            for text_line, color, size in rows:
                y += size
                items.append((text_line, (22, y), color, size))
            y += 8+18
            items.append((f'判据原文：{detail}', (22, y), (185, 185, 215), 18))
            if dark:
                peak = max(int(gray.max()), 1)
                gain = min(30.0, 255.0/peak)
                stretched = np.clip(base.astype(np.float32)*gain, 0, 255).astype(np.uint8)
                tw = max(200, vw//3)
                th = max(1, int(tw*vh/vw))
                thumb = cv2.cvtColor(cv2.resize(stretched, (tw, th),
                                                interpolation=cv2.INTER_AREA), cv2.COLOR_GRAY2BGR)
                cv2.rectangle(thumb, (0, 0), (tw-1, th-1), (120, 200, 240), 2)
                x0, y0 = vw-tw-16, vh-th-44
                if y0 > strip+12:
                    vis[y0:y0+th, x0:x0+tw] = thumb
                    items.append((f'同图拉伸 {gain:.0f}×（只看有没有光）',
                                  (x0, y0-10), (120, 200, 240), 20))
            draw_text_many(vis, items)

            board = np.full((520, 900, 3), 22, np.uint8)
            draw_text_many(board, [
                ('本帧检测失败，没有可用候选', (26, 62), (150, 150, 235), 28),
                (f'帧 {stamp} · {title}', (26, 106), (200, 200, 255), 20),
                (f'处置：{advice}', (26, 142), (170, 220, 255), 19),
                (f'判据原文：{detail}', (26, 174), (170, 170, 210), 18),
                ('证据板未生成；原图与当根事件见「异常案例」目录', (26, 474), (140, 140, 180), 19),
            ])
            ok, jpg = cv2.imencode('.jpg', vis, [cv2.IMWRITE_JPEG_QUALITY, 85])
            okb, enc = cv2.imencode('.jpg', board, [cv2.IMWRITE_JPEG_QUALITY, 88])
            if not (ok and okb):
                return None
            self.output.emit('fault_preview',
                             id=f'fault-{stamp}-{uuid.uuid4().hex[:8]}',
                             frame_num=frame_num, title=title, cause=cause,
                             advice=advice, detail=message, dark=bool(dark),
                             image=base64.b64encode(jpg.tobytes()).decode('ascii'),
                             source_image=self.preview_source(gray),
                             candidates_image=base64.b64encode(enc.tobytes()).decode('ascii'))
            return True
        except Exception as error:
            self.output.emit('warning', message='失败帧预览生成失败：'+str(error))
            return None

    def preview_source(self, gray):
        """主界面「原图」用：整幅、未裁剪、未叠加，只缩到长边 1600 再压 JPEG。

        现场要先用原图判断「这一帧到底拍到了什么」（全黑？被挡？管子偏出画面？），
        再决定看不看叠加了检出线/说明条的结果图。
        """
        try:
            max_side = int((self.config.get('preview') or {}).get('source_max_side', 1600))
        except (TypeError, ValueError):
            max_side = 1600
        image = gray
        longest = max(gray.shape[:2])
        if max_side > 0 and longest > max_side:
            scale = max_side / float(longest)
            image = cv2.resize(gray, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
        ok, jpg = cv2.imencode('.jpg', image, [cv2.IMWRITE_JPEG_QUALITY, 82])
        return base64.b64encode(jpg.tobytes()).decode('ascii') if ok else ''

    @staticmethod
    def _seam_table_text(seam):
        """把候选明细排成人能读的表，附在 说明.txt 里。

        没有原图时，这一张表就能判断「是歧义还是证据不足」——
        歧义＝前两名分差小且都 accepted；证据不足＝首选自己就没过门限。
        """
        cands = seam.get('candidates') or []
        if not cands:
            return ''
        lines = ['\n候选明细（分数＝成对反向边缘灰度响应，只在本帧内比高低）\n',
                 ' 排名  角度      分数    成对   连续   深度   半高宽  带宽   状态\n']
        for i, c in enumerate(cands, 1):
            fmt = lambda v, p=3: ('—' if v is None else f'{v:.{p}f}')
            lines.append(
                f"  {i:>2d}   {fmt(c.get('angle_deg'), 2):>7s}  {fmt(c.get('score')):>6s}  "
                f"{fmt(c.get('pair')):>5s}  {fmt(c.get('continuity')):>5s}  "
                f"{fmt(c.get('dark_depth'), 1):>5s}  {fmt(c.get('fwhm_deg'), 2):>6s}  "
                f"{fmt(c.get('edge_width_deg'), 1):>4s}   "
                f"{'合格' if c.get('accepted') else '排除:' + ','.join(c.get('reasons') or [])}\n")
        return ''.join(lines)

    @staticmethod
    def _form_line(seam):
        """说明.txt 里的形态行：白焊缝 / 黑焊缝 + 刀纹读数。

        「白焊缝」不是另一个品种，是焊缝本体在内壁干净时反光成一条亮带；
        判据与黑焊缝完全一样，只是要在取反后的展开图上找，并且额外要过刀纹门限。
        """
        if not seam:
            return ''
        form = seam.get('form') or ('白焊缝' if seam.get('polarity') == 'bright' else '黑焊缝')
        line = f'焊缝形态：{form}'
        line += ('（焊缝比周围亮，按取反后的展开图定位）\n' if form == '白焊缝'
                 else '（焊缝比周围暗，常规暗带判据）\n')
        hc = seam.get('knurl_hc')
        if hc is not None:
            gate = seam.get('knurl_gate')
            line += f'刀纹 Hc_dt：{float(hc):.2f}'
            if gate is not None:
                line += f'（门限 {float(gate):.1f}，仅亮带候选有判别力）'
            line += '\n'
        return line

    def save_fault(self, item, exc, control, kind='locate', block=None, candidates=None, circle=None, seam=None):
        """把出事的那一根做成一个**最小自包含目录**：原图 + 说明，压缩后直接发回。

        kind='locate'  定位失败：软件不知道焊缝在哪，只能按当前角度急刹。
        kind='blocked' 计划被拒：焊缝测到了，但停车计划没生成，工件没收到刹车命令。

        1.1.45 起不再写 overview.jpg / 候选图 / fault.json / events.jsonl / config.json：
        一天下来几百根，这些派生文件和原图信息重复，既占空间又让人翻不到真正要看的那张。
        原图 raw.bmp 保留，判据实测值与候选明细都写进 说明.txt，需要复算时用原图回放。
        """
        braked = (control.fault_brake and control.enabled
                  and control.driver_verified and control.stop_value is not None)
        try:
            gray, timing = item
            frame_num = int(timing.get('frame_num') or 0)
            stamp = time.strftime('%Y%m%d_%H%M%S')
            # 定位失败的目录名保持原样；计划被拒的追加 _BLOCK，现场一眼能分开两类病因。
            folder = self.run_dir/'异常案例'/(
                f'{stamp}_F{frame_num:06d}' + ('_BLOCK' if kind == 'blocked' else ''))
            folder.mkdir(parents=True, exist_ok=True)
            algorithm.write_image(folder/'raw.bmp', gray)
            code = (block or {}).get('code') or ''
            # 配置快照不再单独存盘，把事后复现必需的几项写进说明。
            motion = self.config.get('motion') or {}
            camera = self.config.get('camera') or {}
            cond = (f'转速 {motion.get("workpiece_angular_velocity_deg_s")}°/s   '
                    f'目标 {motion.get("target_angle_deg")}°   '
                    f'容差 ±{motion.get("stop_tolerance_deg")}°\n'
                    f'曝光 {timing.get("exposure_us")} us   '
                    f'时钟误差 {timing.get("clock_uncertainty_ms")} ms   '
                    f'补偿 stop_shift {control.stop_shift_ms} ms\n')
            cause, advice = block_cause(code) if code else ('定位失败', '看原图')
            if isinstance(exc, FrameTooDark):
                st = exc.stats
                head = (f'帧号 {frame_num}，画面全黑：{exc}\n'
                        f'判据：p99={st["p99"]:.0f}（阈值 {st["limit"]}）、最亮像素 {st["peak"]}、'
                        f'均值 {st["mean"]:.2f}、曝光 {st.get("exposure_us")} us\n'
                        f'这一帧没有任何可用图像信息（正常帧 p99=255），软件不可能算出角度。'
                        + ('只能按当前角度急刹，所以停点不受控。\n' if braked
                           else '软件只报警、不发刹车信号，工件继续转，停车交给PLC超时。\n'))
                cause, advice = '光源未点亮 / 镜头被遮挡', exc.advice()
            elif kind == 'blocked':
                head = (f'帧号 {frame_num}，焊缝测到了，但停车计划被拒：{code}\n'
                        f'原因：{cause}\n'
                        f'原始记录：{exc}\n'
                        + (f'算法原话：{seam.get("error")}\n'
                           f'卡住的门限：{seam.get("gate") or "（无）"}\n' if seam else '')
                        + '软件没有生成停车倒计时，工件不会停。'
                        + ('已当场补一次急刹，停点不受控。\n' if braked
                           else '未发刹车信号，停车交给PLC超时报警。\n'))
            else:
                head = (f'帧号 {frame_num}，定位失败：{exc}\n'
                        + ('软件当时不知道焊缝在哪，只能用当前角度急刹，所以停点不受控。\n' if braked
                           else '软件不知道焊缝在哪，只报警、不发刹车信号；停车交给PLC超时。\n'))
            self._write_fault_overlay(folder, gray, circle, seam, block, kind, code, frame_num)
            (folder/'说明.txt').write_text(
                '这一根发生了什么\n'
                '----------------\n'
                + head + '\n'
                '下一步看什么\n'
                '----------------\n'
                f'原因码 {code or "（定位失败，无码）"}：{cause}\n'
                f'处置建议：{advice}\n'
                f'本次是否发刹车：{"是（fault_brake=true）" if braked else "否（fault_brake=false，只报警）"}\n\n'
                '当时的条件\n'
                '----------------\n'
                + cond + '\n'
                + self._form_line(seam)
                + '目录里有三个文件\n'
                '----------------\n'
                'raw.bmp      原始灰度图（5472x3648），复跑算法就用它\n'
                '结果.jpg     这一帧算法看到的结果：绿线=输出的焊缝，彩线=候选\n'
                '说明.txt     本文件\n'
                + (self._seam_table_text(seam) if seam else '')
                + '\n'
                '怎么发回\n'
                '----------------\n'
                '把 raw.bmp 和 结果.jpg 发回即可。\n',
                encoding='utf-8')
            self.output.emit('fault_saved', frame_num=frame_num, folder=str(folder),
                             message=f'异常案例已存：{folder.name}')
            self._write_run_summary()
            return folder
        except Exception as save_exc:
            self.output.emit('warning', message='异常案例存证失败：'+str(save_exc))
            return None

    def _write_fault_overlay(self, folder, gray, circle, seam, block, kind, code, frame_num):
        """异常案例的结果图：在原图上用箭头指出算法认定的焊缝。

        没有它，现场只拿到一张 5472×3648 的原图，根本对不上「哪一根判错了」。
        绿箭头＝算法输出；未定位时用橙箭头画出候选首选，并标明「候选」。
        """
        from presentation.image_text import draw_text

        缩 = min(1.0, 1400.0/max(gray.shape))
        small = gray if 缩 >= 1.0 else cv2.resize(
            gray, None, fx=缩, fy=缩, interpolation=cv2.INTER_AREA)
        # 原样转彩色，不做任何提亮/拉伸：加过一层会让人以为图本身就这样。
        画 = cv2.cvtColor(small, cv2.COLOR_GRAY2BGR)
        高, 宽 = 画.shape[:2]

        cands = [c for c in ((seam or {}).get('candidates') or [])
                 if c.get('angle_deg') is not None]
        输出 = (block or {}).get('seam_angle_deg')
        候选 = None
        if 输出 is None:
            候选 = next((c['angle_deg'] for c in cands if c.get('accepted')),
                        cands[0]['angle_deg'] if cands else None)

        if circle:
            cx, cy, r = [float(v)*缩 for v in circle]
            cv2.circle(画, (int(cx), int(cy)), int(r), (95, 95, 95), 2, cv2.LINE_AA)
            cv2.circle(画, (int(cx), int(cy)), max(3, int(r*0.025)), (0, 190, 255), -1, cv2.LINE_AA)

            def 指出(deg, col, thick, 名):
                a = math.radians(float(deg))
                p = (int(cx + r*0.99*math.sin(a)), int(cy - r*0.99*math.cos(a)))
                cv2.arrowedLine(画, (int(cx), int(cy)), p, col, thick, cv2.LINE_AA,
                                tipLength=0.09)
                # 标签放到箭头延长线的外侧，按方向对齐，避免压住箭头本身
                文本 = f'{名}{float(deg):.1f}°'
                宽文 = 22 + 15*len(文本)
                qx = cx + r*1.34*math.sin(a)
                qy = cy - r*1.34*math.cos(a) + 9
                if math.sin(a) < -0.25:
                    qx -= 宽文
                elif abs(math.sin(a)) <= 0.25:
                    qx -= 宽文/2
                qx = min(max(qx, 8), 宽 - 宽文 - 8)
                qy = min(max(qy, 82), 高 - 10)
                draw_text(画, 文本, (int(qx), int(qy)), col, 25)

            if 输出 is not None:
                指出(输出, (70, 225, 70), 5, '')
            elif 候选 is not None:
                指出(候选, (40, 160, 255), 4, '候选 ')

        亮带 = (seam or {}).get('polarity') == 'bright'
        头 = f'帧 {frame_num}　{kind}'
        if code:
            头 += f'　{code}'
        if 输出 is None:
            头 += '　未定位'
        else:
            头 += f'　{float(输出):.2f}°' + ('（亮带）' if 亮带 else '')
        cv2.rectangle(画, (0, 0), (宽, 46), (25, 25, 25), -1)
        draw_text(画, 头, (14, 34), (0, 235, 255), 23)

        ok, enc = cv2.imencode('.jpg', 画, [cv2.IMWRITE_JPEG_QUALITY, 88])
        if ok:
            (folder/'结果.jpg').write_bytes(enc.tobytes())

    def fault_stop(self, frame_num=None, reason='', label='定位失败', action='detect_failed_stop', extra=None):
        """故障的统一出口：**只报警、不写 Line1**（`io_stop.fault_brake=false`）。

        现场口径：Line1 只在「测出结果、算出停车时刻」时按时刻写；没结果就不动它，
        软件只报警 + 存异常案例，停车交给 PLC 侧的超时报警 → 人工过来处理。
        理由：Line1 不是隔离输出，PLC 会把它读成「旋转到位」，故障时写反而会
        让它继续抓取、继续送料。

        个别产线要求「故障也急刹并锁定」时把 `fault_brake` 设 true，
        此时 manual 模式会由 `hold_for_manual` 保持 Line1、丢弃后续触发，
        并且必须同时置 Line2 故障位。
        """
        control = StopConfig(**self.config['io_stop'])
        ready = (control.enabled and control.driver_verified and control.stop_value is not None)
        auto = control.fault_mode == 'auto' and control.fault_output
        if not (control.fault_brake and ready):
            # 不写刹车，但这一根仍要在 停车核对.csv 留一行，否则故障帧会凭空消失。
            self.emit_io('io_stopped', fault_stop=True, brake_written=False,
                         frame_num=frame_num,
                         schedule_late_ms=None, late_limit_exceeded=False,
                         driver_confirmed=control.driver_verified,
                         fault_mode=control.fault_mode, action='fault_no_brake',
                         reason=reason, **(extra or {}),
                         message=(f'{label}：未发刹车信号（软件只报警，停车由PLC超时兜底）'
                                  + ('；已置Line2故障位，由PLC剔除' if auto
                                     else '；未置Line2，PLC 分不清故障与到位')))
            return None
        try:
            output = self.write_output(control.stop_value, action=action, frame_num=frame_num)
            self.emit_io('io_stopped', fault_stop=True, brake_written=True,
                         schedule_late_ms=None, late_limit_exceeded=False,
                         driver_confirmed=control.driver_verified,
                         fault_mode=control.fault_mode,
                         reason=reason, **(extra or {}),
                         message=(f'{label}：已急刹（非计划停车），停点不受控；'
                                  + ('已置Line2故障位，由PLC剔除' if auto else '已锁定，需人工复位')),
                         **output)
            return output
        except Exception as exc:
            self.emit_io('io_error', message=f'{label}后的安全急刹失败：' + str(exc))
            return None

    def blocked_stop(self, gray, timing, row, stop, control, candidates=None):
        """B 类：焊缝测出来了，但停车计划没生成 —— Line1 一个字节都没写过。

        这时工件根本不会停，只能干等 PLC 超时；所以必须当场补一次急刹。
        停点一样不受控，但病因和 A 类（定位失败）不同，日志/案例/CSV 都单独标记。
        """
        code = stop.get('block_code') or 'SCHEDULE_REJECTED'
        frame_num = timing.get('frame_num')
        if code in ('IO_ABORTED', 'STOP_DISABLED'):
            return None
        if not control.fault_on_blocked:
            self.emit_io('io_blocked_ignored', frame_num=frame_num, block_code=code,
                         message=f'计划被拒（{code}），fault_on_blocked=false，按配置不补急刹')
            return None
        if not (control.enabled and control.driver_verified and control.stop_value is not None):
            self.emit_io('io_blocked_no_brake', frame_num=frame_num, block_code=code,
                         message=f'计划被拒（{code}），但 Line1 未核对或未启用，补不了急刹')
            return None
        cause, advice = block_cause(code)
        angle = row.get('seam_angle_deg')
        block = dict(code=code, cause=cause, advice=advice,
                     reason=stop.get('reason'), detail=stop.get('block_detail'),
                     seam_status=row.get('seam_status'),
                     seam_angle_deg=None if angle is None else round(float(angle), 3))
        braked = (control.fault_brake and control.enabled
                  and control.driver_verified and control.stop_value is not None)
        self.emit_io('io_fault_blocked', frame_num=frame_num, block_code=code,
                     block_cause=cause, block_advice=advice, brake_written=braked,
                     block_reason=stop.get('reason'), block_detail=stop.get('block_detail'),
                     seam_angle_deg=block['seam_angle_deg'], fault_mode=control.fault_mode,
                     message=(f'计划被拒（{code}·{cause}）：{stop.get("reason")}；'
                              + ('本周期没有刹车命令，已补急刹，停点不受控' if braked
                                 else '未发刹车信号，继续等下一根（停车由PLC超时兜底）')))
        # 先刹车再存证：存 raw.bmp 要几百毫秒，不能挡在刹车前面。
        self.fault_stop(frame_num=frame_num, reason=f'{code}：{stop.get("reason")}',
                        label='计划被拒', action='blocked_stop',
                        extra=dict(block_code=code, block_cause=cause,
                                   block_reason=stop.get('reason')))
        if control.fault_mode == 'auto':
            # auto：置故障位后继续生产，由 PLC 剔除；不锁刹车。
            if control.fault_output:
                self.set_fault(control.fault_value)
        elif braked:
            # 只有真刹车了才锁；没刹车还锁会把触发全部丢掉，料照样在转。
            self.io_locked_after_cycle = True
            self._pending_lock_reason = f'停车计划被拒：{cause}'
        circle = (row.get('center_x_px'), row.get('center_y_px'), row.get('radius_px'))
        # 把算法原话和候选明细一起存证：现场没有原图时，光看「SEAM_NOT_LOCATED」
        # 根本分不清是歧义、证据不足还是径向不连续，只能来回问。
        seam_info = dict(
            status=row.get('seam_status'), error=row.get('seam_error') or '',
            gate=(row.get('seam_error') or '').split('：')[0],
            polarity=row.get('seam_polarity') or 'dark',
            form=row.get('seam_form') or '黑焊缝',
            knurl_hc=row.get('seam_knurl_hc'),
            knurl_gate=row.get('seam_knurl_gate'),
            match_score=row.get('seam_match_score'),
            relative_margin=row.get('seam_relative_margin'),
            edge_pair=row.get('seam_edge_pair'),
            continuity=row.get('seam_radial_continuity'),
            fwhm_deg=row.get('seam_band_fwhm_deg'),
            width_deg=row.get('seam_edge_width_deg'),
            dark_depth=round(float(row['seam_dark_depth']), 2) if row.get('seam_dark_depth') is not None else None,
            candidates=[dict(angle_deg=c.get('angle_deg'), score=c.get('score'),
                             accepted=c.get('accepted'), reasons=c.get('reasons'),
                             rank_score_2dp=c.get('rank_score_2dp'), fwhm_deg=c.get('band_fwhm_deg'),
                             edge_width_deg=c.get('edge_width_deg'),
                             dark_depth=c.get('dark_depth'), pair=c.get('edge_pair'),
                             continuity=c.get('continuity'))
                        for c in (candidates or [])[:4]])
        return self.save_fault((gray, timing),
                               RuntimeError(f'停车计划被拒（{code}）：{stop.get("reason")}'),
                               control, kind='blocked', block=block,
                               candidates=candidates, circle=circle, seam=seam_info)

    def stop_io(self, hold_output=True):
        was_locked = self.io_locked
        self.io_abort.set()
        if self.io_thread and self.io_thread is not threading.current_thread():
            self.io_thread.join(timeout=5)
            if self.io_thread.is_alive():
                raise RuntimeError('硬件触发线程未退出，不能关闭相机')
        self.io_thread = None
        # 先结束生产计划的线程，再取消计时器，防止停止检查与新排程之间的竞态。
        self.stop_timer.cancel()
        control = StopConfig(**self.config['io_stop'])
        if (hold_output or was_locked) and control.enabled and self.camera.stop_output_ready:
            result = self.write_output(control.stop_value)
            self.emit_io('io_hold', message=('触发联动停止；Line1保持停车状态'
                                             '（相机关闭后输出复位、刹车释放，复位请重新启动）'), **result)

    def reset_io(self):
        control = StopConfig(**self.config['io_stop'])
        if not control.enabled or not control.driver_verified or control.stop_value is None:
            raise RuntimeError('停车驱动未核对或未启用，无法复位')
        if not self.stop_timer.done.is_set() or self.io_is_running():
            raise RuntimeError('请先停止触发联动，再复位停车输出')
        result = self.write_output(False, action='operator_reset')
        self.emit_io('io_reset', message='停车输出已复位；现场允许电机运行', **result)

    def data_root(self):
        p = Path(self.config['data_dir'])
        return (p if p.is_absolute() else self.root/p).resolve()

    def connect(self):
        if self.io_is_running():
            raise RuntimeError('Line0触发联动正在运行，请先停止')
        if self.live_is_running() or getattr(self.camera, 'live_mode', False):
            raise RuntimeError('实时取流正在运行，请先停止实时取流')
        self.output.emit('stage', message='正在连接相机并确认参数')
        try:
            info = self.camera.connect(self.config['camera'])
            control = StopConfig(**self.config['io_stop'])
            # 已核对的输出在连接时解除刹车，软件/硬件触发均保持此启动行为。
            if control.driver_verified and control.stop_value is not None:
                write_id = uuid.uuid4().hex[:12]
                self.emit_io('io_write_requested', action='connect_run_ready', write_id=write_id,
                             output_node=STOP_OUTPUT_NODE, requested_output_value=False,
                             message='连接时请求Line1=false解除刹车；实际电压未测量')
                try:
                    output = self.camera.setup_stop_output(control)
                except Exception as exc:
                    self.emit_io('io_write_failed', action='connect_run_ready', write_id=write_id,
                                 output_node=STOP_OUTPUT_NODE, requested_output_value=False, message=str(exc))
                    raise
                output['write_id'] = write_id
                self.emit_io('io_setup', action='connect_run_ready', **output,
                             message='连接时Line1=false已写入并读回；已解除刹车，未测量实际电压')
            elif control.enabled and self.camera.trigger_source == 'Line0':
                raise RuntimeError('继电器驱动与停车逻辑值未核对')
        except Exception:
            self.camera.close()
            self.output.emit('disconnected', message='相机连接未完成')
            raise
        self.output.emit('connected', **info)
        self.emit_io('io_status', trigger_source=self.camera.trigger_source,
                     output_ready=self.camera.stop_output_ready,
                     message=('软件触发仅测量；' if self.camera.trigger_source == 'Software' else '')
                     + ('Line1=false，已解除刹车' if self.camera.stop_output_ready else 'Line1输出未配置'))

    def check_frame_brightness(self, gray):
        """整帧有没有光。返回 p99；判为全黑时抛 FrameTooDark。

        阈值默认 30（正常帧 p99=255，被挡镜头 p99=1），现场可在 config.json 里
        加 "quality": {"dark_frame_p99": 30} 覆盖。
        """
        cfg = self.config.get('quality') or {}
        limit = int(cfg.get('dark_frame_p99', 30))
        p99 = float(np.percentile(gray, 99))
        if p99 < limit:
            raise FrameTooDark(dict(p99=p99, peak=int(gray.max()),
                                    mean=round(float(gray.mean()), 3), limit=limit,
                                    exposure_us=(self.config.get('camera') or {}).get('exposure_us'),
                                    shape=list(gray.shape)))
        return p99

    def detect(self, path=None, frame=None, batch=None):
        """统一入口：任何失败都先把**这一根的画面**推给界面，再把异常抛出去。

        放在这里是为了让三条路径行为一致（生产联动 / 单帧检测 / 停稳验收）——
        以前只有生产联动会发 preview，单帧检测失败时界面同样停在旧图上。
        """
        self._last_frame = None
        try:
            return self._detect(path=path, frame=frame, batch=batch)
        except Exception as exc:
            last = getattr(self, '_last_frame', None)
            if last is not None:
                self.fault_preview(last[0], last[1], exc,
                                   frame_num=last[1].get('frame_num'))
            raise

    def _detect(self, path=None, frame=None, batch=None):
        if self.io_is_running() and frame is None:
            raise RuntimeError('Line0触发联动正在运行，不能执行其他检测')
        if not path and (self.live_is_running() or getattr(self.camera, 'live_mode', False)):
            raise RuntimeError('实时取流正在运行，不能同时执行单帧检测；请先停止实时取流')
        job_id = uuid.uuid4().hex[:12]
        self.output.emit('stage', message='读取离线图像' if path else '软件触发 / 接收图像', id=job_id)
        started = time.perf_counter_ns()
        batch = batch or self.begin_batch('file' if path else 'capture', 1)
        archive_config = copy.deepcopy(self.config)
        with self.batch_lock:
            batch['frame_count'] += 1
            frame_seq = batch['frame_count']
        if path:
            gray = algorithm.read_gray(Path(path))
            timing = dict(decode_ms=(time.perf_counter_ns()-started)/1e6, source='OFFLINE', file=str(path))
        elif frame is not None:
            gray, timing = frame
        else:
            gray, timing = self.camera.capture()
            timing['source'] = 'CAMERA'
        # 记下来：下面任何一步抛错，都能把这一根的原始画面推给界面。
        self._last_frame = (gray, timing)
        # 先判「有没有光」，再谈算法。镜头被挡或光源没亮时，后面所有判据都没有意义，
        # 报出来还会把人往算法参数上带偏（现场实测 p99=1，正常帧 p99=255）。
        self.check_frame_brightness(gray)
        self.output.emit('stage', message='外圆拟合 / 焊缝匹配测角', id=job_id)
        archive_name = frame_name(batch, frame_seq, timing, started,
                                  self.archive_qpc_origin_ns, self.archive_wall_origin_ns)
        seam_config = SeamConfig(**self.config.get('seam', {}))
        row, debug = algorithm.analyze_frame(gray, self.circle_config, seam_config, job_id)
        now = time.perf_counter_ns()
        # 记下这一根的半径：实时取流调光源时，粗定位若落到背景亮窗上，
        # 就用它退回「画面中心 + 这个半径」，比错半径量出来的 P95 可信。
        if row.get('radius_px'):
            self.last_good_radius = float(row['radius_px'])
        # 复核支路出的角度照常生成停车计划，但要单独计数：现场问「这算不算正常」，
        # 答案是算，同时得能看出这种情形出现过几次。
        if row.get('seam_low_confidence'):
            self._stop_counts['recheck'] += 1
        candidates = [dict(rank=i+1, angle_deg=round(p[0]*360/seam_config.angular_samples,3),
                           score=round(p[1],5), label='最佳粗匹配' if i==0 else '可疑候选')
                      for i,p in enumerate(debug['seam'].get('peaks',[]))]
        score_gap = round(candidates[0]['score']-candidates[1]['score'],5) if len(candidates)>1 else None
        sd = debug['seam']
        if 'display_candidates' in sd:
            names=dict(edge_too_thin='边缘间距过小',dark_too_thin='暗带过细',
                       edge_too_wide='边缘间距过大',dark_too_wide='暗带过宽',
                       radial_support_insufficient='径向支持不足',score_too_low='分数不足',
                       dark_band_missing='暗带不成立',edge_pair_insufficient='只有单侧边缘',
                       width_unstable='角宽沿半径不稳定')
            candidates=[]
            for i,c in enumerate(sd['display_candidates']):
                # 说明列直接沿用 detection.seam._candidate_view 生成的措辞（首选 / 备选·排序分低 x% /
                # 已排除：原因）。1.1.35 及以前这里另抄了一份「成对阶跃 n/4 段」，于是界面和存证
                # 两套措辞，而且「首选 3/4 段」看起来输给「备选 4/4 段」。统一成一份。
                candidates.append(dict(rank=i+1,angle_deg=c['angle_deg'],score=round(c['score'],5),
                                       base=c.get('base'),
                                       selection_score=round(c.get('selection_score',c['score']),5),
                                       label=c.get('label',''),bands=f"{c['passed_bands']}/4",
                                       width_passed=c['width_passed'],accepted=c['accepted'],
                                       dark_depth=round(c['dark_depth'],1) if c.get('dark_depth') is not None else None,
                                       band_fwhm_deg=c.get('band_fwhm_deg'),
                                       edge_pair=c.get('edge_pair'),
                                       edge_width_deg=c.get('edge_width_deg'),
                                       dark_width_deg=c.get('dark_width_deg')))
            score_gap=None if sd['margin'] is None else round(sd['margin'],5)
        timing.update({k: v for k,v in row.items() if k.endswith('_ms')})
        timing['input_to_result_ms'] = (now-started)/1e6
        images_enabled = archive_config['save_images']
        if not path and timing.get('trigger_ns') is not None:
            timing['trigger_to_result_ms'] = (now-timing['trigger_ns'])/1e6
        result = dict(id=job_id, ready_ns=now, circle_status=row['circle_status'], seam_status=row.get('seam_status'),
                      **archive_name,
                      image_saving_enabled=images_enabled,
                      seam_mode=seam_config.mode, angle_source=row.get('seam_angle_source'),
                      angle_deg=row.get('seam_angle_deg'), score_gap=score_gap,
                      score_gap_kind=sd.get('score_gap_kind','EDGE_PAIR'),
                      candidates=candidates, timing=timing, circle=[row['center_x_px'],row['center_y_px'],row['radius_px']],
                      # 成像亮度：内壁环带 P95 + 饱和占比。只做诊断，不进判决；
                      # 界面据此提示「光源偏暗，需提高 x%」，避免又靠判错帧回溯光源状态。
                      # radius_px 一起发出去：现场能看出环带是量在管上还是量到背景了。
                      imaging=dict(inner_p95=row.get('image_inner_p95'),
                                   saturation_pct=row.get('image_saturation_pct'),
                                   radius_px=row.get('radius_px')),
                      width_candidates=sd.get('width_candidates',[]),
                      seam_center=[row.get('seam_center_x_px'),row.get('seam_center_y_px')],
                      seam_relative_margin=row.get('seam_relative_margin'),
                      seam_low_margin=bool(row.get('seam_low_margin')),
                      seam_note=row.get('seam_note',''),
                      # 焊缝形态（1.1.47）：现场口语的「白焊缝 / 黑焊缝」就是
                      # 焊缝在图像上比周围亮还是暗。界面直接显示，不用再靠角度猜。
                      seam_polarity=row.get('seam_polarity') or 'dark',
                      seam_form=row.get('seam_form') or '黑焊缝',
                      # 刀纹读数：每帧都有值（按最终角度算），门限随配置下发，
                      # 现场改一次就能看到判据落在哪儿。
                      seam_knurl_hc=row.get('seam_knurl_hc'),
                      seam_knurl_gate=row.get('seam_knurl_gate'),
                      # 这一帧的角度是不是靠刀纹定的（白焊缝）/ 靠几何定的（常规）
                      seam_knurl_used=bool(row.get('seam_knurl_used')),
                      seam_angle_source=row.get('seam_angle_source'),
                      # 复核支路（1.1.34）：必须把「这是低置信角度」和投票结果一起发到界面，
                      # 否则现场分不清正常判决和靠扰动投票捞回来的。
                      seam_low_confidence=bool(row.get('seam_low_confidence')),
                      seam_recheck_votes=row.get('seam_recheck_votes'),
                      seam_recheck_gate=row.get('seam_recheck_gate'),
                      seam_recheck_spread_deg=row.get('seam_recheck_spread_deg'),
                      error=row.get('error') or row.get('seam_error',''),
                      angle_convention='向上0°，顺时针，正下方180°',
                      mechanical_command_valid=False, wait_ms=None,
                      motion_note='等待角速度、制动参数和曝光时间标定；当前输出测量角度',
                      corrected_angle_deg=None if row.get('seam_angle_deg') is None else
                          (row['seam_angle_deg']+self.config['motion']['angle_bias_deg'])%360)
        delay=self.config['camera'].get('trigger_exposure_delay_ms')
        capture=None
        if not path and frame is None and delay is not None:
            exposure_start=timing['trigger_ns']+round(delay*1e6)
            capture=CaptureTimeline(job_id,self.clock_id,timing['trigger_ns'],exposure_start,
                                    exposure_start+round(timing['exposure_us']*1000),timing['received_ns'],
                                    'calibrated_trigger_exposure')
        # 卷帘快门：整帧曝光区间中点对应画面中心行，焊缝只占其中一行。
        # 按焊缝行号在曝光区间内插值出它自己的成像时刻，写进时间轴供停车诊断用；
        # 规划仍用中点（现场 stop_shift_ms 是按中点标定的），这里只做记录。
        seam_y = row.get('seam_center_y_px')
        first_ns, last_ns = timing.get('exposure_event_host_ns'), timing.get('exposure_end_host_ns')
        if seam_y is not None and first_ns and last_ns and last_ns > first_ns and gray.shape[0]:
            ratio = min(max(float(seam_y) / float(gray.shape[0]), 0.0), 1.0)
            timing['seam_row_ratio'] = ratio
            timing['seam_exposure_host_ns'] = int(first_ns + (last_ns - first_ns) * ratio)
        prediction=plan_braking(row.get('seam_angle_deg'),row.get('seam_status'),job_id,capture,
                                MotionConfig(**self.config['motion']),row['algorithm_done_ns'],now,self.clock_id)
        result['motion']=prediction
        if not path and capture is None:
            prediction['timing_mode'] = 'HARDWARE_TIMING_UNVERIFIED' if frame is not None else 'CAMERA_TIMING_UNVERIFIED'
        result['motion_note']=prediction['brake_reason']
        # 结果提供绝对到期时刻；实际发送方必须在发送时重算剩余等待，避免排队老化。
        result['wait_ms']=prediction.get('brake_wait_from_receiver_ms')
        if frame is not None and timing.get('source') == 'HARDWARE':
            control = StopConfig(**self.config['io_stop'])
            stop = plan_stop(row.get('seam_angle_deg'), row.get('seam_status'), timing,
                             MotionConfig(**self.config['motion']), control, time.perf_counter_ns())
            # 帧号必须跟着计划走：现场「这一根停偏了」只能靠帧号回指到具体帧目录。
            stop['frame_num'] = timing.get('frame_num')
            result['io_stop'] = stop
            result['wait_s'] = stop['wait_s']
            result['motion_note'] = stop['reason']
            scheduled = False
            if self.io_abort.is_set():
                # 操作员刚点了停止：不算异常，也不该把刹车锁在「故障」状态。
                stop['block_code'] = 'IO_ABORTED'
                stop['reason'] = '操作员已停止联动，本周期不写刹车'
            else:
                try:
                    scheduled = self.stop_timer.schedule(job_id, stop, control)
                except Exception as block_exc:
                    stop['block_code'] = 'DUE_PASSED'
                    stop['reason'] = '停车截止时刻已过，本周期计划作废：' + str(block_exc)
            result['mechanical_command_valid'] = scheduled
            if scheduled:
                self.emit_io('io_planned', id=job_id, **stop, message=stop['reason'])
            else:
                self.emit_io('io_blocked', id=job_id, **stop, message=stop['reason'])
                # 检测成功却没排上刹车 = 工件根本不会停，必须当场急刹，不能等 PLC 超时。
                self.blocked_stop(gray, timing, row, stop, control, candidates=candidates)
        result['view'] = result_view(result, MotionConfig(**self.config['motion']), now)
        # 两条支路的共同起点是结果就绪；不等待原图/调试图编码或落盘。
        self.network.publish(result)
        self.output.emit('result', **result)
        published = time.perf_counter_ns()
        result['timing']['publish_call_ms'] = (published-now)/1e6
        result['timing']['result_published_ns'] = published
        self.archive_store.record(result, 'PENDING')
        try:
            self.jobs.put_nowait((gray, debug, row, copy.deepcopy(result), archive_config))
        except queue.Full:
            self.archive_store.record(result, 'QUEUE_FULL', '后台存图队列已满，本帧未保存图像')
            self.output.emit('warning', id=job_id, message='后台存图队列已满，本帧跳过图像归档；测量结果已发布')
        return result

    def centering(self, path=None):
        if self.io_is_running():
            raise RuntimeError('Line0触发联动正在运行，请先停止')
        """只做对中预览，不触发焊缝识别、存图或结果发布。"""
        if not path and (self.live_is_running() or getattr(self.camera, 'live_mode', False)):
            raise RuntimeError('实时取流正在运行，不能抢占相机执行单帧对中')
        if path:
            gray = algorithm.read_gray(Path(path))
        else:
            gray, _ = self.camera.capture()
        _, debug = algorithm.analyze_frame(gray, self.circle_config, None, 'centering')
        info = centering.estimate(gray, debug['circle'])
        preview = info.pop('preview')
        ok, encoded = cv2.imencode('.jpg', preview, [cv2.IMWRITE_JPEG_QUALITY, 90])
        if not ok:
            raise ValueError('对中预览图编码失败')
        import base64
        self.output.emit('centering', file=Path(path).name if path else '', image=base64.b64encode(encoded).decode('ascii'), **info)

    def live_is_running(self):
        return self.live_capture_thread is not None and self.live_capture_thread.is_alive()

    def start_live(self):
        if self.io_is_running():
            raise RuntimeError('Line0触发联动正在运行，请先停止')
        if self.live_is_running():
            raise RuntimeError('实时取流已经启动')
        if getattr(self.camera, 'live_mode', False):
            # 上次取流异常退出时相机仍停在实时模式：先恢复，否则每次启动都被这句挡住。
            try:
                self.camera.stop_live()
            except Exception as exc:
                raise RuntimeError(f'相机仍停在实时模式，恢复单帧失败：{exc}；请重新连接相机')
        self.camera.start_live()
        self.live_stop.clear()
        self.live_latest = None
        self.live_last_processed = None
        self.live_circle = None
        self.live_circle_fallback = None
        self.live_circle_fallback_at = 0.0
        self.live_capture_thread = threading.Thread(target=self.live_capture_loop, name='camera-live-capture', daemon=True)
        self.live_process_thread = threading.Thread(target=self.live_process_loop, name='camera-live-algorithm', daemon=True)
        self.live_capture_thread.start()
        self.live_process_thread.start()
        self.output.emit('live_started', message='实时取流已启动；仅显示限频算法结果，不保存实时原图')

    def live_brightness_circle(self, gray):
        """给亮度计算找圆心：优先精确拟合，其次粗定位，最后退回「画面中心 + 上一根管的半径」。

        为什么不能直接拿 _coarse_search 的结果：它的半径搜索区间是画面短边的
        0.025~0.47，而且「半径递增遍历、保留最外侧达标半径」——管子一旦离开画面中央，
        它就会拟合到背景亮窗那个大圆上。实测把管子平移 600 px 得 R=100、
        平移 1200 px 得 R=740（真实 R=380），环带整个落到管外，
        P95 变成背景亮度，调光源时数字纹丝不动。这就是 1.1.32 没修好的原因。

        所以这里加两道校验：半径必须落在 CircleFitConfig 的 0.07~0.23 短边区间，
        极性必须 ≥0.5；不满足就退回画面中心 + 上一根检测到的半径（对中辅助时管子
        本来就该在中央，这个近似比错半径可靠得多）。
        """
        if self.live_circle is not None:
            return self.live_circle
        now = time.perf_counter()
        if self.live_circle_fallback is not None and now - self.live_circle_fallback_at <= 5.0:
            return self.live_circle_fallback
        h, w = gray.shape
        short = float(min(h, w))
        lo, hi = 0.07 * short, 0.23 * short
        circle = None
        try:
            cx, cy, radius, pol = circle_fit._coarse_search(gray)
            if lo <= radius <= hi and pol >= 0.5:
                circle = (cx, cy, radius)
        except Exception:
            pass
        if circle is None and self.last_good_radius and lo <= self.last_good_radius <= hi:
            circle = (w / 2.0, h / 2.0, float(self.last_good_radius))
        self.live_circle_fallback = circle
        self.live_circle_fallback_at = now
        return circle

    def live_capture_loop(self):
        next_preview = 0.0
        preview_interval = 1.0 / max(1.0, float(self.config.get('live', {}).get('preview_fps', 5.0)))
        fails = 0
        while not self.live_stop.is_set():
            try:
                gray, timing = self.camera.stream_frame(1000)
                with self.live_latest_lock:
                    self.live_latest = (gray, timing)
                self.live_frame_event.set()
                now = time.perf_counter()
                if now >= next_preview:
                    next_preview = now + preview_interval
                    # 光源是连续调节的，亮度必须跟着取流的 5fps 走，不能等 1fps 的算法结果。
                    # 圆心优先用算法线程的精确拟合；对中还没调好时精确拟合会失败，
                    # 这时用粗定位兜底，否则读数会一直停在「等待定位」，现场以为功能没生效。
                    circle = self.live_brightness_circle(gray)
                    inner_p95 = saturation_pct = None
                    radius_live = None if circle is None else round(circle[2], 1)
                    if circle is not None:
                        inner_p95, saturation_pct = algorithm.imaging_brightness(
                            gray, circle[0], circle[1], circle[2])
                    else:
                        # 整屏发白时圆心也找不到：仍要报「是不是过曝」，否则界面只会说
                        # 「等待定位」，操作员以为功能坏了，继续加光越加越糟。
                        saturation_pct = float((gray[::4, ::4] >= 250).mean() * 100.0)
                    preview = gray
                    max_side = int(self.config.get('live', {}).get('preview_max_side', 1000))
                    scale = min(1.0, max_side / max(gray.shape))
                    if scale < 1.0:
                        preview = cv2.resize(gray, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
                    ok, encoded = cv2.imencode('.jpg', preview, [cv2.IMWRITE_JPEG_QUALITY, int(self.config.get('live', {}).get('jpeg_quality', 80))])
                    if ok:
                        import base64
                        self.output.emit('live_preview', frame_num=timing.get('frame_num'), capture_ns=timing.get('received_ns'), image=base64.b64encode(encoded).decode('ascii'),
                                         inner_p95=None if inner_p95 is None else round(inner_p95, 1),
                                         saturation_pct=None if saturation_pct is None else round(saturation_pct, 2),
                                         radius_px=radius_live)
                fails = 0
            except Exception as exc:
                # 单帧超时不等于链路坏了：相机偶尔丢一拍很常见。旧实现一次异常就 break，
                # 界面停在「取流中」却不再刷新；而且 camera.live_mode 仍是 True，
                # 再点启动只会报「已经启动」。改成退避重试，连续失败才收尾。
                if self.live_stop.is_set():
                    break
                fails += 1
                if fails == 1 or fails % 20 == 0:
                    self.output.emit('live_error', kind='stream',
                                     message=f'实时取流异常（第 {fails} 次）：{exc}')
                if fails >= 20:
                    break
                time.sleep(0.2)
        if not self.live_stop.is_set():
            # 连续失败退出：把相机恢复单帧模式，否则界面能点「开始」但每次都被拒。
            self.live_stop.set()
            try:
                self.camera.stop_live()
            except Exception as exc:
                self.output.emit('live_error', kind='stream',
                                 message=f'实时取流已停止，相机恢复单帧失败：{exc}；请重新连接相机')
            else:
                self.output.emit('live_stopped',
                                 message='实时取流因连续异常已停止，相机已恢复单帧模式')

    def live_process_loop(self):
        # 只保留最新帧，算法慢时主动丢弃旧帧，防止延迟无限累积。
        interval = 1.0 / max(0.2, float(self.config.get('live', {}).get('algorithm_fps', 1.0)))
        next_run = 0.0
        while not self.live_stop.is_set():
            self.live_frame_event.wait(0.2)
            self.live_frame_event.clear()
            if self.live_stop.is_set():
                break
            now = time.perf_counter()
            if now < next_run:
                continue
            with self.live_latest_lock:
                item = self.live_latest
            if item is None:
                continue
            gray, timing = item
            frame_num = timing.get('frame_num')
            if frame_num == self.live_last_processed:
                continue
            self.live_last_processed = frame_num
            next_run = now + interval
            try:
                started = time.perf_counter_ns()
                _, debug = algorithm.analyze_frame(gray, self.circle_config, None, str(frame_num))
                # 圆心交给取流线程复用：它按 5fps 量亮度，调光源时才跟得上手。
                self.live_circle = debug['circle']
                inner_p95, saturation_pct = algorithm.imaging_brightness(gray, *debug['circle'])
                info = centering.estimate(gray, debug['circle'])
                preview = info.pop('preview')
                ok, encoded = cv2.imencode('.jpg', preview, [cv2.IMWRITE_JPEG_QUALITY, int(self.config.get('live', {}).get('jpeg_quality', 80))])
                if not ok:
                    raise ValueError('实时对中预览图编码失败')
                done = time.perf_counter_ns()
                import base64
                event = dict(frame_num=frame_num, capture_ns=timing['received_ns'], algorithm_done_ns=done,
                             capture_to_result_ms=(done-timing['received_ns'])/1e6,
                             algorithm_ms=(done-started)/1e6,
                             inner_p95=round(inner_p95, 1), saturation_pct=round(saturation_pct, 2),
                             radius_px=round(debug['circle'][2], 1),
                             image=base64.b64encode(encoded).decode('ascii'), **info)
                # 只随算法结果发送这一帧的原图，不写盘；界面可用同一 frame_num 对照原图和叠加图。
                if self.config.get('live', {}).get('include_result_source', True):
                    source = gray
                    max_side = int(self.config.get('live', {}).get('preview_max_side', 1000))
                    scale = min(1.0, max_side / max(source.shape))
                    if scale < 1.0:
                        source = cv2.resize(source, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
                    source_ok, source_jpg = cv2.imencode('.jpg', source, [cv2.IMWRITE_JPEG_QUALITY, int(self.config.get('live', {}).get('jpeg_quality', 80))])
                    if source_ok:
                        event['source_image'] = base64.b64encode(source_jpg).decode('ascii')
                self.output.emit('live_result', **event)
            except Exception as exc:
                # 过曝/遮挡时本帧本来就算不出圆心，这不是取流故障；限频上报。
                if now - self.live_last_error_at >= 5.0:
                    self.live_last_error_at = now
                    self.output.emit('live_error', kind='frame', frame_num=frame_num,
                                     message=f'本帧无法定位外圆（画面过曝或遮挡）：{exc}')

    def stop_live(self):
        if not self.live_is_running() and not getattr(self.camera, 'live_mode', False):
            return
        self.live_stop.set()
        self.live_frame_event.set()
        stop_error = None
        try:
            self.camera.stop_live()
        except Exception as exc:
            stop_error = exc
        finally:
            for thread in (self.live_capture_thread, self.live_process_thread):
                if thread is not None and thread is not threading.current_thread():
                    thread.join(timeout=2.0)
            self.live_capture_thread = self.live_process_thread = None
        if stop_error is not None:
            self.output.emit('live_error', message=f'实时取流停止失败：{stop_error}；相机仍按实时状态保护，请重试停止或重新连接')
            raise stop_error
        self.output.emit('live_stopped', message='实时取流已停止，相机已恢复单帧软件触发模式')

    def archive_loop(self):
        while True:
            job = self.jobs.get()
            if job is None:
                self.jobs.task_done()
                break
            gray, debug, row, result, config = job
            try:
                started = time.perf_counter_ns()
                folder = Path(result['archive_folder'])
                folder.mkdir(parents=True, exist_ok=True)
                prefix = result['image_prefix']
                # 去重只认「图像证据」：detect 会先写一份 PENDING 结果记录，
                # 若拿 _result.json 判断，每帧都会被误判成补存，多出一整套 _F#### 文件。
                if (folder/(prefix+'_result.jpg')).exists():
                    prefix = f"{prefix}_F{int(result.get('frame_seq') or 0):04d}"
                    result['image_prefix'] = prefix
                t = result['timing']
                t['archive_started_ns'] = started
                # 界面预览在内存绘制。结果图只保留检出方向的一条绿色直线，
                # 外圆、梯形、端点、角度文字都不再叠加（拒识时不画线）。
                preview = render_seam(gray, debug['circle'], row, debug['seam'], SeamConfig(**config.get('seam', {})))
                ok, jpg = cv2.imencode('.jpg', preview, [cv2.IMWRITE_JPEG_QUALITY,90])
                if not ok:
                    raise RuntimeError('预览图编码失败')
                board=evidence_board(result,debug)
                if board is None:
                    board=np.full((820,1000,3),24,np.uint8)
                    draw_text(board,'无有效候选；请查看结果记录中的失败原因',(40,100),size=24)
                ok, encoded = cv2.imencode('.jpg', board, [cv2.IMWRITE_JPEG_QUALITY, 92])
                if not ok:
                    raise RuntimeError('证据板编码失败')
                comparisons=base64.b64encode(encoded).decode('ascii')
                self.output.emit('preview', id=result['id'], image=base64.b64encode(jpg).decode('ascii'),
                                 source_image=self.preview_source(gray), candidates_image=comparisons)
                t['preview_ms']=(time.perf_counter_ns()-started)/1e6
                tick=time.perf_counter_ns()
                # 优先保存生产所需的两张图，再处理可选的大体积调试资料。
                if config.get('save_images', True):
                    algorithm.write_image(folder/(prefix+'_result.jpg'),preview)
                    # 证据板只在「结果不干净」时留：正常 PASS 帧只留 原图+结果图+JSON，
                    # 一天几百根不至于堆出几十 GB；一旦有疑点，证据板一定在。
                    gap = result.get('score_gap')
                    keep_board = (config['debug_enabled']
                                  or result.get('circle_status') != 'PASS'
                                  or result.get('seam_status') not in ('LOCATED', 'MATCHED')
                                  or gap is None or gap < 0.02)
                    if keep_board:
                        algorithm.write_image(folder/(prefix+'_candidates.jpg'), board)
                    result['board_saved'] = bool(keep_board)
                t['result_save_ms']=(time.perf_counter_ns()-tick)/1e6
                tick=time.perf_counter_ns()
                if config.get('save_images', True):
                    algorithm.write_image(folder/(prefix+'_raw.bmp'),gray)
                t['raw_save_ms']=(time.perf_counter_ns()-tick)/1e6
                tick=time.perf_counter_ns()
                if config.get('save_images', True) and config['debug_enabled']:
                    frame_debug = folder/'debug'/prefix
                    algorithm.save_debug_images(gray,frame_debug,debug['initial'],debug['points'],debug['inliers'],debug['circle'],self.circle_config)
                    algorithm.save_seam_debug(gray,debug['circle'],row,debug['seam'],frame_debug,result['id'],
                                              SeamConfig(**config.get('seam', {})))
                    for image_path in frame_debug.iterdir():
                        if image_path.is_file():image_path.rename(frame_debug/(prefix+'_'+image_path.name))
                t['debug_save_ms']=(time.perf_counter_ns()-tick)/1e6
                t['archive_ms']=(time.perf_counter_ns()-started)/1e6
                self.archive_store.record(result, 'SAVED' if result['image_saving_enabled'] else 'RECORD_ONLY')
                # 异常帧额外在 <数据目录>/异常存图/<日期>/ 下建硬链接。
                # 运维要按目录集中看问题帧；但再复制一份 raw 每天多占几个 GB，
                # 硬链接同卷上不占空间，删链接也不影响原归档。
                # 该目录名不匹配 RUN_DIR（8 位日期），磁盘清理不会碰它。
                if result.get('board_saved'):
                    bad = self.data_root()/'异常存图'/folder.parent.name
                    bad.mkdir(parents=True, exist_ok=True)
                    for suf in ('_raw.bmp', '_result.jpg', '_candidates.jpg', '_result.json'):
                        src = folder/(prefix+suf)
                        if not src.exists():
                            continue
                        dst = bad/(prefix+suf)
                        dst.unlink(missing_ok=True)
                        try:
                            os.link(src, dst)
                        except OSError:
                            shutil.copy2(src, dst)   # 硬链接不可用（exFAT/网络盘）时退化为复制
                self.output.emit('archived', id=result['id'], folder=str(folder), timing=t,
                                 image_saving_enabled=result['image_saving_enabled'])
            except Exception as exc:
                self.archive_store.record(result, 'FAILED', str(exc))
                self.output.emit('archive_error', id=result['id'], message=str(exc))
            finally:
                self.jobs.task_done()

    def enum_cameras(self):
        """只枚举、不打开设备。已连接时复用当前SDK，避免 Finalize 打断正在取流的相机。"""
        from acquisition.camera import enumerate_gige_cameras, _enum_devices
        try:
            if getattr(self.camera, 'initialized', False) and getattr(self.camera, 'sdk', None):
                devices = [{k: v for k, v in item.items() if k != 'native'}
                           for item in _enum_devices(self.camera.sdk)]
            else:
                devices = enumerate_gige_cameras()
            self.output.emit('cameras', devices=devices)
        except Exception as exc:
            self.output.emit('cameras', devices=[], message=str(exc))

    def command(self, cmd):
        op = cmd['command']
        if op == 'set_image_saving':
            self.set_image_saving(cmd.get('enabled'))
        elif op == 'set_archive_settings':
            self.set_archive_settings(cmd.get('data_dir'), cmd.get('debug_enabled'))
        elif op == 'set_seam_judge':
            self.set_seam_judge(cmd.get('bright_knurl_hc'))
        elif op == 'enum_cameras':
            self.enum_cameras()
        elif op == 'maintenance':
            self.disk_guard.run_once(dry_run=cmd.get('dry_run') is True)
        elif op == 'connect':
            self.connect()
        elif op == 'disconnect':
            self.stop_io(hold_output=self.io_is_running())
            self.stop_live()
            self.camera.close()
            self.output.emit('disconnected')
        elif op in ('capture','benchmark'):
            count = int(cmd.get('count',1)) if op=='benchmark' else 1
            if not 1<=count<=100:
                raise ValueError('测量帧数必须为1~100')
            batch = self.begin_batch(op, count)
            rows = []
            for _ in range(count):
                rows.append(self.detect(batch=batch))
                # 连续测试保证已启用的图片逐帧归档；结果先发布，不延迟停车支路。
                # Line0生产线程不等待此队列，保持既有实时执行逻辑。
                if op=='benchmark' and rows[-1]['image_saving_enabled']:
                    self.jobs.join()
            if count>1:
                values=[r['timing']['trigger_to_result_ms'] for r in rows]
                self.output.emit('benchmark', count=count, mean_ms=float(np.mean(values)), p95_ms=float(np.percentile(values,95)), min_ms=min(values), max_ms=max(values))
        elif op=='file':
            self.detect(cmd['path'])
        elif op=='centering_file':
            self.centering(cmd['path'])
        elif op=='centering_capture':
            self.centering()
        elif op=='live_start':
            self.start_live()
        elif op=='live_stop':
            self.stop_live()
        elif op=='io_start':
            self.start_io()
        elif op=='io_stop':
            self.stop_io()
        elif op=='io_reset':
            self.reset_io()
        elif op=='stopped_capture':
            if self.io_is_running() or self.live_is_running() or not self.stop_timer.done.is_set():
                raise RuntimeError('请先停止触发联动并确认钢管已静止')
            if cmd.get('stationary_confirmed') is not True:
                raise RuntimeError('拍停稳图须明确确认钢管静止')
            self.detect(frame=self.camera.capture_stopped(), batch=self.begin_batch('stopped_capture', 1))
        elif op=='centering_folder':
            if self.io_is_running():
                raise RuntimeError('Line0触发联动正在运行，请先停止')
            if self.live_is_running() or getattr(self.camera, 'live_mode', False):
                raise RuntimeError('实时取流正在运行，请先停止实时取流再进行历史批量测试')
            files=sorted(p for p in Path(cmd['path']).iterdir() if p.suffix.lower() in algorithm.SUPPORTED_SUFFIXES)
            if not files:
                raise ValueError('所选文件夹中没有支持的图片')
            self.output.emit('centering_batch_start', count=len(files), folder=str(cmd['path']))
            passed=0
            for p in files:
                try:
                    self.centering(str(p)); passed += 1
                except Exception as exc:
                    self.output.emit('centering_error', file=p.name, message=str(exc))
            self.output.emit('centering_batch_done', count=len(files), passed=passed, failed=len(files)-passed)
        elif op=='folder':
            files=sorted(p for p in Path(cmd['path']).iterdir() if p.suffix.lower() in algorithm.SUPPORTED_SUFFIXES)
            if not files:
                raise ValueError('所选文件夹中没有支持的图片')
            batch = self.begin_batch('folder', len(files))
            for p in files:
                try:
                    self.detect(str(p), batch=batch)
                except Exception as exc:
                    self.output.emit('error', message=str(exc), file=str(p))
        elif op=='configure':
            self.stop_io(hold_output=self.io_is_running())
            self.stop_live()
            incoming=copy.deepcopy(cmd['config'])
            # 界面参数面板不认识“相机序列号”，只能整块提交camera；逐字段合并，
            # 否则现场每点一次“保存参数”都会把序列号抹掉，退回按IP选机。
            updated=copy.deepcopy(self.config)
            updated.update(incoming)
            merged_camera=dict(self.config.get('camera', {}))
            merged_camera.update(dict(incoming.get('camera') or {}))
            updated['camera']=merged_camera
            updated['save_raw'] = True
            if type(updated.get('save_images')) is not bool:
                raise ValueError('save_images必须为布尔值')
            c=updated['camera']
            c['serial']=str(c.get('serial') or '').strip()
            c['ip']=str(c.get('ip') or '').strip()
            if c['serial']:
                # 有序列号时IP只作参考：现场改过网段或换过工位也能连上同一台相机。
                if len(c['serial']) > 64:
                    raise ValueError('相机序列号过长，请核对')
            else:
                if not c['ip']:
                    raise ValueError('相机序列号与相机IP至少填写一项；建议使用相机序列号')
                try:
                    socket.inet_aton(c['ip'])
                except OSError:
                    raise ValueError('相机IP格式不正确：'+c['ip'])
            if not 1<=float(c['exposure_us'])<=1000000 or not 0<=float(c['gain_db'])<=48:
                raise ValueError('曝光或增益不在允许范围')
            delay=c.get('trigger_exposure_delay_ms')
            if delay is not None and (not isinstance(delay,(int,float)) or not math.isfinite(delay) or delay<0):
                raise ValueError('触发到曝光标定延迟必须为空或非负有限数')
            validate_config(MotionConfig(**updated['motion']))
            validate_stop(StopConfig(**updated.get('io_stop', {})))
            if SeamConfig(**updated.get('seam', {})).mode not in ('coarse', 'fine'):
                raise ValueError('焊缝模式必须为 coarse 或 fine')
            # 磁盘清理参数：越界直接拒绝，避免出现 0 天保留或负数阈值
            raw = updated.get('maintenance') or {}
            for key, low, high, name in (('keep_days', 1, 3650, '保留天数'),
                                          ('min_free_gb', 0, 100000, '最低剩余空间 GB'),
                                          ('check_interval_min', 1, 1440, '检查间隔分钟')):
                if raw.get(key) is not None and not low <= float(raw[key]) <= high:
                    raise ValueError(f'{name}应在 {low}~{high} 之间')
            updated['maintenance'] = disk_settings(updated)
            if c.get('trigger_source', 'Software') not in ('Software', 'Line0'):
                raise ValueError('触发源只允许Software或Line0')
            net=updated['result_tcp']
            if not 1024<=int(net['port'])<=65535:
                raise ValueError('结果端口范围1024~65535')
            self.camera.close()
            # 先绑定新端口成功，再提交配置；失败不覆盖旧文件。
            if net!=self.config['result_tcp']:
                previous=self.config['result_tcp']
                self.network.close()
                try:
                    self.network=ResultServer(net,self.output)
                except Exception:
                    self.network=ResultServer(previous,self.output)
                    raise
            temp=self.root/'config.tmp'
            temp.write_text(json.dumps(updated,ensure_ascii=False,indent=2),encoding='utf-8')
            os.replace(temp,self.root/'config.json')
            self.config=updated
            self.jobs.join()
            self.run_dir=self.data_root()/time.strftime('%Y%m%d')
            self.run_dir.mkdir(parents=True,exist_ok=True)
            reconnect = cmd.get('reconnect') is True
            self.output.emit('configured', config=self.config, data_dir=str(self.run_dir),
                             reconnect_requested=reconnect,
                             message='参数已保存，正在按新触发源重新连接相机' if reconnect else '参数已保存，请重新连接相机')
            if reconnect:
                self.connect()
        else:
            raise ValueError('未知命令 '+str(op))
        self.output.emit('ready')

    def close(self):
        self.stop_io(hold_output=self.io_is_running())
        self.stop_live()
        self.disk_guard.stop()
        self.camera.close()
        self.network.close()
        self.jobs.put(None)
        self.archive.join()


def main():
    sys.stdin.reconfigure(encoding='utf-8')
    sys.stdout.reconfigure(encoding='utf-8')
    cv2.setNumThreads(2)
    engine=Engine()
    engine.output.emit('started', config=engine.config, data_dir=str(engine.run_dir))
    try:
        for line in sys.stdin:
            try:
                cmd=json.loads(line)
                if cmd['command']=='quit':
                    break
                engine.command(cmd)
            except Exception as exc:
                engine.output.emit('error',message=str(exc),trace=traceback.format_exc())
                engine.output.emit('ready')
    finally:
        engine.close()


if __name__=='__main__':
    main()
