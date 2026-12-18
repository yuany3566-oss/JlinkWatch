import sys
from pathlib import Path
root = Path(__file__).resolve().parent
sys.path.insert(0, str(root / 'deps'))
import PyInstaller.__main__
import shutil
import stat

bundle = root / 'dist' / 'JLinkWatch'
saved_settings = None
settings_file = bundle / 'settings.json'
if settings_file.is_file():
    saved_settings = settings_file.read_bytes()
# 厂商 SVD 可能带只读属性，打包前解除以便 PyInstaller 更新目录。
if bundle.is_dir():
    for file in bundle.rglob('*'):
        if file.is_file():
            file.chmod(file.stat().st_mode | stat.S_IWRITE)
PyInstaller.__main__.run([
    str(root / 'app.py'), '--name=JLinkWatch', '--console' if '--debug' in sys.argv else '--windowed', '--onedir', '--noconfirm',
    '--distpath=' + str(root / 'dist'), '--workpath=' + str(root / 'build'),
    '--specpath=' + str(root), '--paths=' + str(root / 'deps'),
    '--icon=' + str(root / 'JLinkWatch_JW.ico'),
    '--add-data=' + str(root / 'JLinkWatch_JW.ico') + ':.',
    '--collect-submodules=elftools', '--collect-all=pylink',
    '--hidden-import=PySide6.QtSvg', '--exclude-module=PySide6.QtWebEngineCore',
])

# Qt 使用 Windows 自带的 ICU 接口，避免打包工具误收集带版本后缀的另一套 ICU。
(bundle / '_internal' / 'icuuc.dll').unlink(missing_ok=True)
shutil.copy2(root / 'Get-JLinkWatchData.ps1', bundle / 'Get-JLinkWatchData.ps1')
(bundle / 'svd').mkdir(exist_ok=True)
for file in (bundle / 'svd').rglob('*'):
    if file.is_file():
        file.chmod(file.stat().st_mode | stat.S_IWRITE)
if saved_settings is not None:
    settings_file.write_bytes(saved_settings)
