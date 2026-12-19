# -*- coding: utf-8 -*-
"""build.py — 把 ARM 汇编编成 Android 2.3 能直接跑的静态 ELF（无需 NDK）

原理：
  * keystone 只做机器码，不产出符号表，所以 ADR 的 PC 相对偏移算不出来；
  * 于是把数据段固定在虚拟地址 0x9000，代码固定在 0x8000，
    所有取地址都用 movw/movt 立即数（绝对地址由本脚本算好填入）；
  * ELF 头手写，单 PT_LOAD、RWX，EABI v5，2.6.35 内核可直接 execve。

用法：python build.py [输出文件]
"""
import os
import re
import struct
import sys

from keystone import Ks, KS_ARCH_ARM, KS_MODE_ARM

CODE_BASE = 0x8000
DATA_BASE = 0x9000
FILE_OFF = 0x1000
MAX_CODE = DATA_BASE - CODE_BASE      # 4 KB，超了会盖到数据段

# ---------------------------------------------------------------- 数据段
def _data_layout():
    items = [
        ("s_uinput",   b"/dev/uinput\x00"),
        ("s_name",     b"uitouch-virtual-ts\x00"),
        ("m_openfail", b"ERR: cannot open /dev/uinput\n\x00"),
        ("m_ready",    b"READY\n\x00"),
        ("m_bye",      b"BYE\n\x00"),
        ("m_dot",      b".\n\x00"),
        ("tspec",      struct.pack("<ii", 0, 60000000)),
        ("evone",      b"\x00" * 16),
        ("udata",      b"\x00" * 1116),
        ("ebuf",       b"\x00" * 256),
        ("ibuf",       b"\x00" * 112),
    ]
    blob = b""
    off = {}
    for name, raw in items:
        while len(blob) % 4:
            blob += b"\x00"
        off[name] = len(blob)
        blob += raw
    while len(blob) % 4:
        blob += b"\x00"
    return off, blob


DATA_OFF, DATA_BLOB = _data_layout()

