# WorkBuddy 自动更新屏蔽（Windows）

不改程序、不破签名、不动快捷方式，把 WorkBuddy 的自动更新关掉，随时可一键还原。

- **第 1 层**：关掉程序自带的配置开关 `startupForceAutoUpdate`，启动时直接跳过强制自动更新
- **第 2 层**：把更新包的下载落盘目录设为拒绝写入（`icacls /deny`），拦死残余的定时探测

程序本体（`WorkBuddy-app.exe`、`app.asar`）、数字签名、桌面图标、开始菜单项**全部保持官方原样**。

---

## 先说结论：效果

| 场景 | 屏蔽前 | 屏蔽后 |
|---|---|---|
| 启动时强制检查更新 | 每次都查，命中新版本就自动下载并重启升级 | 不查 |
| 后台每小时的更新探测 | 查询 + 可能下载 | 仍查询（轻量 GET，204 无新版本），**但永远下载不下来** |
| 桌面图标启动 | 正常 | 正常 |
| 其他应用拉起 WorkBuddy | 正常 | 正常 |
| 程序文件 / 签名 / asar | 官方 | 官方，一个字节都没动 |
| 想恢复自动更新 | — | 菜单选 `4`，一条命令 |

---

## 快速开始

```bash
git clone https://github.com/CodeEraCN/workbuddy-disable-autoupdate.git
cd workbuddy-disable-autoupdate
```

双击 **`disable-autoupdate.bat`**，选 `1`（一键屏蔽），然后**重启一次 WorkBuddy**。

想确认效果，再跑一次菜单选 `5`，会直接读 WorkBuddy 自己写的日志给出判定：

```
update-20261210.log  enabled=false source=user-setting  ->  OFF_CONFIRMED
```

装 Python 3.8+ 即可（脚本只用标准库）。没有 Python 的话，`.bat` 会提示并有兜底查找。

---

## 命令行用法

```bash
# 只读体检，输出 JSON
python tools/wb_guard.py --status

# 一键屏蔽（第 1 层 + 第 2 层）
python tools/wb_guard.py --all

# 只关官方开关（最干净，不动任何权限）
python tools/wb_guard.py --disable

# 只冻结下载目录（兜底，适合不想动配置的场合）
python tools/wb_guard.py --freeze

# 实测冻结是否真的拦得住（会真写一次文件再删掉）
python tools/wb_guard.py --verify-deny

# 完全还原成官方状态
python tools/wb_guard.py --restore

# 从官方日志验证是否真的关了
python tools/wb_verify.py
python tools/wb_verify.py --all          # 扫描历史每天的判定
```

安装目录默认自动探测（运行中进程 → 环境变量 `WORKBUDDY_HOME` → 注册表卸载项 → 快捷方式 → 常见路径）。探测失败时手动指定：

```bash
python tools/wb_guard.py --all --root "D:\Apps\WorkBuddy"
```

退出码：`0` 成功 / `2` 找不到安装目录 / `3` 冻结未全部生效 / `4` 入口还原异常 / `5` 需要先关闭应用。

---

## 原理（三分钟版）

WorkBuddy 的自动更新是 `check（网络）→ download（落盘）→ install（替换版本目录并重启）`。

**为什么不用网络层拦？**
更新检查走 `https://www.workbuddy.cn/v2/update`，和登录、API **同一个域名**，hosts 会把登录一起废掉；Chromium 的 PAC 对 `https` 只暴露 `scheme+host`，拿不到路径，所以按路径放行/阻断根本做不到。实测 PAC、代理、hosts 三条路都走不通。

**那拦哪？**
`download` 必须把安装包写进 `workbuddy-update-*` 缓存目录。把该目录设为当前用户拒绝写入，下载阶段就 `EPERM`，永远到不了 `install`。而且不碰程序文件，签名校验、asar integrity 全部不受影响。

**更优雅的是第 1 层。** 程序里本来就有这个开关，只是界面上被产品配置隐藏了：

```js
// main-bootstrap.js
function resolveStartupForceAutoPreference(e){
  return typeof e.userSetting == 'boolean' ? { enabled: e.userSetting, source: 'user-setting' }
       : typeof e.remoteFeature == 'boolean' ? { enabled: e.remoteFeature, source: 'remote-feature' }
       : typeof e.cachedSystemDefault == 'boolean' ? { enabled: e.cachedSystemDefault, ... }
       : typeof e.productBase == 'boolean' ? { enabled: e.productBase, source: 'product-base' }
       : { enabled: true, source: 'hardcoded-fallback' };
}

async function runStartupForceAutoUpdate(...) {
  const { enabled, source } = await readStartupForceAutoUpdateEnabled(configStore, productSource);
  if (!enabled) { startupRevealHold.release('startup-auto-update-disabled'); return; }  // 直接返回
  ...
}
```

`userSetting` 优先级最高，键名 `startupForceAutoUpdate`，存在 `%USERPROFILE%\.workbuddy\app\app-config.json`。写成 `false` 就赢了所有产品默认值。

细节、踩坑记录和判据表见 **[docs/how-it-works.md](docs/how-it-works.md)**。

---

## 验证方法

WorkBuddy 自己会把决策写进 `%USERPROFILE%\.workbuddy\logs\update\update-YYYYMMDD.log`：

```
Startup force auto-update: inputs userSetting=false, remoteFeature=<unset>, cachedSystemDefault=<unset>, productBase=true
Startup force auto-update: enabled=false source=user-setting
```

| 日志 | 含义 |
|---|---|
| `enabled=false source=user-setting` | ✅ 第 1 层生效，主升级路径已关闭 |
| `enabled=true source=product-base` | ❌ 仍是产品默认开启 |
| `[UpdateHttp] done ... status=204` | 定时探测，无新版本（正常残留，不下载） |
| `Failed to restore downloaded update ... EPERM` | ✅ 第 2 层生效，连目录都遍历不了 |

---

## 恢复原状

菜单选 `4`，或：

```bash
python tools/wb_guard.py --restore
```

会撤销目录冻结、删掉 `app-config.json` 里的开关（回到跟随产品默认），并把 `exe` / `asar` / 快捷方式还原成官方备份（仅在曾被改动时）。若应用正在运行，`exe` 那一步会被文件占用跳过 —— **先关闭 WorkBuddy 再执行**。

---

## 已知限制

1. **程序内还有三个不读该开关的定时器**（启动后 10s、30s、每小时各一次）。它们会发一条轻量 GET，命中 `204` 就结束；真出现新版本时，下载会被第 2 层拦死。想连这条 GET 都不发，只能改 `app.asar` —— 本项目刻意不做。
2. **Windows 磁盘清理可能删掉 `%TEMP%` 下的缓存目录**，目录没了 `deny` 规则也就没了。重跑菜单 `1`/`3` 即可恢复，10 秒。
3. **产品若改配置键名**，第 1 层会失效，但第 2 层（目录冻结）照旧有效。
4. **仅 Windows**。macOS 的更新链路完全不同，本项目不涉及。
5. 首次运行会创建 `app-config.json.orig-backup` 备份，请保留。

---

## 免责声明

本工具通过**软件自身提供的配置项**和**操作系统标准的文件权限**实现目的，不修改、不替换、不绕过任何程序代码与签名验证。

请仅用于你拥有管理权限的机器，并自行确认这样做不违反你与软件提供方之间的许可协议或所在组织的 IT 规定。用于规避付费、破解授权等场景与本项目无关。

## License

MIT
