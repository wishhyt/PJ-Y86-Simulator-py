"""
边界情况单元测试：python -m unittest discover tests

官方 21 个 .yo 用例之外，再用手写机器码逐条验证项目说明里强调的特殊语义。
每个程序都写成“地址: 机器码  # 汇编”的形式，便于对照 Y86-64 编码表阅读。
"""

import contextlib
import io
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from cpu import Y86Simulator, AOK, HLT, ADR, INS  # noqa: E402


def run(program, **kw):
    """program: 多行 "地址: 十六进制机器码  # 注释"，返回 (最终状态, 全部状态快照)。"""
    lines = []
    for line in program.strip().splitlines():
        code = line.split("#", 1)[0].strip()
        if code:
            lines.append(code + " |")
    sim = Y86Simulator(**kw)
    sim.load_program(lines)
    with contextlib.redirect_stdout(io.StringIO()):
        sim.run()
    return sim.trace[-1], sim.trace


class StackSemantics(unittest.TestCase):
    def test_pushq_rsp_pushes_old_value(self):
        final, _ = run("""
            0x000: 30f40001000000000000   # irmovq $0x100, %rsp
            0x00a: a04f                   # pushq %rsp
            0x00c: 00                     # halt
        """)
        self.assertEqual(final["REG"]["rsp"], 0xF8)
        self.assertEqual(final["MEM"][str(0xF8)], 0x100, "压入的应是减 8 之前的旧 %rsp")

    def test_popq_rsp_takes_memory_value(self):
        final, _ = run("""
            0x000: 30f40001000000000000   # irmovq $0x100, %rsp
            0x00a: 30f0cdab000000000000   # irmovq $0xabcd, %rax
            0x014: a00f                   # pushq %rax
            0x016: b04f                   # popq %rsp
            0x018: 00                     # halt
        """)
        self.assertEqual(final["REG"]["rsp"], 0xABCD, "valM 必须覆盖 valE（%rsp+8）")

    def test_call_ret_roundtrip(self):
        final, trace = run("""
            0x000: 30f40001000000000000   # irmovq $0x100, %rsp
            0x00a: 802000000000000000     # call 0x20
            0x013: 00                     # halt
            0x020: 30f00700000000000000   # irmovq $7, %rax
            0x02a: 90                     # ret
        """)
        self.assertEqual(final["STAT"], HLT)
        self.assertEqual(final["REG"]["rax"], 7)
        self.assertEqual(final["REG"]["rsp"], 0x100)
        self.assertEqual(trace[1]["MEM"][str(0xF8)], 0x13, "call 压入的返回地址是 valP")


class Exceptions(unittest.TestCase):
    def test_invalid_icode_sets_ins_and_stops(self):
        final, trace = run("""
            0x000: 30f00100000000000000   # irmovq $1, %rax
            0x00a: ff                     # .byte 0xff
            0x00b: 30f00200000000000000   # irmovq $2, %rax（不应执行）
        """)
        self.assertEqual(final["STAT"], INS)
        self.assertEqual(final["PC"], 0x0A, "INS 时 PC 停在非法指令处")
        self.assertEqual(final["REG"]["rax"], 1)
        self.assertEqual(len(trace), 2)

    def test_invalid_ifun_sets_ins(self):
        for bad in ("67", "27", "77", "41", "c0"):
            with self.subTest(byte=bad):
                final, _ = run(f"0x000: {bad}00000000000000000000")
                self.assertEqual(final["STAT"], INS)

    def test_push_below_zero_is_adr_but_writes_back(self):
        final, _ = run("""
            0x000: 30f00100000000000000   # irmovq $1, %rax
            0x00a: 6344                   # xorq %rsp, %rsp
            0x00c: a00f                   # pushq %rax
            0x00e: 00                     # halt
        """)
        self.assertEqual(final["STAT"], ADR)
        self.assertEqual(final["PC"], 0x0C)
        self.assertEqual(final["REG"]["rsp"], -8, "ADR 指令的写回阶段仍然执行")

    def test_out_of_range_read_returns_zero(self):
        final, _ = run("""
            0x000: 30f00500000000000000   # irmovq $5, %rax
            0x00a: 500f0000010000000000   # mrmovq 0x10000, %rax
            0x014: 00                     # halt
        """)
        self.assertEqual(final["STAT"], ADR)
        self.assertEqual(final["REG"]["rax"], 0, "越界读返回 0 并照常写回")

    def test_out_of_range_write_is_dropped(self):
        final, trace = run("""
            0x000: 30f00500000000000000   # irmovq $5, %rax
            0x00a: 400f1c20000000000000   # rmmovq %rax, 0x201c（跨越内存末尾）
            0x014: 00                     # halt
        """)
        self.assertEqual(final["STAT"], ADR)
        self.assertEqual(final["MEM"], trace[0]["MEM"], "越界写不能改动内存")

    def test_fetch_past_end_of_memory(self):
        final, _ = run("0x000: 700020000000000000", mem_size=8192)   # jmp 0x2000（恰好越过内存末尾）
        self.assertEqual(final["STAT"], ADR)

    def test_halt(self):
        final, trace = run("0x000: 00")
        self.assertEqual((final["STAT"], final["PC"], len(trace)), (HLT, 0, 1))