# ---------------------------------------------------------------- 源码
ASM = r"""
_start:
    ldr  r9,  [sp, #8]        ; argv[1] = 面板宽（可空，空则用 320）
    ldr  r10, [sp, #12]       ; argv[2] = 面板高（可空，空则用 480）
    ldr  r11, [sp, #16]       ; argv[3] = 设备名（可空，空则用 s_name）
    LOAD r0, s_uinput
    movw r1, #0x0801
    mov  r7, #5
    svc  #0
    mov  r8, r0
    cmp  r8, #0
    bge  ok_open
    LOAD r0, m_openfail
    bl   puts
    mov  r0, #2
    b    do_exit
ok_open:
    movw r1, #0x5564
    movt r1, #0x4004
    mov  r2, #1
    bl   ioc
    movw r1, #0x5564
    movt r1, #0x4004
    mov  r2, #3
    bl   ioc
    movw r1, #0x5564
    movt r1, #0x4004
    mov  r2, #0
    bl   ioc
    movw r1, #0x5567
    movt r1, #0x4004
    mov  r2, #0
    bl   ioc
    movw r1, #0x5567
    movt r1, #0x4004
    mov  r2, #1
    bl   ioc
    movw r1, #0x5567
    movt r1, #0x4004
    mov  r2, #0x18
    bl   ioc
    movw r1, #0x5565
    movt r1, #0x4004
    movw r2, #0x014a
    bl   ioc
    movw r1, #0x556e        ; UI_SET_PROPBIT
    movt r1, #0x4004
    mov  r2, #1             ; INPUT_PROP_DIRECT：告诉框架这是"直接坐标"的触摸屏，不是触摸板
    bl   ioc

    ; ---- 键盘键：有些机器（如海信 E912）的触摸 mapper 在本 ROM 上是死的，
    ;      但 KEY 事件一定能派发，所以同一设备顺带声明方向键做兜底
    movw r1, #0x5565
    movt r1, #0x4004
    mov  r2, #103           ; KEY_DPAD_UP
    bl   ioc
    movw r1, #0x5565
    movt r1, #0x4004
    mov  r2, #108           ; KEY_DPAD_DOWN
    bl   ioc
    movw r1, #0x5565
    movt r1, #0x4004
    mov  r2, #105           ; KEY_DPAD_LEFT
    bl   ioc
    movw r1, #0x5565
    movt r1, #0x4004
    mov  r2, #106           ; KEY_DPAD_RIGHT
    bl   ioc
    movw r1, #0x5565
    movt r1, #0x4004
    mov  r2, #28            ; KEY_ENTER
    bl   ioc
    movw r1, #0x5565
    movt r1, #0x4004
    mov  r2, #102           ; KEY_HOME
    bl   ioc
    movw r1, #0x5565
    movt r1, #0x4004
    mov  r2, #139           ; KEY_MENU
    bl   ioc
    movw r1, #0x5565
    movt r1, #0x4004
    mov  r2, #158           ; KEY_BACK
    bl   ioc

    LOAD r4, udata
    mov  r5, #0
    cmp  r11, #0
    beq  cl_default
    mov  r6, r11
    b    cl_name
cl_default:
    LOAD r6, s_name
cl_name:
    ldrb r0, [r6, r5]
    strb r0, [r4, r5]
    cmp  r0, #0
    beq  cl_done
    add  r5, r5, #1
    mov  r0, #78
    cmp  r5, r0
    blt  cl_name
    mov  r0, #0
    strb r0, [r4, r5]
cl_done:
    movw r5, #0x0003
    movt r5, #0x1234
    str  r5, [r4, #80]
    movw r5, #0x5678
    movt r5, #0x0001
    str  r5, [r4, #84]

    mov  r5, #320
    cmp  r9, #0
    beq  ax_set
    mov  r0, r9
    bl   atoi
    sub  r5, r0, #1
    cmp  r5, #0
    bgt  ax_set
    mov  r5, #320
ax_set:
    str  r5, [r4, #92]

    mov  r5, #480
    cmp  r10, #0
    beq  ay_set
    mov  r0, r10
    bl   atoi
    sub  r5, r0, #1
    cmp  r5, #0
    bgt  ay_set
    mov  r5, #480
ay_set:
    str  r5, [r4, #96]

    mov  r5, #255
    str  r5, [r4, #188]

    mov  r0, r8
    mov  r1, r4
    movw r2, #1116
    mov  r7, #4
    svc  #0

    movw r1, #0x5501
    mov  r2, #0
    bl   ioc

    LOAD r0, m_ready
    bl   puts

loop:
    mov  r0, #0
    LOAD r1, ibuf
    mov  r2, #100
    mov  r7, #3
    svc  #0
    cmp  r0, #0
    ble  loop_end
    LOAD r1, ibuf
    add  r2, r1, r0
    mov  r3, #0
    strb r3, [r2]
    ldrb r3, [r1]
    cmp  r3, #0x71
    beq  loop_end
    cmp  r3, #0x64
    beq  cmd_down
    cmp  r3, #0x6d
    beq  cmd_move
    cmp  r3, #0x75
    beq  cmd_up
    cmp  r3, #0x74
    beq  cmd_tap
    cmp  r3, #0x6b
    beq  cmd_key
    b    loop

cmd_down:
    add  r0, r1, #1
    bl   atoi
    mov  r4, r0
    mov  r0, r1
    bl   atoi
    mov  r5, r0
    bl   down
    LOAD r0, m_dot
    bl   puts
    b    loop

cmd_move:
    add  r0, r1, #1
    bl   atoi
    mov  r4, r0
    mov  r0, r1
    bl   atoi
    mov  r5, r0
    bl   move
    LOAD r0, m_dot
    bl   puts
    b    loop

cmd_up:
    bl   up
    LOAD r0, m_dot
    bl   puts
    b    loop

cmd_tap:
    add  r0, r1, #1
    bl   atoi
    mov  r4, r0
    mov  r0, r1
    bl   atoi
    mov  r5, r0
    bl   down
    LOAD r0, tspec
    mov  r1, #0
    mov  r7, #162
    svc  #0
    bl   up
    LOAD r0, m_dot
    bl   puts
    b    loop

cmd_key:
    add  r0, r1, #1
    bl   atoi
    mov  r4, r0
    mov  r0, r1
    bl   atoi
    mov  r5, r0
    mov  r0, #1
    mov  r1, r4
    mov  r2, r5
    bl   emit
    mov  r0, #0
    mov  r1, #0
    mov  r2, #0
    bl   emit
    LOAD r0, m_dot
    bl   puts
    b    loop

loop_end:
    LOAD r0, m_bye
    bl   puts
    movw r1, #0x5502
    mov  r2, #0
    bl   ioc
do_exit:
    mov  r0, #0
    mov  r7, #1
    svc  #0
    b    do_exit

ioc:
    mov  r0, r8
    mov  r7, #54
    svc  #0
    bx   lr

puts:
    push {r1, r2, r3, lr}
    mov  r1, r0
    mov  r2, #0
pt_l1:
    ldrb r3, [r1, r2]
    cmp  r3, #0
    beq  pt_l2
    add  r2, r2, #1
    b    pt_l1
pt_l2:
    mov  r0, #1
    mov  r7, #4
    svc  #0
    pop  {r1, r2, r3, pc}

atoi:
    mov  r1, r0
    mov  r2, #0
    mov  r3, #0
as1:
    ldrb r0, [r1]
    cmp  r0, #32
    bne  as2
    add  r1, r1, #1
    b    as1
as2:
    cmp  r0, #45
    bne  as3
    mov  r3, #1
    add  r1, r1, #1
as3:
    ldrb r0, [r1]
    cmp  r0, #48
    blt  as4
    cmp  r0, #57
    bgt  as4
    add  r2, r2, r2, lsl #2
    lsl  r2, r2, #1
    sub  r0, r0, #48
    add  r2, r2, r0
    add  r1, r1, #1
    b    as3
as4:
    cmp  r3, #0
    beq  as5
    rsb  r2, r2, #0
as5:
    mov  r0, r2
    bx   lr

emit:
    push {r0, r1, r2, r3, r12, lr}
    LOAD r3, evone
    mov  r12, #0
    str  r12, [r3]
    str  r12, [r3, #4]
    strh r0, [r3, #8]
    strh r1, [r3, #10]
    str  r2, [r3, #12]
    mov  r0, r8
    mov  r1, r3
    mov  r2, #16
    mov  r7, #4
    svc  #0
    pop  {r0, r1, r2, r3, r12, pc}

down:
    push {lr}
    mov  r0, #3
    mov  r1, #0
    mov  r2, r4
    bl   emit
    mov  r0, #3
    mov  r1, #1
    mov  r2, r5
    bl   emit
    mov  r0, #3
    mov  r1, #0x18
    mov  r2, #60
    bl   emit
    mov  r0, #1
    movw r1, #0x014a
    mov  r2, #1
    bl   emit
    mov  r0, #0
    mov  r1, #0
    mov  r2, #0
    bl   emit
    pop  {pc}

move:
    push {lr}
    mov  r0, #3
    mov  r1, #0
    mov  r2, r4
    bl   emit
    mov  r0, #3
    mov  r1, #1
    mov  r2, r5
    bl   emit
    mov  r0, #0
    mov  r1, #0
    mov  r2, #0
    bl   emit
    pop  {pc}

up:
    push {lr}
    mov  r0, #3
    mov  r1, #0x18
    mov  r2, #0
    bl   emit
    mov  r0, #1
    movw r1, #0x014a
    mov  r2, #0
    bl   emit
    mov  r0, #0
    mov  r1, #0
    mov  r2, #0
    bl   emit
    pop  {pc}
"""


