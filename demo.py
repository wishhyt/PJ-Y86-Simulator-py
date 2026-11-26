"""Summarize the simulator trace for test/abs-asum-jmp.yo."""

import json
import sys

CONTROL_FLOW = {
    0x00A: "call main",
    0x013: "halt",
    0x04C: "call absSum",
    0x055: "ret (main)",
    0x06E: "jmp test",
    0x085: "jle pos",
    0x096: "jne loop",
    0x09F: "ret (absSum)",
}


def main():
    trace = json.load(sys.stdin)
    print(f'{"Step":>4}  {"PC":>5}  {"Next":>5}  {"Instruction":<14}  {"%rsi":>4}  {"ZF":>2}')
    pc = 0
    for step, state in enumerate(trace, 1):
        if pc in CONTROL_FLOW:
            print(
                f'{step:4}  {pc:#05x}  {state["PC"]:#05x}  '
                f'{CONTROL_FLOW[pc]:<14}  {state["REG"]["rsi"]:4}  {state["CC"]["ZF"]:2}'
            )
        pc = state["PC"]

    final = trace[-1]
    print(f'\nFinal %rax = {final["REG"]["rax"]:#x}, %rsp = {final["REG"]["rsp"]:#x}, STAT = {final["STAT"]}')


if __name__ == "__main__":
    main()
