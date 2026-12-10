# 工作原理与排查记录

面向想搞清楚"为什么这么做"、或者想自己动手改的人。所有结论都来自在一台真实安装的
WorkBuddy 5.12.3（Windows x64，Electron 37）上的实测。

---

## 1. 更新链路总览

```
启动
 └─ runStartupForceAutoUpdate()          ← 主升级路径（会"自动下载 + 自动重启升级"）
     ├─ 读配置，合并优先级：userSetting > remoteFeature > cachedSystemDefault > productBase
     ├─ enabled=true  → checkStartupForceAutoUpdate()：查版本，命中就下载、校验、安装、重启
     └─ enabled=false → 直接 return，什么都不做

旁路定时器（不读上面那个开关）
 ├─ setTimeout(..., 1e4)  启动后 10s  → checkForceUpgrade()      强制升级检查
 ├─ setTimeout(..., 3e4)  启动后 30s  → checkForUpdates()        常规更新检查
 └─ setInterval(..., 36e5) 每 1 小时  → checkForUpdates() + checkForceUpgrade()

UpdateService.checkForUpdates()
 ├─ GET https://www.workbuddy.cn/v2/update?platform=...&version=...
 ├─ 204 → 无新版本，结束
 └─ 200 且带 url/version → 下载到 workbuddy-update-<arch>-<app>\versioned-x64\
      └─ 校验 → 解到 %INSTALL_ROOT%\versions\<新版本>\ → 重启切换
```

关键点：**只要"下载落盘"这一步失败，后面的安装、重启就永远发生不了**。这是整个方案的立足点。

---

## 2. 为什么不能在网络层解决

实测三条路都不通：

| 手段 | 结果 | 原因 |
|---|---|---|
| hosts 把 `www.workbuddy.cn` 指向黑洞 | ❌ 不可行 | 更新检查与登录/API **同域**，一起废掉 |
| PAC 按路径 `block` | ❌ 无效 | Chromium 对 `https` 传给 PAC 的只有 `scheme+host`，路径被剥掉 |
| 系统代理指向本地拦截服务 | ❌ 无效 | 同上；且用户一旦关闭系统代理就整体失效 |

PAC 确实工作正常（"无条件代理所有流量"可以复现生效），但在 https 下拿不到 URL path，
就无法只拦 `/v2/update` 而放行登录。所以网络层只能整域拦截，代价太大。

---

## 3. 第 1 层：关掉官方开关（推荐）

### 3.1 代码路径

```js
// main-bootstrap.js
var SETTING_KEY_USER_STARTUP_FORCE_AUTO_UPDATE = 'startupForceAutoUpdate';
var SETTING_KEY_SYSTEM_STARTUP_FORCE_AUTO_UPDATE_DEFAULT = 'startupForceAutoUpdateSystemDefault';
var PRODUCT_FEATURE_STARTUP_FORCE_AUTO_UPDATE_DEFAULT = 'StartupForceAutoUpdateDefault';

async function readStartupForceAutoUpdateEnabled(configStore, productSource) {
  const n = await readBooleanFromConfig(configStore, SETTING_KEY_USER_STARTUP_FORCE_AUTO_UPDATE);
  const r = await readBooleanFromConfig(configStore, SETTING_KEY_SYSTEM_STARTUP_FORCE_AUTO_UPDATE_DEFAULT);
  ...
  return { userSetting: n, remoteFeature: ..., cachedSystemDefault: r, productBase: s };
}

function resolveStartupForceAutoPreference(e) {
  return typeof e.userSetting === 'boolean' ? { enabled: e.userSetting, source: 'user-setting' }
       : typeof e.remoteFeature === 'boolean' ? { enabled: e.remoteFeature, source: 'remote-feature' }
       : typeof e.cachedSystemDefault === 'boolean' ? { enabled: e.cachedSystemDefault, source: 'cached-system-default' }
       : typeof e.productBase === 'boolean' ? { enabled: e.productBase, source: 'product-base' }
       : { enabled: true, source: 'hardcoded-fallback' };
}

async function runStartupForceAutoUpdate(ctx, configStore, productSource) {
  const { enabled, source } = await readStartupForceAutoUpdateEnabled(configStore, productSource);
  if (!enabled) { startupRevealHold.release('startup-auto-update-disabled'); return; }
  ...
}
```

`userSetting` 是最高优先级。所以写一个 `false` 就压过所有远端和产品默认值。

### 3.2 配置存在哪

`AppConfigService` 的文件是 `<userData>\app-config.json`，即：

```
%USERPROFILE%\.workbuddy\app\app-config.json
```

`configStore.get(key)` 直接按 key 取值，文件形如：

```json
{
  "locale": "zh-CN",
  "startupForceAutoUpdate": false
}
```

写入后无需任何补丁，重启即生效，日志会变成：

```
Startup force auto-update: inputs userSetting=false, remoteFeature=<unset>, cachedSystemDefault=<unset>, productBase=true
Startup force auto-update: enabled=false source=user-setting
```

