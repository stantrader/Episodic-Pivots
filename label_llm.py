"""Разметка событий пула моделью Claude через API.

Подготовка (один раз):
  pip3 install anthropic
  export ANTHROPIC_API_KEY="sk-ant-..."      # ключ с console.anthropic.com, в чат его не присылать

Запуск:
  python3 label_llm.py --eval                 # 80 эталонных событий, модель haiku, сверка с ручной разметкой
  python3 label_llm.py --eval --model sonnet  # то же на более сильной модели
  python3 label_llm.py --all --model haiku    # весь пул (после того как выберем модель)

Ответы кэшируются в labels/llm_cache_<модель>.jsonl: прерванный запуск продолжается с места,
повторный запуск не платит второй раз."""
import argparse, csv, json, re, sys, time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

BASE = Path(__file__).resolve().parent
MODELS = {"haiku": "claude-haiku-5-5", "sonnet": "claude-sonnet-5-5"}
PROMPT_VERSION = "v2"   # при правке инструкции увеличивать: ответы старой версии лежат в отдельном кэше

FAMILIES = ["контракт", "грант", "лицензия или коллаборация", "доля в капитале", "кредит", "веха",
            "программа или отбор", "меморандум или LOI", "регуляторное решение", "покупка эмитентом",
            "совместное предприятие", "урегулирование спора", "спор (иск)", "статус поставщика",
            "вложение эмитента в частную компанию", "выплата от продажи частной компании", "другое"]
NOT_EVENT = ["квартальный отчёт", "кадровое решение", "финансирование", "корпоративное действие",
             "упоминание без сделки", "прочий шум"]
CP_TYPES = ["государство США", "крупная публичная корпорация США", "иностранная корпорация",
            "частная AI-лаборатория или инфраструктура", "частная компания", "суверенный фонд",
            "финансовый инвестор", "прочее"]
BINDING = ["обязывающее", "условное", "потолок или опцион", "общий потолок на многих получателей", "необязывающее"]

