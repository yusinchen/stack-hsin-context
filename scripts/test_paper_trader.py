"""
本地驗證每日模擬交易：進出場、記帳、晚跑和重複執行。不連網路，也不會動到帳本。
執行方式：python3 scripts/test_paper_trader.py
"""
import contextlib
import copy
import io
import json
import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import paper_trader as pt

work = tempfile.mkdtemp()
shutil.copy(os.path.join(ROOT, "project-state.md"), work)
os.mkdir(os.path.join(work, "paper_trading"))
os.chdir(work)
LEDGER = json.load(open(os.path.join(ROOT, pt.LEDGER_PATH), encoding="utf-8"))
LEDGER.update(cash=60000.0, positions=[], closed_trades=[], stats={"total_closed": 0, "wins": 0, "losses": 0, "realized_pnl_net_twd": 0, "consecutive_losses": 0},
              state={"paused_until": None, "last_day": "2026-12-24"})


def held(symbol, entry, stop, target, expiry="2027-01-08"):
    return {"symbol": symbol, "name": f"股票{symbol}", "market": "TWSE", "system": "B1", "entry_date": "2026-12-20", "entry_price": entry, "shares": 100, "amount": entry * 100,
            "buy_fee": 20, "total_cost": entry * 100 + 20, "stop_loss": stop, "take_profit_low": target, "take_profit_high": target * 1.02, "expiry_date": expiry, "note": ""}


def pool(symbol, trigger, price, at="2026-12-28 10:16:00", pushed=1):
    """準備池的一檔。price 是突破當下的價格，沒有突破是 None；pushed 是 App 有沒有通知"""
    return {"symbol": symbol, "name": f"股票{symbol}", "trigger_price": trigger, "stop_loss": trigger * .95, "take_profit_low": trigger * 1.08, "take_profit_high": trigger * 1.1,
            "expire_date": "2027-01-12", "status": "已觸發" if price else "候選", "pushed": pushed if price else 0, "triggered_at": at if price else None, "triggered_price": price}


def entry(symbol, system, stop=0.0, low=0.0, high=0.0, amount=10000):
    return {"symbol": symbol, "name": "亂寫的", "market": "TWSE", "system": system, "amount_twd": amount, "stop_loss": stop, "take_profit_low": low,
            "take_profit_high": high, "expiry_date": "2027-01-11", "note": "", "reason_md": "理由"}


CLOSES = {"1101": 28.0, "2330": 1080.0, "6488": 545.0, "2303": 50.0, "2002": 20.0, "4763": 52.0}
FEED = {"latest_scan": {"scanned_at": "2026-12-28 15:06:16", "results": [{"symbol": "2303"}, {"symbol": "2002"}]}, "otc_regime": {"date": "2026-12-28", "prob": .6, "state": "偏多"},
        "watchpool": {"gate": {"pass": True}, "results": [
            pool("4763", 50, 51), pool("2606", 67.84, None),                                  # 突破時已經比突破價貴；還沒突破
            pool("1210", 60, 61, pushed=0), pool("1229", 60, 61, at="2026-12-24 10:00:00"),   # 不合條件、沒有通知；前一個交易日突破的
            pool("1301", 40, 43.5)]}}                                                         # 突破時已經高過停利
app = {"closes": {"date": "2026-12-28", "closes": CLOSES}, "feed": FEED}
sent, reply = [], {}


def app_request(path, body=None):
    if body:
        return sent.append(body)
    if app["closes"] is None:
        raise TimeoutError
    return app["closes"]


# 假的 claude 指令：記下收到的參數、憑證和題目，照 reply.json 回答
os.mkdir("bin")
with open("bin/claude", "w", encoding="utf-8") as f:
    f.write(f"#!{sys.executable}\nimport json, os, sys\n"
            "home = os.environ['HOME']\n"
            "json.dump({'args': sys.argv[1:], 'env': sorted(os.environ), 'token': os.environ.get('CLAUDE_CODE_OAUTH_TOKEN'), 'prompt': sys.stdin.read()}, open(home + '/asked.json', 'w'))\n"
            "print(open(home + '/reply.json').read())\n")
os.chmod("bin/claude", 0o755)
os.environ.update(PATH=f"{work}/bin", HOME=work, SECRET="不能傳給 claude")      # PATH 只留這裡，不會跑到真的 claude


def asked():
    """最近一次問 Claude 的內容；沒有問就是 None"""
    return json.load(open("asked.json", encoding="utf-8")) if os.path.exists("asked.json") else None


pt.app_request = app_request
pt.http_get = lambda url, **kw: json.dumps(app["feed"]) if "paper-feed" in url else "[]"
os.environ["ACTIONS_ID_TOKEN_REQUEST_URL"] = "x"
decide = lambda entries=(), holdings=(): {"gate_text": "偏空", "holdings": list(holdings), "entries": list(entries), "no_entry_reason_md": "" if entries else "沒有好機會", "summary": "摘要"}


