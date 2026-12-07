"""«Сегодня» v2: сканер премаркет-гэпов по всем акциям Nasdaq и NYSE + свежие заголовки Yahoo.
Причину гэпа не определяем: показываем гэп и все новости по тикеру с закрытия прошлого дня;
гэпы без свежих новостей на сайт не попадают.
Пишет today.json рядом с собой (его встраивает build.py). Нужна переменная SEC_USER_AGENT."""
import json, os, sys, time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo
import requests
import pandas as pd
import yfinance as yf

BASE = Path(__file__).resolve().parent
NY = ZoneInfo("America/New_York")
UA = os.environ.get("SEC_USER_AGENT", "").strip() or sys.exit("Нет SEC_USER_AGENT")
MIN_GAP, MIN_ADV, BATCH = 3.0, 1e6, 200
t0 = time.time()


def log(s):
    print(f"[{time.time() - t0:5.0f} c] {s}", flush=True)


# 1. Список акций (SEC): Nasdaq и NYSE, без варрантов, юнитов, прав и привилегированных
j = requests.get("https://www.sec.gov/files/company_tickers_exchange.json", headers={"User-Agent": UA}, timeout=60).json()
f = {k: i for i, k in enumerate(j["fields"])}
names = {}
for r in j["data"]:
    t = (r[f["ticker"]] or "").upper()
    if r[f["exchange"]] in ("Nasdaq", "NYSE") and t.isalpha() and not (len(t) == 5 and t[-1] in "WUR"):
        names.setdefault(t, r[f["name"]])
tick = sorted(names)
log(f"акций в списке: {len(tick)}")

# 2. Премаркет: последняя цена до 9:30 к закрытию прошлой сессии
rows, day = [], None
for b in range(0, len(tick), BATCH):
    ts = tick[b:b + BATCH]
    d = None
    for attempt in range(3):
        try:
            d = yf.download(ts, period="2d", interval="5m", prepost=True, group_by="ticker",
                            threads=True, progress=False, auto_adjust=False)
            break
        except Exception as e:
            print("  повтор:", str(e)[:120]); time.sleep(15)
    if d is None or d.empty:
        continue
    for t in ts:
        try:
            x = d[t].dropna(subset=["Close"])
        except KeyError:
            continue
        if x.empty:
            continue
        x = x.copy(); x.index = x.index.tz_convert(NY)
        today = x.index[-1].date()
        hm = x.index.hour * 60 + x.index.minute
        prev = x[(x.index.date < today) & (hm >= 570) & (hm < 960)]
        pre = x[(x.index.date == today) & (hm < 570)]
        if prev.empty or pre.empty:
            continue
        pc, pp = float(prev["Close"].iloc[-1]), float(pre["Close"].iloc[-1])
        if pc <= 0:
            continue
        gap = (pp / pc - 1) * 100
        day = max(day, today) if day else today
        if abs(gap) >= MIN_GAP:
            rows.append(dict(t=t, name=names[t], gap=round(gap, 2), price=round(pp, 4), prev=round(pc, 4),
                             bars=len(pre), prev_day=str(prev.index[-1].date())))
    print(f"  {min(b + BATCH, len(tick))}/{len(tick)}", flush=True)
log(f"гэп от {MIN_GAP}%: {len(rows)}")

# 3. Средний дневной оборот за 20 дней
adv = {}
gl = [r["t"] for r in rows]
for b in range(0, len(gl), BATCH):
    try:
        dd = yf.download(gl[b:b + BATCH], period="1mo", interval="1d", group_by="ticker", threads=True,
                         progress=False, auto_adjust=False)
    except Exception as e:
        print("  дневные:", str(e)[:120]); continue
    for t in gl[b:b + BATCH]:
        try:
            x = dd[t].dropna(subset=["Close"]).tail(20)
            if len(x):
                adv[t] = float((x["Close"] * x["Volume"]).mean())
        except Exception:
            pass
rows = [dict(r, adv=round(adv[r["t"]])) for r in rows if adv.get(r["t"], 0) >= MIN_ADV]
log(f"с оборотом от $1M: {len(rows)}")


# 4. Тип бумаги и капитализация; ETF и фонды убираем
def info(t):
    for attempt in range(2):
        try:
            fi = yf.Ticker(t).fast_info
            return fi.get("quoteType") or fi.get("quote_type"), fi.get("marketCap") or fi.get("market_cap")
        except Exception:
            time.sleep(2)
    return None, None


with ThreadPoolExecutor(8) as ex:
    res = dict(zip([r["t"] for r in rows], ex.map(info, [r["t"] for r in rows])))
keep = []
for r in rows:
    qt, cap = res.get(r["t"], (None, None))
    if qt and str(qt).upper() in ("ETF", "MUTUALFUND", "INDEX", "CRYPTOCURRENCY"):
        continue
    r["cap"] = round(cap) if cap else None
    keep.append(r)
rows = keep
log(f"без ETF: {len(rows)}; с капитализацией: {sum(1 for r in rows if r['cap'])}")

# 5. Заголовки Yahoo с закрытия прошлой сессии; гэпы без свежих новостей не берём
pd_ = datetime.fromisoformat(max(r["prev_day"] for r in rows)) if rows else datetime.now(NY)
since = datetime(pd_.year, pd_.month, pd_.day, 16, 0, tzinfo=NY)


def ts_of(c):
    v = c.get("pubDate") or c.get("displayTime") or c.get("providerPublishTime")
    try:
        if isinstance(v, (int, float)):
            return datetime.fromtimestamp(v, timezone.utc)
        return datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except Exception:
        return None


def news(t):
    items = []
    for attempt in range(2):
        try:
            tk = yf.Ticker(t)
            try:
                items = tk.get_news(count=20) or []
            except TypeError:
                items = tk.news or []
            break
        except Exception:
            time.sleep(2)
    out = []
    for it in items:
        c = it.get("content", it)
        title = c.get("title")
        if not title:
            continue
        url = ((c.get("canonicalUrl") or {}).get("url") or (c.get("clickThroughUrl") or {}).get("url")
               or c.get("link"))
        src = (c.get("provider") or {}).get("displayName") or c.get("publisher")
        w = ts_of(c)
        out.append(dict(h=title, s=src, u=url, ts=w.isoformat() if w else None, fresh=bool(w and w >= since)))
    out.sort(key=lambda n: n["ts"] or "", reverse=True)
    return [n for n in out if n["fresh"]][:8]


with ThreadPoolExecutor(8) as ex:
    nw = list(ex.map(news, [r["t"] for r in rows]))
for r, n in zip(rows, nw):
    r["news"] = [{k: v for k, v in x.items() if k != "fresh"} for x in n]
    r.pop("prev_day", None)
n_all = len(rows)
rows = [r for r in rows if r["news"]]          # на сайт — только гэпы со свежими новостями
log(f"со свежими новостями: {len(rows)} из {n_all}")

now = datetime.now(NY)
out = dict(v=2, generated=now.strftime("%Y-%m-%d %H:%M"), since=since.strftime("%Y-%m-%d %H:%M"),
           day=str(day) if day else None, universe=len(tick), rows=rows)
(BASE / "today.json").write_text(json.dumps(out, ensure_ascii=False))
log(f"готово: today.json, строк {len(rows)}")
