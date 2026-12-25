#!/usr/bin/env python3
"""WorkTime release check on a real phone, over adb.

Installs the previous release and the new build on a phone, checks what only a real phone shows,
runs the instrumented tests (app/src/androidTest) on it, and collects everything into
results/<time>/ plus results/<time>.tar.gz to send back.

Stages (default: all, in this order):
  info      phone, Android / e/OS version, screen, mail apps
  upgrade   previous version with test data -> new build installed over it: every table and row kept
  screens   every tab and every Settings page opens, a screenshot of each (English, German)
  sync      phone <-> a simulated desktop through the real folder picker: new, deleted, conflicting record
  scenarios the steps in testData.json (e.g. the sick-leave mail in the real mail app)
  secrets   the values testData.json calls secret are in no file of the app or the sync folder
  tests     the instrumented tests, on this phone (they replace the app's data)

Nothing here knows a feature: the test data, the sync records and the scenarios are in
testData.json, the texts come from the app's strings.xml.

The APKs are a test build with its own package name (<package>.devicetest, see makeBundle.sh): a
separate app next to the real WorkTime. Only that app is installed, reset and removed at the end; the
real WorkTime and its data are never touched.

Usage:  python3 deviceTest.py [--only upgrade,sync] [--serial SERIAL]
Needs:  adb in PATH (or ADB=/path/to/adb), python3 >= 3.9, phone with USB debugging on, and next
        to this script: apks/{previous,new,tests}.apk, strings/{en,de}.xml (the bundle has them all;
        in the repository the strings are read from app/src/main/res).
"""
import argparse
import copy
import datetime as dt
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import time
import traceback
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None

HERE = Path(__file__).resolve().parent
STAGES = ["info", "upgrade", "screens", "sync", "scenarios", "secrets", "tests"]
TMP = "/data/local/tmp/wt_test_file"

serial = None
out_dir: Path = None
apks: Path = None
config: dict = {}
strings: dict = {}
results = []
shot_no = 0
TEST_SUFFIX = ".devicetest"  # the same as tools/deviceTest/testPackage.gradle
PKG = ""
ACTIVITY = ""


# ---------------------------------------------------------------- strings.xml

def unescape_android(s):
    """Android resource escapes: \\' \\" \\n \\t \\@ \\?, and surrounding quotes."""
    s = s.strip()
    if len(s) >= 2 and s[0] == s[-1] == '"':
        s = s[1:-1]
    return re.sub(r"\\(.)", lambda m: {"n": "\n", "t": "\t"}.get(m.group(1), m.group(1)), s)


def read_strings(path):
    """{name: text} and {name: {quantity: text}} for plurals."""
    out = {}
    root = ET.parse(path).getroot()
    for el in root:
        name = el.get("name")
        if el.tag == "string":
            out[name] = unescape_android("".join(el.itertext()))
        elif el.tag == "plurals":
            out[name] = {item.get("quantity"): unescape_android("".join(item.itertext())) for item in el.findall("item")}
    return out


def load_strings(given):
    candidates = [Path(given)] if given else [HERE / "strings", HERE.parent.parent / "app" / "src" / "main" / "res"]
    for d in candidates:
        if (d / "en.xml").exists():
            return {"en": read_strings(d / "en.xml"), "de": read_strings(d / "de.xml")}
        if (d / "values" / "strings.xml").exists():
            return {"en": read_strings(d / "values" / "strings.xml"), "de": read_strings(d / "values-de" / "strings.xml")}
    sys.exit(f"strings.xml not found (looked in {', '.join(map(str, candidates))}); use --strings")


def L(key):
    """A string in both languages (plurals: every form): the phone may show either."""
    out = []
    for lang in ("en", "de"):
        v = strings[lang].get(key)
        if v is None:
            continue
        out += list(v.values()) if isinstance(v, dict) else [v]
    if not out:
        raise KeyError(f"no string '{key}' in strings.xml")
    return out


def fmt(s, *args):
    for i, a in enumerate(args, 1):
        s = re.sub(rf"%{i}\$[ds]", str(a), s)
    if len(args) == 1:
        s = re.sub(r"%[ds]", str(args[0]), s)
    return s


def F(key, *args, count=None):
    """Formatted string in both languages; [count] picks the plural form."""
    out = []
    for lang in ("en", "de"):
        v = strings[lang][key]
        if isinstance(v, dict):
            v = v.get("one") if count == 1 and "one" in v else v.get("other")
        out.append(fmt(v, *args))
    return out


def label(ref):
    """A UI reference from testData.json: a string key, or {"text": "literal"}."""
    if isinstance(ref, dict):
        return [ref["text"]]
    return L(ref)


# ---------------------------------------------------------------- adb helpers

def adb_cmd(*args):
    exe = os.environ.get("ADB") or shutil.which("adb") or "adb"
    return [exe] + (["-s", serial] if serial else []) + list(args)


def adb(*args, check=True, timeout=120, binary=False):
    p = subprocess.run(adb_cmd(*args), capture_output=True, timeout=timeout)
    if check and p.returncode != 0:
        raise RuntimeError(f"adb {' '.join(args)} failed: {p.stderr.decode(errors='replace').strip() or p.stdout.decode(errors='replace').strip()}")
    return p.stdout if binary else p.stdout.decode(errors="replace")


def sh(cmd, check=False, timeout=120):
    return adb("shell", cmd, check=check, timeout=timeout).strip()


def quote(s):
    return "'" + s.replace("'", "'\\''") + "'"


def run_as(cmd):
    return sh(f"run-as {PKG} sh -c {quote(cmd)}")


def pull_app_file(rel, local):
    data = adb("exec-out", f"run-as {PKG} cat {rel}", binary=True, check=False)
    if data.startswith(b"run-as:") or data.startswith(b"cat:"):
        return False
    Path(local).write_bytes(data)
    return True


def push_app_file(local, rel):
    adb("push", str(local), TMP)
    sh(f"chmod 644 {TMP}")
    r = run_as(f"cat {TMP} > {rel}")
    sh(f"rm -f {TMP}")
    if r:
        raise RuntimeError(f"writing {rel} into the app failed: {r}")


def sdk():
    return int(sh("getprop ro.build.version.sdk") or 0)


def phone_now_ms():
    try:
        return int(sh("date +%s")) * 1000
    except ValueError:
        return int(time.time() * 1000)