def run(positions=(), key="sk-ant-oat01-x", args=(), last_day="2026-12-24", **state):
    """跑一次，回傳 (帳本, 日誌, 送出的通知)"""
    ledger = copy.deepcopy(LEDGER)
    ledger["positions"] = list(copy.deepcopy(positions))
    ledger["state"].update(last_day=last_day, **state)
    json.dump(ledger, open(pt.LEDGER_PATH, "w", encoding="utf-8"), ensure_ascii=False)
    open(pt.JOURNAL_PATH, "w", encoding="utf-8").write("以前的日誌\n")
    answer = {"is_error": False, "api_error_status": None, "result": "", "usage": {"output_tokens": 1500}, "structured_output": reply.get("decision")}
    json.dump({**answer, **reply.get("raw", {})}, open("reply.json", "w", encoding="utf-8"), ensure_ascii=False)
    os.environ["CLAUDE_TOKEN"], sys.argv = key, ["paper_trader.py", *args]
    sent.clear()
    if asked():
        os.remove("asked.json")
    with contextlib.redirect_stdout(io.StringIO()) as out:
        pt.main()
    assert not key or key not in out.getvalue() + str(sent)     # 公開的 repo，紀錄裡不能有金鑰
    return json.load(open(pt.LEDGER_PATH, encoding="utf-8")), open(pt.JOURNAL_PATH, encoding="utf-8").read(), list(sent)


# ── 沒有金鑰：照規則停損、停利、到期；說得出原因 ──
POS = [held("1101", 30, 28.5, 33), held("6488", 500, 475, 540), held("2330", 1000, 950, 1100, "2026-12-28"), held("9999", 10, 9, 11)]
ledger, journal, msgs = run(POS, key="")
assert [(c["symbol"], c["exit_price"], c["exit_date"]) for c in ledger["closed_trades"]] == [("1101", 28.0, "2026-12-28"), ("6488", 545.0, "2026-12-28"), ("2330", 1080.0, "2026-12-28")]
assert ledger["closed_trades"][0]["net_pnl_twd"] == 2800 - 20 - 8 - 3020 and [p["symbol"] for p in ledger["positions"]] == ["9999"] and not asked()
assert len(msgs) == 1 and msgs[0]["problem"] == "還沒有設定 Claude 的憑證" and msgs[0]["as_of"] == "2026-12-28" and "出場 1101" in msgs[0]["text"] and "### 2026/12/28（" in journal

# ── 同一個交易日只處理一次；放假時收盤價停在上一個交易日，也不會重跑 ──
ledger, journal, msgs = run(POS, last_day="2026-12-28")
assert len(ledger["positions"]) == 4 and journal == "以前的日誌\n" and not msgs and not asked()

# ── 進場：價格和劇本由程式決定，不合規則的擋下來 ──
reply = {"decision": decide([entry("4763", "B1", amount=20000), *(entry(s, "B1") for s in ("2606", "1210", "1229", "1301")), entry("2303", "A", 47, 55, 58), entry("2002", "A", 21, 25, 26), entry("1101", "A", 26, 33, 34), entry("2303", "A", 47, 55, 58)])}
ledger, journal, msgs = run()
assert [(p["symbol"], p["name"], p["entry_price"], p["shares"], p["stop_loss"], p["expiry_date"], p["entry_date"]) for p in ledger["positions"]] == [
    ("4763", "股票4763", 51, 392, 47.5, "2027-01-12", "2026-12-28"), ("2303", "亂寫的", 50.0, 200, 47.0, "2027-01-11", "2026-12-28")], ledger["positions"]
assert ledger["cash"] == round(60000 - 392 * 51 - 28 - 200 * 50 - 20, 2) and ledger["state"]["last_day"] == "2026-12-28", ledger["cash"]
for text in ("2606 不是這個交易日有通知的突破", "1210 不是這個", "1229 不是這個", "1301 的停損、停利和進場價 43.5 對不上", "2002 的停損、停利和進場價 20.0 對不上", "1101 不在系統A", "2303 已經持有"):
    assert text in journal, text