class ConditionCodes(unittest.TestCase):
    def cc_after(self, a, b, op):
        """计算 b OP a 后的条件码。"""
        prog = (f"0x000: 30f0{a.to_bytes(8, 'little', signed=a < 0).hex()}\n"
                f"0x00a: 30f3{b.to_bytes(8, 'little', signed=b < 0).hex()}\n"
                f"0x014: 6{op}03\n"
                f"0x016: 00")
        final, _ = run(prog)
        return final["CC"], final["REG"]["rbx"]

    def test_add_positive_overflow(self):
        cc, v = self.cc_after(1, 2**63 - 1, 0)
        self.assertEqual(cc, {"ZF": 0, "SF": 1, "OF": 1})
        self.assertEqual(v, -2**63)

    def test_sub_negative_overflow(self):
        cc, _ = self.cc_after(1, -2**63, 1)
        self.assertEqual(cc, {"ZF": 0, "SF": 0, "OF": 1})

    def test_sub_to_zero(self):
        cc, _ = self.cc_after(5, 5, 1)
        self.assertEqual(cc, {"ZF": 1, "SF": 0, "OF": 0})

    def test_logic_ops_clear_of(self):
        cc, v = self.cc_after(-1, -2**63, 2)        # andq
        self.assertEqual((cc, v), ({"ZF": 0, "SF": 1, "OF": 0}, -2**63))
        cc, v = self.cc_after(-1, -1, 3)            # xorq
        self.assertEqual((cc, v), ({"ZF": 1, "SF": 0, "OF": 0}, 0))

    def test_cmov_not_taken_keeps_destination(self):
        final, _ = run("""
            0x000: 30f00100000000000000   # irmovq $1, %rax
            0x00a: 30f30900000000000000   # irmovq $9, %rbx
            0x014: 6200                   # andq %rax, %rax   (ZF=0)
            0x016: 2303                   # cmove %rax, %rbx  (不成立)
            0x018: 2403                   # cmovne %rax, %rbx (成立)
            0x01a: 00
        """)
        self.assertEqual(final["REG"]["rbx"], 1)

    def test_cmov_condition_table(self):
        # 用 subq 构造 b-a 的三种符号，检验 6 种条件
        expect = {  # ifun: (b<a, b==a, b>a)
            1: (1, 1, 0), 2: (1, 0, 0), 3: (0, 1, 0), 4: (1, 0, 1), 5: (0, 1, 1), 6: (0, 0, 1),
        }
        for ifun, outs in expect.items():
            for (a, b), want in zip(((5, 3), (4, 4), (3, 5)), outs):
                with self.subTest(ifun=ifun, a=a, b=b):
                    final, _ = run(f"""
                        0x000: 30f0{a:02x}00000000000000
                        0x00a: 30f3{b:02x}00000000000000
                        0x014: 6103
                        0x016: 30f6ff00000000000000
                        0x020: 2{ifun}67
                        0x022: 00
                    """)
                    self.assertEqual(final["REG"]["rdi"] == 0xFF, bool(want))


if __name__ == "__main__":
    unittest.main()
