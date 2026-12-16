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
