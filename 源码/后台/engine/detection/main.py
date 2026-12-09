from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import time
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path

import cv2
import numpy as np

from detection import circle_fit
from detection.seam import SeamConfig, detect_seam, save_seam_debug
from control.motion import load_motion_config, plan_braking


SUPPORTED_SUFFIXES = {".bmp", ".png", ".jpg", ".jpeg", ".tif", ".tiff"}
HOST_CLOCK_ID = 'host-monotonic:'+str(uuid.uuid4())


@dataclass(frozen=True)
class CircleFitConfig:
    # 现行判据：外圆是「内侧亮、外侧暗」的最外径向阶跃
    min_polarity: float = 0.80          # 整圈满足内亮外暗的角度占比下限
    max_median_residual_px: float = 4.5
    # 残差还要看占半径的比例：相机不完全在管轴线上时管端呈椭圆（实测长短轴差 4.2%），
    # 圆模型残差 6 px 是几何必然，不是拟合失败。实际门槛取两者较大值。
    # 1.1.23：现场一批图外缘是 50~60 px 缓坡，阶跃定位本身有 ±8 px 抖动；
    # 按误差预算放宽到 3.3%R（R=390 时 12.9 px ≈ 1.9°，仍在 ±3° 规格内）。
    # 84 帧历史样本最大只有 0.64%R，这条放宽对它们没有任何影响。
    # 超过 2.5%R 的会在结果里打 circle_geometry_warning，提示这一根的圆拟合偏差偏大，
    # 角度可能带 1~2° 附加误差，需要人工看一眼结果图。
    max_residual_ratio: float = 0.033
    geometry_warn_ratio: float = 0.025
    # 1.1.23：管顶若被后面的背光窗挡住，能取到阶跃的角度本来就只有 230~260°；
    # 84 帧历史样本最低 285°，降到 200° 对它们没有影响。
    # 1.1.24：内壁被黑斑遮挡时有效弧段可能只剩 120~180°。圆心由内孔给出后，
    # 120° 的弧段已经足以把半径定到亚像素（弧段越长权重越高，这里只做下限）。
    min_arc_coverage_deg: float = 120.0
    min_inlier_ratio: float = 0.30
    # 以下字段为 1.1.5 及更早版本遗留，保留以兼容现场 config.json，不再参与计算
    preview_max_side: int = 1800
    min_radius_ratio: float = 0.07
    max_radius_ratio: float = 0.23
    radial_search_ratio: float = 0.18
    min_radial_search_px: int = 70
    outer_peak_relative_strength: float = 0.42
    ransac_iterations: int = 1600
    ransac_residual_px: float = 4.0
    edge_check_offset_px: float = 6.0
    min_outward_contrast: float = 8.0
    min_background_gray: float = 30.0
    min_outer_support_deg: float = 90.0


def read_gray(path: Path) -> np.ndarray:
    data = np.fromfile(path, dtype=np.uint8)
    image = cv2.imdecode(data, cv2.IMREAD_GRAYSCALE)
    if image is None:
        raise ValueError("无法读取图像")
    return image


def write_image(path: Path, image: np.ndarray) -> None:
    suffix = path.suffix.lower() or ".png"
    ok, encoded = cv2.imencode(suffix, image)
    if not ok:
        raise ValueError(f"无法编码结果图：{suffix}")
    encoded.tofile(path)


def make_preview(
    gray: np.ndarray,
    circle: tuple[float, float, float],
    points: np.ndarray,
    inliers: np.ndarray,
    status_text: str,
    max_side: int = 1920,
) -> np.ndarray:
    image = cv2.cvtColor(gray, cv2.COLOR_GRAY2BGR)
    cx, cy, radius = circle
    for x, y in points[inliers][::4]:
        cv2.circle(image, (round(x), round(y)), 3, (0, 180, 0), -1, cv2.LINE_AA)
    cv2.circle(image, (round(cx), round(cy)), round(radius), (0, 255, 255), 8, cv2.LINE_AA)
    cv2.drawMarker(image, (round(cx), round(cy)), (0, 0, 255),
                   cv2.MARKER_CROSS, 50, 6, cv2.LINE_AA)
    cv2.putText(image, status_text, (40, 80), cv2.FONT_HERSHEY_SIMPLEX, 1.8,
                (0, 255, 255), 4, cv2.LINE_AA)
    scale = min(1.0, max_side / max(image.shape[:2]))
    return cv2.resize(image, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)


