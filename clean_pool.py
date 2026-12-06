#!/usr/bin/env python3
"""
clean_pool.py — чистка пула candidates.csv (пункт «б»).

Что делает (каждый шаг кэшируется на диск, скрипт можно прервать и запустить снова):
  1. Качает с sec.gov текст каждого 8-K и приложенных пресс-релизов (EX-99) в папку texts/.
  2. Флаг M&A по тексту: yes / maybe / no + какие признаки найдены.
  3. Склейка дублей одного события: один эмитент + один гигант + (близкие даты или одна сумма).
  4. Капитализация эмитента на дату: акции из отчётности SEC x закрытие последнего
     торгового дня ДО события (yfinance, с поправкой на сплиты).
  5. Флаги низкого приоритета (кадровые/отчётные 8-K, ABS/CMBS-эмитенты).
Ничего не удаляет, только добавляет колонки. Итог: candidates_clean.csv.

Запуск в Терминале, в папке edgar:
  python3 clean_pool.py --limit 40     # проба на 40 случайных строках
  python3 clean_pool.py                # весь пул (~25–35 минут при первом запуске)
"""
import argparse, html, json, pickle, re, sys, time
from pathlib import Path

import pandas as pd
import requests

# SEC требует в User-Agent имя и e-mail, иначе отвечает 403. Впиши свой e-mail.
import os
USER_AGENT = os.environ.get("SEC_USER_AGENT", "").strip()   # задаётся секретом в GitHub
if not USER_AGENT:
    sys.exit("Нет SEC_USER_AGENT: добавь секрет в Settings → Secrets and variables → Actions")

BASE = Path(__file__).resolve().parent
TEXTS = BASE / "texts"
CACHE = BASE / "sec_cache"
IN_CSV = BASE / "candidates.csv"

S = requests.Session()
S.headers.update({"User-Agent": USER_AGENT, "Accept-Encoding": "gzip, deflate"})
_last = [0.0]
NOTFOUND = "NOTFOUND"


def get(url, as_json=False):
    """Запрос к SEC с паузой (лимит 10 в секунду) и повторами. 404 -> NOTFOUND, сбой -> None."""
    for attempt in range(6):
        wait = 0.12 - (time.time() - _last[0])
        if wait > 0:
            time.sleep(wait)
        _last[0] = time.time()
        try:
            r = S.get(url, timeout=30)
        except requests.RequestException:
            time.sleep(2 ** attempt)
            continue
        if r.status_code == 200:
            return r.json() if as_json else r.text
        if r.status_code == 404:
            return NOTFOUND
        print(f"    SEC ответил {r.status_code}, повтор {attempt + 1}/6: {url[-70:]}", flush=True)
        if r.status_code in (403, 429):
            time.sleep(60 if attempt < 2 else 300)   # SEC блокирует на ~10 минут при превышении лимита
        else:
            time.sleep(2 ** attempt)
    return None


# ---------- 1. тексты ----------
def html_to_text(s):
    if not s:
        return ""
    s = re.sub(r"(?is)<(script|style|ix:header)[^>]*>.*?</\1>", " ", s)
    s = re.sub(r"(?i)<br\s*/?>|</(p|div|tr|li|h\d)>", "\n", s)
    s = re.sub(r"(?s)<[^>]+>", " ", s)
    s = html.unescape(s).replace("\xa0", " ")
    s = re.sub(r"[ \t]+", " ", s)
    s = re.sub(r"\n\s*\n+", "\n\n", s)
    return s.strip()


URL_RE = re.compile(r"/edgar/data/(\d+)/(\d{18})/")
EX99_RE = re.compile(r"(?i)(ex[-_]?99|dex99)")


