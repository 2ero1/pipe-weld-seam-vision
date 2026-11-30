"""钢管光轴对中辅助：外圆沿用主算法，内亮圆用环带统计估计。"""
from __future__ import annotations
import math
import cv2
import numpy as np

def estimate(gray: np.ndarray, outer: tuple[float, float, float]):
    cx, cy, radius = outer
    h, w = gray.shape
    yy, xx = np.indices((h, w), dtype=np.float32)
    d = np.hypot(xx-cx, yy-cy)
    # 只在中心亮区搜索实际边界，不再用外圆半径的固定比例画假圆。
    search = d <= radius * 0.68
    vals = gray[search].astype(np.float32)
    # 目标是用户框出的高亮核心边界；低分位会把外侧灰色过渡区连进来。
    threshold = float(np.percentile(vals, 83)) if vals.size else 0.0
    mask = (search & (gray >= threshold)).astype(np.uint8) * 255
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((9, 9), np.uint8))
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
    candidate = max(contours, key=cv2.contourArea) if contours else None
    fitted_radius = radius * 0.5
    if candidate is not None and cv2.contourArea(candidate) > math.pi * radius * radius * 0.03:
        if len(candidate) >= 5:
            (ecx, ecy), (a, b), _ = cv2.fitEllipse(candidate)
            icx, icy = float(ecx), float(ecy)
            fitted_radius = float((a + b) / 4.0)
        else:
            (ecx, ecy), fitted_radius = cv2.minEnclosingCircle(candidate)
            icx, icy = float(ecx), float(ecy)
    else:
        icx, icy = cx, cy
    band = (d >= max(1.0, fitted_radius*0.75)) & (d <= fitted_radius*1.25)
    weights = np.maximum(gray.astype(np.float32)-threshold, 1.0) * mask
    total = float(weights.sum())
    quality = min(1.0, float(cv2.contourArea(candidate))/max(1.0, math.pi*fitted_radius*fitted_radius)) if candidate is not None else 0.0
    dx, dy = icx-cx, icy-cy
    preview = cv2.cvtColor(gray, cv2.COLOR_GRAY2BGR)
    cv2.circle(preview,(round(cx),round(cy)),round(radius),(0,255,255),5,cv2.LINE_AA)
    cv2.circle(preview,(round(icx),round(icy)),max(3,round(fitted_radius)),(255,120,0),4,cv2.LINE_AA)
    cv2.drawMarker(preview,(round(cx),round(cy)),(0,0,255),cv2.MARKER_CROSS,32,3,cv2.LINE_AA)
    cv2.drawMarker(preview,(round(icx),round(icy)),(255,0,0),cv2.MARKER_TILTED_CROSS,32,3,cv2.LINE_AA)
    cv2.line(preview,(round(cx),round(cy)),(round(icx),round(icy)),(0,255,0),3,cv2.LINE_AA)
    status='稳定' if quality>=0.35 else '内圆虚焦/纹理不足'
    mark='OK' if quality>=0.35 else 'CHECK'
    cv2.putText(preview,f'{mark} dx={dx:.1f}px dy={dy:.1f}px',(30,55),cv2.FONT_HERSHEY_SIMPLEX,1.2,(0,255,0),3,cv2.LINE_AA)
    return dict(outer_center_x_px=cx,outer_center_y_px=cy,inner_center_x_px=icx,inner_center_y_px=icy,inner_radius_px=fitted_radius,offset_x_px=dx,offset_y_px=dy,center_distance_px=math.hypot(dx,dy),quality=quality,threshold=threshold,status=status,preview=preview)
