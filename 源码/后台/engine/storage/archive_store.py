"""存图设置与逐帧归档状态；不操作相机或停车输出。"""
import copy
import json
import os
from pathlib import Path
import threading
import uuid


def data_path(root, value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError('存图路径不能为空')
    path = Path(value.strip())
    return (path if path.is_absolute() else root/path).resolve()


def save_config(root, config):
    temp = root/'config.images.tmp'
    try:
        temp.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding='utf-8')
        os.replace(temp, root/'config.json')
    finally:
        temp.unlink(missing_ok=True)


def storage_config(root, config, path, debug):
    if type(debug) is not bool:
        raise ValueError('中间调试图开关必须为布尔值')
    target = data_path(root, path)
    target.mkdir(parents=True, exist_ok=True)
    probe = target/('.write-test-'+uuid.uuid4().hex)
    try:
        with probe.open('xb') as file:
            file.write(b'ok')
    finally:
        probe.unlink(missing_ok=True)
    updated = copy.deepcopy(config)
    updated.update(data_dir=path.strip(), debug_enabled=debug, save_raw=True)
    return updated, target


class ArchiveStore:
    def __init__(self, output):
        self.output = output
        self.lock = threading.Lock()
        self.counts = {}

    def record(self, result, status, error=''):
        """结果先发布再记账；排队满或写图失败仍尽量保留小型结果记录。"""
        folder = Path(result['archive_folder'])
        result['archive_status'] = status
        result['archive_error'] = error
        temp = folder/(result['image_prefix']+'_result.json.tmp')
        try:
            folder.mkdir(parents=True, exist_ok=True)
            temp.write_text(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False), encoding='utf-8')
            os.replace(temp, folder/(result['image_prefix']+'_result.json'))
        except Exception as exc:
            if status != 'PENDING':
                status = 'FAILED'
            error = (error+'；' if error else '')+'结果记录写入失败：'+str(exc)
            self.output.emit('archive_error', id=result['id'], message=error)
        finally:
            try: temp.unlink(missing_ok=True)
            except OSError: pass
        with self.lock:
            count = self.counts.setdefault(result['command_seq'], dict(results=0, pending=0, saved=0, disabled=0, failed=0))
            if status == 'PENDING':
                count['results'] += 1
                count['pending'] += 1
            else:
                count['pending'] -= 1
                count[dict(SAVED='saved', RECORD_ONLY='disabled').get(status, 'failed')] += 1
            self.output.emit('archive_progress', command_seq=result['command_seq'],
                             frame_seq=result['frame_seq'], id=result['id'], status=status,
                             folder=str(folder), error=error, **count)