assert msgs[0]["problem"] == "" and "進場 4763" in msgs[0]["text"]
assert "・4763 股票4763 392 股，收 52.0，+2.0%（停損 47.5）\n・2303 " in msgs[0]["text"] and msgs[0]["text"].endswith("總資產 60,344 元（現金 29,960），比本金 +101.1%"), msgs[0]["text"]
args, prompt = asked()["args"], asked()["prompt"]
assert args[:6] == ["-p", "--model", pt.MODEL, "--tools", "", "--output-format"] and json.loads(args[args.index("--json-schema") + 1]) == pt.DECISION
assert "CLAUDE_CODE_OAUTH_TOKEN" in asked()["env"] and not {"SECRET", "CLAUDE_TOKEN", "ACTIONS_ID_TOKEN_REQUEST_URL"} & set(asked()["env"])
assert "4763" in prompt and not any(s in prompt for s in ("2606", "1210", "1229")) and "### 第 2 層 觸發價與劇本" in prompt and "持有名單" not in prompt and "軟體架構" not in prompt and "2026-12-28，已經收盤" in prompt
run(key="sk-ant-api03-x")
assert "ANTHROPIC_API_KEY" in asked()["env"] and "CLAUDE_CODE_OAUTH_TOKEN" not in asked()["env"]
run(key='"sk-ant-oat01-ab\n  cd"\n')           # 貼上時多了引號、被換行切斷
assert asked()["token"] == "sk-ant-oat01-abcd"
assert "存的不是 Claude 的憑證" in run(key="AIza-別家的金鑰")[2][0]["problem"] and not asked()

# ── Claude 決定出場或續抱；到期的一定出場 ──
reply = {"decision": decide(holdings=[{"symbol": "1101", "action": "hold", "reason_md": "理由"}, {"symbol": "2330", "action": "hold", "reason_md": "想再等"}, {"symbol": "6488", "action": "exit", "reason_md": "停利"}])}
ledger, journal, _ = run(POS)
assert [c["symbol"] for c in ledger["closed_trades"]] == ["6488", "2330"] and "2330 到期未出場，程式強制出場" in journal

# ── 暫停新倉、只檢查持倉（App 的掃描不是這個交易日的）：都不進場 ──
reply = {"decision": decide([entry("4763", "B1")])}
assert not run(paused_until="2027-01-04")[0]["positions"] and run(paused_until="2026-12-20")[0]["positions"]
app["feed"] = {**FEED, "latest_scan": {"scanned_at": "2026-12-29 09:31:00", "results": [{"symbol": "2303"}]}}
ledger, journal, _ = run()
assert not ledger["positions"] and "（只檢查持倉）" in journal and "4763" not in asked()["prompt"]

# ── 沒有符合條件的突破：不進 B1，系統A 不受影響 ──
app["feed"] = {**FEED, "watchpool": {"gate": {"pass": True}, "results": [pool("4763", 50, 51, pushed=0)]}}
reply = {"decision": decide([entry("4763", "B1"), entry("2303", "A", 47, 55, 58)])}
ledger, journal, _ = run()
assert [p["symbol"] for p in ledger["positions"]] == ["2303"] and "沒有，這次不進 B1" in asked()["prompt"] and "4763 不是這個交易日有通知的突破" in journal
app["feed"] = FEED

# ── Claude 出錯：改用規則，並說明原因 ──
for bad, why in (({"raw": {"is_error": True, "api_error_status": 401, "result": "Failed to authenticate. API Error: 401 Invalid bearer token"}}, "憑證無效或過期"),
                 ({"raw": {"is_error": True, "api_error_status": 429, "result": "You've hit your session limit"}}, "沒有完整回答（You've hit your session limit）"),
                 ({"raw": {"result": "不想回答"}}, "沒有完整回答（不想回答）")):
    reply = bad
    ledger, journal, msgs = run(POS[:1])
    assert why in msgs[0]["problem"] and [c["symbol"] for c in ledger["closed_trades"]] == ["1101"] and not ledger["positions"], (why, msgs)
os.rename("bin/claude", "bin/沒有安裝")
assert "Claude Code 沒有正常執行（FileNotFoundError）" in run()[2][0]["problem"]
os.rename("bin/沒有安裝", "bin/claude")

# ── 試跑：完整跑一次但不記帳，處理過的交易日也可以 ──
reply = {"decision": decide([entry("4763", "B1")])}
ledger, journal, msgs = run(args=["--test"], last_day="2026-12-28")
assert not ledger["positions"] and ledger["cash"] == 60000 and journal == "以前的日誌\n" and "試跑，不記帳" in msgs[0]["text"] and "進場 4763" in msgs[0]["text"]

app["feed"] = {**FEED, "latest_scan": {"scanned_at": "2026-12-25 09:31:00", "results": [{"symbol": "2303"}]}}
assert "進場 4763" in run(args=["--test"])[2][0]["text"]          # 假日試跑，掃描的日期對不上也要做進場判斷
app["feed"] = FEED

# ── App 和開放資料都讀不到：不處理，留給下一次 ──
app["closes"] = None
try:
    run(POS)
    assert False
except SystemExit as e:
    assert "讀不到收盤價" in str(e)
assert len(json.load(open(pt.LEDGER_PATH, encoding="utf-8"))["positions"]) == 4
print("✅ 每日模擬交易：通過")
