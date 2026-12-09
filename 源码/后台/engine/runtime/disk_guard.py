"""磁盘空间守护：按保留天数与剩余空间阈值清理历史运行目录。

清理对象只有运行记录目录（数据根目录下的 YYYYMMDD 形态），
配置目录、模型、日志目录与当前正在写入的运行目录一律不动。
删除前先算总量，删除后逐条记录，便于现场追溯“删了什么、为什么删”。

1.1.54 修三处会导致「磁盘满了却一直报无需清理」的漏洞：
  1. 单个目录删不掉（文件被占用）原本会让异常冒泡、整批中断，后面的目录永远
     轮不到。改成逐个 try：失败就记 skipped、继续下一个，下一轮还会重试它。
  2. 只剩当前目录、剩余空间又低于阈值时，原 while 因为 KEEP_AT_LEAST 一次都不
     执行。改成保留最近一个历史目录是「软约束」：剩余空间跌破 min_free_gb 的
     HARD_FLOOR_RATIO 时，连最后一个也删。
  3. 清理完仍然不足时，结果里带 shortage_gb，界面据此标红。原来只说「剩余 X GB」，
     现场看不出「清理过了但还是不够」。
另外 dry_run 从「什么都不算」改成「统计可清理数量和体积」，供界面预览。
"""
from __future__ import annotations

import re
import shutil
import threading
import time
from pathlib import Path

# 运行记录目录：20261122-093125 或 20261122-093125-a1b2c3
RUN_DIR = re.compile(r'^\d{8}(-\d{6}(-[0-9a-f]{6})?)?$')  # 1.1.20 起按天，兼容旧的「日期-时分秒」目录
# 至少保留最近一个历史目录，便于回看上一批结果
KEEP_AT_LEAST = 1
# 剩余空间跌破「阈值 × 这个比例」时，连最后一个历史目录也不留。
# 20 GB 的阈值对应 5 GB 硬底线；设成 0 等于永不突破保留位。
HARD_FLOOR_RATIO = 0.25
DEFAULTS = {'enabled': True, 'keep_days': 30, 'min_free_gb': 20.0, 'check_interval_min': 10}


def settings(config):
    """合并默认值，现场旧 config 没有 maintenance 段也能用。"""
    merged = dict(DEFAULTS)
    merged.update({k: v for k, v in (config.get('maintenance') or {}).items() if v is not None})
    merged['keep_days'] = max(1, int(merged['keep_days']))
    merged['min_free_gb'] = max(0.0, float(merged['min_free_gb']))
    merged['check_interval_min'] = max(1, int(merged['check_interval_min']))
    merged['enabled'] = bool(merged['enabled'])
    return merged


def free_gb(path):
    usage = shutil.disk_usage(str(path))
    return usage.free / (1 << 30), usage.total / (1 << 30)


def history(data_root, current):
    """数据根目录下的历史运行目录，按名称即时间序升序；排除当前目录。"""
    root = Path(data_root)
    if not root.is_dir():
        return []
    items = []
    for path in root.iterdir():
        if not path.is_dir() or path == current or not RUN_DIR.match(path.name):
            continue
        items.append(path)
    return sorted(items, key=lambda p: p.name)


def folder_bytes(path):
    total = 0
    for item in path.rglob('*'):
        if item.is_file():
            try:
                total += item.stat().st_size
            except OSError:
                pass
    return total


def age_days(path):
    return (time.time() - path.stat().st_mtime) / 86400.0