### 3.3 为什么界面上找不到这个开关

渲染层是有的：

```js
// 设置项定义
{ id: 'settings.startupForceAutoUpdate', titleKey: 'settings.startupForceAutoUpdate.label', ... }

// 可见性由产品特性控制
var FDe = 'ShowStartupForceAutoUpdateSetting';   // defaultEnabled: false
visible = Rg(FDe, { mode: 'enable', defaultEnabled: false }) && typeof saveStartupForceAutoUpdate === 'function'
```

中文文案是「启动强制自动更新 —— 开启后 WorkBuddy 启动时若检测到新版本，会自动下载并重启升级，无需手动确认」。

但产品配置里没有下发 `ShowStartupForceAutoUpdateSetting`，实测日志：

```
Startup force auto-update: raw productFeatures source=daemon-state, totalKeys=131,
    hasShowSetting=false, hasDefaultKey=false, rawDefaultValue=undefined
```

`hasShowSetting=false` ⇒ 开关被隐藏，用户在设置页里根本看不到。所以只能走配置文件。

---

## 4. 第 2 层：冻结下载目录

### 4.1 真实落点在哪（这是本项目最容易踩的坑）

一开始按 `%TEMP%\workbuddy-update-x64-workbuddy\versioned-x64` 冻结，看起来生效了，
但实际更新的落点是：

```
%APPDATA%\WorkDaddy\client-tmp\<locale>\workbuddy-update-x64-workbuddy\
%APPDATA%\WorkDaddy\client-tmp\<locale>\workbuddy-update-x64-workbuddy\versioned-x64\
```

原因：**WorkBuddy 启动时会把自己的 `TMP`/`TEMP` 改写成 `%APPDATA%\WorkDaddy\client-tmp\<locale>`**。
在这个目录里能看到遗留的 `WorkBuddy-Setup-<版本>.exe`（单个约 470 MB），就是它下载的。

而 Python 的 `tempfile.gettempdir()` 读的是**当前进程继承来的** `TEMP`，
从不同的父进程启动会得到不同答案 —— 用它算路径必然漏。

所以 `update_cache_dirs()` 改为枚举全部候选根：

```python
roots = { %TEMP%, %TMP%, %LOCALAPPDATA%\Temp, %APPDATA%\WorkDaddy\client-tmp }
roots |= { %APPDATA%\WorkDaddy\client-tmp\* 下所有子目录 }   # 多语言/多区域
# 每个 root 下找出所有 workbuddy-update-* 目录
# 再加 %USERPROFILE%\.workbuddy\app\workbuddy-update-*
# 再加 %LOCALAPPDATA%\@genieworkbuddy-desktop-updater
```

### 4.2 权限怎么设

```bat
icacls "<dir>" /deny "<user>:(OI)(CI)(W,D)"
```

- `(OI)(CI)`：继承到当前目录的全部文件和子目录
- `(W,D)`：拒绝写入 + 删除；`W` 已包含创建、追加、改属性

`/deny` ACE 优先级高于普通允许 ACE，所以即使是目录的属主也写不进去。
撤销用 `icacls "<dir>" /remove:d "<user>"`。

实测拦截效果（日志原样）：

```
[WARN] [win32] Failed to restore downloaded update on startup:
       EPERM: operation not permitted, scandir '...\workbuddy-update-x64-workbuddy\versioned-x64'
```

`wb_guard.py --verify-deny` 会真写一次文件来确认，而不是只看 `icacls` 的输出。

### 4.3 目录会被"自体恢复"

`freeze` 会对不存在的目录先 `makedirs` 再设 `deny`，否则程序自己建目录就绕过了。
代价是会在几个位置留下空的 `workbuddy-update-*` 目录，属正常现象。

---

## 5. 三个旁路定时器

```js
setTimeout(() => { !isArchMismatched() && checkForUpdates()... }, 3e4)          // 启动 +30s
setTimeout(() => { !isArchMismatched() && checkForceUpgrade()... }, 1e4)       // 启动 +10s
setInterval(() => { !isArchMismatched() && (checkForUpdates(), checkForceUpgrade())... }, 36e5)  // 每小时
```

它们**不读** `startupForceAutoUpdate`。实测关闭开关后的日志：

```
15:38:16  [UpdateHttp] route origin=https://www.workbuddy.cn via=direct     ← +10s 那一次
15:38:17  [UpdateHttp] done ... status=204 elapsedMs=1192
15:38:36  State changed: checking                                           ← +30s 那一次
15:38:36  [UpdateHttp] done ... status=204 elapsedMs=325
```

`204 = No Content`，即"无新版本"，不会下载。真正出现新版本时，下载会被第 4 节的权限拦住。

想连这三条 GET 都不发，只能力气花在 `app.asar` 上（把三个定时器连同 `runStartupForceAutoUpdate`
一起改成空实现）。本项目**刻意不做** —— 改 asar 需要重算 integrity，风险与维护成本都高，而且
每次版本升级都要重做。

---

## 6. 判据速查

