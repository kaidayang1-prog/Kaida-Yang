"""
从本机 Moomoo / Futu OpenD 拉取：日线行情 + 投行目标价历史，输出 regression.py 可用的 CSV。

前提：本机已运行并登录 OpenD（默认 127.0.0.1:11111），且 pip install moomoo-api（或 futu-api）

用法：
    python fetch_moomoo.py --code US.AAPL --start 2023-01-01 --market-code US.SPY --out data_AAPL.csv

目标价历史怎么拼：
    get_research_rating_summary 按机构列出覆盖的券商；再对每家机构取评级详情，
    得到它历次 (推荐日期, 评级, 目标价)。每个交易日取每家机构"过去 365 天内最近一次"
    的目标价，求均值/最高/最低/机构数 —— 这和 Bloomberg/IBES 的一致目标价口径相同。
"""

from __future__ import annotations

import argparse
import time

import numpy as np
import pandas as pd
try:  # moomoo-api（pip install moomoo-api）与 futu-api 接口完全相同，优先用 moomoo
    import moomoo as sdk
    from moomoo import RET_OK, AuType, KLType, OpenQuoteContext
except ImportError:
    import futu as sdk
    from futu import RET_OK, AuType, KLType, OpenQuoteContext

RATING_SCORE = {"STRONG_BUY": 5, "BUY": 4, "HOLD": 3, "UNDERPERFORM": 2, "SELL": 1}


def fetch_kline(ctx, code, start, end) -> pd.DataFrame:
    frames, key = [], None
    while True:
        ret, data, key = ctx.request_history_kline(code, start=start, end=end, ktype=KLType.K_DAY,
                                                   autype=AuType.QFQ, max_count=1000, page_req_key=key)
        if ret != RET_OK:
            raise RuntimeError(f"K线获取失败 {code}: {data}")
        frames.append(data)
        if key is None:
            break
    df = pd.concat(frames)
    df["date"] = pd.to_datetime(df["time_key"]).dt.normalize()
    return df.set_index("date")[["open", "high", "low", "close", "volume"]]


def _log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


_last_call = [0.0]
_MIN_INTERVAL = 1.1  # 研报接口限频：每 30 秒最多 30 次


def _throttled(call, key, retries=4):
    """全局限速 + 遇到"频率太高"时等 31 秒重试。"""
    for attempt in range(retries + 1):
        wait = _MIN_INTERVAL - (time.time() - _last_call[0])
        if wait > 0:
            time.sleep(wait)
        _last_call[0] = time.time()
        ret, res = call(key)
        if ret != RET_OK and "频率" in str(res) and attempt < retries:
            _log(f"  触发限频，等待 31 秒后重试（第 {attempt + 1} 次）")
            time.sleep(31)
            continue
        return ret, res
    return ret, res


def _pages(call, list_getter, what, max_pages=30):
    """通用翻页：遇到 next_key 为 -1/空、重复、空页或超过 max_pages 都停止，防止死循环。"""
    rows, key, seen = [], None, set()
    for page in range(max_pages):
        ret, res = _throttled(call, key)
        if ret != RET_OK:
            raise RuntimeError(res)
        got = list_getter(res) or []
        rows += got
        key = res.get("next_key", "-1")
        if not got or key in (None, "", "-1") or key in seen:
            break
        seen.add(key)
        time.sleep(0.6)  # 研报接口有频率限制
    return rows


def _to_date(it):
    d = it.get("recommendation_date_str")
    if d:
        return pd.to_datetime(d, errors="coerce")
    d = it.get("recommendation_date")
    if d:
        d = float(d)
        return pd.to_datetime(d / 1000 if d > 1e11 else d, unit="s", errors="coerce")
    return pd.NaT


