"""使用Windows Unicode字体绘制BGR图像文字，无额外Python依赖。"""
import ctypes as C
from ctypes import wintypes as W
from functools import lru_cache
import os
from pathlib import Path

import cv2
import numpy as np
from runtime.paths import ASSET_ROOT


class BitmapInfo(C.Structure):
    _fields_ = [('size', W.DWORD), ('width', W.LONG), ('height', W.LONG),
                ('planes', W.WORD), ('bits', W.WORD), ('compression', W.DWORD),
                ('image_bytes', W.DWORD), ('xppm', W.LONG), ('yppm', W.LONG),
                ('colors_used', W.DWORD), ('colors_important', W.DWORD)]


@lru_cache(maxsize=1)
def graphics():
    if os.name != 'nt':
        raise RuntimeError('此中文绘图器需要Windows；其他平台请使用CJK字体和Unicode绘图器')
    api = C.WinDLL('gdi32', use_last_error=True)
    font = ASSET_ROOT/'fonts/NotoSansCJKsc-Regular.otf'
    if font.exists():
        api.AddFontResourceExW.argtypes=[W.LPCWSTR,W.DWORD,C.c_void_p]
        api.AddFontResourceExW.restype=C.c_int
        if not api.AddFontResourceExW(str(font), 0x10, None):
            raise RuntimeError('随包中文字体加载失败：'+str(font))
    specs = {
        'CreateCompatibleDC': ([W.HDC], W.HDC),
        'CreateDIBSection': ([W.HDC, C.POINTER(BitmapInfo), W.UINT, C.POINTER(C.c_void_p), W.HANDLE, W.DWORD], W.HBITMAP),
        'CreateFontW': ([C.c_int]*5+[W.DWORD]*8+[W.LPCWSTR], W.HFONT),
        'SelectObject': ([W.HDC, W.HANDLE], W.HANDLE),
        'SetTextColor': ([W.HDC, W.DWORD], W.DWORD),
        'SetBkMode': ([W.HDC, C.c_int], C.c_int),
        'TextOutW': ([W.HDC, C.c_int, C.c_int, W.LPCWSTR, C.c_int], W.BOOL),
        'GdiFlush': ([], W.BOOL),
        'DeleteObject': ([W.HANDLE], W.BOOL),
        'DeleteDC': ([W.HDC], W.BOOL),
    }
    for name, (args, result) in specs.items():
        fn = getattr(api, name)
        fn.argtypes, fn.restype = args, result
    return api


def draw_text(image, text, at, color=(0, 255, 0), size=18, font='Microsoft YaHei'):
    """原地写入文字；at为左下方基准点，color沿用OpenCV的BGR顺序。"""
    if image.dtype != np.uint8 or image.ndim != 3 or image.shape[2] != 3:
        raise ValueError('文字绘制输入必须为uint8 BGR图像')
    if not isinstance(text, str) or size <= 0:
        raise ValueError('文字必须为Unicode字符串，字号必须大于0')
    api = graphics()
    if font == 'Microsoft YaHei' and (ASSET_ROOT/'fonts/NotoSansCJKsc-Regular.otf').exists():
        font = 'Noto Sans CJK SC'
    h, w = image.shape[:2]
    pixels = cv2.cvtColor(image, cv2.COLOR_BGR2BGRA)
    info = BitmapInfo(C.sizeof(BitmapInfo), w, -h, 1, 32, 0, pixels.nbytes, 0, 0, 0, 0)
    dc = bitmap = face = old_bitmap = old_face = None
    bits = C.c_void_p()
    try:
        dc = api.CreateCompatibleDC(None)
        bitmap = api.CreateDIBSection(dc, C.byref(info), 0, C.byref(bits), None, 0)
        face = api.CreateFontW(-int(size), 0, 0, 0, 400, 0, 0, 0, 1, 0, 0, 4, 0, font)
        if not dc or not bitmap or not bits.value or not face:
            raise C.WinError(C.get_last_error())
        old_bitmap = api.SelectObject(dc, bitmap)
        old_face = api.SelectObject(dc, face)
        C.memmove(bits, pixels.ctypes.data, pixels.nbytes)
        blue, green, red = map(int, color)
        api.SetTextColor(dc, red | (green << 8) | (blue << 16))
        api.SetBkMode(dc, 1)  # 透明文字背景
        length = len(text.encode('utf-16-le'))//2
        if not api.TextOutW(dc, int(at[0]), max(0, int(at[1])-int(size)), text, length):
            raise C.WinError(C.get_last_error())
        api.GdiFlush()
        C.memmove(pixels.ctypes.data, bits, pixels.nbytes)
        image[:] = pixels[:, :, :3]
        return image
    finally:
        if old_face:
            api.SelectObject(dc, old_face)
        if old_bitmap:
            api.SelectObject(dc, old_bitmap)
        if face:
            api.DeleteObject(face)
        if bitmap:
            api.DeleteObject(bitmap)
        if dc:
            api.DeleteDC(dc)


