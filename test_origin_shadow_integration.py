import copy
import json
from pathlib import Path
from datetime import datetime
import kairos_unified_flow as flow

def ts(d):
    return int(datetime.fromisoformat(d+"+00:00").timestamp()*1000)

def test_origin_shadow_uses_event_time_and_preserves_signal(capsys, monkeypatch):
    fixture=Path(__file__).parent/"tests"/"fixtures"/"jan1_origin"/"BTCUSDT_60.json"
    native=sorted([dict(t=int(x[0]),o=float(x[1]),h=float(x[2]),l=float(x[3]),c=float(x[4])) for x in json.loads(fixture.read_text())["result"]["list"]],key=lambda r:r["t"])
    origin=dict(id="btc-h1",tf="H1",kind="FVG_bullish",side="UP",bottom=48459.9,top=48777.8,ts=ts("2027-01-01T21:02"))
    ready=ts("2027-01-01T21:09")
    event=dict(key="UNIFIED|BTC_TEST|M1|ZONE",sequence_id="BTC_TEST",tf="M1",direction="DOWN",tipo="UNIFIED_ZONE",origin=origin,break_ts=ts("2027-01-01T21:08"),confirmation_close_ts=ready,break_level=48569.0,fvg_displacement=True,fvg_bottom=48478.3,fvg_top=48753.6,entry_authorized=False)
    initial=copy.deepcopy(event)
    monkeypatch.setattr(flow,"_shadow_events",{})
    # Deliberately pass later H1 candles and a later scanner cutoff. The explanation must be as-of original alert.
    flow.observe("BTCUSD",[event],ts("2027-01-01T22:00"),candles={"H1":native})
    lines=capsys.readouterr().out.splitlines()
    evidence=json.loads(next(l.split(" ",1)[1] for l in lines if l.startswith("[KAIROS_SETUP_EVIDENCE_SHADOW]")))
    assert evidence["origin_evidence"]["status"]=="ROMPIMENTO_ANTECIPADO"
    assert evidence["origin_evidence"]["entry_authorized"] is False
    assert event==initial
    assert len(lines)==2

def test_observe_backward_compatible_without_candles(capsys, monkeypatch):
    monkeypatch.setattr(flow,"_shadow_events",{})
    ready=ts("2027-01-01T21:09")
    event=dict(key="a",sequence_id="a",tf="M1",direction="DOWN",tipo="UNIFIED_SHIFT",origin=dict(tf="H1",kind="FVG_bullish"),break_ts=ready,confirmation_close_ts=ready,break_level=1)
    flow.observe("BTCUSD",[event],ready)
    evidence=json.loads(capsys.readouterr().out.splitlines()[0].split(" ",1)[1])
    assert "origin_evidence" not in evidence
