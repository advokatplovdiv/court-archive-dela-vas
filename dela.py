"""
Сваляне на съдебни актове от dela.bg - за годините, в които ЕПЕП (ecase.justice.bg) няма текста.

Работи по опашка в plan.json, задача по задача, по реда им:
  {"court": "os_plovdiv", "court_id": 58, "case_years": [2019, ..., 2000], "before": "2020-01-01"}
За всяка година на делото и всеки вид акт (Решение, Определение, Присъда, Споразумение)
обхожда страниците с резултати на dela.bg и сваля текста на всеки акт с дата преди "before"
(по-новите се взимат от ЕПЕП в другите хранилища).

Преди опашката: празните актове от ЕПЕП (0 байта или само скрипт), записани в state/empty.txt
на хранилищата в EMPTY_REPOS, плюс old_empty.txt (записаните преди 11.12.2026). Сваля ги от
dela.bg/Acts/<номер на акта> в data/<съд>/<година>/ - същото име на съда като в основното хранилище.
Липсващите в dela.bg се записват в state/fill_missing.txt и не се търсят пак.

Една заявка на PAUSE секунди (3 по подразбиране). Данните: data/<court>/<година на акта>/.
Докъде е стигнал: state/dela.json. Вече свалените: *.ids до данните.
"""
import datetime as dt
import gzip
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import requests
from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
STATE = ROOT / "state"
PLAN = json.loads((ROOT / "plan.json").read_text(encoding="utf-8"))
BASE = "https://dela.bg"
DOC_TYPES = {"1": "Решение", "2": "Определение", "3": "Присъда", "4": "Споразумение"}
PAUSE = float(os.environ.get("PAUSE", "3.0"))          # секунди след всяка заявка
MAX_MINUTES = float(os.environ.get("MAX_MINUTES", "320"))
COMMIT_EVERY = 30 * 60
FAIL_LIMIT = 10
RETRY_FIRST = 2 * 60
RETRY_NEXT = 10 * 60
RUN_ID = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d-%H%M%S")
T0 = time.time()
LAST_COMMIT = time.time()
FAILS = 0
STOP = False
PAUSED_MIN = 0
EMPTY_REPOS = ["court-archive", "court-archive-2", "court-archive-varna", "court-archive-sgs",
               "court-archive-sofia", "court-archive-burgas", "court-archive-stzagora",
               "court-archive-pazardzhik", "court-archive-yambol", "court-archive-ruse",
               "court-archive-pleven", "court-archive-as-plovdiv", "court-archive-blagoevgrad"]
RAW = "https://raw.githubusercontent.com/advokatplovdiv/{}/main/state/empty.txt"
S = requests.Session()
S.headers["User-Agent"] = "court-archive (github.com/advokatplovdiv)"


def log(*a):
    print(*a, flush=True)


def time_left():
    return MAX_MINUTES * 60 - (time.time() - T0)


# ---------- имейл при пауза (същото като в scrape.py) ----------
LAST_MAIL = 0.0


def send_alert(subject, body, force=False):
    global LAST_MAIL
    sender = os.environ.get("MAIL_FROM", "")
    to = os.environ.get("MAIL_TO", "")
    pw = os.environ.get("GMAIL_APP_PASSWORD", "")
    if not (sender and to and pw):
        log("  (няма данни за имейл - не пращам)")
        return
    if not force and time.time() - LAST_MAIL < 3600:
        return
    try:
        import smtplib
        from email.mime.text import MIMEText
        repo = os.environ.get("GITHUB_REPOSITORY", "архив")
        run = os.environ.get("GITHUB_RUN_ID", "")
        link = f"https://github.com/{repo}/actions/runs/{run}" if run else ""
        msg = MIMEText(f"{body}\n\nХранилище: {repo}\n{link}\n", "plain", "utf-8")
        msg["Subject"] = subject
        msg["From"] = sender
        msg["To"] = to
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=60) as smtp:
            smtp.login(sender, pw)
            smtp.send_message(msg)
        LAST_MAIL = time.time()
        log("  изпратен имейл:", subject)
    except Exception as e:  # noqa
        log("  имейлът не тръгна:", e)


