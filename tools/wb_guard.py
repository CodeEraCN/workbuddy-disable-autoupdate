# -*- coding: utf-8 -*-
"""WorkBuddy 自动更新控制器（Windows）

屏蔽 WorkBuddy 的自动更新，分两层，都不修改程序本体：

  第 1 层（推荐）：关闭官方自带的「启动强制自动更新」开关
      配置项  startupForceAutoUpdate = false
      落在    %USERPROFILE%\\.workbuddy\\app\\app-config.json
      效果    启动时读到 enabled=false source=user-setting，直接 return，
              连版本检查的 HTTP 请求都不发（主升级路径彻底消失）

  第 2 层（兜底）：冻结更新下载目录
      把 %TEMP%、%LOCALAPPDATA%\\Temp、%APPDATA%\\WorkDaddy\\client-tmp\\*
      下所有 workbuddy-update-* 目录设为当前用户拒绝写入（icacls /deny W,D）
      效果    程序里还有三个独立定时器（启动后 10s / 30s / 每小时）会做轻量探测，
              它们不读上面的开关；一旦服务器真有新版本，下载落盘时 EPERM，
              永远到不了 install，也就永远不会自动换版本、自动重启

为什么要覆盖多个 TEMP 根
------------------------
WorkBuddy 启动时会把 TMP/TEMP 改写为自己的 %APPDATA%\\WorkDaddy\\client-tmp\\<locale>，
更新包实际落在那里（实测目录内会留有 WorkBuddy-Setup-<ver>.exe）。
python 的 tempfile.gettempdir() 随父进程环境漂移，单独用它必然漏掉，所以这里枚举全部候选。

为什么不能按域名拦
------------------
更新检查走 https://www.workbuddy.cn/v2/update，与登录/API 同域；Chromium 的 PAC 对 https
只暴露 scheme+host，拿不到路径，hosts 又会把登录一起废掉。所以网络层不可行，只能关开关 + 拦落盘。

用法
----
  python wb_guard.py --status           # 只读体检，输出 JSON
  python wb_guard.py --disable          # 关官方开关（第 1 层）
  python wb_guard.py --enable           # 恢复官方默认（撤销第 1 层）
  python wb_guard.py --freeze           # 冻结下载目录（第 2 层）
  python wb_guard.py --unfreeze         # 撤销冻结
  python wb_guard.py --all              # disable + freeze（推荐一次到位）
  python wb_guard.py --restore          # 全部还原成官方原样
  python wb_guard.py --verify-deny      # 真写一次，确认拦截生效
  python wb_guard.py --root D:\\WorkBuddy  # 手动指定安装目录（自动探测失败时用）

退出码：0 成功 / 3 冻结未全部生效 / 4 入口还原异常 / 5 需要用户先关闭应用
"""

import argparse
import glob
import json
import os
import shutil
import struct
import subprocess
import sys

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

APP_NAME = "WorkBuddy"
APP_EXE = "WorkBuddy-app.exe"
LAUNCHER_EXE = "WorkBuddy.exe"
FUSE_SENTINEL = b"dL7pKGdnNz796PbbjQWNKmHXBZaB9tsX"
FUSE_ON = 0x31    # EnableEmbeddedAsarIntegrityValidation opened（官方原版）
FUSE_OFF = 0x30   # 被关掉过（launcher 的签名校验会拒启）
PATCH_MARKER = b"wb-noupdate"   # 曾经改 asar 留下的标记，用于识别非原版
SETTING_KEY = "startupForceAutoUpdate"

USER = os.environ.get("USERNAME") or ""
USERPROFILE = os.environ.get("USERPROFILE") or os.path.expanduser("~")
APPDATA = os.environ.get("APPDATA") or os.path.join(USERPROFILE, "AppData", "Roaming")
LOCALAPPDATA = os.environ.get("LOCALAPPDATA") or os.path.join(USERPROFILE, "AppData", "Local")
CFG_DIR = os.path.join(USERPROFILE, ".workbuddy")
APP_CFG = os.path.join(CFG_DIR, "app", "app-config.json")


# ---------------------------------------------------------------- 基础工具
def log(msg):
    try:
        print(msg, flush=True)
    except Exception:
        pass


