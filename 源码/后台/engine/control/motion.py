"""匀速工件到位时刻预测。无相机/通讯副作用；所有时间为同域单调时钟纳秒。"""
from dataclasses import asdict, dataclass
import json
import math
from pathlib import Path


@dataclass(frozen=True)
class MotionConfig:
    # 图像坐标顺时针为正，逆时针为负；不是电机或滚轮转速。
    workpiece_angular_velocity_deg_s: float | None = None
    # 图像测角到机械零位的修正；正值表示顺时针增加，默认不修正。
    angle_bias_deg: float = 0.0
    # 停车目标角度（图像坐标）。此处 180 只是 dataclass 兜底值，实际以 config.json 的
    # motion.target_angle_deg 为准：0=正上、90=正右、180=正下、270=正左。
    target_angle_deg: float = 180.0
    # 可接受停止带的半宽（度）。以 target_angle_deg 为中心，停在带内即合格。
    # 越大越宽松；越小越贴近配置的目标角，抗误差裕量越大。
    stop_tolerance_deg: float | None = None
    # next_pass=最近一次未来经过；skip_next_pass=跳过最近一次再等一圈。
    target_pass: str | None = None
    receiver_delay_ms: float | None = None
    minimum_receiver_lead_ms: float = 0.0
    maximum_frame_age_ms: float | None = None
    maximum_exposure_sweep_deg: float | None = None
    # 实测：机械执行制动指令到完全停止，包含制动响应迟滞及减速全过程。
    brake_travel_deg: float | None = None
    brake_duration_ms: float | None = None
    brake_calibration_angular_velocity_deg_s: float | None = None


@dataclass(frozen=True)
class CaptureTimeline:
    frame_id: str
    clock_id: str
    # 必须是曝光边沿，不能拿 SDK 返回、文件时间、收帧时间替代。
    trigger_ns: int
    exposure_start_ns: int
    exposure_end_ns: int
    frame_received_ns: int
    # host_exposure / mapped_camera_exposure / calibrated_trigger_exposure
    timestamp_source: str


def load_motion_config(path=None):
    path = Path(path) if path else Path(__file__).resolve().parent/'motion_config.json'
    data = json.loads(path.read_text(encoding='utf-8-sig'))
    allowed = set(MotionConfig.__dataclass_fields__)
    if not isinstance(data, dict) or set(data)-allowed:
        raise ValueError('运动配置包含未知字段或不是 JSON 对象')
    config = MotionConfig(**data)
    validate_config(config)
    return config


def finite_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def validate_config(config):
    for name, value in asdict(config).items():
        if name == 'target_pass':
            if value not in (None, 'next_pass', 'skip_next_pass'):
                raise ValueError('target_pass 必须为 null、next_pass 或 skip_next_pass')
        elif value is not None and not finite_number(value):
            raise ValueError(f'{name} 必须是有限数字或 null')
    if config.workpiece_angular_velocity_deg_s == 0:
        raise ValueError('角速度不能为 0；未确认请填 null')
    if config.target_angle_deg is None or not 0 <= config.target_angle_deg < 360:
        raise ValueError('目标角度必须在 [0,360)')
    if config.stop_tolerance_deg is not None and not 0 <= config.stop_tolerance_deg <= 180:
        raise ValueError('停止带半宽必须在 [0,180]')
    for name in ('receiver_delay_ms', 'minimum_receiver_lead_ms', 'maximum_frame_age_ms',
                 'maximum_exposure_sweep_deg', 'brake_travel_deg', 'brake_duration_ms'):
        value = getattr(config, name)
        if value is not None and value < 0:
            raise ValueError(f'{name} 不能为负数')
    if config.minimum_receiver_lead_ms is None:
        raise ValueError('minimum_receiver_lead_ms 不能为 null')