def phone_zone():
    z = sh("getprop persist.sys.timezone")
    if z and ZoneInfo:
        try:
            return ZoneInfo(z)
        except Exception:
            pass
    return None



def installed():
    return f"package:{PKG}" in sh(f"pm list packages {PKG}").split()


def install(name, replace=False):
    path = apks / name
    p = subprocess.run(adb_cmd("install", *(["-r"] if replace else []), str(path)), capture_output=True, timeout=300)
    text = (p.stdout + p.stderr).decode(errors="replace").strip()
    return p.returncode == 0 and "Success" in text, text.splitlines()[-1] if text else ""


def set_language(tag):
    """The app's language (Android 13+); older phones show the phone's language."""
    if sdk() >= 33:
        sh(f"cmd locale set-app-locales {PKG} --locales {tag}")
        return True
    return False


def prepare_app():
    if sdk() >= 33:
        sh(f"pm grant {PKG} android.permission.POST_NOTIFICATIONS")
    set_language("en-US")


def launch(wait=4):
    sh("input keyevent KEYCODE_WAKEUP")
    sh("wm dismiss-keyguard")
    sh(f"am start -W -n {ACTIVITY}")
    time.sleep(wait)


def stop():
    sh(f"am force-stop {PKG}")
    time.sleep(1)


def wait_for(cond, timeout, every=1.0, what="condition"):
    end = time.time() + timeout
    while time.time() < end:
        v = cond()
        if v:
            return v
        time.sleep(every)
    raise TimeoutError(f"timed out after {timeout} s waiting for {what}")


def crashes():
    text = sh("logcat -b crash -d")
    return text if PKG in text else ""


# ---------------------------------------------------------------- results

class StepFailed(Exception):
    pass


def record(stage, step, status, detail=""):
    results.append({"stage": stage, "step": step, "status": status, "detail": str(detail)})
    mark = {"PASS": "ok  ", "FAIL": "FAIL", "WARN": "warn", "SKIP": "skip", "INFO": "info"}[status]
    print(f"  [{mark}] {step}" + (f": {str(detail)[:200]}" if detail else ""), flush=True)


def check(stage, step, cond, detail="", warn=False):
    record(stage, step, "PASS" if cond else ("WARN" if warn else "FAIL"), detail)
    return cond


def no_crash(stage, where):
    c = crashes()
    check(stage, f"no crash {where}", not c, c[-1500:])
    sh("logcat -b crash -c")


def evidence(name):
    """Screenshot + UI tree of the screen now."""
    global shot_no
    shot_no += 1
    base = out_dir / "screens" / f"{shot_no:03d}-{re.sub(r'[^A-Za-z0-9_.-]+', '_', name)[:80]}"
    base.parent.mkdir(parents=True, exist_ok=True)
    try:
        png = adb("exec-out", "screencap -p", binary=True, check=False)
        if png.startswith(b"\x89PNG"):
            base.with_suffix(".png").write_bytes(png)
        xml = dump_xml()
        if xml:
            base.with_suffix(".xml").write_text(xml, encoding="utf-8")
    except Exception as e:  # evidence must never stop a test
        print(f"    (could not save evidence: {e})")
    return base


# ---------------------------------------------------------------- UI automation (uiautomator dump)

class Node:
    def __init__(self, el, parent):
        self.parent = parent
        self.text = el.get("text") or ""
        self.desc = el.get("content-desc") or ""
        self.cls = el.get("class") or ""
        self.pkg = el.get("package") or ""
        self.clickable = el.get("clickable") == "true"
        m = re.findall(r"\d+", el.get("bounds") or "")
        self.bounds = tuple(map(int, m)) if len(m) == 4 else (0, 0, 0, 0)

    @property
    def center(self):
        x1, y1, x2, y2 = self.bounds
        return (x1 + x2) // 2, (y1 + y2) // 2

    def clickable_self_or_parent(self):
        n = self
        while n is not None:
            if n.clickable:
                return n
            n = n.parent
        return None

    def __repr__(self):
        return f"<{self.cls.split('.')[-1]} {self.text or self.desc!r} {self.bounds}>"


def dump_xml():
    for _ in range(4):
        r = sh("uiautomator dump /sdcard/wt_ui.xml", timeout=60)
        if "dumped" in r.lower():
            return adb("exec-out", "cat /sdcard/wt_ui.xml", check=False)
        time.sleep(1.5)
    return ""


def parse_nodes(xml):
    if not xml.strip().startswith("<"):
        return []
    try:
        root = ET.fromstring(xml[xml.index("<"):])
    except ET.ParseError:
        return []
    out = []

    def walk(el, parent):
        for child in el:
            if child.tag == "node":
                n = Node(child, parent)
                out.append(n)
                walk(child, n)
    walk(root, None)
    return out


def nodes():
    return parse_nodes(dump_xml())


def front_package(ns=None):
    ns = nodes() if ns is None else ns
    return ns[0].pkg if ns else ""


def matches(node, wanted, exact=True):
    for t in (node.text, node.desc):
        if not t:
            continue
        for w in wanted:
            if isinstance(w, re.Pattern):
                if w.search(t):
                    return True
            elif (t.strip() == w.strip()) if exact else (w.lower() in t.lower()):
                return True
    return False


def find(wanted, exact=True, ns=None):
    for n in ns if ns is not None else nodes():
        if matches(n, wanted, exact):
            return n
    return None


_size = None


def screen_size():
    global _size
    if _size is None:
        m = re.search(r"(\d+)x(\d+)", (sh("wm size").splitlines() or [""])[-1])
        _size = (int(m.group(1)), int(m.group(2))) if m else (1080, 2340)
    return _size


def scroll(down=True):
    w, h = screen_size()
    y1, y2 = (int(h * 0.70), int(h * 0.35)) if down else (int(h * 0.35), int(h * 0.70))
    sh(f"input swipe {w // 2} {y1} {w // 2} {y2} 350")
    time.sleep(0.8)


def tap(node):
    x, y = node.center
    sh(f"input tap {x} {y}")
    time.sleep(1.2)


def find_scrolling(wanted, exact=True, timeout=8, scrolls=6):
    end = time.time() + timeout
    while True:
        n = find(wanted, exact)
        if n:
            return n
        if time.time() > end:
            break
        time.sleep(1)
    for _ in range(scrolls):
        scroll(True)
        n = find(wanted, exact)
        if n:
            return n
    for _ in range(scrolls * 2):  # and back up
        scroll(False)
        n = find(wanted, exact)
        if n:
            return n
    return None


