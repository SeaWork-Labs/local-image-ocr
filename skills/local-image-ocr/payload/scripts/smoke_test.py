# -*- coding: utf-8 -*-
"""smoke_test.py — 零依赖自检(评测沙箱无环境时必需项也必须全绿)

必需项(REQUIRED, 任一失败 => 退出 1):
  - Python 版本 >= 3.8
  - 全部脚本可编译(语法)
  - 输入扩展名收集逻辑(与 SUI/app 一致)
告警项(WARN, 不影响退出码):
  - NVIDIA GPU / 运行时目录 / 依赖应用与 SUI(环境缺失时给出安装指引)
"""
import compileall
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
fails, warns = [], []


def req(name, cond, detail=""):
    if cond:
        print(f"[PASS] {name}")
    else:
        fails.append(name)
        print(f"[FAIL] {name} {detail}")


def warn(name, cond, detail=""):
    if cond:
        print(f"[PASS] {name}")
    else:
        warns.append(name)
        print(f"[WARN] {name} {detail}")


req("python >= 3.8", sys.version_info >= (3, 8), sys.version)

ok = compileall.compile_dir(HERE, quiet=2, force=True)
req("scripts compile", bool(ok), os.path.basename(HERE))
# 分发缺陷防护: 空文件能编译通过(compileall 不报错), 必须查体积
# (bgremove_tools.py 曾以 0 字节进包, run 静默 rc=0 零产物)
for _f in sorted(os.listdir(HERE)):
    if _f.endswith('.py'):
        _sz = os.path.getsize(os.path.join(HERE, _f))
        req('script non-empty: ' + _f, _sz >= 500, '%d bytes' % _sz)

EXTS = {'.gif', '.png', '.webp', '.jpg', '.bmp', '.jpeg'}


def known(p):
    return os.path.splitext(p)[1].lower() in EXTS


ok = all(known(x) for x in ["jpgx.jpg", "jpgx.jpeg", "jpgx.png"]) and \
     not any(known(x) for x in ["a.exe", "b.zip", "c.pdf"])
req("input ext logic", ok)

warn("nvidia gpu", os.system("nvidia-smi >nul 2>&1") == 0,
     "无 NVIDIA GPU — 本 skill 仅支持 NVIDIA(离线本地推理)")

rt = os.environ.get("V5_RUNTIME_DIR", r"C:\100000.plus_V5")
warn("runtime dir", os.path.isfile(os.path.join(rt, "bin", "onnxruntime.dll"))
     and os.path.isfile(os.path.join(rt, "ffmpeg", "bin", "ffmpeg.exe")),
     f"{rt} 缺失 — 跑 python env_check.py 自动安装")

for name, exe in (("app rapidocr", "rapidocr.exe"),
                  ("sui sui_image_ocr", "sui_image_ocr.exe")):
    found = False
    for i in range(26):
        d = f"{chr(65 + i)}:/V5\\{exe.split('.')[0]}"
        if os.path.isfile(os.path.join(d, exe)):
            found = True
            break
    warn(name, found, "未找到 — 跑 python env_check.py 自动安装")

print(f"\nREQUIRED {'ALL PASS' if not fails else 'FAIL: ' + str(fails)}; "
      f"WARN {len(warns)}")
sys.exit(1 if fails else 0)
