"""
本地驗證每日模擬交易：進出場、記帳、晚跑和重複執行。不連網路，也不會動到帳本。
執行方式：uv run --with-requirements scripts/paper_trader.py scripts/test_paper_trader.py
"""
import contextlib
import copy
import io
import json
import os
import shutil
import sys
import tempfile
from datetime import date

import anthropic
import httpx2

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


def pool(symbol, trigger, status):
    return {"symbol": symbol, "name": f"股票{symbol}", "trigger_price": trigger, "stop_loss": trigger * .95, "take_profit_low": trigger * 1.08,
            "take_profit_high": trigger * 1.1, "expire_date": "2027-01-12", "status": status, "updated_at": "2026-12-28 10:16:00"}


def entry(symbol, system, stop=0.0, low=0.0, high=0.0, amount=10000):
    return {"symbol": symbol, "name": "亂寫的", "market": "TWSE", "system": system, "amount_twd": amount, "stop_loss": stop, "take_profit_low": low,
            "take_profit_high": high, "expiry_date": "2027-01-11", "note": "", "reason_md": "理由"}


CLOSES = {"1101": 28.0, "2330": 1080.0, "6488": 545.0, "2303": 50.0, "2002": 20.0, "4763": 52.0}
FEED = {"latest_scan": {"scanned_at": "2026-12-28 15:06:16", "results": [{"symbol": "2303"}, {"symbol": "2002"}]}, "otc_regime": {"date": "2026-12-28", "prob": .3, "state": "偏弱"},
        "watchpool": {"gate": {"pass": True}, "results": [pool("4763", 50.25, "已觸發"), pool("2606", 67.84, "候選")]}}
app = {"closes": {"date": "2026-12-28", "closes": CLOSES}, "feed": FEED}
sent, asked, reply = [], [], {}


def app_request(path, body=None):
    if body:
        return sent.append(body)
    if app["closes"] is None:
        raise TimeoutError
    return app["closes"]


def claude(request):
    """假的 Claude API：記下收到的內容，回覆 reply 裡設定的"""
    asked.append(json.loads(request.content))
    if "error" in reply:
        status, kind, text = reply["error"]
        return httpx2.Response(status, json={"type": "error", "error": {"type": kind, "message": text}})
    return httpx2.Response(200, json={
        "id": "m", "type": "message", "role": "assistant", "model": pt.MODEL, "stop_reason": reply.get("stop", "end_turn"), "stop_sequence": None,
        "content": [{"type": "text", "text": json.dumps(reply["decision"], ensure_ascii=False)}], "usage": {"input_tokens": 20000, "output_tokens": 1500}})


real = anthropic.Anthropic
anthropic.Anthropic = lambda api_key, max_retries: real(api_key=api_key, max_retries=0, http_client=httpx2.Client(transport=httpx2.MockTransport(claude)))
pt.app_request = app_request
pt.http_get = lambda url, **kw: json.dumps(app["feed"]) if "paper-feed" in url else "[]"
os.environ["ACTIONS_ID_TOKEN_REQUEST_URL"] = "x"
decide = lambda entries=(), holdings=(): {"gate_text": "偏空", "holdings": list(holdings), "entries": list(entries), "no_entry_reason_md": "" if entries else "沒有好機會", "summary": "摘要"}


def run(positions=(), key="sk-ant-api03-x", args=(), last_day="2026-12-24", **state):
    """跑一次，回傳 (帳本, 日誌, 送出的通知)"""
    ledger = copy.deepcopy(LEDGER)
    ledger["positions"] = list(copy.deepcopy(positions))
    ledger["state"].update(last_day=last_day, **state)
    json.dump(ledger, open(pt.LEDGER_PATH, "w", encoding="utf-8"), ensure_ascii=False)
    open(pt.JOURNAL_PATH, "w", encoding="utf-8").write("以前的日誌\n")
    os.environ["ANTHROPIC_API_KEY"], sys.argv = key, ["paper_trader.py", *args]
    sent.clear(), asked.clear()
    with contextlib.redirect_stdout(io.StringIO()) as out:
        pt.main()
    assert not key or key not in out.getvalue() + str(sent)     # 公開的 repo，紀錄裡不能有金鑰
    return json.load(open(pt.LEDGER_PATH, encoding="utf-8")), open(pt.JOURNAL_PATH, encoding="utf-8").read(), list(sent)


# ── 沒有金鑰：照規則停損、停利、到期；說得出原因 ──
POS = [held("1101", 30, 28.5, 33), held("6488", 500, 475, 540), held("2330", 1000, 950, 1100, "2026-12-28"), held("9999", 10, 9, 11)]
ledger, journal, msgs = run(POS, key="")
assert [(c["symbol"], c["exit_price"], c["exit_date"]) for c in ledger["closed_trades"]] == [("1101", 28.0, "2026-12-28"), ("6488", 545.0, "2026-12-28"), ("2330", 1080.0, "2026-12-28")]
assert ledger["closed_trades"][0]["net_pnl_twd"] == 2800 - 20 - 8 - 3020 and [p["symbol"] for p in ledger["positions"]] == ["9999"] and not asked
assert len(msgs) == 1 and msgs[0]["problem"] == "還沒有設定 Claude 金鑰" and msgs[0]["as_of"] == "2026-12-28" and "出場 1101" in msgs[0]["text"] and "### 2026/12/28（" in journal
assert "不是 Claude API 金鑰" in run(key="sk-ant-oat01-x")[2][0]["problem"] and not asked

