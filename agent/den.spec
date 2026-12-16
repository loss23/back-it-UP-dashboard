# pyinstaller den.spec      builds dist/SmartFox Den (a folder, which starts faster and suits a service)
import re
from PyInstaller.utils.win32.versioninfo import (FixedFileInfo, StringFileInfo, StringStruct, StringTable, VarFileInfo,
                                                 VarStruct, VSVersionInfo)
version = re.search(r'^VERSION = "([\d.]+)"', open("smartfox_den.py", encoding="utf-8").read(), re.M)[1]
numbers = tuple(int(n) for n in version.split(".")) + (0,)
info = VSVersionInfo(ffi=FixedFileInfo(filevers=numbers, prodvers=numbers), kids=[
    StringFileInfo([StringTable("040904B0", [StringStruct(k, v) for k, v in {
        "CompanyName": "SmartFox Solutions", "ProductName": "SmartFox Den", "FileDescription": "SmartFox Den",
        "FileVersion": version, "ProductVersion": version, "OriginalFilename": "SmartFox Den.exe"}.items()])]),
    VarFileInfo([VarStruct("Translation", [1033, 1200])])])
a = Analysis(["smartfox_den.py"], datas=[("logo.png", ".")], hiddenimports=["pystray._win32"],
             excludes=["numpy", "setuptools", "unittest", "pydoc", "PIL.ImageTk"])
exe = EXE(PYZ(a.pure), a.scripts, exclude_binaries=True, name="SmartFox Den", console=False, version=info,
          icon="icon.ico", upx=False)
COLLECT(exe, a.binaries, a.datas, name="SmartFox Den", upx=False)
