from __future__ import annotations

import bisect
import json
import math
import os
import statistics
import threading
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from backtest_service import (
    PAIRS, START, TARGET_END, download_symbol, build_store, between_rows,
    last_funding, strategy_return
)

RESULT: dict[str, Any] = {"status":"initializing","progress":"Preparando investigación independiente"}
LOCK = threading.Lock()

TRAIN_END = datetime(2024,12,30,tzinfo=timezone.utc)
INITIAL = 100.0
WEEK = timedelta(days=7)

# Eventos negativos confirmados, usados solo como overlay de riesgo a partir de la fecha pública.
# No se usan noticias futuras para decisiones previas.
EVENTS = [
    (datetime(2022,5,9,tzinfo=timezone.utc), datetime(2022,5,23,tzinfo=timezone.utc), 1.0, "Terra/Luna contagio"),
    (datetime(2022,6,13,tzinfo=timezone.utc), datetime(2022,6,27,tzinfo=timezone.utc), 0.8, "Celsius/liquidity stress"),
    (datetime(2022,11,7,tzinfo=timezone.utc), datetime(2022,11,28,tzinfo=timezone.utc), 1.0, "FTX collapse"),
    (datetime(2025,2,21,tzinfo=timezone.utc), datetime(2025,3,3,tzinfo=timezone.utc), 0.7, "Bybit hack / broad selloff"),
]

def log(msg:str)->None:
    print("[RESEARCH] "+msg, flush=True)
    with LOCK:
        RESULT["progress"]=msg

def drows_before(store:dict[str,Any], t_ms:int, n:int=260):
    arr=store["1D"]; tss=store["ts1D"]
    i=bisect.bisect_left(tss,t_ms)
    return arr[max(0,i-n):i]

def fmean(xs):
    return statistics.fmean(xs) if xs else 0.0

def stdev(xs):
    return statistics.stdev(xs) if len(xs)>1 else 0.0

def ema(xs, span:int):
    if not xs: return 0.0
    a=2/(span+1); e=float(xs[0])
    for x in xs[1:]: e=a*float(x)+(1-a)*e
    return e

def feature(store:dict[str,Any], t_ms:int)->dict[str,float]|None:
    rows=drows_before(store,t_ms,260)
    if len(rows)<205: return None
    c=[float(r[4]) for r in rows]
    h=[float(r[2]) for r in rows]
    l=[float(r[3]) for r in rows]
    rets=[c[i]/c[i-1]-1 for i in range(1,len(c)) if c[i-1]>0]
    px=c[-1]
    e50=ema(c[-120:],50); e200=ema(c,200)
    mom28=px/c[-29]-1 if len(c)>=29 else 0
    mom90=px/c[-91]-1 if len(c)>=91 else 0
    vol28=stdev(rets[-28:])*math.sqrt(365)
    peak90=max(c[-90:]); dd90=px/peak90-1 if peak90 else 0
    lo90=min(l[-90:]); hi90=max(h[-90:])
    rpos=(px-lo90)/(hi90-lo90) if hi90>lo90 else .5
    # ATR proxy for weekly grid width.
    tr=[]
    for i in range(max(1,len(c)-20),len(c)):
        prev=c[i-1]
        tr.append(max(h[i]-l[i],abs(h[i]-prev),abs(l[i]-prev))/prev if prev else 0)
    atr_pct=fmean(tr)*100
    return {
        "price":px,"ema50":e50,"ema200":e200,"mom28":mom28,"mom90":mom90,
        "vol28":vol28,"dd90":dd90,"range_pos":rpos,"atr_pct":atr_pct,
        "above50":1.0 if px>e50 else 0.0,"above200":1.0 if px>e200 else 0.0,
    }

def event_risk(dt:datetime)->tuple[float,str|None]:
    for a,b,s,name in EVENTS:
        if a<=dt<b: return s,name
    return 0.0,None

