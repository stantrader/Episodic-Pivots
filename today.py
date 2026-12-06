"""Лента «Сегодня»: 8-K и 6-K, поданные после закрытия прошлого торгового дня, с разметкой модели
и премаркет-гэпом. Запуск в ~9:00 по Нью-Йорку (15:00 по Мадриду):

  cd ~/Desktop/edgar && python3 today.py && cd site && python3 build.py

Потом загрузить site/index.html в репозиторий на GitHub (Add file → Upload files)."""
import json, re, sys, time, argparse
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo
import xml.etree.ElementTree as ET

import pandas as pd
import yfinance as yf

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))
import clean_pool as cp
import label_llm as L

NY = ZoneInfo("America/New_York")
SKIP_ITEMS = {"5.02", "5.03", "5.05", "5.07", "5.08", "3.03", "9.01"}   # только кадровые/собрания/устав — не размечаем


def prev_session_close(now):
    """16:00 по Нью-Йорку предыдущего рабочего дня (праздники не учитываются)."""
    d = now.date() - timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return datetime(d.year, d.month, d.day, 16, 0, tzinfo=NY)


def current_filings(form, cutoff):
    ns = {"a": "http://www.w3.org/2005/Atom"}
    out = {}
    for start in range(0, 2000, 100):
        url = (f"https://www.sec.gov/cgi-bin/browse-edgar?action=getcurrent&type={form}&company=&dateb="
               f"&owner=include&start={start}&count=100&output=atom")
        xml = cp.get(url)
        if not xml or xml == cp.NOTFOUND:
            break
        root = ET.fromstring(xml.encode("utf-8"))
        entries = root.findall("a:entry", ns)
        if not entries:
            break
        oldest = None
        for e in entries:
            title = e.findtext("a:title", "", ns)
            if not title.upper().startswith(form):
                continue
            upd = datetime.fromisoformat(e.findtext("a:updated", "", ns)).astimezone(NY)
            oldest = upd if oldest is None or upd < oldest else oldest
            if upd < cutoff:
                continue
            link = e.find("a:link", ns).get("href")
            m = re.search(r"/data/(\d+)/(\d{18})/", link) or re.search(r"/data/(\d+)/.*?(\d{10}-\d{2}-\d{6})", link)
            if not m:
                continue
            cik, acc = m.group(1), m.group(2).replace("-", "")
            summ = e.findtext("a:summary", "", ns)
            name = re.sub(r"\s*\(\d{10}\).*$", "", title.split(" - ", 1)[-1]).strip()
            out[acc] = {"cik": cik, "acc": acc, "form": title.split(" - ")[0].strip(), "company": name,
                        "accepted": upd.strftime("%Y-%m-%d %H:%M"),
                        "items": re.findall(r"Item\s+(\d\.\d\d)", summ), "index": link}
        if oldest is not None and oldest < cutoff:
            break
    return list(out.values())


