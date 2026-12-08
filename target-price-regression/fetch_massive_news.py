"""
从 Massive（原 Polygon.io）拉取个股新闻，按日汇总成 news_sentiment / news_count，并合并进行情 CSV。

API Key 从环境变量 MASSIVE_API_KEY 读取（在云环境里由代理自动注入，可设为任意占位值）。

用法：
    python fetch_massive_news.py --ticker AAPL --start 2023-01-01 --merge data_US_AAPL.csv
"""

from __future__ import annotations

import argparse
import os
import time

import pandas as pd
import requests

BASE = "https://api.massive.com"
SENT = {"positive": 1.0, "neutral": 0.0, "negative": -1.0}


def fetch_news(ticker: str, start: str, end: str | None) -> pd.DataFrame:
    key = os.environ.get("MASSIVE_API_KEY", "proxy-injected")
    params = {"ticker": ticker, "published_utc.gte": start, "limit": 1000, "order": "asc", "sort": "published_utc"}
    if end:
        params["published_utc.lte"] = end
    url, rows = f"{BASE}/v2/reference/news", []
    while url:
        r = requests.get(url, params=params, headers={"Authorization": f"Bearer {key}"}, timeout=30)
        if r.status_code == 429:
            time.sleep(15)
            continue
        r.raise_for_status()
        j = r.json()
        for a in j.get("results", []):
            s = [SENT.get(i.get("sentiment")) for i in a.get("insights", []) if i.get("ticker") == ticker]
            s = [x for x in s if x is not None]
            rows.append(dict(published=a["published_utc"], title=a.get("title"),
                             sentiment=s[0] if s else None, n_tickers=len(a.get("tickers", []))))
        url, params = j.get("next_url"), None
    return pd.DataFrame(rows)


def daily(news: pd.DataFrame) -> pd.DataFrame:
    # 美东 16:00 收盘后的新闻算到下一个交易日，避免前视
    t = pd.to_datetime(news["published"], utc=True).dt.tz_convert("America/New_York")
    news["date"] = (t + pd.Timedelta(hours=8)).dt.normalize().dt.tz_localize(None)
    g = news.groupby("date")
    return pd.DataFrame({"news_sentiment": g["sentiment"].mean(), "news_count": g.size()})


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--ticker", required=True)
    ap.add_argument("--start", default="2023-01-01")
    ap.add_argument("--end", default=None)
    ap.add_argument("--merge", help="要合并进去的行情 CSV（fetch_moomoo.py 的输出）")
    ap.add_argument("--out", default=None)
    a = ap.parse_args()

    news = fetch_news(a.ticker, a.start, a.end)
    print(f"新闻 {len(news)} 条，其中带情绪标签 {news['sentiment'].notna().sum() if len(news) else 0} 条")
    d = daily(news) if len(news) else pd.DataFrame(columns=["news_sentiment", "news_count"])
    news.to_csv(f"news_{a.ticker}_raw.csv", index=False)

    if a.merge:
        px = pd.read_csv(a.merge, parse_dates=["date"]).set_index("date")
        px = px.drop(columns=[c for c in d.columns if c in px], errors="ignore")
        # 非交易日的新闻滚到下一个交易日
        d.index = px.index[px.index.searchsorted(d.index).clip(max=len(px) - 1)]
        d = d.groupby(level=0).agg({"news_sentiment": "mean", "news_count": "sum"})
        out = px.join(d)
        out["news_count"] = out["news_count"].fillna(0)
        path = a.out or a.merge.replace(".csv", "_with_news.csv")
        out.to_csv(path)
        print(f"已合并保存到 {path}")
    else:
        d.to_csv(a.out or f"news_{a.ticker}_daily.csv")


if __name__ == "__main__":
    main()
