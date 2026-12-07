# Y86-64 Simulator (Python)

复旦大学《计算机系统基础》2026 秋季学期期末项目：一个按 CS:APP 第四章 SEQ 架构实现的 Y86-64 顺序处理器模拟器。除了模拟器本体，仓库里还附带一套**观察与分析工具**，可以把数据通路在每个周期里的变化展示出来。

```
.
├─ cpu.py                    # 模拟器本体（自动评测的对象）
├─ y86.py                    # 分析工具：trace / stages / flow / html
├─ viz/template.html         # 交互式可视化网页模板
├─ tests/test_corner_cases.py# 16 组边界情况单元测试
├─ test/  answer/  test.py   # 官方测试程序、标准答案与评测脚本
└─ .github/workflows/        # grader.yml（官方评测）+ extra-tests.yml（附加测试）
```

## 正确性

```bash
python test.py --bin "python cpu.py"      # 官方评测：21 / 21 通过
python -m unittest discover tests -v      # 附加测试：16 组边界情况
```

附加测试覆盖了项目说明中强调的所有特殊语义：

| 场景 | 规定行为 |
|---|---|
| `pushq %rsp` | 压入**减 8 之前**的旧值 |
| `popq %rsp` | 从内存读出的 valM **覆盖** valE（%rsp+8） |
| 非法 icode / ifun（如 `0xFF`、`0x67`） | `STAT=INS`，立即停止，PC 停在该指令 |
| 栈指针为 0 时 `pushq` | `STAT=ADR`，写入被拦截，但写回阶段照常执行，%rsp 变为 −8 |
| 越界读 / 跨越内存末尾的写 | 读返回 0，写被静默丢弃 |
| 取指越过内存末尾 | `STAT=ADR` |
| `addq` / `subq` 有符号溢出 | `OF=1`；`andq` / `xorq` 总是令 `OF=0` |
| 6 种 `cmovXX` × 3 种大小关系 | 与条件码真值表逐一比对 |

## 实现概览

`cpu.py` 中每条指令都依次经过六个阶段，每个阶段只读写上一阶段产生的信号。下表与 CS:APP 图 4.18–4.21 一一对应：

| 阶段 | 产生的信号 | 关键逻辑 |
|---|---|---|
| 取指 `fetch` | icode, ifun, rA, rB, valC, valP | 先检查 icode/ifun 是否合法（每类指令允许的最大 ifun 不同），再按 `need_reg` / `need_valC` 计算指令长度 |
| 译码 `decode` | srcA, srcB, valA, valB | `pushq/popq/call/ret` 隐式以 %rsp 为源 |
| 执行 `execute` | valE, Cnd, CC | 只有 OPq 设置条件码；用 Python 大整数先算出精确结果，再截断为 64 位，两者不同即为溢出 |
| 访存 `memory_stage` | valM | 写：rmmovq/pushq 写 valA，call 写 valP；读：pop/ret 以 valA 为地址 |
| 写回 `write_back` | dstE, dstM | 先写 valE 再写 valM，`popq %rsp` 自然得到内存值 |
| 更新 PC `update_pc` | PC | call→valC，jXX→Cnd ? valC : valP，ret→valM，其余→valP |

## 分析工具 `y86.py`

这些工具通过继承 `Y86Simulator` 并在六个阶段前后插桩来记录信号，**完全复用被评测的实现**，不改变 `cpu.py` 的输出。

```bash
python y86.py trace  test/asum.yo                 # 逐周期日志：每步改动了哪些寄存器 / 内存 / 条件码
python y86.py stages test/asum.yo -s 13           # 第 13 步的六阶段数据通路，每行都是“公式 = 实际值”
python y86.py flow   test/abs-asum-jmp.yo         # 控制流：调用树、各跳转点的跳/不跳次数、循环次数、时间线
python y86.py html   test/*.yo -o viz/            # 为每个程序生成一个可离线打开的交互式网页
```

`stages` 的输出示例：

```
 第 2 步  PC=0x00a  call main  [控制转移]
  取指 Fetch        icode:ifun ← M1[PC] = M1[0xa] = 8:0
                    valC ← M8[PC+1] = 0x38
                    valP ← PC + 9 = 0x13
  译码 Decode       valB ← R[%rsp] = 0x200
  执行 Execute      valE ← valB + (−8) = 0x200 − 8 = 0x1f8
  访存 Memory       M8[valE = 0x1f8] ← valP = 0x13
  写回 Write back   R[%rsp] ← valE = 0x1f8
  更新 PC           PC ← valC = 0x38
```

交互式网页（`viz/*.html`）由单个文件组成，不依赖网络：

- 左侧是程序清单，用色条标出每行的执行次数（热度），点击某一行会跳到下一次执行它的那一步
- 中间是六阶段卡片，每一步都会按 F→D→E→M→W→PC 的顺序依次点亮
- 右侧是寄存器（本步写入的会高亮，悬停可看原值）、条件码、栈（◀ 指向 %rsp），以及可点击的控制流时间线
- 顶部时间轴上用小刻度标出 call、ret 和回跳的位置
- 快捷键：`←` `→` 单步，`空格` 自动播放，`Home` / `End` 跳到首尾