def resize_for_debug(image: np.ndarray, max_side: int = 1920) -> np.ndarray:
    scale = min(1.0, max_side / max(image.shape[:2]))
    return cv2.resize(image, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)


def save_debug_images(
    gray: np.ndarray,
    debug_dir: Path,
    initial: tuple[float, float, float],
    points: np.ndarray,
    inliers: np.ndarray,
    final_circle: tuple[float, float, float],
    config: CircleFitConfig,
) -> None:
    debug_dir.mkdir(parents=True, exist_ok=True)
    init_cx, init_cy, init_radius = initial

    stage1 = cv2.cvtColor(gray, cv2.COLOR_GRAY2BGR)
    cv2.circle(stage1, (round(init_cx), round(init_cy)), round(init_radius),
               (0, 255, 255), 7, cv2.LINE_AA)
    cv2.putText(stage1, f"POLARITY SEARCH  R={init_radius:.1f}px", (40, 80),
                cv2.FONT_HERSHEY_SIMPLEX, 1.7, (0, 255, 255), 4, cv2.LINE_AA)
    write_image(debug_dir / "01_initial_and_search.png", resize_for_debug(stage1))

    stage2 = cv2.cvtColor(gray, cv2.COLOR_GRAY2BGR)
    for x, y in points[np.isfinite(points[:, 0])]:
        cv2.circle(stage2, (round(x), round(y)), 4, (0, 128, 255), -1, cv2.LINE_AA)
    cv2.putText(stage2, f"BRIGHT->DARK EDGE POINTS={len(points)}", (40, 80),
                cv2.FONT_HERSHEY_SIMPLEX, 1.7, (0, 128, 255), 4, cv2.LINE_AA)
    write_image(debug_dir / "02_selected_edges.png", resize_for_debug(stage2))

    stage3 = cv2.cvtColor(gray, cv2.COLOR_GRAY2BGR)
    for x, y in points[~inliers][::2]:
        cv2.circle(stage3, (round(x), round(y)), 4, (0, 0, 255), -1, cv2.LINE_AA)
    for x, y in points[inliers][::2]:
        cv2.circle(stage3, (round(x), round(y)), 4, (0, 200, 0), -1, cv2.LINE_AA)
    cx, cy, radius = final_circle
    cv2.circle(stage3, (round(cx), round(cy)), round(radius), (0, 255, 255), 7, cv2.LINE_AA)
    cv2.putText(stage3, f"GREEN=INLIER  RED=REJECTED  R={radius:.1f}px", (40, 80),
                cv2.FONT_HERSHEY_SIMPLEX, 1.7, (0, 255, 255), 4, cv2.LINE_AA)
    write_image(debug_dir / "03_ransac_inliers.png", resize_for_debug(stage3))


def make_contact_sheet(preview_paths: list[Path], output_path: Path) -> None:
    thumbs = []
    for path in preview_paths:
        data = np.fromfile(path, dtype=np.uint8)
        image = cv2.imdecode(data, cv2.IMREAD_COLOR)
        if image is None:
            continue
        scale = min(1.0, 720 / image.shape[1])
        thumbs.append(cv2.resize(image, None, fx=scale, fy=scale,
                                 interpolation=cv2.INTER_AREA))
    if not thumbs:
        return
    columns = 3
    cell_width = max(image.shape[1] for image in thumbs)
    cell_height = max(image.shape[0] for image in thumbs)
    rows = math.ceil(len(thumbs) / columns)
    sheet = np.zeros((rows * cell_height, columns * cell_width, 3), dtype=np.uint8)
    for index, image in enumerate(thumbs):
        row, column = divmod(index, columns)
        sheet[row * cell_height:row * cell_height + image.shape[0],
              column * cell_width:column * cell_width + image.shape[1]] = image
    write_image(output_path, sheet)


