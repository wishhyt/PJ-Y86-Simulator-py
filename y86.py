"""
y86.py —— Y86-64 模拟器的观察与分析工具集

cpu.py 是被自动评测的模拟器本体；本文件不改变它的任何行为，
而是“挂”在它的六个阶段上，把每个时钟周期里发生的事情记录下来，
再以几种不同的方式呈现：

    python y86.py trace  test/asum.yo            逐周期执行日志
    python y86.py stages test/asum.yo -s 7       第 7 步的六阶段数据通路（公式 + 实际值）
    python y86.py flow   test/abs-asum-jmp.yo    控制流分析：跳转、调用树、循环次数
    python y86.py html   test/asum.yo            生成可单步/播放的交互式网页
    python y86.py html   test/*.yo -o viz/       为多个程序批量生成网页

所有子命令都直接复用 cpu.py 的 Y86Simulator，因此展示出来的就是被评测的那份实现。
"""

import argparse
import contextlib
import html as html_lib
import io
import json
import os
import sys
import unicodedata

from cpu import (
    Y86Simulator, AOK, HLT, ADR, INS, RSP, RNONE,
    I_HALT, I_NOP, I_RRMOVQ, I_IRMOVQ, I_RMMOVQ, I_MRMOVQ, I_ALU, I_JMP,
    I_CALL, I_RET, I_PUSHQ, I_POPQ,
)

# ------------------------------------------------------------------ 指令元数据
STAT_NAME = {AOK: "AOK", HLT: "HLT", ADR: "ADR", INS: "INS"}
REG_NAME = ["rax", "rcx", "rdx", "rbx", "rsp", "rbp", "rsi", "rdi",
            "r8", "r9", "r10", "r11", "r12", "r13", "r14", "RNONE"]
CMOV_NAMES = ["rrmovq", "cmovle", "cmovl", "cmove", "cmovne", "cmovge", "cmovg"]
JMP_NAMES = ["jmp", "jle", "jl", "je", "jne", "jge", "jg"]
OP_NAMES = ["addq", "subq", "andq", "xorq"]
OP_SYMBOLS = ["+", "-", "&", "^"]
COND_EXPR = ["1", "(SF^OF)|ZF", "SF^OF", "ZF", "~ZF", "~(SF^OF)", "~(SF^OF)&~ZF"]
BASE_NAME = {I_HALT: "halt", I_NOP: "nop", I_IRMOVQ: "irmovq", I_RMMOVQ: "rmmovq",
             I_MRMOVQ: "mrmovq", I_CALL: "call", I_RET: "ret",
             I_PUSHQ: "pushq", I_POPQ: "popq"}

# 12 类指令按“数据怎样流动”分组，汇报第一部分即按此分类讲解
CATEGORY = {
    I_HALT: "系统控制", I_NOP: "系统控制",
    I_RRMOVQ: "寄存器传送", I_IRMOVQ: "寄存器传送",
    I_RMMOVQ: "内存读写", I_MRMOVQ: "内存读写",
    I_ALU: "算术逻辑",
    I_JMP: "控制转移", I_CALL: "控制转移", I_RET: "控制转移",
    I_PUSHQ: "栈操作", I_POPQ: "栈操作",
}
NEED_REG = {I_RRMOVQ, I_IRMOVQ, I_RMMOVQ, I_MRMOVQ, I_ALU, I_PUSHQ, I_POPQ}
NEED_VALC = {I_IRMOVQ, I_RMMOVQ, I_MRMOVQ, I_JMP, I_CALL}
STAGES = [("F", "取指 Fetch"), ("D", "译码 Decode"), ("E", "执行 Execute"),
          ("M", "访存 Memory"), ("W", "写回 Write back"), ("P", "更新 PC")]

MASK = (1 << 64) - 1


def signed(v):
    v &= MASK
    return v - (1 << 64) if v >> 63 else v


def fmt(v):
    """数值显示：与 .yo 文件一致用十六进制；0~9 直接写数字；负数写成有符号十进制。"""
    s = signed(v)
    if 0 <= s < 10 or -1000 < s < 0:
        return str(s)
    if s < 0:
        return f"0x{v & MASK:x} ({s})"
    return f"0x{s:x}"


def width(s):
    """终端显示宽度（中文字符占两格）。"""
    return sum(2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in s)


