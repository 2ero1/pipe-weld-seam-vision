"""Line0周期的到位预测与Line1定时输出。无识别算法修改。"""
from dataclasses import dataclass, asdict
import math
import threading
import time


@dataclass(frozen=True)
class StopConfig:
    enabled: bool = False
    driver_verified: bool = False
    stop_value: bool | None = None
    timing_verified: bool = False
    exposure_offset_ms: float | None = None
    stop_shift_ms: float = 0.0
    max_clock_uncertainty_ms: float = 5.0
    max_schedule_late_ms: float = 10.0
    trigger_min_interval_ms: float = 1000.0
    # 故障处理模式：manual=急刹后锁定等人工复位；auto=急刹并拉高故障位后继续（由 PLC 剔除）
    fault_mode: str = 'manual'
    # 是否启用 Line2 作为故障指示输出（auto 模式必需；manual 模式可留空）
    fault_output: bool = False
    # Line2 有效电平（true=有故障）。按现场接线极性设，实际是写 LineInverter。
    fault_value: bool = True
    # 停车计划被拒（检测成功但没排上刹车）时是否也按故障处理：急刹 + 置故障位。
    # 关掉只在标定阶段用 —— 那时 timing_verified 还是 false，会每根都命中。
    fault_on_blocked: bool = True
    # 故障（没测出结果 / 没排出停车计划）时是否写 Line1。
    # 默认 **false**：Line1 只用来按计算出的时刻正常停车，**没结果就不该动它**。
    # 现场流程是「软件只报警 → PLC 侧超时报警 → 人工过来处理」；软件再去写刹车，
    # 反而会被 PLC 读成「旋转到位」，接着抓取、继续送料，电机照样转。
    # 只有需要「故障也急刹并锁定」的产线才把它设 true（同时必须置 Line2 故障位，
    # 否则 PLC 分不清急刹与到位）。
    fault_brake: bool = False


# 停车计划被拒的原因码。日志、异常案例、运行摘要统一按码归类：
# 现场只要报出这个码，就知道卡在哪一步，不用再猜是哪条判据。
BLOCK_CAUSES = {
    'SEAM_NOT_LOCATED': ('焊缝未定位或角度无效', '看异常案例里的原图：来料反光、焊缝被遮挡、外圆阶跃不足'),
    'OMEGA_MISSING': ('工件角速度未确认', '核对 motion.workpiece_angular_velocity_deg_s'),
    'TIMING_UNVERIFIED': ('成像时间轴未核对', '停车链路尚未标定完：先核对 exposure_offset_ms'),
    'EVENT_FRAME_UNVERIFIED': ('曝光事件与当前帧对不上', '相机事件通道或触发接线异常，本帧时间戳不可信'),
    'CLOCK_UNCERTAINTY': ('相机到主机时钟映射误差超限', '查网卡/主机时钟，或按实测放宽 max_clock_uncertainty_ms'),
    'TIME_AXIS_INVALID': ('成像时刻晚于结果时刻', '时间戳倒挂，检查时钟映射与主机负载'),
    'IMAGE_UNCERTAINTY_INVALID': ('成像区间误差无效', '相机时间戳抖动或网络丢包'),
    'ANGLE_UNCERTAINTY': ('时间误差超过角度容差', '查时钟映射与曝光时长；容差按工艺定，不要为了过判而放大'),
    'FRAME_EXPIRED': ('图像过期（结果算出太晚）', '算法/存图/磁盘拖慢，或 maximum_frame_age_ms 设得过紧'),
    'EXPOSURE_SWEEP': ('曝光期间转角超限', '曝光时间太长或转速太高'),
    'DUE_PASSED': ('停车截止时刻已过', '结果链路卡顿，检查主机负载与存图队列'),
    'SCHEDULE_REJECTED': ('停车计划未被接受', '上周期刹车未收尾或校验未通过'),
    'STOP_DISABLED': ('自动停车未启用', 'Line1 执行开关没开，本周期只测量不刹车'),
    'IO_ABORTED': ('操作员停止了联动', '人为停止，不计为异常'),
}