def tap_text(wanted, what=None, exact=True, timeout=8):
    n = find_scrolling(wanted, exact, timeout)
    if not n:
        raise StepFailed(f"not on screen: {what or wanted}")
    tap(n)
    return n


def tab_bar(ns):
    """The bottom tabs on screen, left to right: nodes showing a tab_* string in the lowest 15 %."""
    h = screen_size()[1]
    keys = [k for k in strings["en"] if k.startswith("tab_")]
    names = {t: k for k in keys for t in L(k)}
    hits = [n for n in ns if (n.text or n.desc).strip() in names and n.bounds[1] > h * 0.85]
    seen, out = set(), []
    for n in sorted(hits, key=lambda n: n.bounds[0]):
        k = names[(n.text or n.desc).strip()]
        if k not in seen:
            seen.add(k)
            out.append((k, n))
    return out


def tab(key):
    def lowest():
        hits = [n for n in nodes() if matches(n, L(key))]
        return max(hits, key=lambda n: n.bounds[1]) if hits else None
    tap(wait_for(lowest, 10, what=f"tab {key}"))


def at_tabs(ns=None):
    return len(tab_bar(nodes() if ns is None else ns)) >= 3


def to_tabs():
    """Back to the screen with the tab bar (from a sub-page, a sheet or another app)."""
    for _ in range(5):
        if front_package() == PKG and at_tabs():
            return
        launch(1.5)
        if at_tabs():
            return
        back()
    raise StepFailed("can't get back to the tab bar")


def settings_tab_key():
    return config.get("settingsTab", "tab_settings")


def settings_page(key):
    to_tabs()
    tab(settings_tab_key())
    tap_text(label(key), key)


def back():
    sh("input keyevent KEYCODE_BACK")
    time.sleep(1)


def type_into_field(text):
    field = wait_for(lambda: next((n for n in nodes() if "EditText" in n.cls), None), 8, what="a text field")
    tap(field)
    sh("input keyevent KEYCODE_MOVE_END")
    for _ in range(60):
        sh("input keyevent KEYCODE_DEL")
    sh("input text " + quote(text.replace(" ", "%s")))
    time.sleep(0.8)


# ---------------------------------------------------------------- database

def pull_db(dest):
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    name = config.get("database", "worktime.db")
    for suffix in ("", "-wal", "-shm"):
        f = dest / (name + suffix)
        if f.exists():
            f.unlink()
        pull_app_file(f"databases/{name}{suffix}", f)
    db = dest / name
    if not db.exists() or db.stat().st_size == 0:
        raise StepFailed("could not read the app's database (run-as: the APKs must be debug builds)")
    return db


def push_db(db):
    con = sqlite3.connect(db)
    con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    con.execute("PRAGMA journal_mode=DELETE")
    con.close()
    name = config.get("database", "worktime.db")
    run_as(f"rm -f databases/{name}-wal databases/{name}-shm databases/{name}-journal")
    push_app_file(db, f"databases/{name}")


def query(db, sql, *args):
    con = sqlite3.connect(db)
    try:
        return con.execute(sql, args).fetchall()
    finally:
        con.close()


def wait_app_db(timeout=40):
    name = config.get("database", "worktime.db")
    wait_for(lambda: name in run_as("ls databases 2>/dev/null"), timeout, what="the app's database")
    time.sleep(3)


def user_tables(con):
    return [r[0] for r in con.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' "
        "AND name NOT IN ('android_metadata', 'room_master_table') ORDER BY name")]


def snapshot(db):
    """Every table: its columns and all its rows (as sorted tuples), plus the DB version."""
    con = sqlite3.connect(db)
    out = {"version": con.execute("PRAGMA user_version").fetchone()[0], "tables": {}}
    for t in user_tables(con):
        cols = [r[1] for r in con.execute(f"PRAGMA table_info({t})")]
        rows = con.execute(f"SELECT {','.join(map(qid, cols))} FROM {qid(t)}").fetchall()
        out["tables"][t] = {"columns": cols, "rows": [dict(zip(cols, r)) for r in rows]}
    con.close()
    return out


def qid(name):
    return '"' + name.replace('"', '""') + '"'


def compare(before, after):
    """What the upgrade lost: tables, columns, rows (compared on the columns the old table had)."""
    problems = []
    for t, b in before["tables"].items():
        a = after["tables"].get(t)
        if a is None:
            problems.append(f"table {t} gone")
            continue
        gone = [c for c in b["columns"] if c not in a["columns"]]
        if gone:
            problems.append(f"{t}: columns gone {gone}")
        shared = [c for c in b["columns"] if c in a["columns"]]
        key = lambda r: json.dumps([r.get(c) for c in shared], default=str)
        rb, ra = sorted(map(key, b["rows"])), sorted(map(key, a["rows"]))
        if len(rb) != len(ra):
            problems.append(f"{t}: {len(rb)} rows before, {len(ra)} after")
        elif rb != ra:
            diff = [r for r in rb if r not in ra][:3]
            problems.append(f"{t}: rows changed, e.g. {diff}")
    return problems


# ---------------------------------------------------------------- test data (testData.json)

class Template:
    """Values in testData.json, relative to the phone's today:
         @date(-3)          a date, days from today (ISO)
         @workday(-1)       the n-th weekday (Mon-Fri) before (-) or after (+) today
         @ms(workday(-1) 08:00)   epoch milliseconds of that day and time, phone time zone
         @first(places.id)  a value from a row the app made itself (first by rowid)
    """

    def __init__(self, today, zone, db=None):
        self.today, self.zone, self.db = today, zone, db

    def day(self, expr):
        m = re.fullmatch(r"\s*(date|workday)\(([+-]?\d+)\)\s*", expr)
        if not m:
            raise ValueError(f"bad day '{expr}'")
        n = int(m.group(2))
        if m.group(1) == "date":
            return self.today + dt.timedelta(days=n)
        d, step, left = self.today, (1 if n > 0 else -1), abs(n)
        while left:
            d += dt.timedelta(days=step)
            if d.weekday() < 5:
                left -= 1
        return d

    def value(self, v):
        if not isinstance(v, str) or not v.startswith("@"):
            return v
        m = re.fullmatch(r"@(date|workday)\(([+-]?\d+)\)", v)
        if m:
            return self.day(f"{m.group(1)}({m.group(2)})").isoformat()
        m = re.fullmatch(r"@ms\((.+)\s+(\d\d):(\d\d)\)", v)
        if m:
            d = self.day(m.group(1))
            t = dt.datetime(d.year, d.month, d.day, int(m.group(2)), int(m.group(3)), tzinfo=self.zone)
            return int(t.timestamp() * 1000)
        m = re.fullmatch(r"@first\((\w+)\.(\w+)\)", v)
        if m:
            r = query(self.db, f"SELECT {qid(m.group(2))} FROM {qid(m.group(1))} ORDER BY rowid LIMIT 1")
            if not r:
                raise ValueError(f"{v}: the app made no row in {m.group(1)}")
            return r[0][0]
        raise ValueError(f"unknown template {v}")

    def expand(self, obj):
        if isinstance(obj, dict):
            return {k: self.expand(v) for k, v in obj.items()}
        if isinstance(obj, list):
            return [self.expand(v) for v in obj]
        return self.value(obj)


