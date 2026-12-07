"""Тест сканера гэпов: отдаст ли Yahoo премаркет по всему рынку и заголовки новостей по гэпперам.
Ничего не публикует на сайте: результат — сводка в Actions и файл scan.csv."""
import os, sys, time
from zoneinfo import ZoneInfo
import requests
import pandas as pd
import yfinance as yf

NY = ZoneInfo("America/New_York")
UA = os.environ.get("SEC_USER_AGENT", "").strip() or sys.exit("Нет SEC_USER_AGENT")
GAP = float(os.environ.get("GAP", "3"))
BATCH = 200
t0 = time.time()
log = []

def say(s):
    print(s, flush=True); log.append(s)

# 1. Список акций: Nasdaq и NYSE из справочника SEC, без варрантов/юнитов/прав и привилегированных
j = requests.get("https://www.sec.gov/files/company_tickers_exchange.json", headers={"User-Agent": UA}, timeout=60).json()
f = {k: i for i, k in enumerate(j["fields"])}
names = {}
for r in j["data"]:
    t = (r[f["ticker"]] or "").upper()
    if r[f["exchange"]] not in ("Nasdaq", "NYSE") or not t.isalpha():
        continue
    if len(t) == 5 and t[-1] in "WUR":
        continue
    names.setdefault(t, r[f["name"]])
tick = sorted(names)
say(f"Акций в списке: {len(tick)}")

# 2. Премаркет пачками
rows, failed, t1 = [], 0, time.time()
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
        failed += len(ts); continue
    for t in ts:
        try:
            x = d[t].dropna(subset=["Close"])
        except KeyError:
            failed += 1; continue
        if x.empty:
            failed += 1; continue
        x = x.copy(); x.index = x.index.tz_convert(NY)
        today = x.index[-1].date()
        hm = x.index.hour * 60 + x.index.minute
        prev = x[(x.index.date < today) & (hm >= 570) & (hm < 960)]
        pre = x[(x.index.date == today) & (hm < 570)]
        if prev.empty:
            continue
        pc = float(prev["Close"].iloc[-1])
        if pre.empty or pc <= 0:
            rows.append(dict(ticker=t, prev_close=pc)); continue
        pp = float(pre["Close"].iloc[-1])
        rows.append(dict(ticker=t, prev_close=pc, pm_price=pp, pm_gap=round((pp / pc - 1) * 100, 2),
                         pm_bars=len(pre), pm_first=pre.index[0].strftime("%H:%M"),
                         adv_prev=round(float((prev["Close"] * prev["Volume"]).sum()))))
    print(f"  {min(b + BATCH, len(tick))}/{len(tick)}  ошибок {failed}  {time.time() - t1:.0f} c", flush=True)
df = pd.DataFrame(rows)
withpm = df["pm_gap"].notna().sum() if "pm_gap" in df else 0
say(f"Цены получены: {len(df)} из {len(tick)}; с премаркет-сделками: {withpm}; ошибок: {failed}; время: {time.time() - t1:.0f} c")

# 3. Гэпперы и шум. Yahoo не даёт объём премаркета (там нули), поэтому ликвидность меряем иначе:
#    pm_bars — сколько 5-минутных интервалов премаркета со сделками (максимум 66, с 4:00 до 9:30),
#    adv20 — средний дневной оборот в $ за 20 дней по обычной сессии
g = df[df["pm_gap"].abs() >= GAP].copy() if withpm else df.iloc[0:0]
say(f"Гэп от {GAP}% по модулю: {len(g)} (вверх {int((g.pm_gap > 0).sum())}, вниз {int((g.pm_gap < 0).sum())})")
adv = {}
gl = list(g.ticker)
for b in range(0, len(gl), BATCH):
    try:
        dd = yf.download(gl[b:b + BATCH], period="1mo", interval="1d", group_by="ticker", threads=True,
                         progress=False, auto_adjust=False)
        for t in gl[b:b + BATCH]:
            try:
                x = dd[t].dropna(subset=["Close"]).tail(20)
                adv[t] = float((x["Close"] * x["Volume"]).mean())
            except Exception:
                pass
    except Exception as e:
        print("  дневные цены:", str(e)[:120])
g["adv20"] = g.ticker.map(adv)
say("Сколько гэпперов остаётся при порогах (интервалов премаркета со сделками × средний дневной оборот):")
for nb in (1, 6, 12, 24):
    cells = [f"{int(((g.pm_bars >= nb) & (g.adv20 >= th)).sum())}" for th in (0, 1e6, 5e6, 20e6)]
    say(f"  интервалов ≥ {nb}: оборот ≥ $0 / $1M / $5M / $20M → " + " / ".join(cells))
g["pm_dollar"] = g.adv20.fillna(0)

# 4. Новости Yahoo по гэпперам (с оборотом от $10k, не больше 300)
t2 = time.time(); g = g.sort_values(["pm_bars", "adv20"], ascending=False)
heads, nfail = [], 0
for t in g[(g.pm_bars >= 6) & (g.adv20 >= 1e6)].ticker.head(300):
    try:
        items = yf.Ticker(t).news or []
    except Exception:
        nfail += 1; items = []
    out = []
    for it in items[:5]:
        c = it.get("content", it)
        title = c.get("title"); pub = (c.get("provider") or {}).get("displayName") or c.get("publisher")
        when = c.get("pubDate") or c.get("providerPublishTime")
        if title:
            out.append(f"{when} | {pub} | {title}")
    heads.append((t, out))
g["news"] = g.ticker.map({t: " || ".join(o) for t, o in heads})
say(f"Новости: запрошено {len(heads)}, с заголовками {sum(1 for _, o in heads if o)}, ошибок {nfail}, время {time.time() - t2:.0f} c")
say(f"Всего: {time.time() - t0:.0f} c")

df.to_csv("scan_all.csv", index=False); g.to_csv("scan.csv", index=False)
md = ["## Тест сканера гэпов", ""] + [f"- {s}" for s in log] + ["", "### Самые активные в премаркете гэпперы", "",
      "| Тикер | Компания | Гэп % | Интервалов | Ср. оборот $M | Первый заголовок |", "|---|---|---|---|---|---|"]
first = {t: (o[0] if o else "—") for t, o in heads}
for _, r in g.head(40).iterrows():
    md.append(f"| {r.ticker} | {names.get(r.ticker, '')[:30]} | {r.pm_gap:+.1f} | {r.pm_bars} | {(r.adv20 or 0) / 1e6:,.1f} | {first.get(r.ticker, '—')[:120]} |")
p = os.environ.get("GITHUB_STEP_SUMMARY")
if p:
    open(p, "a").write("\n".join(md) + "\n")
