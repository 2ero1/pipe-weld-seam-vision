"""MVS 软件触发；句柄只由采集线程访问，完整帧复制后立即归还缓存。"""
import ctypes as C
import json
import os
import sys
import time
from pathlib import Path

import numpy as np
from acquisition.frame_time import frame_timeline
from runtime.paths import APP_ROOT

STOP_OUTPUT_NODE = 'LineInverter'

def load_sdk():
    vendor = Path(__file__).parent / 'vendor' / 'MvImport'
    sys.path.insert(0, str(vendor))
    bundled = APP_ROOT/'vendor/MVS/Runtime/Win64_x64'
    runtime = bundled if bundled.is_dir() else Path(os.environ.get('COMMONPROGRAMFILES(X86)', r'C:\Program Files (x86)\Common Files')) / 'MVS/Runtime/Win64_x64'
    if runtime.is_dir():
        os.environ['PATH'] = str(runtime) + os.pathsep + os.environ['PATH']
        # 显式加载完整路径，避免另一版本MVS或开发电脑PATH掩盖漏打包。
        C.WinDLL(str(runtime/'MvCameraControl.dll'), winmode=0)
    else:
        raise RuntimeError('缺少MVS相机运行库，请运行安装包修复环境')
    import MvCameraControl_class as sdk
    return sdk


def check(rc, step):
    if rc:
        code = int(rc) & 0xffffffff
        reason = {0x80000203: '相机被其他程序占用，请释放设备',
                  0x80000214: 'UDP 接收失败，请检查运行权限、相机链路和设备占用',
                  0x80000007: '等待图像超时',
                  0x80000106: '节点当前不可访问，请核对设备支持功能与配置条件',
                  0x80000028: '相机资源已被占用'}.get(code, 'SDK 调用失败')
        raise RuntimeError(f'{step}: 0x{code:08X} {reason}')


def decode_text(value):
    """固定长度字符数组转字符串；海康序列号/型号常见GBK字节。"""
    raw = bytes(value).split(b'\0')[0]
    for encoding in ('gbk', 'utf-8', 'latin-1'):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode('latin-1', errors='replace')


def ip_text(value):
    raw = int(value) & 0xffffffff
    return '.'.join(str((raw >> shift) & 0xFF) for shift in (24, 16, 8, 0))


def ip_int(text):
    """点分十进制转uint32；格式错误时给出可执行的提示而不是Python栈。"""
    parts = str(text).strip().split('.')
    if len(parts) != 4 or not all(p.isdigit() and 0 <= int(p) <= 255 for p in parts):
        raise ValueError(f'相机IP格式不正确：{text!r}，应形如 192.168.6.101')
    return int.from_bytes(bytes(int(p) for p in parts), 'big')


def mac_text(item):
    """MAC在设备信息里是高低两个32位字段，取各自高3字节拼成6字节。"""
    high, low = int(item.nMacAddrHigh), int(item.nMacAddrLow)
    octets = [(high >> shift) & 0xFF for shift in (24, 16, 8)] + \
             [(low >> shift) & 0xFF for shift in (24, 16, 8)]
    return '-'.join(f'{b:02X}' for b in octets)


def describe_devices(devices):
    if not devices:
        return '（没有枚举到相机）'
    return '；'.join(f"{d['model']} 序列号={d['serial']} IP={d['ip']}" for d in devices)


MODE_TEXT = {'serial': '序列号', 'ip': 'IP', 'subnet': '同网段唯一一台', 'only': '全场唯一一台'}


def same_subnet(ip_a, ip_b):
    """按 /24 判断是否同一网段；任一侧格式不合法时返回False，不抛异常。"""
    try:
        left, right = ip_int(ip_a), ip_int(ip_b)
    except ValueError:
        return False
    return (left >> 8) == (right >> 8)