SYSTEM = f"""Ты размечаешь документы SEC (8-K и приложенные пресс-релизы) для базы событий, которые могут
фундаментально изменить компанию-эмитента: сделки с крупными партнёрами, госконтракты и гранты, инвестиции,
лицензии, технологические и клинические вехи. Компания-эмитент — та, что подала документ.

Шаг 1. Определи, событие ли это (поле is_event):
- "M&A" — слияние, поглощение компании, покупка или продажа бизнеса/подразделения/актива целиком (включая
  завершение такой сделки, пункт 2.01, тендерное предложение, de-SPAC, обратное слияние, поправки к таким сделкам).
- "нет" — не событие. Причина (not_event_reason):
  · квартальный отчёт — финансовые результаты, прогнозы, NAV. НО если в отчёте объявлена новая конкретная сделка
    (контракт, соглашение с названным или неназванным крупным клиентом), это событие.
  · кадровое решение — назначения, отставки, вознаграждение, собрания акционеров.
  · финансирование — облигации, конвертируемые ноты, банковские кредиты, ATM, PIPE и размещения у фондов и
    банков, рефинансирование, реструктуризация долга. НО деньги от стратегического контрагента (государство,
    крупная корпорация, которая также клиент/партнёр) — это событие (доля в капитале или кредит).
  · корпоративное действие — выделение дочки, обмен акций, сплит, смена названия, смена спонсора SPAC.
  · упоминание без сделки — крупная компания или ведомство только упомянуты (клиент в списке, чужой иск,
    риск-факторы, общий рынок), сделки между ними и эмитентом в документе нет.
  · прочий шум — аренда офиса, процедурные документы, конференции, использование средств и т.п.
  · процедурные шаги регуляторов и госорганов — назначенное заседание комитета FDA, принятие заявки к рассмотрению,
    одобрение корпоративного прокси-соглашения, подача плана в комиссию — это прочий шум, не событие. Событие —
    только итоговое решение по продукту компании (одобрение, отказ, разрешение).
  · операционные обновления исследований (набор пациентов, начало дозирования, план сроков) — прочий шум.
    Событие — опубликованные результаты испытания (в т.ч. пилотного) или одобрение.
  · выкуп своих привилегированных акций или долга у инвестора — финансирование.
- "да" — событие: у эмитента новое или изменённое соглашение, решение или результат, способное повлиять на
  его бизнес. Сюда же относятся:
  · эмитент сам получает лицензию на чужой препарат или технологию и платит за неё (family «лицензия или
    коллаборация», money_direction «компания платит контрагенту»), даже если в том же документе есть финансирование;
  · эмитент получает деньги от того, что крупная компания купила частную компанию, в которой эмитент был
    акционером или сооснователем (family «выплата от продажи частной компании») — это НЕ M&A эмитента;
  · подтверждение или опровержение статуса поставщика крупного клиента (family «статус поставщика»).

Шаг 2. Для событий заполни остальные поля. Семейство (family) — по форме:
контракт (поставка, услуги, аренда мощностей, заказ, IDIQ, госконтракт); грант (госфинансирование проекта,
в т.ч. отбор для переговоров о гранте); лицензия или коллаборация; доля в капитале (контрагент покупает акции,
варранты как инвестиция); кредит (заём или гарантия кредита от государства или стратегического партнёра);
веха (результаты испытаний, одобрение FDA, запуск, первая продукция, платёж по милстоуну); программа или отбор;
меморандум или LOI; регуляторное решение; покупка эмитентом (эмитент платит поставщику/подрядчику);
совместное предприятие; урегулирование спора; спор (иск); статус поставщика (подтверждение или опровержение);
вложение эмитента в частную компанию; выплата от продажи частной компании; другое.
Характер (character): новое / изменение (продление, поправка, транш, расширение) / отмена.

Контрагент — реальная вторая сторона события, а не любая упомянутая компания. giant_is_party = true, только если
компания из поля «Искомое имя» действительно сторона события (дочки и подразделения считаются).

Суммы — в миллионах долларов, числом:
- guaranteed_musd: то, что контрагент безусловно должен или уже заплатил: аванс, твёрдый заказ, обязательство
  take-or-pay, «committed to pay», купленные акции, полученный милстоун. Для IDIQ, грантов «up to» и контрактов
  с опционами — только явно названная профинансированная сейчас сумма (например, первый заказ); если её нет, null.
  Не ставь 0 вместо null.
- ceiling_musd: максимум, включая «up to», милстоуны, опционы, потолок IDIQ, общую стоимость контракта.
  Если есть только одна твёрдая сумма, ceiling = guaranteed. Если ceiling меньше guaranteed, ceiling = guaranteed.
- Не бери суммы, не относящиеся к событию: выручку компании, оценки рынка, капитализацию, капекс эмитента.
- term_years: период, за который компания получает деньги или объём (не срок варрантов). Нет срока — null.
Если сумма не раскрыта, amount_disclosed = false и суммы null. Не выдумывай чисел.

summary_ru: 1–2 предложения по-русски, суть события с суммой и контрагентом, без оценок.
confidence: насколько ты уверен в is_event и family."""

TOOL = {
    "name": "record_event",
    "description": "Записать разметку документа",
    "input_schema": {
        "type": "object",
        "properties": {
            "is_event": {"type": "string", "enum": ["да", "нет", "M&A"]},
            "not_event_reason": {"type": ["string", "null"], "enum": NOT_EVENT + [None]},
            "family": {"type": ["string", "null"], "enum": FAMILIES + [None]},
            "character": {"type": ["string", "null"], "enum": ["новое", "изменение", "отмена", None]},
            "counterparty": {"type": ["string", "null"]},
            "counterparty_type": {"type": ["string", "null"], "enum": CP_TYPES + [None]},
            "giant_is_party": {"type": "boolean"},
            "money_direction": {"type": ["string", "null"], "enum": [
                "контрагент платит компании", "компания платит контрагенту", "контрагент вкладывает капитал",
                "без денег", None]},
            "amount_disclosed": {"type": "boolean"},
            "guaranteed_musd": {"type": ["number", "null"]},
            "ceiling_musd": {"type": ["number", "null"]},
            "term_years": {"type": ["number", "null"]},
            "binding": {"type": ["string", "null"], "enum": BINDING + [None]},
            "summary_ru": {"type": "string"},
            "confidence": {"type": "string", "enum": ["высокая", "средняя", "низкая"]},
        },
        "required": ["is_event", "giant_is_party", "amount_disclosed", "summary_ru", "confidence"],
    },
}


