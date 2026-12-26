#!/usr/bin/env python3
"""
Stack_FBS 模擬投資人 — 在 GitHub Actions 執行（.github/workflows/paper_trader.yml）

向 App 讀最近一個交易日的收盤價、掃描結果和準備池 → Claude 判斷進出場 → 程式核對並記帳
→ 更新 ledger.json 和 JOURNAL.md → 由 App 送 Telegram 通知。不構成投資建議。

- 價格、股數、手續費一律由程式算，Claude 只決定買賣和理由
- 處理的是「App 有收盤價的最近一個交易日」，不是執行的那一天。GitHub 的排程常晚好幾個小時，過了半夜才跑也沒關係；
  同一個交易日只處理一次，所以一天可以排好幾次
- Claude 用 Claude Code 的指令（claude -p）呼叫，憑證可以是訂閱方案的，不一定要付費的 API
- 沒有憑證或呼叫失敗時，只檢查停損、停利和到期，並在通知裡說明原因
"""
import json
import math
import os
import re
import subprocess
import sys
import time
import urllib.request
import urllib.error
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Asia/Taipei")
NOW = datetime.now(TZ)
DAY = NOW.date()        # 處理哪一個交易日，main() 讀到收盤價以後才會定

APP_URL = "https://hsin-trading-stackapp.fly.dev"
FEED_URL = os.environ.get("FEED_URL", f"{APP_URL}/api/public/paper-feed")
METHOD_PATH = "project-state.md"        # 系統A、系統B 的方法
MODEL = "claude-opus-5-6"
LEDGER_PATH = "paper_trading/ledger.json"
JOURNAL_PATH = "paper_trading/JOURNAL.md"

FEE_RATE, FEE_MIN, TAX_RATE = 0.001425, 20, 0.003


def log(msg):
    print(f"[{datetime.now(TZ):%H:%M:%S}] {msg}", flush=True)