def fetch_filing(cik, acc, url):
    path = TEXTS / f"{acc}.txt"
    if path.exists():
        return path.read_text()
    main = get(url)
    if main is None:
        return None                      # сбой сети: не кэшируем, повторим при следующем запуске
    if main == NOTFOUND:
        main = ""
    parts = [f"=== MAIN {url.rsplit('/', 1)[-1]} ===\n" + html_to_text(main)]
    idx = get(f"https://www.sec.gov/Archives/edgar/data/{cik}/{acc}/index.json", as_json=True)
    names = []
    if isinstance(idx, dict):
        for it in idx.get("directory", {}).get("item", []):
            n = it.get("name", "")
            if EX99_RE.search(n) and n.lower().endswith((".htm", ".html", ".txt")):
                names.append(n)
    for n in sorted(names)[:3]:
        t = get(f"https://www.sec.gov/Archives/edgar/data/{cik}/{acc}/{n}")
        if t and t != NOTFOUND:
            parts.append(f"=== {n} ===\n" + html_to_text(t))
    text = "\n\n".join(parts)
    path.write_text(text)
    return text


def split_main(text):
    """Делит сохранённый текст на основной документ и приложения EX-99."""
    chunks = re.split(r"(?m)^=== (.+?) ===$", text or "")
    main, ex = "", ""
    for i in range(1, len(chunks), 2):
        if chunks[i].startswith("MAIN"):
            main += chunks[i + 1]
        else:
            ex += chunks[i + 1]
    return main, ex


# ---------- 2. флаг M&A ----------
MA_STRONG = {
    "plan_of_merger": r"agreement and plan of (?:merger|reorganization)|\bplan of merger\b",
    "merger_agreement": r"\bmerger agreement\b",
    "merger_sub": r"\bmerger sub\b",
    "business_combination": r"business combination agreement",
    "s4_or_425": r"(?:proposed|the) (?:mergers?|transaction|business combination)[^.]{0,250}form s-4|filed pursuant to rule 425",
    "arrangement": r"(?:by means of|pursuant to|through|by way of) a (?:court[- ]sanctioned )?(?:scheme|plan) of arrangement|\bamalgamation agreement\b",
    "acquire_all_shares": r"acquire all (?:of )?the (?:issued and )?outstanding (?:shares|equity|common stock|capital stock|stock)",
    "to_be_acquired": r"(?:has|have) agreed to be acquired|(?:company|we) (?:will|is to) be acquired by",
    "completed_merger": r"(?:completed|consummated|closed) (?:its |the )?(?:previously announced )?merger\b",
}
MA_WEAK = {
    "tender_offer": r"\btender offer\b",
    "stock_purchase_agr": r"\b(?:stock|share|equity|membership interests?|units?) purchase agreement",
    "asset_purchase_agr": r"\basset purchase agreement",
    "spac": r"special purpose acquisition|\bde-?spac\b|blank check company",
    "reverse_merger": r"\breverse merger\b",
    "take_private": r"\btake[- ]private\b|\bgo(?:ing)?[- ]private transaction",
    "acquisition_of": r"\bacquisition of (?:all|substantially all|100%)",
    "completed_acquisition": r"(?:completed|consummated|closed) (?:its |the )?(?:previously announced )?acquisition of",
}
MA_STRONG_RE = {k: re.compile(v, re.I) for k, v in MA_STRONG.items()}
MA_WEAK_RE = {k: re.compile(v, re.I) for k, v in MA_WEAK.items()}


COVER_425_RE = re.compile(r"(\S{1,3})?\s*Written communications pursuant to Rule 425", re.I)
CHECKED = set("☒☑✔✓■ýþxX")


def cover_425_checked(main):
    """Галочка «Rule 425» на обложке 8-K: отмечена ли она (сама строка есть в каждом 8-K)."""
    m = COVER_425_RE.search(main)
    return bool(m and m.group(1) and m.group(1)[-1] in CHECKED)


def ma_flag(text, items):
    main, ex = split_main(text)
    main, ex = main[:300_000], ex[:300_000]   # полные договоры бывают по 5 млн символов; признаки в начале
    checked = cover_425_checked(main)
    main = COVER_425_RE.sub(" ", main)
    s_main = [k for k, r in MA_STRONG_RE.items() if r.search(main)]
    s_ex = [k for k, r in MA_STRONG_RE.items() if r.search(ex) and k not in s_main]
    weak = [k for k, r in MA_WEAK_RE.items() if r.search(main + " " + ex)]
    hits = s_main + s_ex + weak
    if checked:
        hits = ["cover_425_checked"] + hits
    if "2.01" in items:
        hits = ["item_2.01"] + hits
    # пункт 2.01 сам по себе = «maybe»: это и покупка/продажа бизнеса, и продажа активов госзаказчику
    if checked or s_main or len(s_ex) >= 2:
        flag = "yes"
    elif s_ex or weak or "2.01" in items:
        flag = "maybe"
    else:
        flag = "no"
    return flag, ";".join(hits)