def pad(s, w):
    return s + " " * max(w - width(s), 0)


def mnemonic(icode, ifun):
    if icode == I_RRMOVQ:
        return CMOV_NAMES[ifun] if ifun < len(CMOV_NAMES) else "cmov?"
    if icode == I_JMP:
        return JMP_NAMES[ifun] if ifun < len(JMP_NAMES) else "j?"
    if icode == I_ALU:
        return OP_NAMES[ifun] if ifun < len(OP_NAMES) else "op?"
    return BASE_NAME.get(icode, f"<0x{icode:x}{ifun:x}>")


# ------------------------------------------------------------------ .yo 源码解析
def parse_listing(path):
    """读取 .yo 文件中每条“带机器码”的行：地址、字节、汇编文本与标签。"""
    rows, labels = [], {}
    with open(path) as f:
        for line in f:
            code, _, src = line.partition("|")
            src = src.split("#", 1)[0].strip()
            label = None
            if ":" in src and not src.startswith("."):
                head, rest = src.split(":", 1)
                if head.strip().isidentifier():
                    label, src = head.strip(), rest.strip()
            if ":" not in code:
                continue
            addr_s, data_s = (x.strip() for x in code.split(":", 1))
            if not addr_s:
                continue
            addr = int(addr_s, 16)
            if label:
                labels.setdefault(addr, label)
            if data_s:
                rows.append({"addr": addr, "bytes": data_s, "text": src, "label": label})
    return rows, labels


# ------------------------------------------------------------------ 追踪模拟器
class TracingSimulator(Y86Simulator):
    """在每个阶段前后插桩，记录一个周期内的全部数据通路信号。"""

    def __init__(self, max_steps=100000, **kw):
        super().__init__(**kw)
        self.cycles = []
        self.max_steps = max_steps
        self._stage = None
        self._fail = None
        self._mem_ops = []
        self._before = None

    # --- 访存插桩：只记录访存阶段的读写（取指阶段的读取不计入）
    def read_mem(self, addr, size):
        ok_before = self.STAT == AOK
        val = super().read_mem(addr, size)
        if self._stage == "M":
            self._mem_ops.append({"op": "R", "addr": addr, "val": val,
                                  "ok": ok_before and self.STAT == AOK})
        return val

    def write_mem(self, addr, size, val):
        ok_before = self.STAT == AOK
        super().write_mem(addr, size, val)
        self._mem_ops.append({"op": "W", "addr": addr, "val": val & MASK,
                              "ok": ok_before and self.STAT == AOK})

    # --- 阶段插桩
    def _run_stage(self, name, fn):
        self._stage = name
        fn()
        if self.STAT != AOK and self._fail is None:
            self._fail = name
        self._stage = None

    def fetch(self):
        self._before = {"PC": self.PC, "REG": dict(self.REG), "CC": dict(self.CC)}
        self._fail, self._mem_ops = None, []
        self.srcA = self.srcB = self.dstE = self.dstM = RNONE
        self.valA = self.valB = self.valE = self.valM = 0
        self.Cnd = False
        self._run_stage("F", super().fetch)

    def decode(self):
        self._run_stage("D", super().decode)

    def execute(self):
        self._run_stage("E", super().execute)

    def memory_stage(self):
        self._run_stage("M", super().memory_stage)

    def write_back(self):
        self._run_stage("W", super().write_back)

    def dump_state(self):
        super().dump_state()
        b = self._before
        c = {
            "step": len(self.cycles) + 1,
            "pc": b["PC"], "next_pc": self.PC,
            "icode": self.icode, "ifun": self.ifun,
            "rA": self.rA, "rB": self.rB, "valC": self.valC, "valP": self.valP,
            "srcA": self.srcA, "srcB": self.srcB, "valA": self.valA, "valB": self.valB,
            "valE": self.valE, "valM": self.valM, "Cnd": bool(self.Cnd),
            "dstE": self.dstE, "dstM": self.dstM,
            "cc_before": b["CC"], "cc": dict(self.CC),
            "reg_before": b["REG"], "reg": dict(self.REG),
            "stat": self.STAT, "fail": self._fail, "mem": self._mem_ops,
        }
        c["name"] = mnemonic(c["icode"], c["ifun"])
        self.cycles.append(c)
        if len(self.cycles) >= self.max_steps and self.STAT == AOK:
            raise RuntimeError(f"超过 {self.max_steps} 步仍未停机，可能是死循环")