def broad_state(features:dict[str,dict[str,float]], dt:datetime, p:dict[str,Any])->dict[str,Any]:
    btc=features.get("BTC/USDT")
    if not btc: return {"regime":"cash","breadth":0.0,"event":None}
    breadth=fmean([v["above200"] for v in features.values()])
    er,en=event_risk(dt)
    if er>=p["event_cut"]:
        regime="crisis"
    elif btc["above200"] and btc["mom90"]>p["bull_mom90"] and breadth>=p["breadth_bull"]:
        regime="bull"
    elif btc["above50"] and btc["mom28"]>p["rebound_mom28"] and breadth>=p["breadth_rebound"]:
        regime="rebound"
    elif (not btc["above200"]) and btc["mom90"]<p["bear_mom90"]:
        regime="bear"
    elif abs(btc["mom28"])<p["side_mom28"]:
        regime="sideways"
    else:
        regime="transition"
    return {"regime":regime,"breadth":breadth,"event":en,"event_risk":er}

def xs_score(f:dict[str,float])->float:
    # Momentum con penalización de volatilidad y drawdown; solo información previa.
    return .58*f["mom28"]+.32*f["mom90"]-.06*f["vol28"]+.08*f["range_pos"]+.06*f["above200"]

def short_score(f:dict[str,float])->float:
    # Fuerza bajista: cuanto más negativo el momentum y más abajo del rango, mayor puntuación.
    return -.62*f["mom28"]-.28*f["mom90"]-.05*f["vol28"]+.10*(1-f["range_pos"])+.08*(1-f["above200"])

