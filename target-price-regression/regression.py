"""
股票价格 vs 投行目标价 —— 技术面多元线性回归 + 显著性检验
==========================================================

用法
----
    # 1) 用你自己的数据（推荐）
    python regression.py --csv data.csv --horizon 20

    # 2) 没有数据时，用内置的模拟数据跑通流程（结果仅演示，不代表真实市场）
    python regression.py --demo

CSV 列（日频，一行一天）
------------------------
必需:  date, open, high, low, close, volume, target_price
可选:  news_sentiment   当日新闻情绪分 (-1 ~ 1，可用 FinBERT / 新闻 API 打分后取均值)
       news_count       当日新闻条数
       search_volume    搜索热度 (Google Trends / 百度指数，周频可前向填充为日频)
       market_close     大盘指数收盘价 (如 SPY / 沪深300)，用于控制市场 beta
       n_analysts       覆盖分析师数量
       target_high, target_low   目标价最高/最低 (用于计算分歧度)

缺失的可选列会自动跳过对应变量。
"""

from __future__ import annotations

import argparse
import sys
import warnings
from pathlib import Path

import numpy as np
import pandas as pd
import statsmodels.api as sm
from statsmodels.stats.diagnostic import het_breuschpagan
from statsmodels.stats.outliers_influence import variance_inflation_factor
from statsmodels.stats.stattools import durbin_watson, jarque_bera
from statsmodels.tsa.stattools import adfuller, coint

ALPHA = 0.05
warnings.filterwarnings("ignore", category=FutureWarning)


# ----------------------------------------------------------------------------
# 技术指标
# ----------------------------------------------------------------------------
def rsi(close: pd.Series, n: int = 14) -> pd.Series:
    """Wilder RSI，0~100。>70 超买，<30 超卖。"""
    d = close.diff()
    up = d.clip(lower=0).ewm(alpha=1 / n, adjust=False, min_periods=n).mean()
    dn = (-d.clip(upper=0)).ewm(alpha=1 / n, adjust=False, min_periods=n).mean()
    return 100 - 100 / (1 + up / dn)


def williams_r(high, low, close, n: int = 14) -> pd.Series:
    """Williams %R，-100~0。>-20 超买，<-80 超卖。"""
    hh = high.rolling(n).max()
    ll = low.rolling(n).min()
    return -100 * (hh - close) / (hh - ll)


def atr(high, low, close, n: int = 14) -> pd.Series:
    pc = close.shift(1)
    tr = pd.concat([high - low, (high - pc).abs(), (low - pc).abs()], axis=1).max(axis=1)
    return tr.ewm(alpha=1 / n, adjust=False, min_periods=n).mean()


