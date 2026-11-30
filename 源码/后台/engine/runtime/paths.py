"""所有程序相对路径集中在此；发布包与开发源码使用同一业务模块。"""
from pathlib import Path
BACKEND_ROOT = Path(__file__).resolve().parents[1]
APP_ROOT = BACKEND_ROOT.parent
ASSET_ROOT = APP_ROOT / ('资源' if (APP_ROOT / '资源').is_dir() else 'assets')
