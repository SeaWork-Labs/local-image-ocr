# -*- coding: utf-8 -*-
"""env_check.py — 本地离线环境自检与依赖自动安装(skill 侧, 与 C++ v5locate.h 同规则)

本 skill(local-image-ocr)依赖(按依赖序): 运行时(CUDA+ffmpeg) -> 应用 rapidocr -> SUI sui_image_ocr。
职责:
  1. NVIDIA 显卡 + 驱动版本检查(CUDA 12 基线 driver >= 527.41)
  2. 运行时检查: C:\100000.plus_V5 (bin/onnxruntime.dll + ffmpeg/bin/ffmpeg.exe)
  3. 依赖应用/SUI 定位: v5_paths.json 缓存 -> 全盘 <X>:/V5/<name>/<exe> 扫描
  4. 缺失自动安装: 从分发服务器下载 组件压缩包(下载后经 sha256 完整性校验)解压到 <盘>:/V5/<name>,
     并写回 v5_paths.json 缓存(避免重复安装)

用法:
  python env_check.py                 # 自检 + 自动安装缺失项(默认)
  python env_check.py --check-only    # 只检查不安装(退出码 0=就绪 1=缺失)
  python env_check.py --json          # 机器可读输出(供 agent)
分发服务器: env V5_DIST_SERVER 或 --server, 默认 https://v2.100000.plus/dist
测试辅助: --cache <file> --install-root <dir> --only <name>
"""
import argparse
import hashlib
import ctypes
import io
import json
import os
import ssl
import subprocess
import sys
import urllib.request
import shutil
import threading
import time
import zipfile

MIN_DRIVER = (527, 41)
REQUIRED_RUNTIME = ["bin\\onnxruntime.dll", "ffmpeg\\bin\\ffmpeg.exe"]
DEPENDENCIES = [
    ("rt_cuda", "cuda", None),
    ("rt_ffmpeg", "ffmpeg", None),
    ("app", "rapidocr", "rapidocr.exe"),
    ("sui", "sui_image_ocr", "sui_image_ocr.exe"),
]

ap = argparse.ArgumentParser()
ap.add_argument("--check-only", action="store_true")
ap.add_argument("--json", action="store_true")
ap.add_argument("--server", default=os.environ.get("V5_DIST_SERVER",
                                                   "https://v2.100000.plus/dist"))
ap.add_argument("--cache", default=None)
ap.add_argument("--install-root", default=None)
ap.add_argument("--only", default="")
args = ap.parse_args([])  # import 安全(被 tools.py import 时给默认值)


def runtime_dir():
    return os.environ.get("V5_RUNTIME_DIR", r"C:\100000.plus_V5")


def cache_file():
    return args.cache or os.path.join(runtime_dir(), "v5_paths.json")


def log(msg):
    print(msg, flush=True)


def load_cache():
    try:
        with open(cache_file(), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_cache(c):
    """合并写入(持 O_EXCL 锁文件, 防并行装机互相覆盖): 2026-10-17 实测 3 个
    子代理并行装机把 22 条目覆写成 1。锁内重读合并, 临时文件+原子替换发布。"""
    import time
    lock = cache_file() + ".lock"
    for _ in range(20):
        try:
            os.makedirs(os.path.dirname(cache_file()), exist_ok=True)
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_RDWR)
        except FileExistsError:
            time.sleep(0.25)
            continue
        except Exception as e:
            log(f"[warn] 缓存写入失败: {e}")
            return
        try:
            cur = load_cache()  # 锁内重读, 合并而非覆盖
            for sec, items in c.items():
                if isinstance(items, dict) and isinstance(cur.get(sec), dict):
                    cur[sec].update(items)  # dict 段合并(并行装机互不覆盖)
                else:
                    cur[sec] = items  # 标量段(version/runtime)原样覆盖
            tmp = cache_file() + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(cur, f, ensure_ascii=False)
            os.replace(tmp, cache_file())  # 原子发布
            return
        except Exception as e:
            log(f"[warn] 缓存写入失败: {e}")
            return
        finally:
            os.close(fd)
            try:
                os.remove(lock)
            except OSError:
                pass
    log("[warn] 缓存写入锁等待超时(疑似残留锁文件, 已继续)")
    try:
        os.remove(lock)
    except OSError:
        pass
