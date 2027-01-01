"""Experimental, read-only origin evidence for Kairos unified-flow events.

Consumes the existing origin + side and candles known at the supplied cutoff.
Never authorizes entry. Not an ICT universal rule or an order engine.
"""
from datetime import datetime, timezone

PERIOD = {"M1":60000,"M5":300000,"M15":900000,"H1":3600000,
          "H4":14400000,"D1":86400000,"W1":604800000}

def _end(t,tf):
    if tf=="MN":
        d=datetime.fromtimestamp(t/1000,timezone.utc)
        y,m=(d.year+1,1) if d.month==12 else (d.year,d.month+1)
        return int(datetime(y,m,1,tzinfo=timezone.utc).timestamp()*1000)
    return t+PERIOD[tf]

def _result(status, confirmed_ts=None):
    return {"status":status,"confirmed_ts":confirmed_ts,"entry_authorized":False}

def _covered(rows,tf,start,cutoff):
    closed=sorted((r for r in rows if _end(r["t"],tf)<=cutoff),key=lambda r:r["t"])
    if not closed:return None
    # Retain the closed candle at or immediately before start to check continuity.
    prev=[i for i,r in enumerate(closed) if r["t"]<=start]
    if not prev:return None
    selected=closed[prev[-1]:]
    if _end(selected[-1]["t"],tf)<=cutoff and _end(_end(selected[-1]["t"],tf),tf)<=cutoff:
        return None
    if any(_end(a["t"],tf)!=b["t"] for a,b in zip(selected,selected[1:])):
        return None
    return selected

def classify_origin(origin,side,cutoff,native_rows=(),minute_rows=()):
    """Classify origin as-of cutoff, independently of trade eligibility."""
    start=origin.get("ts"); origin_side=origin.get("side")
    if side not in ("UP","DOWN") or origin_side not in ("UP","DOWN") or start is None or start>cutoff:
        return _result("EVIDENCIA_INSUFICIENTE")
    expiry=origin.get("expires_ts")
    if expiry is not None and expiry<=cutoff:return _result("INVALIDADO",expiry)
    up=side=="UP"
    if origin.get("sweep") is not None:
        if origin_side!=side:return _result("INVALIDADO")
        cross=origin["sweep"].get("sweep_ts")
        level=origin.get("price")
        if cross is None or level is None or cross>start:return _result("EVIDENCIA_INSUFICIENTE")
        rows=_covered(minute_rows,"M1",cross-60000,cutoff)
        if rows is None:return _result("EVIDENCIA_INSUFICIENTE")
        crossing=next((r for r in rows if r["t"]+60000==cross),None)
        retest=next((r for r in rows if r["t"]+60000==start),None)
        if crossing is None or retest is None:return _result("EVIDENCIA_INSUFICIENTE")
        outside=lambda r:r["c"]>level if up else r["c"]<level
        if origin.get("accepted"):
            touched=retest["l"]<=level if up else retest["h"]>=level
            if cross>=start or not touched or not all(outside(r) for r in rows if cross<=r["t"]+60000<=start):
                return _result("EVIDENCIA_INSUFICIENTE")
            invalid=next((r for r in rows if r["t"]>=start and not outside(r)),None)
            return _result("INVALIDADO",invalid["t"]+60000) if invalid else _result("CONTINUACAO_ACEITACAO",start)
        swept=crossing["l"]<level if up else crossing["h"]>level
        if not swept or not outside(retest):return _result("EVIDENCIA_INSUFICIENTE")
        invalid=next((r for r in rows if r["t"]>=start and (r["c"]<level if up else r["c"]>level)),None)
        return _result("INVALIDADO",invalid["t"]+60000) if invalid else _result("REVERSAO_REJEICAO",start)

    tf=origin.get("tf")
    bottom,top=origin.get("bottom"),origin.get("top")
    if tf not in (*PERIOD,"MN") or bottom is None or top is None or bottom>=top:
        return _result("EVIDENCIA_INSUFICIENTE")
    # Start just before touch; no access to the open native candle's final OHLC.
    rows=_covered(native_rows,tf,start-1,cutoff)
    if rows is None:return _result("EVIDENCIA_INSUFICIENTE")
    after=[r for r in rows if _end(r["t"],tf)>=start]
    if side==origin_side:
        invalid=next((r for r in after if (r["c"]<bottom if up else r["c"]>top)),None)
        return _result("INVALIDADO",_end(invalid["t"],tf)) if invalid else _result("REACAO_POI")
    crossed=next((r for r in after if (r["c"]>top if up else r["c"]<bottom)),None)
    if crossed is None:return _result("ROMPIMENTO_ANTECIPADO")
    if any(r["t"]>crossed["t"] and (r["c"]<=top if up else r["c"]>=bottom) for r in after):
        return _result("INVALIDADO")
    return _result("ROMPIMENTO_NATIVO_CONFIRMADO",_end(crossed["t"],tf))
