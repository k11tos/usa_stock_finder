"""Run in each native application image, including historical rebuilds."""

import importlib
import importlib.metadata
import platform
import sys
import sysconfig
from pathlib import Path
from zoneinfo import ZoneInfo

assert sys.implementation.name == "cpython"
assert not sysconfig.get_config_var("Py_GIL_DISABLED")
print(platform.machine(), sys.version, platform.libc_ver())
print(Path("/etc/os-release").read_text(encoding="utf-8"))
assert ZoneInfo("Asia/Seoul").key == "Asia/Seoul"

for package, module in (
    ("numpy", "numpy"),
    ("pandas", "pandas"),
    ("matplotlib", "matplotlib"),
    ("cffi", "_cffi_backend"),
    ("curl_cffi", "curl_cffi"),
    ("pycryptodome", "Crypto.Cipher"),
    ("mojito2", "mojito"),
    ("requests", "requests"),
    ("httpx", "httpx"),
    ("python-telegram-bot", "telegram"),
    ("yfinance", "yfinance"),
):
    importlib.import_module(module)
    print(package, importlib.metadata.version(package))

importlib.import_module("main")
importlib.import_module("tools.krw_flow_web")
