"""
从 Massive 拉 30 分钟K线，只保留美股常规交易时段，合成 4 小时K线（TradingView 口径）：
    第 1 根 09:30-13:30，第 2 根 13:30-16:00（每天 2 根）
用法: python fetch_massive_4h.py --tickers AAPL,MSFT --start 2021-12-10 --out data/universe_4h
"""
import argparse, os, time
import pandas as pd, requests

def fetch_30m(t, start, end):
    url = f"https://api.massive.com/v2/aggs/ticker/{t}/range/30/minute/{start}/{end}"
    params, rows = {"adjusted": "true", "limit": 50000, "sort": "asc"}, []
    while url:
        r = requests.get(url, params=params, headers={"Authorization": "Bearer " + os.environ.get("MASSIVE_API_KEY", "proxy")}, timeout=60)
        if r.status_code == 429:
            time.sleep(15); continue
        r.raise_for_status(); j = r.json()
        rows += j.get("results", []); url, params = j.get("next_url"), None
    d = pd.DataFrame(rows)
    d["ts"] = pd.to_datetime(d.t, unit="ms", utc=True).dt.tz_convert("America/New_York")
    return d.rename(columns=dict(o="open", h="high", l="low", c="close", v="volume"))

def to_4h(d):
    tm = d.ts.dt.hour * 60 + d.ts.dt.minute
    d = d[(tm >= 570) & (tm < 960)].copy()                       # 09:30-16:00
    d["date"] = d.ts.dt.date
    d["seg"] = (tm[d.index] >= 810).astype(int)                  # 13:30 分界
    g = d.groupby(["date", "seg"])
    b = pd.DataFrame({"open": g.open.first(), "high": g.high.max(), "low": g.low.min(),
                      "close": g.close.last(), "volume": g.volume.sum()}).reset_index()
    b["datetime"] = pd.to_datetime(b.date.astype(str)) + pd.to_timedelta(b.seg.map({0: "13:30:00", 1: "16:00:00"}))
    return b[["datetime", "open", "high", "low", "close", "volume"]]

if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--tickers", required=True); ap.add_argument("--start", default="2021-12-10")
    ap.add_argument("--end", default=pd.Timestamp.today().strftime("%Y-%m-%d")); ap.add_argument("--out", default="data/universe_4h")
    a = ap.parse_args(); os.makedirs(a.out, exist_ok=True)
    for t in a.tickers.split(","):
        try:
            to_4h(fetch_30m(t, a.start, a.end)).to_csv(f"{a.out}/{t}.csv", index=False); print(t, "ok", flush=True)
        except Exception as e:
            print(t, "FAIL", e, flush=True)