# ---------- заявки и защита при отказ ----------

def get(url):
    """Връща HTML или None. След FAIL_LIMIT поредни отказа - пауза 2 мин, после на 10 мин."""
    global FAILS
    for attempt in range(3):
        if STOP:
            return None
        try:
            r = S.get(url, timeout=120)
            time.sleep(PAUSE)
            if r.status_code == 200 and r.text:
                FAILS = 0
                return r.text
            if r.status_code == 404:              # няма такава страница - не е отказ
                FAILS = 0
                return ""
            log(f"  {r.status_code} {url}")
            break
        except requests.RequestException as e:
            log("  мрежова грешка:", e)
            time.sleep(10 * (attempt + 1))
    FAILS += 1
    if FAILS >= FAIL_LIMIT:
        wait_server(url)
    return None


def wait_server(url):
    global FAILS, PAUSED_MIN, STOP
    log(f"ПАУЗА: {FAILS} поредни отказа на dela.bg")
    send_alert("Архив dela.bg: ПАУЗА - сайтът отказва",
               f"{FAILS} поредни отказа от dela.bg.\nСкриптът чака 2 минути, после пробва на всеки 10 минути.")
    commit(f"ПАУЗА - dela.bg отказва {RUN_ID}")
    wait = RETRY_FIRST
    while time_left() > wait + 300:
        log(f"  пауза {wait // 60} минути и проба")
        time.sleep(wait)
        PAUSED_MIN += wait // 60
        try:
            r = S.get(url, timeout=120)
            if r.status_code == 200 and r.text:
                log(f"  dela.bg пак отговаря (пауза общо {PAUSED_MIN} мин)")
                FAILS = 0
                return
        except requests.RequestException:
            pass
        wait = RETRY_NEXT
    log("  dela.bg още отказва, а времето свършва - спирам")
    STOP = True


# ---------- страници ----------

def list_url(court_id, year, doc_type, page):
    return (f"{BASE}/CourtDocuments/Search/{page}?CourtId={court_id}&CaseTypeId=0&CaseNumber="
            f"&CaseYear={year}&DocumentTypeId={doc_type}&DocumentNumber=&JudgeName=&LawId=0"
            f"&LawArticle=&TextSearch=")


def parse_list(html):
    """Редове от таблицата: дата, вид акт, вид дело, № / година, съд, guid."""
    soup = BeautifulSoup(html, "html.parser")
    rows = []
    for tr in soup.select("table.court-document-results tbody tr"):
        td = tr.find_all("td")
        a = tr.find("a", href=re.compile(r"^/Acts/"))
        if len(td) < 6 or not a:
            continue
        no = td[3].get_text(" ", strip=True)
        m = re.match(r"(\d+)\s*/\s*(\d{4})", no)
        rows.append({
            "act_date": td[0].get_text(strip=True),
            "act_kind": td[1].get_text(strip=True),
            "case_kind": td[2].get_text(strip=True),
            "case_no": m.group(1) if m else no,
            "case_year": m.group(2) if m else "",
            "court_name": td[4].get_text(strip=True),
            "guid": a["href"].split("/Acts/")[1].strip().lower(),
        })
    return rows


def to_date(s):
    try:
        return dt.datetime.strptime(s, "%d.%m.%Y").date()
    except ValueError:
        return None


