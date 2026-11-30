"""安装版配置可写目录；无安装标记时保持便携版原路径。"""
import json
from pathlib import Path


def config_root(install):
    install = Path(install).resolve()
    marker = install/'install-layout.json'
    if not marker.exists():
        return install/'配置' if (install/'配置/config.json').is_file() else install
    layout = json.loads(marker.read_text(encoding='utf-8-sig'))
    if layout.get('product') != 'CLASER.WeldVision':
        raise ValueError('安装目录标记不匹配，请修复安装')
    data = Path(layout['data_root'])
    if not data.is_absolute():
        raise ValueError('安装数据目录必须是绝对路径')
    data = data.resolve()
    if data == install or data.is_relative_to(install) or install.is_relative_to(data):
        raise ValueError('程序与数据目录不能相互包含')
    folder = data/'config'
    if not (folder/'config.json').is_file():
        raise FileNotFoundError('缺少现场配置：'+str(folder/'config.json'))
    return folder
