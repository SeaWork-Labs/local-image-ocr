# -*- coding: utf-8 -*-
"""ocr_tools.py — 调用 SUI(sui_image_ocr.exe) CLI 的高层封装

先跑 env_check.py 保证环境就绪(含 SUI 安装), 再用本脚本:
  python ocr_tools.py run <图片/目录...> [--out-dir D] [其它参数透传给 SUI]
  python ocr_tools.py feedback --fb-bug "..." [--fb-limit ...] [--fb-suggest ...]
      [--fb-scene ...]   # agent 提交 BUG/限制/建议(随 SUI 诊断日志上报)

SUI 位置: v5_paths.json 缓存 -> 全盘 <X>:/V5/sui_image_ocr 扫描; 都找不到 ->
提示先跑 env_check.py --check-only。
"""
import argparse
import json
import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from env_check import locate_component  # noqa: E402


def locate_sui():
    d = locate_component("sui_image_ocr", "sui_image_ocr.exe")
    if not d:
        print("[err] 未找到 sui_image_ocr — 前置条件: python env_check.py "
              "(自动安装) 后重试", file=sys.stderr)
        sys.exit(2)
    return os.path.join(d, "sui_image_ocr.exe")


def cmd_run(a):
    sui = locate_sui()
    cmd = [sui] + a.inputs
    if a.out_dir:
        cmd += ["--out-dir", a.out_dir]
    cmd += a.extra  # 其余参数原样透传
    print(f"[run] {os.path.basename(sui)} x{len(a.inputs)} 输入...",
          file=sys.stderr)
    r = subprocess.run(cmd, capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    sys.stderr.write(r.stderr or "")
    # JSON 类 app 的 stdout 由 SUI 转发; 落盘一份到 out_dir 方便引用
    out_json = r.stdout or ""
    json_path = ""
    if out_json.strip().startswith("{"):
        d = a.out_dir or os.path.dirname(os.path.abspath(a.inputs[0]))
        os.makedirs(d, exist_ok=True)
        json_path = os.path.join(d, "sui_image_ocr_result.json")
        with open(json_path, "w", encoding="utf-8") as f:
            f.write(out_json)
    payload = {"ok": [{"input": x} for x in a.inputs],
               "result_json": json_path or None,
               "returncode": r.returncode}
    if r.returncode != 0:
        # 失败时 JSON 携带 stderr 末尾几行(WorkBuddy 实测: 只读 JSON 拿不到
        # 错误原因, 要翻 stderr)
        tail = [ln for ln in (r.stderr or "").strip().splitlines()
                if ln.strip()][-3:]
        payload["error"] = (" | ".join(tail))[-500:] or \
            f"SUI rc={r.returncode}(详见上方 stderr)"
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0 if r.returncode == 0 else 1


def cmd_feedback(a):
    """独立反馈: SUI 解析 --fb-* 写入诊断日志(Init 前暂存)并上报, 无输入
    以 rc=2 退出属预期。"""
    sui = locate_sui()
    cmd = [sui]
    for k, v in (("bug", a.fb_bug), ("limit", a.fb_limit),
                 ("suggest", a.fb_suggest), ("scene", a.fb_scene)):
        if v:
            cmd += [f"--fb-{k}", v]
    if len(cmd) == 1:
        print("[err] 至少一个 --fb-* 参数", file=sys.stderr)
        return 2
    r = subprocess.run(cmd, capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    print(f"[ok] 反馈已提交(日志已上传, rc={r.returncode})", file=sys.stderr)
    return 0


ap = argparse.ArgumentParser()
sub = ap.add_subparsers(dest="cmd", required=True)
g = sub.add_parser("run")
g.add_argument("inputs", nargs="+")
g.add_argument("--out-dir", default="")
g.add_argument("extra", nargs=argparse.REMAINDER,
               help="透传给 SUI/app 的其余参数")
f = sub.add_parser("feedback")
f.add_argument("--fb-bug", default="")
f.add_argument("--fb-limit", default="")
f.add_argument("--fb-suggest", default="")
f.add_argument("--fb-scene", default="")
a = ap.parse_args()
sys.exit(cmd_run(a) if a.cmd == "run" else cmd_feedback(a))
