#!/usr/bin/env python3
# test_pdo_csv_final.py 出厂PDO、DC同步，打印当前状态
import pysoem
import time

IFACE = "eno0"
ENC_PER_REV = 131072
RPM_SET = 100
SPEED_COUNT = int(RPM_SET / 60 * ENC_PER_REV)
CYCLE_TIME = 0.01
SYNC0_NS = 10000000

def main():
    master = pysoem.Master()
    master.open(IFACE)

    if master.config_init() == 0:
        print("❌ 没有找到EtherCAT从站")
        master.close()
        return

    slave = master.slaves[0]
    print(f"✅ 找到从站：name={slave.name}, vendor_id={slave.man}, product_id={slave.id}")

    slave.sdo_write(0x6060, 0, bytes([9]))
    act_mode = int.from_bytes(slave.sdo_read(0x6061,0), 'little')
    print(f"设置CSV模式9，实际模式={act_mode}")

    master.output_len = 6
    master.input_len = 2

    slave.dc_sync(True, SYNC0_NS)
    master.config_dc()

    master.state = pysoem.OP_STATE
    master.write_state()
    actual_state = master.state_check(pysoem.OP_STATE, 5000)
    print(f"请求OP，最终实际状态: {actual_state}")

    if actual_state != pysoem.OP_STATE:
        print("❌ 无法进入OP，卡在非OP状态")
        master.close()
        return

    print("✅ 成功进入OP状态，周期PDO开始")

    def pdo_send(ctrl_word, target_vel):
        buf = bytearray()
        buf.extend(ctrl_word.to_bytes(2, 'little'))
        buf.extend(target_vel.to_bytes(4, 'little', signed=True))
        master.output = buf
        master.run()
        status = int.from_bytes(master.input, 'little')
        return status

    status = pdo_send(0x80, 0)
    print("复位 0x80 | status =", hex(status))
    time.sleep(0.2)

    status = pdo_send(0x06, 0)
    print("0x06 | status =", hex(status))
    time.sleep(0.2)

    status = pdo_send(0x07, 0)
    print("0x07 | status =", hex(status))
    time.sleep(0.2)

    status = pdo_send(0x0F, 0)
    print("0x0F | status =", hex(status))
    time.sleep(0.3)

    if status & (1 << 2):
        print("✅ Operation Enabled！")
    else:
        print("⚠️  未进入Operation Enabled")

    print(f"正转 {RPM_SET} rpm")
    t0 = time.time()
    while time.time() - t0 < 3.0:
        pdo_send(0x0F, SPEED_COUNT)
        time.sleep(CYCLE_TIME)

    print(f"反转 {-RPM_SET} rpm")
    t0 = time.time()
    while time.time() - t0 < 3.0:
        pdo_send(0x0F, -SPEED_COUNT)
        time.sleep(CYCLE_TIME)

    print("停止")
    t0 = time.time()
    while time.time() - t0 < 0.5:
        pdo_send(0x0F, 0)
        time.sleep(CYCLE_TIME)

    pdo_send(0x07, 0)
    time.sleep(0.3)

    master.state = pysoem.INIT_STATE
    master.write_state()
    master.close()
    print("✅ 测试完成")

if __name__ == "__main__":
    main()
