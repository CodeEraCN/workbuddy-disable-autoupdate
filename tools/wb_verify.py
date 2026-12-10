# -*- coding: utf-8 -*-
"""验证「启动强制自动更新」是否真的关了 —— 直接读官方自己的更新日志。

判据来自 WorkBuddy 写入的 %USERPROFILE%\\.workbuddy\\logs\\update\\update-YYYYMMDD.log：

    Startup force auto-update: inputs userSetting=<true|false|unset> ...
    Startup force auto-update: enabled=<true|false> source=<user-setting|remote-feature|
                                                   cached-system-default|product-base>

  enabled=false source=user-setting   -> 主升级路径已关闭（本工具的目标状态）
  enabled=true  source=product-base   -> 仍是产品默认打开，第 1 层没生效

另外统计本次会话的 [UpdateHttp] 请求数：关闭后应为 0；
若出现 1~3 条 status=204，那是程序里三个不读该开关的定时探测（启动后 10s/30s/每小时），
它们只查询不下载，属正常残留，可配合 --freeze 拦死落盘。

用法：
  python wb_verify.py            # 读最新一份日志的最后一次会话
  python wb_verify.py --all      # 扫描全部日志，列出每天的最后判定
"""

import argparse
import glob
import json
import os
import re
import sys

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

PROFILE = os.environ.get("USERPROFILE") or os.path.expanduser("~")
LOGDIR = os.path.join(PROFILE, ".workbuddy", "logs", "update")
CFG = os.path.join(PROFILE, ".workbuddy", "app", "app-config.json")

RE_INPUTS = re.compile(r"inputs userSetting=(\S+?)[,\s]")
RE_DECISION = re.compile(r"auto-update: enabled=(\w+) source=([\w\-]+)")


def read_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def last_session(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
    except OSError:
        return [], None
    idx = 0
    for i, ln in enumerate(lines):
        if "Session started at" in ln:
            idx = i
    return lines[idx:], (lines[idx].strip() if idx < len(lines) else None)


def analyse(lines):
    enabled = source = setting = None
    http_204 = http_all = 0
    for ln in lines:
        m = RE_INPUTS.search(ln)
        if m:
            setting = m.group(1)
        m = RE_DECISION.search(ln)
        if m:
            enabled, source = m.group(1), m.group(2)
        if "[UpdateHttp] route origin=" in ln:
            http_all += 1
        if "[UpdateHttp] done" in ln and "status=204" in ln:
            http_204 += 1
    return {
        "userSetting": setting,
        "enabled": enabled,
        "source": source,
        "update_http_requests": http_all,
        "update_http_204": http_204,
    }


def verdict_of(r, cfg_off):
    if r["enabled"] == "false" and r["source"] == "user-setting":
        return "OFF_CONFIRMED"
    if cfg_off and r["enabled"] in ("true", None):
        return "CONFIG_WRITTEN_NEED_RESTART"
    if r["enabled"] == "true":
        return "STILL_ON"
    return "INCONCLUSIVE"


HINT = {
    "OFF_CONFIRMED": "开关已生效：启动时不再走强制自动更新，重启也不会自动换版本。",
    "CONFIG_WRITTEN_NEED_RESTART": "配置已写好，但当前进程启动早于写入时间，重启 WorkBuddy 即生效。",
    "STILL_ON": "仍显示产品默认开启：检查 app-config.json 是否被回写，或改用目录冻结兜底。",
    "INCONCLUSIVE": "日志里没有判定行，换 --all 看历史，或重启后再跑一次。",
}


def main():
    ap = argparse.ArgumentParser(description="从官方日志验证自动更新是否关闭")
    ap.add_argument("--all", action="store_true", help="扫描全部日志")
    ap.add_argument("--json", action="store_true", help="只输出 JSON")
    args = ap.parse_args()

    cfg = read_json(CFG)
    cfg_off = cfg.get("startupForceAutoUpdate") is False
    files = sorted(glob.glob(os.path.join(LOGDIR, "update-*.log")))
    if not files:
        print("找不到更新日志目录: %s" % LOGDIR)
        return 1

    targets = files if args.all else files[-1:]
    report = {
        "config_file": CFG,
        "startupForceAutoUpdate": cfg.get("startupForceAutoUpdate"),
        "sessions": [],
    }
    for fp in targets:
        lines, sess = last_session(fp)
        r = analyse(lines)
        entry = {"file": os.path.basename(fp), "session": (sess or "")[:40]}
        entry.update(r)
        entry["verdict"] = verdict_of(r, cfg_off)
        report["sessions"].append(entry)

    last = report["sessions"][-1]
    report["verdict"] = last["verdict"]

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if last["verdict"] == "OFF_CONFIRMED" else 3

    for s in report["sessions"]:
        print("%-24s %-28s enabled=%-5s source=%-20s http=%d(204:%d)  -> %s" % (
            s["file"], s["session"], s["enabled"], s["source"],
            s["update_http_requests"], s["update_http_204"], s["verdict"]))
    print()
    print("配置文件 : %s" % CFG)
    print("开关值   : %r  (False=已关闭)" % report["startupForceAutoUpdate"])
    print("判定     : %s" % last["verdict"])
    print("说明     : %s" % HINT[last["verdict"]])
    print()
    if last["verdict"] == "OFF_CONFIRMED" and last["update_http_requests"] > 0:
        print("注：仍有 %d 条更新探测请求（204=无新版本）。这些来自程序内不读开关的定时器，"
              "只查询不下载；若担心，用 --freeze 冻结下载目录即可兜底。" % last["update_http_requests"])
    return 0 if last["verdict"] == "OFF_CONFIRMED" else 3


if __name__ == "__main__":
    sys.exit(main())