| 要看什么 | 看哪里 | 期望值 |
|---|---|---|
| 开关是否生效 | `logs\update\update-*.log` | `enabled=false source=user-setting` |
| 是否还在下载 | 同上 | 不应出现 `downloading` / `downloaded` 状态 |
| 目录权限 | `icacls <dir>` | 包含 `<user>:(DENY)(W,D)` |
| 权限是否真拦得住 | `wb_guard.py --verify-deny` | `blocked=True` |
| exe 是否官方 | `wb_guard.py --status` | `exe_fuse_byte=0x31`、`exe_official=true` |
| asar 是否官方 | 同上 | `asar_markers=0` |
| 应用能否启动 | `logs\AppStartup.log` | 出现 `[AppStartup] ... appVersion=5.12.3` |

> `appVersion=` 为空的那条 `[AppStartup]` 是版本号初始化之前写的第一行，正常；
> 紧跟其后 `[ArdotDesignFeatureNotEnabled] ... appVersion=5.12.3` 有版本号，才说明 asar 被接受。

---

## 7. 走过的弯路（别重复踩）

### 7.1 改 Electron fuse 关掉 asar 校验 → launcher 静默拒启

`WorkBuddy-app.exe` 里有 Electron fuse 块，sentinel 是 `dL7pKGdnNz796PbbjQWNKmHXBZaB9tsX`，
第 5 个目标位是 `EnableEmbeddedAsarIntegrityValidation`：`0x31` = enabled，`0x30` = disabled。

把它改成 `0x30` 后，直接双击 `WorkBuddy-app.exe` 能跑，但用 launcher `WorkBuddy.exe` 启动会**静默失败**：
没有错误框、没有事件日志、没有 launcher 日志。因为 launcher 导入了
`WinVerifyTrust` / `WTHelperGetProvSignerFromChain` / `BCryptHashData`，改一个字节就破坏了 Authenticode，
校验不通过直接退出。

⇒ **别动 exe。**

### 7.2 改 asar → 应用秒退

asar 头部每个成员都带 `integrity.hash` 和 `blocks`。只改内容不重算 hash，Electron 会直接拒绝加载。
另外成员内容的真实起点是 `base + offset + 1`（offset 位置有 1 字节占位），从 `offset` 开始写会错位一字节。

⇒ 本项目不打 asar 补丁；`asar_state()` 只做只读判定（扫描补丁标记字符串）。

### 7.3 改快捷方式指向 `WorkBuddy-app.exe` → 其他应用拉起失败

绕过 launcher 直启 app.exe 能开机，但任何通过快捷方式 / App Paths 拉起 WorkBuddy 的第三方程序都会失败。

⇒ **快捷方式必须指向 launcher `<安装根>\WorkBuddy.exe`。**

### 7.4 用 `taskkill /T` 关应用来还原 exe

如果还原脚本自身在应用的进程树里，`/T` 会把脚本一起杀掉；而且 `exe` 运行时被映像锁占用，
复制必然 `WinError 32` / `taskkill` 返回 `rc=5`。

⇒ 正确做法：**让用户手动关闭应用**，脚本轮询等待进程退出后再动文件（`wb_guard.py --restore` 就是这样）。

### 7.5 用 `tempfile.gettempdir()` 算缓存目录

见 4.1。父进程环境不同，答案就不同。

---

## 8. 目录结构

```
workbuddy-disable-autoupdate/
├── disable-autoupdate.bat     # 菜单式入口（GBK + CRLF，双击即用）
├── tools/
│   ├── wb_guard.py            # 主工具：探测 / 开关 / 冻结 / 还原 / 体检
│   └── wb_verify.py           # 读官方日志判定是否真的关了
├── docs/
│   └── how-it-works.md        # 本文
└── README.md
```

`wb_guard.py` 的安装目录探测顺序：

1. `--root` 参数
2. 运行中的 `WorkBuddy-app.exe` 进程路径（反推 `<root>\versions\<ver>\...`）
3. 环境变量 `WORKBUDDY_HOME`
4. 注册表卸载项（`DisplayName` 含 WorkBuddy，取 `InstallLocation` / `DisplayIcon`）
5. 快捷方式目标（`launcher` 所在目录，或 `app.exe` 上溯两级）
6. 常见路径：`%ProgramFiles%`、`%LOCALAPPDATA%`、`C:`~`G:` 根下的 `WorkBuddy`

版本目录优先取 `%USERPROFILE%\.workbuddy\last-launch.json` 里的 `version`，没有才按修改时间排序。

---

## 9. 卸载 / 回滚

```bash
python tools/wb_guard.py --restore
```

1. `icacls /remove:d` 撤销所有目录的 deny ACE
2. 从 `app-config.json` 里删除 `startupForceAutoUpdate`（回到跟随产品默认）
3. 若 exe / asar 曾被改过，用 `.orig-backup` 覆盖；快捷方式不在官方位置则从备份恢复

结束后剩下的只有 `app-config.json.orig-backup` 这一份备份文件，可以自行删除。