def excerpt(text, max_body=12000, max_ex=9000):
    p = re.split(r"(?m)^=== (.+?) ===$", text or "")
    main = "".join(p[i + 1] for i in range(1, len(p), 2) if p[i].startswith("MAIN"))
    ex = "".join(p[i + 1] for i in range(1, len(p), 2) if not p[i].startswith("MAIN"))
    m = re.search(r"Item\s+\d\.\d\d", main[1500:])
    body = main[1500 + m.start():] if m else main
    norm = lambda s: re.sub(r"[ \t]+", " ", re.sub(r"\n\s*\n+", "\n", s)).strip()
    body, ex = norm(body)[:max_body], norm(ex)[:max_ex]
    return body, ex


def build_doc(meta, text):
    body, ex = excerpt(text)
    return (f"Эмитент: {meta.get('company') or ''} ({meta.get('ticker') or 'без тикера'})\n"
            f"Дата: {meta.get('date')}\nПункты 8-K: {', '.join(meta.get('items') or [])}\n"
            f"Искомое имя (по нему документ нашёлся): {meta.get('giant')}\n\n"
            f"=== ТЕКСТ 8-K ===\n{body}\n\n=== ПРИЛОЖЕНИЯ (пресс-релиз) ===\n{ex or '(нет)'}")


FORCED = {}   # модель -> поддерживает ли принудительный вызов инструмента


KEYCHAIN_SERVICE = "anthropic-api-key"


def get_api_key():
    """Ключ берётся из Связки ключей macOS (служба anthropic-api-key); переменная окружения — запасной вариант."""
    import os, subprocess
    try:
        k = subprocess.run(["security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-w"],
                           capture_output=True, text=True, timeout=10).stdout.strip()
        if k.startswith("sk-ant-"):
            return k, "Связка ключей"
    except Exception:
        pass
    k = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    return (k, "переменная окружения") if k else (None, None)


def make_client():
    import anthropic
    key, src = get_api_key()
    if not key:
        sys.exit("Ключ не найден. Сохрани его в Связку ключей:\n"
                 "  security add-generic-password -U -a \"$USER\" -s anthropic-api-key -w\n"
                 "(вставь ключ дважды по запросу, символы не отображаются)")
    return anthropic.Anthropic(api_key=key)


def check_key():
    key, src = get_api_key()
    if not key:
        make_client()
    print(f"Ключ найден ({src}): {key[:10]}…{key[-4:]}")
    c = make_client()
    try:
        c.messages.create(model=MODELS["haiku"], max_tokens=5, messages=[{"role": "user", "content": "ok"}])
        print("Проверка: ключ работает.")
    except Exception as e:
        m = str(e)
        if "401" in m or "authentication" in m:
            print("Проверка: ключ НЕ принят — скорее всего, он удалён в консоли. Создай новый и сохрани его той же командой.")
        elif "credit" in m or "billing" in m:
            print("Проверка: ключ работает, но на балансе нет денег.")
        else:
            print("Проверка не прошла:", m[:200])


def call(client, model, doc):
    for attempt in range(6):
        forced = FORCED.get(model, True)
        try:
            r = client.messages.create(
                model=model, max_tokens=1500,
                system=[{"type": "text", "text": SYSTEM + "\n\nОтвечай только вызовом инструмента record_event.",
                         "cache_control": {"type": "ephemeral"}}],
                tools=[TOOL],
                tool_choice={"type": "tool", "name": "record_event"} if forced else {"type": "auto"},
                messages=[{"role": "user", "content": doc}])
            out = next((b.input for b in r.content if b.type == "tool_use"), None)
            if out is None:
                LAST_ERR[0] = "модель ответила текстом без record_event"
                continue
            u = r.usage
            out["_usage"] = {"in": u.input_tokens, "out": u.output_tokens,
                             "cache_read": getattr(u, "cache_read_input_tokens", 0) or 0,
                             "cache_write": getattr(u, "cache_creation_input_tokens", 0) or 0}
            return out
        except Exception as e:
            msg = str(e)
            LAST_ERR[0] = msg[:300]
            if "tool_choice" in msg and forced:
                FORCED[model] = False          # эта модель не умеет принудительный вызов: просим без принуждения
                continue
            if "400" in msg or "invalid_request_error" in msg:
                FATAL[0] = f"Запрос отклонён: {msg[:250]}"
                return None
            if any(x in msg for x in ("401", "authentication", "invalid x-api-key")):
                FATAL[0] = "Ключ не принят (удалён или неверный). Сохрани новый: security add-generic-password -U -a \"$USER\" -s anthropic-api-key -w"
                return None
            if any(x in msg for x in ("credit balance", "billing")):
                FATAL[0] = "На балансе нет денег: пополни на console.anthropic.com → Billing."
                return None
            if "404" in msg or "not_found" in msg:
                FATAL[0] = f"Модель {model} не найдена: {msg[:200]}"
                return None
            wait = 20 if ("429" in msg or "rate_limit" in msg) else 5
            if "529" in msg or "overloaded" in msg:
                wait = 30
            time.sleep(wait * (attempt + 1))
    return None