def parse_act(html):
    """Текстът на акта (article.external-content) и данните над него."""
    soup = BeautifulSoup(html, "html.parser")
    art = soup.select_one("article.external-content")
    if not art:
        return None
    for t in art(["script", "style"]):
        t.decompose()
    for br in art.find_all("br"):
        br.replace_with("\n")
    for t in art.find_all(["p", "div", "h1", "h2", "h3", "h4", "h5", "h6", "li", "tr", "table"]):
        t.append("\n")
    text = art.get_text("")
    text = re.sub(r"[ \t\xa0]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n\n", text).strip()
    meta = {}
    main = soup.select_one("main")
    if main:
        h1 = main.find("h1")
        meta["title"] = h1.get_text(" ", strip=True) if h1 else ""
        info = main.find("div", class_="container")
        if info:
            s = info.get_text(" ", strip=True)
            for key, pat in (("act_no", r"Номер на акта:\s*(\S+)"),
                             ("judge", r"Съдия:\s*(.+?)(?:\s+Дело:|$)"),
                             ("case_id", r"Дело:\s*(\d+)"),
                             ("in_force", r"в сила от\s*([^)]+)\)")):
                m = re.search(pat, s)
                if m:
                    meta[key] = m.group(1).strip()
    return text, meta


# ---------- съхранение ----------

class Store:
    def __init__(self, court):
        self.court = court
        self.dir = DATA / court
        self.done = set()
        for ids in self.dir.glob("*/*.ids"):
            self.done.update(ids.read_text().split())
        self.files = {}
        log(f"{court}: вече свалени {len(self.done)} акта")

    def add(self, rec):
        year = rec["act_date"][-4:] if re.search(r"\d{4}$", rec["act_date"]) else "unknown"
        if year not in self.files:
            d = self.dir / year
            d.mkdir(parents=True, exist_ok=True)
            base = d / RUN_ID
            self.files[year] = (gzip.open(f"{base}.jsonl.gz", "at", encoding="utf-8"),
                                open(f"{base}.ids", "a"))
        gz, ids = self.files[year]
        gz.write(json.dumps(rec, ensure_ascii=False) + "\n")
        ids.write(rec["guid"] + "\n")
        self.done.add(rec["guid"])

    def flush(self):
        for gz, ids in self.files.values():
            gz.close()
            ids.close()
        self.files = {}


STORES = {}
ST = {}


def load_state():
    p = STATE / "dela.json"
    if p.exists():
        return json.loads(p.read_text())
    return {"task": 0, "year_i": 0, "type_i": 0, "page": 1, "done_tasks": []}


def save_state():
    STATE.mkdir(exist_ok=True)
    (STATE / "dela.json").write_text(json.dumps(ST, ensure_ascii=False, indent=1))


def push_safe(paths, msg):
    subprocess.run(["git", "add", "-A", *paths], cwd=ROOT)
    if subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=ROOT).returncode == 0:
        return
    subprocess.run(["git", "commit", "-q", "-m", msg], cwd=ROOT)
    for i in range(6):
        subprocess.run(["git", "pull", "-q", "--rebase", "-X", "theirs"], cwd=ROOT)
        if subprocess.run(["git", "push", "-q"], cwd=ROOT).returncode == 0:
            return
        time.sleep(10 * (i + 1))
    log("ВНИМАНИЕ: не успях да запиша в GitHub")


def commit(msg):
    global LAST_COMMIT
    for s in STORES.values():
        s.flush()
    save_state()
    if os.environ.get("GITHUB_ACTIONS"):
        push_safe(["data", "state"], msg)
    LAST_COMMIT = time.time()


# ---------- основен цикъл ----------

def fetch_act(task, store, r):
    html = get(f"{BASE}/Acts/{r['guid']}")
    if html is None:
        return False
    parsed = parse_act(html)
    if parsed is None:
        log(f"  {r['guid']}: няма текст на страницата")
        return True       # страницата е там, но без текст - не е отказ
    text, meta = parsed
    rec = dict(r, **meta, court=task["court"], source="dela.bg", fmt="dela", text=text,
               fetched=dt.date.today().isoformat())
    store.add(rec)
    if time.time() - LAST_COMMIT > COMMIT_EVERY:
        commit(f"dela.bg: междинно записване {RUN_ID}")
    return True