def main_doc_url(cik, acc):
    j = cp.get(f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{acc}/index.json", as_json=True)
    if not isinstance(j, dict):
        return None
    names = [it["name"] for it in j.get("directory", {}).get("item", [])
             if it["name"].lower().endswith((".htm", ".html", ".txt")) and "index" not in it["name"].lower()
             and not re.search(r"(?i)ex[-_]?\d|dex\d|^r\d+\.htm", it["name"])]
    if not names:
        return None
    pref = [n for n in names if re.search(r"(?i)8-?k|6-?k", n)]
    return f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{acc}/{(pref or sorted(names))[0]}"


def premarket(tickers, now):
    res = {t: {} for t in tickers}
    if not tickers:
        return res
    day = yf.download(tickers, period="60d", interval="1d", group_by="ticker", progress=False, threads=False, auto_adjust=False)
    intr = yf.download(tickers, period="2d", interval="5m", prepost=True, group_by="ticker", progress=False, threads=False, auto_adjust=False)
    today = now.date()
    for t in tickers:
        try:
            dd = day[t] if len(tickers) > 1 else day
            dd = dd.dropna(subset=["Close"])
            dd = dd[pd.to_datetime(dd.index).date < today]
            prev = float(dd["Close"].iloc[-1])
            res[t]["prev_close"] = round(prev, 4)
            res[t]["vol30"] = round(float(dd["Volume"].iloc[-30:].mean()) / 1000, 1)
            ii = intr[t] if len(tickers) > 1 else intr
            ii = ii.dropna(subset=["Close"])
            idx = pd.to_datetime(ii.index)
            idx = idx.tz_convert(NY) if idx.tz is not None else idx.tz_localize("UTC").tz_convert(NY)
            pm = ii[(idx.date == today) & ((idx.hour * 60 + idx.minute) < 570)]
            if len(pm):
                last = float(pm["Close"].iloc[-1])
                res[t]["pm_price"] = round(last, 4)
                res[t]["pm_gap"] = round((last / prev - 1) * 100, 2)
                res[t]["pm_vol"] = round(float(pm["Volume"].sum()) / 1000, 1)
        except Exception:
            pass
        try:
            res[t]["cap"] = round(float(yf.Ticker(t).fast_info["marketCap"]) / 1e6, 1)
        except Exception:
            pass
    return res


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default="sonnet", choices=list(L.MODELS))
    ap.add_argument("--min-gap", type=float, default=None,
                    help="экономный режим: размечать моделью только бумаги с премаркет-гэпом не меньше N%% по модулю")
    ap.add_argument("--since", help="с какого момента брать документы, 'YYYY-MM-DD HH:MM' по Нью-Йорку")
    a = ap.parse_args()
    now = datetime.now(NY)
    cutoff = datetime.strptime(a.since, "%Y-%m-%d %H:%M").replace(tzinfo=NY) if a.since else prev_session_close(now)
    print(f"Сейчас в Нью-Йорке {now:%Y-%m-%d %H:%M}. Беру документы с {cutoff:%Y-%m-%d %H:%M}.", flush=True)

    tick = cp.get("https://www.sec.gov/files/company_tickers.json", as_json=True)
    # у одной компании бывает несколько тикеров (привилегированные, варранты, юниты): берём обыкновенные акции
    by_cik = {}
    for v in (tick.values() if isinstance(tick, dict) else []):
        by_cik.setdefault(str(v["cik_str"]), []).append(v["ticker"])
    def common(ts):
        plain = [t for t in ts if "-" not in t and not re.search(r"(W|WS|WT|U|R|P[A-Z]?)$", t[4:] if len(t) > 4 else "")]
        return (plain or ts)[0]
    cik2t = {c: common(ts) for c, ts in by_cik.items()}

    fil = current_filings("8-K", cutoff) + current_filings("6-K", cutoff)
    print(f"1/4 Найдено документов: {len(fil)}", flush=True)
    fil = [f for f in fil if str(int(f["cik"])) in cik2t]
    for f in fil:
        f["ticker"] = cik2t[str(int(f["cik"]))]
    keep = [f for f in fil if f["form"].startswith("6-K") or not set(f["items"]) <= SKIP_ITEMS]
    print(f"    с тикером: {len(fil)}, после отсева чисто кадровых: {len(keep)}", flush=True)

    print("2/4 Тексты", flush=True)
    for f in keep:
        url = main_doc_url(f["cik"], f["acc"])
        f["url"] = url or f["index"]
        f["text"] = cp.fetch_filing(f["cik"], f["acc"], url) if url else None

    print("3/4 Премаркет", flush=True)
    tickers = sorted({f["ticker"].replace(".", "-") for f in keep})
    pm = premarket(tickers, now)
    to_label = keep
    if a.min_gap is not None:
        to_label = [f for f in keep if abs(pm.get(f["ticker"].replace(".", "-"), {}).get("pm_gap", 0)) >= a.min_gap]
        print(f"    экономный режим: гэп от {a.min_gap}% по модулю у {len(to_label)} из {len(keep)} документов", flush=True)

    print("4/4 Разметка моделью", flush=True)
    client = L.make_client()
    model = L.MODELS[a.model]
    cache_p = BASE / "labels" / f"today_cache_{a.model}.jsonl"
    cache = {}
    if cache_p.exists():
        for line in cache_p.read_text().splitlines():
            if line.strip():
                j = json.loads(line); cache[j["acc"]] = j
    usage = {"in": 0, "out": 0, "cache_read": 0}
    with open(cache_p, "a") as fh:
        for k, f in enumerate(to_label, 1):
            if f["acc"] in cache or not f.get("text"):
                continue
            meta = {"company": f["company"], "ticker": f["ticker"], "date": f["accepted"][:10],
                    "items": f["items"], "giant": "нет (утренняя лента)"}
            res = L.call(client, model, L.build_doc(meta, f["text"]))
            if L.FATAL[0]:
                sys.exit("ОСТАНОВКА: " + L.FATAL[0])
            if res:
                for kk in usage:
                    usage[kk] += res.get("_usage", {}).get(kk, 0)
                res["acc"] = f["acc"]; cache[f["acc"]] = res
                fh.write(json.dumps(res, ensure_ascii=False) + "\n"); fh.flush()
            if k % 20 == 0:
                print(f"  {k}/{len(to_label)}", flush=True)
    price = {"sonnet": (2, 0.1, 10), "haiku": (0.1, 0.01, 0.5)}[a.model]
    cost = (usage["in"] * price[0] + usage["cache_read"] * price[1] + usage["out"] * price[2]) / 1e6
    print(f"    стоимость этого запуска ≈ ${cost:.2f}", flush=True)


    rows = []
    for f in keep:
        m = cache.get(f["acc"]) or {}
        p = pm.get(f["ticker"].replace(".", "-"), {})
        rows.append({"ticker": f["ticker"], "company": f["company"], "form": f["form"], "accepted": f["accepted"],
                     "items": f["items"], "url": f["url"],
                     "event": m.get("is_event"), "reason": m.get("not_event_reason"), "family": m.get("family"),
                     "character": m.get("character"), "counterparty": m.get("counterparty"),
                     "cp_type": m.get("counterparty_type"), "guar": m.get("guaranteed_musd"), "ceil": m.get("ceiling_musd"),
                     "term": m.get("term_years"), "binding": m.get("binding"), "summary": m.get("summary_ru"),
                     "conf": m.get("confidence"), **p})
    out = {"generated": now.strftime("%Y-%m-%d %H:%M"), "since": cutoff.strftime("%Y-%m-%d %H:%M"), "rows": rows}
    (BASE / "site" / "today.json").write_text(json.dumps(out, ensure_ascii=False))
    ev = [r for r in rows if r["event"] == "да"]
    print(f"\nГотово: документов {len(rows)}, событий {len(ev)}, с премаркет-ценой {sum(1 for r in rows if 'pm_gap' in r)}.")
    for r in sorted(ev, key=lambda r: -(r.get("pm_gap") or -999))[:15]:
        print(f"  {r['ticker']:6} гэп {r.get('pm_gap', '—'):>6}%  {(r['summary'] or '')[:110]}")


if __name__ == "__main__":
    main()
