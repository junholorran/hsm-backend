from io import BytesIO

from PIL import Image

from kairos_trade_card import caption, render


def test_card_uses_existing_levels_and_excludes_future_candles():
    event = {
        "direction": "DOWN",
        "tf": "M1",
        "confirmation_close_ts": 180_000,
        "fvg_break_ts": 120_000,
        "fvg_break_kind": "CHoCH",
        "fvg_break_level": 55.68,
        "fvg_bottom": 55.67,
        "fvg_top": 55.74,
        "protection": 55.80,
    }
    bars = [
        {"t": 0, "o": 55.77, "h": 55.79, "l": 55.74, "c": 55.76},
        {"t": 60_000, "o": 55.76, "h": 55.77, "l": 55.67, "c": 55.67},
        {"t": 120_000, "o": 55.67, "h": 55.67, "l": 55.61, "c": 55.63},
    ]
    future = {"t": 180_000, "o": 55.63, "h": 56.0, "l": 54.0, "c": 54.0}

    assert render("SOLUSD", event, bars[:-1]) is None
    png = render("SOLUSD", event, bars)
    assert png == render("SOLUSD", event, bars + [future])
    Image.open(BytesIO(png)).verify()
    text = caption("SOLUSD", event)
    assert "Entrada 55,67  |  Stop 55,8  |  Alvo 1R 55,54" in text
    assert "DEMO / MANUAL" not in text


def test_m15_delivery_frozen_through_retry_without_calculating_stop_or_target(tmp_path, monkeypatch):
    import json
    from contextlib import closing
    from unittest.mock import Mock

    import kairos_capture_chains as chains
    from test_compact_entry_notice import proof

    monkeypatch.setattr(chains, "enabled", lambda: True)
    monkeypatch.setattr(chains.primary, "enabled", lambda: True)
    event = proof(stage="M15_ARMADO")
    event["observed_ts"] = event["break_ts"] + 300_000
    monkeypatch.setattr(chains.time, "time", lambda: event["observed_ts"] / 1000)
    bar = dict(t=event["break_ts"]-900_000, o=721.5, h=733, l=721, c=732.5)
    path = str(tmp_path / "out.db")
    with closing(chains._db(path)) as db, db:
        db.execute("INSERT INTO chain_outbox (key,pair,payload) VALUES (?,?,?)",
                   (event["key"], event["pair"], json.dumps(event)))
        db.execute("INSERT INTO chain_notice_context VALUES (?,?)",
                   (event["pair"], json.dumps({"m15_chart": [bar]})))

    text = Mock(return_value=True)
    photo = Mock(side_effect=[False, True])
    assert not chains.deliver(event["pair"], text, path, photo_sender=photo)
    with closing(chains._db(path)) as db, db:
        db.execute("DELETE FROM chain_notice_context")
    assert chains.deliver(event["pair"], text, path, photo_sender=photo)
    assert chains.deliver(event["pair"], text, path, photo_sender=photo)
    assert photo.call_count == 2 and photo.call_args_list[0] == photo.call_args_list[1]
    caption_text, png = photo.call_args.args
    assert "COMPRA M15" in caption_text and "Proteção de referência 717,23" in caption_text
    assert "Alvo" not in caption_text and "Stop" not in caption_text
    Image.open(BytesIO(png)).verify()
    text.assert_not_called()


def test_first_break_label_waits_for_confirmed_gap_and_relevant_sweep():
    from kairos_fast_flow_watch import confirmed_first_break_setup

    event = dict(tf="M1", direction="DOWN", stage="SHIFT", break_ts=180_000,
                 fvg_break_ts=180_000, fvg_break_kind="CHoCH", fvg_break_level=55.68,
                 fvg_displacement=True, fvg_bottom=55.67, fvg_top=55.74, protection=55.80,
                 confirmation_close_ts=240_000,
                 origin=dict(tf="H1", tipo="FVG_bearish", bottom=55.77, top=55.80, touch_close_ts=60_000),
                 liquidity=dict(tf="H1", tipo="H1_HIGH", level=55.76, sweep_ts=60_000, reclaim_ts=60_000))
    assert confirmed_first_break_setup(event)
    assert "PRIMEIRA QUEBRA M1" in caption("SOLUSD", event)

    for change in (dict(origin=None), dict(liquidity=None), dict(fvg_displacement=False),
                   dict(confirmation_close_ts=180_000),
                   dict(liquidity=dict(event["liquidity"], tf="M15")),
                   dict(liquidity=dict(event["liquidity"], sweep_ts=0)),
                   dict(liquidity=dict(event["liquidity"], reclaim_ts=180_000))):
        assert not confirmed_first_break_setup(dict(event, **change))
