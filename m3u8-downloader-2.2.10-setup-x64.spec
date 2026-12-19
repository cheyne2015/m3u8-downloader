# -*- mode: python ; coding: utf-8 -*-


a = Analysis(
    ['tools/windows_setup.py'],
    pathex=['.'],
    binaries=[],
    datas=[('dist-v2/release-2210/*.zip', '.'), ('dist-v2/release-2210/hashes.json', '.')],
    hiddenimports=[],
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
    a.binaries,
    a.datas,
    [],
    name='m3u8-downloader-2.2.10-setup-x64',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=['m3u8_downloader/assets/m3u8-downloader.ico'],
)