def seed(db, stage):
    """Writes testData.json's rows into the app's database, into the columns this version has."""
    tpl = Template(dt.date.fromtimestamp(phone_now_ms() / 1000), phone_zone(), db)
    con = sqlite3.connect(db)
    tables = set(user_tables(con))
    skipped_tables, dropped, failed, written = [], {}, [], 0
    for t, rows in config["seed"].items():
        if t not in tables:
            skipped_tables.append(t)
            continue
        cols = {r[1] for r in con.execute(f"PRAGMA table_info({qid(t)})")}
        for row in tpl.expand(rows):
            for c in row:
                if c not in cols:
                    dropped.setdefault(t, set()).add(c)
            row = {k: v for k, v in row.items() if k in cols}
            try:
                con.execute(f"INSERT OR REPLACE INTO {qid(t)} ({','.join(map(qid, row))}) VALUES ({','.join('?' * len(row))})", list(row.values()))
                written += 1
            except sqlite3.DatabaseError as e:
                failed.append(f"{t} {row}: {e}")
    con.commit()
    con.close()
    if skipped_tables:
        record(stage, "test-data tables this version doesn't have (skipped)", "INFO", skipped_tables)
    if dropped:
        record(stage, "test-data columns this version doesn't have (left out)", "INFO", {t: sorted(c) for t, c in dropped.items()})
    check(stage, f"test data written ({written} rows)", not failed, failed[:5] or "")
    return tpl


def seed_app(stage, tag):
    """The app must have made its database once and be stopped."""
    db = pull_db(out_dir / "db" / f"{tag}-fresh")
    seed(db, stage)
    push_db(db)
    return snapshot(pull_db(out_dir / "db" / f"{tag}-seeded"))


def ensure_app(stage):
    """For stages run without 'upgrade': a fresh install of the new build with the test data."""
    if installed():
        return
    record(stage, "no app installed: installing the new build with the test data", "INFO")
    ok, text = install("new.apk")
    if not ok:
        raise StepFailed(f"install failed: {text}")
    prepare_app()
    launch()
    wait_app_db()
    stop()
    seed_app(stage, "fresh")


# ---------------------------------------------------------------- stages

def stage_info(st):
    props = {k: sh(f"getprop {k}") for k in [
        "ro.product.manufacturer", "ro.product.model", "ro.build.version.release", "ro.build.version.sdk",
        "ro.build.display.id", "ro.lineage.build.version", "ro.product.cpu.abi", "persist.sys.locale", "persist.sys.timezone"]}
    props["screen"] = sh("wm size") + " / " + sh("wm density")
    props["font scale"] = sh("settings get system font_scale")
    props["mail apps (mailto)"] = sh("cmd package query-activities -a android.intent.action.SENDTO -d mailto:a@b.c --brief")
    bundle = HERE / "bundle.json"
    if bundle.exists():
        props["bundle"] = bundle.read_text(encoding="utf-8").strip()
    (out_dir / "device.json").write_text(json.dumps(props, indent=1), encoding="utf-8")
    for k, v in props.items():
        record(st, k, "INFO", v.replace("\n", " | ")[:300])


def stage_upgrade(st, ctx):
    sh(f"pm uninstall {PKG}")
    ok, text = install("previous.apk")
    if not check(st, "install the previous version", ok, text):
        raise StepFailed("install failed")
    prepare_app()
    launch()
    wait_app_db()
    stop()
    before = seed_app(st, "previous")
    (out_dir / "db" / "previous-seeded.json").write_text(json.dumps(before, indent=1, default=str), encoding="utf-8")
    launch(5)
    evidence("previous-with-test-data")
    stop()
    sh("logcat -b crash -c")
    ok, text = install("new.apk", replace=True)
    if not check(st, "new build installs over the previous version", ok, text):
        raise StepFailed("update failed")
    prepare_app()
    launch(6)
    evidence("new-first-start-after-update")
    no_crash(st, "on the first start after the update")
    stop()
    after = snapshot(pull_db(out_dir / "db" / "new-after-upgrade"))
    (out_dir / "db" / "new-after-upgrade.json").write_text(json.dumps(after, indent=1, default=str), encoding="utf-8")
    schemas = next((d for d in (HERE / "schemas", HERE.parent.parent / "app" / "schemas" / "com.kevinrempel.worktime.data.AppDatabase") if d.is_dir()), None)
    latest = max((int(p.stem) for p in schemas.glob("*.json") if p.stem.isdigit()), default=None) if schemas else None
    detail = f"{before['version']} -> {after['version']}"
    if latest is not None:
        check(st, "database upgraded to the newest schema", after["version"] == latest, f"{detail} (newest schema {latest})")
    else:
        check(st, "database version not lower than before", after["version"] >= before["version"], detail)
    problems = compare(before, after)
    n = sum(len(t["rows"]) for t in before["tables"].values())
    check(st, f"every table, column and row kept ({len(before['tables'])} tables, {n} rows)", not problems, problems or "")
    new_tables = sorted(set(after["tables"]) - set(before["tables"]))
    if new_tables:
        record(st, "new tables", "INFO", new_tables)


def visit(st, name):
    evidence(name)
    no_crash(st, f"on {name}")