def run(args, timeout=180):
    """直接 CreateProcess，不经 shell，避免中文路径转义问题。"""
    try:
        r = subprocess.run(args, capture_output=True, timeout=timeout)
        raw = (r.stdout or b"") + (r.stderr or b"")
        return r.returncode, raw.decode("mbcs", "replace") if raw else ""
    except Exception as e:
        return -1, "%s: %s" % (type(e).__name__, e)


def icacls(*args):
    return run(["icacls"] + list(args))


def read_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default if default is not None else {}


def write_json_atomic(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp-wb"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


# ---------------------------------------------------------------- 安装目录探测
def _desktop_dir():
    """桌面可能被 OneDrive 重定向，优先读注册表 Shell Folders。"""
    try:
        import winreg
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Explorer\Shell Folders",
        ) as k:
            v, _ = winreg.QueryValueEx(k, "Desktop")
            if v and os.path.isdir(v):
                return v
    except Exception:
        pass
    for cand in (os.path.join(USERPROFILE, "Desktop"),
                 os.path.join(USERPROFILE, "OneDrive", "Desktop"),
                 os.path.join(USERPROFILE, "OneDrive", "桌面"),
                 os.path.join(USERPROFILE, "桌面")):
        if os.path.isdir(cand):
            return cand
    return os.path.join(USERPROFILE, "Desktop")


def links():
    """可能存在的 WorkBuddy 快捷方式（桌面 + 开始菜单），只返回实际存在的。"""
    cands = [
        os.path.join(_desktop_dir(), "WorkBuddy.lnk"),
        os.path.join(APPDATA, "Microsoft", "Windows", "Start Menu", "Programs", "WorkBuddy.lnk"),
        os.path.join(APPDATA, "Microsoft", "Windows", "Start Menu", "Programs", APP_NAME, "WorkBuddy.lnk"),
    ]
    seen, out = set(), []
    for p in cands:
        key = os.path.normcase(p)
        if key not in seen and os.path.isfile(p):
            seen.add(key)
            out.append(p)
    return out


def lnk_target(path):
    """从 .lnk 的 LinkInfo 结构里取出目标路径（只依赖结构体，不引第三方库）。"""
    try:
        with open(path, "rb") as f:
            d = f.read()
        flags = struct.unpack("<I", d[20:24])[0]
        pos = 76
        if flags & 0x1:
            pos += 2 + struct.unpack("<H", d[pos:pos + 2])[0]
        if not (flags & 0x2):
            return None
        li_size = struct.unpack("<I", d[pos:pos + 4])[0]
        base_off = struct.unpack("<I", d[pos + 16:pos + 20])[0]
        if not base_off:
            return None
        raw = d[pos + base_off:pos + li_size].split(b"\x00")[0]
        return raw.decode("mbcs", "replace")
    except Exception:
        return None


def _root_from_tasklist():
    """用 PowerShell 取运行中进程的路径，反推安装根目录。"""
    ps = (
        "Get-CimInstance Win32_Process -Filter \"Name='%s'\" | "
        "Select-Object -First 1 -ExpandProperty ExecutablePath" % APP_EXE
    )
    rc, out = run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps], timeout=40)
    p = (out or "").strip().splitlines()
    if rc == 0 and p and os.path.isfile(p[0].strip()):
        # <root>\versions\<ver>\WorkBuddy-app.exe
        return os.path.dirname(os.path.dirname(os.path.dirname(p[0].strip())))
    return None