def simulate(path, max_steps=100000):
    sim = TracingSimulator(max_steps=max_steps)
    with open(path) as f:
        sim.load_program(f)
    initial_mem = bytes(sim.memory)
    with contextlib.redirect_stdout(io.StringIO()):   # cpu.run() 会打印 JSON，这里不需要
        sim.run()
    return sim, initial_mem


# ------------------------------------------------------------------ 六阶段解释
def explain(c):
    """把一个周期翻译成六个阶段的“公式 = 实际值”列表，与 CS:APP 图 4.18~4.21 一一对应。"""
    ic, fn, pc = c["icode"], c["ifun"], c["pc"]
    r = lambda n: "%" + REG_NAME[n] if n != RNONE else "RNONE"
    S = {k: [] for k, _ in STAGES}

    # 取指
    S["F"].append(f"icode:ifun ← M1[PC] = M1[{fmt(pc)}] = {ic:x}:{fn:x}")
    if c["fail"] == "F":
        if c["stat"] == INS:
            S["F"].append(f"✗ {ic:x}:{fn:x} 不是合法指令 → STAT ← INS，本周期到此为止")
        elif c["stat"] == ADR:
            S["F"].append("✗ 取指地址越界 → STAT ← ADR")
        elif c["stat"] == HLT:
            S["F"].append("halt → STAT ← HLT，处理器停机")
        return S
    off = 1
    if ic in NEED_REG:
        S["F"].append(f"rA:rB ← M1[PC+1] = {r(c['rA'])} : {r(c['rB'])}")
        off = 2
    if ic in NEED_VALC:
        S["F"].append(f"valC ← M8[PC+{off}] = {fmt(c['valC'])}")
    S["F"].append(f"valP ← PC + {c['valP'] - pc} = {fmt(c['valP'])}")

    # 译码
    if c["srcA"] != RNONE:
        S["D"].append(f"valA ← R[{r(c['srcA'])}] = {fmt(c['valA'])}")
    if c["srcB"] != RNONE:
        S["D"].append(f"valB ← R[{r(c['srcB'])}] = {fmt(c['valB'])}")

    # 执行
    if ic == I_RRMOVQ:
        S["E"].append(f"valE ← 0 + valA = {fmt(c['valE'])}")
        if fn:
            S["E"].append(f"Cnd ← Cond(CC, {CMOV_NAMES[fn][4:]}) = {COND_EXPR[fn]} = {int(c['Cnd'])}"
                          f"   [ZF={c['cc_before']['ZF']} SF={c['cc_before']['SF']} OF={c['cc_before']['OF']}]")
    elif ic == I_IRMOVQ:
        S["E"].append(f"valE ← 0 + valC = {fmt(c['valE'])}")
    elif ic in (I_RMMOVQ, I_MRMOVQ):
        S["E"].append(f"valE ← valB + valC = {fmt(c['valB'])} + {fmt(c['valC'])} = {fmt(c['valE'])}")
    elif ic == I_ALU:
        S["E"].append(f"valE ← valB {OP_SYMBOLS[fn]} valA = {fmt(c['valB'])} {OP_SYMBOLS[fn]} "
                      f"{fmt(c['valA'])} = {fmt(c['valE'])}")
        cc = c["cc"]
        S["E"].append(f"Set CC → ZF={cc['ZF']} SF={cc['SF']} OF={cc['OF']}")
    elif ic == I_JMP:
        cb = c["cc_before"]
        cond = "无条件" if fn == 0 else f"{COND_EXPR[fn]}   [ZF={cb['ZF']} SF={cb['SF']} OF={cb['OF']}]"
        S["E"].append(f"Cnd ← Cond(CC, {JMP_NAMES[fn]}) = {int(c['Cnd'])}   ({cond})")
    elif ic in (I_CALL, I_PUSHQ):
        S["E"].append(f"valE ← valB + (−8) = {fmt(c['valB'])} − 8 = {fmt(c['valE'])}")
    elif ic in (I_RET, I_POPQ):
        S["E"].append(f"valE ← valB + 8 = {fmt(c['valB'])} + 8 = {fmt(c['valE'])}")

    # 访存
    for m in c["mem"]:
        src = {I_RMMOVQ: "valA", I_PUSHQ: "valA", I_CALL: "valP"}.get(ic, "valA" if m["op"] == "R" else "")
        addr_src = "valA" if ic in (I_RET, I_POPQ) else "valE"
        if m["op"] == "W":
            line = f"M8[{addr_src} = {fmt(m['addr'])}] ← {src} = {fmt(m['val'])}"
        else:
            line = f"valM ← M8[{addr_src} = {fmt(m['addr'])}] = {fmt(m['val'])}"
        if not m["ok"]:
            line += "   ✗ 越界 → STAT ← ADR（读返回 0 / 写被拦截）"
        S["M"].append(line)

    # 写回
    if ic == I_RRMOVQ and fn and not c["Cnd"]:
        S["W"].append("Cnd = 0 → dstE = RNONE，条件不成立，不写回")
    if c["dstE"] != RNONE:
        S["W"].append(f"R[{r(c['dstE'])}] ← valE = {fmt(c['valE'])}")
    if c["dstM"] != RNONE:
        S["W"].append(f"R[{r(c['dstM'])}] ← valM = {fmt(c['valM'])}")
        if c["dstM"] == c["dstE"]:
            S["W"].append("dstE 与 dstM 同为 %rsp：valM 后写，覆盖 valE")

    # 更新 PC
    if c["fail"]:
        S["P"].append(f"STAT = {STAT_NAME[c['stat']]}，在更新 PC 前停机，PC 保持 {fmt(c['next_pc'])}")
    elif ic == I_CALL:
        S["P"].append(f"PC ← valC = {fmt(c['next_pc'])}")
    elif ic == I_JMP:
        S["P"].append(f"PC ← Cnd ? valC : valP = {fmt(c['next_pc'])}"
                      + ("   (跳转)" if c["Cnd"] else "   (不跳，顺序执行)"))
    elif ic == I_RET:
        S["P"].append(f"PC ← valM = {fmt(c['next_pc'])}")
    else:
        S["P"].append(f"PC ← valP = {fmt(c['next_pc'])}")
    return S


