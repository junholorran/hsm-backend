"""Known production ACKs, reconstructed from same exchange candles.
Frozen known examples, not an unseen profitability test or execution simulation.
"""
import gzip
import json
from datetime import datetime
from pathlib import Path
import pytest
import kairos_unified_flow as flow
from kairos_origin_evidence import classify_origin

def ts(d):
    return int(datetime.fromisoformat(d+"+00:00").timestamp()*1000)

BTC_ZONE=dict(tipo="FVG_bullish",state="TOCADA",ludo_fvg=True,created_ts=ts("2026-12-30T22:00"),bottom=48459.9,top=48777.8)
BNB_ZONE=dict(tipo="IFVG_bearish",state="IFVG",mother_fvg_id="known-native-mother",created_ts=ts("2026-12-31T04:00"),flip_ts=ts("2026-12-31T12:00"),bottom=465.6,top=473.99)
ETH_LEVEL=dict(tf="D1",type="PDL",level=1576.32,confirmed_ts=ts("2027-01-01T00:00"),state="ACTIVE",captured_ts=None)

@pytest.mark.parametrize("sym,tf,hm,seq,bottom,top,stop,status",[
    ("BTCUSDT","M1","21:09","bd9898d8423f0f3f",48478.3,48753.6,48847.4,"ROMPIMENTO_ANTECIPADO"),
    ("BTCUSDT","M5","21:15","bd9898d8423f0f3f",48473.8,48737.9,48957.1,"ROMPIMENTO_ANTECIPADO"),
    ("BTCUSDT","M15","21:30","bd9898d8423f0f3f",48455.6,48653.2,49148.2,"ROMPIMENTO_ANTECIPADO"),
    ("BNBUSDT","M5","21:15","d3c76beeebc38710",459.62,461.46,463.46,"REACAO_POI"),
    ("BNBUSDT","M15","21:45","d3c76beeebc38710",456.02,458.02,464.15,"REACAO_POI"),
    ("ETHUSDT","M1","22:44","4274325157c5bf40",1559.72,1567.7,1573.1,"CONTINUACAO_ACEITACAO"),
])
def test_zone_and_origin_match_live_ack(sym,tf,hm,seq,bottom,top,stop,status,monkeypatch):
    monkeypatch.delenv("KAIROS_UNIFIED_START_MS",raising=False)
    with gzip.open(Path(__file__).parent/"tests"/"fixtures"/"jan1_origin"/(sym+"_native.json.gz"),"rt") as f:
        candles=json.load(f)
    maps={"H1":{"zones":[BTC_ZONE]}} if sym=="BTCUSDT" else {"H4":{"zones":[BNB_ZONE]}} if sym=="BNBUSDT" else {}
    levels=[ETH_LEVEL] if sym=="ETHUSDT" else []
    cut=ts("2027-01-01T"+hm)
    events=flow.build_events(maps,candles,cut,levels)
    e=next(e for e in events if e["sequence_id"]==seq and e["tf"]==tf and e["tipo"]=="UNIFIED_ZONE")
    assert (e["fvg_bottom"],e["fvg_top"],e["protection"],e["confirmation_close_ts"])==(bottom,top,stop,cut)
    evidence=classify_origin(e["origin"],e["direction"],cut,candles.get(e["origin"]["tf"],()),candles["M1"])
    assert evidence["status"]==status
    assert evidence["entry_authorized"] is e["entry_authorized"] is False