def _root_from_registry():
    try:
        import winreg
    except Exception:
        return None
    keys = [
        (winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_LOCAL_MACHINE, r"Software\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_LOCAL_MACHINE, r"Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
    ]
    for hive, base in keys:
        try:
            with winreg.OpenKey(hive, base) as root:
                n = winreg.QueryInfoKey(root)[0]
                for i in range(n):
                    try:
                        sub = winreg.OpenKey(root, winreg.EnumKey(root, i))
                    except OSError:
                        continue
                    with sub:
                        try:
                            name = winreg.QueryValueEx(sub, "DisplayName")[0]
                        except OSError:
                            continue
                        if APP_NAME.lower() not in str(name).lower():
                            continue
                        for val in ("InstallLocation", "DisplayIcon"):
                            try:
                                v = winreg.QueryValueEx(sub, val)[0]
                            except OSError:
                                continue
                            v = str(v).strip('"').split(",")[0]
                            if val == "DisplayIcon" and v.lower().endswith(".exe"):
                                v = os.path.dirname(v)
                            if os.path.isdir(v) and os.path.isdir(os.path.join(v, "versions")):
                                return v
        except Exception:
            continue
    return None


def _root_from_links():
    for p in links():
        tgt = lnk_target(p)
        if not tgt:
            continue
        d = os.path.dirname(tgt)
        if os.path.basename(tgt).lower() == LAUNCHER_EXE.lower():
            if os.path.isdir(os.path.join(d, "versions")):
                return d
        if os.path.basename(tgt).lower() == APP_EXE.lower():
            r = os.path.dirname(os.path.dirname(d))   # ...\versions\<ver>\x.exe
            if os.path.isdir(os.path.join(r, "versions")):
                return r
    return None


def _root_from_guess():
    bases = []
    for var in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        v = os.environ.get(var)
        if v:
            bases.append(v)
    for letter in "CDEFG":
        bases.append("%s:\\" % letter)
    for b in bases:
        for name in (APP_NAME, APP_NAME.lower()):
            p = os.path.join(b, name)
            if os.path.isdir(os.path.join(p, "versions")):
                return p
    return None


def detect_root(explicit=None):
    if explicit and os.path.isdir(explicit):
        return os.path.normpath(explicit)
    for fn in (_root_from_tasklist, lambda: os.environ.get("WORKBUDDY_HOME"),
               _root_from_registry, _root_from_links, _root_from_guess):
        try:
            r = fn()
        except Exception:
            r = None
        if r and os.path.isdir(r):
            return os.path.normpath(r)
    return None


# ---------------------------------------------------------------- 版本目录 / exe
def pick_version_dir(root):
    if not root:
        return None
    # 1) 官方最近一次启动记录的版本最准
    ver = read_json(os.path.join(CFG_DIR, "last-launch.json"), {}).get("version")
    if ver:
        p = os.path.join(root, "versions", str(ver))
        if os.path.isdir(p):
            return p
    # 2) 退回按修改时间取最新
    dirs = [d for d in glob.glob(os.path.join(root, "versions", "*")) if os.path.isdir(d)]
    if not dirs:
        return None
    dirs.sort(key=lambda p: os.path.getmtime(p), reverse=True)
    return dirs[0]


def app_exe(vdir):
    return os.path.join(vdir, APP_EXE) if vdir else None


def fuse_byte(exe):
    if not exe or not os.path.isfile(exe):
        return None
    try:
        with open(exe, "rb") as f:
            d = f.read()
    except OSError:
        return None
    i = d.find(FUSE_SENTINEL)
    if i < 0:
        return None
    return d[i + len(FUSE_SENTINEL) + 2 + 4]


def exe_is_official(exe):
    return fuse_byte(exe) == FUSE_ON


# ---------------------------------------------------------------- asar
def asar_path(vdir):
    return os.path.join(vdir, "resources", "app.asar") if vdir else None


def asar_state(vdir):
    """只判断「是否被本地补丁改过」，不解析 header。

    官方 asar 不可能包含 PATCH_MARKER 这个字符串，命中即说明被改过。
    """
    p = asar_path(vdir)
    if not p or not os.path.isfile(p):
        return {"exists": False, "markers": -1, "size": 0}
    markers = 0
    try:
        with open(p, "rb") as f:
            prev = b""
            while True:
                chunk = f.read(8 << 20)
                if not chunk:
                    break
                buf = prev + chunk
                markers += buf.count(PATCH_MARKER)
                prev = buf[-len(PATCH_MARKER):]
    except OSError as e:
        return {"exists": True, "markers": -1, "size": 0, "error": str(e)}
    return {"exists": True, "markers": markers, "size": os.path.getsize(p)}


def restore_asar(vdir):
    """asar 若被改过，用备份覆盖；没有备份则不动并如实报告。"""
    p = asar_path(vdir)
    if not p:
        return False, "asar not found"
    st = asar_state(vdir)
    if st["markers"] == 0:
        return True, "asar official"
    bak = p + ".orig-backup"
    if not os.path.isfile(bak):
        return False, "asar patched but no backup (%d markers)" % st["markers"]
    try:
        shutil.copy2(bak, p)
    except OSError as e:
        return False, "asar copy failed (app running?): %s" % e
    return asar_state(vdir)["markers"] == 0, "asar restored from backup"


def restore_exe(vdir):
    exe = app_exe(vdir)
    if not exe or not os.path.isfile(exe):
        return False, "app exe not found"
    if fuse_byte(exe) == FUSE_ON:
        return True, "already official"
    bak = exe + ".orig-backup"
    if not os.path.isfile(bak):
        return False, "exe fuse=0x30 but no backup; reinstall recommended"
    try:
        shutil.copy2(bak, exe)
    except OSError as e:
        return False, "copy failed (app still running?): %s" % e
    return fuse_byte(exe) == FUSE_ON, "restored"


def restore_links(root):
    out = []
    for p in links():
        where = "Desktop" if os.path.basename(os.path.dirname(p)).lower() in ("desktop", "桌面") else "Programs"
        tgt = (lnk_target(p) or "").lower()
        if tgt.endswith(LAUNCHER_EXE.lower()) and "versions" not in tgt:
            out.append((where, "already official"))
            continue
        bak = p + ".orig-backup"
        if not os.path.isfile(bak):
            out.append((where, "pointed to %s, no backup to restore" % (tgt or "unknown")))
            continue
        try:
            shutil.copy2(bak, p)
            out.append((where, "restored -> %s" % lnk_target(p)))
        except OSError as e:
            out.append((where, "failed: %s" % e))
    return out


# ---------------------------------------------------------------- 第 1 层：官方开关
def auto_update_setting():
    """True/False/None（None = 未设置，跟随产品默认）。"""
    v = read_json(APP_CFG, {}).get(SETTING_KEY)
    return v if isinstance(v, bool) else None


def set_auto_update(enabled):
    cfg = read_json(APP_CFG, {})
    bak = APP_CFG + ".orig-backup"
    if not os.path.isfile(bak) and os.path.isfile(APP_CFG):
        try:
            shutil.copy2(APP_CFG, bak)
        except OSError:
            pass
    if enabled is None:
        cfg.pop(SETTING_KEY, None)
    else:
        cfg[SETTING_KEY] = bool(enabled)
    try:
        write_json_atomic(APP_CFG, cfg)
    except OSError as e:
        return False, "write failed: %s" % e
    # 立刻回读，确认没有被并发写覆盖
    now = auto_update_setting()
    if enabled is not None and now != bool(enabled):
        return False, "written but read back %r" % (now,)
    return True, "written %s=%r" % (SETTING_KEY, enabled)


# ---------------------------------------------------------------- 第 2 层：冻结下载目录
def _temp_roots():
    """所有可能被当作 TEMP 的根目录。见文件头「为什么要覆盖多个 TEMP 根」。"""
    roots = []

    def add(p):
        if not p:
            return
        p = os.path.normpath(p)
        if p not in roots:
            roots.append(p)

    for var in ("TEMP", "TMP"):
        add(os.environ.get(var))
    if LOCALAPPDATA:
        add(os.path.join(LOCALAPPDATA, "Temp"))
    if APPDATA:
        client_tmp = os.path.join(APPDATA, "WorkDaddy", "client-tmp")
        add(client_tmp)
        try:
            for n in os.listdir(client_tmp):
                q = os.path.join(client_tmp, n)
                if os.path.isdir(q):
                    add(q)
        except OSError:
            pass
    return roots


def update_cache_dirs():
    """返回 [(path, kind)]：所有 TEMP 根下的 update 缓存 + userData 兜底 + 旧式 installer。"""
    dirs, seen = [], set()

    def push(path, kind):
        path = os.path.normpath(path)
        if path in seen:
            return
        seen.add(path)
        dirs.append((path, kind))

    for root in _temp_roots():
        tag = os.path.basename(root.rstrip("\\/")) or root
        try:
            names = [n for n in os.listdir(root) if n.startswith("workbuddy-update-")]
        except OSError:
            names = []
        for n in names:
            p = os.path.join(root, n)
            if os.path.isdir(p):
                push(p, "zip-cache@%s" % tag)

    ud = os.path.join(CFG_DIR, "app")
    try:
        for n in os.listdir(ud):
            if n.startswith("workbuddy-update-"):
                p = os.path.join(ud, n)
                if os.path.isdir(p):
                    push(p, "zip-cache-userdata")
    except OSError:
        pass

    if LOCALAPPDATA:
        push(os.path.join(LOCALAPPDATA, "@genieworkbuddy-desktop-updater"), "legacy-installer")
    return dirs


def dir_deny_state(path):
    if not os.path.isdir(path):
        return "absent"
    rc, out = icacls(path)
    if rc != 0:
        return "unknown"
    for line in out.splitlines():
        low = line.lower()
        if "deny" in low and USER and USER.lower() in low:
            return "denied"
        if "(deny)" in low:
            return "denied"
    return "open"


def freeze():
    ace = "%s:(OI)(CI)(W,D)" % (USER or os.environ.get("USERDOMAIN", "") + "\\" + "USERNAME")
    results = []
    for path, kind in update_cache_dirs():
        try:
            os.makedirs(path, exist_ok=True)
        except OSError as e:
            results.append((kind, path, "mkdir failed: %s" % e))
            continue
        if dir_deny_state(path) == "denied":
            results.append((kind, path, "already denied"))
            continue
        rc, _ = icacls(path, "/deny", ace)
        results.append((kind, path, "deny rc=%d state=%s" % (rc, dir_deny_state(path))))
    return results


def unfreeze():
    results = []
    for path, kind in update_cache_dirs():
        if not os.path.isdir(path):
            results.append((kind, path, "absent"))
            continue
        rc, _ = icacls(path, "/remove:d", USER)
        results.append((kind, path, "remove rc=%d state=%s" % (rc, dir_deny_state(path))))
    return results


def verify_deny():
    checks = []
    for path, kind in update_cache_dirs():
        if not os.path.isdir(path):
            checks.append((kind, path, False))
            continue
        probe = os.path.join(path, ".wb_guard_probe.tmp")
        try:
            with open(probe, "wb") as f:
                f.write(b"probe")
        except OSError:
            checks.append((kind, path, True))
            continue
        try:
            os.remove(probe)
        except OSError:
            pass
        checks.append((kind, path, False))
    return checks


# ---------------------------------------------------------------- 运行状态
def app_running():
    rc, out = run(["tasklist", "/FI", "IMAGENAME eq %s" % APP_EXE, "/NH"])
    return APP_EXE.lower() in (out or "").lower()


# ---------------------------------------------------------------- 命令
def snapshot(root):
    vdir = pick_version_dir(root)
    exe = app_exe(vdir)
    fb = fuse_byte(exe)
    dirs = [{"kind": k, "path": p, "state": dir_deny_state(p)} for p, k in update_cache_dirs()]
    asar = asar_state(vdir)
    return {
        "install_root": root,
        "version_dir": vdir,
        "app_exe": exe,
        "exe_fuse_byte": ("0x%02x" % fb) if fb is not None else None,
        "exe_official": fb == FUSE_ON,
        "asar_exists": asar["exists"],
        "asar_markers": asar["markers"],
        "launcher": os.path.join(root, LAUNCHER_EXE) if root else None,
        "auto_update_setting": auto_update_setting(),
        "auto_update_config": APP_CFG,
        "links": [{"path": p, "target": lnk_target(p)} for p in links()],
        "cache_dirs": dirs,
        "frozen": all(d["state"] == "denied" for d in dirs) if dirs else False,
        "app_running": app_running(),
    }


def cmd_status(root):
    log(json.dumps(snapshot(root), ensure_ascii=True, indent=2))
    return 0


def cmd_disable(root):
    ok, msg = set_auto_update(False)
    log("[开关] %s" % msg)
    log("      配置文件: %s" % APP_CFG)
    log("      提示: 已运行中的进程读的是启动时的值，重启 WorkBuddy 后生效。")
    return 0 if ok else 5


def cmd_enable(root):
    ok, msg = set_auto_update(None)
    log("[开关] %s（恢复跟随产品默认）" % msg)
    return 0 if ok else 5


def cmd_freeze(root):
    for kind, path, msg in freeze():
        log("  %-22s %s" % (kind, msg))
    allok = True
    log("-- 实测是否真的写不进 --")
    for kind, path, blocked in verify_deny():
        log("  %-22s blocked=%s  %s" % (kind, blocked, path))
        allok = allok and blocked
    log("RESULT frozen=%s" % allok)
    return 0 if allok else 3


def cmd_unfreeze(root):
    for kind, path, msg in unfreeze():
        log("  %-22s %s" % (kind, msg))
    log("RESULT unfrozen")
    return 0


def cmd_all(root):
    rc1 = cmd_disable(root)
    log("")
    rc2 = cmd_freeze(root)
    log("")
    log("=" * 60)
    log("第 1 层（官方开关）%s ｜ 第 2 层（目录冻结）%s" %
        ("OK" if rc1 == 0 else "FAIL", "OK" if rc2 == 0 else "FAIL"))
    log("重启 WorkBuddy 后彻底生效。")
    return 0 if (rc1 == 0 and rc2 == 0) else max(rc1, rc2)


def cmd_restore(root):
    log("1) 撤销目录冻结")
    for kind, path, msg in unfreeze():
        log("   %-22s %s" % (kind, msg))
    log("2) 恢复官方开关")
    ok, msg = set_auto_update(None)
    log("   %s" % msg)
    log("3) 还原程序入口")
    vdir = pick_version_dir(root)
    ok_exe, msg_exe = restore_exe(vdir)
    log("   exe  : %s" % msg_exe)
    ok_asar, msg_asar = restore_asar(vdir)
    log("   asar : %s" % msg_asar)
    for where, msg in restore_links(root):
        log("   lnk  : %-9s %s" % (where, msg))
    log("RESULT restored")
    return 0


def cmd_restore_entry(root):
    vdir = pick_version_dir(root)
    ok, msg = restore_exe(vdir)
    log("exe  : %s" % msg)
    ok2, msg2 = restore_asar(vdir)
    log("asar : %s" % msg2)
    for where, m in restore_links(root):
        log("lnk  : %-9s %s" % (where, m))
    return 0 if (ok and ok2) else 4


def cmd_verify(root):
    allok = True
    for kind, path, blocked in verify_deny():
        log("%-22s blocked=%s  %s" % (kind, blocked, path))
        allok = allok and blocked
    log("RESULT all_blocked=%s" % allok)
    return 0 if allok else 3


def main():
    ap = argparse.ArgumentParser(add_help=True, description="WorkBuddy 自动更新控制器")
    ap.add_argument("--root", help="WorkBuddy 安装根目录，默认自动探测")
    g = ap.add_mutually_exclusive_group()
    for flag, text in (
        ("status", "只读体检"),
        ("disable", "关官方开关（第 1 层）"),
        ("enable", "恢复官方默认开关"),
        ("freeze", "冻结下载目录（第 2 层）"),
        ("unfreeze", "撤销冻结"),
        ("all", "disable + freeze"),
        ("restore", "全部还原为官方"),
        ("verify-deny", "实测冻结是否生效"),
        ("restore-entry", "还原 exe / asar / 快捷方式"),
    ):
        g.add_argument("--" + flag, action="store_true", help=text)
    args = ap.parse_args()

    root = detect_root(args.root)
    if not root and not args.status:
        log("[x] 找不到 WorkBuddy 安装目录。请用 --root 指定，例如：")
        log("    python wb_guard.py --all --root D:\\WorkBuddy")
        return 2
    if root:
        log("[root] %s" % root)

    if args.status:
        return cmd_status(root)
    if args.disable:
        return cmd_disable(root)
    if args.enable:
        return cmd_enable(root)
    if args.freeze:
        return cmd_freeze(root)
    if args.unfreeze:
        return cmd_unfreeze(root)
    if args.all:
        return cmd_all(root)
    if args.restore:
        return cmd_restore(root)
    if args.verify_deny:
        return cmd_verify(root)
    if args.restore_entry:
        return cmd_restore_entry(root)
    ap.print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main())
