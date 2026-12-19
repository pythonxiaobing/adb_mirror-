# -*- coding: utf-8 -*-
"""
ADB 投屏 + 触摸/按键映射（老安卓专用，Android 2.3 ~ 4.x 通吃）

画面： dd 读 /dev/graphics/fb0 单页 -> 还原 pty 转义 -> PIL -> tkinter
      （4.0+ 有 screencap 时自动改用 exec-out screencap -p）
触摸： 优先级 uinput 虚拟设备 > evdev sendevent > input tap
      本机（SSK-K8+ / MT6575 / 2.3.6）TP 数字板损坏，驱动能力表残缺
      （无 ABS_MT_TRACKING_ID），event3 的事件会被框架整帧丢弃，
      所以必须用 uinput 新建一个"纯单点"设备，见 uinput/build.py
按键： sendevent 注入按键节点（本机 input keyevent 被静默拒绝）

用法：
    python mirror.py                 自动探测并开窗
    python mirror.py --list          只列出设备
    python mirror.py --diag          打印探测结果并抓一帧
    python mirror.py --selftest      触摸/按键自检（会先确保屏幕点亮）
    python mirror.py --serial xxx    指定设备
    python mirror.py --page 1        使用第二个缓冲页
    python mirror.py --pixfmt RGBA   换像素解码方式（auto/RGBA/BGRA/RGB565/RGBX）
    python mirror.py --fps 10        限制目标帧率（0 = 不限，能多快多快）
    python mirror.py --no-uinput     强制用 evdev/sendevent 注入触摸
"""

import argparse
import json
import os
import re
import subprocess
import sys
import threading
import time

IS_WIN = os.name == "nt"
CREATE_NO_WINDOW = 0x08000000 if IS_WIN else 0
HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(HERE, "config.json")

# ------------------------------------------------ 事件码
EV_SYN, EV_KEY, EV_ABS = 0, 1, 3
SYN_REPORT = 0
SYN_MT_REPORT = 2      # 协议 A（无 ABS_MT_TRACKING_ID 的老 TP）要它来"封包"
ABS_X, ABS_Y, ABS_PRESSURE = 0x00, 0x01, 0x18
ABS_MT_TOUCH_MAJOR = 0x30
ABS_MT_TOUCH_MINOR = 0x31
ABS_MT_WIDTH_MAJOR = 0x32
ABS_MT_POSITION_X = 0x35
ABS_MT_POSITION_Y = 0x36
ABS_MT_TRACKING_ID = 0x39
BTN_TOUCH = 0x14A
BTN_TOOL_FINGER = 0x145

NAMES = {
    3: "HOME", 4: "BACK", 24: "VOLUMEUP", 25: "VOLUMEDOWN", 26: "POWER",
    82: "MENU", 84: "SEARCH", 102: "HOME", 103: "UP", 105: "LEFT",
    106: "RIGHT", 107: "END", 108: "DOWN", 114: "VOLUMEDOWN", 115: "VOLUMEUP",
    116: "POWER", 139: "MENU", 158: "BACK", 217: "SEARCH", 224: "WAKEUP",
}
KEYCODES = {
    "home": 102, "back": 158, "menu": 139, "power": 116,
    "volume_up": 115, "volume_down": 114, "search": 217,
    "up": 103, "down": 108, "left": 105, "right": 106,
    "enter": 66, "del": 67, "space": 62, "tab": 61,
}

# 像素解码方式：名称 -> (PIL 模式, 是否需要交换 R/B, 每像素字节数)
PIXFMT_INFO = {
    "BGRA": (4, True),    # 小端 ARGB_8888，内存 B,G,R,A —— 老安卓绝大多数
    "RGBA": (4, False),   # 少数 fb 直接是 R,G,B,A
    "RGB565": (2, None),  # 16bpp，555/565 打包
    "RGBX": (4, False),   # R,G,B,X
}


def _int(s, default=0):
    try:
        return int(str(s).strip())
    except Exception:
        return default


# ------------------------------------------------ adb 封装
class Adb(object):
    def __init__(self, exe=None, serial=None):
        self.exe = exe or self.find_adb()
        self.serial = serial

    @staticmethod
    def find_adb():
        cands = [os.environ.get("ADB", ""),
                 os.path.join(HERE, "platform-tools", "adb.exe"),
                 os.path.join(HERE, "adb.exe"),
                 r"C:\AdbSDK\adb.exe",
                 r"C:\platform-tools\adb.exe",
                 r"C:\adb\adb.exe"]
        for c in cands:
            if c and os.path.isfile(c):
                return c
        import shutil
        p = shutil.which("adb")
        if p:
            return p
        raise SystemExit("找不到 adb.exe：把 platform-tools 放到脚本目录，或用 --adb 指定")

    def base(self):
        return [self.exe] + (["-s", self.serial] if self.serial else [])

    def run(self, args, timeout=20, data=None):
        return subprocess.run(self.base() + args, input=data,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              timeout=timeout, creationflags=CREATE_NO_WINDOW)

    def shell_raw(self, cmd, timeout=20):
        return self.run(["shell", cmd], timeout=timeout).stdout

    def shell(self, cmd, timeout=20):
        return norm_text(self.shell_raw(cmd, timeout))

    def devices(self):
        """返回 [serial, ...]"""
        out = norm_text(self.run(["devices"]).stdout)
        return [l.split()[0] for l in out.splitlines()[1:]
                if len(l.split()) >= 2 and l.split()[1] == "device"]

    def devices_full(self):
        """返回 [(serial, state, extra), ...]，state 可能是 device/offline/unauthorized"""
        out = norm_text(self.run(["devices", "-l"]).stdout)
        res = []
        for line in out.splitlines()[1:]:
            p = line.split()
            if len(p) >= 2:
                res.append((p[0], p[1], " ".join(p[2:])))
        return res

    def model_of(self, serial):
        try:
            r = subprocess.run([self.exe, "-s", serial, "shell", "getprop ro.product.model"],
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               timeout=8, creationflags=CREATE_NO_WINDOW)
            return norm_text(r.stdout).strip() or "?"
        except Exception:
            return "?"


def norm_text(raw):
    return (raw.replace(b"\r\r\n", b"\n").replace(b"\r\n", b"\n")
               .replace(b"\r", b"\n").decode("utf-8", "replace"))


def decode_pty(raw, expect=None):
    """老 adbd 的 shell 走 pty，每遇到 \\n 会变成 \\r\\r\\n，这里无损还原"""
    if expect is not None and len(raw) == expect:
        return raw
    for pat in (b"\r\r\n", b"\r\n"):
        d = raw.replace(pat, b"\n")
        if expect is None or len(d) == expect:
            return d
    return raw.replace(b"\r\r\n", b"\n")


# ------------------------------------------------ 配置
DEFAULT_CONFIG = {
    "pixfmt": "auto",      # auto = 按 bpp + 芯片家族自动选（16bpp→RGB565，msm→RGBX，其它→BGRA）
    "pixfmt_map": {},      # 每台机器记住自己校准过的格式：{"Coolpad 5109|320x480": "RGBX"}
    "fps": 0.0,
    "collect": "auto",     # auto / fb / screencap / execout
    "zoom": 0.0,
    "rotate": 0,
    "page": 0,
    "uinput": True,
    "touch_ic": "auto",    # 触摸协议 / 模拟 IC，见 TOUCH_ICS
    "adb": "",
    "anti_sleep": True,
    "serial": "",
}


class Config(object):
    def __init__(self, path=CONFIG_PATH):
        self.path = path
        self.data = dict(DEFAULT_CONFIG)
        self.load()

    def load(self):
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                d = json.load(f)
            if isinstance(d, dict):
                for k in DEFAULT_CONFIG:
                    if k in d:
                        self.data[k] = d[k]
        except Exception:
            pass

    def save(self):
        try:
            with open(self.path, "w", encoding="utf-8") as f:
                json.dump(self.data, f, ensure_ascii=False, indent=2)
        except Exception:
            pass

    def get(self, k, d=None):
        return self.data.get(k, DEFAULT_CONFIG.get(k, d))

    def set(self, k, v):
        self.data[k] = v


# ------------------------------------------------ 探测
def parse_getevent(adb, node):
    """返回 (abs 能力 {code:(min,max)}, 按键集合)

    注意：getevent -p 的键码表会换行，续行只有十六进制数、没有 "KEY (0001):"
    前缀，必须跟着第一行一起收集，否则会漏掉换行之后的键（本机 POWER 0x74
    就正好在续行里，漏了会退回去用被静默拒绝的 input keyevent）。
    """
    caps, keys = {}, set()
    txt = adb.shell("getevent -p %s 2>&1" % node)
    in_key = False
    for line in txt.splitlines():
        m = re.search(r"\b([0-9a-fA-F]{4})\s+value\s+(-?\d+),\s+min\s+(-?\d+),\s+max\s+(-?\d+)", line)
        if m:
            caps[int(m.group(1), 16)] = (int(m.group(3)), int(m.group(4)))
            in_key = False
            continue
        m2 = re.search(r"KEY \(0001\):(.*)", line)
        if m2:
            in_key = True
            body = m2.group(1)
        elif in_key and re.match(r"^\s*(?:[0-9a-fA-F]{4}\s*)+$", line):
            body = line
        else:
            in_key = False
            continue
        for t in body.split():
            try:
                keys.add(int(t, 16))
            except ValueError:
                pass
    return caps, keys


def list_input_devices(adb):
    txt = adb.shell("cat /proc/bus/input/devices")
    out = []
    for b in txt.split("\n\n"):
        if not b.strip():
            continue
        name = re.search(r'Name="(.*?)"', b)
        hd = re.search(r"Handlers=(.*)", b)
        if not hd:
            continue
        handlers = hd.group(1).split()
        evnode = [x for x in handlers if x.startswith("event")]
        if not evnode:
            continue
        out.append({
            "name": name.group(1) if name else "?",
            "node": "/dev/input/" + evnode[0],
            "has_kbd": "kbd" in handlers,
            "has_abs": "ABS=" in b,
        })
    return out


def guess_pixfmt(dev, bpp):
    """按 bpp + 芯片家族猜像素格式。

    32bpp 的红蓝顺序跟芯片有关：高通 msm/msm7k 的 fb 是 RGBX_8888
    （内存 R,G,B,X，SurfaceFlinger 里就该层报 format=2），联发科一堆机器是 BGRA。
    猜错的症状非常典型：天空变橙、皮肤和白衬衫变蓝——就是红蓝互换，
    这时点工具栏「色彩」循环一次即可，选中的结果会记进 config.json 的 pixfmt_map。
    """
    if bpp and bpp <= 16:
        return "RGB565"
    plat = ("%s %s" % (dev.get("board") or "", dev.get("hardware") or "")).lower()
    if "msm" in plat or "qcom" in plat:
        return "RGBX"
    return "BGRA"