def stage_screens(st, ctx):
    ensure_app(st)
    langs = [("en-US", "en")] + ([("de-DE", "de")] if sdk() >= 33 else [])
    if sdk() < 33:
        record(st, "German screens", "SKIP", "the app language can only be set on Android 13+; this run shows the phone's language")
    for tag, lang in langs:
        set_language(tag)
        stop()
        to_tabs()
        tabs = [k for k, _ in tab_bar(nodes())]
        check(st, f"[{lang}] tab bar found", len(tabs) >= 3, tabs)
        for key in tabs:
            try:
                tab(key)
                time.sleep(1)
                visit(st, f"{lang}-{key}")
            except Exception as e:
                record(st, f"[{lang}] open {key}", "FAIL", e)
        crawl_settings(st, lang)
    set_language("en-US")
    stop()


def crawl_settings(st, lang):
    """Taps every row of the Settings tab once, looks at what opens, and comes back."""
    to_tabs()
    tab(settings_tab_key())
    h = screen_size()[1]
    back_labels = L("back")
    visited, opened, last_screen = set(), 0, None
    for _ in range(80):
        if not at_tabs():
            to_tabs()
            tab(settings_tab_key())
        ns = nodes()
        bar_top = min((n.bounds[1] for _, n in tab_bar(ns)), default=h)
        rows = []
        for n in ns:
            if not n.text.strip() or not (h * 0.08 < n.center[1] < bar_top):
                continue
            c = n.clickable_self_or_parent()
            if c is None or c.bounds[3] > bar_top:
                continue
            rows.append((c.bounds, n.text.strip(), c))
        todo = [r for r in rows if r[1] not in visited and r[0] not in {x[0] for x in rows if x[1] in visited}]
        if not todo:
            screen = tuple(sorted(r[1] for r in rows))
            if screen == last_screen:
                break
            last_screen = screen
            scroll(True)
            continue
        bounds, text, c = todo[0]
        visited.update(t for b, t, _ in rows if b == bounds)
        tap(c)
        ns2 = nodes()
        if front_package(ns2) != PKG:
            record(st, f"[{lang}] Settings › {text}", "INFO", f"opened {front_package(ns2)}")
            evidence(f"{lang}-settings-{text}")
        elif find(back_labels, ns=ns2):
            opened += 1
            visit(st, f"{lang}-settings-{text}")
        else:
            evidence(f"{lang}-settings-{text}-tapped")
        for _ in range(3):
            ns3 = nodes()
            if front_package(ns3) == PKG and at_tabs(ns3):
                break
            b = find(back_labels, ns=ns3)
            tap(b) if b and front_package(ns3) == PKG else back()
    check(st, f"[{lang}] Settings pages opened", opened > 0, f"{opened} pages, rows tapped: {len(visited)}")


# --- sync

def sync_cfg():
    return config["sync"]


def sync_files(folder):
    return [f for f in sh(f"ls {folder} 2>/dev/null").split() if f.startswith(sync_cfg().get("filePrefix", "worktime-sync-"))]


def phone_sync_file(folder):
    names = [f for f in sync_files(folder) if "deskTest" not in f]
    if not names:
        return None, None
    text = adb("exec-out", f"cat {folder}/{names[0]}", check=False)
    try:
        return names[0], json.loads(text)
    except ValueError:
        return names[0], None


def pick_folder(folder_name):
    """Taps through the system folder picker to a top-level folder."""
    model = sh("getprop ro.product.model")
    use = re.compile(r"(?i)^(use this folder|diesen ordner verwenden|ordner verwenden|select|auswählen)$")
    allow = re.compile(r"(?i)^(allow|zulassen|erlauben)$")
    roots_btn = re.compile(r"(?i)show roots|stammverzeichnisse|navigation|menü|menu")
    storage = re.compile(r"(?i)^(internal storage|interner (gemeinsamer )?speicher" + (("|" + re.escape(model)) if model else "") + r")$")
    inside, scrolled = False, 0
    for i in range(30):
        ns = nodes()
        if front_package(ns) == PKG:
            return find([folder_name], exact=False, ns=ns) is not None
        n = find([allow], ns=ns)
        if n:
            tap(n)
            continue
        if inside:
            n = find([use], ns=ns)
            if n:
                tap(n)
                continue
        n = find([folder_name], ns=ns)
        if n and not inside:
            tap(n)
            inside = True
            continue
        if not inside and find([re.compile(r"(?i)^(files on|dateien auf) ")], ns=ns) and scrolled < 6:
            scroll(True)
            scrolled += 1
            continue
        n = find([storage], ns=ns)
        if n and not inside:
            tap(n)
            scrolled = 0
            continue
        n = find([roots_btn], ns=ns)
        if n:
            tap(n)
            continue
        evidence(f"folder-picker-unknown-{i}")
        back() if inside else time.sleep(1)
        inside = False
    return False


def sync_now():
    ui = sync_cfg()["ui"]
    settings_page(ui["page"])
    try:
        tap_text(label(ui["syncNow"]), "sync now", timeout=4)
    except StepFailed:
        pass