def block_cause(code):
    return BLOCK_CAUSES.get(code, ('未知原因', '缺少该码的处置说明'))


def validate_stop(config):
    for name in ('enabled', 'driver_verified', 'timing_verified'):
        if type(getattr(config, name)) is not bool:
            raise ValueError(name + '必须是布尔值')
    if config.stop_value is not None and type(config.stop_value) is not bool:
        raise ValueError('stop_value必须为空或布尔值')
    for name in ('exposure_offset_ms', 'stop_shift_ms', 'max_clock_uncertainty_ms', 'max_schedule_late_ms',
                 'trigger_min_interval_ms'):
        value = getattr(config, name)
        if value is None and name == 'exposure_offset_ms':
            continue
        if type(value) not in (int, float) or not math.isfinite(value):
            raise ValueError(name + '必须是有限数字')
    if config.max_clock_uncertainty_ms <= 0 or config.max_schedule_late_ms < 0:
        raise ValueError('时钟误差上限必须大于0，调度迟到上限不能为负')
    if config.trigger_min_interval_ms < 0:
        raise ValueError('最小触发间隔不能为负')
    if config.fault_mode not in ('manual', 'auto'):
        raise ValueError('fault_mode 必须是 manual 或 auto')
    if type(config.fault_output) is not bool or type(config.fault_value) is not bool:
        raise ValueError('fault_output / fault_value 必须是布尔值')
    if type(config.fault_on_blocked) is not bool:
        raise ValueError('fault_on_blocked 必须是布尔值')
    if type(config.fault_brake) is not bool:
        raise ValueError('fault_brake 必须是布尔值')
    if config.fault_mode == 'auto' and not config.fault_output:
        raise ValueError('auto 模式必须同时开启 fault_output，否则 PLC 收不到故障信号')