LAST_ERR = [None]
FATAL = [None]
WORKERS = [4]
FINAL = [False]


def run(items, model_key, workers=None):
    workers = workers or WORKERS[0]
    client = make_client()
    model = MODELS[model_key]
    cache_p = BASE / "labels" / f"llm_cache_{model_key}_{PROMPT_VERSION}.jsonl"
    cache = {}
    if cache_p.exists():
        for line in cache_p.read_text().splitlines():
            if line.strip():
                j = json.loads(line); cache[j["acc"]] = j
    todo = [it for it in items if it["acc"] not in cache]
    print(f"Модель {model}: всего {len(items)}, уже размечено {len(items) - len(todo)}, осталось {len(todo)}", flush=True)
    with open(cache_p, "a") as f, ThreadPoolExecutor(workers) as ex:
        futs = {ex.submit(call, client, model, it["doc"]): it for it in todo}
        for k, fu in enumerate(as_completed(futs), 1):
            it = futs[fu]; res = fu.result()
            if FATAL[0]:
                print("\nОСТАНОВКА:", FATAL[0]); ex.shutdown(wait=False, cancel_futures=True); sys.exit(1)
            if res is None:
                print(f"  не удалось: {it['acc']} — {LAST_ERR[0]}"); continue
            res["acc"] = it["acc"]; cache[it["acc"]] = res
            f.write(json.dumps(res, ensure_ascii=False) + "\n"); f.flush()
            if k % 25 == 0:
                print(f"  {k}/{len(todo)}", flush=True)
    tot = {"in": 0, "out": 0, "cache_read": 0, "cache_write": 0}
    for it in items:
        for k2 in tot:
            tot[k2] += cache.get(it["acc"], {}).get("_usage", {}).get(k2, 0)
    n = max(1, sum(1 for it in items if it["acc"] in cache))
    print(f"Токены на документ в среднем: вход {tot['in']/n:.0f}, из кэша {tot['cache_read']/n:.0f}, "
          f"запись в кэш {tot['cache_write']/n:.0f}, выход {tot['out']/n:.0f}")
    return cache


def load_meta():
    import pandas as pd
    d = pd.read_csv(BASE / "candidates_clean.csv", dtype={"accession": str}, keep_default_na=False, na_values=[""])
    return dict(zip(d.url, d.accession))


