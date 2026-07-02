import importlib
import subprocess
import sys


def ensure_package(pkg):
    """确保包已安装"""
    try:
        __import__(pkg)
        print(f"✅ {pkg} 已安装")
    except ImportError:
        print(f"📦 正在安装 {pkg}...")
        subprocess.check_call([sys.executable, "-m", "pip", "install", pkg, "-q"])
        importlib.invalidate_caches()
        __import__(pkg)
        print(f"✅ {pkg} 安装完成")


# ── 1. 检查依赖 ──
print("=" * 50)
print("步骤 1: 检查依赖")
print("=" * 50)
ensure_package("numpy")

import numpy as np

# ── 2. 生成数据 ──
print("\n" + "=" * 50)
print("步骤 2: 生成数据并写入文件")
print("=" * 50)

data = {
    "temperature": np.random.normal(25, 5, 100).round(1),
    "humidity": np.random.normal(60, 10, 100).round(0),
}
np.savez("/workspace/sensor_data.npz", **data)
print(f"✅ 已生成 100 条传感器模拟数据")
print(f"   温度均值: {data['temperature'].mean():.1f}°C")
print(f"   湿度均值: {data['humidity'].mean():.0f}%")
print(f"   文件: /workspace/sensor_data.npz")

# ── 3. 读取并分析 ──
print("\n" + "=" * 50)
print("步骤 3: 从文件读取并分析")
print("=" * 50)

loaded = np.load("/workspace/sensor_data.npz")
temp = loaded["temperature"]
hum = loaded["humidity"]

print(f"📊 温度统计: min={temp.min():.1f}  max={temp.max():.1f}  std={temp.std():.2f}")
print(f"📊 湿度统计: min={hum.min():.0f}  max={hum.max():.0f}  std={hum.std():.2f}")
print(f"📊 相关系数: {np.corrcoef(temp, hum)[0, 1]:.3f}")

# ── 4. 输出 ──
print("\n" + "=" * 50)
print("步骤 4: 生成报告")
print("=" * 50)

report = f"""
传感器数据分析报告
==================
样本数: {len(temp)}
温度:  {temp.min():.1f} ~ {temp.max():.1f}°C (均值 {temp.mean():.1f}°C)
湿度:  {hum.min():.0f} ~ {hum.max():.0f}% (均值 {hum.mean():.0f}%)
温湿度相关性: {np.corrcoef(temp, hum)[0, 1]:.3f}
"""
print(report)

with open("/workspace/report.txt", "w") as f:
    f.write(report)
print("✅ 报告已保存到 /workspace/report.txt")
print("✅ 演示完成!")