def plan_stop(angle, seam_status, timing, motion, config, now_ns):
    """秒数从结果就绪时起算；绝对截止时刻始终从成像时刻推导。"""
    validate_stop(config)
    result = dict(status='BLOCKED', reason='', block_code=None, wait_s=None, due_ns=None,
                  target_deg=motion.target_angle_deg, stop_shift_ms=config.stop_shift_ms,
                  output_enabled=config.enabled, stop_value=config.stop_value)
    def fail(code, reason, **detail):
        """拒绝生成停车倒计时。code 是机器可读原因，detail 带上判据的实测值与阈值。"""
        result.update(reason=reason, block_code=code)
        if detail:
            result['block_detail'] = detail
        return result
    if seam_status not in ('LOCATED', 'MATCHED') or type(angle) not in (int, float) or not math.isfinite(angle):
        return fail('SEAM_NOT_LOCATED', '焊缝匹配未通过或角度无效，本周期不生成停车倒计时',
                    seam_status=seam_status, angle=None if angle is None else str(angle))
    omega = motion.workpiece_angular_velocity_deg_s
    if omega is None or not math.isfinite(omega) or omega == 0:
        return fail('OMEGA_MISSING', '工件角速度未确认', omega=str(omega))
    image_ns = timing.get('image_time_ns')
    if not config.timing_verified or config.exposure_offset_ms is None or type(image_ns) is not int:
        return fail('TIMING_UNVERIFIED', '成像时间或其与测角的对应关系尚未核对',
                    timing_verified=config.timing_verified,
                    exposure_offset_ms=config.exposure_offset_ms,
                    image_time_ns=image_ns)
    if not timing.get('event_frame_verified'):
        return fail('EVENT_FRAME_UNVERIFIED', '曝光事件与当前帧没有可靠对应',
                    event_frame_verified=timing.get('event_frame_verified'))
    uncertainty = timing.get('clock_uncertainty_ms')
    if uncertainty is None or uncertainty > config.max_clock_uncertainty_ms:
        return fail('CLOCK_UNCERTAINTY', '相机到主机时钟映射误差超限',
                    clock_uncertainty_ms=uncertainty,
                    limit_ms=config.max_clock_uncertainty_ms)
    if now_ns < image_ns:
        return fail('TIME_AXIS_INVALID', '成像时刻晚于结果时刻，时间轴无效',
                    image_time_ns=image_ns, now_ns=now_ns)
    image_uncertainty = timing.get('image_time_uncertainty_ms', 0)
    if type(image_uncertainty) not in (int, float) or not math.isfinite(image_uncertainty) or image_uncertainty < 0:
        return fail('IMAGE_UNCERTAINTY_INVALID', '成像区间误差无效',
                    image_time_uncertainty_ms=str(image_uncertainty))
    # 角度不确定度 = 光积分期间转过的角度 + 时钟映射误差。
    # 整帧读出窗口（本机 166.5 ms，半区间 83.3 ms）只决定像素何时到主机，
    # 不改变这一帧代表的角度：2000 us 曝光在 252.6 °/s 下只扫过 0.5°，
    # 画面里 7.6° 宽的焊缝也证明没有拖影；中点那段固定偏移已由 stop_shift_ms 标定吸收。
    # 旧式拿半帧窗口当不确定度（21.0°），既与 EXPOSURE_SWEEP 按 2 ms 判自相矛盾，
    # 又让任何小于 21.6° 的容差恒拒 —— 20° 的现场因此每一帧都被挡。
    sweep_ms = (timing.get('exposure_us') or 0) / 2000
    angle_uncertainty = abs(omega)*(sweep_ms+uncertainty)/1000
    if motion.stop_tolerance_deg is not None and angle_uncertainty >= motion.stop_tolerance_deg:
        return fail('ANGLE_UNCERTAINTY',
                    f'时间误差折算 {angle_uncertainty:.1f}° ≥ 容差 {motion.stop_tolerance_deg:.0f}°'
                    f'（曝光 {sweep_ms:.1f} + 时钟 {uncertainty:.1f} ms）',
                    angle_uncertainty_deg=round(angle_uncertainty, 3),
                    exposure_ms=sweep_ms, clock_uncertainty_ms=uncertainty,
                    stop_tolerance_deg=motion.stop_tolerance_deg)
    if motion.maximum_frame_age_ms is not None and (now_ns-image_ns)/1e6 > motion.maximum_frame_age_ms:
        return fail('FRAME_EXPIRED', '图像过期',
                    frame_age_ms=round((now_ns-image_ns)/1e6, 2),
                    limit_ms=motion.maximum_frame_age_ms)
    if motion.maximum_exposure_sweep_deg is not None and abs(omega)*timing['exposure_us']/1e6 > motion.maximum_exposure_sweep_deg:
        return fail('EXPOSURE_SWEEP', '曝光期间转角超过限制',
                    sweep_deg=round(abs(omega)*timing['exposure_us']/1e6, 3),
                    limit_deg=motion.maximum_exposure_sweep_deg)
    # 卷帘偏差（只记录、不进规划）：整帧中点代表的是画面中心那一行，
    # 焊缝只占其中一行，它的曝光时刻与中点最多差半个扫描区间。
    # 这一项是「停点随角度飘」的头号嫌疑，先写进日志，攒几根就能看出相关性。
    seam_ns = timing.get('seam_exposure_host_ns')
    rolling_deg = None
    if type(seam_ns) is int:
        rolling_deg = omega * (seam_ns - image_ns) / 1e9
    angle_now = (angle + motion.angle_bias_deg + omega * (now_ns-image_ns)/1e9) % 360
    direction = 1 if omega > 0 else -1
    distance = ((motion.target_angle_deg-angle_now)*direction) % 360
    if distance < 1e-9:
        distance = 360
    if motion.target_pass == 'skip_next_pass':
        distance += 360
    # 初次按滑行可忽略的用户假设瞄准中心；固定总偏差单独写入stop_shift_ms。
    wait_s = distance / abs(omega) + config.stop_shift_ms / 1000
    while wait_s <= .005:
        wait_s += 360 / abs(omega)
    due = now_ns + round(wait_s*1e9)
    # 计划停点：匀速模型下按本次 wait_s 停下时工件所在角度。现场实测停角与它相减即为补偿残差。
    predicted_stop = (angle_now + omega*wait_s) % 360
    result.update(status='PREDICTED', reason='匀速停车试验预测；实际停点由停车后照片验收',
                  wait_s=wait_s, due_ns=due, angle_at_result_deg=angle_now,
                  predicted_stop_deg=predicted_stop,
                  stop_shift_deg=omega*config.stop_shift_ms/1000,
                  rolling_shutter_deg=rolling_deg, seam_row_ratio=timing.get('seam_row_ratio'),
                  image_time_ns=image_ns, clock_uncertainty_ms=uncertainty,
                  image_time_uncertainty_ms=image_uncertainty, timing_angle_uncertainty_deg=angle_uncertainty)
    if not config.enabled:
        result['reason'] += '；Line1执行未启用'
    elif not config.driver_verified or config.stop_value is None:
        result['reason'] += '；继电器驱动/停车逻辑值未核对，禁止自动输出'
    return result