def eval_mode(model_key):
    url2acc = load_meta()
    pool = {r["url"]: r for r in json.loads((BASE / "site" / "pool.json").read_text())}
    files = ["labels/final20.csv"] if FINAL[0] else ["labels/labels50.csv", "labels/holdout30.csv"]
    gold = [g for f in files for g in csv.DictReader(open(BASE / f))]
    items = []
    for g in gold:
        acc = url2acc[g["url"]]
        meta = pool.get(g["url"], {"ticker": g["ticker"], "date": g["date"], "items": g["items"].split(","), "giant": g["giant"]})
        items.append({"acc": acc, "gold": g, "doc": build_doc(meta, (BASE / "texts" / f"{acc}.txt").read_text())})
    cache = run(items, model_key)
    near = lambda a, b: (a is None and b is None) or (a is not None and b is not None and abs(a - b) <= 0.1 * max(abs(b), 1e-9))
    num = lambda s: float(s) if s not in ("", None) else None
    s = {"real": 0, "fam": 0, "fam_n": 0, "ceil": 0, "guar": 0, "amt_n": 0}
    rows = []
    for it in items:
        g, m = it["gold"], cache.get(it["acc"])
        if not m:
            continue
        s["real"] += m["is_event"] == g["real"]
        if g["real"] == "да":
            s["fam_n"] += 1; s["fam"] += m.get("family") == g["family"]
            if num(g["ceil"]) is not None or num(g["guar"]) is not None or m.get("ceiling_musd") or m.get("guaranteed_musd"):
                s["amt_n"] += 1
                s["ceil"] += near(m.get("ceiling_musd"), num(g["ceil"]))
                s["guar"] += near(m.get("guaranteed_musd"), num(g["guar"]))
        ok = m["is_event"] == g["real"] and (g["real"] != "да" or m.get("family") == g["family"])
        rows.append((g["n"], g["ticker"], g["real"], g["family"], m["is_event"], m.get("family") or m.get("not_event_reason"),
                     g["guar"] or "-", m.get("guaranteed_musd"), g["ceil"] or "-", m.get("ceiling_musd"), "" if ok else "  <--"))
    for r in rows:
        print(f"#{r[0]:>2} {r[1]:6} ручн: {r[2]:3} {r[3][:22]:22} | модель: {r[4]:3} {(r[5] or '')[:22]:22} "
              f"гар {r[6]}/{r[7]} пот {r[8]}/{r[9]}{r[10]}")
    n = len(rows)
    print(f"\nСобытие / не событие / M&A: {s['real']} из {n}")
    print(f"Семейство у реальных событий: {s['fam']} из {s['fam_n']}")
    print(f"Суммы (±10%, пустое=пустое): гарантированная {s['guar']} из {s['amt_n']}, потолок {s['ceil']} из {s['amt_n']}")
    print("Это честная проверка: эти 20 событий не видели, когда писали инструкцию." if FINAL[0] else
          "Внимание: на этих 80 событиях подбиралась инструкция v2, проверка не честная. Честная: --final.")


def all_mode(model_key):
    url2acc = load_meta()
    pool = json.loads((BASE / "site" / "pool.json").read_text())
    items = []
    for r in pool:
        acc = url2acc.get(r["url"]); tp = BASE / "texts" / f"{acc}.txt"
        if acc and tp.exists():
            items.append({"acc": acc, "doc": build_doc(r, tp.read_text())})
    cache = run(items, model_key)
    out = {it["acc"]: {k: v for k, v in cache[it["acc"]].items() if k != "_usage"} for it in items if it["acc"] in cache}
    (BASE / "site" / f"llm_labels.json").write_text(json.dumps(out, ensure_ascii=False))
    print(f"Готово: размечено {len(out)} из {len(items)}. Файл site/llm_labels.json")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--eval", action="store_true")
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--check-key", action="store_true", help="проверить, что ключ найден и работает")
    ap.add_argument("--dry", action="store_true", help="показать пример запроса, без обращения к API")
    ap.add_argument("--model", default="haiku", choices=list(MODELS))
    ap.add_argument("--final", action="store_true", help="с --eval: проверка на 20 новых событиях (labels/final20.csv)")
    ap.add_argument("--workers", type=int, default=4, help="параллельных запросов; при ошибках лимита ставь 1–2")
    a = ap.parse_args()
    WORKERS[0] = a.workers
    FINAL[0] = a.final
    if a.check_key:
        check_key()
    elif a.dry:
        url2acc = load_meta(); g = next(csv.DictReader(open(BASE / "labels/holdout30.csv")))
        acc = url2acc[g["url"]]
        doc = build_doc({"ticker": g["ticker"], "date": g["date"], "items": g["items"].split(","), "giant": g["giant"]},
                        (BASE / "texts" / f"{acc}.txt").read_text())
        print(doc[:1500], "...\n\nдлина документа:", len(doc), "символов; инструкция:", len(SYSTEM), "символов")
    elif a.eval:
        eval_mode(a.model)
    elif a.all:
        all_mode(a.model)
    else:
        ap.print_help()