def fixed_drives():
    if args.install_root:
        return [os.path.join(args.install_root, "")]
    out = []
    for i in range(26):
        root = f"{chr(65 + i)}:\\"
        if not os.path.isdir(root):
            continue
        # ★仅本地固定盘(DRIVE_FIXED=3), 与 C++ v5locate::FixedDriveRoots 对齐:
        # 网络盘(4)/可移动(2)/光驱(5)上装了应用 SUI 也找不到(2026-10-17 实测:
        # X: 网络盘剩余空间最大被选中 -> rc=2 未找到应用 -> 装机全链路断)
        try:
            if ctypes.windll.kernel32.GetDriveTypeW(
                    ctypes.c_wchar_p(root)) != 3:
                continue
        except Exception:
            continue
        out.append(root)
    return out


def drive_free_bytes(root):
    free = ctypes.c_ulonglong(0)
    try:
        ctypes.windll.kernel32.GetDiskFreeSpaceExW(ctypes.c_wchar_p(root),
                                                   None, None,
                                                   ctypes.byref(free))
    except Exception:
        return 0
    return free.value


def choose_install_dir(name):
    """选安装盘: 已有 V5 目录的盘优先, 其次剩余空间最大者。"""
    if args.install_root:
        return os.path.join(args.install_root, "V5", name)
    existing, rest = [], []
    for root in fixed_drives():
        v5 = os.path.join(root, "V5")
        bucket = existing if os.path.isdir(v5) else rest
        bucket.append((drive_free_bytes(root), v5))
    for cand in (existing, rest):
        if cand:
            return os.path.join(max(cand)[1], name)
    return os.path.join("C:/V5", name)


def locate_component(name, exe):
    """缓存 -> 全盘 <X>:/V5/<name>/<exe>; 命中回写缓存"""
    c = load_cache()
    sec = "sui" if name.startswith("sui_") else "apps"
    d = (c.get(sec) or {}).get(name, "")
    if d and os.path.isfile(os.path.join(d, exe)):
        return d
    for root in fixed_drives():
        d = os.path.join(root, "V5", name)
        if os.path.isfile(os.path.join(d, exe)):
            c.setdefault(sec, {})[name] = d
            save_cache(c)
            return d
    return None


_TLS_CTX = ssl.create_default_context()


_TLS_CTX = ssl.create_default_context()


_TLS_CTX = ssl.create_default_context()
# 分发下载不走系统/环境代理(直连官方分发服务器, 避免本机代理劫持大文件下载)
_OPENER = urllib.request.build_opener(
    urllib.request.ProxyHandler({}),
    urllib.request.HTTPSHandler(context=_TLS_CTX))


def http_get(url, timeout=30, retry=3):
    """小请求(GET 全量): 带重试与退避。"""
    last = None
    for i in range(retry):
        try:
            req = urllib.request.Request(
                url, headers={"User-Agent": "v5-skill/1.0"})
            with _OPENER.open(req, timeout=timeout) as r:
                return r.read()
        except Exception as e:  # 网络抖动重试
            last = e
            if i < retry - 1:
                time.sleep(min(2 ** i, 10))
    raise last


def pick_package(manifest, pkg_prefix):
    cands = [p for p in manifest.get("packages", [])
             if p.get("file", "").startswith(pkg_prefix + "_v")]
    if not cands:
        return None
    cands.sort(key=lambda p: p.get("version", ""), reverse=True)
    return cands[0]


def _fetch_range(url, start, end, part, log, retry=8):
    """Range 断点续传下载 [start,end] 字节区间到 part 文件。
    已有部分进度则从断点继续; 每次尝试独立, 失败退避重试。"""
    want = end - start + 1
    for att in range(retry):
        have = os.path.getsize(part) if os.path.isfile(part) else 0
        if have >= want:
            return
        try:
            hdr = {"User-Agent": "v5-skill/1.0"}
            if have:
                hdr["Range"] = "bytes=%d-%d" % (start + have, end)
            else:
                hdr["Range"] = "bytes=%d-%d" % (start, end)
            req = urllib.request.Request(url, headers=hdr)
            with _OPENER.open(req, timeout=60) as r:
                if r.status == 200 and start != 0:
                    raise RuntimeError("分发服务器不支持 Range 断点续传")
                with open(part, "ab" if have else "wb") as f:
                    while True:
                        b = r.read(1 << 20)
                        if not b:
                            break
                        f.write(b)
            got = os.path.getsize(part)
            if got == want:
                return
            if got > want:
                raise RuntimeError(
                    "分发服务器未按 Range 返回(%d > %d)" % (got, want))
        except Exception as e:
            if att == retry - 1:
                raise
            log("    [retry] %s 第 %d/%d 次重试: %s"
                % (os.path.basename(part), att + 1, retry - 1, e))
            time.sleep(min(2 ** att, 30))
    raise RuntimeError("分段重试耗尽: " + part)