def run_task(task):
    """Връща True, ако задачата е завършена."""
    court = task["court"]
    store = STORES.setdefault(court, Store(court))
    before = dt.date.fromisoformat(task.get("before", "2020-01-01"))
    years = task["case_years"]
    types = task.get("doc_types", list(DOC_TYPES))
    while ST["year_i"] < len(years):
        year = years[ST["year_i"]]
        while ST["type_i"] < len(types):
            dtp = types[ST["type_i"]]
            while True:
                if time_left() < 300 or STOP:
                    return False
                html = get(list_url(task["court_id"], year, dtp, ST["page"]))
                if html is None:
                    if STOP:
                        return False
                    # 503 от търсачката на dela.bg: не спира пускането, а чака и пробва пак
                    # (след FAIL_LIMIT поредни get() сам прави пауза 2/10 мин)
                    log("  търсачката не отговори - пауза 60 сек и пак")
                    time.sleep(60)
                    continue
                rows = parse_list(html)
                new = [r for r in rows if r["guid"] not in store.done
                       and (to_date(r["act_date"]) or before) < before]
                log(f"{court} дело {year} {DOC_TYPES.get(dtp, dtp)} стр. {ST['page']}: "
                    f"{len(rows)} реда, нови преди {before.year} г.: {len(new)}")
                for r in new:
                    if time_left() < 300 or STOP:
                        return False
                    fetch_act(task, store, r)
                if len(rows) < 20:
                    break
                ST["page"] += 1
                save_state()
            ST["type_i"] += 1
            ST["page"] = 1
        ST["year_i"] += 1
        ST["type_i"] = 0
        log(f"{court}: година на делото {year} - готова")
        commit(f"dela.bg: {court} дела от {year} г. - готово {RUN_ID}")
    return True


def build_old_empty():
    """Еднократно: празните, записани като текст преди 11.12.2026 (HTML само със скрипта f5_cspm).
    Клонира всяко хранилище (само последната версия), преглежда данните и записва old_empty.txt."""
    import shutil
    import tempfile
    out, seen = [], set()
    for repo in EMPTY_REPOS:
        tmp = Path(tempfile.mkdtemp())
        r = subprocess.run(["git", "clone", "-q", "--depth", "1",
                            f"https://github.com/advokatplovdiv/{repo}.git", str(tmp / "r")])
        if r.returncode != 0:
            log(f"  {repo}: не се клонира - old_empty.txt не се прави сега")
            shutil.rmtree(tmp, ignore_errors=True)
            return False
        n = 0
        for f in sorted((tmp / "r" / "data").glob("*/*/*.jsonl.gz")):
            try:
                with gzip.open(f, "rt", encoding="utf-8") as fh:
                    for line in fh:
                        try:
                            d = json.loads(line)
                        except ValueError:
                            continue
                        if "f5_cspm" in (d.get("text") or "")[:300] and d.get("guid") not in seen:
                            seen.add(d["guid"])
                            out.append("\t".join([d.get("court", ""), d.get("act_date", ""), d.get("case_kind", ""),
                                                  f"{d.get('case_no', '')}/{d.get('case_year', '')}", d["guid"]]))
                            n += 1
            except (OSError, EOFError) as e:
                log(f"  {f.name}: {e}")
        log(f"  {repo}: празни записани като текст {n}")
        shutil.rmtree(tmp, ignore_errors=True)
    (ROOT / "old_empty.txt").write_text("\n".join(out) + "\n", encoding="utf-8")
    log(f"old_empty.txt: {len(out)} акта")
    return True


FILL_FROM = dt.date(2021, 1, 1)   # празните от ЕПЕП се досвалят само от 2021 г. насам (Колио, 11.12)