def draw_text_many(image, items):
    """一次 GDI 会话写多行文字；items 为 (text, at, color, size) 或 (text, at, color, size, font)。

    每次 draw_text 都要把整幅图拷进 DIB 再拷回，图越大越贵；证据板要写十来行字，
    合并成一次可省掉十几毫秒，而这几毫秒直接占用单帧处理时间。
    """
    if image.dtype != np.uint8 or image.ndim != 3 or image.shape[2] != 3:
        raise ValueError('文字绘制输入必须为uint8 BGR图像')
    if not items:
        return image
    api = graphics()
    default_font = 'Microsoft YaHei'
    if (ASSET_ROOT/'fonts/NotoSansCJKsc-Regular.otf').exists():
        default_font = 'Noto Sans CJK SC'
    h, w = image.shape[:2]
    pixels = cv2.cvtColor(image, cv2.COLOR_BGR2BGRA)
    info = BitmapInfo(C.sizeof(BitmapInfo), w, -h, 1, 32, 0, pixels.nbytes, 0, 0, 0, 0)
    dc = bitmap = old_bitmap = None
    faces = {}
    bits = C.c_void_p()
    try:
        dc = api.CreateCompatibleDC(None)
        bitmap = api.CreateDIBSection(dc, C.byref(info), 0, C.byref(bits), None, 0)
        if not dc or not bitmap or not bits.value:
            raise C.WinError(C.get_last_error())
        old_bitmap = api.SelectObject(dc, bitmap)
        C.memmove(bits, pixels.ctypes.data, pixels.nbytes)
        api.SetBkMode(dc, 1)
        for item in items:
            text, at, color, size = item[:4]
            font = item[4] if len(item) > 4 else default_font
            if not isinstance(text, str) or not text:
                continue
            key = (int(size), font)
            face = faces.get(key)
            if face is None:
                face = api.CreateFontW(-int(size), 0, 0, 0, 400, 0, 0, 0, 1, 0, 0, 4, 0, font)
                if not face:
                    raise C.WinError(C.get_last_error())
                faces[key] = face
            api.SelectObject(dc, face)
            blue, green, red = map(int, color)
            api.SetTextColor(dc, red | (green << 8) | (blue << 16))
            length = len(text.encode('utf-16-le'))//2
            if not api.TextOutW(dc, int(at[0]), max(0, int(at[1])-int(size)), text, length):
                raise C.WinError(C.get_last_error())
        api.GdiFlush()
        C.memmove(pixels.ctypes.data, bits, pixels.nbytes)
        image[:] = pixels[:, :, :3]
        return image
    finally:
        if old_bitmap:
            api.SelectObject(dc, old_bitmap)
        for face in faces.values():
            api.DeleteObject(face)
        if bitmap:
            api.DeleteObject(bitmap)
        if dc:
            api.DeleteDC(dc)