def stage_sync(st, ctx):
    ensure_app(st)
    c = sync_cfg()
    ui = c["ui"]
    folder_name = c.get("folder", "0-WorkTimeTest")
    folder = "/sdcard/" + folder_name
    sh(f"rm -rf {folder}; mkdir -p {folder}")
    settings_page(ui["page"])
    tap_text(label(ui["chooseFolder"]), "choose the folder")
    time.sleep(2)
    evidence("folder-picker-opened")
    if pick_folder(folder_name):
        record(st, f"{folder_name} picked through the folder picker", "PASS")
    else:
        evidence("folder-picker-gave-up")
        ok = False
        if sys.stdin.isatty():
            print(f"\n  >>> Pick the folder '{folder_name}' (top level of the phone storage) by hand on the phone"
                  " (Use this folder, Allow), then press Enter here.")
            input()
            ok = find([folder_name], exact=False) is not None
        check(st, f"{folder_name} picked by hand (automatic picking failed, see screens)", ok, warn=ok)
        if not ok:
            raise StepFailed(f"could not choose {folder_name}")
    if ui.get("syncSwitch"):
        tap_text(label(ui["syncSwitch"]), "turn sync on")
    evidence("sync-on")
    name, first = wait_for(lambda: (lambda r: r if r[1] else None)(phone_sync_file(folder)), 90, 3, "the phone's sync file")
    check(st, "phone wrote its sync file", True, name)
    stop()
    db = pull_db(out_dir / "db" / "sync-start")
    counts = {lst: (len(first["data"].get(lst, [])), query(db, f"SELECT COUNT(*) FROM {qid(t)}")[0][0]) for lst, t in c["lists"].items()}
    check(st, "sync file holds every row of the synced tables", all(a == b for a, b in counts.values()),
          {k: f"file {a}, database {b}" for k, (a, b) in counts.items()})

    tpl = Template(dt.date.fromtimestamp(phone_now_ms() / 1000), phone_zone(), db)
    rec = c["record"]
    lst, field, table, col = rec["list"], rec["field"], rec["table"], rec["column"]
    values = sorted({item[field] for item in first["data"][lst]})
    if len(values) < 2:
        raise StepFailed(f"testData.json must give at least two different '{field}' in {lst} (got {values})")
    v_del, v_conf = values[0], values[1]
    k_del, k_conf = rec["key"].format(v_del), rec["key"].format(v_conf)
    old_conf_time = first["meta"].get(k_conf, 0)

    # A change on the phone that "the desktop" doesn't know about.
    con = sqlite3.connect(db)
    con.execute(f"UPDATE {qid(table)} SET {qid(col)}=? WHERE {qid(field)}=?", (rec["phoneValue"], v_conf))
    con.commit()
    con.close()
    push_db(db)
    launch(3)

    def phone_has_edit():
        _, f = phone_sync_file(folder)
        return f if f and f["meta"].get(k_conf, 0) != old_conf_time else None
    try:
        phone = wait_for(phone_has_edit, 30, 3, "the phone's edit in its sync file")
    except TimeoutError:
        sync_now()
        phone = wait_for(phone_has_edit, 60, 5, "the phone's edit in its sync file")
    check(st, "phone's own change reached its sync file", True, f"{k_conf}")

    # "The desktop": what it last saw (the first file), plus one new, one deleted and one conflicting record.
    now = max(phone_now_ms(), max(phone["meta"].values())) + 5000
    desk = copy.deepcopy(first)
    desk.update(deviceId="deskTest", deviceName="Test desktop", writtenAt=now)
    new = c["newRecord"]
    item = tpl.expand(new["item"])
    nf = new["field"]
    taken = {i[nf] for i in desk["data"][new["list"]]}
    d = dt.date.fromisoformat(item[nf])
    while d.weekday() >= 5 or d.isoformat() in taken:
        d += dt.timedelta(days=1)
    item[nf] = d.isoformat()
    k_new = new["key"].format(item[nf])
    desk["data"][new["list"]].append(item)
    desk["meta"][k_new] = now
    desk["data"][lst] = [i for i in desk["data"][lst] if i[field] != v_del]
    desk["deleted"][k_del] = now
    desk["base"][k_del] = desk["meta"].pop(k_del)
    for i in desk["data"][lst]:
        if i[field] == v_conf:
            i[rec["listColumn"]] = rec["desktopValue"]
    desk["meta"][k_conf] = now
    desk["base"][k_conf] = old_conf_time
    local = out_dir / "db" / "worktime-sync-deskTest.json"
    local.write_text(json.dumps(desk, indent=1), encoding="utf-8")
    adb("push", str(local), f"{folder}/{c.get('filePrefix', 'worktime-sync-')}deskTest.json")
    record(st, "desktop file written", "INFO", f"new {k_new}, deleted {k_del}, conflict {k_conf}")

    def merged():
        d2 = pull_db(out_dir / "db" / "sync-poll")
        return query(d2, f"SELECT COUNT(*) FROM {qid(new['table'])} WHERE {qid(nf)}=?", item[nf])[0][0]
    sync_now()
    try:
        wait_for(merged, 90, 8, "the desktop's changes on the phone")
    except TimeoutError:
        record(st, "desktop's changes arrived within 90 s", "FAIL", "checking what is there anyway")
    time.sleep(3)
    stop()
    db = pull_db(out_dir / "db" / "sync-after")
    check(st, "new record from the desktop arrived", query(db, f"SELECT COUNT(*) FROM {qid(new['table'])} WHERE {qid(nf)}=?", item[nf])[0][0] > 0, k_new)
    check(st, "record deleted on the desktop is gone", query(db, f"SELECT COUNT(*) FROM {qid(table)} WHERE {qid(field)}=?", v_del)[0][0] == 0, k_del)
    vals = [r[0] for r in query(db, f"SELECT {qid(col)} FROM {qid(table)} WHERE {qid(field)}=?", v_conf)]
    check(st, "conflict: the newer (desktop) change wins", bool(vals) and set(vals) == {rec["desktopValue"]}, vals)
    settings_page(ui["page"])
    n = find_scrolling(F(ui["conflicts"], 1, count=1), timeout=6)
    evidence("sync-page-after-sync")
    check(st, "sync page shows the replaced change", n is not None)
    if n:
        tap(n)
        evidence("conflict-details")
        check(st, "conflict details name the desktop", find(["Test desktop"], exact=False) is not None, warn=True)
        back()
    check(st, "sync page lists the desktop as a device", find(["Test desktop"], exact=False) is not None, warn=True)
    _, after = phone_sync_file(folder)
    check(st, "phone's sync file now has the desktop's new record", bool(after) and k_new in after["meta"])
    no_crash(st, "during sync")
    ctx["sync_folder"] = folder


# --- scenarios

def mail_app(st, name, want):
    """The real mail app came up with [want] in it; the draft is discarded."""
    time.sleep(3)
    ns = nodes()
    pkg = front_package(ns)
    shot = evidence(f"{name}-mail-app")
    if pkg in ("android", "com.android.intentresolver"):
        record(st, f"{name}: mail app opened", "WARN", "an app chooser opened (several mail apps); not chosen automatically")
        back()
        return
    if not pkg or pkg == PKG:
        record(st, f"{name}: mail app opened", "FAIL", f"front app {pkg!r}, see {shot.name}")
        return
    texts = " | ".join(n.text for n in ns if n.text)
    record(st, f"{name}: mail app opened", "PASS", pkg)
    missing = [w for w in want if w not in texts]
    check(st, f"{name}: mail has {want}", not missing, f"missing {missing}" if missing else "", warn=True)
    discard = re.compile(r"(?i)^(discard|verwerfen|delete|löschen)$")
    for _ in range(6):
        if front_package() == PKG:
            break
        n = find([discard])
        tap(n) if n else back()
    if front_package() != PKG:
        record(st, f"{name}: back from the mail app", "WARN", "the mail app is still open; delete the draft there")