def fetch_target_history(ctx, code) -> pd.DataFrame:
    """返回每条机构评级记录: date, institution, rating, target_price"""
    _log("开始拉取机构评级汇总 ...")
    try:
        summary = _pages(lambda k: ctx.get_research_rating_summary(code, num=20, next_key=k),
                         lambda r: r.get("inst_rating_summary_list"), "汇总")
    except RuntimeError as e:
        raise SystemExit(f"评级汇总获取失败: {e}  (检查账户是否有该市场行情/研报权限)")
    _log(f"共 {len(summary)} 家机构，开始逐家拉取历史评级 ...")

    recs = []
    for i, row in enumerate(summary, 1):
        inst = row.get("institution_info", {})
        uid, name = inst.get("institution_uid"), inst.get("institution_name") or inst.get("institution_en_name")
        items = list(row.get("rating_item_list", []))
        if uid:
            try:
                items += _pages(lambda k: ctx.get_research_rating_summary(code, uid=str(uid), num=20, next_key=k),
                                lambda r: r.get("inst_rating_detail", {}).get("rating_item_list"), name)
            except RuntimeError as e:
                _log(f"  {name}: 历史详情获取失败（{e}），只用汇总里的记录")
            time.sleep(0.6)
        n0 = len(recs)
        for it in items:
            tp = it.get("target_price")
            if tp and tp > 0:
                recs.append(dict(date=_to_date(it), institution=name, rating=it.get("rating"), target_price=float(tp)))
        _log(f"  [{i}/{len(summary)}] {name}: {len(recs) - n0} 条")
    df = pd.DataFrame(recs, columns=["date", "institution", "rating", "target_price"])
    df = df.dropna(subset=["date"]).drop_duplicates()
    return df.sort_values("date")


def daily_consensus(recs: pd.DataFrame, dates: pd.DatetimeIndex, window_days=365) -> pd.DataFrame:
    out = []
    for d in dates:
        live = recs[(recs["date"] <= d) & (recs["date"] > d - pd.Timedelta(days=window_days))]
        last = live.sort_values("date").groupby("institution").tail(1)
        if last.empty:
            out.append([np.nan] * 5)
            continue
        tp = last["target_price"]
        score = last["rating"].map(RATING_SCORE).mean()
        out.append([tp.mean(), tp.max(), tp.min(), len(last), score])
    return pd.DataFrame(out, index=dates,
                        columns=["target_price", "target_high", "target_low", "n_analysts", "rating_score"])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--code", required=True, help="如 US.AAPL / HK.00700 / SH.600519")
    ap.add_argument("--start", default="2023-01-01")
    ap.add_argument("--end", default=pd.Timestamp.today().strftime("%Y-%m-%d"))
    ap.add_argument("--market-code", default="US.SPY", help="大盘基准，如 US.SPY / HK.800000 / SH.000300")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=11111)
    ap.add_argument("--out", default=None)
    a = ap.parse_args()

    if not hasattr(OpenQuoteContext, "get_research_rating_summary"):
        raise SystemExit(f"当前 {sdk.__name__} SDK 版本 {getattr(sdk, '__version__', '?')} 太旧，没有研报接口。\n"
                         "请运行: pip3 install --upgrade moomoo-api   并把 OpenD 升级到最新版后重试。")
    ctx = OpenQuoteContext(host=a.host, port=a.port)
    try:
        _log("拉取K线 ...")
        px = fetch_kline(ctx, a.code, a.start, a.end)
        mkt = fetch_kline(ctx, a.market_code, a.start, a.end)["close"].rename("market_close")
        recs = fetch_target_history(ctx, a.code)
        ret, cons = ctx.get_research_analyst_consensus(a.code)
    finally:
        ctx.close()

    print(f"K线 {len(px)} 天；评级记录 {len(recs)} 条，机构 {recs['institution'].nunique() if len(recs) else 0} 家")
    if ret == RET_OK:
        print(f"当前一致预期：平均目标价 {cons.get('average')}，最高 {cons.get('highest')}，最低 {cons.get('lowest')}，"
              f"覆盖 {cons.get('total')} 家，评级 {cons.get('rating')}")
    if len(recs):
        print(f"最早评级记录日期：{recs['date'].min().date()}")

    df = px.join(mkt).join(daily_consensus(recs, px.index))
    df.index.name = "date"
    out = a.out or f"data_{a.code.replace('.', '_')}.csv"
    df.to_csv(out)
    recs.to_csv(out.replace(".csv", "_ratings_raw.csv"), index=False)
    print(f"已保存 {out}（以及原始评级记录 {out.replace('.csv', '_ratings_raw.csv')}）")


if __name__ == "__main__":
    main()