def predict_arrival(angle_deg, seam_status, frame_id, capture, config,
                    algorithm_done_ns, output_ns, output_clock_id):
    """输出等待从 output_ns 起算；发送前重新调用，不能复用已老化的 wait。

    返回的是恒速到位预测，不是制动命令。外部必须完成工件角速度验证、
    相机时间映射和通讯延迟标定。此函数不发送任何机械控制消息。
    """
    result = dict(motion_status='UNAVAILABLE', motion_reason='',
                  timing_mode='LIVE_TIMESTAMPS' if capture is not None else 'OFFLINE_IMAGE',
                  wait_from_output_ms=None, wait_from_receiver_ms=None, arrival_ns=None,
                  angle_at_algorithm_done_deg=None, angle_at_output_deg=None,
                  raw_angle_deg=angle_deg, angle_bias_deg=config.angle_bias_deg,
                  corrected_angle_deg=None, frame_id=frame_id, output_ns=output_ns,
                  clock_id=output_clock_id)
    def fail(status, reason):
        result.update(motion_status=status, motion_reason=reason)
        return result
    try:
        validate_config(config)
    except ValueError as exc:
        return fail('INVALID_CONFIG', str(exc))
    missing = [name for name in ('workpiece_angular_velocity_deg_s',)
               if getattr(config, name) is None]
    if missing:
        return fail('NOT_CONFIGURED', '待确认配置：'+', '.join(missing))
    if seam_status not in ('LOCATED', 'MATCHED') or not finite_number(angle_deg):
        return fail('INVALID_ANGLE', '焊缝定位未通过或角度无效')
    corrected_angle = (angle_deg + config.angle_bias_deg) % 360
    result['corrected_angle_deg'] = corrected_angle
    if capture is None:
        return fail('NO_CAPTURE_TIMING', '离线图片没有真实触发/曝光时间，不能计算机械等待时间')
    if capture.frame_id != frame_id:
        return fail('FRAME_MISMATCH', '图像角度与时间戳帧号不一致')
    if not output_clock_id or capture.clock_id != output_clock_id:
        return fail('CLOCK_MISMATCH', '曝光与输出不在同一个已对齐的单调时钟域')
    if capture.timestamp_source not in ('host_exposure','mapped_camera_exposure','calibrated_trigger_exposure'):
        return fail('INVALID_TIMESTAMP_SOURCE', '必须使用真实或已标定的曝光时间，不能使用文件/收帧时间')
    times = [capture.trigger_ns,capture.exposure_start_ns,capture.exposure_end_ns,
             capture.frame_received_ns,algorithm_done_ns,output_ns]
    if any(type(t) is not int or t < 0 for t in times) or times != sorted(times):
        return fail('INVALID_TIMELINE', '时间戳必须为非负整数，且触发→曝光→收帧→算法→输出顺序正确')
    omega = config.workpiece_angular_velocity_deg_s
    # 仅对恒速且曝光期间位移足够小的情况，以曝光中点近似图像角度时刻。
    exposure_mid_ns = capture.exposure_start_ns+(capture.exposure_end_ns-capture.exposure_start_ns)//2
    age_ms = (output_ns-exposure_mid_ns)/1e6
    sweep = abs(omega)*(capture.exposure_end_ns-capture.exposure_start_ns)/1e9
    result.update(exposure_mid_ns=exposure_mid_ns, frame_age_ms=age_ms,
                  exposure_ms=(capture.exposure_end_ns-capture.exposure_start_ns)/1e6,
                  trigger_to_exposure_ms=(capture.exposure_start_ns-capture.trigger_ns)/1e6,
                  exposure_end_to_frame_ms=(capture.frame_received_ns-capture.exposure_end_ns)/1e6,
                  frame_to_algorithm_ms=(algorithm_done_ns-capture.frame_received_ns)/1e6,
                  algorithm_to_output_ms=(output_ns-algorithm_done_ns)/1e6,
                  trigger_to_output_ms=(output_ns-capture.trigger_ns)/1e6,
                  exposure_sweep_deg=sweep, target_angle_deg=config.target_angle_deg,
                  target_pass=config.target_pass, receiver_delay_ms=config.receiver_delay_ms)
    if config.maximum_frame_age_ms is not None and age_ms > config.maximum_frame_age_ms:
        return fail('STALE_FRAME', '图像已超过配置的最大时效')
    if config.maximum_exposure_sweep_deg is not None and sweep > config.maximum_exposure_sweep_deg:
        return fail('EXPOSURE_MOTION_TOO_LARGE', '曝光期间转角超过限制，不能把模糊图像视作瞬时角度')
    theta_output = (corrected_angle+omega*(output_ns-exposure_mid_ns)/1e9)%360
    theta_done = (corrected_angle+omega*(algorithm_done_ns-exposure_mid_ns)/1e9)%360
    result.update(angle_at_algorithm_done_deg=theta_done, angle_at_output_deg=theta_output,
                  revolution_ms=360/abs(omega)*1000)
    # 输出时的角度不依赖接收延迟；只有机械等待值需要以下配置。
    missing = [name for name in ('target_pass', 'receiver_delay_ms')
               if getattr(config, name) is None]
    if missing:
        return fail('NOT_CONFIGURED', '待确认配置：'+', '.join(missing))
    direction = 1 if omega > 0 else -1
    tolerance = config.stop_tolerance_deg or 0.0
    distance = ((config.target_angle_deg-theta_output)*direction)%360
    if distance < 1e-10:
        distance = 360.0  # 恰好到位时，求下一次未来经过，而非 0 秒。
    if config.target_pass == 'skip_next_pass':
        distance += 360
    # 可接受停止带沿行进方向的进入/离开距离；tolerance=0 时退化为单点。
    speed = abs(omega)
    if tolerance > 0:
        d_entry = distance-tolerance
        d_exit = distance+tolerance
    else:
        d_entry = d_exit = distance
    wait_ms = distance/abs(omega)*1000
    receiver_wait = wait_ms-config.receiver_delay_ms
    result.update(angle_at_algorithm_done_deg=theta_done, angle_at_output_deg=theta_output,
                  revolution_ms=360/abs(omega)*1000,
                  stop_tolerance_deg=round(tolerance, 3),
                  stop_band_deg=[round((config.target_angle_deg-tolerance) % 360, 3),
                                 round((config.target_angle_deg+tolerance) % 360, 3)],
                  stop_entry_after_output_ms=round(max(d_entry, 0.0)/speed*1000, 3),
                  stop_center_after_output_ms=round(distance/speed*1000, 3),
                  stop_exit_after_output_ms=round(d_exit/speed*1000, 3),
                  stop_center_deg=round(config.target_angle_deg % 360, 3))
    # 超时判据：有可接受停止带时按带末缘判断（允许晚一点发、停在带内靠后位置），
    # 无带时按中心点判断，保持原单点语义。
    if tolerance > 0:
        latest_wait_ms = d_exit/speed*1000
    else:
        latest_wait_ms = wait_ms
    if latest_wait_ms-config.receiver_delay_ms <= config.minimum_receiver_lead_ms:
        return fail('TOO_LATE', '可接受停止范围内已来不及下发；不自动换圈，也不输出负数等待时间')
    result.update(motion_status='PREDICTED',motion_reason='匀速到位预测；不是制动到位保证',
                  wait_from_output_ms=wait_ms,wait_from_receiver_ms=receiver_wait,
                  arrival_ns=output_ns+round(wait_ms*1e6))
    return result