# ---------- суммы ----------
# только суммы с явной единицей: табличные «$546,000 (in thousands)» иначе дают мусор
AMT_RE = re.compile(r"\$\s?(\d{1,3}(?:,\d{3})*(?:\.\d+)?)\s*(billion|million)\b", re.I)
MULT = {"billion": 1e3, "million": 1.0}


def max_amount_musd(text):
    best = None
    for num, unit in AMT_RE.findall(text or ""):
        try:
            v = float(num.replace(",", "")) * MULT[unit.lower()]
        except ValueError:
            continue
        if v < 1e6 and (best is None or v > best):     # отбрасываем мусор > $1 трлн
            best = v
    return round(best, 3) if best is not None else None


# ---------- 3. склейка дублей ----------
def cluster(df):
    """Одно событие = один эмитент + один гигант, документы идут подряд:
    следующий не дальше 45 дней от предыдущего и не дальше 90 от первого;
    либо та же сумма в пределах 180 дней; либо поправка 8-K/A в пределах 120 дней."""
    df["event_id"] = 0
    eid = 0
    for _, g in df.sort_values("date").groupby(["cik", "searched_giant"], sort=False):
        start = last = None
        amts = set()
        for i in g.index:
            d, amt = df.at[i, "date"], df.at[i, "max_amount_musd"]
            amend = str(df.at[i, "form"]).endswith("/A")
            same = start is not None and (
                ((d - last).days <= 45 and (d - start).days <= 90)
                or (pd.notna(amt) and amt >= 1 and amt in amts and (d - start).days <= 180)
                or (amend and (d - last).days <= 120))
            if not same:
                eid += 1
                start, amts = d, set()
            last = d
            if pd.notna(amt) and amt >= 1:
                amts.add(amt)
            df.at[i, "event_id"] = eid
    df.loc[df["cik"].isna(), "event_id"] = range(eid + 1, eid + 1 + int(df["cik"].isna().sum()))
    df["n_docs_in_event"] = df.groupby("event_id")["url"].transform("count")
    order = df.assign(_am=df["form"].str.endswith("/A")).sort_values(["event_id", "_am", "date"])
    first = order.groupby("event_id")["url"].first()
    df["primary_url"] = df["event_id"].map(first)
    df["is_primary"] = df["url"] == df["primary_url"]
    return df


# ---------- 4. капитализация ----------
def shares_series(cik):
    """Число акций с обложек 10-Q/10-K. Берём только две метрики (companyconcept), а не всю отчётность."""
    p = CACHE / f"shares_{cik}.json"
    if p.exists():
        return json.loads(p.read_text())
    rows = []
    for ns, tag in (("dei", "EntityCommonStockSharesOutstanding"), ("us-gaap", "CommonStockSharesOutstanding")):
        j = get(f"https://data.sec.gov/api/xbrl/companyconcept/CIK{int(cik):010d}/{ns}/{tag}.json", as_json=True)
        if j is None:
            return None                   # сбой: не кэшируем, повторим при следующем запуске
        if isinstance(j, dict):
            for u in j.get("units", {}).get("shares", []):
                rows.append({"tag": tag, "end": u.get("end"), "filed": u.get("filed"),
                             "accn": u.get("accn"), "val": u.get("val")})
        if rows:                          # нашли на обложке — вторая метрика не нужна
            break
    p.write_text(json.dumps(rows))
    return rows


def shares_at(rows, date_str):
    """Последнее число акций, раскрытое ДО даты события. Несколько классов на одну дату суммируются."""
    for tag in ("EntityCommonStockSharesOutstanding", "CommonStockSharesOutstanding"):
        cand = [r for r in rows or [] if r["tag"] == tag and r["filed"] and r["filed"] <= date_str and r["val"]]
        if not cand:
            continue
        last_filed = max(r["filed"] for r in cand)
        latest = [r for r in cand if r["filed"] == last_filed]
        end = max(r["end"] for r in latest)
        uniq = {(r["accn"], r["val"]) for r in latest if r["end"] == end}
        total = float(sum(v for _, v in uniq))
        if total < 1e5:          # 100 или 1000 акций = отчётность дочки/холдинга, не публичного эмитента
            return None, end
        return total, end
    return None, None


