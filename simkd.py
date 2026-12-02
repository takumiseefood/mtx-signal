#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
60 分 20/120 定方向＋KD 挑進場點 模擬（推播標示【60分＋KD模擬】，與日K實單分開）
================================================================================
- 方向：最近一根已收盤 60 分K 的 20MA > 120MA 偏多、< 偏空
- 方向：前一根 60 分K 收盤在 20MA 之上偏多、之下偏空
- 進場（偏多）：60 分 KD 的 K < 50、60 分 MACD 綠柱短於前一根（成立後 6 小時內有效）
  ＋10 分K「突破→回踩守住→續強」（月半叔叔）：放量紅K收過前高 → 回踩收盤守在前高上且量縮 → 放量紅K收過突破K最高點 → 下一根 10 分K 開盤做多
  舊版：60 分 KD 的 K < 50 且上彎、60 分 MACD 綠柱短於前一根（準備進場），同時 5 分 KD 在 50 以下黃金交叉 → 下一根 5 分K 開盤做多
  偏空相反：60 分 K > 50 且下彎、MACD 紅柱短於前一根，同時 5 分 KD 在 50 以上死亡交叉 → 做空
- 出場：2 倍 ATR(60 分) 移動停損，或 60 分方向反轉（下一根 10 分K 開盤平倉）
- 停損後不立即再進場，等下一次 KD 條件成立
"""
import bisect
import datetime as dt
import json
import os

import signal as S
import sim60 as M

SIM_START = "2026-11-11 12:00"
MULT = 2.0
K60_L, K60_S = 50, 50   # 60分K 門檻：做多要低於 50 且上彎；做空要高於 50 且下彎
DIR = "px20"           # 方向："px20"＝前一根60分K收盤在 20MA 之上偏多、之下偏空（現行）；"cross"＝20MA/120MA
TURN = False           # 60分 KD 是否還要上彎／下彎（現行不需要）
TF = 10               # 進場時機用的 K 棒週期（分鐘）
RWIN = 6              # 60分「準備進場」成立後，6 根 60分K 內有效
BO_N, BO_VOLX, BO_WIN = 12, 1.3, 12   # 前高＝前 12 根最高；放量＝大於前 5 根均量 1.3 倍；突破後 12 根內要完成回踩＋續強
STRUCT = ""            # 趨勢結構濾網："" 關閉；"line"＝下降結構中要先突破下降壓力線且不再破底才做多；"strict"＝另需推過前一個反彈高點
STRUCT_K = 3           # 轉折點左右各幾根 60分K
ENTRY = "bo"        # 進場時機："both"＝60分KD<50上彎＋5分KD<50黃金交叉（現行）；"5m50"＝只看5分；"60kd"＝60分KD＋5分交叉（不限50）
ADJ_MIN = 50          # 防守價變動達 50 點才記一筆調整紀錄
SIDE = {1: "做多", -1: "做空", 0: "空手"}
TAG = "🎯【60分＋KD】"


def kd(B):
    K, D = [], []; k = d = 50.0
    for i, b in enumerate(B):
        w = B[max(0, i - 8):i + 1]; hh = max(x["h"] for x in w); ll = min(x["l"] for x in w)
        rsv = 50.0 if hh == ll else (b["c"] - ll) / (hh - ll) * 100
        k = k * 2 / 3 + rsv / 3; d = d * 2 / 3 + k / 3; K.append(k); D.append(d)
    return K, D


def ts(k): return dt.datetime.strptime(k, "%Y-%m-%d %H:%M").replace(tzinfo=M.TZ)


def cost(px): return 2 * (50 + px * 50 * 0.00002) / 50 + 4


def k10(t):
    """5 分K 開始時間 → 10 分K 開始時間（日盤自 08:45 起每 10 分、夜盤整 10 分）"""
    x = ts(t); hm = x.hour * 100 + x.minute
    if 845 <= hm < 1345:
        base = x.replace(hour=8, minute=45); y = base + dt.timedelta(minutes=int((x - base).total_seconds() // 600) * 10)
    else:
        y = x.replace(minute=x.minute - x.minute % 10)
    return y.strftime("%Y-%m-%d %H:%M")


def to10(bars):
    out = []
    for b in bars:
        k = k10(b["t"])
        if out and out[-1]["t"] == k:
            x = out[-1]; x["h"] = max(x["h"], b["h"]); x["l"] = min(x["l"], b["l"]); x["c"] = b["c"]; x["v"] = x.get("v", 0) + b.get("v", 0)
        else:
            out.append(dict(t=k, o=b["o"], h=b["h"], l=b["l"], c=b["c"], v=b.get("v", 0)))
    return out


def breakout(F):
    """月半叔叔「突破後有沒有站穩」：
    A 突破：紅K 收盤站上前高（前 BO_N 根最高）、前一根還在前高下、量 > 前 5 根均量×BO_VOLX
    B 回踩：之後的綠K或回落K 收盤都守在前高之上，且量比突破K小（量縮）；收盤跌回前高下＝突破失敗
    C 續強：再一根紅K 收過突破K最高點，且量大於回踩期間均量 → 這根就是進場訊號
    做空完全相反（跌破前低→反彈站不回→再創低）。回傳 C、FAIL、目前進行中的狀態"""
    C = [0] * len(F); FAIL = [0] * len(F); st = None; info = [None] * len(F)
    for i in range(BO_N + 5, len(F)):
        b = F[i]; pv = sum(x.get("v", 0) for x in F[i - 5:i]) / 5
        if st:
            sd = st["sd"]
            if sd * (b["c"] - st["lvl"]) < 0: FAIL[i] = sd; st = None
            elif i - st["a"] > BO_WIN: st = None
            elif st["pulled"] and sd * (b["c"] - st["ah"]) > 0 and sd * (b["c"] - b["o"]) > 0 and b.get("v", 0) > sum(st["bv"]) / len(st["bv"]):
                C[i] = sd; st = None
            elif sd * (b["c"] - b["o"]) < 0 or sd * (b["c"] - st["ac"]) < 0:
                if b.get("v", 0) >= st["av"]: FAIL[i] = sd; st = None        # 回踩卻放量：不算守住
                else: st["pulled"] = True; st["bv"].append(b.get("v", 0))
            info[i] = dict(st) if st else None
            if st or C[i] or FAIL[i]: continue
        ph = max(x["h"] for x in F[i - BO_N:i]); pl = min(x["l"] for x in F[i - BO_N:i])
        if b["c"] > b["o"] and b["c"] > ph and F[i - 1]["c"] <= ph and b.get("v", 0) > BO_VOLX * pv:
            st = dict(sd=1, lvl=ph, ah=b["h"], ac=b["c"], av=b.get("v", 0), a=i, at=b["t"], pulled=False, bv=[])
        elif b["c"] < b["o"] and b["c"] < pl and F[i - 1]["c"] >= pl and b.get("v", 0) > BO_VOLX * pv:
            st = dict(sd=-1, lvl=pl, ah=b["l"], ac=b["c"], av=b.get("v", 0), a=i, at=b["t"], pulled=False, bv=[])
        info[i] = dict(st) if st else None
    return C, FAIL, info


def structure(H, atr, k=None, mode=None):
    """月半叔叔「下降趨勢突破」：用 60 分K 轉折點判斷趨勢結構，回傳每根 60 分K 是否允許做多／做空。
    轉折高點＝左右各 k 根都比它低的高點（要等右邊 k 根走完才確認，不偷看未來）。
    下降結構（最近兩個轉折高點一高一低＝LH）：做多前必須「鬆動」——收盤站上兩個轉折高點連成的下降壓力線，
      且最近一個轉折低點之後沒有再明顯破底（不低於該低點 0.5×ATR）；mode="strict" 另需收盤推過最近的轉折高點（頸線）。
    上升結構（HL）反過來限制做空。"""
    k = k or STRUCT_K; mode = mode or STRUCT
    n = len(H); L = [True] * n; S_ = [True] * n; PH = []; PL = []; info = [None] * n
    for c in range(n):
        j = c - k
        if j >= k:
            if all(H[j]["h"] > H[x]["h"] for x in range(j - k, j + k + 1) if x != j): PH.append((j, H[j]["h"]))
            if all(H[j]["l"] < H[x]["l"] for x in range(j - k, j + k + 1) if x != j): PL.append((j, H[j]["l"]))
        a = atr[c] or 0; cl = H[c]["c"]
        if len(PH) >= 2 and PH[-1][1] < PH[-2][1]:                 # 下降結構
            (j1, p1), (j2, p2) = PH[-2], PH[-1]
            line = p2 + (p2 - p1) / (j2 - j1) * (c - j2)
            lowsince = min(H[x]["l"] for x in range(PL[-1][0], c + 1)) if PL else None
            ok = cl > line and (lowsince is None or lowsince >= PL[-1][1] - 0.5 * a)
            if mode == "strict": ok = ok and cl > p2
            L[c] = ok; info[c] = dict(sd=-1, line=line, neck=p2)
        if len(PL) >= 2 and PL[-1][1] > PL[-2][1]:                 # 上升結構
            (j1, p1), (j2, p2) = PL[-2], PL[-1]
            line = p2 + (p2 - p1) / (j2 - j1) * (c - j2)
            highsince = max(H[x]["h"] for x in range(PH[-1][0], c + 1)) if PH else None
            ok = cl < line and (highsince is None or highsince <= PH[-1][1] + 0.5 * a)
            if mode == "strict": ok = ok and cl < p2
            S_[c] = ok; info[c] = info[c] or dict(sd=1, line=line, neck=p2)
    return L, S_, info


def replay(F, H):
    """F＝已收盤 TF 分K（現行 10 分）、H＝已收盤 60 分K"""
    hk = [b["t"] for b in H]
    ind = S.indicators([dict(date=b["t"], open=b["o"], high=b["h"], low=b["l"], close=b["c"]) for b in H])
    K60, _ = kd(H); K5, D5 = kd(F)

    def c60(i):     # 5 分K i 收盤當下，最近一根已收盤 60 分K 的索引
        s = ts(F[i]["t"]); k = M.bar_start(s)
        if k is None: return -1
        j = bisect.bisect_left(hk, k)
        done = s + dt.timedelta(minutes=TF) >= ts(k) + dt.timedelta(hours=1)
        return j if (done and j < len(hk) and hk[j] == k) else j - 1

    HS = ind["hist"]
    BC, BF, BI = breakout(F)
    SL, SS, SI = structure(H, ind["atr"]) if STRUCT else ([True] * len(H), [True] * len(H), [None] * len(H))

    def ready(tr, c):
        """60 分「準備進場」：K<50 且 MACD 綠柱縮短（做多）；K>50 且 紅柱縮短（做空）。TURN=True 時另需 K 上彎／下彎"""
        if c < 2 or not tr: return False
        if tr > 0: return K60[c] < K60_L and (not TURN or K60[c] > K60[c - 1]) and HS[c] < 0 and HS[c] > HS[c - 1]
        return K60[c] > K60_S and (not TURN or K60[c] < K60[c - 1]) and HS[c] > 0 and HS[c] < HS[c - 1]

    pos = 0; e = ext = 0.0; act = 0; ent = None; trades = []; ev = []; adj = []; rec = None   # adj＝目前部位的防守價調整紀錄
    for i in range(1, len(F)):
        b = F[i]
        if act != pos and (act or pos):
            if pos:
                k = "exit" if pos * (b["o"] - e) > 0 else "stop"
                trades.append(dict(entry_t=ent, exit_t=b["t"], side=pos, entry=e, exit=b["o"],
                                   why=("出場" if k == "exit" else "停損") + "（方向反轉）")); ev.append((b["t"], k, pos)); pos = 0
            if act: pos, e, ext, ent = act, b["o"], b["o"], b["t"]; ev.append((b["t"], "entry", pos)); adj = []; rec = None
        c = c60(i - 1)
        if pos and c >= 0 and ind["atr"][c]:
            st = ext - pos * MULT * ind["atr"][c]
            if (pos > 0 and b["l"] <= st) or (pos < 0 and b["h"] >= st):
                px = min(b["o"], st) if pos > 0 else max(b["o"], st)
                k = "exit" if pos * (px - e) > 0 else "stop"
                trades.append(dict(entry_t=ent, exit_t=b["t"], side=pos, entry=e, exit=px, why="出場" if k == "exit" else "停損"))
                ev.append((b["t"], k, pos)); pos = 0
        if pos: ext = max(ext, b["h"]) if pos > 0 else min(ext, b["l"])
        c = c60(i); act = pos
        if pos and c >= 0 and ind["atr"][c]:
            cur = ext - pos * MULT * ind["atr"][c]
            if rec is None: rec = cur; adj.append(dict(t=b["t"], frm=None, to=cur))
            elif abs(cur - rec) >= ADJ_MIN: adj.append(dict(t=b["t"], frm=rec, to=cur)); rec = cur
        a20, a120 = (ind["ma20"][c], ind["ma120"][c]) if c >= 1 else (None, None)
        if DIR == "px20":          # 60分K 收盤在 20MA 之上偏多、之下偏空
            tr = 0 if a20 is None else (1 if H[c]["c"] > a20 else -1)
        else:                      # 60分 20MA 與 120MA 交叉
            tr = 0 if a20 is None or a120 is None else (1 if a20 > a120 else -1)
        if pos and tr != pos: act = 0
        if pos == 0 and tr:
            gx = K5[i] > D5[i] and K5[i - 1] <= D5[i - 1]; dx = K5[i] < D5[i] and K5[i - 1] >= D5[i - 1]
            if ENTRY == "5m50":        # 5 分 KD 在 50 以下黃金交叉做多；50 以上死亡交叉做空
                if tr > 0 and gx and K5[i] < 50: act = 1
                if tr < 0 and dx and K5[i] > 50: act = -1
            elif ENTRY == "bo":         # 60分準備（6 小時內）＋10分「突破→回踩守住→續強」
                if BC[i] == tr and any(ready(tr, c - k) for k in range(RWIN + 1)) and (SL[c] if tr > 0 else SS[c]): act = tr
            elif ENTRY == "both":
                if tr > 0 and ready(tr, c) and gx and K5[i] < 50: act = 1
                if tr < 0 and ready(tr, c) and dx and K5[i] > 50: act = -1
            else:
                if tr > 0 and K60[c] < 50 and K60[c] > K60[c - 1] and gx: act = 1
                if tr < 0 and K60[c] > 50 and K60[c] < K60[c - 1] and dx: act = -1
    c = c60(len(F) - 1)
    atr = ind["atr"][c]
    return dict(pos=pos, entry=e if pos else None, entry_t=ent if pos else None,
                stop=(ext - pos * MULT * atr) if pos else None, act=act, trend=tr, atr=atr,
                k60=K60[c], k60p=K60[c - 1], m60=HS[c], m60p=HS[c - 1], ready=ready(tr, c), ready_prev=ready(tr, c - 1),
                ready_win=any(ready(tr, c - k) for k in range(RWIN + 1)), bo=BI[-1], bo_fail=BF[-1], BC=BC, h60=H[c]["t"], c60=H[c]["c"], ma20=ind["ma20"][c], ma120=ind["ma120"][c],
                adj=adj if pos else [], K5=K5, D5=D5, K60=K60, ind=ind, trades=trades, events=ev)


def main():
    t = M.now(); log = []
    live = json.load(open(M.LIVE)) if os.path.exists(M.LIVE) else {}
    # 60 分K：逐筆檔＋本時段 1 分K，只取已收盤
    h = M.load60(); h.update({k: v for k, v in (live.get("bars") or {}).items() if k not in h})
    H = [h[k] for k in sorted(h) if ts(k) + dt.timedelta(hours=1) <= t]
    f = M.load5(); f.update({k: v for k, v in (live.get("bars5") or {}).items() if k not in f})
    keys = sorted(f)
    F5 = [f[k] for k in keys if ts(k) + dt.timedelta(minutes=5) <= t]
    f5 = next((f[k] for k in reversed(keys) if ts(k) + dt.timedelta(minutes=5) > t), None)
    A10 = to10(F5 + ([f5] if f5 else []))              # 已收盤 5 分K（＋正在走的那根）組成 10 分K
    F = [b for b in A10 if ts(b["t"]) + dt.timedelta(minutes=TF) <= t]
    forming = A10[-1] if A10 and ts(A10[-1]["t"]) + dt.timedelta(minutes=TF) > t else None
    if len(H) < 130 or len(F) < 50:
        print("K棒不足"); return
    st = replay(F, H)
    last = F[-1]
    fresh = t - (ts(last["t"]) + dt.timedelta(minutes=TF)) <= dt.timedelta(minutes=20)
    state = json.load(open(M.STATE_PATH)) if os.path.exists(M.STATE_PATH) else {"sent": []}
    G = lambda p, price, entry: "停利出場價" if p * (price - entry) > 0 else "停損價"
    # 60分K 條件剛成立（上一根還不成立）→「準備進場」提醒
    tr = st["trend"]
    if fresh and not st["pos"] and tr and st["ready"] and not st["ready_prev"]:
        L = tr > 0
        M.notify(f"kd-ready-{st['h60']}", f"🟡【60分＋KD】準備{SIDE[tr]}：60分K條件成立",
                 f"{st['h60'][5:]} 這根60分K收盤：K {st['k60']:.0f}（{'<50' if L else '>50'}），MACD {'綠' if L else '紅'}柱縮短（{st['m60p']:.0f}→{st['m60']:.0f}），收盤在20MA{'之上' if L else '之下'}\n"
                 f"接下來 6 小時內等 10分K「{'突破前高→回踩守住→放量再創高' if L else '跌破前低→反彈站不回→放量再破低'}」才進場\n"
                 f"※ 還不是進場訊號", state, 3, ["hourglass_flowing_sand"])
    bo = st["bo"]
    if fresh and not st["pos"] and tr and st["ready_win"] and bo and bo["sd"] == tr and bo["a"] == len(F) - 1:
        L = tr > 0
        M.notify(f"kd-bo-{bo['at']}", f"🟠【60分＋KD】10分K{'突破前高' if L else '跌破前低'} {bo['lvl']:.0f}",
                 f"{bo['at'][5:]} 這根10分K放量{'收在前高之上' if L else '收在前低之下'}（突破K{'高點' if L else '低點'} {bo['ah']:.0f}）\n"
                 f"接下來看回踩：收盤要守在 {bo['lvl']:.0f} {'之上' if L else '之下'}且量縮；再放量收{'過' if L else '破'} {bo['ah']:.0f} 才進場\n"
                 f"※ 還不是進場訊號", state, 3, ["eyes"])
    if fresh and st["act"] != st["pos"]:
        a, p = st["act"], st["pos"]; ref = last["c"]
        if a:
            dist = MULT * st["atr"]
            M.notify(f"kd-act-{last['t']}-{a}", f"{TAG}{SIDE[a]}進場",
                     f"{last['t'][5:]} 10分K收盤 {ref:.0f}\n方向：60分K收盤在 20MA {'之上' if a > 0 else '之下'}\n"
                     f"準備：60分K{'<50' if a > 0 else '>50'}、MACD{'綠' if a > 0 else '紅'}柱縮短（6小時內）\n"
                     f"時機：10分K {'突破前高→回踩守住→放量收過突破高點' if a > 0 else '跌破前低→反彈站不回→放量收破突破低點'}\n"
                     f"▶ 下一根10分K開盤{'買進' if a > 0 else '賣出'}\n⛔ 停損＝成交價 {'−' if a > 0 else '+'} {dist:.0f} 點（約 {ref - a * dist:.0f}）\n"
                     f"※ 策略訊號，僅供參考", state, 4, ["dart"])
        else:
            g = "出場（停利）" if p * (ref - st["entry"]) > 0 else "停損"
            M.notify(f"kd-flat-{last['t']}", f"{TAG}{SIDE[p]}單{g}",
                     f"方向反轉（60分K收盤{'跌破' if p > 0 else '站上'} 20MA）\n▶ 模擬：下一根10分K開盤平倉（目前約 {ref:.0f}，進場 {st['entry']:.0f}）\n※ 策略訊號，僅供參考",
                     state, 4, ["dart"])
    if fresh and st["events"] and st["events"][-1][0] == last["t"] and st["events"][-1][1] in ("stop", "exit") and not st["pos"]:
        x = st["trades"][-1]
        if x["exit_t"] == last["t"] and "均線" not in x["why"]:
            M.notify(f"kd-stop-{x['exit_t']}", f"{TAG}{SIDE[x['side']]}單{'停利出場' if x['why'] == '出場' else '停損'}",
                     f"觸及 {x['exit']:.0f}，進場 {x['entry']:.0f}，約 {x['side'] * (x['exit'] - x['entry']):+.0f} 點\n之後等下一次進場條件\n※ 策略訊號，僅供參考",
                     state, 4, ["dart"])
    if forming and st["pos"] and st["stop"]:
        if (st["pos"] > 0 and forming["l"] <= st["stop"]) or (st["pos"] < 0 and forming["h"] >= st["stop"]):
            g = G(st["pos"], st["stop"], st["entry"])
            M.notify(f"kd-stop-{forming['t']}", f"{TAG}{SIDE[st['pos']]}單{'停利出場' if g == '停利出場價' else '停損'}",
                     f"{g} {st['stop']:.0f}，進場 {st['entry']:.0f}，約 {st['pos'] * (st['stop'] - st['entry']):+.0f} 點\n之後等下一次進場條件\n※ 策略訊號，僅供參考",
                     state, 4, ["dart"])
    json.dump(state, open(M.STATE_PATH, "w", encoding="utf-8"), ensure_ascii=False)

    real = [x for x in st["trades"] if x["entry_t"] >= SIM_START]
    pts = sum(x["side"] * (x["exit"] - x["entry"]) - cost(x["entry"]) for x in real)
    if st["pos"] and st["entry_t"] >= SIM_START: pts += st["pos"] * ((forming or last)["c"] - st["entry"])
    hist = sum(x["side"] * (x["exit"] - x["entry"]) - cost(x["entry"]) for x in st["trades"])
    r1 = lambda v: None if v is None else round(v, 1)
    n5 = 180; s5 = len(F) - n5
    n6 = 120; s6 = len(H) - n6
    if st["act"] != st["pos"]:
        nxt = (f"{SIDE[st['act']]}進場" if st["act"] else "平倉") + "（下一根10分K開盤）"
    elif st["pos"]:
        nxt = f"續抱{SIDE[st['pos']]}"
    elif st["trend"] > 0:
        nxt = "等做多：60分準備（K<50、綠柱縮短）＋10分K突破前高→回踩守住→續強"
    elif st["trend"] < 0:
        nxt = "等做空：60分準備（K>50、紅柱縮短）＋10分K跌破前低→反彈站不回→續弱"
    else:
        nxt = "觀望"
    page_path = os.path.join(M.SITE, "data.json")
    page = json.load(open(page_path, encoding="utf-8")) if os.path.exists(page_path) else {}
    page["simkd"] = dict(
        updated=t.strftime("%Y-%m-%d %H:%M"), sim_start=SIM_START,
        tf=TF,
        bars5=[dict(t=F[i]["t"], o=F[i]["o"], h=F[i]["h"], l=F[i]["l"], c=F[i]["c"], v=F[i].get("v", 0), K=r1(st["K5"][i]), D=r1(st["D5"][i]), bo=st["BC"][i]) for i in range(s5, len(F))],
        forming=forming,
        k60=[dict(t=H[i]["t"], K=r1(st["K60"][i])) for i in range(s6, len(H))],
        markers=[dict(t=x, kind=k, side=sd) for x, k, sd in st["events"] if x >= F[s5]["t"]],
        markers60=[dict(t=M.bar_start(ts(x)), kind=k, side=sd) for x, k, sd in st["events"] if x >= H[max(0, len(H) - 180)]["t"]],
        status=dict(pos=st["pos"], entry=st["entry"], entry_t=st["entry_t"], stop=r1(st["stop"]), act=st["act"], next=nxt,
                    trend=st["trend"], ma20=r1(st["ma20"]), ma120=r1(st["ma120"]), atr=r1(st["atr"]),
                    k60=r1(st["k60"]), k60p=r1(st["k60p"]), m60=r1(st["m60"]), m60p=r1(st["m60p"]), ready=st["ready"], ready_win=st["ready_win"], h60=st["h60"], c60=st["c60"],
                    bo=(dict(sd=st["bo"]["sd"], lvl=round(st["bo"]["lvl"]), ah=round(st["bo"]["ah"]), at=st["bo"]["at"], pulled=st["bo"]["pulled"]) if st["bo"] else None), k5=r1(st["K5"][-1]), d5=r1(st["D5"][-1]),
                    last_t=last["t"], last_c=last["c"], sim_pts=round(pts), sim_trades=len(real),
                    hist_pts=round(hist), hist_trades=len(st["trades"]), hist_from=F[0]["t"]),
        open=(dict(entry_t=st["entry_t"], side=st["pos"], entry=round(st["entry"]), last=round((forming or last)["c"]),
                   adj=[dict(t=x["t"], frm=None if x["frm"] is None else round(x["frm"]), to=round(x["to"]),
                             lock=round(st["pos"] * (x["to"] - st["entry"]))) for x in st["adj"][-10:]][::-1]) if st["pos"] else None),
        trades=[dict(entry_t=x["entry_t"], exit_t=x["exit_t"], side=x["side"], entry=round(x["entry"]), exit=round(x["exit"]),
                     why=x["why"], pts=round(x["side"] * (x["exit"] - x["entry"]))) for x in st["trades"][-12:]][::-1])
    json.dump(page, open(page_path, "w", encoding="utf-8"), ensure_ascii=False)
    print("60分＋KD模擬:", {k: v for k, v in page["simkd"]["status"].items()})


if __name__ == "__main__":
    main()