def plan_braking(angle_deg, seam_status, frame_id, capture, config,
                 algorithm_done_ns, output_ns, output_clock_id):
    """使用同速度下实测的制动转角/时长，不假设停止瞬间完成或必为匀减速。

    brake_wait_from_receiver_ms 从机械接收并锁存此帧结果时起算，时间到后
    执行制动命令。制动转角包含控制响应和减速；通信延迟单独扣除。
    """
    arrival = predict_arrival(angle_deg, seam_status, frame_id, capture, config,
                              algorithm_done_ns, output_ns, output_clock_id)
    result = dict(arrival)
    # 把匀速经过时间明确命名，避免被机械误用作制动倒计时。
    result['constant_speed_arrival_from_output_ms'] = result.pop('wait_from_output_ms')
    result['constant_speed_arrival_from_receiver_ms'] = result.pop('wait_from_receiver_ms')
    result['constant_speed_arrival_ns'] = result.pop('arrival_ns')
    result.update(brake_status='UNAVAILABLE', brake_reason='',
                  brake_wait_from_output_ms=None, brake_wait_from_receiver_ms=None,
                  brake_command_due_ns=None, predicted_stop_ns=None,
                  predicted_stop_after_output_ms=None)
    def fail(status, reason):
        result.update(brake_status=status, brake_reason=reason)
        return result
    if arrival['motion_status'] != 'PREDICTED':
        return fail(arrival['motion_status'], arrival['motion_reason'])
    required = ('brake_travel_deg', 'brake_duration_ms', 'brake_calibration_angular_velocity_deg_s')
    missing = [name for name in required if getattr(config,name) is None]
    if missing:
        return fail('BRAKE_NOT_CONFIGURED', '必须实测制动参数：'+', '.join(missing))
    if not math.isclose(config.brake_calibration_angular_velocity_deg_s,
                        config.workpiece_angular_velocity_deg_s, rel_tol=1e-6, abs_tol=1e-6):
        return fail('BRAKE_CALIBRATION_MISMATCH', '制动标定速度/方向与当前工件配置不一致')
    if config.brake_duration_ms <= 0 or config.brake_travel_deg <= 0:
        return fail('INVALID_BRAKE_CALIBRATION', '制动转角和停止时长必须为正，不能用 0 代替未测值')
    omega = abs(config.workpiece_angular_velocity_deg_s)
    advance_ms = config.brake_travel_deg/omega*1000
    tolerance = config.stop_tolerance_deg or 0.0
    lead = config.minimum_receiver_lead_ms

    # 主策略：瞄准停止带中心（即配置的 target_angle_deg），此处误差裕量最大。
    center_output = result['constant_speed_arrival_from_output_ms']
    wait_output_center = center_output-advance_ms
    if wait_output_center-config.receiver_delay_ms > lead:
        wait_output = wait_output_center
        mode, margin = 'CENTER', tolerance
    else:
        # 兜底：中心点已来不及制动，退到停止带内最靠后的可接受点，并保留安全余量，
        # 保证命令落点严格在带内、不会压在边界上。
        if tolerance <= 0:
            return fail('TOO_LATE_TO_BRAKE', '最近一次目标角位置已来不及刹停；本帧禁止下发制动等待值')
        safety = min(5.0, tolerance*0.2)
        fallback_ms = result['stop_center_after_output_ms']+(tolerance-safety)/omega*1000
        fallback_output = fallback_ms-advance_ms
        if fallback_output-config.receiver_delay_ms <= lead:
            return fail('TOO_LATE_TO_BRAKE', '停止带内已无来得及下发的位置；本帧禁止下发制动等待值')
        wait_output = fallback_output
        mode, margin = 'BAND_FALLBACK', safety

    wait_receiver = wait_output-config.receiver_delay_ms
    stop_after_output = wait_output+config.brake_duration_ms
    # 停点角度 = 输出时刻角度 + 命令前匀速段转角 + 制动段实测转角（方向取 sign(omega)）。
    # 制动段位移是实测 brake_travel_deg，不能拿 omega*brake_duration 替代。
    theta_out = result['angle_at_output_deg']
    if theta_out is None:
        return fail('MISSING_OUTPUT_ANGLE', '缺少输出时刻角度，无法给出停点角度')
    signed_w = config.workpiece_angular_velocity_deg_s
    rotation_deg = (signed_w*wait_output/1000.0
                    + (config.brake_travel_deg if signed_w > 0 else -config.brake_travel_deg))
    stop_angle = (theta_out+rotation_deg) % 360
    stop_error_deg = (stop_angle-config.target_angle_deg+180) % 360-180
    if abs(stop_error_deg) > tolerance+1e-9:
        return fail('STOP_OUTSIDE_BAND', f'预测停点 {stop_angle:.2f} deg 超出可接受带 {tolerance:.2f} deg')
    reason = ('瞄准停止带中心（配置的目标角）；基于实测制动模型；需现场验证且本函数不下发控制'
              if mode == 'CENTER' else
              '停止带中心已来不及，退至带内末缘以保住合格停止；需现场验证且本函数不下发控制')
    result.update(brake_status='PLANNED', brake_reason=reason,
                  brake_wait_from_output_ms=wait_output, brake_wait_from_receiver_ms=wait_receiver,
                  brake_command_due_ns=output_ns+round(wait_output*1e6),
                  predicted_stop_ns=output_ns+round(stop_after_output*1e6),
                  predicted_stop_after_output_ms=stop_after_output,
                  predicted_stop_angle_deg=round(stop_angle, 3),
                  stop_target_mode=mode, stop_tolerance_deg=round(tolerance, 3),
                  stop_margin_deg=round(margin, 3),
                  stop_error_from_center_deg=round(stop_error_deg, 3),
                  stop_acceptable=True,
                  brake_travel_deg=config.brake_travel_deg, brake_duration_ms=config.brake_duration_ms)
    return result
