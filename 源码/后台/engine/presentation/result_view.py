"""测量显示与参考等待；本模块永远不产生机械执行命令。"""
import math


def number(value):
    return type(value) in (int, float) and math.isfinite(value)


def result_view(result, motion, now_ns):
    view = dict(angle_deg=None, angle_kind='NONE', angle_title='焊缝测量角度',
                angle_note='没有有效候选', wait_s=None, wait_title='参考到位等待',
                image_stop_wait_s=None, image_stop_title='图像至停车信号',
                image_stop_note='没有有效角度，无法计算',
                angle_at_result_deg=None, timing_source='NONE', reference_only=True,
                reason='没有角度，无法计算参考等待')
    angle = result.get('angle_deg')
    status = result.get('seam_status')
    if result.get('circle_status') == 'PASS' and status in ('LOCATED', 'MATCHED') and number(angle):
        view.update(angle_kind='COARSE' if status == 'MATCHED' else 'FINE',
                    angle_note='边缘成对定位' if status == 'MATCHED' else '边缘成对精定位')
        # 1.1.34 复核支路：主判定门限没过、靠扰动投票捞回来的角度必须带出来，
        # 否则界面与正判定长得一样，现场没法区分该不该抽查。
        # 1.1.36 起不再用「低置信」：现场会读成「这根不可信」，而它的意思是
        # 「主判定那条路没走通，4 组带参数复核确认了，已正常生成停车计划」。
        if result.get('seam_low_confidence'):
            votes = str(result.get('seam_recheck_votes') or '')
            agreed = votes.split('/')[0] if '/' in votes else votes
            view['angle_note'] = (f"{view['angle_note']} · 复核通过"
                                  f"（{agreed} 组支持）")
    else:
        candidates = result.get('candidates', [])
        angle = candidates[0].get('angle_deg') if candidates and result.get('circle_status') == 'PASS' else None
        if not number(angle):
            return view
        # 把门限原因的第一段（「焊缝只有单侧边缘」「角宽沿半径不稳定」等）带到界面上：
        # 只写「匹配未通过」时，现场必须去翻异常案例目录才知道卡在哪一道门限。
        err = str(result.get('error') or '')
        head = err.split('：')[0].strip() if err else ''
        note = '匹配未通过 · 待复核' + (f'（{head}）' if head and head != '匹配' else '')
        view.update(angle_deg=angle, angle_kind='CANDIDATE', angle_title='焊缝候选角度',
                    angle_note=note, reason='匹配质量未通过，不计算到位时间',
                    image_stop_note='匹配未通过，不计算停车时间')
        return view
    view['angle_deg'] = angle
    timing = result.get('timing', {})
    if timing.get('source') == 'STOPPED':
        view.update(wait_title='停稳测量', reason='停车后静态照片，仅测角度，不生成运动等待',
                    image_stop_title='停稳测量', image_stop_note='停稳照片，仅测静态角度')
        return view
    omega = motion.workpiece_angular_velocity_deg_s
    if not number(omega) or omega == 0:
        view['reason'] = '角速度未配置，无法计算参考等待'
        view['image_stop_note'] = '角速度未配置，无法计算停车时间'
        return view
    # 此字段仅供显示：始终从图像角度起算，不使用处理后角度，也不替代io_stop控制计划。
    image_angle = (angle + motion.angle_bias_deg) % 360
    image_distance = ((motion.target_angle_deg-image_angle)*(1 if omega > 0 else -1)) % 360
    if image_distance < 1e-9:
        image_distance = 360
    if motion.target_pass == 'skip_next_pass':
        image_distance += 360
    shift = result.get('io_stop', {}).get('stop_shift_ms', 0.0)
    # 监控页只说「多久后发停车信号」，不写停在哪；目标角与容差必须显式带出来，
    # 否则现场改了停车位置只能去配置页翻，停歪了也无从对照。
    tol = motion.stop_tolerance_deg or 0.0
    target_note = (f'目标 {motion.target_angle_deg:.0f}° ±{tol:.0f}°'
                   f'（{(motion.target_angle_deg-tol) % 360:.0f}~{(motion.target_angle_deg+tol) % 360:.0f}°）')
    if number(shift):
        photo_wait = image_distance / abs(omega) + shift / 1000
        view.update(image_arrival_wait_s=image_distance/abs(omega), image_stop_shift_ms=shift,
                    image_stop_wait_s=photo_wait if photo_wait >= 0 else None,
                    image_stop_note=(f'{target_note}\n从本图成像时刻起算，含补偿 {shift:+.2f} ms'
                                     if photo_wait >= 0
                                     else f'{target_note}\n本图成像时已越过补偿刹车点'))
    else:
        view['image_stop_note'] = target_note + '\n停车补偿无效，无法计算'
    image_ns = timing.get('image_time_ns')
    if type(image_ns) is int and timing.get('exposure_timestamp_verified') and timing.get('event_frame_verified'):
        view.update(timing_source='VERIFIED_IMAGE_TIME', wait_title='结果时刻剩余参考',
                    reason='已扣除成像至结果耗时；秒数对应本帧结果发布时刻')
    else:
        image_ns = None
    corrected = (angle + motion.angle_bias_deg) % 360
    if image_ns is not None and image_ns > now_ns:
        view['reason'] = '参考时间轴异常，暂不显示等待秒数'
        return view
    angle_now = corrected if image_ns is None else (corrected+omega*(now_ns-image_ns)/1e9) % 360
    distance = ((motion.target_angle_deg-angle_now)*(1 if omega > 0 else -1)) % 360
    if distance < 1e-9:
        distance = 360
    if motion.target_pass == 'skip_next_pass':
        distance += 360
    view.update(wait_s=distance/abs(omega),
                angle_at_result_deg=angle_now if image_ns is not None else None,
                image_reference_ns=image_ns)
    if image_ns is None:
        view.update(timing_source='ANGLE_ONLY', wait_title='图像角度到位时间',
                    reason='从测角图像时刻起算；成像时间轴待核对，尚未扣除处理耗时')
    return view