def _enum_devices(sdk):
    """在已初始化的SDK上枚举GigE设备；返回项保留native句柄供CreateHandle使用。"""
    devices = sdk.MV_CC_DEVICE_INFO_LIST()
    check(sdk.MvCamera.MV_CC_EnumDevices(sdk.MV_GIGE_DEVICE, devices), '枚举相机')
    found = []
    for index in range(devices.nDeviceNum):
        item = C.cast(devices.pDeviceInfo[index], C.POINTER(sdk.MV_CC_DEVICE_INFO)).contents
        if item.nTLayerType != sdk.MV_GIGE_DEVICE:
            continue
        gige = item.SpecialInfo.stGigEInfo
        found.append(dict(native=item, model=decode_text(gige.chModelName),
                          serial=decode_text(gige.chSerialNumber),
                          ip=ip_text(gige.nCurrentIp), mac=mac_text(item)))
    return found


def enumerate_gige_cameras():
    """枚举在线GigE相机（型号/序列号/IP/MAC），不打开设备、不改相机状态。

    设置工具与排障脚本共用此函数，保证与 connect() 使用同一份解码与枚举逻辑。
    返回的字典不含native句柄，SDK已释放，可直接跨进程/序列化使用。
    """
    sdk = load_sdk()
    check(sdk.MvCamera.MV_CC_Initialize(), '初始化 SDK')
    try:
        return [{k: v for k, v in item.items() if k != 'native'} for item in _enum_devices(sdk)]
    finally:
        check(sdk.MvCamera.MV_CC_Finalize(), '释放 SDK')


