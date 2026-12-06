"""Собирает index.html из template.html + gallery.csv + gallery_prices.json."""
import csv, json, sys, datetime
from pathlib import Path

D = Path(__file__).resolve().parent
prices = json.loads((D / "gallery_prices.json").read_text())
rows = []
SEC_DOUBLE = {("AMD", "2026-02-23")}   # SEC отдал удвоенное число акций; кап. из тестовой таблицы
for r in csv.DictReader(open(D / "gallery.csv", encoding="utf-8")):
    def num(k):
        v = r.get(k, "")
        try:
            return float(v) if v not in ("", None) else None
        except ValueError:
            return None
    p = prices.get(f"{r['ticker']}|{r['date']}", {"ok": False})
    row = {k: (r[k] or None) for k in ["ticker", "date", "source", "pattern", "news_type", "character", "doc", "counterparty",
                                      "cp_type", "subject", "money_dir", "disclosed", "binding", "concurrent", "sector", "notes"]}
    row.update(date_approx=r["date_approx"] == "True", pay=[x for x in r["pay"].split(";") if x],
               guar=num("guar"), ceil=num("ceil"), term=num("term"))
    row["ok"] = bool(p.get("ok"))
    for k in ["day0", "gap", "r0", "r2w", "r1m", "r3m", "vol30", "vol0", "qqq20", "qqq50", "offset0", "series", "qqq", "cap", "cap_src"]:
        row[k] = p.get(k)
    h = num("cap_hint")
    # SEC иногда отдаёт акции только одного класса (C3.ai, QuantumScape, SoundHound) или двоит их (AMD):
    # если расходится с оценкой из таблицы в 3 раза вниз или почти вдвое вверх у мегакапа, берём оценку
    if row["cap"] and h and row["cap_src"] == "SEC × цена" and (row["cap"] / h < 0.34 or (r["ticker"], r["date"]) in SEC_DOUBLE):
        row["cap"], row["cap_src"] = h, "оценка (SEC расходится)"
    if row["cap"] is None and h is not None:
        row["cap"], row["cap_src"] = num("cap_hint"), "оценка"
    rows.append(row)

meta = {"pre": 20, "post": 63, "built": datetime.date.today().strftime("%d.%m.%Y")}
html = (D / "template.html").read_text()
pool = []
src = D / "pool_llm.json" if (D / "pool_llm.json").exists() else D / "pool.json"
for r in json.loads(src.read_text()):
    if not r.get("ticker"):
        continue
    r["ma"] = {"maybe": "возможно", "no": "нет"}.get(r.pop("ma_flag", None), None)
    m = r.pop("llm", None) or {}
    r.update(event=m.get("is_event"), reason=m.get("not_event_reason"), news_type=m.get("family"),
             character=m.get("character"), counterparty=m.get("counterparty"), cp_type=m.get("counterparty_type"),
             giant_party=None if m.get("giant_is_party") is None else ("да" if m["giant_is_party"] else "нет"),
             money_dir=m.get("money_direction"), disclosed=None if not m else ("да" if m.get("amount_disclosed") else "нет"),
             guar=m.get("guaranteed_musd"), ceil=m.get("ceiling_musd"), term=m.get("term_years"),
             binding=m.get("binding"), summary=m.get("summary_ru"), conf=m.get("confidence"))
    if r["event"] != "да":                      # суммы и тип сделки — только у событий
        for k in ("guar", "ceil", "term"):
            r[k] = None
    for k in ("series", "qqq"):
        if r.get(k):
            r[k] = [round(v, 1) if v is not None else None for v in r[k]]
    pool.append(r)
J = lambda x: json.dumps(x, ensure_ascii=False, separators=(",", ":"))
html = html.replace("/*GALLERY*/null", J(rows)).replace("/*POOL*/null", J(pool))
html = html.replace("/*META*/null", json.dumps(meta, ensure_ascii=False))
tp = D / "today.json"
html = html.replace("/*TODAY*/null", tp.read_text() if tp.exists() else "null")
(D / "index.html").write_text(html)
print(len(rows), "gallery;", len(pool), "pool;", "rows;", sum(r["ok"] for r in rows), "with prices;", len(html) // 1024, "KB")
