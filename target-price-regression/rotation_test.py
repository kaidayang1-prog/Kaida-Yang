"""
QQQ 高时间框架大跌之前，防御性板块是否先跌（资金从防御股流向科技股）？—— t 检验

防御篮子: XLP(必需消费) + XLU(公用事业) + XLV(医疗) 等权
大跌事件: QQQ 从前高回撤 >= dd_th（默认 10%）的每一段下跌，事件日 = 这段下跌之前的高点日
检验指标（事件日之前 W 个交易日）:
    1) 防御篮子收益
    2) 防御篮子 - QQQ 的相对收益（<0 = 防御跑输科技 = 资金从防御流向科技）
    3) 防御篮子 - SPY
对照组: 所有不靠近大跌高点的、互不重叠的 W 日窗口
检验: Welch 两样本 t 检验（事件前窗口 vs 对照窗口）+ 单样本 t 检验（事件前窗口均值是否 ≠ 0）
补充: 周线连续回归 —— 过去 4 周防御相对收益能否预测未来 4/8 周 QQQ 收益（Newey-West）

用法: python rotation_test.py --dir data/universe --dd 0.10
"""

from __future__ import annotations

import argparse

import numpy as np
import pandas as pd
import statsmodels.api as sm
from scipy import stats

DEF = ["XLP", "XLU", "XLV"]


def load(d, t):
    return pd.read_csv(f"{d}/{t}.csv", parse_dates=["date"]).set_index("date")["close"].rename(t)


def drawdown_events(px: pd.Series, th: float):
    """找出所有回撤 >= th 的下跌段，返回 (高点日, 低点日, 回撤幅度)"""
    ev, peak_i, trough_i, in_dd = [], 0, 0, False
    v = px.values
    for i in range(1, len(v)):
        if v[i] > v[peak_i] and not in_dd:
            peak_i = i
        if not in_dd and v[i] <= v[peak_i] * (1 - th):
            in_dd, trough_i = True, i
        if in_dd:
            if v[i] < v[trough_i]:
                trough_i = i
            if v[i] > v[peak_i]:  # 收复前高 = 这段结束
                ev.append((px.index[peak_i], px.index[trough_i], v[trough_i] / v[peak_i] - 1))
                in_dd, peak_i = False, i
    if in_dd:
        ev.append((px.index[peak_i], px.index[trough_i], v[trough_i] / v[peak_i] - 1))
    return ev


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", default="data/universe")
    ap.add_argument("--dd", type=float, default=0.10)
    a = ap.parse_args()

    px = pd.concat([load(a.dir, t) for t in DEF + ["QQQ", "SPY", "XLK"]], axis=1, sort=True).dropna()
    ret = np.log(px).diff()
    ret["DEF"] = ret[DEF].mean(axis=1)
    cum = ret.cumsum().fillna(0)

    ev = drawdown_events(px["QQQ"], a.dd)
    print(f"样本 {px.index[0].date()} ~ {px.index[-1].date()}，QQQ 回撤 >= {a.dd:.0%} 的大跌 {len(ev)} 次：")
    for p, t, dd in ev:
        print(f"  高点 {p.date()} → 低点 {t.date()}  回撤 {dd:.1%}")
    print("（注：样本从 2021-12 开始，2021-11 的 QQQ 高点不在样本内，2022 年第一段下跌从样本内高点算起）")

    idx = px.index
    peaks = [idx.get_loc(p) for p, _, _ in ev]
    for W in [20, 40]:
        print("\n" + "=" * 95 + f"\n事件前 {W} 个交易日 vs 正常时期（对数收益）\n" + "=" * 95)
        rows = []
        for i in peaks:
            if i - W < 0:
                continue
            s = cum.iloc[i] - cum.iloc[i - W]
            rows.append({"高点日": idx[i].date(), "防御篮子": s["DEF"], "QQQ": s["QQQ"],
                         "防御-QQQ": s["DEF"] - s["QQQ"], "防御-SPY": s["DEF"] - s["SPY"],
                         "XLP-XLK": s["XLP"] - s["XLK"]})
        E = pd.DataFrame(rows)
        # 对照：不与任何事件前窗口/下跌段重叠的、互不重叠的 W 日窗口
        bad = np.zeros(len(idx), bool)
        for (p, t, _), i in zip(ev, peaks):
            bad[max(0, i - W):idx.get_loc(t) + 1] = True
        ctrl = []
        for j in range(W, len(idx), W):
            if not bad[j - W:j + 1].any():
                s = cum.iloc[j] - cum.iloc[j - W]
                ctrl.append({"防御篮子": s["DEF"], "防御-QQQ": s["DEF"] - s["QQQ"],
                             "防御-SPY": s["DEF"] - s["SPY"], "XLP-XLK": s["XLP"] - s["XLK"]})
        C = pd.DataFrame(ctrl)
        print(E.to_string(index=False, float_format=lambda v: f"{v:+.2%}"))
        print(f"\n事件 {len(E)} 个，对照窗口 {len(C)} 个")
        out = []
        for col in ["防御篮子", "防御-QQQ", "防御-SPY", "XLP-XLK"]:
            t2, p2 = stats.ttest_ind(E[col], C[col], equal_var=False)
            t1, p1 = stats.ttest_1samp(E[col], 0)
            out.append([col, E[col].mean(), C[col].mean(), t2, p2, p1, (E[col] < 0).mean()])
        T = pd.DataFrame(out, columns=["指标", "事件前均值", "正常时期均值", "Welch t", "p(vs正常)", "p(均值≠0)", "事件前<0的比例"])
        for c in ["事件前均值", "正常时期均值", "事件前<0的比例"]:
            T[c] = T[c].map(lambda v: f"{v:+.2%}" if "比例" not in c else f"{v:.0%}")
        print(T.to_string(index=False, float_format=lambda v: f"{v:.3f}"))

    # 连续版本：周线回归
    print("\n" + "=" * 95 + "\n补充：周线回归  QQQ 未来 k 周收益 = a + b × 过去 4 周(防御-QQQ)相对收益   [Newey-West]\n" + "=" * 95)
    wk = cum.resample("W-FRI").last()
    x = (wk["DEF"] - wk["QQQ"]).diff(4)
    for k in [4, 8, 13]:
        y = wk["QQQ"].shift(-k) - wk["QQQ"]
        d = pd.concat([y.rename("y"), x.rename("x")], axis=1).dropna()
        r = sm.OLS(d["y"], sm.add_constant(d["x"])).fit(cov_type="HAC", cov_kwds={"maxlags": k})
        print(f"未来 {k:>2} 周: b = {r.params['x']:+.3f}  t = {r.tvalues['x']:+.2f}  p = {r.pvalues['x']:.3f}  R² = {r.rsquared:.3f}  N = {len(d)}")
    print("b < 0 且显著 → 防御跑输科技（资金流向科技）之后 QQQ 更容易下跌")


if __name__ == "__main__":
    main()