def fvg_absorption_distance(df: pd.DataFrame, atr_s: pd.Series, max_age: int = 60) -> pd.DataFrame:
    """
    FVG（Fair Value Gap，公允价值缺口）吸收距离。

    三根 K 线形态：
      看涨 FVG : low[i]  > high[i-2]  -> 缺口区间 [high[i-2], low[i]]  (在价格下方，潜在支撑)
      看跌 FVG : high[i] < low[i-2]   -> 缺口区间 [high[i], low[i-2]]  (在价格上方，潜在压力)

    "吸收"(mitigation)：之后价格回到缺口内即视为部分吸收，完全穿越则缺口被填平并移除。

    输出（均以 ATR 归一化，便于跨股票比较）：
      fvg_dist      : 收盘价到"最近一个未被吸收 FVG 中点"的有符号距离
                      >0 表示最近缺口在下方（看涨缺口未回补，价格有回落去吸收的引力）
                      <0 表示最近缺口在上方
      fvg_bull_dist : 到最近未吸收看涨 FVG 上沿的距离（无则 NaN -> 用中位数填充）
      fvg_bear_dist : 到最近未吸收看跌 FVG 下沿的距离
      fvg_open_n    : 当前未吸收 FVG 的数量
    """
    h, l, c = df["high"].values, df["low"].values, df["close"].values
    a = atr_s.values
    n = len(df)
    open_gaps: list[dict] = []  # {type, top, bot, born}
    out = np.full((n, 4), np.nan)

    for i in range(n):
        # 1) 先用当日 K 线去吸收已有缺口
        keep = []
        for g in open_gaps:
            if i - g["born"] > max_age:
                continue
            if g["type"] == "bull":
                if l[i] <= g["bot"]:          # 完全穿越 -> 填平
                    continue
                if l[i] < g["top"]:           # 部分吸收 -> 缺口上沿下移
                    g["top"] = l[i]
            else:
                if h[i] >= g["top"]:
                    continue
                if h[i] > g["bot"]:
                    g["bot"] = h[i]
            keep.append(g)
        open_gaps = keep

        # 2) 识别今天新形成的缺口
        if i >= 2:
            if l[i] > h[i - 2]:
                open_gaps.append(dict(type="bull", top=l[i], bot=h[i - 2], born=i))
            elif h[i] < l[i - 2]:
                open_gaps.append(dict(type="bear", top=l[i - 2], bot=h[i], born=i))

        # 3) 计算距离
        if not np.isfinite(a[i]) or a[i] == 0:
            continue
        out[i, 3] = len(open_gaps)
        if open_gaps:
            mids = np.array([(g["top"] + g["bot"]) / 2 for g in open_gaps])
            j = np.argmin(np.abs(c[i] - mids))
            out[i, 0] = (c[i] - mids[j]) / a[i]
        bulls = [c[i] - g["top"] for g in open_gaps if g["type"] == "bull"]
        bears = [g["bot"] - c[i] for g in open_gaps if g["type"] == "bear"]
        if bulls:
            out[i, 1] = min(bulls, key=abs) / a[i]
        if bears:
            out[i, 2] = min(bears, key=abs) / a[i]

    return pd.DataFrame(out, index=df.index,
                        columns=["fvg_dist", "fvg_bull_dist", "fvg_bear_dist", "fvg_open_n"])


# ----------------------------------------------------------------------------
# 特征工程
# ----------------------------------------------------------------------------
def build_features(df: pd.DataFrame, horizon: int) -> pd.DataFrame:
    df = df.copy()
    c = df["close"]
    a = atr(df["high"], df["low"], c)

    # --- 用户指定的核心变量 ---
    df["target_price"] = df["target_price"].ffill()
    df["upside"] = np.log(df["target_price"] / c)                 # 目标价隐含涨幅 (log)
    df["rsi"] = rsi(c)
    df["williams_r"] = williams_r(df["high"], df["low"], c)
    fvg = fvg_absorption_distance(df, a)
    df = df.join(fvg)
    df["fvg_dist"] = df["fvg_dist"].fillna(0)                     # 无缺口 -> 0
    df["log_volume"] = np.log(df["volume"].replace(0, np.nan))
    df["abn_volume"] = df["log_volume"] - df["log_volume"].rolling(20).mean().shift(1)  # 异常成交量

    if "news_sentiment" in df:
        df["news_sentiment"] = df["news_sentiment"].fillna(0)
        df["news_sent_5d"] = df["news_sentiment"].rolling(5, min_periods=1).mean()
    if "news_count" in df:
        df["log_news_count"] = np.log1p(df["news_count"].fillna(0))

    # --- 额外有道理的变量 ---
    if "search_volume" in df:
        sv = df["search_volume"].ffill().replace(0, np.nan)
        # 异常搜索量 ASVI (Da, Engelberg & Gao 2011): ln(SV) - ln(过去 8 周中位数)
        df["asvi"] = np.log(sv) - np.log(sv.rolling(40, min_periods=10).median().shift(1))
    # 目标价修正动量：过去 20 日目标价变化（分析师上调/下调）
    df["target_rev_20d"] = np.log(df["target_price"] / df["target_price"].shift(20))
    # 动量 & 波动率
    df["mom_20d"] = np.log(c / c.shift(20))
    df["vol_20d"] = np.log(c).diff().rolling(20).std() * np.sqrt(252)
    # 距 52 周高点（锚定效应，George & Hwang 2004）
    df["dist_52w_high"] = np.log(c / c.rolling(252, min_periods=60).max())
    # MACD 柱
    ema12, ema26 = c.ewm(span=12).mean(), c.ewm(span=26).mean()
    macd = ema12 - ema26
    df["macd_hist_atr"] = (macd - macd.ewm(span=9).mean()) / a
    if "market_close" in df:
        df["mkt_ret_20d"] = np.log(df["market_close"] / df["market_close"].shift(20))
        df["fwd_mkt_ret"] = np.log(df["market_close"].shift(-horizon) / df["market_close"])
    if "n_analysts" in df:
        df["n_analysts"] = df["n_analysts"].ffill()
    if "rating_score" in df:
        df["rating_score"] = df["rating_score"].ffill()
    if {"target_high", "target_low"} <= set(df.columns):
        df["target_dispersion"] = (df["target_high"] - df["target_low"]) / df["target_price"]

    # --- 被解释变量 ---
    df["fwd_ret"] = np.log(c.shift(-horizon) / c)                 # 未来 h 日对数收益
    return df


