# -*- mode: python ; coding: utf-8 -*-


a = Analysis(
    ['C:\\Users\\21977\\Desktop\\RabbitAgents\\tools\\launcher_gui.py'],
    pathex=['C:\\Users\\21977\\Desktop\\RabbitAgents'],
    binaries=[],
    datas=[('C:\\Users\\21977\\Desktop\\RabbitAgents\\tools\\RabbitAgents_48x48.ico', '.')],
    hiddenimports=['backend.discovery', 'backend.api_config', 'backend.catalog', 'backend.config', 'PyQt5.QtCore', 'PyQt5.QtGui', 'PyQt5.QtWidgets'],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='RabbitAgents-Launcher',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=['C:\\Users\\21977\\Desktop\\RabbitAgents\\tools\\RabbitAgents_48x48.ico'],
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name='RabbitAgents-Launcher',
)