def futures_dca_short_return(store:dict[str,Any], a_ms:int, b_ms:int)->float:
    rows=between_rows(store,a_ms,b_ms)
    if len(rows)<24:return 0.0
    final=float(rows[-1][4])
    # Siete tramos aproximadamente diarios. Es un proxy 1x, sin liquidación/apalancamiento.
    step=max(1,len(rows)//7)
    entries=[float(rows[i][1]) for i in range(0,len(rows),step)][:7]
    if not entries:return 0.0
    gross=fmean([-(final/e-1) for e in entries if e>0])
    # Fees + slippage conservadores para entradas/salida.
    return gross-0.0015

def position_return(bot:str, store:dict[str,Any], state:dict[str,Any], a_ms:int, b_ms:int, newly_opened:bool)->float:
    if bot=="Futures DCA Short":
        return futures_dca_short_return(store,a_ms,b_ms)
    return strategy_return(bot,store,state,a_ms,b_ms,newly_opened)

def trend_sleeve_return(features:dict[str,dict[str,float]], stores:dict[str,Any], a_ms:int, b_ms:int)->dict[str,Any]:
    # Time-series momentum: cada activo puede estar long o short según SU propia tendencia previa.
    # No usa el retorno de la semana para decidir dirección.
    candidates=[]
    for pair,f in features.items():
        rows=between_rows(stores[pair],a_ms,b_ms)
        if len(rows)<24:
            continue
        strength=abs(.55*f["mom28"]+.35*f["mom90"])+.08*abs(f["range_pos"]-.5)
        direction=0
        if f["above50"] and f["mom28"]>0 and f["mom90"]>0:
            direction=1
        elif (not f["above50"]) and f["mom28"]<0 and f["mom90"]<0:
            direction=-1
        if direction:
            candidates.append((strength,pair,direction))
    candidates.sort(reverse=True)
    chosen=candidates[:3]
    if not chosen:
        return {"return":0.0,"legs":[]}
    leg_returns=[]
    legs=[]
    for _,pair,direction in chosen:
        rows=between_rows(stores[pair],a_ms,b_ms)
        a=float(rows[0][1]); z=float(rows[-1][4])
        raw=(z/a-1) if a>0 else 0.0
        # 1x directional futures proxy; short simply inverts underlying return.
        lr=direction*raw-0.0012
        lr=max(-.22,min(.22,lr))
        leg_returns.append(lr)
        legs.append({"pair":pair,"side":"LONG" if direction>0 else "SHORT","return_pct":lr*100})
    return {"return":fmean(leg_returns),"legs":legs}

def choose(features:dict[str,dict[str,float]], stores:dict[str,Any], dt:datetime, prev:list[dict[str,Any]], p:dict[str,Any])->dict[str,Any]:
    state=broad_state(features,dt,p)
    regime=state["regime"]
    exposure={
        "bull":p["bull_exp"],"rebound":p["rebound_exp"],"sideways":p["side_exp"],
        "transition":p["transition_exp"],"bear":p["bear_exp"],"crisis":0.0
    }[regime]
    if exposure<=0:
        return {"regime":regime,"exposure":0.0,"cash":1.0,"positions":[],"context":state}

    ranked=sorted(
        features.items(),
        key=(lambda kv: short_score(kv[1])) if regime=="bear" else (lambda kv: xs_score(kv[1])),
        reverse=True
    )
    candidates=[]
    for pair,f in ranked:
        funding=last_funding(stores[pair],int(dt.timestamp()*1000))
        if regime in {"bull","rebound"}:
            if not (f["above50"] and f["mom28"]>p["asset_mom28_min"]): continue
            bot="Spot DCA" if f["dd90"]<-.08 or f["vol28"]>p["high_vol"] else "Recurring Buy"
        elif regime=="sideways":
            if abs(f["mom28"])>p["grid_mom_abs"] or f["vol28"]>p["grid_vol_max"]: continue
            bot="Spot Grid"
        elif regime=="bear":
            if (not f["above50"]) and f["mom28"]<p["short_mom28_max"] and f["mom90"]<0:
                bot="Futures DCA Short"
            elif funding>p["fund_min"]:
                bot="Smart Arbitrage"
            else:
                continue
        elif regime=="transition":
            if funding>p["fund_min"]:
                bot="Smart Arbitrage"
            elif f["above200"] and f["mom28"]>0:
                bot="Spot DCA"
            else:
                continue
        else:
            continue
        candidates.append({"pair":pair,"bot":bot,"score":xs_score(f),"vol":max(.12,f["vol28"]),"atr_pct":f["atr_pct"]})
        if len(candidates)>=p["topn"]: break

    if not candidates:
        return {"regime":regime,"exposure":0.0,"cash":1.0,"positions":[],"context":state}

    # Continuidad: si una posición previa sigue elegible y la alternativa no mejora materialmente, conservarla.
    prevmap={(x["pair"],x["bot"]):x for x in prev}
    candkeys={(x["pair"],x["bot"]) for x in candidates}
    for old in prev:
        key=(old["pair"],old["bot"])
        if key in candkeys: continue
        f=features.get(old["pair"])
        if not f: continue
        oldscore=xs_score(f)
        weakest=min(x["score"] for x in candidates)
        if oldscore>=weakest-p["switch_margin"]:
            rep=min(candidates,key=lambda x:x["score"])
            rep.update({"pair":old["pair"],"bot":old["bot"],"score":oldscore,"vol":max(.12,f["vol28"]),"atr_pct":f["atr_pct"]})

    inv=[1/x["vol"] for x in candidates]
    s=sum(inv) or 1
    raw=[exposure*v/s for v in inv]
    cap=p["max_asset"]
    # simple cap redistribution
    w=[min(cap,x) for x in raw]
    rem=exposure-sum(w)
    for _ in range(10):
        free=[i for i,x in enumerate(w) if x<cap-1e-9]
        if rem<=1e-9 or not free: break
        add=rem/len(free)
        for i in free:
            d=min(add,cap-w[i]); w[i]+=d; rem-=d
    positions=[]
    for x,ww in zip(candidates,w):
        if ww>0.005: positions.append({**x,"weight":ww})
    used=sum(x["weight"] for x in positions)
    return {"regime":regime,"exposure":used,"cash":max(0.0,1-used),"positions":positions,"context":state}

def max_drawdown(curve:list[dict[str,Any]])->float:
    peak=0.0; worst=0.0
    for x in curve:
        e=float(x["equity"]); peak=max(peak,e)
        if peak>0: worst=min(worst,e/peak-1)
    return worst

def log_r2(curve:list[dict[str,Any]])->float:
    ys=[math.log(max(1e-9,float(x["equity"]))) for x in curve]
    n=len(ys)
    if n<3:return 0.0
    xs=list(range(n)); mx=fmean(xs); my=fmean(ys)
    ssx=sum((x-mx)**2 for x in xs); ssy=sum((y-my)**2 for y in ys)
    if ssx<=0 or ssy<=0:return 0.0
    cov=sum((x-mx)*(y-my) for x,y in zip(xs,ys))
    return max(0.0,min(1.0,(cov*cov)/(ssx*ssy)))

def rolling_positive(weeks:list[dict[str,Any]], n:int=26)->float:
    if len(weeks)<n:return 0.0
    vals=[]
    for i in range(n,len(weeks)+1):
        r=math.prod(1+float(w["return"]) for w in weeks[i-n:i])-1
        vals.append(r>0)
    return sum(vals)/len(vals) if vals else 0.0

def longest_below_prior_high(curve:list[dict[str,Any]])->int:
    peak=-1.0
    run=0
    worst=0
    for x in curve:
        e=float(x["equity"])
        if e>peak+1e-12:
            peak=e
            run=0
        else:
            run+=1
            worst=max(worst,run)
    return worst

def longest_flat_or_down(curve:list[dict[str,Any]], tolerance:float=.002)->int:
    if len(curve)<2:return 0
    worst=0
    run=0
    anchor=float(curve[0]["equity"])
    for x in curve[1:]:
        e=float(x["equity"])
        if e <= anchor*(1+tolerance):
            run+=1
            worst=max(worst,run)
        else:
            anchor=e
            run=0
    return worst

def stats(weeks:list[dict[str,Any]], curve:list[dict[str,Any]], initial:float)->dict[str,Any]:
    final=float(curve[-1]["equity"]); years=max((len(weeks)*7)/365.25,1/365.25)
    cagr=(final/initial)**(1/years)-1 if final>0 else -1
    rs=[float(w["return"]) for w in weeks]
    sd=stdev(rs)
    neg=[r for r in rs if r<0]; downside=math.sqrt(fmean([r*r for r in neg])) if neg else 0
    mdd=max_drawdown(curve)
    return {
        "final":final,"return":final/initial-1,"cagr":cagr,"mdd":mdd,
        "vol":sd*math.sqrt(52),"sharpe":(fmean(rs)/sd*math.sqrt(52) if sd else 0),
        "sortino":(fmean(rs)/downside*math.sqrt(52) if downside else 0),
        "positive_weeks":sum(r>0 for r in rs)/len(rs) if rs else 0,
        "r2":log_r2(curve),
        "rolling_8w_positive":rolling_positive(weeks,8),
        "rolling_13w_positive":rolling_positive(weeks,13),
        "rolling_26w_positive":rolling_positive(weeks,26),
        "longest_below_high_weeks":longest_below_prior_high(curve),
        "longest_flat_or_down_weeks":longest_flat_or_down(curve),
    }

def run_policy(stores:dict[str,Any], params:dict[str,Any], start:datetime, end:datetime, initial:float=INITIAL)->dict[str,Any]:
    eq=initial; dt=start; prev=[]; weeks=[]; curve=[{"date":dt.date().isoformat(),"equity":eq}]
    switches=0; regimes=Counter(); bots=Counter(); pairs=Counter()
    while dt+WEEK<=end:
        t_ms=int(dt.timestamp()*1000); b_ms=int((dt+WEEK).timestamp()*1000)
        feats={}
        for pair,st in stores.items():
            f=feature(st,t_ms)
            if f and between_rows(st,t_ms,b_ms): feats[pair]=f
        if not feats:
            dt+=WEEK; continue
        dec=choose(feats,stores,dt,prev,params)
        wr=0.0; now=[]
        trend=trend_sleeve_return(feats,stores,t_ms,b_ms)
        trend_weight=params["trend_weight"]
        wr += trend_weight*trend["return"]
        for pos in dec["positions"]:
            state={"metrics":{"atr_pct":pos["atr_pct"]}}
            key=(pos["pair"],pos["bot"])
            oldkeys={(x["pair"],x["bot"]) for x in prev}
            r=position_return(pos["bot"],stores[pos["pair"]],state,t_ms,b_ms,key not in oldkeys)
            r=max(-.35,min(.35,r))
            wr+=pos["weight"]*r
            now.append(pos)
            bots[pos["bot"]]+=1; pairs[pos["pair"]]+=1
        old={(x["pair"],x["bot"]) for x in prev}; new={(x["pair"],x["bot"]) for x in now}
        switches+=len(old.symmetric_difference(new))
        e0=eq; eq=max(.01,eq*(1+wr))
        weeks.append({"date":dt.date().isoformat(),"return":wr,"return_pct":wr*100,"equity_start":e0,"equity_end":eq,
                      "regime":dec["regime"],"cash_pct":max(0.0,dec["cash"]-trend_weight)*100,
                      "positions":[{"pair":x["pair"],"bot":x["bot"],"weight_pct":x["weight"]*100} for x in now],
                      "trend_sleeve":{"weight_pct":trend_weight*100,"return_pct":trend["return"]*100,"legs":trend["legs"]},
                      "event":dec["context"].get("event")})
        curve.append({"date":(dt+WEEK).date().isoformat(),"equity":eq})
        regimes[dec["regime"]]+=1; prev=now; dt+=WEEK
    st=stats(weeks,curve,initial)
    return {"stats":st,"weeks":weeks,"curve":curve,"switches":switches,
            "regimes":dict(regimes),"bots":dict(bots),"pairs":dict(pairs)}

def objective(s:dict[str,Any])->float:
    # V3: el objetivo principal es continuidad del crecimiento.
    dd_pen=max(0.0,abs(s["mdd"])-.12)
    vol_pen=max(0.0,s["vol"]-.20)
    p8=max(0.0,.80-s["rolling_8w_positive"])
    p13=max(0.0,.75-s["rolling_13w_positive"])
    p26=max(0.0,.70-s["rolling_26w_positive"])
    stale=max(0.0,(s["longest_flat_or_down_weeks"]-18)/52)
    recovery=max(0.0,(s["longest_below_high_weeks"]-26)/52)
    return (
        0.42*s["cagr"] + 0.38*s["r2"]
        + 0.42*s["rolling_8w_positive"]
        + 0.48*s["rolling_13w_positive"]
        + 0.55*s["rolling_26w_positive"]
        - 3.00*dd_pen - .55*vol_pen
        - .85*p8 - .95*p13 - 1.05*p26
        - .80*stale - .65*recovery
    )

def parameter_grid():
    out=[]
    # V6: V4 + sleeve de time-series momentum long/short.
    for bull_exp in (.42,.50,.58):
      for side_exp in (.06,.10):
       for transition_exp in (.06,.10):
        for bear_exp in (.12,.18):
         for trend_weight in (.14,.20,.26):
          out.append({
           "bull_exp":bull_exp,
           "rebound_exp":min(.50,bull_exp-.02),
           "side_exp":side_exp,
           "transition_exp":transition_exp,
           "bear_exp":bear_exp,
           "bull_mom90":.07,
           "breadth_bull":.45,
           "breadth_rebound":.35,
           "rebound_mom28":.025,
           "bear_mom90":-.07,
           "side_mom28":.07,
           "event_cut":.65,
           "asset_mom28_min":-.005,
           "high_vol":.82,
           "grid_mom_abs":.075,
           "grid_vol_max":.82,
           "fund_min":0.00002,
           "short_mom28_max":-.025,
           "topn":2,
           "switch_margin":.085,
           "max_asset":.34,
           "trend_weight":trend_weight
          })
    return out

def run():
    global RESULT
    try:
        log("Descargando histórico 1H + funding para los 10 pares")
        raw={}
        with ThreadPoolExecutor(max_workers=3) as pool:
            futs={pool.submit(download_symbol,p):p for p in PAIRS}
            for fut in as_completed(futs):
                p=futs[fut]; r=fut.result(); raw[p]=r
                log(f"{p}: {len(r['hourly']):,} velas; funding {len(r['funding']):,}")
        stores={p:build_store(r) for p,r in raw.items() if r["hourly"]}
        if "BTC/USDT" not in stores: raise RuntimeError("Sin BTC histórico")
        latest=min(TARGET_END, datetime.fromtimestamp(stores["BTC/USDT"]["ts1H"][-1]/1000,tz=timezone.utc)-WEEK)
        train_end=min(TRAIN_END,latest-WEEK)
        log(f"Train {START.date()} → {train_end.date()} | validación {train_end.date()} → {latest.date()}")

        trials=[]
        for i,p in enumerate(parameter_grid(),1):
            r=run_policy(stores,p,START,train_end,INITIAL)
            sc=objective(r["stats"])
            trials.append((sc,p,r["stats"]))
            if i%6==0: log(f"Probadas {i} configuraciones")
        trials.sort(key=lambda x:x[0],reverse=True)
        best_score,best_params,best_train_stats=trials[0]
        train=run_policy(stores,best_params,START,train_end,INITIAL)
        valid=run_policy(stores,best_params,train_end,latest,INITIAL)
        full=run_policy(stores,best_params,START,latest,INITIAL)

        # BTC benchmark for same full window.
        btc=stores["BTC/USDT"]; rr=between_rows(btc,int(START.timestamp()*1000),int(latest.timestamp()*1000))
        btc_final=INITIAL*(rr[-1][4]/rr[0][4]) if len(rr)>=2 else None

        RESULT={
          "status":"complete",
          "research_type":"Independent weekly regime/bot research V6; continuity-first with regime bots plus 1x long/short time-series momentum sleeve.",
          "period":{"start":START.date().isoformat(),"train_end":train_end.date().isoformat(),"end":latest.date().isoformat(),"weeks":len(full["weeks"])},
          "best_params":best_params,"train":train["stats"],"validation":valid["stats"],"full":full["stats"],
          "btc_buy_hold_final":btc_final,
          "switches":full["switches"],"regimes":full["regimes"],"bot_counts":full["bots"],"pair_counts":full["pairs"],
          "equity_curve":full["curve"],"weeks_detail":full["weeks"],
          "top_train_trials":[{"score":s,"params":p,"stats":st} for s,p,st in trials[:5]],
          "methodology":{
             "decision_frequency":"Weekly Monday 00:00 UTC.",
             "data":"Binance Vision 1H spot + USD-M funding; daily candles aggregated point-in-time.",
             "bots":"Spot Grid, Spot DCA, Recurring Buy, Smart Arbitrage, 1x Futures DCA Short in confirmed bear regimes, plus a diversified 1x Signal Bot trend sleeve that can be long or short per asset. Cash/USDT remains valid.",
             "selection":"Independent regime rules using only prior price/volatility/momentum/breadth and known event-risk windows.",
             "validation":"Parameters selected only on training period; 2025+ kept out-of-sample.",
             "objective":"Continuity-first: minimize long stagnation and slow recovery, maximize positive 8/13/26-week windows and trend smoothness, then reward CAGR. V6 adds diversified long/short time-series momentum to seek returns in both rising and falling trends.",
             "news_overlay":"Only a small set of dated systemic negative events, applied from their public date forward; no future headlines used.",
             "limitations":"Execution is a reproducible proxy, not exact historical private OKX fills. Futures components are modeled at 1x with conservative weekly costs and no leverage/liquidation. Trend direction uses only prior 28/90-day momentum and EMA state. No claim of future profitability."
          }
        }
        log(f"COMPLETE full={full['stats']['final']:.2f} CAGR={full['stats']['cagr']*100:.2f}% MDD={full['stats']['mdd']*100:.2f}% valid={valid['stats']['return']*100:.2f}%")
        print("RESEARCH_RESULT="+json.dumps({k:v for k,v in RESULT.items() if k not in {"equity_curve","weeks_detail"}},ensure_ascii=False),flush=True)
        print("EQUITY_CURVE="+json.dumps(RESULT["equity_curve"],ensure_ascii=False,separators=(",",":")),flush=True)
    except Exception as exc:
        import traceback; traceback.print_exc()
        RESULT={"status":"error","error":f"{type(exc).__name__}: {exc}"}

app=FastAPI(title="OKX Independent Healthy Equity Research")

@app.on_event("startup")
def startup():
    threading.Thread(target=run,daemon=True).start()

@app.get("/")
def root():
    with LOCK:
        return JSONResponse({k:v for k,v in RESULT.items() if k not in {"equity_curve","weeks_detail"}})

@app.get("/result")
def result():
    with LOCK: return JSONResponse(RESULT)

if __name__=="__main__":
    import uvicorn
    uvicorn.run(app,host="0.0.0.0",port=int(os.environ.get("PORT","10000")))