class DiskGuard:
    """后台定时检查；参数每次循环重新读取，界面上改了阈值无需重启引擎。"""

    def __init__(self, service):
        self.service = service
        self.output = service.output
        self.done = threading.Event()
        self.thread = None

    def start(self):
        self.thread = threading.Thread(target=self.loop, name='disk-guard', daemon=True)
        self.thread.start()

    def stop(self):
        self.done.set()

    def loop(self):
        # 启动 20 秒后再首检：让界面先完成 started 事件渲染，避免事件抢在配置到达之前
        if self.done.wait(20):
            return
        try:
            self.run_once(announce=False)
        except Exception as exc:
            self.output.emit('warning', message='磁盘清理未完成：' + str(exc))
        elapsed = 0
        while not self.done.wait(30):
            cfg = settings(self.service.config)
            if not cfg['enabled']:
                elapsed = 0
                continue
            elapsed += 30
            if elapsed < cfg['check_interval_min'] * 60:
                continue
            elapsed = 0
            try:
                self.run_once(announce=False)
            except Exception as exc:
                self.output.emit('warning', message='磁盘清理未完成：' + str(exc))

    def run_once(self, announce=True, dry_run=False):
        """执行一次检查。dry_run 只统计「可清理什么」，供界面预览。"""
        cfg = settings(self.service.config)
        data_root = self.service.data_root()
        current = self.service.run_dir
        free, total = free_gb(data_root)

        removed, skipped, preview = [], [], None

        if cfg['enabled']:
            keep_days = cfg['keep_days']
            candidates = history(data_root, current)
            over = [p for p in candidates if age_days(p) > keep_days]

            if dry_run:
                preview = dict(count=len(over),
                               mb=round(sum(folder_bytes(p) for p in over) / (1 << 20), 1))
            else:
                # 1. 超过保留天数的直接清掉。删不掉就跳过，不能让一个被占用的目录
                #    挡住后面所有目录——那会让磁盘一直涨而清理一直报「无需清理」。
                for path in over:
                    entry = self._drop(path, '超过保留 ' + str(keep_days) + ' 天')
                    if entry:
                        removed.append(entry)
                    else:
                        skipped.append(path.name)

                # 2. 仍低于剩余空间阈值时，从最旧继续删。
                #    保留最近一个历史目录是软约束：跌破硬底线就一起删，先保住磁盘。
                free, _ = free_gb(data_root)
                floor = cfg['min_free_gb'] * HARD_FLOOR_RATIO
                left = [p for p in candidates if p.exists()]
                while free < cfg['min_free_gb'] and left:
                    if len(left) <= KEEP_AT_LEAST and free >= floor:
                        break
                    path = left.pop(0)
                    entry = self._drop(path, '剩余空间低于 ' + str(cfg['min_free_gb']) + ' GB')
                    if entry:
                        removed.append(entry)
                    else:
                        skipped.append(path.name)
                    free, _ = free_gb(data_root)

        free, total = free_gb(data_root)
        left = len(history(data_root, current))
        freed_mb = sum(r['mb'] for r in removed) / (1 << 20) if removed else 0.0
        shortage = max(0.0, cfg['min_free_gb'] - free) if cfg['enabled'] else 0.0

        words = []
        if not cfg['enabled']:
            words.append('自动清理未启用')
        if dry_run:
            if preview['count']:
                words.append('可清理 ' + str(preview['count']) + ' 个历史目录，约 '
                             + ('%.1f' % preview['mb']) + ' MB（预览，未删除）')
            else:
                words.append('没有超龄的历史目录')
        elif removed:
            words.append('清理 ' + str(len(removed)) + ' 个历史目录，释放 '
                         + ('%.1f' % freed_mb) + ' MB')
        elif cfg['enabled']:
            # 有缺口时不能再说「无需清理」——那会让现场以为没事。
            words.append('没有可清理的历史目录' if shortage > 0 else '无需清理')
        if skipped:
            words.append(str(len(skipped)) + ' 个目录被占用，下一轮重试')
        words.append('剩余 ' + ('%.1f' % free) + ' GB')
        if shortage > 0:
            words.append('仍低于阈值 ' + ('%.1f' % cfg['min_free_gb']) + ' GB，缺口 '
                         + ('%.1f' % shortage) + ' GB')

        result = dict(enabled=cfg['enabled'], keep_days=cfg['keep_days'],
                      min_free_gb=cfg['min_free_gb'], interval_min=cfg['check_interval_min'],
                      free_gb=round(free, 2), total_gb=round(total, 2),
                      history=left, removed=removed, skipped=skipped,
                      freed_mb=round(freed_mb, 1),
                      shortage_gb=round(shortage, 2), preview=preview,
                      dry_run=dry_run, message='；'.join(words))
        self.output.emit('maintenance', **result)
        return result

    def _drop(self, path, reason):
        """删一个历史目录。删不掉返回 None 并记一条 skipped，绝不向上抛。"""
        size = folder_bytes(path)
        try:
            shutil.rmtree(path)
        except OSError as exc:
            self.output.emit('maintenance_skipped', name=path.name,
                             reason=str(exc)[:160],
                             message='目录被占用，已跳过 ' + path.name)
            return None
        entry = {'name': path.name, 'mb': size, 'reason': reason}
        self.output.emit('maintenance_removed', name=path.name, mb=size, reason=reason)
        return entry
