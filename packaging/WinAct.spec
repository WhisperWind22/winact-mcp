import os
from pathlib import Path
from PyInstaller.utils.hooks import collect_data_files, collect_submodules, copy_metadata

root = Path(os.environ['WINACT_SOURCE_ROOT'])
hidden = sorted(set(
    collect_submodules('winact_mcp') + collect_submodules('mcp')
    + collect_submodules('comtypes') + collect_submodules('win32com')
    + ['pythoncom', 'pywintypes', 'win32api', 'win32con', 'win32gui',
       'win32process', 'win32security', 'win32event', 'win32ts',
       'win32clipboard', 'mss', 'PIL.Image', 'uvicorn.logging', 'uvicorn.loops.auto',
       'uvicorn.protocols.http.auto', 'uvicorn.protocols.websockets.auto',
       'uvicorn.lifespan.on', 'winact_mcp.tools.gw2', 'winact_mcp.tools.poe2_currency']
))
datas = collect_data_files('winact_mcp', include_py_files=True, excludes=['data/deployment-build.json'])
datas += [(os.environ['WINACT_BUILD_STAMP'], 'winact_mcp/data')]
a = Analysis([str(root / 'packaging/windows_desktop_entry.py')],
    pathex=[str(root / 'src')], binaries=[],
    datas=datas + copy_metadata('mcp'),
    hiddenimports=hidden, hookspath=[], hooksconfig={}, runtime_hooks=[],
    excludes=['tkinter', 'matplotlib', 'pandas', 'pytest'], noarchive=False, optimize=0)
pyz = PYZ(a.pure)
console = os.environ.get('WINACT_WINDOWLESS') != 'true'
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name='WinAct',
    debug=False, bootloader_ignore_signals=False, strip=False, upx=False,
    console=console, hide_console='hide-early' if console else None, disable_windowed_traceback=not console,
    argv_emulation=False, target_arch=None, codesign_identity=None, entitlements_file=None)
coll = COLLECT(exe, a.binaries, a.datas, strip=False, upx=False,
    upx_exclude=[], name='WinAct')