def effects(c):
    """本周期对体系结构状态（寄存器 / 条件码 / 内存 / PC）的可见改变。"""
    out = []
    for i in range(15):
        if c["reg"][i] != c["reg_before"][i]:
            out.append(f"%{REG_NAME[i]}={fmt(c['reg'][i])}")
    if c["cc"] != c["cc_before"]:
        out.append("CC[" + " ".join(f"{k}={v}" for k, v in c["cc"].items()) + "]")
    for m in c["mem"]:
        if m["op"] == "W" and m["ok"]:
            out.append(f"M[{fmt(m['addr'])}]={fmt(m['val'])}")
    return out


# ------------------------------------------------------------------ 控制流分析
def analyze_flow(cycles, labels):
    def where(a):
        best = max((x for x in labels if x <= a), default=None)
        if best is None:
            return f"0x{a:03x}"
        return labels[best] if best == a else f"{labels[best]}+{a - best}"

    events, sites, depth = [], {}, 0
    calls = []                     # (depth, callee, step)
    for c in cycles:
        ic = c["icode"]
        if ic not in (I_JMP, I_CALL, I_RET) or c["fail"] == "F":
            continue
        kind = c["name"]
        taken = c["Cnd"] if ic == I_JMP else True
        ev = {"step": c["step"], "from": c["pc"], "to": c["next_pc"], "kind": kind,
              "taken": taken, "depth": depth,
              "backward": ic == I_JMP and taken and c["next_pc"] <= c["pc"]}
        if ic == I_CALL:
            calls.append((depth, where(c["next_pc"]), c["step"]))
            depth += 1
        elif ic == I_RET:
            depth = max(depth - 1, 0)
            ev["depth"] = depth
        events.append(ev)
        s = sites.setdefault(c["pc"], {"kind": kind, "target": c["valC"] if ic != I_RET else None,
                                        "taken": 0, "not_taken": 0})
        s["taken" if taken else "not_taken"] += 1
    return events, sites, calls, where


# ------------------------------------------------------------------ 终端输出
class Color:
    def __init__(self, on):
        self.on = on

    def __call__(self, code, s):
        return f"\033[{code}m{s}\033[0m" if self.on else s


