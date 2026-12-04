#!/usr/bin/env python3
# ruff: noqa: SIM115, B904 - skrip operasional kecil, mengikuti pola google-ads-mcp
"""Push baris baru usage log Meta Ads MCP (data/usage/usage.jsonl) ke Google Sheet.

Pola sama dengan ~/work/google-ads-mcp/push_usage_to_sheet.py, tapi tab sendiri dan tidak pernah
mengganti nama tab lain (tab dibuat baru kalau belum ada).

  python3 scripts/push_usage_to_sheet.py              # push baris baru (systemd timer tiap 10 menit)
  python3 scripts/push_usage_to_sheet.py --rebuild    # kosongkan tab, susun ulang layout, push ulang semua
Config: data/usage/sheet.json {"sheet_id": "...", "tab": "Meta Usage Log"}
State:  data/usage/push_state.json {"pushed": <jumlah baris jsonl yang sudah dikirim>}
Token Google: ~/.hermes/google_token.json (refresh via urllib, tanpa library Google).
Layout: baris 1 judul + jumlah panggilan hari ini (H1), baris 2 keterangan, baris 3 header, data mulai baris 4.
"""
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.environ.get("META_MCP_DATA_DIR", os.path.join(ROOT, "data"))
LOG = os.path.join(DATA, "usage", "usage.jsonl")
CFG = os.path.join(DATA, "usage", "sheet.json")
STATE = os.path.join(DATA, "usage", "push_state.json")
COLS = [  # (header, key, lebar)
    ("Time (WIB)", "time", 145),
    ("Name", "name", 160),
    ("FB User ID / Email", "user", 190),
    ("Client", "client", 120),
    ("Tool", "tool", 230),
    ("Ad Account ID", "ad_account_id", 150),
    ("Status", "status", 75),
    ("Error", "error", 360),
    ("Duration (ms)", "duration_ms", 95),
    ("Rows", "rows", 60),
    ("Graph Calls", "graph_calls", 85),
]
NC = len(COLS)
LAST = chr(ord("A") + NC - 1)
ST_COL = [k for _, k, _ in COLS].index("status")
NAVY = {"red": 0.12, "green": 0.18, "blue": 0.33}
S = "https://sheets.googleapis.com/v4/spreadsheets/"
TOKEN = None


def tok(path="~/.hermes/google_token.json"):
    d = json.load(open(os.path.expanduser(path)))
    data = urllib.parse.urlencode({"client_id": d["client_id"], "client_secret": d["client_secret"],
                                   "refresh_token": d["refresh_token"], "grant_type": "refresh_token"}).encode()
    return json.load(urllib.request.urlopen(urllib.request.Request(d["token_uri"], data=data)))["access_token"]


def api(url, body=None, method=None):
    global TOKEN
    TOKEN = TOKEN or tok()
    for i in range(6):
        req = urllib.request.Request(url, data=None if body is None else json.dumps(body).encode(),
                                     method=method or ("POST" if body is not None else "GET"),
                                     headers={"Authorization": "Bearer " + TOKEN, "Content-Type": "application/json"})
        try:
            return json.load(urllib.request.urlopen(req))
        except urllib.error.HTTPError as e:
            if e.code == 429 and i < 5:
                time.sleep(20)
                continue
            raise SystemExit(f"HTTP {e.code}: {e.read().decode()[:400]}")


def q(rng):
    return urllib.parse.quote(rng)


def sheet_id_of(sid, tab):
    m = api(S + sid + "?fields=sheets.properties")
    for s in m["sheets"]:
        if s["properties"]["title"] == tab:
            return s["properties"]["sheetId"]
    r = api(S + sid + ":batchUpdate", {"requests": [{"addSheet": {"properties": {"title": tab}}}]})
    return r["replies"][0]["addSheet"]["properties"]["sheetId"]


def data_format(sid, gid):
    m = api(S + sid + "?fields=sheets(properties(sheetId),conditionalFormats)")
    sh = [x for x in m["sheets"] if x["properties"]["sheetId"] == gid][0]
    reqs = [{"repeatCell": {"range": {"sheetId": gid, "startRowIndex": 3, "startColumnIndex": 0, "endColumnIndex": NC},
                            "cell": {"userEnteredFormat": {"backgroundColor": {"red": 1, "green": 1, "blue": 1},
                                                           "wrapStrategy": "CLIP", "verticalAlignment": "TOP",
                                                           "textFormat": {"bold": False, "italic": False, "fontSize": 10,
                                                                          "foregroundColor": {"red": 0, "green": 0, "blue": 0}}}},
                            "fields": "userEnteredFormat(backgroundColor,textFormat,wrapStrategy,verticalAlignment)"}}]
    for i in range(len(sh.get("conditionalFormats", [])) - 1, -1, -1):
        reqs.append({"deleteConditionalFormatRule": {"sheetId": gid, "index": i}})
    rng = [{"sheetId": gid, "startRowIndex": 3, "startColumnIndex": ST_COL, "endColumnIndex": ST_COL + 1}]
    for i, (txt, col) in enumerate([("OK", {"red": .85, "green": .94, "blue": .86}),
                                    ("ERROR", {"red": .98, "green": .85, "blue": .85})]):
        reqs.append({"addConditionalFormatRule": {"rule": {"ranges": rng, "booleanRule": {
            "condition": {"type": "TEXT_EQ", "values": [{"userEnteredValue": txt}]},
            "format": {"backgroundColor": col, "textFormat": {"bold": True}}}}, "index": i}})
    api(S + sid + ":batchUpdate", {"requests": reqs})