def imaging_brightness(gray: np.ndarray, cx: float, cy: float, radius: float):
    """内壁环带的亮度指标，供现场判断光源是否还停在标定亮度上。

    口径：圆心起 0.10R~0.85R 的环带（避开内孔高光和管壁边缘），取 P95 与
    饱和占比。这个口径是拿 11-23~11-26 09:54 的 75 帧样本反推出来的：
    标定状态下 P95=255、饱和 9.0~9.5%；11-26 10:23 光源调暗后 P95=209、
    饱和 0%，同一批参数立刻判错三根（61788 / cd2ee / a133）。

    为什么不能用整帧或画面中心一块：管外有大面积背光窗，会把 P95 顶到 255，
    指标完全失去分辨力（实测老图与调暗帧的整帧 p99 都是 205~255，看不出差别）。

    代价：只在 0.85R 的外接方框内建掩膜，约 1~2 ms。
    """
    h, w = gray.shape
    hi = 0.85 * radius
    lo = 0.10 * radius
    x0, x1 = max(0, int(cx - hi)), min(w, int(cx + hi) + 1)
    y0, y1 = max(0, int(cy - hi)), min(h, int(cy + hi) + 1)
    if x1 <= x0 or y1 <= y0 or radius <= 0:
        return 0.0, 0.0
    sub = gray[y0:y1, x0:x1]
    yy, xx = np.ogrid[(y0 - cy):(y1 - cy), (x0 - cx):(x1 - cx)]
    d2 = xx * xx + yy * yy
    mask = (d2 <= hi * hi) & (d2 >= lo * lo)
    vals = sub[mask]
    if vals.size == 0:
        return 0.0, 0.0
    return float(np.percentile(vals, 95)), float((vals >= 250).mean() * 100.0)


def analyze_frame(gray: np.ndarray, config: CircleFitConfig,
                  seam_config: SeamConfig | None = None, frame_id: str | None = None):
    """纯内存计算入口，供文件批处理及相机收帧回调复用；不先存调试图。"""
    started_ns = time.perf_counter_ns()
    fit = circle_fit.find_outer_circle(gray)
    circle_done_ns = time.perf_counter_ns()

    cx, cy, radius = fit["center"][0], fit["center"][1], fit["radius"]
    inner_p95, saturation_pct = imaging_brightness(gray, cx, cy, radius)
    coverage = fit["coverage_deg"]
    median_residual = fit["residual_px"]
    residual_allowance = max(config.max_median_residual_px, config.max_residual_ratio * radius)
    residual_ratio = median_residual / radius if radius else 0.0
    # 极性取「固定窄带」与「按半径比例宽带」的较大者：前者认锐利边缘，后者认缓坡边缘。
    polarity_wide = float(fit.get("polarity_wide", 0.0))
    # 再并上「只判边缘角度」的极性：遮挡段内外都黑，不该由它否决整根管
    polarity_edge = float(fit.get("polarity_edge", 0.0))
    polarity_used = max(float(fit["polarity"]), polarity_wide, polarity_edge)
    passed = (polarity_used >= config.min_polarity
              and median_residual <= residual_allowance
              and coverage >= config.min_arc_coverage_deg
              and fit["inlier_ratio"] >= config.min_inlier_ratio)
    # 只表示「外圆拟合是否合格」，与焊缝结论无关；焊缝看 seam_status。
    circle_status = "PASS" if passed else "REVIEW"
    # 绝对值超标但比例合格：放行，但把这件事写进结果，事后能看出这一根是椭圆视角。
    residual_relative_only = bool(passed and median_residual > config.max_median_residual_px)
    # 偏差偏大（但仍在误差预算内）：放行 + 打标，现场据此决定要不要人工复核这一帧。
    geometry_warning = bool(passed and residual_ratio > config.geometry_warn_ratio)
    row = {
        "frame_id": frame_id or str(uuid.uuid4()),
        "circle_status": circle_status,
        "initial_center_x_px": round(fit["center"][0], 3),
        "initial_center_y_px": round(fit["center"][1], 3),
        "initial_radius_px": round(radius, 3),
        "center_x_px": round(cx, 3),
        "center_y_px": round(cy, 3),
        "radius_px": round(radius, 3),
        "diameter_px": round(2.0 * radius, 3),
        "arc_coverage_deg": round(coverage, 1),
        "inlier_points": int(np.count_nonzero(fit["arc_mask"])),
        "median_residual_px": round(median_residual, 3),
        "residual_allowance_px": round(residual_allowance, 3),
        "residual_ratio": round(residual_ratio, 5),
        "residual_relative_only": residual_relative_only,
        "circle_geometry_warning": geometry_warning,
        "p95_residual_px": round(fit["p95_residual_px"], 3),
        "outer_support_deg": round(polarity_used * 360.0, 1),
        "circle_polarity": round(fit["polarity"], 4),
        "circle_shape": fit.get("shape", "circle"),
        "circle_axis_ratio": round(float(fit.get("axis_ratio", 1.0)), 4),
        "circle_polarity_edge": round(polarity_edge, 4),
        "circle_bore_fallback": bool(fit.get("bore_fallback", False)),
        "circle_polarity_wide": round(polarity_wide, 4),
        "circle_polarity_used": round(polarity_used, 4),
        # 成像亮度（诊断字段，不参与判决）：光源偏离标定亮度时判据会整体漂移，
        # 现场据此决定调光源还是改曝光，不必等判错再回查。
        "image_inner_p95": round(inner_p95, 1),
        "image_saturation_pct": round(saturation_pct, 2),
        "error": "" if passed else (
            f"外圆几何或内亮外暗极性证据不足，停止测角"
            f"（极性 {polarity_used:.2f} < {config.min_polarity:.2f}，残差 "
            f"{median_residual:.2f}px 允许 {residual_allowance:.2f}px，"
            f"覆盖 {coverage:.0f}° / 内点 {fit['inlier_ratio']:.2f}）"),
    }
    seam_debug = {}
    if seam_config is not None:
        if passed:
            seam_result, seam_debug = detect_seam(gray, (cx, cy, radius), seam_config)
        else:
            seam_result = {"seam_status": "SKIPPED", "seam_error": "外圆质量未通过，停止测角",
                           "seam_angle_deg": None}
            seam_debug = {}
        row.update(seam_result)
    done_ns = time.perf_counter_ns()
    tm = fit["timings_ms"]
    row.update(algorithm_started_ns=started_ns, algorithm_done_ns=done_ns,
               initial_circle_ms=tm["initial"], edge_collect_ms=tm["edge"],
               circle_fit_ms=tm["fit"], circle_quality_ms=tm["quality"],
               circle_compute_ms=(circle_done_ns - started_ns) / 1e6,
               seam_compute_ms=(done_ns - circle_done_ns) / 1e6,
               algorithm_compute_ms=(done_ns - started_ns) / 1e6)
    debug = dict(initial=(cx, cy, radius), points=fit["points"], inliers=fit["arc_mask"],
                 circle=(cx, cy, radius), fit=fit, seam=seam_debug)
    return row, debug


