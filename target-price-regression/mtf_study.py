"""
多周期组合：日线定方向 + 4 小时线找入场

入场规则:
    日线条件（只用"前一个已收盘交易日"的日线数据，避免前视）:
        - 收盘价在 200 日均线上方
        - 日线 RSI(14) 低于某阈值（回调中）
    4 小时触发: 4H RSI(14) < 30 且 4H Williams %R(14) < -80（同一只股票 10 根 4H 内只算第一次）
    在触发的 4H K 线收盘价买入，持有 1/3/5/10/20 个交易日

对照组:
    基准 1: 任意一根 4H 收盘买入
    基准 2: 只满足日线条件、不等 4H 信号，任意一根 4H 收盘买入 —— 用来判断 4H 触发本身有没有增加价值

用法: python mtf_study.py --daily data/universe --h4 data/universe_4h
"""

from __future__ import annotations

import argparse
import glob
import os

import numpy as np
import pandas as pd
import statsmodels.api as sm

from regression import rsi, williams_r

H = [1, 3, 5, 10, 20]
K = 2  # 每天 2 根 4H


def daily_ctx(path):
    d = pd.read_csv(path, parse_dates=["date"]).set_index("date").sort_index()
    d = d[~d.index.duplicated()]
    ctx = pd.DataFrame({
        "d_rsi": rsi(d["close"]),
        "d_wr": williams_r(d["high"], d["low"], d["close"]),
        "d_above200": d["close"] > d["close"].rolling(200).mean(),
        "d_has200": d["close"].rolling(200).count() == 200,
    })
    return ctx.shift(1)  # 前一个已收盘交易日


def h4(path):
    d = pd.read_csv(path, parse_dates=["datetime"]).set_index("datetime").sort_index()
    d["rsi"] = rsi(d["close"])
    d["wr"] = williams_r(d["high"], d["low"], d["close"])
    for h in H:
        d[f"r{h}"] = d["close"].shift(-h * K) / d["close"] - 1
    d["day"] = d.index.normalize()
    return d


def stats(rows, base=None):
    out = {"N": len(rows), "日期数": rows["day"].nunique()}
    for h in H:
        x = rows[f"r{h}"].dropna()
        out[f"{h}日胜率"] = (x > 0).mean()
        out[f"{h}日均值"] = x.mean()
        out[f"{h}日中位数"] = x.median()
    if base is not None:  # 胜率相对基准的显著性（按日期聚类）
        for h in [5, 20]:
            s = rows.dropna(subset=[f"r{h}"])
            y = (s[f"r{h}"] > 0).astype(float) - base[h]
            if len(s) > 5:
                r = sm.OLS(y.values, np.ones(len(y))).fit(cov_type="cluster",
                                                          cov_kwds={"groups": s["day"].factorize()[0]})
                out[f"p({h}日)"] = r.pvalues[0]
    return out