class StopTimer:
    """一周期一计时器。相机等待帧线程须暂停至此计时器结束，避免SDK锁阻塞停车。"""
    def __init__(self, write, emit):
        self.write, self.emit = write, emit
        self.cancelled = threading.Event()
        self.done = threading.Event()
        self.done.set()
        self.thread = None

    def schedule(self, job_id, plan, config):
        if not self.done.is_set():
            raise RuntimeError('上个停车周期仍在执行')
        if plan['status'] != 'PREDICTED':
            plan.setdefault('block_code', 'SCHEDULE_REJECTED')
            return False
        if not config.enabled:
            plan['block_code'] = 'STOP_DISABLED'
            return False
        if not config.driver_verified or config.stop_value is None or not config.timing_verified or config.exposure_offset_ms is None:
            plan['block_code'] = 'SCHEDULE_REJECTED'
            plan['reason'] = '停车输出或成像时间轴未核对通过，本周期计划不执行'
            return False
        if plan['due_ns'] <= time.perf_counter_ns():
            raise RuntimeError('停车截止时刻已过，不执行过期计划')
        self.cancelled.clear()
        self.done.clear()
        self.thread = threading.Thread(target=self._run, args=(job_id, plan, config), name='line1-stop', daemon=False)
        self.thread.start()
        return True

    def _run(self, job_id, plan, config):
        try:
            wait = max(0, (plan['due_ns']-time.perf_counter_ns())/1e9)
            if self.cancelled.wait(wait):
                self.emit('io_cancelled', id=job_id, message='停车计划已取消；执行停车保持')
            result = self.write(config.stop_value)
            late_ms = (result['output_call_ns']-plan['due_ns'])/1e6
            self.emit('io_stopped', id=job_id, due_ns=plan['due_ns'], schedule_late_ms=late_ms,
                      late_limit_exceeded=late_ms > config.max_schedule_late_ms,
                      driver_confirmed=config.driver_verified, frame_num=plan.get('frame_num'), **result,
                      message='Line1停车状态已写入并保持；需停稳照片确认实际角度')
        except Exception as exc:
            self.emit('io_error', id=job_id, message='Line1停车输出失败：'+str(exc))
        finally:
            self.done.set()

    def cancel(self):
        self.cancelled.set()
        if self.thread and self.thread is not threading.current_thread():
            self.thread.join(timeout=3)
            if self.thread.is_alive():
                raise RuntimeError('停车输出线程未退出，不能关闭相机')
