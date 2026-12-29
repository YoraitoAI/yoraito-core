# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for the standalone Tally connector. Run it through build.py, which also checks the result."""

a = Analysis(
    ["launcher.py"],
    pathex=["../../src"],
    # yoraito_core.mcp loads its server helpers through a module __getattr__, which PyInstaller cannot see.
    hiddenimports=["yoraito_core.mcp.server", "yoraito_core.paths"],
    # Only the sync connector and other tools need these; the tally_* tools do not.
    excludes=["duckdb", "pyarrow", "numpy", "pandas", "tkinter", "pytest", "IPython", "matplotlib", "litellm"],
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="yoraito-tally-mcp",
    strip=False,
    upx=False,
    # No console: an app without one that starts this program would otherwise open a black window for every read.
    # The MCP messages go through the pipes the caller gives it, which works the same.
    console=False,
)
coll = COLLECT(exe, a.binaries, a.datas, strip=False, upx=False, name="yoraito-tally-mcp")
