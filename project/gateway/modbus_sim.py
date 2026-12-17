#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""模拟 Modbus TCP 从机 —— 只用于学习/验收, 不是产品的一部分

真实产线里这个角色是 PLC / 传感器 / 变频器, 由现场设备担当。
本脚本让没有硬件的人也能把整条链路跑通:
    寄存器 0  温度 x10   (25.5 -> 85.5 度来回缓慢变化, 好触发报警/停机)
    寄存器 1  压力 x10   (4.2 kPa 附近小幅波动)
    寄存器 10 控制输出   (网关写: 0=正常 1=报警 2=停机, 这里只打印出来)

用法:  python3 modbus_sim.py [端口, 默认 5020] [单元号, 默认 255]
"""
import math
import sys
import threading
import time

from pymodbus.datastore import ModbusSequentialDataBlock, ModbusSlaveContext, ModbusServerContext
from pymodbus.server.sync import StartTcpServer

UNIT = int(sys.argv[2]) if len(sys.argv) > 2 else 255
REG_TEMP, REG_PRESS, REG_CTRL = 0, 1, 10


def main():
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 5020
    block = ModbusSequentialDataBlock(0, [0] * 32)
    slave = ModbusSlaveContext(hr=block, zero_mode=True)
    context = ModbusServerContext(slaves={UNIT: slave}, single=False)

    def driver():
        """后台线程: 模拟传感器读数变化, 并观察网关写下来的控制字"""
        t = 0.0
        last_ctrl = None
        while True:
            # 温度: 25.5 -> 85.5 度, 一个来回约 95 秒, 好让验收时能看到报警和停机
            temp = 25.5 + 60.0 * (0.5 - 0.5 * math.cos(t / 15.0))
            press = 4.2 + 0.5 * math.sin(t / 7.0)
            block.setValues(REG_TEMP, [int(round(temp * 10)), int(round(press * 10))])
            ctrl = block.getValues(REG_CTRL, 1)[0]
            if ctrl != last_ctrl:
                name = {0: "正常", 1: "报警", 2: "停机"}.get(ctrl, str(ctrl))
                print("[控制字] 网关写入 reg10 = %d (%s)  <- %s"
                      % (ctrl, name, time.strftime("%H:%M:%S")), flush=True)
                last_ctrl = ctrl
            t += 1.0
            time.sleep(1.0)

    th = threading.Thread(target=driver, daemon=True)
    th.start()
    print("模拟从机启动: 0.0.0.0:%d  unit=%d" % (port, UNIT), flush=True)
    print("  寄存器0=温度x10  寄存器1=压力x10  寄存器10=控制输出", flush=True)
    StartTcpServer(context=context, address=("0.0.0.0", port))


if __name__ == "__main__":
    main()
