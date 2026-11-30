"""后台进程入口：UI通过此文件启动，功能实现见runtime/service.py。"""
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parent))
from runtime import service as implementation
if __name__ == '__main__':
    implementation.main()
else:
    sys.modules[__name__] = implementation
