import json
import unittest
from pathlib import Path
from datetime import datetime
from kairos_origin_evidence import classify_origin

def ts(d):
    return int(datetime.fromisoformat(d+"+00:00").timestamp()*1000)
def rows(name):
    data=json.loads((Path(__file__).parent/"tests"/"fixtures"/"jan1_origin"/name).read_text())
    if isinstance(data,list):
        return data
    return sorted([dict(t=int(x[0]),o=float(x[1]),h=float(x[2]),l=float(x[3]),c=float(x[4])) for x in data["result"]["list"]],key=lambda r:r["t"])

BTC=dict(tf="H1",kind="FVG_bullish",side="UP",bottom=48459.9,top=48777.8,ts=ts("2027-01-01T21:02"))
BNB=dict(tf="H4",kind="IFVG_bearish",side="DOWN",bottom=465.60,top=473.99,ts=ts("2027-01-01T20:00"))
ETH=dict(tf="D1",kind="PDL",side="DOWN",price=1576.32,ts=ts("2027-01-01T22:25"),accepted=True,sweep={"sweep_ts":ts("2027-01-01T22:24")})

class OriginTest(unittest.TestCase):
    def test_btc_before_native_close_is_anticipated(self):
        result=classify_origin(BTC,"DOWN",ts("2027-01-01T21:09"),rows("BTCUSDT_60.json"))
        self.assertEqual(result["status"],"ROMPIMENTO_ANTECIPADO")
        self.assertFalse(result["entry_authorized"])
    def test_btc_after_native_close_is_confirmed_cross_not_entry(self):
        result=classify_origin(BTC,"DOWN",ts("2027-01-01T22:00"),rows("BTCUSDT_60.json"))
        self.assertEqual(result["status"],"ROMPIMENTO_NATIVO_CONFIRMADO")
        self.assertEqual(result["confirmed_ts"],ts("2027-01-01T22:00"))
        self.assertFalse(result["entry_authorized"])
    def test_bnb_direction_matches_zone(self):
        result=classify_origin(BNB,"DOWN",ts("2027-01-01T21:15"),rows("BNBUSDT_240.json"))
        self.assertEqual(result["status"],"REACAO_POI")
        self.assertFalse(result["entry_authorized"])
    def test_eth_acceptance_uses_exact_closed_retest(self):
        result=classify_origin(ETH,"DOWN",ts("2027-01-01T22:44"),minute_rows=rows("eth_1.json"))
        self.assertEqual(result["status"],"CONTINUACAO_ACEITACAO")
        self.assertFalse(result["entry_authorized"])
    def test_expired_origin_never_reused(self):
        expired=dict(ETH,expires_ts=ts("2027-01-01T22:30"))
        self.assertEqual(classify_origin(expired,"DOWN",ts("2027-01-01T22:44"))["status"],"INVALIDADO")
    def test_missing_native_is_not_anticipated_or_confirmed(self):
        self.assertEqual(classify_origin(BTC,"DOWN",ts("2027-01-01T21:09"))["status"],"EVIDENCIA_INSUFICIENTE")
    def test_missing_accepted_retest_is_not_confirmed(self):
        self.assertEqual(classify_origin(ETH,"DOWN",ts("2027-01-01T22:44"))["status"],"EVIDENCIA_INSUFICIENTE")
    def test_wrong_side_of_accepted_liquidity_is_invalid(self):
        self.assertEqual(classify_origin(ETH,"UP",ts("2027-01-01T22:44"),minute_rows=rows("eth_1.json"))["status"],"INVALIDADO")
    def test_old_sweep_loses_reclaim_on_later_close(self):
        base=ts("2027-01-01T10:00")
        origin=dict(tf="H1",kind="SWING_HIGH",side="DOWN",price=100,ts=base+120000,sweep={"sweep_ts":base+60000})
        minute=[dict(t=base,o=99,h=102,l=98,c=101),dict(t=base+60000,o=101,h=102,l=98,c=99),dict(t=base+120000,o=99,h=103,l=99,c=102)]
        self.assertEqual(classify_origin(origin,"DOWN",base+120000,minute_rows=minute)["status"],"REVERSAO_REJEICAO")
        self.assertEqual(classify_origin(origin,"DOWN",base+180000,minute_rows=minute)["status"],"INVALIDADO")
if __name__=="__main__": unittest.main()