class Camera:
    def __init__(self):
        self.sdk = None
        self.cam = None
        self.opened = self.grabbing = self.initialized = False
        self.info = {}
        self.io_lock = __import__('threading').RLock()
        self.live_mode = False
        self.trigger_source = 'Software'
        self.event_lock = __import__('threading').Lock()
        self.exposure_events = []
        self.event_callback = None
        self.config = {}
        self.stop_output_ready = False
        self.fault_output_ready = False
        self.timing_profile = None

    def connect(self, config):
        self.close()
        self.config = dict(config)
        self.trigger_source = config.get('trigger_source', 'Software')
        if self.trigger_source not in ('Software', 'Line0'):
            raise ValueError('触发源只允许Software或Line0')
        started = time.perf_counter_ns()
        self.sdk = s = load_sdk()
        check(s.MvCamera.MV_CC_Initialize(), '初始化 SDK')
        self.initialized = True
        try:
            devices = _enum_devices(s)
            if not devices:
                raise RuntimeError('未枚举到GigE相机，检查网卡网段、访问权限和设备在线状态')
            serial = str(config.get('serial') or '').strip()
            ip = str(config.get('ip') or '').strip()
            chosen, selected_by, note = None, '', ''
            if serial:
                # 序列号优先：换网段、改IP、搬到别的工位都不用改配置；只有换相机才需要重设。
                matches = [d for d in devices if d['serial'] == serial]
                if len(matches) == 1:
                    chosen, selected_by = matches[0], 'serial'
                elif len(matches) > 1:
                    raise RuntimeError(f'序列号 {serial} 匹配到 {len(matches)} 台相机；请检查设备是否重复上报')
                else:
                    note = f'配置的序列号 {serial} 不在线，'
            if chosen is None and ip:
                # 兼容1.1.3及更早的旧配置：没有序列号时仍按IP选机。
                wanted = ip_int(ip)
                chosen = next((d for d in devices
                               if int(d['native'].SpecialInfo.stGigEInfo.nCurrentIp) == wanted), None)
                if chosen is not None:
                    selected_by = 'ip'
            if chosen is None:
                # 现场只要求“相机和工控机在同一网段”：按配置IP的网段收敛，唯一就直接用。
                subnet = [d for d in devices if ip and same_subnet(d['ip'], ip)]
                if len(subnet) == 1:
                    chosen, selected_by = subnet[0], 'subnet'
                elif len(devices) == 1:
                    chosen, selected_by = devices[0], 'only'
            if chosen is None:
                raise RuntimeError(f'枚举到 {len(devices)} 台相机，但没有一台能唯一确定（配置 IP={ip or "空"}、'
                                   f'序列号={serial or "空"}）；当前枚举到 {describe_devices(devices)}。'
                                   f'请用“相机枚举”工具选中这台相机，或把配置IP改到相机所在网段')
            self.info = {'model': chosen['model'], 'serial': chosen['serial'], 'ip': chosen['ip'],
                         'mac': chosen['mac'], 'selected_by': selected_by,
                         'enumerated': len(devices)}
            if selected_by != 'serial' and serial:
                note += f'已改按{MODE_TEXT[selected_by]}连接相机 {chosen["serial"]}'
            if ip and ip != chosen['ip'] and selected_by != 'ip':
                note = (note + '；' if note else '') + f'配置IP {ip} 与相机当前IP {chosen["ip"]} 不一致'
            if note:
                self.info['note'] = note
            self.cam = s.MvCamera()
            check(self.cam.MV_CC_CreateHandle(chosen['native']), '创建句柄')
            check(self.cam.MV_CC_OpenDevice(s.MV_ACCESS_Exclusive, 0), '打开相机')
            self.opened = True
            for key, value in [('ExposureAuto', 0), ('GainAuto', 0), ('AcquisitionMode', 2),
                               ('TriggerMode', 1), ('TriggerSource', 0 if self.trigger_source == 'Line0' else 7)]:
                check(self.cam.MV_CC_SetEnumValue(key, value), key)
            if self.trigger_source == 'Line0':
                check(self.cam.MV_CC_SetEnumValue('TriggerActivation', 0), 'Line0上升沿')
                check(self.cam.MV_CC_SetEnumValue('TriggerSelector', 6), 'FrameBurstStart')
                check(self.cam.MV_CC_SetIntValueEx('AcquisitionBurstFrameCount', 1), '每次触发1帧')
                check(self.cam.MV_CC_SetFloatValue('TriggerDelay', 0), '触发延迟')
                check(self.cam.MV_CC_SetBoolValue('TriggerCacheEnable', False), '禁用触发缓存')
                check(self.cam.MV_CC_SetEnumValue('LineSelector', 0), '选择Line0')
                check(self.cam.MV_CC_SetIntValueEx('LineDebouncerTime', int(config.get('line0_debounce_us', 50))), '输入去抖')
            for key, value in [('ExposureTime', config['exposure_us']), ('Gain', config['gain_db'])]:
                check(self.cam.MV_CC_SetFloatValue(key, float(value)), key)
                actual = s.MVCC_FLOATVALUE()
                check(self.cam.MV_CC_GetFloatValue(key, actual), '读回 '+key)
                if abs(actual.fCurValue-value) > max(0.01, abs(value)*0.001):
                    raise RuntimeError(f'{key} 读回 {actual.fCurValue}，与设置 {value} 不符')
                self.info[key] = actual.fCurValue
            check(self.cam.MV_CC_SetEnumValue('PixelFormat', s.PixelType_Gvsp_Mono8), 'Mono8')
            packet = self.cam.MV_CC_GetOptimalPacketSize()
            if 0 < packet < 65536:
                check(self.cam.MV_CC_SetIntValue('GevSCPSPacketSize', packet), '网络包大小')
            self.info['packet_bytes'] = packet
            gamma = s.MVCC_FLOATVALUE()
            if self.cam.MV_CC_GetFloatValue('Gamma', gamma) == 0:
                self.info['Gamma'] = gamma.fCurValue
            for key in ['Width', 'Height', 'GevTimestampTickFrequency']:
                val = s.MVCC_INTVALUE_EX()
                if self.cam.MV_CC_GetIntValueEx(key, val) == 0:
                    self.info[key] = val.nCurValue
            self.info['trigger_source'] = self.trigger_source
            actual_source = s.MVCC_ENUMVALUE()
            check(self.cam.MV_CC_GetEnumValue('TriggerSource', actual_source), '读回触发源')
            if actual_source.nCurValue != (0 if self.trigger_source == 'Line0' else 7):
                raise RuntimeError('触发源读回与保存配置不一致')
            self.info['trigger_source_readback'] = int(actual_source.nCurValue)
            shutter = s.MVCC_ENUMVALUE()
            if self.cam.MV_CC_GetEnumValue('SensorShutterMode', shutter) == 0:
                self.info['sensor_shutter_mode'] = int(shutter.nCurValue)
            if self.trigger_source == 'Line0':
                profile_path = Path(__file__).with_name('frame_time_profile.json')
                self.timing_profile = json.loads(profile_path.read_text(encoding='utf-8')) if profile_path.is_file() else None
                self._enable_exposure_events()
            check(self.cam.MV_CC_StartGrabbing(), '开始取流')
            self.grabbing = True
            self.info['connect_ms'] = (time.perf_counter_ns()-started)/1e6
            return self.info
        except Exception:
            self.close()
            raise

    def capture(self):
        with self.io_lock:
            if not self.opened or not self.grabbing:
                raise RuntimeError('相机尚未连接，请连接相机后再拍照')
            if self.trigger_source != 'Software':
                raise RuntimeError('当前为Line0硬件触发，请启动等待触发；软件按钮不会改回Software')
            if self.live_mode:
                raise RuntimeError('相机正在实时取流，请先停止实时取流再执行单帧检测')
            s = self.sdk
            check(self.cam.MV_CC_ClearImageBuffer(), '清空旧帧')
            frame = s.MV_FRAME_OUT()
            start = time.perf_counter_ns()
            check(self.cam.MV_CC_SetCommandValue('TriggerSoftware'), '软件触发')
            command_done = time.perf_counter_ns()
            check(self.cam.MV_CC_GetImageBuffer(frame, 5000), '接收图像')
            received = time.perf_counter_ns()
            return self._copy_frame(frame, start, command_done, received)

    def capture_stopped(self):
        """操作者明确确认停稳后，临时软件触发一帧；不改变后续Line0设置。"""
        with self.io_lock:
            if not self.grabbing or self.live_mode:
                raise RuntimeError('相机未就绪或正在实时取流')
            previous = 0 if self.trigger_source == 'Line0' else 7
            try:
                check(self.cam.MV_CC_SetEnumValue('TriggerSource', 7), '停稳后临时软件触发')
                check(self.cam.MV_CC_ClearImageBuffer(), '停稳图清空旧帧')
                frame = self.sdk.MV_FRAME_OUT()
                start = time.perf_counter_ns()
                check(self.cam.MV_CC_SetCommandValue('TriggerSoftware'), '拍摄停稳验收图')
                command_done = time.perf_counter_ns()
                check(self.cam.MV_CC_GetImageBuffer(frame, 5000), '接收停稳图')
                gray, timing = self._copy_frame(frame, start, command_done, time.perf_counter_ns())
                timing['source'] = 'STOPPED'
                return gray, timing
            finally:
                check(self.cam.MV_CC_SetEnumValue('TriggerSource', previous), '恢复触发源')

    def _copy_frame(self, frame, start, command_done, received):
        s = self.sdk
        try:
            f = frame.stFrameInfo
            w, h = int(f.nWidth), int(f.nHeight)
            if f.enPixelType != s.PixelType_Gvsp_Mono8 or f.nFrameLen < w*h or f.nLostPacket:
                raise RuntimeError(f'帧格式/完整性异常 pixel={f.enPixelType} lost={f.nLostPacket}')
            gray = np.ctypeslib.as_array(C.cast(frame.pBufAddr, C.POINTER(C.c_ubyte)), shape=(w*h,)).reshape(h,w).copy()
            copied = time.perf_counter_ns()
            timing = {'trigger_ns': start, 'received_ns': received,
                      'trigger_command_ms': (command_done-start)/1e6,
                      'receive_wait_ms': (received-command_done)/1e6,
                      'trigger_to_frame_ms': (received-start)/1e6,
                      'copy_ms': (copied-received)/1e6,
                      'frame_num': int(f.nFrameNum),
                      'device_ticks': (int(f.nDevTimeStampHigh)<<32)+int(f.nDevTimeStampLow),
                      'exposure_us': self.info['ExposureTime'],
                      'exposure_timestamp_verified': False}
            return gray, timing
        finally:
            check(self.cam.MV_CC_FreeImageBuffer(frame), '释放图像缓存')

    def _enable_exposure_events(self):
        s = self.sdk
        callback_type = C.WINFUNCTYPE(None, C.POINTER(s.MV_EVENT_OUT_INFO), C.c_void_p)
        def on_event(pointer, user):
            event = pointer.contents
            value = dict(kind=bytes(event.EventName).split(b'\0')[0].decode('ascii', errors='replace'),
                         ticks=(int(event.nTimestampHigh)<<32)+int(event.nTimestampLow),
                         frame=(int(event.nBlockIdHigh)<<32)+int(event.nBlockIdLow))
            with self.event_lock:
                self.exposure_events.append(value)
                self.exposure_events = self.exposure_events[-32:]
        self.event_callback = callback_type(on_event)
        check(self.cam.MV_CC_RegisterAllEventCallBack(self.event_callback, None), '注册曝光区间事件')
        for selector in (3, 4):
            check(self.cam.MV_CC_SetEnumValue('EventSelector', selector), '选择曝光事件')
            check(self.cam.MV_CC_SetEnumValue('EventNotification', 1), '启用曝光事件')

    def sync_clock(self):
        frequency = int(self.info.get('GevTimestampTickFrequency', 0))
        if frequency <= 0:
            raise RuntimeError('相机时间戳频率不可用')
        samples = []
        for _ in range(3):
            start = time.perf_counter_ns()
            check(self.cam.MV_CC_SetCommandValue('GevTimestampControlLatch'), '锁存相机时钟')
            value = self.sdk.MVCC_INTVALUE_EX()
            check(self.cam.MV_CC_GetIntValueEx('GevTimestampValue', value), '读取相机时钟')
            end = time.perf_counter_ns()
            samples.append(dict(ticks=int(value.nCurValue), host_ns=(start+end)//2,
                                uncertainty_ms=(end-start)/2e6, frequency=frequency))
        return min(samples, key=lambda sample: sample['uncertainty_ms'])

    def clear_hardware_frames(self):
        with self.io_lock:
            check(self.cam.MV_CC_ClearImageBuffer(), '清空上周期触发帧')
            with self.event_lock:
                self.exposure_events.clear()
            return self.sync_clock()

    def wait_hardware(self, armed_clock, stop_config, timeout_ms=100):
        with self.io_lock:
            if not self.grabbing or self.trigger_source != 'Line0' or self.live_mode:
                raise RuntimeError('相机未处于Line0硬件触发状态')
            frame = self.sdk.MV_FRAME_OUT()
            start = time.perf_counter_ns()
            rc = self.cam.MV_CC_GetImageBuffer(frame, timeout_ms)
            if int(rc)&0xffffffff == 0x80000007:
                return None
            check(rc, '等待Line0触发帧')
            received = time.perf_counter_ns()
            gray, timing = self._copy_frame(frame, start, start, received)
            timing.update(source='HARDWARE', trigger_ns=None, trigger_to_frame_ms=None,
                          event_frame_verified=False, image_time_ns=None)
            # 不将GetImageBuffer调用起点误写为触发时刻。
            timing.pop('trigger_command_ms', None)
            ticks, frame_num = timing['device_ticks'], timing['frame_num']
            if ticks < armed_clock['ticks']:
                return None
            mapping = self.sync_clock()
            timing.update(clock_uncertainty_ms=mapping['uncertainty_ms'], clock_mapping=mapping,
                          sensor_shutter_mode=self.info.get('sensor_shutter_mode'))
            if self.timing_profile:
                with self.event_lock:
                    events = list(self.exposure_events)
                timing.update(frame_timeline(ticks, frame_num, events, self.timing_profile,
                                             self.info, mapping, received))
                if timing.get('event_frame_verified'):
                    configured = stop_config.exposure_offset_ms
                    verified = (stop_config.timing_verified and configured is not None
                                and abs(configured-timing['exposure_offset_ms']) <= self.timing_profile['pair_tolerance_ms'])
                    timing['exposure_timestamp_verified'] = verified
                    if not verified:
                        timing['image_time_ns'] = None
                        timing['timeline_error'] = '成像中点设置与实测曝光区间不一致'
            return gray, timing

    def setup_stop_output(self, stop_config):
        if not stop_config.driver_verified or stop_config.stop_value is None:
            raise RuntimeError('继电器驱动与停车逻辑值未核对')
        with self.io_lock:
            self.stop_output_ready = False
            check(self.cam.MV_CC_SetEnumValue('LineSelector', 1), '选择Line1')
            check(self.cam.MV_CC_SetBoolValue('StrobeEnable', False), '关闭曝光联动输出')
            # 已现场确认true刹车、false解除刹车；连接初始化直接解除刹车。
            # 此型号不支持UserOutputValue，使用LineInverter保持静态状态。
            self.stop_output_ready = True
            try:
                return self.write_stop_value(False)
            except Exception:
                self.stop_output_ready = False
                raise

    def write_stop_value(self, value):
        with self.io_lock:
            if type(value) is not bool or not self.opened or not self.stop_output_ready:
                raise RuntimeError('Line1输出参数或相机状态无效')
            check(self.cam.MV_CC_SetEnumValue('LineSelector', 1), '选择Line1')
            strobe = C.c_bool()
            check(self.cam.MV_CC_GetBoolValue('StrobeEnable', strobe), '读回Line1事件输出状态')
            if strobe.value:
                raise RuntimeError('Line1事件输出仍开启，禁止写入静态停车值')
            previous = C.c_bool()
            check(self.cam.MV_CC_GetBoolValue(STOP_OUTPUT_NODE, previous), '读取Line1反转值')
            previous_value = bool(previous.value)
            call_ns = time.perf_counter_ns()
            check(self.cam.MV_CC_SetBoolValue(STOP_OUTPUT_NODE, value), '写入Line1反转保持值')
            done_ns = time.perf_counter_ns()
            actual = C.c_bool()
            check(self.cam.MV_CC_GetBoolValue(STOP_OUTPUT_NODE, actual), '读回Line1反转保持值')
            if actual.value != value:
                raise RuntimeError('Line1保持值读回不一致')
            return dict(output_call_ns=call_ns, output_done_ns=done_ns, output_node=STOP_OUTPUT_NODE,
                        output_value=value, output_readback=bool(actual.value),
                        previous_output_value=previous_value, strobe_enabled=False,
                        logical_changed=previous_value != bool(actual.value),
                        voltage_edge_measured=False)

    def read_stop_value(self):
        """只读回 Line1 当前保持值，不写入。

        锁定期间用它巡检：如果寄存器被外部复位（软件还显示「已锁定」，实际刹车已松开），
        这是唯一能发现的办法。写回要留 io_write_* 事件，每 2 秒写一次会把日志刷满。
        """
        with self.io_lock:
            if not self.opened or not self.stop_output_ready:
                raise RuntimeError('相机状态无效，无法读回Line1')
            check(self.cam.MV_CC_SetEnumValue('LineSelector', 1), '选择Line1')
            value = C.c_bool()
            check(self.cam.MV_CC_GetBoolValue(STOP_OUTPUT_NODE, value), '读回Line1保持值')
            return bool(value.value)

    def setup_fault_output(self, idle_value=False):
        """把 Line2 配成静态输出，用于故障指示。

        与 Line1 的差别：Line2 是双向 GPIO（6-pin 的 pin3），必须显式设
        LineMode=Output(1)，否则它一直处于输入状态，线缆上没有任何输出。
        Line2 的参考地是 pin6（相机电源地），与 Line1 的 pin5（光耦地）不共地。
        """
        with self.io_lock:
            if not self.opened:
                raise RuntimeError('相机未连接，无法配置Line2')
            check(self.cam.MV_CC_SetEnumValue('LineSelector', 2), '选择Line2')
            check(self.cam.MV_CC_SetEnumValue('LineMode', 1), 'Line2设为输出模式')
            check(self.cam.MV_CC_SetBoolValue('StrobeEnable', False), '关闭Line2事件输出')
            check(self.cam.MV_CC_SetBoolValue(STOP_OUTPUT_NODE, idle_value), 'Line2置为无故障电平')
            self.fault_output_ready = True
            return dict(output_node='Line2', line_mode='Output', idle_value=idle_value)

    def write_fault_value(self, value):
        """写 Line2 故障位。与 Line1 同用 LineInverter 节点，靠 LineSelector 切换目标线。"""
        with self.io_lock:
            if type(value) is not bool or not self.opened or not self.fault_output_ready:
                raise RuntimeError('Line2故障输出参数或相机状态无效')
            check(self.cam.MV_CC_SetEnumValue('LineSelector', 2), '选择Line2')
            call_ns = time.perf_counter_ns()
            check(self.cam.MV_CC_SetBoolValue(STOP_OUTPUT_NODE, value), '写入Line2故障位')
            done_ns = time.perf_counter_ns()
            actual = C.c_bool()
            check(self.cam.MV_CC_GetBoolValue(STOP_OUTPUT_NODE, actual), '读回Line2故障位')
            if bool(actual.value) != value:
                raise RuntimeError('Line2故障位读回不一致')
            return dict(output_call_ns=call_ns, output_done_ns=done_ns, output_node='Line2',
                        fault_value=value, fault_readback=bool(actual.value),
                        voltage_edge_measured=False)

    def start_live(self):
        with self.io_lock:
            if self.trigger_source == 'Line0':
                raise RuntimeError('Line0触发模式下不允许实时取流覆盖触发设置')
            if not self.grabbing:
                raise RuntimeError('相机尚未连接')
            if self.live_mode:
                raise RuntimeError('相机已经处于实时取流状态')
            check(self.cam.MV_CC_StopGrabbing(), '切换实时取流前停止采集')
            self.grabbing = False
            try:
                check(self.cam.MV_CC_SetEnumValue('TriggerMode', 0), '开启连续采集模式')
                check(self.cam.MV_CC_StartGrabbing(), '开始实时取流')
                self.grabbing = True
                self.live_mode = True
            except Exception:
                # 模式切换中途失败时尽量回到单帧软件触发，避免留下半开状态。
                try:
                    check(self.cam.MV_CC_SetEnumValue('TriggerMode', 1), '回滚软件触发模式')
                    check(self.cam.MV_CC_StartGrabbing(), '回滚开始单帧采集')
                    self.grabbing = True
                except Exception:
                    self.grabbing = False
                self.live_mode = False
                raise

    def stream_frame(self, timeout_ms=1000):
        with self.io_lock:
            if not self.live_mode or not self.grabbing:
                raise RuntimeError('相机未处于实时取流状态')
            frame = self.sdk.MV_FRAME_OUT()
            started = time.perf_counter_ns()
            check(self.cam.MV_CC_GetImageBuffer(frame, timeout_ms), '实时接收图像')
            received = time.perf_counter_ns()
            return self._copy_frame(frame, started, started, received)

    def stop_live(self):
        with self.io_lock:
            if not self.live_mode:
                return
            try:
                if self.grabbing:
                    check(self.cam.MV_CC_StopGrabbing(), '停止实时取流')
                    self.grabbing = False
                check(self.cam.MV_CC_SetEnumValue('TriggerMode', 1), '恢复软件触发模式')
                check(self.cam.MV_CC_StartGrabbing(), '恢复单帧采集')
                self.grabbing = True
                self.live_mode = False
            except Exception:
                # 恢复失败时仍按实时模式保护句柄，直到停止重试或重新连接。
                self.live_mode = True
                self.grabbing = False
                raise

    def close(self):
        with self.io_lock:
            if self.cam is not None:
                if self.grabbing:
                    self.cam.MV_CC_StopGrabbing()
                if self.opened:
                    self.cam.MV_CC_CloseDevice()
                self.cam.MV_CC_DestroyHandle()
            self.cam = None
            self.grabbing = self.opened = self.live_mode = False
            self.stop_output_ready = False
            if self.initialized and self.sdk:
                self.sdk.MvCamera.MV_CC_Finalize()
            self.initialized = False
