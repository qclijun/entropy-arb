"""Deflated Sharpe Ratio（Bailey & López de Prado 2014），只用标准库。
用法: python -I dsr.py N_trials x1 x2 ...   （x 为日收益序列）
shortcut: 跨试验 SR 方差用零假设下估计量方差 1/(T-1) 代替（没有逐试验 SR 序列）；有逐试验结果后改用实测方差。"""
import math, statistics, sys

ND = statistics.NormalDist()
EULER = 0.5772156649

def moments(x):
    m, s = statistics.fmean(x), statistics.pstdev(x)
    z = [(v - m) / s for v in x]
    return m / s, statistics.fmean(v ** 3 for v in z), statistics.fmean(v ** 4 for v in z)

def psr(sr, sr0, t, skew, kurt):
    return ND.cdf((sr - sr0) * math.sqrt(t - 1) / math.sqrt(1 - skew * sr + (kurt - 1) / 4 * sr * sr))

def sr0(n, t):
    if n <= 1:
        return 0.0
    v = 1 / (t - 1)
    return math.sqrt(v) * ((1 - EULER) * ND.inv_cdf(1 - 1 / n) + EULER * ND.inv_cdf(1 - 1 / (n * math.e)))

def dsr(x, n):
    sr, skew, kurt = moments(x)
    return sr, sr0(n, len(x)), psr(sr, sr0(n, len(x)), len(x), skew, kurt)

# 自检：N=1 时 DSR 退化为 PSR(0)；正态、SR=0 时 PSR = 0.5；N 越大门槛越高
assert sr0(1, 50) == 0.0 and abs(psr(0, 0, 50, 0, 3) - 0.5) < 1e-12
assert sr0(10, 50) < sr0(1000, 50)

if __name__ == "__main__":
    n, xs = int(sys.argv[1]), [float(v) for v in sys.argv[2:]]
    sr, s0, p = dsr(xs, n)
    print(f"T={len(xs)} N={n}  日 SR={sr:.3f}  SR0={s0:.3f}  DSR={p:.3f}")