# ── 同一個交易日只處理一次；放假時收盤價停在上一個交易日，也不會重跑 ──
ledger, journal, msgs = run(POS, last_day="2026-12-28")
assert len(ledger["positions"]) == 4 and journal == "以前的日誌\n" and not msgs and not asked

# ── 進場：價格和劇本由程式決定，不合規則的擋下來 ──
reply = {"decision": decide([entry("4763", "B1", amount=20000), entry("2606", "B1"), entry("2303", "A", 47, 55, 58), entry("2002", "A", 21, 25, 26), entry("1101", "A", 26, 33, 34), entry("2303", "A", 47, 55, 58)])}
ledger, journal, msgs = run()
assert [(p["symbol"], p["name"], p["entry_price"], p["shares"], p["stop_loss"], p["expiry_date"], p["entry_date"]) for p in ledger["positions"]] == [
    ("4763", "股票4763", 50.25, 398, 50.25 * .95, "2027-01-12", "2026-12-28"), ("2303", "亂寫的", 50.0, 200, 47.0, "2027-01-11", "2026-12-28")], ledger["positions"]
assert ledger["cash"] == round(60000 - 398 * 50.25 - 28 - 200 * 50 - 20, 2) and ledger["state"]["last_day"] == "2026-12-28", ledger["cash"]
for text in ("2606 不是準備池裡已觸發的", "2002 的停損、停利和收盤價 20.0 對不上", "1101 不在系統A", "2303 已經持有"):
    assert text in journal, text
assert msgs[0]["problem"] == "" and "進場 4763" in msgs[0]["text"]
body, prompt = asked[0], asked[0]["messages"][0]["content"]
assert body["model"] == pt.MODEL and body["output_config"]["format"]["type"] == "json_schema"
assert "### 第 2 層 觸發價與劇本" in prompt and "偏弱" in prompt and "持有名單" not in prompt and "軟體架構" not in prompt and "2026-12-28，已經收盤" in prompt

# ── Claude 決定出場或續抱；到期的一定出場 ──
reply = {"decision": decide(holdings=[{"symbol": "1101", "action": "hold", "reason_md": "理由"}, {"symbol": "2330", "action": "hold", "reason_md": "想再等"}, {"symbol": "6488", "action": "exit", "reason_md": "停利"}])}
ledger, journal, _ = run(POS)
assert [c["symbol"] for c in ledger["closed_trades"]] == ["6488", "2330"] and "2330 到期未出場，程式強制出場" in journal

# ── 暫停新倉、只檢查持倉（App 的掃描不是這個交易日的）：都不進場 ──
reply = {"decision": decide([entry("4763", "B1")])}
assert not run(paused_until="2027-01-04")[0]["positions"] and run(paused_until="2026-12-20")[0]["positions"]
app["feed"] = {**FEED, "latest_scan": {"scanned_at": "2026-12-29 09:31:00", "results": [{"symbol": "2303"}]}}
ledger, journal, _ = run()
assert not ledger["positions"] and "（只檢查持倉）" in journal and "準備池" not in asked[0]["messages"][0]["content"].split("== 注意 ==")[1]
app["feed"] = FEED

# ── Claude 出錯：改用規則，並說明原因 ──
for bad, why in (({"error": (401, "authentication_error", "invalid x-api-key")}, "金鑰無效"),
                 ({"error": (400, "invalid_request_error", "Your credit balance is too low to access the Anthropic API.")}, "額度用完"),
                 ({"error": (529, "overloaded_error", "Overloaded")}, "HTTP 529"),
                 ({"decision": {"gate_text": "少了其他欄位"}}, "讀不出來"),
                 ({"decision": decide([entry("4763", "B1")]), "stop": "refusal"}, "沒有完整回答")):
    reply = bad
    ledger, journal, msgs = run(POS[:1])
    assert why in msgs[0]["problem"] and [c["symbol"] for c in ledger["closed_trades"]] == ["1101"] and not ledger["positions"], (why, msgs)

# ── 試跑：完整跑一次但不記帳，處理過的交易日也可以 ──
reply = {"decision": decide([entry("4763", "B1")])}
ledger, journal, msgs = run(args=["--test"], last_day="2026-12-28")
assert not ledger["positions"] and ledger["cash"] == 60000 and journal == "以前的日誌\n" and "試跑，不記帳" in msgs[0]["text"] and "進場 4763" in msgs[0]["text"]

# ── App 和開放資料都讀不到：不處理，留給下一次 ──
app["closes"] = None
try:
    run(POS)
    assert False
except SystemExit as e:
    assert "讀不到收盤價" in str(e)
assert len(json.load(open(pt.LEDGER_PATH, encoding="utf-8"))["positions"]) == 4
print("✅ 每日模擬交易：通過")