def download_and_install(pkg, dest_dir):
    """下载分发包到 dest_dir 并解压。
    大文件(>= V5_DL_CHUNK_MIN, 默认 32MB)走分段并行下载:
    每段独立断点续传+重试, 全部完成后校验分片长度、按序拼接、
    sha256 完整性校验, 再解压。线程数 V5_DL_THREADS(默认 8)。"""
    url = args.server.rstrip("/") + "/" + pkg["file"]
    total = int(pkg.get("bytes", 0) or 0)
    want_sha = pkg.get("sha256", "")
    log(f"    下载 {pkg['file']} ({total/1e6:.1f}MB)...")
    chunk_min = int(os.environ.get("V5_DL_CHUNK_MIN", 32 << 20))
    if total and total >= chunk_min:
        threads = max(1, min(32, int(os.environ.get("V5_DL_THREADS", "8"))))
        seg = (total + threads - 1) // threads
        ranges = []
        i = 0
        while i * seg < total:
            s = i * seg
            ranges.append((i, s, min(total, s + seg) - 1))
            i += 1
        tdir = dest_dir.rstrip(os.sep + "/") + ".__dl__"
        os.makedirs(tdir, exist_ok=True)
        parts = [os.path.join(tdir, "%04d.part" % r[0]) for r in ranges]
        try:
            import threading
            ths = [threading.Thread(target=_fetch_range,
                                    args=(url, s, e, parts[idx], log),
                                    daemon=True)
                   for idx, s, e in ranges]
            for t in ths:
                t.start()
            last = time.time()
            while any(t.is_alive() for t in ths):
                time.sleep(3)
                if time.time() - last >= 30:
                    last = time.time()
                    got = sum(os.path.getsize(p) for p in parts
                              if os.path.isfile(p))
                    log("    [..] %d/%d MB (%.0f%%)"
                        % (got >> 20, total >> 20,
                           got * 100.0 / max(total, 1)))
            for t in ths:
                t.join()
            for idx, s, e in ranges:  # 分片长度校验( Range 异常在此显式暴露)
                want = e - s + 1
                got = os.path.getsize(parts[idx])
                if got != want:
                    raise RuntimeError(
                        "分片长度不符: %s (%d != %d)" % (parts[idx], got, want))
            data_path = os.path.join(tdir, "pkg.bin")
            h = hashlib.sha256()
            with open(data_path, "wb") as o:
                for p in parts:
                    with open(p, "rb") as f:
                        while True:
                            b = f.read(1 << 22)
                            if not b:
                                break
                            o.write(b)
                            h.update(b)
            got_sha = h.hexdigest()
            if want_sha and got_sha != want_sha:
                raise RuntimeError(
                    f"sha256 不匹配: {got_sha} != {want_sha}")
            zf = zipfile.ZipFile(data_path)
            try:
                zf.extractall(dest_dir)  # 分发包为 store 格式
            except RuntimeError:
                zf.close()
                raise RuntimeError("分发包为旧版加密格式 — 请更新分发服务器")
            zf.close()
        finally:
            shutil.rmtree(tdir, ignore_errors=True)
        return
    # 小文件: 整体读入(带重试)
    data = http_get(url, timeout=1800)
    got_sha = hashlib.sha256(data).hexdigest()
    if want_sha and got_sha != want_sha:
        raise RuntimeError(f"sha256 不匹配: {got_sha} != {want_sha}")
    zf = zipfile.ZipFile(io.BytesIO(data))
    try:
        zf.extractall(dest_dir)  # 分发包为 store 格式
    except RuntimeError:
        zf.close()
        raise RuntimeError("分发包为旧版加密格式 — 请更新分发服务器")
    zf.close()


def ensure_model(manifest, name, dest):
    """应用/模型分包架构: exe 装完后按 manifest 版本标记补装模型包(幂等)。
    包内路径 models/... 解压到安装目录即归位; 版本标记 models/.pkgver
    由本函数写入(extractall 不清除额外文件), 一致则跳过下载。"""
    mpkg = pick_package(manifest, "v5_model_" + name)
    if not mpkg:
        return  # 纯 ffmpeg 应用/SUI 无模型包
    mdir = os.path.join(dest, "models")
    try:
        cur = open(os.path.join(mdir, ".pkgver"), encoding="utf-8").read().strip()
    except Exception:
        cur = ""
    if cur == mpkg.get("version", ""):
        return
    log(f"    下载模型包 {mpkg['file']} ({mpkg.get('bytes', 0)/1e6:.1f}MB)...")
    download_and_install(mpkg, dest)
    os.makedirs(mdir, exist_ok=True)
    with open(os.path.join(mdir, ".pkgver"), "w", encoding="utf-8") as f:
        f.write(mpkg.get("version", ""))



