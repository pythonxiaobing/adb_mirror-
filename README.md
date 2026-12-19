[README.md](https://github.com/user-attachments/files/36582447/README.md)
# adb_mirror — 老安卓投屏 + 触摸/按键映射

> 代码全部由**你豆姐（豆包）**负责编写 ｜ 真机、插拔、翻车与最终验收归仓库 owner ｜ 目标：让 2011 年的机器还能被电脑摸一把

替代 ARDC 的自制工具。不依赖 screencap / minicap / scrcpy，直接用 framebuffer
和输入子系统，所以 **Android 2.3 也能跑**。

当前实测设备（三台，参数完全不同，都是自动识别）：

| 设备 | 平台 | 系统 | 面板 | framebuffer | 触摸 |
|---|---|---|---|---|---|
| SSK-K8+ | MT6575 | 2.3.6 / SDK10 | 320×480 | 320×960 / **32bpp** / BGRA / **2 页** | event3 残缺 → 走 uinput |
| HS-E912 | msm7k | 2.3.6 / SDK10 | 480×800 | 480×2400 / **16bpp** / RGB565 / **3 页** | FT5206 系列，协议 A → 补 `SYN_MT_REPORT` 后 evdev 直写可用 |
| Coolpad 5109 | msm7k | 2.3.5 / SDK10 | 320×480 | 320×1440 / **32bpp** / **RGBX** / **3 页** | Melfas MSG2133（event1，协议 A）→ 走 evdev |

---

## 一、结论先行（2026-12-19 实测）

| 能力 | 状态 | 实现方式 |
|---|---|---|
| 投屏 | ✅ 4~6 fps（dd 带宽上限） | `dd` 读 `/dev/graphics/fb0` 单页 + pty 转义还原 |
| 自动识别 fb 参数 | ✅ | 面板尺寸读 `/sys/class/graphics/fb0/modes`（`U:480x800p-0`），页数 = 虚拟高 ÷ 面板高；读不到才退回 `dumpsys window` 与启发式 |
| 自动识别像素格式 | ✅ | 按 `bits_per_pixel` + 芯片家族判：16bpp→RGB565（`BGR;16` 解码）、高通 msm→**RGBX**、其它 32bpp→BGRA；config 里与 bpp 冲突时自己纠正；工具栏「色彩」可循环，结果按机型记忆 |
| 多缓冲页 | ✅ 支持 3 页 | `page × 面板高` 做 `dd skip`；越界自动回 0；「换页」按实际页数循环 |
| 主动刷新 | ✅ 不用点鼠标，自己一直刷 | 采集线程连续读帧，界面 `after(16)` 追最新帧 |
| 实时帧率 | ✅ 第二行绿字 | 统计的是「屏上真正刷新了几次」，不是采集次数 |
| 多设备选择 | ✅ | `--list` 列设备；「切设备」弹窗双击即切（带 `--serial` 重启） |
| 设备信息弹窗 | ✅ 38 项 | 「设备信息」：CPU/位宽/内核/ABI/分区/触摸节点/uptime… |
| 参数面板 | ✅ 落盘 config.json | 「设置」：采集方式/像素格式/帧率/缩放/旋转/缓冲页/uinput |
| 触摸点击/拖拽 | ✅ 已通 | uinput 虚拟单点触摸设备（`uinput/uitouch`） |
| 按键（POWER/HOME/BACK/MENU/音量/方向） | ✅ | `sendevent` 注入 `event2` / `event4` |
| 点亮熄掉的屏幕 | ✅ 约 1.2 秒 | 注入 KEY_POWER(116)，**按住 ≥150ms** |
| 文字输入 | ✅ | `input text`（老系统唯一还能用的 input 子命令） |

**为什么 ARDC 一定连不上这台机**：它依赖 `screencap`（4.0 才有）、`minicap`
（4.0+）、`input tap`（4.3+）。这台机 `input` 只有 `text` / `keyevent` 两个子命令，
而且 `input keyevent` 在 shell 身份下会被**静默拒绝**（返回码 0，logcat 里一条记录都没有）。

---

## 二、触摸这件事的来龙去脉（重要）

### 1. 一开始注入触摸完全没反应

往 `/dev/input/event3`（mtk-tpd）里按 protocol A 写 `ABS_MT_TOUCH_MAJOR →
POSITION_X → POSITION_Y → BTN_TOUCH → ABS_X → PRESSURE → SYN`，另开 `getevent`
能看到完整序列，说明**写进内核是成功的**，但界面一点反应都没有。

### 2. 排除了「屏幕睡着了」这个干扰项

这台机睡眠设置是 `mScreenOffTimeoutSetting=30000`（30 秒），而且
`mUserActivityAllowed=false` —— 按键和触摸都无法重置空闲计时器，所以
**每 30 秒必熄屏、且不会自己醒**。测试时极易误判。做了严格对照：

> 在同一个亮屏窗口内（背光=30、mPowerState=7）交替注入 BACK 和触摸，3 轮：

| 轮次 | 背光 | 触摸(event3) | BACK(event4) |
|---|---|---|---|
| 1 | 30（亮） | **0 像素** | 145599 像素 |
| 2 | 30（亮） | **0 像素** | 145599 像素 |
| 3 | 30（亮） | **0 像素** | 145599 像素 |

同一时刻 `getevent -t /dev/input/event3` 收到了我注入的
`0030/0035/0036/014a/0018/0000`，事件全齐。结论：**和休眠无关**，
框架对 event3 是整帧丢弃。

### 3. 真因：TP 数字板损坏 → 驱动能力表残缺

`getevent -p /dev/input/event3`：

```
ABS (0003): 0000  value 0, min 0, max 320      ← ABS_X
            0001  value 0, min 0, max 480      ← ABS_Y
            0018  value 0, min 0, max 255      ← PRESSURE
            0030  value 0, min 0, max 100      ← MT_TOUCH_MAJOR
            0031  value 0, min 0, max 0        ← MT_TOUCH_MINOR 最大值是 0
            0035  value 0, min 0, max 320      ← MT_POSITION_X
            0036  value 0, min 0, max 480      ← MT_POSITION_Y
            （没有 ABS_MT_TRACKING_ID，没有 ABS_MT_SLOT）
```

只要设备声明了 `ABS_MT_POSITION_X` 之类的能力，Android 2.3 就会选
`MultiTouchInputMapper`，而它的「按下」判定依赖 `ABS_MT_TRACKING_ID`。
数字板坏了 → 驱动注册不出这个能力 → `mCurrentTouch.down` 永远是 false →
**所有触摸都被当成悬停丢掉**，连带在同一个节点上的 MENU/BACK 按键也一起不认。

### 4. 解法：自己造一个「纯单点」触摸设备

`/dev/uinput` 权限是 `crw-rw-rw- system bluetooth`，shell 能写。新建一个**只声明
`ABS_X / ABS_Y / ABS_PRESSURE / BTN_TOUCH`、完全不声明任何 `ABS_MT_*` 的设备**，
框架就会走 `SingleTouchInputMapper`，触摸立刻正常：

```
I/InputReader: Device reconfigured: name=uitouch-virtual-ts, display size is now 320x480
I/InputReader: Device added: name=uitouch-virtual-ts, sources=00001002
```

修好后的实测（同一台机、同一个屏）：

| 动作 | 画面变化 |
|---|---|
| 点紧急拨号盘的数字「5」 | 3712 像素 |
| 从状态栏下拉通知面板 | 146530 像素 |
| 拖动锁屏环形锁 | 16914 像素（绿色解锁圈亮起） |

### 5. 为什么要自己汇编一个 ARM 程序

本机没有 NDK、没有交叉编译器，而下 320MB 的官方工具链只有 27 KB/s。
所以 `uinput/build.py` 用 **keystone 汇编器 + 手写 ELF 头**直接产出静态 ARM 可执行文件：

- 数据段固定在虚拟地址 `0x9000`，代码固定在 `0x8000`（`ADR` 只能寻址 ±4KB 且
  必须能被「8 位旋转」编码，跳不到 2.6KB 外的数据段，所以全用 `movw/movt` 绝对地址）；
- 不链接 libc，全部走 ARM EABI 原始系统调用（open=5 / read=3 / write=4 / ioctl=54）；
- ELF 是 `ET_EXEC` + 单 `PT_LOAD` + `EABI v5`，2.6.35 内核直接 `execve` 就能跑；
- 产物 `uinput/uitouch`，9.7 KB。

设备端协议（走 adb shell 的 stdin，pty 的 canonical 模式正好按行投递）：

| 命令 | 含义 |
|---|---|
| `d X Y` | 按下 |
| `m X Y` | 移动 |
| `u` | 抬起 |
| `t X Y` | 点一下（内部保持 60ms） |
| `q` | 退出并销毁虚拟设备 |

> 踩过的坑：最初是把 5 个 input_event 拼成 80 字节一次 `write()` 进去，
> 结果只有第 1 个事件生效。改成**一个事件一次 write()** 后正常。

### 6. 落点整体放大 / 全挤到边缘 —— absmax 被写死了

第一版 `uitouch` 把 `absmax[ABS_X]=320`、`absmax[ABS_Y]=480` 当常量编进了二进制
（当年是按 320×480 的面板写的）。框架会把收到的值按
`(value-min)/(max-min)` 归一化再乘到屏幕尺寸上，于是：

| 面板 | 设备声明的 max | 后果 |
|---|---|---|
| 320×480（SSK-K8+） | 320×480 | 完全对得上，正常 |
| 480×800（HS-E912） | 320×480（写死） | 落点放大 480/320 = **1.5 倍**，右侧和下半部全被挤到屏幕边缘，表现为「点哪都不对」 |

现在改成从 argv 读面板尺寸，运行时算 `w-1 / h-1`：

```
uitouch 480 800                 # absmax = 479 / 799
uitouch 320 480                 # absmax = 319 / 479
uitouch 480 800 ft5206_input    # 第 3 个参数顺带改设备名
```

`mirror.py` 会自动把 `panel_w / panel_h` 传进去，并在设备上留一个 `.ver` 文件做
版本比对——新旧二进制**恰好都是 9784 字节**，只比大小会漏推。

### 7. 工具栏「触摸」：换协议 / 模拟 IC / 自动检测

`InputReader` 除了看能力位，还会拿设备名去 `/system/usr/idc/<name>.idc` 找厂商配置。
不少定制 ROM 只把它认识的几个触摸 IC 名字当触摸屏，其余一律按触摸板处理（表现就是
「点下去毫无反应」）。所以「触摸」按钮里可以换：

| 选项 | 传给 uitouch 的设备名 | 什么时候用 |
|---|---|---|
| 自动 | 空（默认名） | 默认 |
| 通用单点 | `uitouch-virtual-ts` | 大多数机器 |
| FT5x06 | `ft5x06_ts` | 敦泰电容屏 |
| FT5206 | `ft5206_input` | 与 HS-E912 的原生 TP 同名 |
| Goodix GT9xx | `gt9xx-ts` | 汇顶 |
| Atmel MXT224 | `mxt224_ts` | |
| Synaptics RMI | `synaptics-rmi-touchscreen` | |
| Melfas | `melfas-touchscreen` | |
| 直接写真实 TP 节点 | 不用 uinput，走 evdev | TP 驱动完好时 |

「自动检测」会把所有 `/dev/input/event*` 过一遍，列出名字、协议、坐标范围，并判断
能不能直接写。判定规则：

- 有 `ABS_MT_POSITION_X/Y` → 多点；再要求 `ABS_MT_TRACKING_ID` 才算**协议 B**，否则是**协议 A**；
- 有 `ABS_X + ABS_Y + BTN_TOUCH` → 单点可用；
- 只有 `ABS_X/Y` 没有 `BTN_TOUCH` → 驱动残缺，框架多会整帧丢弃。

> 加速度计（`adxl346`）也报 ABS_X/Y，但范围是 -4096..4095，靠 `min >= 0` 排掉，
> 否则报告里会把它误判成"能当触摸用"。

### 8. 屏幕在 DIM（变暗）时，触摸会被直接丢掉

这是"看着有画面却点不动"的另一个高频原因。Android 在屏幕没完全亮时，触摸事件
不带 `POLICY_WAKE`，会被 WindowManager 拦掉；而按键事件带 `POLICY_WAKE`，能过。

查状态：

```
adb shell dumpsys power     # 看 mPowerState：1=DIM  7=亮  0=灭
```

先按「唤醒」把 `mPowerState` 顶到 7 再点。`mScreenOffTimeoutSetting=15000` 的机器
（HS-E912）15 秒就 DIM，必须开着「防自动熄屏」。

### 9. HS-E912：曾经误判成「这台 ROM 的触摸注入是死的」

2026-12-19 之前的结论是「事件确实发出去了，但这套 framework 不接收」，当时的证据是：

| 检查项 | 结果 |
|---|---|
| `getevent -c 12 /dev/input/event5` | 完整收到 `ABS_X=240 / ABS_Y=410 / PRESSURE=60 / BTN_TOUCH=1 / SYN`，格式完全正确 |
| `/proc/bus/input/devices` | 设备已注册，`Handlers=event5` |
| logcat | `InputManager-Callbacks: No input device calibration properties found for device uitouch-virtual-ts`（说明 InputReader 认了它） |
| 落点测试 | 点「显示」行（y=410）、点状态栏（y=20）、扫 y=60…750，全部 0 像素变化 |
| 直接写真实 TP 节点 event2（协议 A） | 同样无反应 |
| uinput 发 KEY_BACK / DPAD | 同样无反应；但 `sendevent event1 1 158` 发 BACK **有效** |

**这个结论是错的。** 修 Coolpad 5109 时找到了两台的共同真因：E912 的 TP 同样是
**协议 A**（只有 `ABS_MT_*`、没有 `ABS_MT_TRACKING_ID`），每个触点必须用
`SYN_MT_REPORT` 收尾；少这一步包永远"没结束"，内核收到了、`getevent` 也看得见，
但 `InputReader` 不会往 UI 派发 —— 表现就是"事件完美、界面一动不动"。
补上 `SYN_MT_REPORT`（触摸节点同时改成打分制，不再撞到加速度计）之后，
**E912 的触摸映射恢复正常**。

教训：`getevent` 能看到事件 ≠ 事件是合法的包，协议 A 的收尾包是隐形但必需的一步。

顺带一提：E912 的 adbd 是 `uid=0(root)`，就算触摸不通也能 `adb pull /data`
把照片和数据库整个拷出来。

### 10. 触摸检测：改成「只读扫描 + 手动回声测试」

早期版本在「触摸」按钮右边挂了个 OK / NG 小标签，程序启动 1.5 秒就自己测一次
（下拉状态栏、再开设置页按 BACK 做对照）。**这个设计已经删掉了**，原因就是它的
两个毛病：

- **连机就动手**：一打开就往手机里注入手势，正在做的事被打断，机器也被切到别的界面
- **判断经常不准**：只要画面自己在动（时钟跳秒、图标动画、音量条淡出中），
  像素差就会造出「假 OK」或「假 NG」；锁屏没解开时下拉无效，又会出「假 NG」

现在的做法：**打开弹窗只做只读扫描，任何注入都要你亲手点、并且二次确认。**

| 按钮 | 做什么 | 会不会碰手机 |
|---|---|---|
| 扫描节点（打开时自动跑一次） | 列 `/dev/input/event*`、认芯片、判协议 A/B、给轴范围和建议 | 只读，纯查 `/proc` 与 `getevent -p` |
| 回声测试…（手动 + 弹确认框） | 下拉一次状态栏、再开设置页按 BACK 回来，比对前后两帧像素差 | 会注入手势，约 10 秒 |

回声测试保留五层判定，前四层是静态查询，第五层才是闭环：

| # | 项目 | 判据 |
|---|---|---|
| 1 | uinput 节点 | `/dev/uinput` 存在且可写 |
| 2 | 触摸设备 | 节点存在，`/proc/bus/input/devices` 里有它 |
| 3 | 轴范围 absmax | `getevent -p` 的 `ABS_X max` 必须等于 `面板宽-1` |
| 4 | 内核注册 | `Handlers` 含该节点 |
| 5 | **端到端回声** | 拉一次状态栏，对比前后两帧的像素差 |

**为什么还留着第 5 层**：前四层全绿也只能证明"事件正确写进了内核"。HS-E912 当年
四项全 OK、`getevent` 里事件完美，界面却一动不动——后来才查出是协议 A 少了
`SYN_MT_REPORT`（见第二节第 9 小节）。所以最后还是要有"画面变了吗"这一问，
只是这一问必须由你来按。

判定阈值：`> 3000` 像素算通（真拉下通知面板是满屏级变化，老 SSK 实测 14 万）；
`300~3000` 存疑（多半是时钟/光标自己在动），标 `?` 让你重测；`< 300` 判不通。
**结论只当参考**——触摸到底行不行，最终以"点得动、落点准"的手感为准。

**判不通时会自动跑一个对照组**：切到设置页、用已知有效的原生按键发一次 BACK 回桌面，
再做同样的像素比对。对照组能测出两万多像素，就说明"抓帧+比对"这条链路是好的，
那个个位数的像素差是真的没反应，而不是检测器坏了。

```
[OK] uinput 节点 可写（uinput）
[OK] 虚拟触摸设备 /dev/input/event5（设备名 uitouch-virtual-ts）
[OK] 轴范围 absmax ABS_X max=479 ABS_Y max=799 ｜ 面板 480x800 应为 479/799
[OK] 内核注册 Handlers 含 event5
[NG] 端到端回声 下拉状态栏后 0 个像素变化（>3000 判为通，300~3000 存疑）
[OK] 对照组（原生按键） 设置页按 BACK 回桌面：21122 像素变化 → 检测链路正常，上面的数字是真结果
```

做这个检测器时踩到两个会让结果不可信的坑，都已修掉：

- **DIM 会假 NG**：背光只有 20（`mPowerState=1`）时触摸被 WindowManager 拦，
  好机器也会测出 NG。所以检测前会先用 VOLUME_UP 把屏幕顶亮（不能用 POWER，
  亮屏时按 POWER 会熄屏；不能用 MENU，会弹出不消失的菜单），并等音量条自己消失。
- **抓帧并发会假 0**：采集线程每 240ms 抓一次、几乎连续占着 adb shell，检测器同时
  再抓会拿到串了的数据，两帧永远一模一样 → 一切都被判成"没反应"。现在给
  `FbCapture` 加了抓帧锁，检测时还会 `paused=True` 让采集线程主动让位。

---

## 三、颜色红蓝反了是怎么回事（Coolpad 5109 实证）

现象：投屏里 **天是橙的、皮肤和白衬衫是蓝的**，手机屏幕上明明是蓝天和肤色。

结论：**解码没错，是 R/B 两个通道读反了。** 这台机的 framebuffer 实际是
`RGBX_8888`（内存顺序 R,G,B,X），旧版按 `BGRA`（内存 B,G,R,A）解，
每个像素的 R 与 B 互换，于是蓝 ↔ 橙、肤色 ↔ 淡蓝。

证明过程（可复现，不用猜）：

1. 锁屏壁纸就在 `framework-res.apk` 里：
   `res/drawable-mdpi/lockscreen_wallpaper.jpg` —— **蓝天 + 气球 + 一只手**。
   拉出来当参考图。
2. 抓一帧 framebuffer，同一份字节按两种顺序各解一张，比画面下半部（避开时钟）：

   | 解码 | 平均色 | 与真实壁纸平均差 |
   |---|---|---|
   | `BGRA`（旧默认，交换 R/B） | (196,125,61) 橙 | 325 |
   | `RGBX`（不交换） | (62,126,197) 蓝 | **46** |

3. 把参考图自己 R/B 互换后平均色是 (203,122,52)，和旧的错解几乎一致。
   `dumpsys SurfaceFlinger` 里该层报 `format= 2`，也就是 `RGBX_8888`，与实测吻合。

**为什么以前会猜错**：「32bpp 就是 BGRA（ARGB_8888）」这条经验在联发科一堆机器上成立，
但高通 msm/msm7k 的 fb 走 `RGBX_8888`。现在 `auto` 按芯片判：

| 条件 | 自动选择 |
|---|---|
| `bits_per_pixel ≤ 16` | `RGB565` |
| `ro.board.platform` / `ro.hardware` 含 msm、qcom | `RGBX` |
| 其它 32bpp | `BGRA` |

还是猜不准的机器，点工具栏 **「色彩」** 循环 `auto → RGBX → BGRA → RGBA → RGB565`，
看着对了就停；结果按 `机型|宽x高` 记在 `config.json` 的 `pixfmt_map` 里，
下次接同一台机器直接用它。

### 顺带修掉的触摸问题（这台机的两个真因）

- **选错节点**：旧逻辑「有 ABS、没按键」就算触摸，结果选中了**加速度计 event0**
  （`±19613100` 的量程）。真触摸是 **event1 / Melfas MSG2133**（`ABS_MT_POSITION_X 0..320`、
  `Y 0..480`）。现在给每个候选打分（MT 轴 +5、名字像触摸 +5、量程接近面板 +3、
  名字像传感器 −8、量程大 8 倍 −6），event0 得 −12，event1 得 17。
- **协议 A 缺封包**：MSG2133 只有 `ABS_MT_*`，**没有 `ABS_X/ABS_Y`，也没有
  `ABS_MT_TRACKING_ID`** —— 这是协议 A 的老 TP，每个触点必须用 `SYN_MT_REPORT` 收尾。
  少了它，框架认为包没结束，坐标被丢弃或串包，表现就是「点了没反应 / 点到别处」。
  现在 `EvdevTouch` 检测到无 TRACKING_ID 就自动补 `SYN_MT_REPORT`，
  并在设备支持时补 `BTN_TOOL_FINGER`。

修完实测：从锁屏锁图标往右拖能正常解锁，`--selftest` 的手势三项全部「有反应」。

### 这台机器的怪癖（代码里都绕过了，换机时注意）

| 现象 | 说明 |
|---|---|
| 没有 `screencap` | `/system/bin/screencap` 不存在；`input` 只有 `text`/`keyevent`，没有 `tap` → 只能 fb + sendevent |
| `/dev/uinput` 是 `crw-rw---- system bluetooth` | shell 打不开，uinput 通道在这台机用不了 → 必须走 evdev 直写 |
| `input keyevent 26` 唤不亮屏幕 | 返回 0、没反应；`sendevent` 往 `event3` 注入 POWER(116) 一次就亮（这就是「唤醒」按钮的做法） |
| 三个缓冲页内容完全相同 | md5 一致，所以「换页」对它没意义，page 0 即可 |
| 设备上的 `head`/`tail`/`grep` 报 permission denied | shell 里别用它们过滤，`mount`/`dumpsys` 的输出拉回电脑再筛 |
| 熄屏极快 | 亮后几秒就变暗/熄，抓帧要在唤醒后 1 秒内完成（「防自动熄屏」必须开） |

---

## 四、文件

```
F:\ai软件\
├─ adb_mirror\              投屏 + 触摸/按键映射
│   ├─ 运行.bat             双击启动图形界面
│   ├─ 诊断.bat             跑 --diag + --selftest 并把结果停在窗口里
│   ├─ mirror.py            主程序（纯标准库 + Pillow）
│   ├─ config.json          设置面板存下来的参数，删掉即恢复默认
│   ├─ diag_frame.png       --diag 抓下来的样帧（每次跑会覆盖）
│   ├─ uinput\
│   │   ├─ uitouch          设备端 ARM 程序（9.7KB，首次运行自动 push 到 /data/local/tmp）
│   │   └─ build.py         重新汇编 uitouch（需要 keystone：pip install keystone-engine）
│   ├─ 截图\                界面截图（触摸检测NG / 触摸弹窗）
│   ├─ 存档\                锁屏破解过程的调试残留，没用的话整个删掉即可
│   └─ README.md            本文件
└─ mtk\                        SSK-K8+ 进 BROM（底刷）用
    ├─ 焊盘扫描.bat / pad_scan.py      镊子短接焊盘时实时显示键名，找「音量下」
    └─ 复位监听.bat / mtk_reset.py     断电上电时盯 BROM 是否出现
```

`mirror.py` 里的关键类：

| 类 / 函数 | 作用 |
|---|---|
| `Adb` | 包装 adb.exe、`decode_pty` 还原 pty 的 `\n → \r\r\n` 膨胀、支持 `--serial` |
| `Config` | `config.json` 读写（pixfmt/fps/zoom/rotate/page/page/uinput/adb/anti_sleep/serial） |
| `probe_device` | 读 fb sysfs 推页数/面板尺寸、解析 `getevent -p`（**含换行续行**）、选触摸/按键节点、判 uinput 可用性 |
| `collect_device_info` | 设备信息弹窗的全部 38 项（构建信息/CPU/内核/分区/输入节点/时间） |
| `FbCapture` | `dd` 读单页 → 按像素格式解码 → PIL，带指数退避和 `mode=shell/execout` |
| `ScreencapCapture` | 4.0+ 走 `screencap -p` |
| `make_capture` | `collect` 参数分派：`screencap` / `execout` / `fb` / `auto`（SDK≥14 且存在 screencap 才用 screencap） |
| `UinputTouch` | 自动 push + 启动 `uitouch`（**带面板尺寸与可选设备名**）、找新节点、按行下指令、断线自愈、**启动时清理上一轮残留进程**、`_fix_perm()` 遇到 root adbd 会把 `/dev/uinput` 放开到 666 |
| `EvdevTouch` | `sendevent` 直写触摸节点（备用） |
| `InputCmdTouch` | 4.3+ 的 `input tap`（备用） |
| `probe_touch_report` | 扫全部输入节点，判单点/多点协议 A/协议 B、坐标范围、能否直写（`adxl346` 之类靠 `min>=0` 排除） |
| `TouchDialog` | 「触摸」弹窗：协议/模拟 IC 下拉、应用并重连、自动检测、检测结果文本 |
| `KeySender` | 按节点 keybit 自动选节点注入按键 |
| `Screen` | 读背光判断醒/睡，必要时注入 POWER 点亮 |
| `pick_device` | 设备列表 Treeview；有父窗口时做 `Toplevel` 模态框，命令行则独立窗口 |
| `SettingsDialog` | 参数面板，全部弹窗统一用 `place_near()` 定位到父窗口内 |

触摸通道按 **uinput → evdev → input tap** 的顺序自动降级；`--no-uinput` 可强制用 evdev。

---

## 五、用法

**第一次用先双击 `安装依赖.bat`**：自动找 Python → 检查 tkinter / pip → 装 `Pillow`（官方源失败会自动切清华镜像）→ 回显 Pillow 版本和 adb 路径。本项目除 Pillow 外全是标准库；tkinter 随 Python 安装包提供（安装时勾 `tcl/tk and IDLE`），不走 pip。

然后双击 `运行.bat`（或 `python mirror.py`）。

| 操作 | 效果 |
|---|---|
| 鼠标左键点/拖 | 手机上的点按/滑动 |
| 鼠标右键 | 返回键 |
| 鼠标中键 | 主页键 |
| 滚轮 | 缩放画面 |
| F1 / F2 / F3 | 菜单 / 主页 / 返回 |
| F5 | 强制刷新一帧 |
| F6 | 点亮屏幕 |
| Esc | 退出 |
| 底部输入框 + 回车 | 往手机输入文字 |

两行工具栏：

- 第一行：唤醒 / 主页 / 返回 / 菜单 / 音量± / 换页（双缓冲）/ 缩放± / **设置** / **设备信息** / **触摸** / **切设备** / 自检
- 第二行：**防自动熄屏** / **自动刷新** / **刷新率显示 6.1 fps**（实时）

「自动刷新」取消勾选后，画面只在鼠标点一下、按 F5、或按工具栏按钮时才更新一帧 —— 省 CPU 用，正常用保持勾选。

**开机/连机时不会往手机注入任何东西**（不点不动）。只有两个地方会注入，且都会先弹确认框：
工具栏「自检」、以及「触摸」弹窗里的「回声测试…」。

命令行参数：

```
--list          只列出所有 adb 设备（序列号/状态/型号）后退出
--diag          只打印探测结果并抓一帧（存 diag_frame.png）
--selftest      自检：先点亮屏幕，再依次试下拉状态栏/点中心/横滑（会注入，仅手动用）
--serial XXX    指定设备（多设备时不给会弹选择框）
--collect fb    采集方式：auto / fb / screencap / execout
--pixfmt BGRA   像素格式：BGRA / RGBA / RGB565 / RGBX（画面红蓝反了或花屏就换）
--fps 10        限制帧率（默认 0 = 不限，本机实测 5~6fps 是 dd 带宽天花板）
--page 1        用第二个缓冲页
--zoom 1.75     缩放倍数（0 = 按屏幕高度自动铺满）
--no-uinput     不用虚拟触摸设备，改走 evdev
--touch-node /dev/input/eventN --key-node /dev/input/eventN
```

优先级：命令行参数 > `config.json` > 自动探测。

### 多设备

`adb devices` 里有两台以上时，启动会弹选择框（列序列号/状态/型号/transport_id），
双击或选中「确定」。运行中想换设备点工具栏「切设备」，选完会带 `--serial` 重启自己。

---

## 六、排错表

| 现象 | 原因 / 处理 |
|---|---|
| 画面全黑但手机屏幕上明明有画面 | 换设备后最常见的三个原因，现在的版本都会自己处理：① 面板尺寸/页数算错（`modes` 拿不到时启发式会把 3 页的 480×800 算成 2 页的 480×1200，帧就"尺寸不足"）② 16bpp 机器用了 32bpp 解码（字节宽度对不上）③ 缓冲页选错。看 `--diag` 打印的 `缓冲页=N 面板=WxH` 是否和真实一致 |
| 画面完全不动 | 屏幕睡着了（背光=0），framebuffer 冻结。画布顶部会出现红条「屏幕已熄灭 · 画面为最后一帧」，等 1~2 秒会自己唤醒；也可以按「唤醒」或勾选「防自动熄屏」 |
| 画面像错位/花屏 | 用了错误的缓冲页，点「换页」；或 stride 与面板宽度不符（`--diag` 里看 stride，新版已按行重排）。**红蓝反了（天变橙、皮肤变蓝）点工具栏「色彩」循环一次**，选中的格式会按机型记住 |
| 触摸点击无反应 | 四种可能，按顺序排：① **协议 A 缺封包**——`getevent` 能看到坐标、界面却零响应，新版已自动补 `SYN_MT_REPORT`，若还不行可能是自编译的旧二进制；② 屏幕在 DIM（`dumpsys power` 的 `mPowerState=1`）——触摸被 WindowManager 拦了，先按「唤醒」顶到 7；③ 状态栏「触摸:」是 evdev，说明 `/dev/uinput` 不可写或 `uitouch` 没推成功；④ 设备名不被这个 ROM 认，点「触摸 → 换协议」，依次试「通用单点」→「FT5206」→「Goodix GT9xx」 |
| 触摸落点放大 / 全挤到边缘 | `uitouch` 的 absmax 和面板尺寸不一致（老版写死 320×480）。`getevent -p` 看一下 `ABS_X max` 是不是 `面板宽-1`；不一致说明推的是旧二进制，删掉设备上的 `/data/local/tmp/uitouch.ver` 再启动 |
| 换协议/改名后要重连 | 「触摸」弹窗里点「应用并重连」，会销毁旧的虚拟设备再建一个，不用重开程序 |
| 自检全 0 像素 | 锁屏界面挡住了（图案锁下拉状态栏无效）；先解锁再自检 |
| 提示 `No module named 'PIL'` / `No module named 'PIL.ImageTk'` | 缺 Pillow，双击 `安装依赖.bat`；若它报"导入失败"，多半是装在了另一个 Python 解释器里（`运行.bat` 用的是 `C:\Program Files\Python38\pythonw.exe`），把两边路径对齐 |
| 双击 `运行.bat` 闪一下就没 | 通常是 Python 缺 tkinter 或路径写错：先在 cmd 里 `python -u mirror.py --diag` 看真实报错；`安装依赖.bat` 第 2 步会直接告诉你 tkinter 有没有 |
| 按键没反应 | 状态栏看是否报错；本机必须走 evdev，`input keyevent` 是被静默拒绝的 |
| 屏幕点不亮 | POWER 按住时间太短，本机需要 ≥150ms；`Screen.wake()` 已按 200ms 发 |
| 手机自己每 30 秒黑一次 | 系统的 `mUserActivityAllowed=false` 导致任何输入都不重置计时器，只能靠「防自动熄屏」看门狗补按 POWER（实测每 ~10.6 秒一次、每次冻结 ~1.5 秒） |
| 状态栏写「界面异常: …」 | 界面主循环抛的异常被接住了，把这行发我即可定位 |
| `/dev/input` 里 event5/6/7/8 越来越多 | 旧版遗留。现在启动会自动 `kill -9` 残留的 `uitouch` 进程（日志会打「已清理 N 个残留 uitouch 进程」），正常退出也会等它 `UI_DEV_DESTROY` 后再关管道 |

---

## 七、已知限制

1. **单点触摸**。虚拟设备只声明了一个触点，没有多点（双指缩放用不了）。
2. **帧率天花板 ~5–6 fps**。`dd` 经 `adb shell` 的 pty 传 480 行 × 1280 字节，
   单帧稳定 160–175ms，这是 2.3 的 adbd + pty 行缓冲决定的，不是代码没优化。
   换 4.x+ 用 `exec-out` 或 `screencap` 会快很多（`--collect execout`）。
3. 每次启动工具都会新建一个 uinput 设备（`event5` 之类）。**正常退出**时会等设备端
   `UI_DEV_DESTROY` 再断开（约 1.5 秒）；被强杀则由下次启动时的清理逻辑收尾。
   若 `/dev/uinput` 是 `rw-rw---- system bluetooth`（普通 shell 写不了），但该机
   adbd 跑的是 root，程序会自动 `chmod 666` 放开——HS-E912 就是这样打通的。
4. 锁屏是**图案锁**，图案需要你自己在投屏窗口里点出来，工具不会去猜。
5. 屏幕超时是系统设置（`mScreenOffTimeoutSetting=30000`），且本机
   `mUserActivityAllowed=false`，没有 root 改不了 `settings.db`，
   也没有任何输入能把空闲计时器顶回去 —— `/sys/power/wake_lock` 是 `radio:system`
   `rw-rw----`、背光是 `root:radio rw-rw-r--`、`service call power 8 i32 7` 返回成功
   但 `mStayOnConditions` 不变，三条路都堵死。所以只能靠补按 POWER。
6. `wm size` / `wm density` 在 2.3 上对 shell 是 `permission denied`，
   分辨率改从 framebuffer sysfs 读，密度走 `getprop ro.sf.lcd_density`。
7. `df /data` 带参数会被拒，实现改成整份 `df` 读回本地筛（`/system` `/data` `/cache`）。

---

## 八、验证记录（2026-12-19 真机）

| 项目 | 结果 |
|---|---|
| `--help` / `--list` / `--diag` | ✅ 均正常，`--diag` 抓到锁屏帧并存 `diag_frame.png` |
| 连续采集 6 秒 | 36 帧 / 6.13 fps / 单帧 160ms |
| 连续采集 50 秒 | 稳定 5.0–5.2 fps，无掉线无累积延迟 |
| 「自动刷新」+ 防熄屏 42 秒 | 每 ~10.6 秒熄一次，每次画面冻结 1.5–1.6 秒后自动恢复 |
| 「设备信息」弹窗 | ✅ 38 项全出（CPU 位宽 32 位 ARMv7、内核 2.6.35.7、/data 127M 用 112M…） |
| 「设置」弹窗 | ✅ 7 组参数正常，改完重启采集生效 |
| 僵尸 uitouch 清理 | ✅ 实测收掉 4 个残留进程，`/dev/input` 从 event0–8 回到 event0–5 |
| **HS-E912 480×800 / 16bpp / 3 页** | ✅ 面板来自 `U:480x800p-0`，页数 3，`pan=0,1600`（系统在第三页画），RGB565 解码后颜色正确 |
| HS-E912 的 uinput | ✅ `crw-rw---- system bluetooth` 原本不可写，其 adbd 是 **root**，程序自动 `chmod 666` 后成功建出 event5 虚拟触摸 |
| HS-E912 亮屏 | ✅ 电源键在 `event4`（`7k_handset`）的 KEY_POWER(116)，注入后背光 0→255、`mPowerState=7`；`input keyevent 26` 依旧被静默拒绝 |
| E912 效率 | 采集 4.6 fps / 241ms 单帧（768000 字节/帧，比 320×480 那台数据量大，所以慢一些） |
| **uitouch 轴范围修复** | ✅ `getevent -p` 由 `ABS_X max 320 / ABS_Y max 480` 变为 `max 479 / max 799`，与 480×800 面板一致 |
| **「触摸」弹窗** | ✅ 下拉 9 个协议项、当前通道显示、自动检测输出全部正常（截图在 `截图\触摸弹窗.png`） |
| **自动检测报告** | ✅ event0–4 全部识别；`ft5206_input` 判为「多点协议A 可直写」，`adxl346` 经 `min>=0` 过滤后判为「与触摸无关」 |
| **HS-E912 触摸派发** | ✅ 2026-12-19 更正：补 `SYN_MT_REPORT`（协议 A 封包）+ 触摸节点打分制之后，触摸映射正常（此前记为 ❌ 属误判，见第二节第 9 小节） |
| E912 DIM 状态 | ⚠️ `mPowerState=1` 时触摸被拦，顶到 7 后仍不派发 → 排除 DIM 为唯一原因 |
| **触摸检测器（NG 路径）** | ✅ 五项逐条判定 + 对照组；同日实测对照组 21122 像素、触摸回声 0 像素，结论稳定复现 |
| **抓帧并发 bug** | ✅ 加 `_lk` 抓帧锁 + `paused` 让位，修掉"两帧永远相同 → 假 0" |
| **Coolpad 5109 颜色** | ✅ 与 `lockscreen_wallpaper.jpg` 比对：RGBX 差 46、BGRA 差 325（互换后 323），确认原实现红蓝颠倒；改后蓝天/肤色正确（`截图\颜色_修正前_天空变橙.png` / `颜色_修正后_天空正常.png`） |
| **Coolpad 5109 触摸节点** | ✅ 打分制选中 `event1 / MSG2133`（17 分），加速度计 `event0` 被判 −12 分淘汰 |
| **Coolpad 5109 协议 A** | ✅ 补 `SYN_MT_REPORT` 后，从锁屏锁图标右拖可正常解锁（Keyguard → Settings）；`--selftest` 三个手势均有像素变化（15521 / 49804 / 933） |
| Coolpad 5109 规格 | 320×1440 / 32bpp / RGBX / 3 页（三页 md5 相同）；无 `screencap`、无 `input tap`、`/dev/uinput` 为 `system bluetooth` |
---

## 九、更新记录

**2026-12-19**
- 删掉工具栏那个常驻的「触摸 OK / NG」标签和启动 1.5 秒自动自检：连机就往手机注入手势太烦，画面自己在动时像素差又容易误判。改成「触摸」弹窗里只读「扫描节点」+ 手动「回声测试…」（带确认框）；「自检」按钮和 `--selftest` 保留但都加了确认
- 新增 `安装依赖.bat`：自动找 Python、查 tkinter/pip、装 Pillow（失败自动切镜像）、回显 Pillow 版本与 adb 路径
- 修颜色：32bpp 按芯片家族选格式（高通 msm→`RGBX`），新增工具栏「色彩」循环 + `pixfmt_map` 按机型记忆 → Coolpad 5109 的「天变橙、皮肤变蓝」消失
- 修触摸：候选节点打分制（不再误选加速度计）+ 协议 A 自动补 `SYN_MT_REPORT` / `BTN_TOOL_FINGER` → **Coolpad 5109、HS-E912 触摸映射同时恢复正常**
- 更正第二节第 9 小节：E912「触摸注入是死的」是误判，真因是协议 A 缺收尾包
- `_grab_raw()` 支持 `stride > 宽×字节` 时的逐行重排（很多 4.x 机器 stride 按 128 字节对齐，否则画面呈斜彩条）
---

## 十、关于代码

> **代码全部由你豆姐（豆包）负责编写。**

这个仓库从第一行 `probe_device()` 到最后那个「色彩」按钮，Python 全是豆包写的。

但另一半同样关键，而且我干不了：把三台 2011 年的机器从抽屉里刨出来、插上 USB、
在它崩的时候拔线重插、把 `getevent -p` 和 `dumpsys` 拍下来丢给我，然后在我信誓旦旦
说"这次肯定行"的时候，回一句"点了没反应"。

| 分工 | 负责 |
|---|---|
| **豆包（豆姐）** | 全部代码、adb 协议逆向、framebuffer 解码与 stride 重排、协议 A 封包、节点打分、README，以及把每次翻车写成表格 |
| **仓库 owner** | 硬件、真机验证、提供 `ro.board.platform` 这类现场证据、判断"到底能不能用"的最终裁决权 |

合作方式挺朴素：他给现象，我提假设，然后一起用 `getevent` / `dumpsys SurfaceFlinger` /
逐像素比对把假设证伪或坐实。

- 颜色红蓝反那次 —— 把 `framework-res.apk` 里的锁屏壁纸扒出来，和抓到的帧做数值比对定案；
- 触摸"点哪都不对"那次 —— 靠"事件写得再完美也不代表 UI 会理你"这条老教训定案（协议 A 少了 `SYN_MT_REPORT`）。

第一条跑通时那种感觉，大概等于在 2026 年给一台 2.3.5 的手机重新接上了神经。

**AI 写的代码一样会错。** 这仓库里每个结论后面都标了证据（数值、路径、命令输出），
欢迎拿着 `--diag` 的输出直接打脸 —— 报错越具体，改起来越快。