def predict_for_frame(row, capture, motion_config):
    """必须紧贴真实发送边界调用；调用后若排队/存图，再发送前需要重新计算。"""
    return plan_braking(row.get('seam_angle_deg'),row.get('seam_status'),row['frame_id'],
                        capture,motion_config,row['algorithm_done_ns'],time.perf_counter_ns(),HOST_CLOCK_ID)


def process_image(path: Path, output_dir: Path, config: CircleFitConfig,
                  seam_config: SeamConfig | None = None, motion_config=None) -> dict[str, object]:
    load_started_ns = time.perf_counter_ns()
    gray = read_gray(path)
    loaded_ns = time.perf_counter_ns()
    row, debug = analyze_frame(gray, config, seam_config)
    row.update(file=path.name, file_decode_ms=(loaded_ns - load_started_ns) / 1e6)
    if motion_config is not None and seam_config is not None:
        prediction = predict_for_frame(row, None, motion_config)
        row.update(prediction)
        # 离线诊断记录，不是发送到机械的消息。
        (output_dir / f'{path.stem}_timing.json').write_text(
            json.dumps(prediction, ensure_ascii=False, indent=2), encoding='utf-8')
    debug_started_ns = time.perf_counter_ns()
    circle = debug['circle']
    save_debug_images(gray, output_dir / 'debug' / path.stem, debug['initial'], debug['points'],
                      debug['inliers'], circle, config)
    cx, cy, radius = circle
    preview = make_preview(gray, circle, debug['points'], debug['inliers'],
                           f"{row['circle_status']}  C=({cx:.1f},{cy:.1f})  R={radius:.1f}px  "
                           f"POLARITY={row['circle_polarity']:.2f}")
    write_image(output_dir / f'{path.stem}_circle.png', preview)
    if seam_config is not None:
        seam_preview = save_seam_debug(gray, circle, row, debug['seam'],
                                       output_dir / 'debug' / path.stem, path.name)
        write_image(output_dir / f'{path.stem}_seam.png', seam_preview)
    row['debug_export_ms'] = (time.perf_counter_ns() - debug_started_ns) / 1e6
    return row


