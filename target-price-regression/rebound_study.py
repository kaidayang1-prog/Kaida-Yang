"""
RSI + Williams %R 重叠超卖 → 日线反弹信号：事件研究

信号定义（可用参数修改）:
    RSI(14) < rsi_th  且  Williams %R(14) < wr_th   （两者同时进入超卖区 = "重叠"）
    同一只股票 5 个交易日内连续触发只算第一次（一个"事件"）

问题 1：信号出现后反弹的概率？
    以信号日收盘价买入，统计未来 1/3/5/10/20 日收益为正的比例、平均收益，并和"任意一天买入"的基准比较。
问题 2：没反弹、继续向下探底时，什么信号可以确认底部？
    - 探底：信号后 10 日内跌破信号日最低价
    - 测试的确认信号：底背离、双指标走出超卖、收盘站上前一日高点、放量、锤子线、趋势(200日线)、大盘共振

用法:
    python rebound_study.py --dir data/universe --rsi 30 --wr -80
"""

from __future__ import annotations

import argparse
import glob
import os

import numpy as np
import pandas as pd

from regression import rsi, williams_r

H = [1, 3, 5, 10, 20]   # 以"交易日"为单位；4 小时线时自动换算成 K 线根数
K = 1                   # 每天几根 K 线（日线 1，4 小时线 2）


def load(path):
    d = pd.read_csv(path)
    tcol = "datetime" if "datetime" in d else "date"
    d["date"] = pd.to_datetime(d[tcol])
    d = d.set_index("date").sort_index()
    d = d[~d.index.duplicated()]
    d["rsi"] = rsi(d["close"])
    d["wr"] = williams_r(d["high"], d["low"], d["close"])
    d["sma200"] = d["close"].rolling(200 * K).mean()   # 等价于日线 200 日均线
    d["vol_ratio"] = d["volume"] / d["volume"].rolling(20 * K).mean().shift(K)
    body = (d["close"] - d["open"]).abs()
    lower = d[["open", "close"]].min(axis=1) - d["low"]
    rng = (d["high"] - d["low"]).replace(0, np.nan)
    d["hammer"] = (lower >= 2 * body) & ((d["close"] - d["low"]) / rng >= 0.6)
    for h in H:
        d[f"r{h}"] = d["close"].shift(-h * K) / d["close"] - 1
    return d


def fwd_stats(rows: pd.DataFrame, prefix="r") -> dict:
    out = {"N": len(rows), "日期数": rows["date"].nunique() if "date" in rows else np.nan}
    for h in H:
        x = rows[f"{prefix}{h}"].dropna()
        out[f"{h}日胜率"] = (x > 0).mean()
        out[f"{h}日均值"] = x.mean()
    return out