def run_step(st, name, step):
    kind, arg = next(iter(step.items()))
    if kind == "page":
        settings_page(arg)
    elif kind == "tab":
        to_tabs()
        tab(arg)
    elif kind == "tap":
        tap_text(label(arg), arg)
    elif kind == "tapIfShown":
        n = find_scrolling(label(arg), timeout=3, scrolls=0)
        if n:
            tap(n)
    elif kind == "type":
        type_into_field(arg)
    elif kind == "shot":
        evidence(f"{name}-{arg}")
    elif kind == "expectText":
        key, args = (arg, []) if isinstance(arg, str) else (arg[0], arg[1:])
        n = find_scrolling(F(key, *args) if args else L(key), timeout=6)
        check(st, f"{name}: shows {key} {args or ''}", n is not None)
    elif kind == "mailApp":
        mail_app(st, name, arg.get("contains", []))
    elif kind == "back":
        back()
    elif kind == "wait":
        time.sleep(float(arg))
    else:
        raise StepFailed(f"unknown step {kind} in testData.json")


def stage_scenarios(st, ctx):
    ensure_app(st)
    for sc in config.get("scenarios", []):
        name = sc["name"]
        try:
            for step in sc["steps"]:
                run_step(st, name, step)
            record(st, f"{name}: all steps done", "PASS")
        except Exception as e:
            base = evidence(f"{name}-stopped")
            record(st, f"{name}: stopped", "FAIL", f"{type(e).__name__}: {e} (screen: {base.name})")
        no_crash(st, f"in {name}")


def stage_secrets(st, ctx):
    needles = config.get("secrets", [])
    if not needles:
        record(st, "no secrets listed in testData.json", "SKIP")
        return
    files = run_as("find . -type f 2>/dev/null").split()
    hits = []
    for f in files:
        if f.endswith((".so", ".prof", ".odex", ".vdex")) or "/code_cache/" in f or "/cache/" in f:
            continue
        data = adb("exec-out", f"run-as {PKG} cat {f}", binary=True, check=False)
        hits += [f"{f}: {n}" for n in needles if n.encode() in data]
    folder = ctx.get("sync_folder") or "/sdcard/" + sync_cfg().get("folder", "0-WorkTimeTest")
    for f in sh(f"ls {folder} 2>/dev/null").split():
        data = adb("exec-out", f"cat {folder}/{f}", binary=True, check=False)
        hits += [f"{folder}/{f}: {n}" for n in needles if n.encode() in data]
    check(st, f"secrets in no file ({len(files)} app files + sync folder)", not hits, hits or "none found")


# --- instrumented tests

def parse_instrumentation(text):
    """`am instrument -r` output -> [(class, test, status, message)]."""
    out, cur = [], {}
    key = None
    codes = {"0": "PASS", "-1": "FAIL", "-2": "FAIL", "-3": "SKIP", "-4": "SKIP"}
    for line in text.splitlines():
        m = re.match(r"INSTRUMENTATION_STATUS: (\w+)=(.*)", line)
        if m:
            key = m.group(1)
            cur[key] = m.group(2)
            continue
        m = re.match(r"INSTRUMENTATION_STATUS_CODE: (-?\d+)", line)
        if m:
            code = m.group(1)
            if code in codes and "test" in cur:
                msg = (cur.get("stack") or "").strip().splitlines()
                out.append((cur.get("class", ""), cur["test"], codes[code], msg[0] if msg else ""))
            cur, key = {}, None
            continue
        if line.startswith("INSTRUMENTATION_"):
            key = None
            continue
        if key == "stack":
            cur["stack"] += "\n" + line
    return out


def stage_tests(st, ctx):
    ok, text = install("new.apk", replace=True)
    if not ok:
        sh(f"pm uninstall {PKG}")
        ok, text = install("new.apk")
    if not check(st, "install the new build", ok, text):
        raise StepFailed("install failed")
    ok, text = install("tests.apk", replace=True)
    if not check(st, "install the test APK", ok, text):
        raise StepFailed("install failed")
    prepare_app()
    inst = [l for l in sh("pm list instrumentation").splitlines() if f"(target={PKG})" in l]
    if not inst:
        raise StepFailed("the test APK registered no instrumentation")
    runner = inst[0].split(":", 1)[1].split(" ")[0]
    record(st, "runner", "INFO", runner)
    print("    (the tests take a few minutes; the phone shows the app being driven)", flush=True)
    raw = adb("shell", f"am instrument -w -r {runner}", check=False, timeout=3600)
    (out_dir / "instrumented-tests.txt").write_text(raw, encoding="utf-8")
    tests = parse_instrumentation(raw)
    if not tests:
        record(st, "instrumented tests ran", "FAIL", raw[-1500:])
        return
    for cls, name, status, msg in tests:
        record(st, f"{cls.split('.')[-1]}.{name}", status, msg)
    ok_run = "INSTRUMENTATION_CODE: -1" in raw and "FAILURES!!!" not in raw
    check(st, f"all instrumented tests passed ({len(tests)})", ok_run and all(s != "FAIL" for _, _, s, _ in tests))


# ---------------------------------------------------------------- main

def config_keys():
    """Every string key testData.json refers to: settingsTab, sync.ui and the scenarios' UI steps."""
    keys = {config.get("settingsTab", "tab_settings"), "back"} | set(sync_cfg().get("ui", {}).values())
    for sc in config.get("scenarios", []):
        for step in sc["steps"]:
            kind, arg = next(iter(step.items()))
            if kind in ("page", "tab", "tap", "tapIfShown", "expectText"):
                arg = arg[0] if isinstance(arg, list) else arg
                if isinstance(arg, str):
                    keys.add(arg)
    return keys


def check_config():
    """Fails at once (not 20 minutes in) if testData.json names a string the app doesn't have."""
    keys = config_keys()
    missing = sorted(k for k in keys if k not in strings["en"] or k not in strings["de"])
    if missing:
        sys.exit(f"testData.json names strings the app doesn't have (in English and German): {missing}")