def load_prices(tickers, start):
    import resource
    import yfinance as yf
    try:   # macOS по умолчанию даёт 256 открытых файлов, yfinance упирается в лимит
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        resource.setrlimit(resource.RLIMIT_NOFILE, (min(4096, hard), hard))
    except Exception:
        pass
    p = CACHE / "prices.pkl"
    store = pickle.loads(p.read_bytes()) if p.exists() else {}
    store = {k: v for k, v in store.items() if v is not None}   # неудачные загрузки пробуем снова
    todo = [t for t in tickers if t not in store]
    failed = []
    for i in range(0, len(todo), 20):
        chunk = todo[i:i + 20]
        print(f"  цены: {i + len(chunk)}/{len(todo)}", flush=True)
        try:
            data = yf.download(chunk, start=start, auto_adjust=False, actions=True,
                               group_by="ticker", progress=False, threads=False)
        except Exception as e:
            print(f"    сбой пакета: {e}")
            failed += chunk
            continue
        for t in chunk:
            try:
                sub = data[t] if len(chunk) > 1 else data
                if isinstance(sub.columns, pd.MultiIndex):
                    sub = sub.droplevel(0, axis=1)
                sub = sub[["Close", "Stock Splits"]].dropna(subset=["Close"])
                if len(sub):
                    store[t] = sub
                else:
                    failed.append(t)
            except Exception:
                failed.append(t)
        p.write_bytes(pickle.dumps(store))
    if failed:
        (BASE / "no_price_tickers.txt").write_text("\n".join(failed))
        print(f"  без цен: {len(failed)} тикеров (список в no_price_tickers.txt)")
    return store


def raw_close_before(px, date):
    """Закрытие последнего торгового дня до даты, без поправки на будущие сплиты."""
    if px is None or not len(px):
        return None
    px = px.copy()
    px.index = pd.to_datetime(px.index).tz_localize(None)
    s = px["Stock Splits"].fillna(0).replace(0, 1.0)
    after = s[::-1].cumprod()[::-1].shift(-1).fillna(1.0)   # произведение сплитов строго после дня
    raw = px["Close"] * after
    raw = raw[raw.index < date]
    return float(raw.iloc[-1]) if len(raw) else None


# ---------- 5. низкий приоритет ----------
ROUTINE_ITEMS = {"5.02", "2.02", "9.01", "7.01", "8.01", "5.07", "5.03", "5.05", "5.08", "5.01", "4.01", "3.01", "5.06"}
ABS_RE = re.compile(r"(?i)mortgage trust|commercial mortgage|pass[- ]through|receivables|auto (?:loan|lease|receivables)|"
                    r"funding,? llc|depositor|securities trust|credit card (?:master )?trust|student loan")


def routine_items(items):
    s = set(items)
    return bool(s & {"5.02", "2.02"}) and s <= ROUTINE_ITEMS