def fmt(df: pd.DataFrame) -> str:
    f = df.copy()
    for c in f.columns:
        if "胜率" in c or "均值" in c or "概率" in c:
            f[c] = f[c].map(lambda v: f"{v:.1%}" if pd.notna(v) else "")
    return f.to_string()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", default="data/universe")
    ap.add_argument("--rsi", type=float, default=30)
    ap.add_argument("--wr", type=float, default=-80)
    ap.add_argument("--exclude", default="SPY,QQQ", help="不作为个股样本的代码")
    ap.add_argument("--bars-per-day", type=int, default=1, help="日线 1，4 小时线 2")
    a = ap.parse_args()
    global K
    K = a.bars_per_day

    data = {os.path.basename(p)[:-4]: load(p) for p in sorted(glob.glob(f"{a.dir}/*.csv"))}
    spy = data.get("SPY")
    excl = set(a.exclude.split(","))

    events, base = [], []
    for t, d in data.items():
        if t in excl:
            continue
        sig = (d["rsi"] < a.rsi) & (d["wr"] < a.wr)
        last = -99
        idx = d.index
        for i in np.where(sig.values)[0]:
            if i - last <= 5 * K:
                last = i
                continue
            last = i
            if i + 20 * K >= len(d):
                continue
            row = d.iloc[i]
            e = {"ticker": t, "date": idx[i], **{f"r{h}": row[f"r{h}"] for h in H},
                 "rsi": row["rsi"], "wr": row["wr"],
                 "above200": row["close"] > row["sma200"] if pd.notna(row["sma200"]) else np.nan,
                 "vol_spike": row["vol_ratio"] > 1.5, "hammer": bool(row["hammer"]),
                 "spy_oversold": bool(spy is not None and idx[i] in spy.index and spy.loc[idx[i], "rsi"] < 35)}
            fut = d.iloc[i + 1:i + 1 + 10 * K]
            e["探底"] = fut["low"].min() < row["low"]
            e["最大回撤10日"] = fut["low"].min() / row["close"] - 1
            e["最大反弹10日"] = fut["high"].max() / row["close"] - 1

            # 确认信号 1：双指标走出超卖（RSI>rsi_th 且 %R>wr_th），10 日内第一次
            ex = fut[(fut["rsi"] > a.rsi) & (fut["wr"] > a.wr)]
            if len(ex):
                j = idx.get_loc(ex.index[0])
                if j + 20 * K < len(d):
                    for h in H:
                        e[f"exit_r{h}"] = d["close"].iloc[j + h * K] / d["close"].iloc[j] - 1
                    e["exit_lag"] = j - i
            # 确认信号 2：5 日内收盘站上前一日最高价
            for k in range(i + 1, min(i + 1 + 5 * K, len(d) - 20 * K)):
                if d["close"].iloc[k] > d["high"].iloc[k - 1]:
                    for h in H:
                        e[f"conf_r{h}"] = d["close"].iloc[k + h * K] / d["close"].iloc[k] - 1
                    break
            # 确认信号 3：探底时的底背离——15 日内收盘创新低，但 RSI 高于信号日（且 %R 仍超卖）
            fut15 = d.iloc[i + 1:i + 1 + 15 * K]
            newlow = fut15[fut15["close"] < row["close"]]
            if len(newlow):
                k = idx.get_loc(newlow.index[0])
                div = d["rsi"].iloc[k] > row["rsi"] + 2
                e["新低_背离"] = bool(div)
                if k + 20 * K < len(d):
                    for h in H:
                        e[f"nl_r{h}"] = d["close"].iloc[k + h * K] / d["close"].iloc[k] - 1
            events.append(e)
        b = d[[f"r{h}" for h in H]].dropna().copy()
        b["date"] = b.index
        base.append(b)

    ev = pd.DataFrame(events)
    bs = pd.concat(base)
    pd.set_option("display.width", 220)

    print(f"样本：{len(data) - len(excl & set(data))} 只股票，{bs.index.min().date()} ~ {bs.index.max().date()}")
    print(f"K线：{'4小时' if K == 2 else '日线' if K == 1 else f'每天{K}根'}；收益持有期均以交易日计")
    print(f"信号：RSI(14) < {a.rsi} 且 Williams %R(14) < {a.wr}；事件 {len(ev)} 个，分布在 {ev['date'].nunique()} 个交易日\n")

    print("=" * 100 + "\n问题 1：信号出现后反弹的概率（信号日收盘买入）\n" + "=" * 100)
    t1 = pd.DataFrame({"任意一天买入(基准)": fwd_stats(bs), "重叠超卖信号": fwd_stats(ev)}).T
    print(fmt(t1))
    print(f"\n信号后 10 日内：跌破信号日最低价（继续探底）的概率 {ev['探底'].mean():.1%}；"
          f"平均最大回撤 {ev['最大回撤10日'].mean():.1%}，平均最大反弹 {ev['最大反弹10日'].mean():.1%}")
    print(f"信号后 10 日内最高价至少反弹 +3% 的概率 {(ev['最大反弹10日'] >= .03).mean():.1%}，+5% 的概率 {(ev['最大反弹10日'] >= .05).mean():.1%}")

    print("\n按年份（检查是否只在某一段行情有效）")
    ev["year"] = ev["date"].dt.year
    print(fmt(ev.groupby("year").apply(lambda g: pd.Series(fwd_stats(g))).loc[:, ["N", "5日胜率", "5日均值", "20日胜率", "20日均值"]]))

    print("\n" + "=" * 100 + "\n过滤条件：哪些情况下反弹更可靠\n" + "=" * 100)
    rows = {}
    for name, m in [("股价在200日线上方", ev["above200"] == True), ("股价在200日线下方", ev["above200"] == False),
                    ("信号日放量(>1.5倍)", ev["vol_spike"]), ("信号日不放量", ~ev["vol_spike"]),
                    ("信号日锤子线", ev["hammer"]), ("大盘同时超卖(SPY RSI<35)", ev["spy_oversold"]),
                    ("个股独立超卖(大盘没超卖)", ~ev["spy_oversold"]), ("极度超卖 RSI<20", ev["rsi"] < 20)]:
        rows[name] = fwd_stats(ev[m])
    print(fmt(pd.DataFrame(rows).T[["N", "日期数", "5日胜率", "5日均值", "10日胜率", "10日均值", "20日胜率", "20日均值"]]))

    print("\n" + "=" * 100 + "\n问题 2：没反弹、继续探底时，用什么确认底部（从确认日收盘买入）\n" + "=" * 100)
    rows = {"原信号日直接买入": fwd_stats(ev)}
    if "exit_r5" in ev:
        x = ev.dropna(subset=["exit_r5"])
        rows["等双指标走出超卖再买"] = fwd_stats(x, "exit_r")
    if "conf_r5" in ev:
        rows["等收盘站上前一日高点再买"] = fwd_stats(ev.dropna(subset=["conf_r5"]), "conf_r")
    if "nl_r5" in ev:
        nl = ev.dropna(subset=["nl_r5"])
        rows["探底创新低·有底背离(RSI抬高)"] = fwd_stats(nl[nl["新低_背离"] == True], "nl_r")
        rows["探底创新低·无背离"] = fwd_stats(nl[nl["新低_背离"] == False], "nl_r")
    print(fmt(pd.DataFrame(rows).T[["N", "5日胜率", "5日均值", "10日胜率", "10日均值", "20日胜率", "20日均值"]]))
    if "exit_lag" in ev:
        print(f"\n走出超卖平均需要 {ev['exit_lag'].mean() / K:.1f} 个交易日；10 日内未走出超卖的事件占 {ev['exit_lag'].isna().mean():.1%}")

    out = f"rebound_events_{'4h' if K == 2 else '1d' if K == 1 else str(K)+'bpd'}_rsi{int(a.rsi)}_wr{int(-a.wr)}.csv"
    ev.to_csv(out, index=False)
    print(f"\n事件明细已保存 {out}")


if __name__ == "__main__":
    main()