CORE = ["upside", "news_sentiment", "news_sent_5d", "log_news_count", "fvg_dist",
        "rsi", "williams_r", "abn_volume"]
EXTRA = ["asvi", "target_rev_20d", "mom_20d", "vol_20d", "dist_52w_high",
         "macd_hist_atr", "mkt_ret_20d", "n_analysts", "target_dispersion", "rating_score"]

LABELS = {
    "const": "截距",
    "target_price": "投行目标价",
    "upside": "目标价隐含涨幅 ln(TP/P)",
    "news_sentiment": "新闻情绪(当日)",
    "news_sent_5d": "新闻情绪(5日均)",
    "log_news_count": "新闻条数 ln(1+n)",
    "fvg_dist": "FVG 吸收距离 (ATR)",
    "rsi": "RSI(14)",
    "williams_r": "Williams %R(14)",
    "abn_volume": "异常成交量",
    "log_volume": "ln(成交量)",
    "asvi": "异常搜索量 ASVI",
    "target_rev_20d": "目标价20日修正",
    "mom_20d": "20日动量",
    "vol_20d": "20日年化波动率",
    "dist_52w_high": "距52周高点",
    "macd_hist_atr": "MACD 柱(ATR)",
    "mkt_ret_20d": "大盘20日收益",
    "n_analysts": "分析师覆盖数",
    "target_dispersion": "目标价分歧度",
    "rating_score": "一致评级分(1卖~5强买)",
}


# ----------------------------------------------------------------------------
# 回归 & 检验
# ----------------------------------------------------------------------------
def drop_degenerate(cols: list[str], d: pd.DataFrame) -> list[str]:
    """去掉方差为 0 的列（否则与截距完全共线，矩阵奇异）。"""
    bad = [c for c in cols if d[c].std() < 1e-12]
    if bad:
        print(f"[提示] 以下变量在样本内没有变化，已剔除: {bad}")
    return [c for c in cols if c not in bad]


def fit_ols(y: pd.Series, X: pd.DataFrame, hac_lags: int):
    X = sm.add_constant(X)
    model = sm.OLS(y, X)
    return model.fit(cov_type="HAC", cov_kwds={"maxlags": hac_lags}), model.fit()


def vif_table(X: pd.DataFrame) -> pd.Series:
    Xc = sm.add_constant(X)
    return pd.Series([variance_inflation_factor(Xc.values, i) for i in range(1, Xc.shape[1])],
                     index=X.columns)


def coef_table(res, vif: pd.Series | None = None) -> pd.DataFrame:
    t = pd.DataFrame({
        "系数": res.params,
        "HAC标准误": res.bse,
        "t值": res.tvalues,
        "p值": res.pvalues,
    })
    ci = res.conf_int()
    t["95%CI下"], t["95%CI上"] = ci[0], ci[1]
    t["显著(5%)"] = np.where(t["p值"] < ALPHA, "是 ***" if False else "是", "否")
    t.loc[t["p值"] < 0.01, "显著(5%)"] = "是 ***"
    t.loc[(t["p值"] >= 0.01) & (t["p值"] < 0.05), "显著(5%)"] = "是 **"
    t.loc[(t["p值"] >= 0.05) & (t["p值"] < 0.10), "显著(5%)"] = "否 (10%边缘 *)"
    if vif is not None:
        t["VIF"] = vif
    t.index = [LABELS.get(i, i) for i in t.index]
    return t