def text_of(listing):
    return {row["addr"]: row["text"] for row in listing}


def cmd_trace(args):
    sim, _ = simulate(args.file, args.max_steps)
    listing, _ = parse_listing(args.file)
    src, C = text_of(listing), Color(sys.stdout.isatty() and not args.no_color)
    print(C("1", f"{'步':>3}  {'PC':<5}  {pad('指令', 30)} 状态变化"))
    for c in sim.cycles:
        text = src.get(c["pc"], c["name"])
        eff = ", ".join(effects(c))
        if c["icode"] == I_JMP and c["ifun"]:
            eff = (C("32", "跳转") if c["Cnd"] else C("2", "不跳")) + ("  " + eff if eff else "")
        if c["stat"] != AOK:
            eff += "  " + C("31" if c["stat"] != HLT else "33", f"STAT={STAT_NAME[c['stat']]}")
        pc = C("36", "0x%03x" % c["pc"])
        print(f"{c['step']:>4}  {pc}  {text:<30} {eff}")
    fin = sim.cycles[-1]
    print(C("1", f"\n共 {len(sim.cycles)} 个周期，STAT={STAT_NAME[fin['stat']]}，"
                 f"%rax={fmt(fin['reg'][0])}"))


def cmd_stages(args):
    sim, _ = simulate(args.file, args.max_steps)
    listing, _ = parse_listing(args.file)
    src, C = text_of(listing), Color(sys.stdout.isatty() and not args.no_color)
    steps = args.step or [c["step"] for c in sim.cycles]
    for k in steps:
        if not 1 <= k <= len(sim.cycles):
            sys.exit(f"步号 {k} 超出范围 1..{len(sim.cycles)}")
        c = sim.cycles[k - 1]
        head = f"第 {k} 步  PC=0x{c['pc']:03x}  {src.get(c['pc'], c['name'])}  [{CATEGORY.get(c['icode'], '非法')}]"
        print(C("1;7", f" {head} "))
        S = explain(c)
        for key, title in STAGES:
            lines = S[key] or ["—（本指令在此阶段无操作）"]
            for i, line in enumerate(lines):
                label = C("1;34", pad(title, 18)) if i == 0 else " " * 18
                body = C("2", line) if line.startswith("—") else line
                print(f"  {label}{body}")
        print()


def cmd_flow(args):
    sim, _ = simulate(args.file, args.max_steps)
    listing, labels = parse_listing(args.file)
    C = Color(sys.stdout.isatty() and not args.no_color)
    events, sites, calls, where = analyze_flow(sim.cycles, labels)
    fin = sim.cycles[-1]

    print(C("1", f"程序 {os.path.basename(args.file)}：{len(sim.cycles)} 个周期，"
                 f"最终 STAT={STAT_NAME[fin['stat']]}，%rax={fmt(fin['reg'][0])}\n"))

    print(C("1", "▍调用关系"))
    print(f"  {where(0)} (入口)")
    for d, callee, step in calls:
        print("  " + "    " * (d + 1) + f"└─ {callee}  (第 {step} 步调用)")

    print(C("1", "\n▍各跳转点统计"))
    print("  " + pad("地址", 8) + pad("指令", 8) + pad("目标", 16) + pad("跳", 6) + pad("不跳", 6) + "说明")
    for pc in sorted(sites):
        s = sites[pc]
        tgt = where(s["target"]) if s["target"] is not None else "栈顶返回地址"
        note = ""
        if s["target"] is not None and s["target"] <= pc and s["kind"] != "call":
            note = f"向后跳转 → 循环体执行 {s['taken'] + (1 if s['not_taken'] else 0)} 次"
        elif s["kind"] not in ("jmp", "call", "ret") and s["taken"] and s["not_taken"]:
            note = "两个方向都走过"
        print("  " + pad(f"0x{pc:03x}", 8) + pad(s["kind"], 8) + pad(tgt, 16)
              + pad(str(s["taken"]), 6) + pad(str(s["not_taken"]), 6) + note)

    print(C("1", "\n▍控制转移时间线（只列真正改变了 PC 走向的事件）"))
    for e in events:
        if not e["taken"]:
            continue
        arrow = C("33", "↺") if e["backward"] else "→"
        print(f"  {e['step']:>4}  " + "  " * e["depth"]
              + f"{e['kind']:<5} {where(e['from'])} {arrow} {where(e['to'])}")


