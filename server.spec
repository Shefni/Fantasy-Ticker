# Recipe for bundling the Python part into one folder (no Python needed on the user's computer).
from PyInstaller.utils.hooks import collect_submodules, collect_data_files

hidden = ['sleeper', 'certifi', 'ssl'] + collect_submodules('espn_api')
datas = [('ticker.html', '.'), ('setup.html', '.')] + collect_data_files('espn_api') + collect_data_files('certifi')

a = Analysis(['ticker.py'], pathex=['.'], datas=datas, hiddenimports=hidden)
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name='fantasy-server', console=True)
coll = COLLECT(exe, a.binaries, a.datas, name='fantasy-server')
