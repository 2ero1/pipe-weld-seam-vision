"""安装后离线验收：不连接相机、不发送Line1、不依赖开发环境。"""
import argparse
import ctypes as C
import hashlib
import json
import os
from pathlib import Path
import struct
import sys
import tempfile

from runtime.paths import APP_ROOT as ROOT


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--output',required=True)
    args=parser.parse_args()
    out=Path(args.output);out.mkdir(parents=True,exist_ok=True)
    report=dict(passed=False,root=str(ROOT),python=sys.version,checks=[])
    try:
        assert sys.version_info[:2]==(3,11) and struct.calcsize('P')==8,'需要Python 3.11 x64'
        assert (ROOT/'python/python311.dll').is_file(),'缺少python311.dll'
        import cv2
        import numpy as np
        from runtime.install_paths import config_root
        from control.motion import MotionConfig,validate_config
        from control.io_stop import StopConfig,validate_stop
        from presentation.image_text import draw_text,graphics
        from detection import main as algorithm
        from detection.seam import render_seam,SeamConfig
        config=json.loads((config_root(ROOT)/'config.json').read_text(encoding='utf-8-sig'))
        validate_config(MotionConfig(**config['motion']));validate_stop(StopConfig(**config['io_stop']))
        assert type(config['save_images']) is bool
        report['checks'].append('完整Python、OpenCV/NumPy及当前配置通过')
        sample=ROOT/'assets/acceptance/048.png'
        gray=algorithm.read_gray(sample)

        row,debug=algorithm.analyze_frame(gray,algorithm.CircleFitConfig(),SeamConfig(**config['seam']),'安装验收')
        # 验收基线（1.1.6 标定）：assets/acceptance/048.png 外圆 R≈404.6、极性 1.00、焊缝 36.6°。
        # 只校验「有没有跑偏」，不绑定具体实现：角度给 ±2° 容差，状态接受 MATCHED/LOCATED。
        angle=row.get('seam_angle_deg')
        assert row.get('circle_status')=='PASS',('基准图外圆失败',row.get('circle_status'),row.get('error'))
        assert abs(row['radius_px']-404.6)<=10.0,('基准图外圆半径偏离',row['radius_px'])
        assert row['circle_polarity']>=0.90,('基准图外圆极性不足',row['circle_polarity'])
        assert row.get('seam_status') in ('MATCHED','LOCATED'),('基准图未测出焊缝',row.get('seam_status'),row.get('seam_error'))
        assert angle is not None and abs((angle-36.6+180)%360-180)<=2.0,('基准图测角偏离',angle)
        preview=render_seam(gray,debug['circle'],row,debug['seam'],SeamConfig(**config['seam']))
        draw_text(preview,f'焊缝 {angle:.2f}° · 候选与最终结果',(18,30),size=20)
        algorithm.write_image(out/'中文叠字验收.jpg',preview)
        # 验证字体真正具有中文字形，不能用文字字符串正确代替字形验收。
        api=graphics();dc=api.CreateCompatibleDC(None)
        face=api.CreateFontW(-20,0,0,0,400,0,0,0,1,0,0,4,0,'Noto Sans CJK SC')
        old=api.SelectObject(dc,face)
        try:
            text='焊缝候选结果°';glyphs=(C.c_ushort*len(text))()
            api.GetGlyphIndicesW.argtypes=[C.c_void_p,C.c_wchar_p,C.c_int,C.POINTER(C.c_ushort),C.c_uint]
            api.GetGlyphIndicesW.restype=C.c_uint
            result=api.GetGlyphIndicesW(dc,text,len(text),glyphs,1)
            assert result!=0xffffffff and all(v!=0xffff for v in glyphs),'随包中文字体缺少字形'
        finally:
            api.SelectObject(dc,old);api.DeleteObject(face);api.DeleteDC(dc)
        report.update(angle_deg=row['seam_angle_deg'],glyphs=list(glyphs),opencv=cv2.__version__,numpy=np.__version__)
        report['checks'].append(f'真实样本测角{angle:.2f}°（基线36.6°±2°）与中文绘图通过')
        # 只加载SDK并初始化/释放；不枚举连接设备，不改变任何相机输出。
        from acquisition.camera import load_sdk,check
        sdk=load_sdk();check(sdk.MvCamera.MV_CC_Initialize(),'安装SDK初始化')
        try:
            buf=C.create_unicode_buffer(32768)
            get=C.windll.kernel32.GetModuleFileNameW;get.argtypes=[C.c_void_p,C.c_wchar_p,C.c_uint];get.restype=C.c_uint
            assert get(sdk.MvCamCtrldll._handle,buf,len(buf))
            loaded=Path(buf.value).resolve();expected=(ROOT/'vendor/MVS/Runtime/Win64_x64/MvCameraControl.dll').resolve()
            assert loaded==expected,('误用系统MVS运行库',str(loaded))
            report['sdk_path']=str(loaded);report['sdk_version']=sdk.MvCamera.MV_CC_GetSDKVersion()
        finally:check(sdk.MvCamera.MV_CC_Finalize(),'安装SDK释放')
        report['checks'].append('MVS从安装包内加载并初始化通过；未连接相机')
        # 保留原图、候选、最终图的存储规则单独由服务交互回归验证。
        with tempfile.TemporaryDirectory(prefix='中文 路径 ',dir=out) as tmp:
            path=Path(tmp)/'配置.json';path.write_text(json.dumps(config,ensure_ascii=False),encoding='utf-8')
            assert json.loads(path.read_text(encoding='utf-8'))==config
            image=Path(tmp)/'原图.png';algorithm.write_image(image,gray);assert np.array_equal(algorithm.read_gray(image),gray)
        report['checks'].append('中文空格路径、UTF-8配置与无损图片读写通过')
        report.update(passed=True,hardware_connected=False,line1_writes=0)
    except Exception as exc:
        report['error']=str(exc)
    (out/'preflight.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps({k:v for k,v in report.items() if k not in ('model','glyphs')},ensure_ascii=False))
    return 0 if report['passed'] else 1

if __name__=='__main__':
    sys.stdout.reconfigure(encoding='utf-8');sys.stderr.reconfigure(encoding='utf-8')
    raise SystemExit(main())
