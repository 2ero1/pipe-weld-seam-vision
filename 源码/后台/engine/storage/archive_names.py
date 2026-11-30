"""命令批次与帧文件前缀；文件时间不替代机械成像标定。"""
from datetime import datetime, timedelta, timezone
from pathlib import Path

LOCAL = timezone(timedelta(hours=8), 'Asia/Shanghai')


def stamp(wall_ns):
    seconds, nano = divmod(wall_ns, 1_000_000_000)
    return datetime.fromtimestamp(seconds, LOCAL).strftime('%Y%m%d_%H%M%S')+f'_{nano//1000:06d}'


def batch_stamp(wall_ns):
    """批次目录只到秒：一次触发开一个批次，两次触发至少隔 trigger_min_interval_ms，
    同秒开两个批次不会发生，微秒是多余噪音。命令序号仍写进结果记录，追溯不受影响。"""
    seconds, _ = divmod(wall_ns, 1_000_000_000)
    return datetime.fromtimestamp(seconds, LOCAL).strftime('%Y%m%d-%H%M%S')


def new_batch(sequence, run_dir, operation, count, wall_ns):
    labels = dict(benchmark=f'连续{count}帧', capture='拍照检测', file='图片验证',
                  folder=f'文件夹{count}帧', io_start='Line0触发', stopped_capture='停稳验收')
    name = f"{batch_stamp(wall_ns)}_{labels.get(operation,'检测')}"
    return dict(command_seq=sequence, operation=operation, expected_frames=count,
                folder=str(Path(run_dir)/name), frame_count=0, started_wall_ns=wall_ns)


def frame_name(batch, frame_seq, timing, fallback_ns, origin_qpc_ns, origin_wall_ns):
    image_ns = timing.get('image_time_ns')
    if type(image_ns) is int and timing.get('exposure_timestamp_verified') and timing.get('event_frame_verified'):
        axis_ns, source, tag = image_ns, 'VERIFIED_IMAGE_TIME', 'img'
    elif type(timing.get('received_ns')) is int:
        axis_ns, source, tag = timing['received_ns'], 'FRAME_RECEIVED_TIME', 'rx'
    else:
        axis_ns, source, tag = fallback_ns, 'OFFLINE_READ_START', 'load'
    wall_ns = origin_wall_ns + axis_ns - origin_qpc_ns
    # 1.1.6 起文件名按时间轴命名（本地时间 到微秒），按文件名排序即按成像时间排序。
    # 批次号与帧号仍随结果记录输出，只不再进文件名；工程侧改由 archive_folder 追溯。
    prefix = f'{stamp(wall_ns)}_{tag}'
    return dict(command_seq=batch['command_seq'], frame_seq=frame_seq,
                batch_operation=batch['operation'], archive_folder=batch['folder'],
                image_prefix=prefix, time_axis_ns=axis_ns, time_axis_source=source,
                time_axis_elapsed_ms=(axis_ns-origin_qpc_ns)/1e6,
                time_axis_wall_ns=wall_ns, time_axis_timezone='Asia/Shanghai')