def diagnostics(res_hac, res_ols) -> dict:
    resid = res_ols.resid
    bp = het_breuschpagan(resid, res_ols.model.exog)
    jb = jarque_bera(resid)
    adf_resid = adfuller(resid.dropna(), autolag="AIC")
    return {
        "样本量 N": int(res_ols.nobs),
        "R²": res_ols.rsquared,
        "调整 R²": res_ols.rsquared_adj,
        "整体 F/Wald 检验 (HAC) p值": float(res_hac.f_pvalue),
        "残差标准差 σ̂(误差项)": float(np.sqrt(res_ols.scale)),
        "残差均值": float(resid.mean()),
        "Durbin-Watson (≈2 无自相关)": durbin_watson(resid),
        "Breusch-Pagan 异方差 p值": bp[1],
        "Jarque-Bera 正态性 p值": jb[1],
        "残差 ADF 平稳性 p值": adf_resid[1],
        "AIC": res_ols.aic,
        "BIC": res_ols.bic,
    }


def print_block(title: str):
    print("\n" + "=" * 90 + f"\n{title}\n" + "=" * 90)


def run(df: pd.DataFrame, horizon: int, outdir: Path):
    outdir.mkdir(parents=True, exist_ok=True)
    df = build_features(df, horizon)
    pd.set_option("display.width", 200)
    pd.set_option("display.float_format", lambda v: f"{v:,.4f}")

    core = [v for v in CORE if v in df and df[v].notna().sum() > 30]
    extra = [v for v in EXTRA if v in df and df[v].notna().sum() > 30]
    report = {}

    # ------------------------------------------------------------------
    # 模型 A：价格水平 ~ 目标价 + 技术面（用户原始设定）
    # ------------------------------------------------------------------
    print_block("模型 A｜价格水平回归： Price_t = β0 + β1·TargetPrice_t + β·技术面 + ε_t")
    xa = ["target_price"] + [v for v in core if v != "upside"] + ["log_volume"]
    xa = list(dict.fromkeys([v for v in xa if v != "abn_volume"]))
    dA = df[["close"] + xa].dropna()
    xa = drop_degenerate(xa, dA)
    resA, olsA = fit_ols(dA["close"], dA[xa], hac_lags=10)
    tabA = coef_table(resA, vif_table(dA[xa]))
    diagA = diagnostics(resA, olsA)
    print(tabA.to_string())
    print(pd.Series(diagA).to_string())

    # 伪回归检查：价格和目标价都是非平稳 I(1) 序列
    adf_p = adfuller(dA["close"], autolag="AIC")[1]
    adf_t = adfuller(dA["target_price"], autolag="AIC")[1]
    eg_p = coint(dA["close"], dA["target_price"])[1]
    print(f"\n[伪回归检查] ADF 价格 p={adf_p:.3f}, ADF 目标价 p={adf_t:.3f} (p>0.05 = 非平稳)")
    print(f"[协整检验] Engle-Granger 价格~目标价 p={eg_p:.3f} "
          f"-> {'存在协整，水平回归有意义' if eg_p < ALPHA else '不协整，水平回归的高R²/显著性可能是伪回归，请以模型B为准'}")
    diagA.update({"ADF 价格 p": adf_p, "ADF 目标价 p": adf_t, "Engle-Granger 协整 p": eg_p})

    # ------------------------------------------------------------------
    # 模型 B：未来收益 ~ 目标价隐含涨幅 + 技术面（平稳、可用于预测）
    # ------------------------------------------------------------------
    print_block(f"模型 B｜预测回归： r(t→t+{horizon}) = β0 + β1·ln(TP/P)_t + β·技术面 + ε_t   [Newey-West HAC, lags={horizon}]")
    xb = core
    dB = df[["fwd_ret"] + xb].dropna()
    xb = drop_degenerate(xb, dB)
    resB, olsB = fit_ols(dB["fwd_ret"], dB[xb], hac_lags=horizon)
    tabB = coef_table(resB, vif_table(dB[xb]))
    diagB = diagnostics(resB, olsB)
    print(tabB.to_string())
    print(pd.Series(diagB).to_string())

    # ------------------------------------------------------------------
    # 模型 C：模型 B + 额外变量（搜索量、修正动量、52周高点等）
    # ------------------------------------------------------------------
    print_block("模型 C｜扩展预测回归：模型 B + 搜索热度 / 目标价修正 / 动量 / 波动率 / 52周高点 / MACD / 大盘")
    xc = core + extra
    dC = df[["fwd_ret"] + xc].dropna()
    xc = drop_degenerate(xc, dC)
    resC, olsC = fit_ols(dC["fwd_ret"], dC[xc], hac_lags=horizon)
    tabC = coef_table(resC, vif_table(dC[xc]))
    diagC = diagnostics(resC, olsC)
    print(tabC.to_string())
    print(pd.Series(diagC).to_string())

    # 联合显著性检验
    print_block("联合显著性 (Wald, HAC)")
    joint = {}
    tech = [v for v in ["rsi", "williams_r", "fvg_dist", "abn_volume"] if v in xc]
    news = [v for v in ["news_sentiment", "news_sent_5d", "log_news_count"] if v in xc]
    for name, vars_ in [("技术面块 (RSI, %R, FVG, 成交量)", tech),
                        ("新闻块", news),
                        ("额外变量块", [v for v in extra if v in xc])]:
        if not vars_:
            continue
        w = resC.wald_test(" = 0, ".join(vars_) + " = 0", scalar=True)
        joint[name] = float(w.pvalue)
        print(f"{name:<32s} p = {w.pvalue:.4f}  -> {'联合显著' if w.pvalue < ALPHA else '联合不显著'}")

    # 样本外检验：前 70% 训练，后 30% 测试
    print_block("样本外检验 (前70%训练 / 后30%测试)")
    cut = int(len(dC) * 0.7)
    tr, te = dC.iloc[:cut], dC.iloc[cut:]
    m = sm.OLS(tr["fwd_ret"], sm.add_constant(tr[xc])).fit()
    pred = m.predict(sm.add_constant(te[xc], has_constant="add"))
    ss_res = ((te["fwd_ret"] - pred) ** 2).sum()
    ss_hist = ((te["fwd_ret"] - tr["fwd_ret"].mean()) ** 2).sum()
    oos_r2 = 1 - ss_res / ss_hist
    hit = (np.sign(pred) == np.sign(te["fwd_ret"])).mean()
    print(f"样本外 R² (Campbell-Thompson) = {oos_r2:.4f}   方向命中率 = {hit:.2%}")

    # 保存
    with pd.ExcelWriter(outdir / "regression_results.xlsx") as xw:
        tabA.to_excel(xw, sheet_name="A_价格水平")
        tabB.to_excel(xw, sheet_name="B_预测核心")
        tabC.to_excel(xw, sheet_name="C_预测扩展")
        pd.DataFrame({"A": pd.Series(diagA), "B": pd.Series(diagB), "C": pd.Series(diagC)}) \
            .to_excel(xw, sheet_name="诊断")
        pd.Series(joint, name="Wald p").to_excel(xw, sheet_name="联合检验")
        df.to_excel(xw, sheet_name="特征数据")
    plot(df, dA, olsA, dC, olsC, horizon, outdir)
    print(f"\n结果已保存到 {outdir}/regression_results.xlsx 和 {outdir}/diagnostics.png")