def write_report():
    (out_dir / "results.json").write_text(json.dumps(results, indent=1, ensure_ascii=False), encoding="utf-8")
    counts = {s: sum(1 for r in results if r["status"] == s) for s in ("PASS", "FAIL", "WARN", "SKIP")}
    lines = [f"# WorkTime release check {out_dir.name}", "",
             f"PASS {counts['PASS']} · FAIL {counts['FAIL']} · WARN {counts['WARN']} · SKIP {counts['SKIP']}", "",
             "| Stage | Step | Result | Detail |", "|---|---|---|---|"]
    for r in results:
        d = r["detail"].replace("|", "\\|").replace("\n", " ")[:300]
        lines.append(f"| {r['stage']} | {r['step']} | {r['status']} | {d} |")
    (out_dir / "summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return counts


def apk_is_test_build(path):
    """The APK's manifest names the test package (binary XML: the strings are UTF-16 or UTF-8)."""
    try:
        with zipfile.ZipFile(path) as z:
            m = z.read("AndroidManifest.xml")
    except (OSError, KeyError, zipfile.BadZipFile):
        return False
    return PKG.encode("utf-16-le") in m or PKG.encode() in m


def clean_up():
    """Removes the test app, its test APK and the sync test folder: the phone is as before."""
    for p in (PKG, PKG + ".test"):
        if f"package:{p}" in sh(f"pm list packages {p}").split():
            sh(f"pm uninstall {p}")
    folder = (config.get("sync") or {}).get("folder")
    if folder and "/" not in folder and folder.strip("."):
        sh(f"rm -rf /sdcard/{folder}")
    record("-", "clean up", "INFO", f"removed {PKG} and its test APK" + (f", /sdcard/{folder}" if folder else ""))


def main():
    global serial, out_dir, apks, config, strings, PKG, ACTIVITY
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--only", help="comma-separated stages: " + ",".join(STAGES))
    ap.add_argument("--serial", help="adb serial if more than one device is connected")
    ap.add_argument("--apks", default=str(HERE / "apks"), help="folder with previous.apk, new.apk, tests.apk")
    ap.add_argument("--data", default=str(HERE / "testData.json"), help="test data, sync records, scenarios")
    ap.add_argument("--strings", help="folder with en.xml + de.xml, or the app's res folder")
    a = ap.parse_args()
    serial = a.serial
    apks = Path(a.apks)
    config = json.loads(Path(a.data).read_text(encoding="utf-8"))
    strings = load_strings(a.strings)
    app_id = config["package"]
    PKG = app_id + TEST_SUFFIX  # never the real app
    activity = config.get("activity", ".MainActivity")
    ACTIVITY = f"{PKG}/{app_id + activity if activity.startswith('.') else activity}"
    check_config()
    stages = a.only.split(",") if a.only else STAGES
    bad = [s for s in stages if s not in STAGES]
    if bad:
        sys.exit(f"unknown stage(s): {bad}")
    need = {"upgrade": ["previous.apk", "new.apk"], "tests": ["new.apk", "tests.apk"]}
    missing = sorted({f for s in stages for f in need.get(s, ["new.apk"] if s != "info" else []) if not (apks / f).exists()})
    if missing:
        sys.exit(f"missing in {apks}: {missing}")
    wrong = sorted(f.name for f in apks.glob("*.apk") if not apk_is_test_build(f))
    if wrong:
        sys.exit(f"{wrong} in {apks} are not the test build ({PKG}); they would replace the real WorkTime. "
                 "Build the bundle with makeBundle.sh or the 'Device test bundle' workflow.")
    try:
        devs = [l.split()[0] for l in adb("devices").splitlines()[1:] if l.strip().endswith("device")]
    except (FileNotFoundError, RuntimeError) as e:
        sys.exit(f"adb not usable: {e}\nInstall it (Debian/Ubuntu: sudo apt install adb) or set ADB=/path/to/adb.")
    if not devs:
        sys.exit("No phone found. Connect it, enable USB debugging, accept the 'Allow USB debugging' prompt, then `adb devices`.")
    if len(devs) > 1 and not serial:
        sys.exit(f"More than one device: {devs}. Pick one with --serial.")
    print(f"Phone: {sh('getprop ro.product.model')}. Test app: {PKG} (your WorkTime is not touched).")

    out_dir = HERE / "results" / time.strftime("%Y-%m-%d_%H%M%S")
    (out_dir / "db").mkdir(parents=True)
    print(f"Results: {out_dir}")
    anim = ("window_animation_scale", "transition_animation_scale", "animator_duration_scale")
    saved = {k: sh(f"settings get global {k}") for k in anim}
    for k in anim:
        sh(f"settings put global {k} 0")
    sh("svc power stayon usb")
    sh("logcat -c")
    ctx = {}
    funcs = {"info": lambda s, c: stage_info(s), "upgrade": stage_upgrade, "screens": stage_screens, "sync": stage_sync,
             "scenarios": stage_scenarios, "secrets": stage_secrets, "tests": stage_tests}
    try:
        for s in stages:
            print(f"\n== {s}", flush=True)
            sh("logcat -b crash -c")
            try:
                funcs[s](s, ctx)
            except Exception as e:
                base = evidence(f"{s}-stopped")
                record(s, "stage stopped", "FAIL", f"{type(e).__name__}: {e} (screen: {base.name})")
                (out_dir / f"{s}-traceback.txt").write_text(traceback.format_exc(), encoding="utf-8")
    except KeyboardInterrupt:
        record("-", "interrupted", "FAIL", "Ctrl+C")
    finally:
        (out_dir / "logcat.txt").write_text(adb("logcat", "-d", "-v", "threadtime", check=False, timeout=120), encoding="utf-8")
        for k, v in saved.items():
            if v and v != "null":
                sh(f"settings put global {k} {v}")
        sh("svc power stayon false")
        if any(s != "info" for s in stages):
            try:
                clean_up()
            except Exception as e:
                record("-", "clean up", "WARN", f"{type(e).__name__}: {e}")
        counts = write_report()
        tgz = out_dir.with_suffix(".tar.gz")
        with tarfile.open(tgz, "w:gz") as tar:
            tar.add(out_dir, arcname=out_dir.name)
        print(f"\nPASS {counts['PASS']} · FAIL {counts['FAIL']} · WARN {counts['WARN']} · SKIP {counts['SKIP']}")
        print(f"Summary: {out_dir / 'summary.md'}\nSend back: {tgz}")
    sys.exit(1 if counts["FAIL"] else 0)


if __name__ == "__main__":
    main()
