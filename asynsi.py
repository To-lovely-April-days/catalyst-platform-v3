# analyze_miss.py
# 用法：python analyze_miss.py event.log
import re
import sys

if len(sys.argv) < 2:
    print("用法: python analyze_miss.py event.log")
    sys.exit(1)

with open(sys.argv[1], 'r', encoding='utf-8', errors='ignore') as f:
    lines = f.readlines()

# 解析 SUMRY 行
sumry_pattern = re.compile(
    r'\+(\d+)ms\] SUMRY\s+batch=(\d+)\s+raw=(\d+)\s+afterFilter=(\d+).*cmdSent=(\d+)'
)

batches = []
for line in lines:
    m = sumry_pattern.search(line)
    if m:
        batches.append({
            't': int(m.group(1)),
            'batch': int(m.group(2)),
            'raw': int(m.group(3)),
            'after': int(m.group(4)),
            'cmd': int(m.group(5))
        })

print(f"总批次数: {len(batches)}")

# === 层 2 嫌疑：raw=0 但是周围批次有命中（说明附近有物料但这批没识别）===
print("\n=== 层 2 嫌疑：可能 GPU 没识别到的物料 ===")
print("（条件：本批 raw=0，但前后 5 批有 raw>0 → 物料可能跨批漏）")
for i in range(2, len(batches) - 2):
    if batches[i]['raw'] == 0:
        nearby = [batches[j]['raw'] for j in range(i-2, i+3) if j != i]
        if any(r > 0 for r in nearby):
            print(f"  batch={batches[i]['batch']} t=+{batches[i]['t']}ms  "
                  f"周围批次 raw: {nearby}")

# === 层 3 嫌疑：raw>0 但 afterFilter=0 ===
print("\n=== 层 3 嫌疑：被 5x5 过滤掉了 ===")
filtered_out = [b for b in batches if b['raw'] > 0 and b['after'] == 0]
print(f"  共 {len(filtered_out)} 个批次")
for b in filtered_out[:20]:
    print(f"  batch={b['batch']} t=+{b['t']}ms  raw={b['raw']} → afterFilter=0 (全部被过滤)")

# === 层 3 警告：过滤掉了大部分 ===
print("\n=== 层 3 警告：过滤掉了 50% 以上 ===")
heavily_filtered = [b for b in batches
                    if b['raw'] > 0 and b['after'] > 0
                    and b['after'] < b['raw'] * 0.5]
print(f"  共 {len(heavily_filtered)} 个批次")
for b in heavily_filtered[:10]:
    pct = b['after'] * 100 // b['raw']
    print(f"  batch={b['batch']} t=+{b['t']}ms  raw={b['raw']} → after={b['after']} ({pct}%)")

# === 层 4 嫌疑：发了命令但小目标 ===
small_fires = [b for b in batches if 0 < b['after'] <= 15]
print(f"\n=== 层 4 嫌疑：小目标（after <= 15）共 {len(small_fires)} 批 ===")
print(f"  这种小目标的吹气覆盖可能不够，建议开 fa_ctl 膨胀")

# === 解析 FIRE/FIREC 时机问题 ===
late_pattern = re.compile(r'FIREC.*\[LATE!\]')
late_count = sum(1 for line in lines if late_pattern.search(line))
firec_count = sum(1 for line in lines if 'FIREC' in line)
if firec_count > 0:
    pct = late_count * 100 / firec_count
    print(f"\n=== 层 4 时机：[LATE!] {late_count}/{firec_count} ({pct:.1f}%) ===")
    if pct > 5:
        print(f"  ⚠ 超过 5%，建议增大 g_totalDelay")

# === 总结 ===
total_classified = sum(1 for b in batches if b['raw'] > 0)
total_fired = sum(b['cmd'] for b in batches)
print(f"\n=== 总结 ===")
print(f"  GPU 识别到目标的批次: {total_classified}")
print(f"  实际发出的 FIRE 命令: {total_fired}")
print(f"  从 GPU → 发命令的转化率: {total_fired*100/max(total_classified,1):.1f}%")