def fmt(df):
    f = df.copy()
    for c in f.columns:
        if "胜率" in c or "均值" in c or "中位数" in c:
            f[c] = f[c].map(lambda v: f"{v:.1%}" if pd.notna(v) else "")
        elif c.startswith("p("):
            f[c] = f[c].map(lambda v: f"{v:.3f}" if pd.notna(v) else "")
        elif c in ("N", "日期数"):
            f[c] = f[c].astype(int)
    return f.to_string()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--daily", default="data/universe")
    ap.add_argument("--h4", default="data/universe_4h")
    ap.add_argument("--exclude", default="SPY,QQQ")
    a = ap.parse_args()
    excl = set(a.exclude.split(","))

    spy_ctx = daily_ctx(f"{a.daily}/SPY.csv")
    allbars, events = [], []
    for p in sorted(glob.glob(f"{a.h4}/*.csv")):
        t = os.path.basename(p)[:-4]
        if t in excl or not os.path.exists(f"{a.daily}/{t}.csv"):
            continue
        b = h4(p)
        b = b.join(daily_ctx(f"{a.daily}/{t}.csv"), on="day")
        b = b.join(spy_ctx[["d_rsi"]].rename(columns={"d_rsi": "spy_d_rsi"}), on="day")
        b["ticker"] = t
        b = b[b["d_has200"] == True]
        sig = (b["rsi"] < 30) & (b["wr"] < -80)
        last, keep = -99, []
        for i in np.where(sig.values)[0]:
            if i - last > 5 * K:
                keep.append(i)
            last = i
        b["sig"] = False
        b.iloc[keep, b.columns.get_loc("sig")] = True
        allbars.append(b.dropna(subset=["r20"]))
    A = pd.concat(allbars)
    S = A[A["sig"]]
    pd.set_option("display.width", 250)

    base = {h: (A[f"r{h}"] > 0).mean() for h in [5, 20]}
    print(f"样本: {A['ticker'].nunique()} 只股票, 4H K 线 {len(A):,} 根, {A['day'].min().date()} ~ {A['day'].max().date()}"
          f"（前 200 个交易日用于计算 200 日线，已剔除）")
    print(f"4H 触发信号: {len(S)} 次\n")

    up = A["d_above200"] == True
    rows, rows_ctrl = {}, {}
    rows["基准: 任意 4H 买入"] = stats(A)
    rows["只用 4H 信号(不加日线条件)"] = stats(S, base)
    combos = [("日线200上方", up),
              ("日线200上方 + 日RSI<50", up & (A["d_rsi"] < 50)),
              ("日线200上方 + 日RSI<45", up & (A["d_rsi"] < 45)),
              ("日线200上方 + 日RSI<40", up & (A["d_rsi"] < 40)),
              ("日线200上方 + 日%R<-80", up & (A["d_wr"] < -80)),
              ("日线200上方 + SPY日RSI<40", up & (A["spy_d_rsi"] < 40)),
              ("日线200下方", ~up),
              ("日线200下方 + 日RSI<30", ~up & (A["d_rsi"] < 30))]
    for name, m in combos:
        rows[f"[组合] {name} + 4H信号"] = stats(A[m & A["sig"]], base)
        rows_ctrl[f"[对照] {name}，不等4H信号"] = stats(A[m], base)

    cols = ["N", "日期数", "1日胜率", "3日胜率", "5日胜率", "5日均值", "p(5日)", "10日胜率", "20日胜率", "20日均值", "p(20日)"]
    print("=" * 130 + "\n组合信号 vs 基准（胜率显著性：相对任意 4H 买入，按日期聚类）\n" + "=" * 130)
    print(fmt(pd.DataFrame(rows).T[cols]))
    print("\n" + "=" * 130 + "\n对照组：只满足日线条件、不等 4H 信号（判断 4H 触发是否有额外价值）\n" + "=" * 130)
    print(fmt(pd.DataFrame(rows_ctrl).T[cols]))

    # 稳定性：前后两段
    print("\n" + "=" * 130 + "\n稳定性：前半段 vs 后半段\n" + "=" * 130)
    mid = A["day"].quantile(0.5)
    rows = {}
    for name, m in [("只用 4H 信号", A["sig"]),
                    ("日线200上方 + 4H信号", up & A["sig"]),
                    ("日线200上方 + 日RSI<45 + 4H信号", up & (A["d_rsi"] < 45) & A["sig"])]:
        for lab, per in [("前半段", A["day"] < mid), ("后半段", A["day"] >= mid)]:
            rows[f"{name} | {lab}"] = stats(A[m & per])
    print(f"分界日期 {mid.date()}")
    print(fmt(pd.DataFrame(rows).T[["N", "日期数", "5日胜率", "5日均值", "20日胜率", "20日均值"]]))

    best = A[up & (A["d_rsi"] < 45) & A["sig"]]
    best[["ticker", "day", "close", "rsi", "wr", "d_rsi"] + [f"r{h}" for h in H]].to_csv("mtf_events.csv")
    print("\n组合信号明细（日线200上方 + 日RSI<45 + 4H信号）已保存 mtf_events.csv")


if __name__ == "__main__":
    main()