# ------------------------------------------------------------------ 交互式网页
def build_payload(path, max_steps):
    sim, init_mem = simulate(path, max_steps)
    listing, labels = parse_listing(path)
    events, sites, calls, where = analyze_flow(sim.cycles, labels)
    init_words = {}
    for a in range(0, len(init_mem), 8):
        w = int.from_bytes(init_mem[a:a + 8], "little")
        if w:
            init_words[a] = w
    rsps = [c["reg"][RSP] for c in sim.cycles if 0 < signed(c["reg"][RSP]) <= len(init_mem)]
    cycles = []
    for c in sim.cycles:
        S = explain(c)
        cycles.append({
            "step": c["step"], "pc": c["pc"], "next": c["next_pc"], "name": c["name"],
            "cat": CATEGORY.get(c["icode"], "非法指令"), "stat": STAT_NAME[c["stat"]],
            "fail": c["fail"], "cnd": c["Cnd"], "icode": c["icode"],
            "stages": [S[k] for k, _ in STAGES],
            # 64 位值可能超出 JS Number 精度，以字符串传递，网页端用 BigInt 处理
            "reg": [str(signed(c["reg"][i])) for i in range(15)],
            "regPrev": [str(signed(c["reg_before"][i])) for i in range(15)],
            "cc": c["cc"], "ccPrev": c["cc_before"],
            "mem": [{"op": m["op"], "addr": m["addr"], "val": str(signed(m["val"])), "ok": m["ok"]}
                    for m in c["mem"]],
        })
    return {
        "name": os.path.basename(path),
        "listing": listing,
        "labels": {str(k): v for k, v in labels.items()},
        "cycles": cycles,
        "initMem": {str(k): str(signed(v)) for k, v in init_words.items()},
        "stack": [min(rsps), max(rsps)] if rsps else None,
        "events": [dict(e, fromName=where(e["from"]), toName=where(e["to"])) for e in events],
        "stageNames": [t for _, t in STAGES],
        "regNames": REG_NAME[:15],
    }


def cmd_html(args):
    here = os.path.dirname(os.path.abspath(__file__))
    with open(os.path.join(here, "viz", "template.html"), encoding="utf-8") as f:
        template = f.read()
    multi = len(args.files) > 1 or (args.out and args.out.endswith(os.sep))
    for path in args.files:
        data = build_payload(path, args.max_steps)
        blob = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
        page = (template.replace("__TITLE__", html_lib.escape(data["name"]))
                        .replace("/*__DATA__*/null", blob))
        if multi:
            out_dir = args.out or "viz"
            os.makedirs(out_dir, exist_ok=True)
            out = os.path.join(out_dir, os.path.splitext(data["name"])[0] + ".html")
        else:
            out = args.out or os.path.splitext(data["name"])[0] + ".html"
        with open(out, "w", encoding="utf-8") as f:
            f.write(page)
        print(f"已生成 {out}（{len(data['cycles'])} 个周期）")


# ------------------------------------------------------------------ 入口
def main():
    ap = argparse.ArgumentParser(description="Y86-64 模拟器观察与分析工具")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def common(p, many=False):
        if many:
            p.add_argument("files", nargs="+", help=".yo 程序")
        else:
            p.add_argument("file", help=".yo 程序")
        p.add_argument("--max-steps", type=int, default=100000, help="防止死循环的步数上限")
        p.add_argument("--no-color", action="store_true", help="关闭终端颜色")
        return p

    common(sub.add_parser("trace", help="逐周期执行日志")).set_defaults(fn=cmd_trace)
    p = common(sub.add_parser("stages", help="六阶段数据通路详解"))
    p.add_argument("-s", "--step", type=int, action="append", help="只看指定步（可重复）")
    p.set_defaults(fn=cmd_stages)
    common(sub.add_parser("flow", help="控制流分析")).set_defaults(fn=cmd_flow)
    p = common(sub.add_parser("html", help="生成交互式网页"), many=True)
    p.add_argument("-o", "--out", help="输出文件；多个程序时为输出目录（默认 viz/）")
    p.set_defaults(fn=cmd_html)

    args = ap.parse_args()
    try:
        args.fn(args)
    except BrokenPipeError:
        pass


if __name__ == "__main__":
    main()