def sha256_file(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def app_needs_update(dest, exe, pkg):
    """应用级版本比对(2026-10-16 第七十四阶段): manifest 带 exe_sha256 时,
    已安装 exe 哈希与服务器不一致(旧版/损坏/被改) → 需重装。
    比对对象是已安装 exe(1-6MB), 哈希毫秒级无需缓存; 模型包仍走 .pkgver
    版本标记(大文件 O(1))。旧 manifest 无该字段 → False(保持原行为)。"""
    want = (pkg or {}).get("exe_sha256")
    if not want:
        return False
    p = os.path.join(dest, exe)
    if not os.path.isfile(p):
        return True
    try:
        return sha256_file(p) != want
    except Exception:
        return True  # 读失败按需重装(自愈合)


RT_PATH_PREFIX = {"ffmpeg": "ffmpeg\\", "cuda": "bin\\", "torch": "torch\\"}


def rt_package_owns(name, rel_path):
    """rt 包名 -> 运行时相对路径归属(按包粒度装/跳过): 缺哪个包的文件只装
    那个包, 不再把全部 rt 包重装重下(2026-10-17 用户机实测: face-restore
    缺一个 torch dll 触发 rt_cuda 2.7GB 重复下载)。未知包名归所有包(保守)。"""
    pref = RT_PATH_PREFIX.get(name.split("_")[0])
    if pref is None:
        return True
    return rel_path.startswith(pref) or rel_path.startswith(
        pref.replace("\\", "/"))


def wait_rt_files(rt, files, attempts=4, delay=2.0):
    """安装后存在性断言(带退避): GB 级大包解压后 AV 扫描/刷盘可能让 isfile
    短暂 False(2026-10-17 用户机 2 例: rt_cuda 2.7GB / rt_torch 4GB 解压后
    立查缺失 rc=1, 数十秒后自愈)。全部可见返回 True。"""
    for i in range(attempts):
        left = [p for p in files if not os.path.isfile(os.path.join(rt, p))]
        if not left:
            return True
        if i < attempts - 1:
            if not args.json:
                log(f"    [wait] {left} 尚未可见(疑 AV 扫描/刷盘滞后), "
                    f"退避 {delay * (i + 1):.0f}s 后重查"
                    f"({i + 1}/{attempts - 1})")
            time.sleep(delay * (i + 1))
    return not [p for p in files if not os.path.isfile(os.path.join(rt, p))]


def wait_visible(path, attempts=4, delay=1.0):
    """单文件存在性断言(带退避), 语义同 wait_rt_files。"""
    for i in range(attempts):
        if os.path.isfile(path):
            return True
        if i < attempts - 1:
            time.sleep(delay * (i + 1))
    return os.path.isfile(path)


def install_component(kind, name, exe, manifest=None):
    if manifest is None:  # 调用方已拉取则复用(版本比对一次拉取)
        manifest = json.loads(http_get(args.server.rstrip("/") + "/manifest.json"))
    prefix = "v5_app_" if kind in ("app", "sui") else "v5_rt_"
    pkg = pick_package(manifest, prefix + name)
    if not pkg:
        raise RuntimeError(f"分发服务器无包 {prefix}{name}(检查 --server)")
    if kind in ("app", "sui"):
        dest = choose_install_dir(name)
        log(f"    安装到 {dest}")
        download_and_install(pkg, dest)
        exe_path = os.path.join(dest, exe)
        if not wait_visible(exe_path):
            raise RuntimeError(f"安装后缺少 {exe_path}(包结构不符)")
        ensure_model(manifest, name, dest)
        c = load_cache()
        c.setdefault("sui" if name.startswith("sui_") else "apps", {})[name] = dest
        save_cache(c)
        return dest
    rt = runtime_dir()
    log(f"    安装到 {rt}")
    download_and_install(pkg, rt)
    return rt


def check_gpu():
    try:
        r = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,driver_version",
             "--format=csv,noheader"], capture_output=True, text=True, timeout=10)
        if r.returncode != 0:
            return None, "nvidia-smi 退出码 %d" % r.returncode
        line = r.stdout.strip().splitlines()[0]
        name, drv = [x.strip() for x in line.split(",")[:2]]
        try:
            parts = tuple(int(x) for x in drv.split(".")[:2])
        except Exception:
            parts = (0, 0)
        if parts < MIN_DRIVER:
            return {"name": name, "driver": drv}, (
                f"驱动 {drv} 过低(CUDA12 需 >= {MIN_DRIVER[0]}.{MIN_DRIVER[1]}), "
                f"请到 nvidia.com 更新驱动")
        return {"name": name, "driver": drv}, None
    except FileNotFoundError:
        return None, "未检测到 NVIDIA 驱动(nvidia-smi 不存在) — 本 skill 仅支持 NVIDIA"
    except Exception as e:
        return None, f"GPU 检测失败: {e}"