def empty_list():
    """Всички празни актове: old_empty.txt + state/empty.txt на всяко хранилище. Ред: съд, дата, вид, дело, guid."""
    lines = []
    old = ROOT / "old_empty.txt"
    if not old.exists() and os.environ.get("GITHUB_ACTIONS") and build_old_empty():
        push_safe(["old_empty.txt"], f"dela.bg: списък на празните от ЕПЕП {RUN_ID}")
    if old.exists():
        lines += old.read_text(encoding="utf-8").splitlines()
    for repo in EMPTY_REPOS:
        try:
            r = requests.get(RAW.format(repo), timeout=60)
            if r.status_code == 200:
                lines += r.text.splitlines()
        except requests.RequestException as e:
            log(f"  {repo}: empty.txt не се чете ({e})")
    out, seen = [], set()
    for ln in lines:
        p = ln.split("\t")
        if len(p) < 5 or p[4] in seen:
            continue
        seen.add(p[4])
        out.append(p)
    return out


def run_fill():
    """Сваля от dela.bg празните в ЕПЕП актове. Връща True, ако всички са минати."""
    missing_f = STATE / "fill_missing.txt"
    missing = set(missing_f.read_text().split()) if missing_f.exists() else set()
    todo = []
    for court, date, kind, case, guid in (p[:5] for p in empty_list()):
        d = to_date(date)
        if d and d < FILL_FROM:
            continue
        if court not in STORES:
            STORES[court] = Store(court)
        store = STORES[court]
        if guid not in store.done and guid not in missing:
            todo.append((court, date, kind, case, guid))
    log(f"Празни за досваляне от dela.bg: {len(todo)}")
    for i, (court, date, kind, case, guid) in enumerate(todo):
        if time_left() < 300 or STOP:
            return False
        html = get(f"{BASE}/Acts/{guid}")
        if html is None:
            continue
        parsed = parse_act(html) if html else None
        if not parsed or not parsed[0]:
            STATE.mkdir(exist_ok=True)
            with open(missing_f, "a") as f:
                f.write(guid + "\n")
            continue
        text, meta = parsed
        no, _, year = case.partition("/")
        rec = dict(act_date=date, case_kind=kind, case_no=no, case_year=year, guid=guid, **meta,
                   court=court, source="dela.bg", fmt="dela", empty_in_epep=True, text=text,
                   fetched=dt.date.today().isoformat())
        STORES[court].add(rec)
        if (i + 1) % 500 == 0:
            log(f"  празни: {i + 1}/{len(todo)}")
        if time.time() - LAST_COMMIT > COMMIT_EVERY:
            commit(f"dela.bg: празни от ЕПЕП - междинно записване {RUN_ID}")
    return True


def main():
    global ST
    ST = load_state()
    log(f"dela.bg, пускане {RUN_ID}, пауза {PAUSE} сек, време {MAX_MINUTES} мин")
    if os.environ.get("NO_FILL") != "1" and run_fill() and STORES:
        commit(f"dela.bg: празни от ЕПЕП {RUN_ID}")
    while ST["task"] < len(PLAN) and time_left() > 300 and not STOP:
        task = PLAN[ST["task"]]
        log(f"Задача {ST['task'] + 1}/{len(PLAN)}: {task['court']}")
        if run_task(task):
            ST["done_tasks"].append(task["court"])
            ST.update(task=ST["task"] + 1, year_i=0, type_i=0, page=1)
            save_state()
        else:
            break
    commit(f"dela.bg: {RUN_ID}" + (f" (паузи {PAUSED_MIN} мин)" if PAUSED_MIN else ""))
    if ST["task"] >= len(PLAN):
        log("Всички задачи в plan.json са готови.")
    if PAUSED_MIN or STOP:
        send_alert("Архив dela.bg: пускането приключи с пауза",
                   f"Паузи общо {PAUSED_MIN} мин." + (" Сайтът отказваше до края." if STOP else ""),
                   force=True)
        sys.exit(1)


if __name__ == "__main__":
    main()
