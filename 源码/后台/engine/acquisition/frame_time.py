"""相机时间戳配对曝光区间；收图时刻只用于检查先后关系。"""


def exposure_interval(frame_ticks, events, profile, frequency):
    offset = profile['start_offset_ms'] * frequency / 1000
    tolerance = profile['pair_tolerance_ms'] * frequency / 1000
    starts = [e for e in events if e['kind'] == 'ExposureStart'
              and abs(e['ticks'] - frame_ticks - offset) <= tolerance]
    if len(starts) != 1:
        return None
    start = starts[0]['ticks']
    duration = profile['exposure_span_ms'] * frequency / 1000
    ends = [e for e in events if e['kind'] == 'ExposureEnd'
            and abs(e['ticks'] - start - duration) <= tolerance]
    if len(ends) != 1 or ends[0]['ticks'] <= start:
        return None
    return start, ends[0]['ticks']


def frame_timeline(frame_ticks, frame_num, events, profile, info, mapping, received_ns):
    identity = ('serial', 'Width', 'Height', 'ExposureTime', 'sensor_shutter_mode', 'GevTimestampTickFrequency')
    if any(info.get(k) != profile['identity'].get(k) for k in identity):
        return dict(event_frame_verified=False, timeline_error='相机或曝光参数与时间标定不一致')
    frequency = mapping['frequency']
    if frequency <= 0:
        return dict(event_frame_verified=False, timeline_error='时间戳频率无效')
    pair = exposure_interval(frame_ticks, events, profile, frequency)
    if pair is None:
        return dict(event_frame_verified=False, timeline_error='曝光开始/结束与此帧未唯一配对')
    start, end = pair
    to_host = lambda ticks: mapping['host_ns'] + round((ticks-mapping['ticks'])*1e9/frequency)
    first, last = to_host(start), to_host(end)
    # 卷帘图像没有全画面共同的曝光瞬间；保留区间，使用其中点及半区间误差。
    midpoint = (first + last) // 2
    if not 0 < first < last <= received_ns or frame_ticks <= 0:
        return dict(event_frame_verified=False, timeline_error='曝光、收图时刻先后关系无效')
    return dict(event_frame_verified=True, frame_time_method='calibrated_unique_exposure_interval',
                exposure_event_ticks=start, exposure_end_ticks=end, frame_time_frame_num=frame_num,
                exposure_event_host_ns=first, exposure_end_host_ns=last,
                image_time_ns=midpoint, exposure_offset_ms=(last-first)/2e6,
                image_time_uncertainty_ms=(last-first)/2e6,
                image_to_receive_ms=(received_ns-midpoint)/1e6,
                frame_to_exposure_ms=(start-frame_ticks)*1000/frequency)