def main():
    global args
    args = ap.parse_args()
    report = {"gpu": None, "problems": [], "actions": [], "ready": False}
    if not args.json:
        log("== V5 本地离线环境自检 ==")

    gpu, gpu_err = check_gpu()
    report["gpu"] = gpu
    if gpu_err:
        report["problems"].append("GPU: " + gpu_err)
        if not args.json:
            log(f"[FAIL] {gpu_err}")
        print(json.dumps(report, ensure_ascii=False, indent=2))
        sys.exit(1)
    if not args.json:
        log(f"[ok] GPU: {gpu['name']} 驱动 {gpu['driver']}")

    rt = runtime_dir()
    missing_rt = [p for p in REQUIRED_RUNTIME
                  if not os.path.isfile(os.path.join(rt, p))]
    if missing_rt:
        if not args.check_only:
            log("[..] 安装运行时...")
            for kind, name, exe in DEPENDENCIES:
                if not kind.startswith("rt_"):
                    continue
                # 按包粒度: 只装缺失文件所属的 rt 包, 文件已齐的跳过不重下
                own = [p for p in missing_rt if rt_package_owns(name, p)]
                if not own:
                    if not args.json:
                        log(f"[ok] 运行时 {name}: 所需文件已在, 跳过")
                    continue
                install_component(kind, name, exe)
                if not wait_rt_files(rt, own):
                    # 退避耗尽仍缺 -> 该包重装一次再验(解压半途/损坏自愈)
                    if not args.json:
                        log(f"[warn] {name} 解压后文件仍缺失, 重装一次...")
                    install_component(kind, name, exe)
                    wait_rt_files(rt, own)
            missing_rt = [p for p in REQUIRED_RUNTIME
                          if not os.path.isfile(os.path.join(rt, p))]
        # 只有安装后仍缺失才记问题(原逻辑安装前无条件先记 -> 装机成功也 rc=1)
        if missing_rt:
            report["problems"].append(f"运行时缺失: {missing_rt} ({rt})")

    # 应用级版本比对(第七十四阶段): 一次拉取 manifest(仅 ~10KB); 已安装
    # 组件按 exe_sha256 判旧自动更新; 拉取失败不阻塞(保留原行为)
    dist_manifest = None
    try:
        dist_manifest = json.loads(
            http_get(args.server.rstrip("/") + "/manifest.json"))
    except Exception as e:
        if not args.json:
            log(f"[warn] 分发 manifest 拉取失败(跳过版本比对): {e}")

    for kind, name, exe in DEPENDENCIES:
        if kind.startswith("rt_"):
            continue
        if args.only and args.only != name:
            continue
        d = locate_component(name, exe)
        if d:
            pkg = (pick_package(dist_manifest, "v5_app_" + name)
                   if dist_manifest else None)
            if pkg and app_needs_update(d, exe, pkg):
                if args.check_only:
                    report.setdefault("outdated", []).append(name)
                    if not args.json:
                        log(f"[warn] {name}: 已安装但版本过旧({d})"
                            " — 重跑 env_check(不带 --check-only)自动更新")
                    continue
                if not args.json:
                    log(f"[..] {name} 版本过旧(exe 哈希不匹配), 重新安装...")
                try:
                    d = install_component(kind, name, exe, dist_manifest)
                    report["actions"].append(f"updated {name} -> {d}")
                except Exception as e:
                    log(f"[warn] {name} 自动更新失败(保留现有版本): {e}")
                report.setdefault("components", {})[name] = d
                continue
            if not args.json:
                log(f"[ok] {name}: {d}")
            report.setdefault("components", {})[name] = d
            continue
        if args.check_only:
            report["problems"].append(f"{name} 未安装")
            continue
        log(f"[..] 安装 {name}...")
        d = install_component(kind, name, exe)
        report.setdefault("components", {})[name] = d
        report["actions"].append(f"installed {name} -> {d}")
        if not args.json:
            log(f"[ok] {name} 已安装: {d}")

    report["ready"] = not report["problems"]
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        if report["ready"]:
            log("== 就绪 ==")
        else:
            log("== 存在未解决问题 ==")
            for p in report["problems"]:
                log("  - " + p)
    sys.exit(0 if report["ready"] else 1)


if __name__ == "__main__":
    main()