def rebuild(sid, tab):
    gid = sheet_id_of(sid, tab)
    m = api(S + sid + "?fields=properties(locale),sheets(properties(sheetId),conditionalFormats)")
    sh = [x for x in m["sheets"] if x["properties"]["sheetId"] == gid][0]
    sep = ";" if m["properties"].get("locale", "en_US").split("_")[0] in ("in", "id", "de", "fr", "es", "it", "nl", "pt") else ","
    reqs = [
        {"unmergeCells": {"range": {"sheetId": gid}}},
        {"updateCells": {"range": {"sheetId": gid}, "fields": "*"}},
        {"updateSheetProperties": {"properties": {"sheetId": gid, "gridProperties": {"frozenRowCount": 3, "columnCount": max(NC, 12)}},
                                   "fields": "gridProperties(frozenRowCount,columnCount)"}},
    ]
    for i in range(len(sh.get("conditionalFormats", [])) - 1, -1, -1):
        reqs.append({"deleteConditionalFormatRule": {"sheetId": gid, "index": i}})
    api(S + sid + ":batchUpdate", {"requests": reqs})
    desc = ("Satu baris = satu panggilan tool dari connector claude.ai ke Meta Ads MCP (read-only, mcp-meta.sozoskinclinic.com). "
            "Update otomatis tiap 10 menit. Token dan isi data iklan tidak dicatat. Jangan edit kolom A:" + LAST + ".")
    today = (f'="Panggilan hari ini (WIB): "&COUNTIF(A4:A{sep}TEXT(TODAY(){sep}"yyyy-mm-dd")&"*")')
    api(S + sid + "/values:batchUpdate", {"valueInputOption": "RAW", "data": [
        {"range": f"'{tab}'!A1", "values": [["Meta Ads MCP | Usage Log"]]},
        {"range": f"'{tab}'!A2", "values": [[desc]]},
        {"range": f"'{tab}'!A3:{LAST}3", "values": [[h for h, _, _ in COLS]]}]})
    api(S + sid + "/values/" + q(f"'{tab}'!H1") + "?valueInputOption=USER_ENTERED", {"values": [[today]]}, method="PUT")
    reqs = [
        {"repeatCell": {"range": {"sheetId": gid, "startRowIndex": 0, "endRowIndex": 1, "startColumnIndex": 0, "endColumnIndex": 1},
                        "cell": {"userEnteredFormat": {"textFormat": {"bold": True, "fontSize": 14}}}, "fields": "userEnteredFormat.textFormat"}},
        {"repeatCell": {"range": {"sheetId": gid, "startRowIndex": 0, "endRowIndex": 1, "startColumnIndex": 7, "endColumnIndex": 8},
                        "cell": {"userEnteredFormat": {"textFormat": {"bold": True, "fontSize": 11, "foregroundColor": NAVY}}},
                        "fields": "userEnteredFormat.textFormat"}},
        {"repeatCell": {"range": {"sheetId": gid, "startRowIndex": 1, "endRowIndex": 2},
                        "cell": {"userEnteredFormat": {"textFormat": {"italic": True, "foregroundColor": {"red": .4, "green": .4, "blue": .4}}}},
                        "fields": "userEnteredFormat.textFormat"}},
        {"repeatCell": {"range": {"sheetId": gid, "startRowIndex": 2, "endRowIndex": 3, "startColumnIndex": 0, "endColumnIndex": NC},
                        "cell": {"userEnteredFormat": {"backgroundColor": NAVY, "verticalAlignment": "MIDDLE",
                                                       "textFormat": {"bold": True, "foregroundColor": {"red": 1, "green": 1, "blue": 1}}}},
                        "fields": "userEnteredFormat(backgroundColor,textFormat,verticalAlignment)"}},
        {"updateDimensionProperties": {"range": {"sheetId": gid, "dimension": "ROWS", "startIndex": 2, "endIndex": 3},
                                       "properties": {"pixelSize": 30}, "fields": "pixelSize"}},
        {"setBasicFilter": {"filter": {"range": {"sheetId": gid, "startRowIndex": 2, "startColumnIndex": 0, "endColumnIndex": NC}}}},
    ]
    for i, (_, _, w) in enumerate(COLS):
        reqs.append({"updateDimensionProperties": {"range": {"sheetId": gid, "dimension": "COLUMNS", "startIndex": i, "endIndex": i + 1},
                                                   "properties": {"pixelSize": w}, "fields": "pixelSize"}})
    api(S + sid + ":batchUpdate", {"requests": reqs})
    data_format(sid, gid)
    if os.path.exists(STATE):
        os.remove(STATE)
    print("rebuild OK, tab", tab, "gid", gid)


def push(sid, tab):
    if not os.path.exists(LOG):
        return
    lines = open(LOG, encoding="utf-8").read().splitlines()
    st = json.load(open(STATE)) if os.path.exists(STATE) else {"pushed": 0}
    new = lines[st["pushed"]:]
    if not new:
        return
    rows = []
    for ln in new:
        try:
            r = json.loads(ln)
        except ValueError:
            continue
        rows.append(["" if r.get(k) is None else r.get(k, "") for _, k, _ in COLS])
    if rows:
        api(S + sid + "/values/" + q(f"'{tab}'!A3:{LAST}3") + ":append?valueInputOption=RAW&insertDataOption=OVERWRITE",
            {"values": rows})
        data_format(sid, sheet_id_of(sid, tab))
    st["pushed"] = len(lines)
    json.dump(st, open(STATE, "w"))
    print(f"pushed {len(rows)} rows")


if __name__ == "__main__":
    if not os.path.exists(CFG):
        raise SystemExit(f"{CFG} belum ada (isi sheet_id dulu)")
    cfg = json.load(open(CFG))
    sid, tab = cfg["sheet_id"], cfg.get("tab", "Meta Usage Log")
    if "--rebuild" in sys.argv:
        rebuild(sid, tab)
    push(sid, tab)