# ---------- main ----------
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0, help="проба на N случайных строках")
    ap.add_argument("--skip-prices", action="store_true", help="без yfinance (без капитализации)")
    args = ap.parse_args()

    if "your_email" in USER_AGENT:
        sys.exit("Впиши свой e-mail в USER_AGENT в начале скрипта (SEC без него отвечает 403).")
    TEXTS.mkdir(exist_ok=True)
    CACHE.mkdir(exist_ok=True)

    tick = get("https://www.sec.gov/files/company_tickers.json", as_json=True)
    if not isinstance(tick, dict):
        sys.exit("SEC не отвечает. Проверь интернет и e-mail в USER_AGENT.")
    cik2tick = {}
    for v in tick.values():
        cik2tick.setdefault(str(v["cik_str"]), v["ticker"])

    df = pd.read_csv(IN_CSV)
    if args.limit:
        df = df.sample(n=min(args.limit, len(df)), random_state=7)
    df = df.reset_index(drop=True)
    m = df["url"].str.extract(URL_RE)
    df["cik"], df["accession"] = m[0], m[1]
    df["date"] = pd.to_datetime(df["file_date"])
    df["items_list"] = df["items"].fillna("").astype(str).str.split(",").apply(lambda l: [x.strip() for x in l if x.strip()])

    # 1
    print(f"1/4 Тексты: {len(df)} документов")
    texts = []
    for i, r in df.iterrows():
        texts.append(fetch_filing(r["cik"], r["accession"], r["url"]) if pd.notna(r["cik"]) else None)
        if (i + 1) % 100 == 0:
            print(f"  {i + 1}/{len(df)}", flush=True)
    df["text_ok"] = [t is not None and len(t) > 200 for t in texts]
    df["text_chars"] = [len(t) if t else 0 for t in texts]

    # 2
    print("2/4 Флаг M&A и суммы")
    res = [ma_flag(t or "", it) for t, it in zip(texts, df["items_list"])]
    df["ma_flag"] = [r[0] for r in res]
    df.loc[~df["text_ok"], "ma_flag"] = "no_text"
    df["ma_hits"] = [r[1] for r in res]
    df["max_amount_musd"] = [max_amount_musd(t) for t in texts]

    # 3
    print("3/4 Склейка дублей")
    df = cluster(df)

    # 4
    first_tick = df["filer_ticker"].astype("string").str.split(",").str[0].str.strip()
    df["ticker_filled"] = first_tick.fillna(df["cik"].map(cik2tick))
    df["shares_out"], df["shares_as_of"], df["price_prev_close"], df["market_cap_musd"] = None, None, None, None
    if not args.skip_prices:
        print("4/4 Капитализация на дату")
        ciks = df["cik"].dropna().unique()
        series = {}
        for k, c in enumerate(ciks):
            series[c] = shares_series(c)
            if (k + 1) % 50 == 0:
                print(f"  акции: {k + 1}/{len(ciks)}", flush=True)
        tickers = sorted({t.replace(".", "-") for t in df["ticker_filled"].dropna()})
        prices = load_prices(tickers, start=(df["date"].min() - pd.Timedelta(days=15)).strftime("%Y-%m-%d"))
        for i, r in df.iterrows():
            sh, end = shares_at(series.get(r["cik"]), r["file_date"])
            t = r["ticker_filled"]
            pr = raw_close_before(prices.get(t.replace(".", "-")), r["date"]) if isinstance(t, str) else None
            df.at[i, "shares_out"], df.at[i, "shares_as_of"] = sh, end
            df.at[i, "price_prev_close"] = round(pr, 4) if pr else None
            if sh and pr:
                df.at[i, "market_cap_musd"] = round(sh * pr / 1e6, 1)

    # 5
    df["routine_items"] = df["items_list"].apply(routine_items)
    df["abs_issuer"] = df["filer_name"].fillna("").str.contains(ABS_RE) & df["filer_ticker"].isna()

    out = BASE / ("candidates_clean_sample.csv" if args.limit else "candidates_clean.csv")
    df.drop(columns=["items_list", "date"]).to_csv(out, index=False)

    # сводка
    print("\n===== СВОДКА =====")
    print(f"Документов: {len(df)}, текст получен: {df['text_ok'].sum()}")
    print("M&A:", df["ma_flag"].value_counts().to_dict())
    print(f"Событий после склейки: {df['event_id'].nunique()} (дублей: {(~df['is_primary']).sum()})")
    print(f"Кадровые/отчётные 8-K: {df['routine_items'].sum()}, ABS/CMBS: {df['abs_issuer'].sum()}")
    if not args.skip_prices:
        cap = pd.to_numeric(df["market_cap_musd"], errors="coerce")
        print(f"Капитализация посчитана: {cap.notna().sum()} из {len(df)}")
        bins = [0, 300, 2000, 10000, 1e12]
        print(pd.cut(cap, bins, labels=["<$300M", "$0.3–2B", "$2–10B", ">$10B"]).value_counts().sort_index().to_dict())
    print(f"Файл: {out.name}")


if __name__ == "__main__":
    main()
