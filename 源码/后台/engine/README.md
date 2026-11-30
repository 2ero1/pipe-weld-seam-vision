# 后台功能模块

| 模块 | 职责 | 主要文件 |
|---|---|---|
| acquisition | 相机采集与设备时间 | camera.py、frame_time.py、frame_time_profile.json、vendor/MvImport |
| detection | 外圆、同心辅助和焊缝检测 | main.py、seam.py、seam_model.py、centering.py、assets |
| control | 角度运动模型、周期与定时刹车 | motion.py、io_stop.py、motion_config.json |
| storage | 批次命名、配置保存、逐帧归档状态 | archive_names.py、archive_store.py |
| presentation | 结果显示语义与Unicode绘图 | result_view.py、image_text.py |
| runtime | 服务调度、路径解析与安装自检 | service.py、paths.py、install_paths.py、preflight.py |

根目录只保留service.py和preflight.py两个稳定入口，业务实现不放入口文件。包间显式导入，避免临时sys.path混用同名模块。运行目录engine是此目录的发布副本。