def http_get(url, timeout=30, retries=3, headers=None):
    last = None
    for i in range(retries):
        try:
            req = urllib.request.Request(url, headers=headers or {"User-Agent": "stack-fbs-paper-trader/1.0"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read().decode("utf-8", errors="replace")
        except Exception as e:  # noqa: BLE001
            last = e
            log(f"  fetch 失敗 ({i+1}/{retries}) {url.split('?')[0]}: {e}")
            time.sleep(3 * (i + 1))
    log(f"  放棄：{last}")
    return None


# ---------- 資料抓取 ----------

def fetch_feed():
    log("抓取 paper-feed …")
    raw = http_get(FEED_URL)
    if not raw:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        log("  feed 非合法 JSON")
        return None


def _num(s):
    try:
        return float(str(s).replace(",", ""))
    except (ValueError, TypeError):
        return None


def fetch_closes():
    """回傳 (收盤價 {代號: 價格}, 哪一天的)。上市＋上櫃最近一個交易日的，都由 App 提供。
    證交所和櫃買中心的網站不准用程式讀；官方的開放資料可以，但上市的要隔天清晨才更新，所以只當備用。"""
    log("向 App 讀收盤價 …")
    try:
        got = app_request("/api/tw-closes")
        closes, day = got["closes"], got["date"]
    except Exception as e:  # noqa: BLE001
        log(f"  讀不到（{type(e).__name__} {getattr(e, 'code', '')}），改用開放資料 …")
        closes, day = fetch_open_data()
    log(f"  {len(closes)} 檔，{day or '沒有資料'}")
    return closes, parse_dt(day)


def fetch_open_data():
    """證交所、櫃買中心的開放資料，只有最新一天。兩邊日期不同時只用新的，不把不同天的價格混在一起。"""
    feeds = []
    for url, code, price in (
            ("https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL", "Code", "ClosingPrice"),
            ("https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes", "SecuritiesCompanyCode", "Close")):
        try:
            rows = json.loads(http_get(url) or "[]")
            roc = rows[0]["Date"]
            feeds.append((f"{int(roc[:-4]) + 1911}-{roc[-4:-2]}-{roc[-2:]}",
                          {r[code].strip(): c for r in rows if (c := _num(r[price])) is not None}))
        except (ValueError, KeyError, IndexError) as e:
            log(f"  開放資料讀取失敗：{type(e).__name__}")
    day = max((d for d, _ in feeds), default="")
    return {s: c for d, x in feeds if d == day for s, c in x.items()}, day


# ---------- 費用計算 ----------

def buy_fee(amount):
    return max(FEE_MIN, round(amount * FEE_RATE))


def sell_costs(mv):
    return max(FEE_MIN, round(mv * FEE_RATE)), round(mv * TAX_RATE)


# ---------- 主邏輯 ----------

def parse_dt(s):
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(str(s)[:19], fmt).date()
        except ValueError:
            continue
    return None


def dedupe_watchpool(items):
    seen, out = set(), []
    for it in items:
        key = (it.get("symbol"), it.get("trigger_price"))
        if key not in seen:
            seen.add(key)
            out.append(it)
    return out


def review_positions(positions, closes):
    out = []
    for p in positions:
        close = closes.get(p["symbol"])
        r = {"symbol": p["symbol"], "name": p.get("name"), "close": close}
        if close:
            fee, tax = sell_costs(close * p["shares"])
            net = close * p["shares"] - fee - tax - p["total_cost"]
            r.update({
                "vs_entry_pct": round((close / p["entry_price"] - 1) * 100, 2),
                "stop_loss": p.get("stop_loss"),
                "stop_hit": bool(p.get("stop_loss")) and close <= p["stop_loss"],
                "take_profit_low": p.get("take_profit_low"),
                "tp_hit": bool(p.get("take_profit_low")) and close >= p["take_profit_low"],
                "unrealized_net_twd": round(net, 1),
            })
        exp = parse_dt(p.get("expiry_date"))
        if exp:
            r["expiry_date"] = str(exp)
            r["expired"] = DAY >= exp
        out.append(r)
    return out


class NoDecision(Exception):
    """這次沒有 Claude 的判斷，訊息就是原因"""


def rules_decision(reviews, why):
    """沒有 Claude 的判斷時用：只看停損、停利和到期，不進場"""
    holdings = []
    for r in reviews:
        if r.get("expired"):
            act, reason = "exit", "到期，依規則出場"
        elif r.get("stop_hit"):
            act, reason = "exit", f"收盤 {r['close']} 跌破停損 {r['stop_loss']}，依規則出場"
        elif r.get("tp_hit"):
            act, reason = "exit", f"收盤 {r['close']} 達停利下緣 {r['take_profit_low']}，依規則出場"
        elif r.get("close") is None:
            act, reason = "hold", "沒有收盤價，先續抱"
        else:
            act, reason = "hold", f"收盤 {r['close']} 沒有碰到停損 {r.get('stop_loss')}、停利 {r.get('take_profit_low')}"
        holdings.append({"symbol": r["symbol"], "action": act, "reason_md": reason})
    return {"gate_text": "這次沒有判斷", "holdings": holdings, "entries": [],
            "no_entry_reason_md": f"沒有做進場判斷（{why}）。",
            "summary": f"⚠️ 沒有做進場判斷：{why}。只檢查了停損、停利和到期。"}


def _object(**fields):
    return {"type": "object", "additionalProperties": False, "required": list(fields), "properties": fields}


def _text(note):
    return {"type": "string", "description": note}


NUMBER = {"type": "number"}
DECISION = _object(         # Claude 要照這個格式回答
    gate_text=_text("大盤狀況，一句話"),
    holdings={"type": "array", "items": _object(
        symbol=_text("代號"), action={"enum": ["hold", "exit"]},
        reason_md=_text("續抱或出場的理由，要提到收盤價和停損、停利、劇本的關係"))},
    entries={"type": "array", "items": _object(
        symbol=_text("代號"), name=_text("名稱"), market={"enum": ["TWSE", "TPEX"]}, system={"enum": ["A", "B1"]},
        amount_twd={"type": "integer", "description": "想投入的金額，股數由程式算"},
        stop_loss=NUMBER, take_profit_low=NUMBER, take_profit_high=NUMBER,
        expiry_date=_text("最晚出場日 YYYY-MM-DD"), note=_text("之後要注意的劇本重點"), reason_md=_text("進場理由"))},
    no_entry_reason_md=_text("沒有進場的理由；有進場就留空白"),
    summary=_text("通知用的 2 到 3 行摘要，不含持股和帳本數字（程式會補）"))


def call_claude(prompt):
    """用 claude -p 問一次，不給它任何工具。憑證是 claude setup-token 產生的（sk-ant-oat 開頭，用訂閱方案的額度），
    或 API 金鑰（sk-ant-api 開頭，另外計費）"""
    saved = "".join(os.environ.get("CLAUDE_TOKEN", "").split())     # 從終端機複製時，長的憑證常被換行切斷
    if not saved:
        raise NoDecision("還沒有設定 Claude 的憑證")
    found = re.search(r"sk-ant-(oat|api)[\w-]+", saved)
    if not found:
        raise NoDecision("存的不是 Claude 的憑證，要 sk-ant-oat 或 sk-ant-api 開頭的")
    token, name = found[0], "CLAUDE_CODE_OAUTH_TOKEN" if found[1] == "oat" else "ANTHROPIC_API_KEY"
    log(f"呼叫 Claude（{MODEL}，用 {name}）…")
    try:
        run = subprocess.run(
            ["claude", "-p", "--model", MODEL, "--tools", "", "--output-format", "json", "--json-schema", json.dumps(DECISION),
             "--system-prompt", "你是台股波段紙上交易的決策者，這是模擬，不是真的下單。價格、股數和費用由外部程式算，"
                                "你只負責買賣決定和理由。用繁體中文和台股術語，紅是漲、綠是跌。"],
            input=prompt, capture_output=True, text=True, timeout=600,
            env={"PATH": os.environ["PATH"], "HOME": os.environ["HOME"], name: token})
        out = json.loads(run.stdout)
    except (OSError, ValueError, subprocess.TimeoutExpired) as e:
        raise NoDecision(f"Claude Code 沒有正常執行（{type(e).__name__}）")
    if out.get("api_error_status") in (401, 403):
        raise NoDecision("Claude 的憑證無效或過期")
    if out.get("is_error") or not out.get("structured_output"):
        raise NoDecision(f"Claude 沒有完整回答（{str(out.get('result'))[:100]}）")
    log(f"  輸出 {out['usage']['output_tokens']:,} tokens，{out.get('duration_ms', 0) / 1000:.0f} 秒")
    return out["structured_output"]


def otc_weak(feed):
    """櫃買氣象偏弱時不進 B1：2017 到 2026 年的模擬交易，偏多時進場平均每筆 +0.44%，偏弱時 −0.14%。沒有氣象資料就不擋"""
    return (feed.get("otc_regime") or {}).get("state") == "偏弱"


def build_prompt(mode, ledger, reviews, wp_items, feed, journal_tail):
    rules = "\n".join(f"- {r}" for r in ledger["meta"]["rules"])
    with open(METHOD_PATH, encoding="utf-8") as f:
        method = f.read()
    method = method[method.index("## 1. "):method.index("## 3. ")].strip()      # 只要系統A、系統B 的方法，其他是 App 的說明
    dump = lambda x: json.dumps(x, ensure_ascii=False)
    parts = [
        f"要處理的交易日：{DAY}，已經收盤。你在下一個交易日開盤前做決定。",
        "", "== 方法 ==", method,
        "", f"== 帳本規則（本金 {ledger['meta']['capital_twd']:,} 元；和上面的方法衝突時以這裡為準）==", rules,
        f"現金：{ledger['cash']:.2f}；暫停新倉到：{ledger['state'].get('paused_until') or '沒有暫停'}；"
        f"連續虧損：{ledger['stats'].get('consecutive_losses', 0)} 筆",
        "", "== 持倉和當天收盤（程式算好的，數字不要改）==", dump({"positions": ledger["positions"], "reviews": reviews}), "",
    ]
    if mode == "full":
        parts += [
            "== 大盤過濾 ==", dump((feed.get("watchpool") or {}).get("gate")),
            "", "== B1 準備池 ==", "櫃買氣象偏弱，這次不進 B1" if otc_weak(feed) else dump(wp_items),
            "", "== 系統A 掃描結果（前 40 檔）==", dump(feed["latest_scan"]["results"][:40]), "",
            "進場規則：\n"
            "- B1 只能選 status 是「已觸發」、觸發日是這個交易日或前一個交易日的。進場價、停損、停利和到期日用準備池的，你填的不算\n"
            "- A 要三關卡都通過、看得懂，寧缺勿濫；進場價是當天收盤價，停損要低於它，停利要高於它\n"
            "- 不追高。空手不進場也可以，但要說明理由\n"
            "- 部位大小不設上限，單筆至少 7,000 元",
        ]
    else:
        parts += ["== 注意 ==", "App 沒有這個交易日的掃描結果，這次只檢查持倉，entries 要是空的，並在 no_entry_reason_md 說明。"]
    parts += [
        "", "== 最近的日誌 ==", journal_tail[-2500:],
        "", "reviews 裡 expired 是 true 的一定要出場；stop_hit 是 true 的應該出場，除非有很強的理由並寫清楚。",
    ]
    return "\n".join(parts)


def apply_decisions(decision, ledger, reviews, wp_items, scan_results, closes, mode):
    """回傳 (exit_lines, entry_lines, warnings)；直接修改 ledger。"""
    warnings, exit_lines, entry_lines = [], [], []
    rev_by_sym = {r["symbol"]: r for r in reviews}

    # --- 出場（含強制熔斷）---
    actions = {h.get("symbol"): h for h in decision.get("holdings", [])}
    for p in list(ledger["positions"]):
        sym = p["symbol"]
        r = rev_by_sym.get(sym, {})
        act = (actions.get(sym) or {}).get("action", "hold")
        reason = (actions.get(sym) or {}).get("reason_md", "")
        if r.get("expired") and act != "exit":
            act, reason = "exit", (reason + "（10 交易日熔斷到期，程式強制出場）").strip()
            warnings.append(f"{sym} 到期未出場，程式強制出場")
        if act != "exit":
            continue
        close = r.get("close")
        if not close:
            warnings.append(f"{sym} 無收盤價，無法出場，改續抱")
            continue
        mv = close * p["shares"]
        fee, tax = sell_costs(mv)
        net = round(mv - fee - tax - p["total_cost"], 1)
        ledger["cash"] = round(ledger["cash"] + mv - fee - tax, 2)
        ledger["positions"].remove(p)
        ledger["closed_trades"].append({**p, "exit_date": str(DAY), "exit_price": close,
                                        "sell_fee": fee, "sell_tax": tax, "net_pnl_twd": net,
                                        "exit_reason": reason})
        st = ledger["stats"]
        st["total_closed"] += 1
        st["realized_pnl_net_twd"] = round(st.get("realized_pnl_net_twd", 0) + net, 1)
        if net < 0:
            st["losses"] += 1
            st["consecutive_losses"] = st.get("consecutive_losses", 0) + 1
        else:
            st["wins"] += 1
            st["consecutive_losses"] = 0
        color = "🔴" if net >= 0 else "🟢"
        exit_lines.append(f"{color} **出場 {sym} {p.get('name','')}**：{p['shares']} 股 @{close}，"
                          f"淨損益 {net:+,.1f}（費 {fee}＋稅 {tax}）。{reason}")

    if ledger["stats"].get("consecutive_losses", 0) >= 2:
        ledger["state"]["paused_until"] = str(DAY + timedelta(days=7))
        warnings.append(f"連續虧損 {ledger['stats']['consecutive_losses']} 筆 → 暫停新倉至 {ledger['state']['paused_until']}")

    # --- 進場 ---
    paused = ledger["state"].get("paused_until")
    paused_active = bool(paused) and DAY <= (parse_dt(paused) or DAY - timedelta(days=1))
    pool = {it.get("symbol"): it for it in wp_items}
    scan_syms = {r.get("symbol") for r in scan_results}
    held = {p["symbol"] for p in ledger["positions"]}
    for e in decision.get("entries", []):
        sym = e["symbol"].strip()
        w = pool.get(sym) or {}
        if mode != "full":
            warnings.append(f"{sym} 這次只檢查持倉，不進場")
            continue
        if paused_active:
            warnings.append(f"{sym} 還在暫停新倉的期間，不進場")
            continue
        if sym in held:
            warnings.append(f"{sym} 已經持有，不重複進場")
            continue
        if e["system"] == "B1":
            if w.get("status") != "已觸發":
                warnings.append(f"{sym} 不是準備池裡已觸發的股票，不進場")
                continue
            price = w["trigger_price"]
            e = {**e, "name": w["name"], "expiry_date": w["expire_date"], **{k: w[k] for k in ("stop_loss", "take_profit_low", "take_profit_high")}}
        else:
            price = closes.get(sym)
            if sym not in scan_syms or not price:
                warnings.append(f"{sym} 不在系統A 的掃描結果，不進場")
                continue
            if not e["stop_loss"] < price < e["take_profit_low"] <= e["take_profit_high"]:
                warnings.append(f"{sym} 的停損、停利和收盤價 {price} 對不上，不進場")
                continue
        amount = _num(e.get("amount_twd")) or 0
        shares = math.floor(amount / price)
        if shares * price < 7000:
            shares = math.ceil(7000 / price)
        cost = shares * price
        fee = buy_fee(cost)
        while shares > 0 and cost + fee > ledger["cash"]:
            shares -= 1
            cost = shares * price
            fee = buy_fee(cost)
        if shares <= 0 or cost < 7000:
            warnings.append(f"{sym} 現金不夠買到 7,000 元（剩 {ledger['cash']:.0f}），不進場")
            continue
        ledger["cash"] = round(ledger["cash"] - cost - fee, 2)
        ledger["positions"].append({
            "symbol": sym, "name": e.get("name", ""), "market": e.get("market", "TWSE"),
            "system": e.get("system", "B1"), "entry_date": str(DAY),
            "entry_price": price, "shares": shares, "amount": round(cost, 2),
            "buy_fee": fee, "total_cost": round(cost + fee, 2),
            "stop_loss": _num(e.get("stop_loss")), "take_profit_low": _num(e.get("take_profit_low")),
            "take_profit_high": _num(e.get("take_profit_high")), "expiry_date": e.get("expiry_date"),
            "note": e.get("note", ""),
        })
        held.add(sym)
        entry_lines.append(f"🔴 **進場 {sym} {e.get('name','')}（{e.get('system')}）**：{shares} 股 @{price}"
                           f"＝{cost:,.1f}，買費 {fee} → 成本 {cost+fee:,.1f}。"
                           f"停損 {e.get('stop_loss')}／停利 {e.get('take_profit_low')}–{e.get('take_profit_high')}"
                           f"／到期 {e.get('expiry_date')}。{e.get('reason_md','')}")
    return exit_lines, entry_lines, warnings


def render_journal(mode, decision, ledger, reviews, exit_lines, entry_lines, warnings, mv_total):
    hold_lines = []
    rev_by_sym = {r["symbol"]: r for r in reviews}
    for p in ledger["positions"]:
        r = rev_by_sym.get(p["symbol"], {})
        close = r.get("close")
        if p.get("entry_date") == str(DAY):
            continue  # 當日新進場，已列在進場決策
        h = next((x for x in decision.get("holdings", []) if x.get("symbol") == p["symbol"]), {})
        num = (f"收 {close}（vs 進場 {r.get('vs_entry_pct'):+}%）、未實現 {r.get('unrealized_net_twd'):+,.1f}"
               if close else "沒有收盤價")
        hold_lines.append(f"  - 🔴 **{p['symbol']} {p.get('name','')} 續抱**：{num}。{h.get('reason_md','')}")
    if not ledger["positions"] and not exit_lines:
        hold_lines.append("  - 空手，無持倉議題。")

    label = {"full": "", "risk_only": "（只檢查持倉）", "rules_only": "（沒有進場判斷）"}[mode]
    lines = [f"### {DAY:%Y/%m/%d}（{NOW:%m/%d %H:%M} 執行）— GitHub Actions{label}",
             "", f"- 大盤：{decision['gate_text']}",
             "- 持倉檢視：", *hold_lines,
             "- 進場決策：" + ("" if entry_lines else decision["no_entry_reason_md"] or "不進場。")]
    lines += [f"  - {l}" for l in entry_lines]
    lines.append("- 出場決策：" + ("無。" if not exit_lines else ""))
    lines += [f"  - {l}" for l in exit_lines]
    if warnings:
        lines.append("- ⚠️ 程式警示：" + "；".join(warnings))
    st = ledger["stats"]
    lines.append(f"- 帳本：現金 {ledger['cash']:,.2f} / 持倉市值 {mv_total:,.2f} / "
                 f"累計已實現淨損益 {st.get('realized_pnl_net_twd', 0):+,.1f}"
                 f"（{st.get('wins',0)}勝{st.get('losses',0)}敗）")
    return "\n".join(lines)


def status_lines(ledger, closes, mv_total):
    """通知最後的持股和總資產"""
    lines = ["持股：" + ("無" if not ledger["positions"] else "")]
    for p in ledger["positions"]:
        close = closes.get(p["symbol"]) or p["entry_price"]
        lines.append(f"・{p['symbol']} {p.get('name', '')} {p['shares']} 股，收 {close}，{(close / p['entry_price'] - 1) * 100:+.1f}%（停損 {p.get('stop_loss')}）")
    total, capital = ledger["cash"] + mv_total, ledger["meta"]["capital_twd"]
    return [*lines, f"總資產 {total:,.0f} 元（現金 {ledger['cash']:,.0f}），比本金 {(total / capital - 1) * 100:+.1f}%"]


def append_journal(text):
    with open(JOURNAL_PATH, "a", encoding="utf-8") as f:
        f.write("\n" + text + "\n")


def app_request(path, body=None):
    """向 App 讀資料；有 body 就是送資料。GitHub 會替這次執行簽發短期憑證，App 核對是這個 repo 的正式版才回應，
    所以這個公開的 repo 不用放任何 token。"""
    url, key = os.environ["ACTIONS_ID_TOKEN_REQUEST_URL"], os.environ["ACTIONS_ID_TOKEN_REQUEST_TOKEN"]
    req = urllib.request.Request(f"{url}&audience=hsin-trading-stackapp", headers={"Authorization": f"bearer {key}"})
    with urllib.request.urlopen(req, timeout=30) as r:
        token = json.load(r)["value"]
    req = urllib.request.Request(
        APP_URL + path, data=json.dumps(body).encode() if body else None,
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(req, timeout=90) as r:
        return json.load(r)


def push_tg(text, problem=""):
    """請 App 送 Telegram，並更新「系統」分頁的狀態"""
    if "ACTIONS_ID_TOKEN_REQUEST_URL" not in os.environ:
        log("不是在 GitHub Actions 執行，跳過通知")
        return
    try:
        app_request("/api/notify", {"text": text[:4000], "as_of": str(DAY), "problem": problem})
        log("Telegram 通知已送出")
    except Exception as e:  # noqa: BLE001
        log(f"Telegram 通知沒有送出（不影響帳本）：{type(e).__name__} {getattr(e, 'code', '')}")


def main():
    global DAY
    test = "--test" in sys.argv         # 用最近一個交易日的資料完整跑一次，只送通知，不記帳
    closes, day = fetch_closes()
    if not day:
        sys.exit("❌ 讀不到收盤價，下一次排程再試")
    DAY = day
    with open(LEDGER_PATH, encoding="utf-8") as f:
        ledger = json.load(f)
    if ledger["state"].get("last_day", "") >= str(DAY) and not test:
        log(f"{DAY} 已經處理過，不用再跑")
        return
    log(f"=== 模擬投資人 {DAY} ===")
    with open(JOURNAL_PATH, encoding="utf-8") as f:
        journal_tail = f.read()

    feed = fetch_feed() or {}
    scan, wp = feed.get("latest_scan") or {}, feed.get("watchpool") or {}
    mode = "full" if parse_dt(scan.get("scanned_at")) == DAY or test else "risk_only"       # 試跑一定會做進場判斷，掃描不是當天的也沒關係
    if mode == "risk_only":
        log("⚠️ App 沒有這個交易日的掃描結果，只檢查持倉")
    wp_items, scan_results = [] if otc_weak(feed) else dedupe_watchpool(wp.get("results") or []), scan.get("results") or []
    reviews = review_positions(ledger["positions"], closes)
    log(f"持倉 {len(reviews)} 檔、準備池 {len(wp_items)} 檔、系統A {len(scan_results)} 檔")

    problem = ""
    try:
        decision = call_claude(build_prompt(mode, ledger, reviews, wp_items, feed, journal_tail))
    except NoDecision as e:
        problem = str(e)
        log(f"❌ {problem}，只檢查停損、停利和到期")
        mode, decision = "rules_only", rules_decision(reviews, problem)

    exit_lines, entry_lines, warnings = apply_decisions(decision, ledger, reviews, wp_items, scan_results, closes, mode)
    mv_total = sum((closes.get(p["symbol"]) or p["entry_price"]) * p["shares"] for p in ledger["positions"])
    entry_text = render_journal(mode, decision, ledger, reviews, exit_lines, entry_lines, warnings, mv_total)
    print(entry_text)
    message = "\n".join([f"📒 模擬投資人 {DAY:%m/%d}{'（試跑，不記帳）' if test else ''}", decision["summary"], "",
                         *(x.replace("**", "") for x in [*exit_lines, *entry_lines]), *status_lines(ledger, closes, mv_total)])
    if not test:
        append_journal(entry_text)
        ledger["state"].update(last_day=str(DAY), last_run=f"{NOW:%Y-%m-%d %H:%M} 處理 {DAY}（{mode}）：出場 {len(exit_lines)}、進場 {len(entry_lines)}")
        with open(LEDGER_PATH, "w", encoding="utf-8") as f:
            json.dump(ledger, f, ensure_ascii=False, indent=2)
    push_tg(message, problem)
    log("=== 完成 ===")


if __name__ == "__main__":
    main()