def expand(src):
    """把 LOAD rN, label 展开成 movw/movt 绝对地址；顺带剔除注释"""
    out = []
    for line in src.splitlines():
        if ";" in line:
            line = line.split(";", 1)[0]
        m = re.match(r"^(\s*)LOAD\s+(r\d+)\s*,\s*(\w+)\s*$", line)
        if m:
            ind, reg, name = m.group(1), m.group(2), m.group(3)
            if name not in DATA_OFF:
                raise SystemExit("未知数据符号: %s" % name)
            addr = DATA_BASE + DATA_OFF[name]
            out.append("%smovw %s, #0x%04x" % (ind, reg, addr & 0xFFFF))
            out.append("%smovt %s, #0x%04x" % (ind, reg, (addr >> 16) & 0xFFFF))
            continue
        out.append(line)
    return "\n".join(out)


def build(out_path):
    src = expand(ASM)
    ks = Ks(KS_ARCH_ARM, KS_MODE_ARM)
    enc, cnt = ks.asm(src, CODE_BASE)
    if enc is None:
        raise SystemExit("汇编失败")
    code = bytes(bytearray(enc))
    if len(code) > MAX_CODE:
        raise SystemExit("代码 %d 字节超过 %d，会覆盖数据段" % (len(code), MAX_CODE))
    code += b"\x00" * (MAX_CODE - len(code))

    ehdr = b"\x7fELF" + bytes(bytearray([1, 1, 1, 0])) + b"\x00" * 8
    ehdr += struct.pack("<HHIIIIIHHHHHH",
                        2, 40, 1, CODE_BASE, 52, 0,
                        0x05000000,          # EABI v5
                        52, 32, 1, 40, 0, 0)
    total = MAX_CODE + len(DATA_BLOB)
    phdr = struct.pack("<IIIIIIII",
                       1,                    # PT_LOAD
                       FILE_OFF, CODE_BASE, CODE_BASE,
                       total, total,
                       7,                    # RWX
                       0x1000)

    blob = ehdr + phdr
    blob += b"\x00" * (FILE_OFF - len(blob))
    blob += code
    blob += DATA_BLOB

    with open(out_path, "wb") as f:
        f.write(blob)
    try:
        os.chmod(out_path, 0o755)
    except Exception:
        pass
    print("汇编完成: %d 条指令 / %d 字节代码 / 数据段 %d 字节 -> %s (%d 字节)"
          % (cnt, len(code), len(DATA_BLOB), out_path, len(blob)))


if __name__ == "__main__":
    here = os.path.dirname(os.path.abspath(__file__))
    out = sys.argv[1] if len(sys.argv) > 1 else os.path.join(here, "uitouch")
    build(out)