def plot(df, dA, olsA, dC, olsC, horizon, outdir):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from scipy import stats

    for f in ["Noto Sans CJK SC", "WenQuanYi Zen Hei", "SimHei", "Microsoft YaHei", "PingFang SC"]:
        if f in {x.name for x in matplotlib.font_manager.fontManager.ttflist}:
            plt.rcParams["font.sans-serif"] = [f]
            break
    plt.rcParams["axes.unicode_minus"] = False

    fig, ax = plt.subplots(2, 2, figsize=(14, 9))
    ax[0, 0].plot(df.index, df["close"], label="Price", color="#1f4e79")
    ax[0, 0].plot(df.index, df["target_price"], label="Target price", color="#c55a11")
    ax[0, 0].plot(dA.index, olsA.fittedvalues, label="Model A fitted", color="#7f7f7f", ls="--")
    ax[0, 0].set_title("Price vs analyst target (Model A)")
    ax[0, 0].legend()

    ax[0, 1].scatter(olsC.fittedvalues, dC["fwd_ret"], s=6, alpha=.5, color="#1f4e79")
    lim = [dC["fwd_ret"].min(), dC["fwd_ret"].max()]
    ax[0, 1].plot(lim, lim, color="#c55a11", lw=1)
    ax[0, 1].set_title(f"Model C: fitted vs actual {horizon}d forward return")
    ax[0, 1].set_xlabel("fitted")
    ax[0, 1].set_ylabel("actual")

    ax[1, 0].plot(dC.index, olsC.resid, lw=.7, color="#1f4e79")
    ax[1, 0].axhline(0, color="k", lw=.5)
    ax[1, 0].set_title("Model C residuals (error term)")

    stats.probplot(olsC.resid, dist="norm", plot=ax[1, 1])
    ax[1, 1].set_title("Residual Q-Q plot")
    fig.tight_layout()
    fig.savefig(outdir / "diagnostics.png", dpi=130)