def choose_input_folder() -> Path | None:
    import tkinter as tk
    from tkinter import filedialog

    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    selected = filedialog.askdirectory(title="选择包含待检测图片的文件夹")
    root.destroy()
    return Path(selected) if selected else None


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="圆柱外圆拟合与近端焊缝定位、测角")
    parser.add_argument("--input", type=Path, help="图片文件夹；不填写时弹出选择框")
    parser.add_argument("--output", type=Path, help="结果目录；默认保存到 work/results")
    parser.add_argument("--circle-only", action="store_true", help="只运行第一步外圆拟合")
    parser.add_argument("--motion-config", type=Path, help="运动及制动配置；默认程序目录 motion_config.json")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    interactive = args.input is None
    input_dir = args.input or choose_input_folder()
    if input_dir is None:
        print("未选择文件夹，任务已取消。")
        return 1
    input_dir = input_dir.resolve()
    if not input_dir.is_dir():
        print(f"输入目录不存在：{input_dir}")
        return 2

    images = sorted(
        path for path in input_dir.iterdir() if path.is_file() and path.suffix.lower() in SUPPORTED_SUFFIXES
    )
    if not images:
        print(f"目录中没有支持的图片：{input_dir}")
        return 3

    project_dir = Path(__file__).resolve().parent
    try:
        seam_config = None if args.circle_only else SeamConfig()
        motion_config = None if args.circle_only else load_motion_config(args.motion_config)
    except (ValueError, OSError) as exc:
        print(f"无法启动：{exc}")
        return 6
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    output_dir = (args.output or project_dir / "work" / "results" / timestamp).resolve()
    output_dir.mkdir(parents=True, exist_ok=False)
    config = CircleFitConfig()
    run_config = {
        "circle": asdict(config),
        "seam": asdict(seam_config) if seam_config is not None else None,
        "angle_convention": "image_up_0_clockwise_360",
        "motion": asdict(motion_config) if motion_config is not None else None,
        "timing_mode": "OFFLINE_IMAGE",
        "source_sha256": {name: hashlib.sha256((project_dir/name).read_bytes()).hexdigest()
                          for name in ("main.py", "seam.py", "seam_edge.py", "circle_fit.py", "motion.py")},
    }
    (output_dir / "run_config.json").write_text(
        json.dumps(run_config, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    rows: list[dict[str, object]] = []
    preview_paths: list[Path] = []
    seam_paths: list[Path] = []

    print(f"输入目录：{input_dir}")
    print(f"结果目录：{output_dir}")
    for index, path in enumerate(images, start=1):
        try:
            row = process_image(path, output_dir, config, seam_config, motion_config)
            preview_paths.append(output_dir / f"{path.stem}_circle.png")
            if seam_config is not None:
                seam_paths.append(output_dir / f"{path.stem}_seam.png")
            print(
                f"[{index:02d}/{len(images):02d}] {row['circle_status']} {path.name} "
                f"C=({row['center_x_px']},{row['center_y_px']}) R={row['radius_px']} "
                f"极性={row['circle_polarity']}"
            )
            if seam_config is not None:
                print(f"    焊缝 {row['seam_status']} 角度={row.get('seam_angle_deg')} "
                      f"分数={row.get('seam_match_score')} 余量={row.get('seam_match_margin')} "
                      f"{row.get('seam_error', '')}")
        except Exception as exc:
            row = {
                "file": path.name,
                "circle_status": "FAIL",
                "center_x_px": "",
                "center_y_px": "",
                "radius_px": "",
                "diameter_px": "",
                "arc_coverage_deg": "",
                "inlier_points": "",
                "median_residual_px": "",
                "p95_residual_px": "",
                "error": str(exc),
                "seam_status": "SKIPPED",
                "seam_error": f"第一步或文件处理失败：{exc}",
            }
            print(f"[{index:02d}/{len(images):02d}] FAIL {path.name}: {exc}")
        rows.append(row)

    csv_path = output_dir / "circle_results.csv"
    fieldnames = [
        "file",
        "circle_status",
        "initial_center_x_px",
        "initial_center_y_px",
        "initial_radius_px",
        "center_x_px",
        "center_y_px",
        "radius_px",
        "diameter_px",
        "arc_coverage_deg",
        "inlier_points",
        "median_residual_px",
        "p95_residual_px",
        "outer_support_deg",
        "circle_polarity",
        "error",
    ]
    with csv_path.open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)

    make_contact_sheet(preview_paths, output_dir / "contact_sheet.jpg")
    located = 0
    if seam_config is not None:
        seam_fields = ["file", "circle_status", "center_x_px", "center_y_px", "radius_px",
                       "circle_polarity", "seam_status", "seam_angle_deg",
                       "seam_vertical_acute_deg", "seam_center_x_px", "seam_center_y_px",
                       "seam_measure_radius_ratio", "seam_width_deg", "seam_width_px",
                       "seam_candidate_deg", "seam_match_score", "seam_match_margin",
                       "seam_relative_margin", "seam_edge_pair", "seam_width_iqr_cols",
                       "seam_edge_support", "seam_radial_continuity",
                       "seam_width_passed_bands", "seam_edge_width_deg",
                       "seam_dark_depth", "seam_depth_factor", "seam_lift_factor",
                       "seam_rim_ratio", "seam_rim_factor", "seam_band_fwhm_deg",
                       "seam_radial_mono", "seam_geom_cv",
                       "seam_mode", "seam_polarity",
                       "seam_angle_source", "seam_form", "seam_form_contrast",
                       "seam_knurl_used", "seam_knurl_gate", "seam_knurl_hc",
                       "seam_knurl_lines", "seam_knurl_cv", "seam_knurl_strong",
                       "seam_knurl_wide", "seam_knurl_peak_deg",
                       "seam_dark_width_deg", "seam_band_texture", "seam_centroid_jitter",
                       "image_inner_p95", "image_saturation_pct",
                       "seam_low_margin", "seam_note",
                       "seam_recheck", "seam_recheck_gate", "seam_recheck_votes",
                       "seam_recheck_spread_deg",
                       "seam_low_confidence",
                       "seam_error", "error"]
        with (output_dir / "seam_results.csv").open("w", newline="", encoding="utf-8-sig") as handle:
            writer = csv.DictWriter(handle, fieldnames=seam_fields, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(rows)
        make_contact_sheet(seam_paths, output_dir / "seam_contact_sheet.jpg")
        located = sum(row.get("seam_status") in ("LOCATED", "MATCHED") for row in rows)
        print(f"焊缝：已定位={located}，待复核或跳过={len(rows)-located}")
        timing_fields = ['file','frame_id','timing_mode','motion_status','motion_reason',
                         'brake_status','brake_reason','file_decode_ms','circle_compute_ms',
                         'seam_compute_ms','algorithm_compute_ms','debug_export_ms',
                         'algorithm_started_ns','algorithm_done_ns','output_ns','clock_id',
                         'angle_at_algorithm_done_deg','angle_at_output_deg',
                         'constant_speed_arrival_from_output_ms',
                         'brake_wait_from_output_ms','brake_wait_from_receiver_ms',
                         'predicted_stop_after_output_ms','brake_command_due_ns','predicted_stop_ns']
        with (output_dir/'timing_results.csv').open('w',newline='',encoding='utf-8-sig') as handle:
            writer = csv.DictWriter(handle,fieldnames=timing_fields,extrasaction='ignore')
            writer.writeheader()
            writer.writerows(rows)
        print('时间预测：离线图片不具备真实曝光时间，机械制动等待值不输出。')

    passed = sum(row["circle_status"] == "PASS" for row in rows)
    reviewed = sum(row["circle_status"] == "REVIEW" for row in rows)
    failed = sum(row["circle_status"] == "FAIL" for row in rows)
    print(f"完成：PASS={passed}，REVIEW={reviewed}，FAIL={failed}")
    print(f"统计文件：{csv_path}")
    if interactive:
        from tkinter import messagebox

        messagebox.showinfo(
            "外圆与焊缝检测完成" if seam_config is not None else "外圆拟合完成",
            f"外圆 PASS={passed}  REVIEW={reviewed}  FAIL={failed}\n"
            + (f"焊缝已定位={located}，待复核或跳过={len(rows)-located}\n"
               "第三步：离线图片，未输出机械制动等待值\n"
               if seam_config is not None else "")
            + f"\n结果目录：\n{output_dir}",
        )
    if failed:
        return 4
    return 5 if reviewed or (seam_config is not None and located < len(rows)) else 0


if __name__ == "__main__":
    raise SystemExit(main())