def probe_device(adb, log=lambda s: None, touch_node=None, key_node=None):
    d = {}
    d["serial"] = adb.serial or "?"
    d["sdk"] = _int(adb.shell("getprop ro.build.version.sdk"), 0)
    d["release"] = adb.shell("getprop ro.build.version.release").strip()
    d["model"] = adb.shell("getprop ro.product.model").strip()
    d["board"] = adb.shell("getprop ro.board.platform").strip()
    d["hardware"] = adb.shell("getprop ro.hardware").strip()
    log("设备: %s / %s / Android %s (SDK %s)" % (d["model"], d["board"], d["release"], d["sdk"]))

    # --- framebuffer ---
    fb = "/dev/graphics/fb0"
    vs = adb.shell("cat /sys/class/graphics/fb0/virtual_size").strip()
    bpp = _int(adb.shell("cat /sys/class/graphics/fb0/bits_per_pixel").strip(), 0)
    stride = _int(adb.shell("cat /sys/class/graphics/fb0/stride").strip(), 0)
    try:
        vw, vh = [int(x) for x in vs.split(",")]
    except Exception:
        vw, vh = 0, 0
    if not vw or not vh:
        vw, vh = 480, 800
    bpp = bpp or 32
    stride = stride or vw * bpp // 8

    # 面板真实尺寸：/sys/class/graphics/fb0/modes（"U:480x800p-0"）最准，
    # 高通 msm7k 这类 32bpp/16bpp 混用的机器 virtual_size 的第二位是
    # "总行数"而不是"高度"，只靠启发式会把 3 页的 480x800 算成 2 页的 480x1200。
    panel_w = panel_h = 0
    modes = adb.shell("cat /sys/class/graphics/fb0/modes 2>/dev/null").strip()
    m = re.search(r"(\d+)\s*x\s*(\d+)", modes)
    if m:
        panel_w, panel_h = int(m.group(1)), int(m.group(2))
    if not (panel_w and panel_h):
        win = adb.shell("dumpsys window 2>&1")
        m2 = re.search(r"mDisplayFrame=\[0,0\]\[(\d+),(\d+)\]", win)
        if m2:
            panel_w, panel_h = int(m2.group(1)), int(m2.group(2))
    if panel_w and panel_h:
        if panel_w == vh and panel_h != vw and vw == panel_h:
            panel_w, panel_h = panel_h, panel_w     # fb 被旋转过的机器
        pages = max(1, vh // panel_h)
        if pages > 4 or vh % panel_h:
            pages = 2                               # 算不整就退回老办法
    else:
        pages = 2 if (vh >= vw * 1.9 and (vh / 2.0) >= vw * 1.2) else 1
        panel_w, panel_h = vw, vh // pages
    pixfmt_hint = guess_pixfmt(d, bpp)
    d.update(fb=fb, vw=vw, vh=vh, bpp=bpp, stride=stride, pages=pages,
             panel_w=panel_w, panel_h=panel_h, pixfmt_hint=pixfmt_hint)
    log("framebuffer: %dx%d, %dbpp, stride=%d, 缓冲页=%d, 面板=%dx%d%s"
        % (vw, vh, bpp, stride, pages, panel_w, panel_h,
           ("（面板尺寸来自 %s）" % (modes.strip() if m else "dumpsys window")) if panel_w else ""))

    # --- 输入设备 ---
    devs = list_input_devices(adb)
    for x in devs:
        log("  input: %-14s %s" % (x["node"].split("/")[-1], x["name"]))

    touch = None
    if touch_node:
        touch = touch_node
    else:
        # 老机器上"有 ABS、没按键"的节点不一定是触摸屏：加速度计、电子罗盘、
        # 光线/距离传感器全都长这样。挑错了触摸就表现为"点了没反应/坐标乱跳"。
        # 所以这里给每个候选打分，而不是撞到第一个就收。
        SENSOR_HINT = ("accel", "compass", "gyro", "magnet", "orient", "light",
                       "proxim", "als", "gravity", "rotation", "sensor")
        TOUCH_HINT = ("touch", "tpd", "ts", "ctp", "gt9", "ft5", "cap", "syn",
                      "melfas", "msg", "elan", "atmel", "mxt", "cypress",
                      "himax", "novatek", "ilitek", "focal", "sis", "zinitix")
        best, best_score, cand_caps = None, 0, {}
        for cand in devs:
            if not cand["has_abs"]:
                continue
            low = cand["name"].lower()
            c, k = parse_getevent(adb, cand["node"])
            score = 0
            if any(s in low for s in SENSOR_HINT):
                score -= 8
            if any(t in low for t in TOUCH_HINT):
                score += 5
            if ABS_MT_POSITION_X in c:
                score += 6
            if ABS_X in c:
                score += 1
            mx = c.get(ABS_MT_POSITION_X, c.get(ABS_X, (0, 0)))[1]
            my = c.get(ABS_MT_POSITION_Y, c.get(ABS_Y, (0, 0)))[1]
            if mx and abs(mx - panel_w) <= max(8, panel_w * 0.25):
                score += 3
            if my and abs(my - panel_h) <= max(8, panel_h * 0.25):
                score += 3
            if mx > panel_w * 8 or my > panel_h * 8:
                score -= 6          # 加速度计那种 ±19613100 的量程
            if not cand["has_kbd"]:
                score += 1
            log("  触摸候选 %-13s %-16s 得分 %2d  Xmax=%-9s Ymax=%s"
                % (cand["node"].split("/")[-1], cand["name"], score, mx or "-", my or "-"))
            if score > best_score:
                best, best_score, cand_caps = cand["node"], score, c
        if best:
            touch = best
            log("  选中触摸节点: %s（得分 %d）" % (best, best_score))
        else:
            log("  ！没有可信的触摸节点，触摸将不可用")
    caps, tkeys = parse_getevent(adb, touch) if touch else ({}, set())
    d["touch_node"] = touch
    d["abs_caps"] = caps
    d["touch_keys"] = tkeys

    keynodes = []
    if key_node:
        kc, kk = parse_getevent(adb, key_node)
        keynodes.append({"node": key_node, "keys": kk})
    else:
        for cand in devs:
            if cand["node"] == touch or not cand["has_kbd"]:
                continue
            kc, kk = parse_getevent(adb, cand["node"])
            if kk:
                keynodes.append({"node": cand["node"], "keys": kk, "name": cand["name"]})
    d["key_nodes"] = keynodes

    if touch:
        mx = caps.get(ABS_MT_POSITION_X, caps.get(ABS_X, (0, vw)))[1]
        my = caps.get(ABS_MT_POSITION_Y, caps.get(ABS_Y, (0, panel_h)))[1]
        log("触摸节点: %s  Xmax=%d Ymax=%d  MT=%s BTN_TOUCH=%s TRACKING_ID=%s"
            % (touch, mx, my, ABS_MT_POSITION_X in caps, BTN_TOUCH in tkeys,
               ABS_MT_TRACKING_ID in caps))
    else:
        log("触摸节点: 未找到")
    for kn in keynodes:
        log("按键节点: %s  可注入=%s" % (kn["node"],
            ",".join(sorted({NAMES.get(c, str(c)) for c in kn["keys"]}))))

    # --- uinput 可用性（看 others 位有没有写权限，本机是 crw-rw-rw-）---
    d["uinput_perm"] = adb.shell("ls -l /dev/uinput 2>/dev/null").strip()
    ok = False
    if d["uinput_perm"]:
        p = d["uinput_perm"].split()[0]
        ok = len(p) >= 10 and p[0] == "c" and p[8] == "w"
    d["uinput_ok"] = ok
    log("uinput: %s  %s" % ("可用" if ok else "不可用", d["uinput_perm"] or "不存在"))

    # --- 屏幕 / 电源 ---
    d["backlight_node"] = "/sys/class/leds/lcd-backlight/brightness"
    d["backlight"] = adb.shell("cat %s 2>/dev/null" % d["backlight_node"]).strip()
    m = re.search(r"mPowerState=(\d+)", adb.shell("dumpsys power 2>&1"))
    d["power_state"] = m.group(1) if m else "?"
    log("背光: %s | mPowerState: %s" % (d["backlight"] or "?", d["power_state"]))

    d["has_screencap"] = "YES" in adb.shell(
        "if [ -x /system/bin/screencap ]; then echo YES; fi")
    d["input_usage"] = adb.shell("input 2>&1")[:160].strip()
    d["input_tap"] = ("tap" in d["input_usage"]) or ("swipe" in d["input_usage"])
    log("input: %s | screencap: %s"
        % ("tap/swipe 可用" if d["input_tap"] else "只有 text/keyevent",
           "有" if d["has_screencap"] else "无"))
    return d


# ------------------------------------------------ 设备详情（信息弹窗用）
def collect_device_info(adb, dev=None):
    """收集一份"换设备时想核对"的完整清单"""
    def g(k, d=""):
        v = adb.shell("getprop " + k, timeout=6).strip()
        return v or d

    def sh(c, d=""):
        try:
            v = adb.shell(c, timeout=8).strip()
            return v or d
        except Exception:
            return d

    rows = []
    def add(k, v):
        if v is None:
            v = ""
        rows.append((k, str(v)))

    add("序列号", adb.serial)
    add("品牌 / 厂商", "%s / %s" % (g("ro.product.brand", "?"), g("ro.product.manufacturer", "?")))
    add("型号", g("ro.product.model"))
    add("设备代号", g("ro.product.device"))
    add("主板 / 平台", "%s / %s" % (g("ro.product.board"), g("ro.board.platform")))
    add("Android 版本", g("ro.build.version.release"))
    add("SDK / API", g("ro.build.version.sdk"))
    add("版本代号", g("ro.build.version.codename"))
    add("增量版本", g("ro.build.version.incremental"))
    add("构建类型", g("ro.build.type"))
    add("构建标签", g("ro.build.tags"))
    add("构建指纹", g("ro.build.fingerprint"))
    add("构建日期", g("ro.build.date"))
    add("CPU ABI", "%s / %s" % (g("ro.product.cpu.abi"), g("ro.product.cpu.abi2")))
    add("是否 debuggable", g("ro.debuggable"))
    add("安全模式", g("ro.secure"))
    add("SELinux", g("ro.build.selinux", "无此属性(2.x/3.x)"))

    # 处理器
    cpuinfo = sh("cat /proc/cpuinfo")
    hw = ""
    m = re.search(r"Hardware\s*:\s*(.+)", cpuinfo)
    if m:
        hw = m.group(1).strip()
    m = re.search(r"Processor\s*:\s*(.+)", cpuinfo)
    proc = m.group(1).strip() if m else ""
    cores = len(re.findall(r"^processor\s*:", cpuinfo, re.M))
    add("处理器", hw or proc or "?")
    add("核心数", cores or "?")
    add("CPU 架构", "%s / %s" % (g("ro.product.cpu.abi"), g("ro.product.cpu.abi2")))
    add("CPU 位宽", sh("getprop ro.product.cpu.abi").replace("armeabi-v7a", "32 位(ARMv7)") or "?")

    # 内核
    add("内核版本", sh("cat /proc/version"))
    add("内核启动参数", sh("cat /proc/cmdline")[:200])

    # 分辨率
    if dev:
        add("屏幕分辨率", "%dx%d（fb 虚拟 %dx%d, %dbpp, stride=%d, 页数=%d）"
            % (dev["panel_w"], dev["panel_h"], dev["vw"], dev["vh"],
               dev["bpp"], dev["stride"], dev["pages"]))
    add("屏幕密度", "%s dpi" % (sh("getprop ro.sf.lcd_density") or "?"))

    # 内存 / 存储
    mi = sh("cat /proc/meminfo")
    m = re.search(r"MemTotal:\s*(\d+)\s*kB", mi)
    if m:
        add("内存总量", "%.0f MB" % (int(m.group(1)) / 1024.0))
    # 2.3 的 df 不让带参数，只能整份读回本地筛
    for line in sh("df").splitlines():
        p = line.split()
        if len(p) >= 4 and p[0] in ("/system", "/data", "/cache", "/system/secro"):
            add("分区 %s" % p[0], "总 %s / 已用 %s / 剩 %s" % (p[1], p[2], p[3]))

    # 输入
    if dev:
        add("触摸节点", dev.get("touch_node") or "未找到")
        add("触摸能力", "Xmax=%s Ymax=%s MT=%s TRACKING_ID=%s" % (
            dev.get("abs_caps", {}).get(ABS_MT_POSITION_X, dev.get("abs_caps", {}).get(ABS_X, ("?", "?")))[-1],
            dev.get("abs_caps", {}).get(ABS_MT_POSITION_Y, dev.get("abs_caps", {}).get(ABS_Y, ("?", "?")))[-1],
            ABS_MT_POSITION_X in (dev.get("abs_caps") or {}),
            ABS_MT_TRACKING_ID in (dev.get("abs_caps") or {})))
        add("按键节点", ", ".join(k["node"] for k in dev.get("key_nodes", [])) or "无")
        add("uinput", dev.get("uinput_perm") or "不存在")
        add("screencap", "有" if dev.get("has_screencap") else "无")
        add("input 支持", "tap/swipe" if dev.get("input_tap") else "仅 text/keyevent")

    add("uptime", sh("cat /proc/uptime"))
    add("当前时间", sh("date"))
    return rows


# ------------------------------------------------ 采集
class FbCapture(threading.Thread):
    """持续读 framebuffer。主动刷新靠的就是这个循环，不依赖任何操作。"""

    def __init__(self, adb, dev, page=0, interval=0.0, pixfmt="auto", mode="shell"):
        threading.Thread.__init__(self)
        self.daemon = True
        self.adb, self.dev, self.page, self.interval = adb, dev, page, interval
        if pixfmt == "auto":
            pixfmt = dev.get("pixfmt_hint") or ("RGB565" if dev.get("bpp", 32) <= 16 else "BGRA")
        # config.json 里存的可能是上一台设备的格式，字节宽度对不上会整体错位/全黑，
        # 这里按真实 bpp 直接纠正，别让用户去猜。
        want = 2 if pixfmt == "RGB565" else 4
        real_bpp = dev.get("bpp") or want * 8
        if real_bpp // 8 != want:
            fixed = "RGB565" if real_bpp <= 16 else "BGRA"
            print("像素格式 %s 与 %dbpp 不符，自动改用 %s" % (pixfmt, real_bpp, fixed))
            pixfmt = fixed
        self.pixfmt = pixfmt if pixfmt in PIXFMT_INFO else "BGRA"
        self.mode = mode          # shell / execout
        self.stop_flag = False
        self.frame = None
        self.seq = 0
        self.fps = 0.0
        self.cost = 0.0
        self.last_ok = 0.0
        self.err = ""
        self.backoff = 0.0
        # 采集线程和外部（检测器/自检）都会调 _grab()。老 adbd 处理不了并发
        # shell，两条 dd 同时跑会互相串数据，抓出来的帧一模一样——像素比对
        # 就永远是 0，会把好机器误判成"触摸不通"。必须串行化。
        self._lk = threading.Lock()
        # 检测器/自检需要独占抓帧做像素比对。采集线程每 240ms 抓一次、几乎
        # 连续占着锁，外部 acquire 可能被饿死，所以给一个显式暂停开关。
        self.paused = False

    def _grab(self):
        if not self._lk.acquire(timeout=8):
            raise IOError("抓帧超时（采集线程占用中）")
        try:
            return self._grab_raw()
        finally:
            self._lk.release()

    def _grab_raw(self):
        from PIL import Image
        d = self.dev
        w, h, stride = d["panel_w"], d["panel_h"], d["stride"]
        # 换过设备后 page 可能越界（这台 3 页、上一台 2 页），越界就回第 0 页
        pg = self.page if 0 <= self.page < (d.get("pages") or 1) else 0
        cmd = "dd if=%s bs=%d skip=%d count=%d 2>/dev/null" % (
            d["fb"], stride, pg * h, h)
        expect = stride * h

        if self.mode == "execout":
            p = self.adb.run(["exec-out", cmd], timeout=10)
            raw = p.stdout
            if p.returncode != 0 and not raw:
                raise IOError(norm_text(p.stderr)[:80] or "exec-out 失败")
        else:
            raw = self.adb.shell_raw(cmd, timeout=8)
            raw = decode_pty(raw, expect)

        info = PIXFMT_INFO[self.pixfmt]
        bpp, row = info[0], w * info[0]
        need = row * h
        if stride and stride > row and len(raw) >= stride * h:
            # 很多机器的 stride 是按 128 字节对齐的，行尾有填充。直接把前 w*h*bpp
            # 字节当成连续像素用会整体错行，看起来就是"斜着的彩色条纹"。
            raw = b"".join(raw[i * stride:i * stride + row] for i in range(h))
        if len(raw) < need:
            raise IOError("帧尺寸不足 %d/%d" % (len(raw), need))
        if bpp == 2:                          # RGB565
            return Image.frombytes("RGB", (w, h), raw[:need], "raw", "BGR;16")
        img = Image.frombytes("RGBA", (w, h), raw[:need])
        if info[1]:                           # BGRA 需要交换 R/B
            b, g, r, _a = img.split()
            return Image.merge("RGB", (r, g, b))
        return img.convert("RGB")

    def run(self):
        cnt, t0 = 0, time.time()
        while not self.stop_flag:
            if self.paused:
                time.sleep(0.05)
                continue
            st = time.time()
            try:
                self.frame = self._grab()
                self.seq += 1
                self.last_ok = time.time()
                self.err = ""
                self.backoff = 0.0
                cnt += 1
            except Exception as e:
                self.err = str(e)[:80]
                self.backoff = min(1.0, (self.backoff or 0.05) * 1.6)
                time.sleep(self.backoff)
                continue

            self.cost = time.time() - st
            el = time.time() - t0
            if el > 1.5:
                self.fps = cnt / el
                cnt, t0 = 0, time.time()
            if self.interval:
                rest = self.interval - (time.time() - st)
                if rest > 0:
                    time.sleep(rest)


class ScreencapCapture(threading.Thread):
    def __init__(self, adb, interval=0.0):
        threading.Thread.__init__(self)
        self.daemon = True
        self.adb, self.interval = adb, interval
        self.stop_flag = False
        self.frame = None
        self.seq = 0
        self.fps = 0.0
        self.cost = 0.0
        self.last_ok = 0.0
        self.err = ""

    def run(self):
        import io
        from PIL import Image
        cnt, t0 = 0, time.time()
        while not self.stop_flag:
            st = time.time()
            try:
                p = self.adb.run(["exec-out", "screencap -p"], timeout=15)
                img = Image.open(io.BytesIO(p.stdout))
                img.load()
                self.frame = img.convert("RGB")
                self.seq += 1
                self.last_ok = time.time()
                cnt += 1
                self.err = ""
            except Exception as e:
                self.err = "screencap 失败(%s)" % str(e)[:60]
                time.sleep(0.3)
            self.cost = time.time() - st
            el = time.time() - t0
            if el > 1.5:
                self.fps, cnt, t0 = cnt / el, 0, time.time()
            if self.interval:
                rest = self.interval - (time.time() - st)
                if rest > 0:
                    time.sleep(rest)


def make_capture(adb, dev, page=0, interval=0.0, pixfmt="auto",
                 collect="auto", log=print):
    """按配置选采集后端"""
    if pixfmt == "auto":
        pixfmt = dev.get("pixfmt_hint") or ("RGB565" if dev.get("bpp", 32) <= 16 else "BGRA")
        log("像素格式: %s（按 %dbpp 自动判断）" % (pixfmt, dev.get("bpp", 32)))
    if collect == "screencap":
        if dev.get("has_screencap"):
            log("采集通道: screencap -p")
            return ScreencapCapture(adb, interval)
        log("采集通道: 指定 screencap 但设备没有，退回 framebuffer")
        collect = "fb"
    elif collect == "execout":
        log("采集通道: exec-out dd（无 pty 开销，4.x+ 更快）")
        return FbCapture(adb, dev, page=page, interval=interval,
                         pixfmt=pixfmt, mode="execout")
    elif collect == "fb":
        collect = "fb"

    if collect == "auto" and dev.get("has_screencap") and dev.get("sdk", 0) >= 14:
        log("采集通道: screencap -p（自动，SDK>=14）")
        return ScreencapCapture(adb, interval)
    log("采集通道: framebuffer dd（pty）")
    return FbCapture(adb, dev, page=page, interval=interval, pixfmt=pixfmt)


# ------------------------------------------------ 触摸：uinput 虚拟设备
class UinputTouch(object):
    """用 uitouch 在设备上建一个"纯单点"触摸设备，绕开残缺的 MT 驱动。

    协议：一条命令一行，走 adb shell 的 stdin（pty 的 canonical 模式正好按行投递）
        d X Y  按下      m X Y  移动      u  抬起      t X Y  点一下      q  退出
    """

    BIN = "uitouch"
    VER = "2"      # 协议版本：2 = 支持 argv 传面板尺寸 / 设备名；改动协议要递增

    def __init__(self, adb, dev, panel_w, panel_h, log=print,
                 remote="/data/local/tmp/uitouch", ic_name=None):
        self.adb, self.dev, self.log = adb, dev, log
        self.pw, self.ph = panel_w, panel_h
        self.remote = remote
        self.ic_name = ic_name or ""
        self.proc = None
        self.node = ""
        self.err = ""
        self.lock = threading.Lock()
        self._fix_perm()
        self._install()
        self._start()

    def _fix_perm(self):
        """/dev/uinput 常是 rw-rw---- system bluetooth，普通 shell 写不了。
        有些量产机 adbd 直接跑 root（如 HS-E912），可以直接放开权限。"""
        out = self.adb.shell("ls -l /dev/uinput 2>/dev/null")
        if "rw-rw-rw-" in out:
            return
        self.adb.shell("chmod 666 /dev/uinput 2>/dev/null")
        if "rw-rw-rw-" in self.adb.shell("ls -l /dev/uinput 2>/dev/null"):
            self.log("已放开 /dev/uinput 权限（adbd 是 root）")
        else:
            self.log("uinput 权限改不动（%s），仍试着启动" % (out.strip()[:70] or "节点不存在"))

    def _install(self):
        local = os.path.join(HERE, "uinput", self.BIN)
        if not os.path.isfile(local):
            bp = os.path.join(HERE, "uinput", "build.py")
            if os.path.isfile(bp):
                self.log("uinput/%s 不存在，尝试重新汇编..." % self.BIN)
                try:
                    subprocess.run([sys.executable, bp],
                                   cwd=os.path.dirname(bp), timeout=120,
                                   creationflags=CREATE_NO_WINDOW)
                except Exception as e:
                    self.log("汇编失败: %s" % e)
            if not os.path.isfile(local):
                raise RuntimeError("缺少 %s（先运行 uinput/build.py 生成）" % local)
        want = os.path.getsize(local)
        r = self.adb.shell("ls -l %s 2>/dev/null" % self.remote)
        # 只比大小不够：新版二进制可能和旧版同尺寸（都是 9784 字节），
        # 所以额外存一个版本号文件来判定要不要重推。
        ver = self.adb.shell("cat %s.ver 2>/dev/null" % self.remote).strip()
        if str(want) not in r or ver != self.VER:
            p = self.adb.run(["push", local, self.remote], timeout=60)
            if p.returncode != 0:
                raise RuntimeError("push 失败: %s" % norm_text(p.stderr)[:80])
            self.adb.shell("chmod 755 %s" % self.remote)
            self.adb.shell("echo %s > %s.ver" % (self.VER, self.remote))
            self.log("已推送 %s（协议 v%s）" % (self.remote, self.VER))

    def _start(self):
        self._cleanup_zombies()
        before = set(self.adb.shell("ls /dev/input/").split())
        # 面板尺寸必须传进去：uitouch 用它设置 uinput 设备的 absmax，
        # 声明成固定 320x480 时，480x800 的机器会把触摸整体放大 1.5 倍并挤到右边。
        argv = [self.remote, str(self.pw), str(self.ph)]
        if self.ic_name:
            argv.append(self.ic_name)
        self.proc = subprocess.Popen(
            self.adb.base() + ["shell"] + argv,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, bufsize=0, creationflags=CREATE_NO_WINDOW)
        threading.Thread(target=self._drain, daemon=True).start()
        t0 = time.time()
        while time.time() - t0 < 8.0:
            new = [x for x in self.adb.shell("ls /dev/input/").split()
                   if x not in before and x.startswith("event")]
            if new:
                self.node = "/dev/input/" + new[0]
                time.sleep(0.6)
                return
            if self.proc.poll() is not None:
                raise RuntimeError("uitouch 启动即退出（检查 /dev/uinput 权限）")
            time.sleep(0.25)
        self.close()
        raise RuntimeError("uitouch 没能在 8 秒内创建输入设备")

    def _drain(self):
        """必须持续读走 stdout，否则管道填满会把设备端卡死"""
        try:
            while True:
                b = self.proc.stdout.read(4096)
                if not b:
                    break
        except Exception:
            pass

    def _send(self, line):
        if self.proc is None or self.proc.poll() is not None:
            self.err = "uitouch 已退出，重连中"
            try:
                self._start()
            except Exception as e:
                self.err = str(e)[:60]
                return False
        try:
            with self.lock:
                self.proc.stdin.write((line + "\n").encode())
                self.proc.stdin.flush()
            self.err = ""
            return True
        except Exception as e:
            self.err = str(e)[:60]
            return False

    def _cx(self, x, y):
        x = max(0, min(self.pw - 1, int(x)))
        y = max(0, min(self.ph - 1, int(y)))
        return x, y

    def down(self, x, y):
        x, y = self._cx(x, y)
        self._send("d %d %d" % (x, y))

    def move(self, x, y):
        x, y = self._cx(x, y)
        self._send("m %d %d" % (x, y))

    def up(self):
        self._send("u")

    def tap(self, x, y, hold_ms=60):
        x, y = self._cx(x, y)
        self._send("t %d %d" % (x, y))
        time.sleep((hold_ms + 40) / 1000.0)

    def close(self):
        p, self.proc = self.proc, None
        if p is None:
            return
        try:
            if p.poll() is None:
                p.stdin.write(b"q\n")
                p.stdin.flush()
        except Exception:
            pass
        # 设备端收到 q 会先 UI_DEV_DESTROY 再退出；太早 kill 会留下僵尸
        # 虚拟设备，反复启动 mirror.py 就会把 /dev/input/eventN 越占越多。
        try:
            p.wait(timeout=1.5)
        except Exception:
            try:
                p.kill()
            except Exception:
                pass

    def _cleanup_zombies(self):
        """上一轮异常退出（被强杀/断线）留下的 uitouch 进程会一直占着
        一个虚拟触摸设备，这里先收掉，避免 event5/6/7/8 无限堆积。"""
        try:
            out = self.adb.shell("ps 2>/dev/null")
        except Exception:
            return
        pids = []
        for ln in out.splitlines():
            if "uitouch" not in ln:
                continue
            f = ln.split()
            if len(f) > 1 and f[1].isdigit():
                pids.append(f[1])
        if not pids:
            return
        for pid in pids:
            try:
                self.adb.shell("kill -9 %s 2>/dev/null" % pid)
            except Exception:
                pass
        self.log("已清理 %d 个残留 uitouch 进程（%s）" % (len(pids), ",".join(pids)))
        time.sleep(0.5)


# ------------------------------------------------ 触摸：直接写 evdev
class EvdevTouch(object):
    """往触摸节点的 /dev/input/eventN 写 sendevent（协议 A + 单点双发）"""

    def __init__(self, adb, dev, panel_w, panel_h):
        self.adb, self.dev = adb, dev
        self.pw, self.ph = panel_w, panel_h
        self.err = ""
        self.node = dev.get("touch_node")
        self.caps = dev.get("abs_caps") or {}
        self.keys = dev.get("touch_keys") or set()
        mx = self.caps.get(ABS_MT_POSITION_X, self.caps.get(ABS_X, (0, panel_w)))
        my = self.caps.get(ABS_MT_POSITION_Y, self.caps.get(ABS_Y, (0, panel_h)))
        self.xmax = mx[1] or panel_w
        self.ymax = my[1] or panel_h
        # 协议 A：老 TP（Melfas MSG2133、msm7k 这一代）没有 ABS_MT_TRACKING_ID，
        # 每个触点必须用 SYN_MT_REPORT 收尾；漏了它，框架认为包没结束，
        # 坐标会被丢掉或串到上一包，表现就是"点了没反应/点到别处"。
        self.proto_a = (ABS_MT_POSITION_X in self.caps
                        and ABS_MT_TRACKING_ID not in self.caps)

    def raw_xy(self, x, y):
        rx = int(round(x * self.xmax / float(self.pw)))
        ry = int(round(y * self.ymax / float(self.ph)))
        return max(0, min(self.xmax, rx)), max(0, min(self.ymax, ry))

    def _c(self, code, v):
        c = self.caps.get(code)
        return max(c[0], min(c[1], v)) if c else v

    def events_down(self, x, y):
        rx, ry = self.raw_xy(x, y)
        c, k, ev = self.caps, self.keys, []
        if ABS_MT_TRACKING_ID in c:
            ev.append((EV_ABS, ABS_MT_TRACKING_ID, 0))
        if ABS_MT_TOUCH_MAJOR in c:
            ev.append((EV_ABS, ABS_MT_TOUCH_MAJOR, self._c(ABS_MT_TOUCH_MAJOR, 6)))
        if ABS_MT_TOUCH_MINOR in c and c[ABS_MT_TOUCH_MINOR][1] > 0:
            ev.append((EV_ABS, ABS_MT_TOUCH_MINOR, self._c(ABS_MT_TOUCH_MINOR, 4)))
        if ABS_MT_WIDTH_MAJOR in c:
            ev.append((EV_ABS, ABS_MT_WIDTH_MAJOR, self._c(ABS_MT_WIDTH_MAJOR, 6)))
        if ABS_MT_POSITION_X in c:
            ev.append((EV_ABS, ABS_MT_POSITION_X, rx))
        if ABS_MT_POSITION_Y in c:
            ev.append((EV_ABS, ABS_MT_POSITION_Y, ry))
        if BTN_TOUCH in k:
            ev.append((EV_KEY, BTN_TOUCH, 1))
        if BTN_TOOL_FINGER in k:
            ev.append((EV_KEY, BTN_TOOL_FINGER, 1))
        if ABS_X in c:
            ev.append((EV_ABS, ABS_X, rx))
        if ABS_Y in c:
            ev.append((EV_ABS, ABS_Y, ry))
        if ABS_PRESSURE in c:
            ev.append((EV_ABS, ABS_PRESSURE, self._c(ABS_PRESSURE, 60)))
        if self.proto_a:
            ev.append((EV_SYN, SYN_MT_REPORT, 0))
        ev.append((EV_SYN, SYN_REPORT, 0))
        return ev

    def events_move(self, x, y):
        rx, ry = self.raw_xy(x, y)
        c, ev = self.caps, []
        if ABS_MT_POSITION_X in c:
            ev.append((EV_ABS, ABS_MT_POSITION_X, rx))
        if ABS_MT_POSITION_Y in c:
            ev.append((EV_ABS, ABS_MT_POSITION_Y, ry))
        if ABS_X in c:
            ev.append((EV_ABS, ABS_X, rx))
        if ABS_Y in c:
            ev.append((EV_ABS, ABS_Y, ry))
        if self.proto_a:
            ev.append((EV_SYN, SYN_MT_REPORT, 0))
        ev.append((EV_SYN, SYN_REPORT, 0))
        return ev

    def events_up(self):
        c, k, ev = self.caps, self.keys, []
        if ABS_MT_TOUCH_MAJOR in c:
            ev.append((EV_ABS, ABS_MT_TOUCH_MAJOR, 0))
        if ABS_MT_TOUCH_MINOR in c and c[ABS_MT_TOUCH_MINOR][1] > 0:
            ev.append((EV_ABS, ABS_MT_TOUCH_MINOR, 0))
        if ABS_MT_TRACKING_ID in c:
            ev.append((EV_ABS, ABS_MT_TRACKING_ID, -1))
        if BTN_TOUCH in k:
            ev.append((EV_KEY, BTN_TOUCH, 0))
        if BTN_TOOL_FINGER in k:
            ev.append((EV_KEY, BTN_TOOL_FINGER, 0))
        if ABS_PRESSURE in c:
            ev.append((EV_ABS, ABS_PRESSURE, 0))
        if self.proto_a:
            ev.append((EV_SYN, SYN_MT_REPORT, 0))
        ev.append((EV_SYN, SYN_REPORT, 0))
        return ev

    def _run(self, evs):
        node = self.node or "/dev/input/event0"
        tmpl = "sendevent %s %%d %%d %%d" % node
        cmd = "; ".join(tmpl % e for e in evs)
        try:
            r = self.adb.run(["shell", cmd], timeout=8)
            self.err = norm_text(r.stderr)[:100] if r.returncode != 0 else ""
        except Exception as e:
            self.err = str(e)[:100]

    def down(self, x, y):
        self._run(self.events_down(x, y))

    def move(self, x, y):
        self._run(self.events_move(x, y))

    def up(self):
        self._run(self.events_up())

    def tap(self, x, y, hold_ms=60):
        self._run(self.events_down(x, y))
        time.sleep(hold_ms / 1000.0)
        self._run(self.events_up())

    def close(self):
        pass


# ------------------------------------------------ 触摸：4.x 的 input 命令
class InputCmdTouch(object):
    def __init__(self, adb):
        self.adb = adb
        self.err = ""
        self.node = "input tap"
        self._last = None

    def _sh(self, cmd):
        try:
            r = self.adb.run(["shell", cmd], timeout=10)
            self.err = norm_text(r.stderr)[:100]
        except Exception as e:
            self.err = str(e)[:100]

    def down(self, x, y):
        self._last = (x, y)

    def move(self, x, y):
        pass

    def up(self):
        if self._last:
            self._sh("input tap %d %d" % self._last)
            self._last = None

    def tap(self, x, y, hold_ms=60):
        self._sh("input tap %d %d" % (int(x), int(y)))
        time.sleep(0.05)

    def close(self):
        pass


def make_touch(adb, dev, panel_w, panel_h, log=print, use_uinput=True, ic_name=""):
    if use_uinput:
        try:
            t = UinputTouch(adb, dev, panel_w, panel_h, log=log, ic_name=ic_name)
            log("触摸通道: uinput 虚拟设备 %s%s（推荐）"
                % (t.node, ("，名 %s" % ic_name) if ic_name else ""))
            return t
        except Exception as e:
            log("uinput 不可用（%s），退回 evdev" % e)
    if dev.get("touch_node"):
        log("触摸通道: evdev %s（TP 驱动残缺时无效）" % dev["touch_node"])
        return EvdevTouch(adb, dev, panel_w, panel_h)
    if dev.get("input_tap"):
        log("触摸通道: input tap")
        return InputCmdTouch(adb)
    log("触摸通道: 无")
    return None


# ------------------------------------------------ 触摸协议 / 模拟 IC
# 不同机器的输入框架对"谁算触摸屏"的判断不完全一样：有的认设备名（厂商 IDC 定制），
# 有的只认能力位。同一套 uinput 描述在 A 机能点、在 B 机点不动时，先换一个"像真触摸屏"的
# 名字再试，比改代码快得多。key 存进 config.json 的 touch_ic，value 是给 uitouch 的设备名。
TOUCH_ICS = [
    ("auto",     "",                           "自动（按检测结果挑一个）"),
    ("default",  "",                           "通用单点（uitouch-virtual-ts）"),
    ("ft5x06",   "ft5x06_ts",                  "FT5x06 电容屏"),
    ("ft5206",   "ft5206_input",               "FT5206（海信 E912 同款驱动名）"),
    ("gt9xx",    "gt9xx-ts",                    "Goodix GT9xx"),
    ("mxt224",   "mxt224_ts",                  "Atmel MXT224"),
    ("synaptics", "synaptics-rmi-touchscreen", "Synaptics RMI"),
    ("melfas",   "melfas-touchscreen",         "Melfas"),
    ("evdev",    None,                          "不用 uinput，直接写真实 TP 节点"),
]
TOUCH_IC_MAP = dict((k, v) for k, v, _ in TOUCH_ICS)


def touch_ic_name(key):
    """配置里的 touch_ic -> 传给 uitouch 的设备名（None 表示走 evdev）"""
    return TOUCH_IC_MAP.get(key, "")


def probe_touch_report(adb, dev=None):
    """自动检测：把所有 /dev/input 节点过一遍，判断哪些能当触摸用、该走哪条通道。

    返回多行文本（给弹窗显示）。判定依据是 4.x 之前 InputReader 的规则：
      * 有 ABS_MT_POSITION_X/Y  -> 多点协议；再要求 ABS_MT_TRACKING_ID 才能走协议 B
      * 有 ABS_X + ABS_Y + BTN_TOUCH -> 单点可用
    两个都不满足，说明这个节点注入进去框架也不会当触摸，只能自己建 uinput 设备。
    """
    lines = []
    nodes = list_input_devices(adb)
    if not nodes:
        return ["没有读到任何输入设备（/proc/bus/input/devices 为空）"]
    touch_ok = []
    for n in nodes:
        caps, keys = parse_getevent(adb, n["node"])
        # 加速度计也会报 ABS_X/ABS_Y（-4096..4095），必须靠 min>=0 排掉，
        # 否则报告里会把 adxl346 当成"能当触摸用"。
        def _ax(code):
            r = caps.get(code)
            return r if (r and r[0] >= 0 and r[1] > 0) else None
        has_x, has_y = bool(_ax(ABS_X)), bool(_ax(ABS_Y))
        mt_x, mt_y = ABS_MT_POSITION_X in caps, ABS_MT_POSITION_Y in caps
        has_btn = BTN_TOUCH in keys
        has_tid = ABS_MT_TRACKING_ID in caps
        verdict = []
        proto = "—"
        if mt_x and mt_y:
            if has_tid:
                proto = "多点协议B"
                verdict.append("可直写")
                touch_ok.append((n["node"], "B"))
            else:
                proto = "多点协议A"
                verdict.append("可直写（程序会自动补 SYN_MT_REPORT 收尾）")
                touch_ok.append((n["node"], "A"))
        elif has_x and has_y and has_btn:
            proto = "单点"
            verdict.append("可直写")
            touch_ok.append((n["node"], "S"))
        elif has_x and has_y:
            proto = "单点(无BTN_TOUCH)"
            verdict.append("驱动残缺，框架多会整帧丢弃")
        else:
            verdict.append("与触摸无关")
        rng = ""
        if mt_x:
            rng = " MT范围 X%s Y%s" % (caps.get(ABS_MT_POSITION_X), caps.get(ABS_MT_POSITION_Y))
        elif has_x:
            rng = " 范围 X%s Y%s" % (caps.get(ABS_X), caps.get(ABS_Y))
        lines.append("%-16s %-22s %-14s%s\n    %s" % (
            n["node"].replace("/dev/input/", ""), n["name"][:22], proto, rng,
            "；".join(verdict)))
    lines.append("")
    if touch_ok:
        lines.append("默认「auto」会自动挑：真 TP 能直写就用 evdev（落点最准），")
        lines.append("否则退回 uinput 虚拟单点。点不动时再手动试「通用单点 / FT5206 / GT9xx」。")
    else:
        lines.append("建议：所有节点都不能直接当触摸用 → 必须用 uinput 虚拟设备。")
    if dev and dev.get("touch_node"):
        caps, _ = parse_getevent(adb, dev["touch_node"])
        lines.append("")
        lines.append("当前选定 TP 节点：%s  ABS_X=%s ABS_Y=%s"
                     % (dev["touch_node"], caps.get(ABS_X), caps.get(ABS_Y)))
    lines.append("面板尺寸：%sx%s" % (dev.get("panel_w", "?"), dev.get("panel_h", "?")))
    return lines


# ------------------------------------------------ 触摸映射"能不能用"的实测
def _frame_diff(a, b, thresh=24):
    """两帧「显著变化」像素数。缩到 1/4 再比，够快也够敏感。"""
    from PIL import Image, ImageChops
    if a is None or b is None:
        return -1
    try:
        sa = a.resize((max(1, a.width // 4), max(1, a.height // 4)),
                      Image.NEAREST).convert("L")
        sb = b.resize(sa.size, Image.NEAREST).convert("L")
        hist = ImageChops.difference(sa, sb).histogram()
        return sum(hist[thresh:])
    except Exception:
        return -1


def probe_touch_support(adb, dev, touch=None, capture=None, keys=None,
                        echo=True, wake=None, log=print):
    """实测这台机「触摸映射到底通不通」，给「回声测试」出参考结论。

    注意：本函数会真的往手机注入手势（下拉状态栏 + BACK），只在用户
    显式点「触摸 → 回声测试」时才调用，绝不在启动/连机时自动跑。
    另外像素差受界面自身动画、时钟刷新影响，结论仅供参考——
    最终以「点得动、落点准」的手感为准。

    为什么还要做回声：evdev 层能验证的东西（事件格式、设备注册、轴范围）
    全对也不代表 UI 会响应——HS-E912 当年就是事件写得完全正确、InputReader
    也认了设备，界面却一点反应都没有（真因后来查明是协议 A 少了
    SYN_MT_REPORT，已修）。所以最后一步用「下拉状态栏 + 像素比对」做闭环。

    返回 (ok, verdict, items)
        ok      : True=OK  False=NG  None=不确定（没抓到画面/被跳过）
        verdict : 一句话结论
        items   : [(项目名, True/False/None, 说明), ...]
    """
    items = []

    def add(label, res, detail=""):
        items.append((label, res, detail))
        log("  %s %s %s" % ("[OK]" if res is True else ("[NG]" if res is False else "[ -]"),
                           label, detail))
        return res

    w, h = int(dev.get("panel_w") or 0), int(dev.get("panel_h") or 0)

    # ---- 1. /dev/uinput 能否写 ----
    perm = (adb.shell("ls -l /dev/uinput 2>/dev/null") or "").strip()
    if not perm:
        add("uinput 节点", False, "/dev/uinput 不存在，只能走 evdev 直写真实 TP")
    elif "rw-rw-rw-" in perm:
        add("uinput 节点", True, "可写（" + perm.split()[-1] + "）")
    else:
        add("uinput 节点", None, "权限 %s（root adbd 下会自动 chmod 666）" % perm[-14:])

    # ---- 2. 虚拟设备建起来了没 ----
    node = getattr(touch, "node", "") or ""
    if not node:
        add("虚拟触摸设备", False, "没有建起来（当前通道不是 uinput）")
        return (False, "NG — 虚拟触摸设备未建立", items)
    add("虚拟触摸设备", True, "%s（设备名 %s）"
        % (node, getattr(touch, "ic_name", "") or "uitouch-virtual-ts"))

    # ---- 3. 轴范围是否等于面板（absmax 写死过的那次就是栽在这） ----
    try:
        caps, _tk = parse_getevent(adb, node)
    except Exception:
        caps = {}
    ax, ay = caps.get(ABS_X), caps.get(ABS_Y)
    if ax and ay:
        good = bool(w and h and ax[1] == w - 1 and ay[1] == h - 1)
        add("轴范围 absmax", good,
            "ABS_X max=%d ABS_Y max=%d ｜ 面板 %dx%d 应为 %d/%d"
            % (ax[1], ay[1], w, h, w - 1, h - 1))
    else:
        add("轴范围 absmax", False, "虚拟设备没有 ABS_X/ABS_Y")

    # ---- 4. 内核层注册 ----
    evname = node.split("/")[-1]
    try:
        reg = evname in (adb.shell("cat /proc/bus/input/devices 2>/dev/null") or "")
    except Exception:
        reg = False
    add("内核注册", reg, ("Handlers 含 " + evname) if reg else "在 /proc/bus/input/devices 里找不到")

    # ---- 5. 端到端回声（决定性）----
    if not echo or capture is None:
        add("端到端回声", None, "已跳过（只做了静态检查）")
        return (None, "未做回声测试，无法判定", items)

    if wake:
        try:
            wake()
        except Exception:
            pass

    def snap():
        """抓一帧。FbCapture 有 _grab()；screencap 那类只能取最新缓存帧。"""
        if hasattr(capture, "_grab"):
            return capture._grab()
        return getattr(capture, "frame", None)

    was_paused = getattr(capture, "paused", None)
    if was_paused is not None:
        capture.paused = True          # 独占抓帧，别和采集线程抢
    try:
        base = None
        try:
            # 连抓两帧确认画面已经静止：界面自己在动（时钟、动画、音量条消失中）
            # 会造出"没触摸也有变化"的假 OK。
            for _i in range(3):
                b1 = snap()
                time.sleep(0.45)
                b2 = snap()
                base = b2
                if _frame_diff(b1, b2) <= 150:
                    break
        except Exception as e:
            add("端到端回声", None, "抓帧失败：%s" % norm_text(str(e))[:50])
            return (None, "抓不到画面，无法判定", items)
        if base is None:
            add("端到端回声", None, "抓帧为空（采集通道给不出单帧）")
            return (None, "抓不到画面，无法判定", items)

        # 从上往下拉：2.x 上几乎任何界面都能拉出通知面板，是像素变化最大的动作
        hit = False
        injected = True
        n = -1
        unsure = False
        try:
            touch.down(w // 2, 1)
            steps = 8
            for i in range(1, steps + 1):
                touch.move(w // 2, 1 + int((h * 0.5 - 1) * i / steps))
                time.sleep(0.04)
            touch.up()
        except Exception as e:
            injected = False
            add("端到端回声", None, "注入失败：%s" % norm_text(str(e))[:50])

        if injected:
            time.sleep(0.7)
            after = None
            try:
                after = snap()
            except Exception:
                pass
            n = _frame_diff(base, after)
            # 真把通知面板拉下来是满屏级的差异（上一轮 SSK 实测 14 万像素）；
            # 只有几百像素那种多半是界面自己在动（时钟/光标），不能算通。
            hit = n > 3000
            unsure = (300 < n <= 3000)
            add("端到端回声",
                (True if hit else (None if unsure else False)) if n >= 0 else None,
                "下拉状态栏后 %d 个像素变化（>3000 判为通，300~3000 存疑）" % n
                if n >= 0 else "抓帧失败")

            # 判不通时补一个对照：改用「已知有效」的原生按键走一遍同样的
            # 抓帧-比对流程。对照组能测出大差异，就说明检测链路没问题、
            # 那个几十像素就是真·没反应，而不是检测器坏了。
            if not hit:
                try:
                    r = adb.shell("am start -n com.android.settings/.Settings 2>&1")
                    if "Error" not in r and "does not exist" not in r:
                        time.sleep(2.4)
                        p1 = snap()
                        sent = False
                        if keys is not None:
                            sent = keys.send(158)                     # BACK：设置 -> 桌面
                        if not sent:
                            for kn in (dev.get("key_nodes") or []):
                                if 158 in kn.get("keys", ()):
                                    nn = kn["node"]
                                    for c, v in ((1, 1), (0, 0)):
                                        adb.shell("sendevent %s %d 158 %d" % (nn, c, v))
                                    sent = True
                                    break
                        time.sleep(1.4)
                        p2 = snap()
                        time.sleep(0.5)
                        cn = max(_frame_diff(p1, p2), _frame_diff(p1, snap()))
                        add("对照组（原生按键）", cn > 3000,
                            "设置页按 BACK 回桌面：%d 像素变化 %s"
                            % (cn, "→ 检测链路正常，上面的数字是真结果"
                               if cn > 3000 else "→ 连按键都测不出变化，检测链路可疑"))
                except Exception as e:
                    add("对照组（原生按键）", None, "跑不了：%s" % norm_text(str(e))[:50])
    finally:
        if was_paused is not None:
            capture.paused = was_paused or False

    if injected:
        # 把通知面板收回去，别把机器留在异常界面
        try:
            if keys is not None:
                keys.send(158)                      # BACK
            else:
                for kn in (dev.get("key_nodes") or []):
                    if 158 in kn.get("keys", ()):
                        nn = kn["node"]
                        adb.shell("sendevent %s 1 158 1" % nn)
                        adb.shell("sendevent %s 0 0 0" % nn)
                        adb.shell("sendevent %s 1 158 0" % nn)
                        adb.shell("sendevent %s 0 0 0" % nn)
                        break
        except Exception:
            pass

    if hit:
        return (True, "OK — 触摸映射可用（回声 %d 像素）" % n, items)
    if unsure:
        return (None, "? — 画面有 %d 像素变化，但不像「拉下通知面板」，点「重新检测」再试一次" % n, items)
    # 不通：按"卡在哪一层"给结论
    if ax is None or ay is None:
        why = "虚拟设备没有坐标轴"
    elif not (w and h and ax[1] == w - 1 and ay[1] == h - 1):
        why = "轴范围与面板不符（推进去的是旧二进制？）"
    elif not reg:
        why = "虚拟设备没进内核输入表"
    else:
        why = "事件发出但界面无响应（该 ROM 的输入框架不接收新建设备）"
    return (False, "NG — " + why, items)


# ------------------------------------------------ 按键注入
class KeySender(object):
    """按事件节点注入按键（本机 input keyevent 被静默拒绝，只能走 evdev）"""

    def __init__(self, adb, dev, prefer_input=False):
        self.adb, self.dev = adb, dev
        self.err = ""
        self.prefer_input = prefer_input
        self.last = ""

    def available(self, code):
        for kn in self.dev.get("key_nodes", []):
            if code in kn["keys"]:
                return kn["node"]
        if code in (self.dev.get("touch_keys") or set()):
            return self.dev.get("touch_node")
        return None

    def send(self, code, hold=0.15):
        node = self.available(code)
        if node is None:
            r = self.adb.run(["shell", "input keyevent %d" % code], timeout=10)
            self.err = norm_text(r.stderr)[:100]
            self.last = "input keyevent %d" % code
            return self.err == ""
        try:
            self.adb.run(["shell", "sendevent %s 1 %d 1; sendevent %s 0 0 0"
                          % (node, code, node)], timeout=10)
            if hold:
                time.sleep(hold)
            r = self.adb.run(["shell", "sendevent %s 1 %d 0; sendevent %s 0 0 0"
                              % (node, code, node)], timeout=10)
            self.err = norm_text(r.stderr)[:100]
            self.last = "sendevent %s 1 %d" % (node, code)
            return self.err == ""
        except Exception as e:
            self.err = str(e)[:80]
            return False

    def by_name(self, name):
        return self.send(KEYCODES[name])


# ------------------------------------------------ 屏幕开关
class Screen(object):
    """老机能耗管理已经错乱：mUserActivityAllowed=false，按键/触摸都不重置
    空闲计时器，30 秒必熄屏且不会自己醒。只能靠轮询背光 + 注入 POWER。"""

    def __init__(self, adb, dev):
        self.adb, self.dev = adb, dev
        self.node = dev.get("backlight_node")
        self.awake = None
        self.stamp = 0.0

    def read(self):
        if self.node:
            v = self.adb.shell("cat %s 2>/dev/null" % self.node).strip()
            if v != "":
                self.awake = (v != "0")
                self.stamp = time.time()
                return self.awake
        p = self.adb.shell("dumpsys power 2>&1")
        m = re.search(r"mPowerState=(\d+)", p)
        if m:
            self.awake = (m.group(1) != "0")
            self.stamp = time.time()
            return self.awake
        return None

    def wake(self, keys, tries=3, wait=5.0):
        """本机 POWER 只在熄屏时生效（亮屏时按下无反应），可以放心补按。
        但背光值是渐亮写进去的，按完必须等够时间再判断，不能连按。"""
        if self.read() is not False:
            return True
        for _ in range(tries):
            keys.send(KEYCODES["power"], hold=0.2)
            t0 = time.time()
            while time.time() - t0 < wait:
                time.sleep(0.4)
                if self.read() is not False:
                    return True
        return False


# ------------------------------------------------ 自检
def selftest(adb, dev, log=print, use_uinput=True):
    from PIL import ImageChops
    keys = KeySender(adb, dev)
    scr = Screen(adb, dev)
    log("屏幕状态: %s" % ("亮" if scr.read() else "灭（先点亮）"))
    scr.wake(keys)

    touch = make_touch(adb, dev, dev["panel_w"], dev["panel_h"], log=log,
                       use_uinput=use_uinput)
    cap = make_capture(adb, dev, log=log)
    cap.start()
    time.sleep(1.5)
    if cap.frame is None:
        log("采集失败: %s" % cap.err)
        return

    for name in ("volume_up", "volume_down"):
        ok = keys.by_name(name)
        log("按键 %-12s -> %s (%s)" % (name, "已发送" if ok else "失败", keys.last))

    if touch is None:
        log("没有可用的触摸通道")
        return

    w, h = dev["panel_w"], dev["panel_h"]

    def probe(name, fn):
        a = cap.frame.copy()
        fn()
        time.sleep(1.0)
        b = cap.frame.copy()
        n = sum(1 for p in ImageChops.difference(a, b).getdata() if p != (0, 0, 0))
        log("触摸自检: %-10s 画面变化=%d 像素 -> %s"
            % (name, n, "有反应" if n else "无"))
        return n

    def pull():
        touch.down(w // 2, 4)
        for i in range(1, 11):
            touch.move(w // 2, 4 + (h // 3) * i // 10)
            time.sleep(0.02)
        touch.up()

    def tapc():
        touch.tap(w // 2, h // 2)

    def swipe():
        touch.down(w // 8, int(h * 0.78))
        for i in range(1, 11):
            touch.move(w // 8 + (w * 3 // 4) * i // 10, int(h * 0.78))
            time.sleep(0.025)
        touch.up()

    n1 = probe("下拉状态栏", pull)
    n2 = probe("点屏幕中心", tapc)
    n3 = probe("横滑底部", swipe)

    if not (n1 or n2 or n3):
        log("三个手势都没反应。可能原因：屏幕没点亮、锁屏挡住、或触摸通道不通")
        if isinstance(touch, EvdevTouch):
            log("当前走的是 evdev —— 本机 TP 驱动能力表残缺，必须用 uinput"
                "（检查 /dev/uinput 权限与 uinput/uitouch 是否已推送）")
    cap.stop_flag = True
    touch.close()


# ------------------------------------------------ 设备选择
def place_near(parent, win, w, h):
    """把弹出窗摆到父窗口中间偏上，并抬到最前。tkinter 默认位置经常
    落到屏幕外或压在别的程序后面，用户会以为"按了没反应"。"""
    try:
        parent.update_idletasks()
        px, py = parent.winfo_rootx(), parent.winfo_rooty()
        pw, ph = parent.winfo_width(), parent.winfo_height()
        if pw <= 1 or ph <= 1:
            pw, ph = w + 40, h + 40
        x = px + max(0, (pw - w) // 2)
        y = py + max(0, (ph - h) // 3)
        x = max(0, min(x, parent.winfo_screenwidth() - w - 8))
        y = max(0, min(y, parent.winfo_screenheight() - h - 40))
        win.geometry("%dx%d+%d+%d" % (w, h, x, y))
        win.lift()
        win.focus_force()
    except Exception:
        pass


def pick_device(adb, log=print, parent=None):
    """列出所有 adb 设备让用户选，返回 serial"""
    import tkinter as tk
    from tkinter import ttk

    devs = adb.devices_full()
    if not devs:
        return None
    if len(devs) == 1:
        return devs[0][0]

    own_root = parent is None
    if own_root:
        win = tk.Tk()
    else:
        win = tk.Toplevel(parent)
        win.transient(parent)
        win.grab_set()
    win.title("选择设备")
    if own_root:
        win.geometry("620x320")
    else:
        place_near(parent, win, 620, 340)
    win.resizable(False, False)

    tk.Label(win, text="检测到 %d 台设备，请选择要投屏的那一台：" % len(devs),
             anchor="w").pack(fill=tk.X, padx=10, pady=8)

    cols = ("serial", "state", "model", "extra")
    tv = ttk.Treeview(win, columns=cols, show="headings", height=8)
    for c, t, w in (("serial", "序列号", 170), ("state", "状态", 70),
                    ("model", "型号", 150), ("extra", "信息", 200)):
        tv.heading(c, text=t)
        tv.column(c, width=w, anchor="w")
    tv.pack(fill=tk.BOTH, expand=True, padx=10)

    for serial, state, extra in devs:
        tv.insert("", "end", values=(serial, state, adb.model_of(serial), extra[:60]))

    result = {"serial": None}
    for iid in tv.get_children():
        if tv.item(iid, "values")[1] == "device":
            tv.selection_set(iid)
            tv.focus(iid)
            break

    def ok(evt=None):
        sel = tv.selection()
        if sel:
            result["serial"] = tv.item(sel[0], "values")[0]
        win.destroy()

    btns = tk.Frame(win)
    btns.pack(fill=tk.X, padx=10, pady=10)
    tk.Button(btns, text="确定", width=12, command=ok).pack(side=tk.RIGHT)
    tk.Button(btns, text="退出", width=12, command=win.destroy).pack(side=tk.RIGHT, padx=8)
    tv.bind("<Double-1>", ok)

    if own_root:
        win.mainloop()
    else:
        win.wait_window()
    return result["serial"]


# ------------------------------------------------ 设置窗口
class TouchDialog(object):
    """触摸通道设置：换协议 / 模拟某个触摸 IC 的名字，以及自动检测本机支持什么。

    为什么需要换名字：2.x-4.x 的 InputReader 除了看能力位，还会按设备名去
    /system/usr/idc/<name>.idc 找厂商配置；有些定制 ROM 只把它认识的几个名字
    当触摸屏，其余一律按触摸板处理（表现为"点下去毫无反应"）。
    """

    def __init__(self, parent, gui):
        import tkinter as tk
        from tkinter import ttk
        self.tk, self.gui = tk, gui
        self.top = tk.Toplevel(parent)
        self.top.title("触摸通道 / 协议")
        self.top.transient(parent)
        body = tk.Frame(self.top)
        body.pack(fill=tk.BOTH, expand=True, padx=10, pady=8)

        row = tk.Frame(body)
        row.pack(fill=tk.X)
        tk.Label(row, text="协议 / 模拟 IC：").pack(side=tk.LEFT)
        cur = gui.cfg.get("touch_ic", "auto") or "auto"
        self.by_label = dict((lab, k) for k, _, lab in TOUCH_ICS)
        self.by_key = dict((k, lab) for k, _, lab in TOUCH_ICS)
        self.var = tk.StringVar(value=self.by_key.get(cur, TOUCH_ICS[0][2]))
        self.cb = ttk.Combobox(row, textvariable=self.var, state="readonly",
                               width=34, values=[lab for _, _, lab in TOUCH_ICS])
        self.cb.pack(side=tk.LEFT, padx=6)
        tk.Button(row, text="应用并重连", command=self.apply).pack(side=tk.LEFT, padx=4)
        tk.Button(row, text="扫描节点", command=self.scan).pack(side=tk.LEFT, padx=4)
        tk.Button(row, text="回声测试…", command=self.echo_test).pack(side=tk.LEFT, padx=4)

        # 结论大字：用户最关心的就这一行
        self.lbl_verdict = tk.Label(body, text="触摸映射：未测试（扫描只读，不会碰手机）",
                                    anchor="w",
                                    font=("Microsoft YaHei", 13, "bold"), fg="#888")
        self.lbl_verdict.pack(fill=tk.X, pady=(8, 0))

        self.lbl = tk.Label(body, text="当前通道：" + gui.touch_desc(),
                            fg="#444", anchor="w")
        self.lbl.pack(fill=tk.X, pady=(2, 4))

        wrap = tk.Frame(body)
        wrap.pack(fill=tk.BOTH, expand=True)
        self.txt = tk.Text(wrap, height=15, font=("Consolas", 9), wrap="word")
        sb = tk.Scrollbar(wrap, command=self.txt.yview)
        self.txt.configure(yscrollcommand=sb.set)
        self.txt.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        sb.pack(side=tk.RIGHT, fill=tk.Y)
        self.txt.insert("1.0", "点「扫描节点」只读地列出本机所有输入节点，看哪些能当触摸用（不动手机）。\n"
                               "点不动/落点错时，依次试「通用单点」→「FT5206」→「Goodix GT9xx」。\n"
                               "「回声测试」会真的往手机注入一次下拉手势，能验证注入链路通不通，"
                               "但画面自己在动时（时钟、动画）像素差会误判，所以只在你想查问题时点。")
        self.txt.configure(state="disabled")
        tk.Button(body, text="关闭", command=self.top.destroy).pack(anchor="e", pady=(6, 0))
        place_near(parent, self.top, 680, 440)
        self.top.grab_set()
        # place_near 之后父窗仍可能抢到最前，再抬一次做成"置顶闪现"
        try:
            self.top.lift()
            self.top.attributes("-topmost", True)
            self.top.after(400, lambda: self.top.attributes("-topmost", False))
        except Exception:
            pass
        self.top.after(250, self.scan)   # 打开即做一次只读扫描（不注入）

    def _log(self, lines):
        self.txt.configure(state="normal")
        self.txt.delete("1.0", "end")
        self.txt.insert("1.0", "\n".join(lines))
        self.txt.configure(state="disabled")

    def _verdict(self, ok, text):
        if ok is True:
            self.lbl_verdict.config(text="触摸映射：OK", fg="#0a7d00")
        elif ok is False:
            self.lbl_verdict.config(text="触摸映射：NG", fg="#c00000")
        else:
            self.lbl_verdict.config(text="触摸映射：?", fg="#888")
        self.lbl.configure(text="当前通道：" + self.gui.touch_desc())

    def scan(self):
        """只读扫描：列节点、报当前通道。完全不碰手机（不注入、不切页面）。"""
        self._log(["扫描中…（只读，不会往手机注入任何东西）"])
        self.top.update_idletasks()
        try:
            lines = probe_touch_report(self.gui.adb, self.gui.dev)
        except Exception as e:
            lines = ["节点扫描失败: %s" % e]
        self.lbl_verdict.config(text="触摸映射：仅扫描（未做注入测试）", fg="#888")
        self.lbl.configure(text="当前通道：" + self.gui.touch_desc())
        self._log(["===== 输入节点扫描（只读）=====",
                   "触摸节点：%s" % (self.gui.dev.get("touch_node") or "未识别"),
                   ""] + lines)

    def echo_test(self):
        """注入式回声测试：会下拉一次状态栏、再从设置页按 BACK 回来。
        故意做成手动 + 二次确认，因为连机就注入既打断操作、又容易误判。"""
        from tkinter import messagebox
        if not messagebox.askyesno(
                "回声测试",
                "会往手机注入一次手势：从顶部下拉状态栏，"
                "再打开设置页按 BACK 回来，全程约 10 秒。\n\n"
                "期间画面会自己变化，手机会被切到别的界面。继续吗？",
                parent=self.top):
            return
        self.lbl_verdict.config(text="触摸映射：测试中…（正在注入手势）", fg="#888")
        self._log(["回声测试中…（下拉一次状态栏、再用原生按键做对照，约 10 秒）"])
        self.top.update_idletasks()

        def work():
            try:
                res = probe_touch_support(
                    self.gui.adb, self.gui.dev, touch=self.gui.touch,
                    capture=self.gui.cap, keys=self.gui.ks,
                    echo=True, wake=self.gui._probe_wake, log=print)
            except Exception as e:
                res = (None, "检测异常：%r" % e, [])
            self.top.after(0, lambda: self._finish_echo(res))

        threading.Thread(target=work, daemon=True).start()

    def _finish_echo(self, res):
        ok, verdict, items = res
        self._verdict(ok, verdict)
        head = ["===== 回声测试（注入式，仅供参考）=====", verdict, ""]
        for lab, r, det in items:
            head.append("%s %s  %s" % ("[OK]" if r is True else
                                       ("[NG]" if r is False else "[ -]"), lab, det))
        head += ["", "像素差受界面动画/时钟影响，NG 不一定代表触摸坏；",
                 "以「点得动、落点准」的手感为准。"]
        self._log(head)

    def apply(self):
        key = self.by_label.get(self.var.get(), "auto")
        self.gui.apply_touch_ic(key)
        self.lbl.configure(text="当前通道：" + self.gui.touch_desc())
        self.lbl_verdict.config(text="触摸映射：已换协议，未测试", fg="#888")
        self.top.after(400, self.scan)   # 换了协议只做只读扫描，别自动注入


class SettingsDialog(object):
    """换手机/换电脑可能要调的东西，全放这里，改完即生效并写入 config.json"""

    def __init__(self, parent, cfg, on_apply, dev):
        import tkinter as tk
        from tkinter import ttk
        self.tk = tk
        self.cfg = cfg
        self.on_apply = on_apply
        self.dev = dev

        w = tk.Toplevel(parent)
        self.win = w
        w.title("设置")
        place_near(parent, w, 420, 470)
        w.transient(parent)
        w.resizable(False, False)
        w.grab_set()

        body = tk.Frame(w)
        body.pack(fill=tk.BOTH, expand=True, padx=14, pady=10)

        def row(label, widget_factory, hint=""):
            f = tk.Frame(body)
            f.pack(fill=tk.X, pady=4)
            tk.Label(f, text=label, width=14, anchor="w").pack(side=tk.LEFT)
            wd = widget_factory(f)
            wd.pack(side=tk.LEFT, fill=tk.X, expand=True)
            if hint:
                tk.Label(body, text="    " + hint, fg="#777", anchor="w",
                         font=("", 8)).pack(fill=tk.X)
            return wd

        # 采集方式
        self.v_collect = tk.StringVar(value=cfg.get("collect", "auto"))
        row("采集方式", lambda p: ttk.Combobox(
            p, textvariable=self.v_collect, state="readonly",
            values=["auto", "fb", "screencap", "execout"]),
            "auto=SDK>=14 用 screencap，否则 fb；fb=dd 读 framebuffer；"
            "execout=exec-out dd（4.x+ 更快）；screencap=screencap -p")

        # 像素格式
        self.v_pix = tk.StringVar(value=cfg.get("pixfmt", "auto"))
        row("像素格式", lambda p: ttk.Combobox(
            p, textvariable=self.v_pix, state="readonly",
            values=["auto"] + list(PIXFMT_INFO.keys())),
            "auto = 按 bpp + 芯片家族自动（16bpp→RGB565，高通 msm→RGBX，其它→BGRA）；"
            "红蓝反了（天变橙、皮肤变蓝）就按工具栏「色彩」循环，选中的会按机型记住")

        # 目标帧率
        self.v_fps = tk.StringVar(value=str(cfg.get("fps", 0)))
        row("目标帧率", lambda p: ttk.Combobox(
            p, textvariable=self.v_fps, state="readonly",
            values=["0", "5", "8", "10", "15", "20", "30", "60"]),
            "0 = 不限（能多快多快）；填数字 = 限制到该帧率，省带宽")

        # 缩放
        self.v_zoom = tk.StringVar(value=str(cfg.get("zoom", 0)))
        row("缩放", lambda p: ttk.Spinbox(
            p, from_=0, to=6, increment=0.25, textvariable=self.v_zoom, width=8),
            "0 = 自动铺满窗口；其它值为倍数")

        # 旋转
        self.v_rot = tk.StringVar(value=str(cfg.get("rotate", 0)))
        row("画面旋转", lambda p: ttk.Combobox(
            p, textvariable=self.v_rot, state="readonly",
            values=["0", "90", "180", "270"]),
            "竖屏设备投出来是横的时候用")

        # 缓冲页
        n_pages = max(1, int(dev.get("pages") or 1))
        self.v_page = tk.StringVar(value=str(cfg.get("page", 0)))
        row("缓冲页", lambda p: ttk.Combobox(
            p, textvariable=self.v_page, state="readonly",
            values=[str(i) for i in range(n_pages)]),
            "本机共 %d 页。双/三缓冲时只有一页是当前画面，画面全黑或停在旧帧就点「换页」" % n_pages)

        # uinput
        self.v_uinput = tk.BooleanVar(value=bool(cfg.get("uinput", True)))
        rf = tk.Frame(body)
        rf.pack(fill=tk.X, pady=4)
        tk.Label(rf, text="触摸通道", width=14, anchor="w").pack(side=tk.LEFT)
        tk.Checkbutton(rf, text="优先用 uinput 虚拟设备",
                       variable=self.v_uinput).pack(side=tk.LEFT)

        # 设备信息摘要
        tk.Label(body, text="当前设备", anchor="w", fg="#444").pack(fill=tk.X, pady=(10, 2))
        info = "%s (%s)  Android %s / SDK %s  面板 %dx%d" % (
            dev.get("model"), dev.get("serial"), dev.get("release"),
            dev.get("sdk"), dev.get("panel_w"), dev.get("panel_h"))
        tk.Label(body, text=info, anchor="w", font=("Consolas", 8),
                 fg="#222").pack(fill=tk.X)

        btns = tk.Frame(w)
        btns.pack(fill=tk.X, padx=14, pady=10)

        def do_apply():
            cfg.set("collect", self.v_collect.get())
            cfg.set("pixfmt", self.v_pix.get())
            try:
                cfg.set("fps", float(self.v_fps.get()))
            except Exception:
                cfg.set("fps", 0.0)
            try:
                cfg.set("zoom", float(self.v_zoom.get()))
            except Exception:
                cfg.set("zoom", 0.0)
            cfg.set("rotate", int(self.v_rot.get()))
            cfg.set("page", int(self.v_page.get()))
            cfg.set("uinput", bool(self.v_uinput.get()))
            cfg.save()
            w.destroy()
            self.on_apply()

        tk.Button(btns, text="应用并重启采集", width=16, command=do_apply).pack(side=tk.RIGHT)
        tk.Button(btns, text="取消", width=8, command=w.destroy).pack(side=tk.RIGHT, padx=8)


# ------------------------------------------------ 主界面
class Gui(object):
    def __init__(self, adb, dev, cfg, args):
        import tkinter as tk
        from PIL import Image, ImageTk
        self.tk, self.Image, self.ImageTk = tk, Image, ImageTk
        self.adb, self.dev, self.cfg, self.args = adb, dev, cfg, args
        self.pw, self.ph = dev["panel_w"], dev["panel_h"]
        self.zoom = float(cfg.get("zoom") or args.zoom or 0.0)
        self.rotate = int(cfg.get("rotate") or 0)
        self.page = int(cfg.get("page") or args.page or 0)
        self.photo = None
        self.item = None
        self.ox = self.oy = 0
        self.last_seq = -1
        self.pressing = False
        self.dragging = False
        self.drag_origin = None
        self.last_move = 0.0
        self.last_change = time.time()
        self.frames_shown = 0
        self.fps_shown = 0.0
        self._fps_t0 = time.time()
        self._fps_cnt = 0
        self.anti_sleep_on = bool(cfg.get("anti_sleep", True))

        # 采集 / 触摸 / 按键 / 屏幕
        self.cap = None
        self.touch = None
        self.ks = None
        self.scr = None
        self.hint = None          # 画布上的"屏幕已熄灭"提示
        self.hint_bg = None
        self._start_backends()

        r = tk.Tk()
        self.root = r
        r.title("ADB 投屏 · %s (%s) Android %s" % (dev["model"], dev["serial"], dev["release"]))
        if not self.zoom:
            try:
                avail_h = r.winfo_screenheight() - 220
                avail_w = r.winfo_screenwidth() - 80
                z = min(avail_h / float(self.ph), avail_w / float(self.pw))
                self.zoom = max(0.5, int(z * 4) / 4.0)
            except Exception:
                self.zoom = 1.5
        try:
            zw = max(int(self.pw * self.zoom) + 16, 880)   # 保底宽度：容下整行工具栏+触摸结论
            zh = int(self.ph * self.zoom) + 128
            x0 = max(0, (r.winfo_screenwidth() - zw) // 2)
            y0 = max(0, min(r.winfo_screenheight() - zh - 60, 0))
            r.geometry("%dx%d+%d+%d" % (zw, zh, x0, y0))
        except Exception:
            pass

        # ---- 工具栏 ----
        bar = tk.Frame(r)
        bar.pack(side=tk.TOP, fill=tk.X)

        def mk(t, cmd, w=5):
            b = tk.Button(bar, text=t, width=w, command=cmd)
            b.pack(side=tk.LEFT, padx=1, pady=2)
            return b

        mk("唤醒", self.do_wake)
        mk("主页", lambda: self.key("home"))
        mk("返回", lambda: self.key("back"))
        mk("菜单", lambda: self.key("menu"))
        mk("音量+", lambda: self.key("volume_up"), 6)
        mk("音量-", lambda: self.key("volume_down"), 6)
        mk("换页", self.toggle_page)
        mk("色彩", self.cycle_pixfmt, 4)
        mk("缩放-", self.zoom_out, 5)
        mk("缩放+", self.zoom_in, 5)
        mk("设置", self.open_settings, 4)
        mk("触摸", self.open_touch, 4)
        mk("设备信息", self.show_info, 7)
        mk("切设备", self.switch_device, 6)
        mk("自检", self.do_selftest, 4)

        # ---- 第二行：开关 ----
        bar2 = tk.Frame(r)
        bar2.pack(side=tk.TOP, fill=tk.X)
        self.var_sleep = tk.BooleanVar(value=self.anti_sleep_on)
        tk.Checkbutton(bar2, text="防自动熄屏", variable=self.var_sleep,
                       command=self.toggle_anti_sleep).pack(side=tk.LEFT, padx=4)
        self.var_auto = tk.BooleanVar(value=True)
        tk.Checkbutton(bar2, text="自动刷新", variable=self.var_auto,
                       command=self.toggle_auto).pack(side=tk.LEFT, padx=4)
        tk.Label(bar2, text="  刷新率显示:", fg="#555").pack(side=tk.LEFT)
        self.lbl_fps = tk.Label(bar2, text="--", font=("Consolas", 9, "bold"),
                                fg="#0a7d00")
        self.lbl_fps.pack(side=tk.LEFT)

        self.status = tk.Label(r, anchor="w", font=("Consolas", 9), fg="#333")
        self.status.pack(side=tk.BOTTOM, fill=tk.X)
        self.canvas = tk.Canvas(r, bg="#111", highlightthickness=0)
        self.canvas.pack(side=tk.TOP, fill=tk.BOTH, expand=True)

        ent = tk.Frame(r)
        ent.pack(side=tk.BOTTOM, fill=tk.X)
        tk.Label(ent, text="文本:").pack(side=tk.LEFT)
        self.entry = tk.Entry(ent)
        self.entry.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self.entry.bind("<Return>", self.send_text)

        cv = self.canvas
        cv.bind("<Button-1>", self.on_press)
        cv.bind("<B1-Motion>", self.on_drag)
        cv.bind("<ButtonRelease-1>", self.on_release)
        cv.bind("<Button-3>", lambda e: self.key("back"))
        cv.bind("<Button-2>", lambda e: self.key("home"))
        cv.bind("<MouseWheel>", self.on_wheel)
        r.bind("<Key>", self.on_key)
        r.bind("<Escape>", lambda e: self.quit())
        r.bind("<F5>", self.refresh)
        r.bind("<F6>", self.do_wake)
        r.bind("<F1>", lambda e: self.key("menu"))
        r.bind("<F2>", lambda e: self.key("home"))
        r.bind("<F3>", lambda e: self.key("back"))
        r.protocol("WM_DELETE_WINDOW", self.quit)
        cv.focus_set()

        threading.Thread(target=self._boot_wake, daemon=True).start()
        threading.Thread(target=self._sleep_dog, daemon=True).start()
        self.tick()
        # 注意：这里故意不做任何自动触摸自检。连机就往手机里注入手势，
        # 一来会打断正在做的事，二来画面本身在动（时钟/动画）时像素比对
        # 极易误判。要看触摸是否通，自己点「触摸」→「回声测试」。
        r.mainloop()

    # ---- 后端启停 ----
    def _dev_key(self):
        return "%s|%sx%s" % (self.dev.get("model"), self.dev.get("panel_w"),
                             self.dev.get("panel_h"))

    def _eff_pixfmt(self):
        """配置里的 pixfmt 优先级最高；auto 时先查这台机器的校准记录。"""
        p = self.cfg.get("pixfmt", "auto")
        if p == "auto":
            p = (self.cfg.get("pixfmt_map") or {}).get(self._dev_key(), "auto")
        return p

    def cycle_pixfmt(self):
        """红蓝反了/花屏时按这个循环，选中的格式按机型记住。"""
        order = ["auto", "RGBX", "BGRA", "RGBA", "RGB565"]
        cur = self._eff_pixfmt()
        nxt = order[(order.index(cur) + 1) % len(order)] if cur in order else "auto"
        m = dict(self.cfg.get("pixfmt_map") or {})
        if nxt == "auto":
            m.pop(self._dev_key(), None)
        else:
            m[self._dev_key()] = nxt
        self.cfg.set("pixfmt_map", m)
        if self.cfg.get("pixfmt", "auto") != "auto":
            self.cfg.set("pixfmt", nxt)
        self.cfg.save()
        print("像素格式 -> %s（已记在 %s）" % (nxt, self._dev_key()))
        self._restart_capture()

    def _restart_capture(self):
        try:
            self.cap.stop_flag = True
        except Exception:
            pass
        time.sleep(0.2)
        a, d, c = self.adb, self.dev, self.cfg
        interval = (1.0 / float(c.get("fps") or 0)) if float(c.get("fps") or 0) else 0.0
        self.cap = make_capture(a, d, page=self.page, interval=interval,
                                pixfmt=self._eff_pixfmt(),
                                collect=c.get("collect", "auto"))
        self.cap.start()
        self.last_seq = -1

    def _start_backends(self):
        a, d, c = self.adb, self.dev, self.cfg
        interval = (1.0 / float(c.get("fps") or 0)) if float(c.get("fps") or 0) else 0.0
        self.cap = make_capture(a, d, page=self.page, interval=interval,
                                pixfmt=self._eff_pixfmt(),
                                collect=c.get("collect", "auto"))
        self.cap.start()
        self.touch = make_touch(a, d, d["panel_w"], d["panel_h"], log=print,
                                use_uinput=bool(c.get("uinput", True)),
                                ic_name=touch_ic_name(c.get("touch_ic", "auto")))
        self.ks = KeySender(a, d)
        self.scr = Screen(a, d)

    def _stop_backends(self):
        try:
            self.cap.stop_flag = True
        except Exception:
            pass
        try:
            if self.touch:
                self.touch.close()
        except Exception:
            pass

    def restart_backends(self):
        self._stop_backends()
        time.sleep(0.3)
        self._start_backends()
        self.last_seq = -1

    # ---- 渲染（主动刷新核心）----
    def tick(self):
        try:
            if self.var_auto.get() and self.cap.frame is not None \
                    and self.cap.seq != self.last_seq:
                self.last_seq = self.cap.seq
                self.last_change = time.time()
                f = self.cap.frame
                if self.rotate:
                    f = f.rotate(self.rotate, expand=True)
                z = self.zoom
                size = (max(1, int(f.width * z)), max(1, int(f.height * z)))
                resample = self.Image.NEAREST if z >= 1 else self.Image.BILINEAR
                self.photo = self.ImageTk.PhotoImage(f.resize(size, resample))
                cv = self.canvas
                if self.item is None:
                    self.item = cv.create_image(0, 0, anchor="nw", image=self.photo)
                else:
                    cv.itemconfig(self.item, image=self.photo)
                self.ox = max(0, (cv.winfo_width() - size[0]) // 2)
                self.oy = max(0, (cv.winfo_height() - size[1]) // 2)
                cv.coords(self.item, self.ox, self.oy)
                self.frames_shown += 1
                self._fps_cnt += 1
            # FPS 显示自己算，反映真实"屏上刷新"
            now = time.time()
            if now - self._fps_t0 >= 1.0:
                self.fps_shown = self._fps_cnt / (now - self._fps_t0)
                self._fps_cnt, self._fps_t0 = 0, now
                self.lbl_fps.config(text="%.1f fps" % self.fps_shown)
            self.update_status()
            self._update_sleep_hint()
        except Exception as e:
            self.tick_err = repr(e)
        self.root.after(16, self.tick)

    def _update_sleep_hint(self):
        """屏幕灭时画面是缓存的最后一帧，很容易被误认成"卡住不刷新"。
        直接在画面上盖一条提示，比状态栏一行小字直观。"""
        cv = self.canvas
        off = (self.scr is not None and self.scr.awake is False)
        if off:
            w = max(1, cv.winfo_width())
            if self.hint is None:
                self.hint_bg = cv.create_rectangle(0, 0, w, 26, fill="#3a0000", outline="")
                self.hint = cv.create_text(
                    w // 2, 13, fill="#ff7b72",
                    font=("Microsoft YaHei", 9, "bold"),
                    text="屏幕已熄灭 · 画面为最后一帧 · 正在自动唤醒")
            else:
                cv.coords(self.hint_bg, 0, 0, w, 26)
                cv.coords(self.hint, w // 2, 13)
                cv.tag_raise(self.hint)
        elif self.hint is not None:
            for i in (self.hint, self.hint_bg):
                try:
                    cv.delete(i)
                except Exception:
                    pass
            self.hint = self.hint_bg = None

    def update_status(self):
        c = self.cap
        age = time.time() - (c.last_ok or 0)
        s = ("采集 %.1f fps / %.0fms | 屏上 %.1f fps | 帧 %d | 页%d/%d | %.2fx | %dx%d"
             % (c.fps, c.cost * 1000, self.fps_shown, c.seq,
                self.page + 1, self.dev["pages"], self.zoom, self.pw, self.ph))
        if age > 3 and c.last_ok:
            s += " | 采集停 %.0fs" % age
        if self.scr.awake is None:
            s += " | 屏:?"
        else:
            s += " | 屏:" + ("亮" if self.scr.awake else "灭")
        if self.touch is not None:
            t = "uinput %s" % self.touch.node if isinstance(self.touch, UinputTouch) \
                else ("evdev" if isinstance(self.touch, EvdevTouch) else self.touch.node)
            s += " | 触摸:" + (t if not self.touch.err else t + " 错误:" + self.touch.err)
        else:
            s += " | 触摸:无"
        if c.err:
            s += " | 采集:" + c.err
        if getattr(self, "tick_err", None):
            s += " | 界面异常:" + self.tick_err
        self.status.config(text=s)

    # ---- 坐标 ----
    def to_dev(self, ex, ey):
        x = max(0, min(self.pw - 1, (ex - self.ox) / self.zoom))
        y = max(0, min(self.ph - 1, (ey - self.oy) / self.zoom))
        return x, y

    # ---- 鼠标 ----
    def on_press(self, e):
        if not self.touch:
            return
        self.pressing = True
        self.dragging = False
        self.drag_origin = self.to_dev(e.x, e.y)
        self.touch.down(*self.drag_origin)

    def on_drag(self, e):
        if not self.touch or not self.pressing:
            return
        x, y = self.to_dev(e.x, e.y)
        if not self.dragging:
            if abs(x - self.drag_origin[0]) + abs(y - self.drag_origin[1]) < 3:
                return
            self.dragging = True
        now = time.time()
        if now - self.last_move < 0.03:
            return
        self.last_move = now
        self.touch.move(x, y)

    def on_release(self, e):
        if self.pressing and self.touch:
            self.touch.up()
        self.pressing = False
        self.dragging = False

    def on_wheel(self, e):
        if e.delta > 0:
            self.zoom_in()
        else:
            self.zoom_out()

    def zoom_in(self):
        self.zoom = min(6.0, self.zoom + 0.25)
        self.last_seq = -1

    def zoom_out(self):
        self.zoom = max(0.3, self.zoom - 0.25)
        self.last_seq = -1

    def toggle_page(self):
        if isinstance(self.cap, FbCapture):
            n = max(1, int(self.dev.get("pages") or 1))
            self.cap.page = (self.cap.page + 1) % n
            self.page = self.cap.page
            self.last_seq = -1
            self.after_status = "已切到缓冲页 %d/%d" % (self.page + 1, n)

    def toggle_auto(self):
        self.last_seq = -1

    def refresh(self, e=None):
        """强制重绘一次（即使 seq 没变）"""
        self.last_seq = -1

    # ---- 按键 ----
    def key(self, name):
        code = KEYCODES.get(name)
        if code is None:
            return
        threading.Thread(target=self.ks.send, args=(code,), daemon=True).start()

    def on_key(self, e):
        if e.keysym.startswith("F") and e.keysym[1:].isdigit():
            return
        ks = e.keysym.lower()
        if ks in KEYCODES:
            self.key(ks)
        elif e.char and len(e.char) == 1 and e.char.isprintable():
            self.send_text_raw(e.char)

    def send_text(self, e=None):
        t = self.entry.get()
        self.entry.delete(0, "end")
        if t:
            self.send_text_raw(t)

    def send_text_raw(self, t):
        safe = t.replace(" ", "%s").replace("'", "")
        threading.Thread(target=lambda: self.adb.run(
            ["shell", "input text '%s'" % safe], timeout=10), daemon=True).start()

    # ---- 亮屏 / 防熄屏 ----
    def do_wake(self):
        threading.Thread(target=self._boot_wake, daemon=True).start()

    def _boot_wake(self):
        ok = self.scr.wake(self.ks)
        self.last_seq = -1
        return ok

    def toggle_anti_sleep(self):
        self.anti_sleep_on = bool(self.var_sleep.get())
        self.cfg.set("anti_sleep", self.anti_sleep_on)
        self.cfg.save()

    def _sleep_dog(self):
        """这台机器 PowerManager 被 MTK 改成 mUserActivityAllowed=false，
        任何输入都不重置 30 秒计时器，所以只能盯着背光、灭了立刻补 POWER。
        轮询 1 秒：把熄屏造成的画面冻结从 ~3s 压到 ~2s（48ms 读 sysfs 很便宜）。"""
        while True:
            try:
                if self.anti_sleep_on and self.scr.read() is False:
                    self.ks.send(KEYCODES["power"], hold=0.2)
                    self.last_seq = -1
                    time.sleep(1.6)      # 等它亮起来，别连按把自己又关了
                    continue
            except Exception:
                pass
            time.sleep(1.0)

    # ---- 设置 ----
    def open_settings(self):
        def applied():
            self.zoom = float(self.cfg.get("zoom") or 0) or self.zoom
            self.rotate = int(self.cfg.get("rotate") or 0)
            self.page = int(self.cfg.get("page") or 0)
            self.restart_backends()
        SettingsDialog(self.root, self.cfg, applied, self.dev)

    # ---- 触摸通道 ----
    def open_touch(self):
        TouchDialog(self.root, self)

    # ---- 触摸映射支持性检测（只在「触摸」弹窗里手动触发，不在启动时自动跑）----
    def _probe_wake(self):
        """测触摸前把屏幕顶到全亮。DIM（背光很暗）时触摸会被 WindowManager
        拦掉，会把一台好机器误判成 NG。
        只能用 VOLUME_UP 顶：POWER 在亮屏时会熄屏、MENU 会弹出不消失的菜单。"""
        try:
            node = getattr(self.scr, "node", "") or ""
            v = self.adb.shell("cat %s 2>/dev/null" % node).strip() if node else ""
            dim = False
            if v.isdigit():
                dim = int(v) < 100                    # 背光 20 之类就是 DIM
            else:
                p = self.adb.shell("dumpsys power 2>&1")
                m = re.search(r"mPowerState=(\d+)", p)
                dim = bool(m and m.group(1) == "1")
            if self.scr.read() is False:              # 完全灭屏，才敢按 POWER
                self.scr.wake(self.ks, tries=2, wait=4.0)
                time.sleep(0.5)
            if dim or not self.scr.read():
                for _ in range(3):
                    self.ks.by_name("volume_up")
                    time.sleep(0.8)
                    if self.scr.read():
                        break
            # 音量条约 2 秒才消失，等它走完，否则它自己的出现/消失会被当成"触摸生效"
            time.sleep(2.2)
        except Exception:
            pass

    def touch_desc(self):
        t = self.touch
        if t is None:
            return "无（点击不会生效）"
        name = type(t).__name__
        node = getattr(t, "node", "") or getattr(self.dev, "get", lambda *_: "")("touch_node")
        ic = self.cfg.get("touch_ic", "auto") or "auto"
        lab = dict((k, l) for k, _, l in TOUCH_ICS).get(ic, ic)
        return "%s %s ｜ 协议 %s" % (name, node, lab)

    def apply_touch_ic(self, key):
        self.cfg.set("touch_ic", key)
        self.cfg.save()
        try:
            if self.touch:
                self.touch.close()
        except Exception:
            pass
        self.touch = None
        ic = touch_ic_name(key)
        self.touch = make_touch(self.adb, self.dev, self.pw, self.ph,
                                log=print, use_uinput=bool(self.cfg.get("uinput", True)),
                                ic_name=ic)
        print("触摸通道已切换: %s" % self.touch_desc())

    # ---- 设备信息 ----
    def show_info(self):
        def work():
            try:
                rows = collect_device_info(self.adb, self.dev)
            except Exception as e:
                rows = [("采集失败", repr(e))]
            # tkinter 非线程安全：只把数据交回主线程再建窗口
            self.root.after(0, lambda: self._build_info_window(rows))

        threading.Thread(target=work, daemon=True).start()

    def _build_info_window(self, rows):
        tk = self.tk
        w = tk.Toplevel(self.root)
        w.title("设备信息 · %s" % self.dev.get("serial"))
        place_near(self.root, w, 760, 560)
        w.transient(self.root)

        top = tk.Frame(w)
        top.pack(fill=tk.X, padx=10, pady=6)
        tk.Label(top, text="选中可 Ctrl+C 复制，或点「复制全部」",
                 fg="#666", anchor="w").pack(side=tk.LEFT)

        txt = tk.Text(w, font=("Consolas", 9), wrap="none")
        txt.pack(fill=tk.BOTH, expand=True, padx=10, pady=(0, 8))
        for k, v in rows:
            txt.insert("end", "%-14s : %s\n" % (k, v))
        txt.config(state="disabled")

        def copy_all():
            self.root.clipboard_clear()
            self.root.clipboard_append("\n".join("%s: %s" % (k, v) for k, v in rows))
            tk.Label(top, text="  已复制", fg="#0a7d00").pack(side=tk.LEFT)

        tk.Button(top, text="复制全部", command=copy_all).pack(side=tk.RIGHT)

    # ---- 切设备 ----
    def switch_device(self):
        from tkinter import messagebox
        serial = pick_device(self.adb, log=print, parent=self.root)
        if not serial or serial == self.dev.get("serial"):
            return
        self.cfg.set("serial", serial)
        self.cfg.save()
        if messagebox.askyesno("切换设备",
                               "切换到 %s 需要重启投屏窗口，现在重启？" % serial):
            self.quit(restart_with=serial)

    # ---- 自检 ----
    def do_selftest(self):
        from tkinter import messagebox
        if not messagebox.askyesno(
                "自检",
                "会往手机注入一次下拉手势，并按两下音量键"
                "（音量会真的变化）。\n\n继续吗？"):
            return

        def work():
            from PIL import ImageChops
            lines = []
            try:
                if not self.scr.wake(self.ks):
                    lines.append("屏幕点不亮 —— 先用「唤醒」按钮")
                    messagebox.showwarning("自检结果", "\n".join(lines))
                    return
                time.sleep(0.6)
                a = self.cap.frame.copy()
                w, h = self.pw, self.ph
                self.touch.down(w // 2, 6)
                for i in range(1, 11):
                    self.touch.move(w // 2, 6 + (h // 3) * i // 10)
                    time.sleep(0.02)
                self.touch.up()
                time.sleep(1.0)
                b = self.cap.frame.copy()
                n = sum(1 for p in ImageChops.difference(a, b).getdata() if p != (0, 0, 0))
                lines.append("触摸(下拉状态栏) → 画面变化 %d 像素 (%s)"
                             % (n, "有反应" if n else "无反应"))
                for nm in ("volume_up", "volume_down"):
                    ok = self.ks.send(KEYCODES[nm])
                    lines.append("按键 %s → %s" % (nm, "OK" if ok else "失败"))
            except Exception as e:
                lines.append("异常: %s" % e)
            messagebox.showinfo("自检结果", "\n".join(lines))

        threading.Thread(target=work, daemon=True).start()

    def quit(self, restart_with=None):
        try:
            self._stop_backends()
        except Exception:
            pass
        try:
            self.root.destroy()
        except Exception:
            pass
        if restart_with:
            try:
                args = [sys.executable, os.path.abspath(__file__), "--serial", restart_with]
                subprocess.Popen(args, creationflags=CREATE_NO_WINDOW
                                 if IS_WIN else 0)
            except Exception:
                pass


# ------------------------------------------------ 入口
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--adb", default=None)
    ap.add_argument("--serial", default=None)
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--diag", action="store_true")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--page", type=int, default=None)
    ap.add_argument("--zoom", type=float, default=0.0)
    ap.add_argument("--fps", type=float, default=None)
    ap.add_argument("--pixfmt", default=None)
    ap.add_argument("--collect", default=None)
    ap.add_argument("--no-uinput", action="store_true")
    ap.add_argument("--touch-node", default=None)
    ap.add_argument("--key-node", default=None)
    args = ap.parse_args()

    cfg = Config()
    for k in ("page", "fps", "pixfmt", "collect"):
        v = getattr(args, k, None)
        if v is not None:
            cfg.set(k, v)

    adb = Adb(args.adb or (cfg.get("adb") or None), args.serial)

    if args.list:
        for serial, state, extra in adb.devices_full():
            print("%-20s %-12s %s  %s" % (serial, state, adb.model_of(serial), extra))
        return

    devs = adb.devices()
    if not devs:
        raise SystemExit("没有检测到设备：检查 USB 调试、授权弹窗、以及 adb devices")

    if not adb.serial:
        adb.serial = args.serial or cfg.get("serial") or ""
        if adb.serial not in devs:
            adb.serial = ""
        if not adb.serial:
            if len(devs) == 1:
                adb.serial = devs[0]
            else:
                adb.serial = pick_device(adb, log=print)
                if not adb.serial:
                    raise SystemExit("未选择设备")
        cfg.set("serial", adb.serial)
        cfg.save()

    dev = probe_device(adb, log=print, touch_node=args.touch_node, key_node=args.key_node)

    if args.diag:
        cap = make_capture(adb, dev, page=int(cfg.get("page") or 0),
                           pixfmt=cfg.get("pixfmt", "auto"),
                           collect=cfg.get("collect", "auto"))
        cap.start()
        time.sleep(2.0)
        cap.stop_flag = True
        print("\n抓帧: %s  %s" % ("OK" if cap.frame else "失败", cap.err or ""))
        if cap.frame:
            p = os.path.join(HERE, "diag_frame.png")
            cap.frame.save(p)
            print("已保存 %s" % p)
        return

    if args.selftest:
        selftest(adb, dev, log=print, use_uinput=not args.no_uinput)
        return

    Gui(adb, dev, cfg, args)


if __name__ == "__main__":
    main()