# ----------------------------------------------------------------------------
# 模拟数据（仅用于演示流程）
# ----------------------------------------------------------------------------
def make_demo(n: int = 750, seed: int = 7) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range("2024-01-02", periods=n)
    mkt = 100 * np.exp(np.cumsum(rng.normal(0.0003, 0.010, n)))
    mret = np.diff(np.log(mkt), prepend=np.log(mkt[0]))

    news = np.clip(rng.normal(0, 0.35, n) * (rng.random(n) < 0.4), -1, 1)
    news_cnt = rng.poisson(3 + 6 * np.abs(news))
    search = 50 * np.exp(np.cumsum(rng.normal(0, 0.03, n)) + 0.8 * np.abs(news))

    p = np.empty(n); p[0] = 50.0
    tp = np.empty(n); tp[0] = 58.0
    for t in range(1, n):
        upside = np.log(tp[t - 1] / p[t - 1])
        # 真实数据生成过程：目标价牵引 + 新闻 + 大盘 + 噪声
        r = 0.0002 + 0.004 * upside + 0.006 * news[t - 1] + 1.1 * mret[t] + rng.normal(0, 0.015)
        p[t] = p[t - 1] * np.exp(r)
        # 分析师偶尔跳跃式修正目标价，跟随价格+情绪
        if rng.random() < 0.04:
            tp[t] = p[t] * (1.12 + 0.1 * news[t] + rng.normal(0, 0.05))
        else:
            tp[t] = tp[t - 1]
    close = p
    rng_hl = np.abs(rng.normal(0, 0.012, n)) * close
    open_ = close * np.exp(rng.normal(0, 0.006, n))
    high = np.maximum(open_, close) + rng_hl
    low = np.minimum(open_, close) - rng_hl
    vol = np.exp(rng.normal(14, 0.3, n) + 0.6 * np.abs(news))
    return pd.DataFrame({
        "date": dates, "open": open_, "high": high, "low": low, "close": close,
        "volume": vol.round(), "target_price": tp,
        "target_high": tp * (1.25 + 0.1 * rng.random(n)), "target_low": tp * (0.8 - 0.1 * rng.random(n)),
        "n_analysts": 18 + rng.integers(-2, 3, n),
        "news_sentiment": news, "news_count": news_cnt,
        "search_volume": search, "market_close": mkt,
    })


def load_csv(path: str) -> pd.DataFrame:
    df = pd.read_csv(path)
    df.columns = [c.strip().lower() for c in df.columns]
    need = {"date", "open", "high", "low", "close", "volume", "target_price"}
    miss = need - set(df.columns)
    if miss:
        sys.exit(f"CSV 缺少必需列: {sorted(miss)}")
    return df


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--csv", help="输入 CSV 路径")
    ap.add_argument("--demo", action="store_true", help="使用模拟数据演示")
    ap.add_argument("--horizon", type=int, default=20, help="预测未来多少个交易日收益 (默认 20)")
    ap.add_argument("--out", default="output", help="输出目录")
    a = ap.parse_args()
    if not a.csv and not a.demo:
        ap.error("请提供 --csv 或 --demo")
    df = make_demo() if a.demo else load_csv(a.csv)
    if a.demo:
        print("⚠️  当前使用模拟数据，仅演示方法，结论不代表任何真实股票。")
    df["date"] = pd.to_datetime(df["date"])
    df = df.sort_values("date").set_index("date")
    run(df, a.horizon, Path(a.out))


if __name__ == "__main__":
    main()
