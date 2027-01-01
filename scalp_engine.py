# KAIROS compatibility/telemetry patch — applied on top of the validated scalp_engine.py

def _kairos_normalize_instrument(pair: str) -> str:
    p = str(pair).strip().upper().replace("PERP", "")
    if p.endswith("USDT"):
        p = p[:-4]
    elif p.endswith("USD"):
        p = p[:-3]
    return f"{p}USDT"


def _kairos_w1_bounds_utc(ts_ms: int):
    import datetime
    dt = datetime.datetime.fromtimestamp(ts_ms / 1000, tz=datetime.timezone.utc)
    start = dt - datetime.timedelta(days=dt.weekday())
    start = start.replace(hour=0, minute=0, second=0, microsecond=0)
    end = start + datetime.timedelta(days=7)
    return int(start.timestamp() * 1000), int(end.timestamp() * 1000)


WHY_CODES = [
    "OK_ARMED",
    "MISSING_M15_COVERAGE",
    "REACTION_UNRESOLVED_GAP",
    "ALREADY_CONSUMED_HISTORICAL",
    "MISSING_RETEST_98_M5",
    "M15_INTERNAL_INVERTS_MAJOR",
    "LEVEL_NOT_CONFIRMED",
]

# scalp_engine.py — KAIROS Paper V2.2 causal engine
from kairos_structural_math import current_lux_dealing_range, capture_is_fresh_for_m15

import sqlite3
import hashlib
import time
import os
import requests
import json
from flask import Blueprint, jsonify, current_app, request
from datetime import datetime, timezone, timedelta

STOP_BUFFER_PCT = 0.001
ATR_BUFFER_MULT = 0.25

explicacao_bp = Blueprint('kairos_v2', __name__)
INTERVALO_MS_POR_LABEL = {'M': 2592000000, 'W': 604800000, 'D': 86400000, '240': 14400000, '60': 3600000, '30': 1800000, '15': 900000, '5': 300000, '1': 60000}


def _extrair_swings_lux_algo(candles, swing_size=50):
    n = len(candles)
    if n < swing_size + 1:
        return []

    legs = [0] * n
    current_leg = 0
    for i in range(swing_size, n):
        window = candles[i - swing_size + 1:i + 1]
        highest = max(c['h'] for c in window)
        lowest = min(c['l'] for c in window)
        high_back = candles[i - swing_size]['h']
        low_back = candles[i - swing_size]['l']
        if high_back > highest:
            current_leg = 0
        elif low_back < lowest:
            current_leg = 1
        legs[i] = current_leg

    swings = []
    for i in range(swing_size, n):
        if legs[i] == legs[i - 1]:
            continue
        idx_pivot = i - swing_size
        if idx_pivot < 0:
            continue
        if legs[i] == 1:
            swings.append({'valor': candles[idx_pivot]['l'], 'tipo': 'low', 't': candles[idx_pivot]['t']})
        else:
            swings.append({'valor': candles[idx_pivot]['h'], 'tipo': 'high', 't': candles[idx_pivot]['t']})
    return swings


def compute_lux_structure_events(candles, swing_size=50):
    """
    Núcleo compartilhado da estrutura LuxAlgo (leg/pivot + BOS/CHoCH).
    Mesma matemática que já existia em compute_lux_structure_bias — só
    passou a retornar a lista de EVENTOS (não só o bias final), pra
    poder distinguir BOS de CHoCH e saber o timestamp de cada quebra.
    Retorna lista de dicts: {'tipo': 'BOS'|'CHoCH', 'direcao': 'alta'|'baixa',
    'nivel': float, 't': timestamp, 'index': int}
    """
    n = len(candles)
    if n < swing_size + 1:
        return []

    legs = [0] * n
    current_leg = 0
    for i in range(swing_size, n):
        window = candles[i - swing_size + 1:i + 1]
        highest = max(c['h'] for c in window)
        lowest = min(c['l'] for c in window)
        high_back = candles[i - swing_size]['h']
        low_back = candles[i - swing_size]['l']
        if high_back > highest:
            current_leg = 0
        elif low_back < lowest:
            current_leg = 1
        legs[i] = current_leg

    swing_high_level = None
    swing_low_level = None
    swing_high_origin_ts = None
    swing_low_origin_ts = None
    swing_high_crossed = False
    swing_low_crossed = False
    bias = 'neutro'
    eventos = []

    # O estado de break e o estado do SL têm papéis diferentes:
    # - swing_*_level = nível estrutural ainda elegível para BOS/CHoCH;
    # - latest_* = último pivot Lux confirmado, mesmo que esse pivot já tenha
    #   sido quebrado antes. É este segundo estado que a execução precisa para
    #   saber qual era o swing oposto mais recente NO INSTANTE da quebra.
    latest_high_level = None
    latest_low_level = None
    latest_high_origin_ts = None
    latest_low_origin_ts = None

    for i in range(swing_size, n):
        if legs[i] != legs[i - 1]:
            idx_pivot = i - swing_size
            if idx_pivot < 0:
                continue
            if legs[i] == 1:
                swing_low_level = candles[idx_pivot]['l']
                swing_low_origin_ts = candles[idx_pivot]['t']
                swing_low_crossed = False
                latest_low_level = swing_low_level
                latest_low_origin_ts = swing_low_origin_ts
            else:
                swing_high_level = candles[idx_pivot]['h']
                swing_high_origin_ts = candles[idx_pivot]['t']
                swing_high_crossed = False
                latest_high_level = swing_high_level
                latest_high_origin_ts = swing_high_origin_ts

        c = candles[i]
        if swing_high_level is not None and not swing_high_crossed and c['c'] > swing_high_level:
            tipo = 'CHoCH' if bias == 'baixa' else 'BOS'
            eventos.append({
                'tipo': tipo, 'direcao': 'alta', 'nivel': swing_high_level,
                'broken_swing_origin_ts': swing_high_origin_ts,
                'protected_swing_type': 'LOW',
                'protected_swing_level': latest_low_level,
                'protected_swing_origin_ts': latest_low_origin_ts,
                'leg_start_ts': latest_low_origin_ts,
                'leg_end_ts': c['t'],
                't': c['t'], 'index': i
            })
            bias = 'alta'
            swing_high_crossed = True
        if swing_low_level is not None and not swing_low_crossed and c['c'] < swing_low_level:
            tipo = 'CHoCH' if bias == 'alta' else 'BOS'
            eventos.append({
                'tipo': tipo, 'direcao': 'baixa', 'nivel': swing_low_level,
                'broken_swing_origin_ts': swing_low_origin_ts,
                'protected_swing_type': 'HIGH',
                'protected_swing_level': latest_high_level,
                'protected_swing_origin_ts': latest_high_origin_ts,
                'leg_start_ts': latest_high_origin_ts,
                'leg_end_ts': c['t'],
                't': c['t'], 'index': i
            })
            bias = 'baixa'
            swing_low_crossed = True

    return eventos


def compute_lux_structure_bias(candles, swing_size=50):
    """Wrapper fino sobre compute_lux_structure_events — mesmo retorno
    de sempre ('alta'/'baixa'/'neutro'), preservado pra não quebrar
    nenhum chamador existente. Zero mudança de comportamento."""
    eventos = compute_lux_structure_events(candles, swing_size=swing_size)
    if not eventos:
        return 'neutro'
    return eventos[-1]['direcao']


def compute_lux_internal_structure(candles, swing_size=5):
    """LuxAlgo SMC internal: close crossover and distinct external-50 level."""
    from kairos_lux_internal import internal_structure_events
    return internal_structure_events(candles,size=swing_size,external_size=50)


def aplicar_buffer_stop(nivel, direcao, buffer_pct=STOP_BUFFER_PCT):
    if direcao == 'alta':
        return nivel * (1 - buffer_pct)
    return nivel * (1 + buffer_pct)



def aplicar_buffer_stop_atr(nivel, direcao, exec_candles, atr_mult=ATR_BUFFER_MULT, fallback_pct=STOP_BUFFER_PCT):
    try:
        atr_series = compute_atr(exec_candles, 14)
        atr_atual = next((v for v in reversed(atr_series) if v is not None), None)
    except Exception:
        atr_atual = None

    if atr_atual is None or atr_atual <= 0:
        return aplicar_buffer_stop(nivel, direcao, fallback_pct)

    folga = atr_atual * atr_mult
    if direcao == 'alta':
        return nivel - folga
    return nivel + folga


def compute_atr(candles, period=14):
    n = len(candles)
    if n < period + 1:
        return [None] * n
    tr = [None] * n
    for i in range(1, n):
        h, l, prev_c = candles[i]['h'], candles[i]['l'], candles[i - 1]['c']
        tr[i] = max(h - l, abs(h - prev_c), abs(l - prev_c))

    atr = [None] * n
    primeiros_tr = [tr[i] for i in range(1, period + 1)]
    atr[period] = sum(primeiros_tr) / period
    for i in range(period + 1, n):
        atr[i] = (atr[i - 1] * (period - 1) + tr[i]) / period
    return atr


def _db_file_explicacao():
    return current_app.config.get('DB_FILE') or current_app.config.get('DB_PATH', '/data/alerts.db')


def _remover_candle_em_formacao(candles, interval_label):
    """
    Remove o último candle se ele ainda estiver em formação — checado por
    timestamp + horário atual, não por 'a API parece já ter fechado'.
    Um candle com timestamp de abertura `t` só está fechado se
    `t + duração_do_candle <= agora`.
    """
    if not candles:
        return candles, False
    intervalo_ms = INTERVALO_MS_POR_LABEL.get(interval_label, 900000)
    agora_ms = int(time.time() * 1000)
    ultimo = candles[-1]
    if ultimo['t'] + intervalo_ms > agora_ms:
        return candles[:-1], True
    return candles, False


def _kairos_candle_close_ts(open_ts, interval_label):
    """Fecho causal do kline Bybit. Mês usa calendário UTC real, não 30 dias fixos."""
    if interval_label == 'M':
        dt=datetime.fromtimestamp(open_ts / 1000, tz=timezone.utc)
        if dt.month == 12:
            nxt=datetime(dt.year + 1, 1, 1, tzinfo=timezone.utc)
        else:
            nxt=datetime(dt.year, dt.month + 1, 1, tzinfo=timezone.utc)
        return int(nxt.timestamp() * 1000)
    dur=INTERVALO_MS_POR_LABEL.get(interval_label)
    return open_ts + dur if dur is not None else None


def _kairos_candles_fechados_ate(candles, interval_label, cutoff_ts):
    """Snapshot causal: só devolve candles cujo FECHO já era conhecido no cutoff.

    Bybit usa timestamp de ABERTURA em kline.t. Portanto c['t'] <= cutoff
    não basta: o OHLC final só pode entrar quando o candle fechou.
    """
    if not candles:
        return []
    out=[]
    for candle in candles:
        ts=candle.get('t')
        close_ts=_kairos_candle_close_ts(ts, interval_label) if ts is not None else None
        if close_ts is not None and close_ts <= cutoff_ts:
            out.append(candle)
    return out


def _deduplicar_e_ordenar_candles(candles):
    """Deduplica por timestamp (defensivo — a paginação já deveria evitar
    isso, mas não confiamos só nisso) e ordena cronologicamente."""
    vistos = {}
    for c in candles:
        vistos[c['t']] = c  # último visto vence, mas timestamps de kline não deveriam repetir com valores diferentes
    candles_unicos = list(vistos.values())
    candles_unicos.sort(key=lambda c: c['t'])
    n_duplicados_removidos = len(candles) - len(candles_unicos)
    return candles_unicos, n_duplicados_removidos


def _detectar_gaps(candles, interval_label):
    """
    Detecta buracos na série (ex: 10:00, 10:15, 11:00 — faltou o de
    10:30). NÃO inventa candle, NÃO descarta o dataset — só registra.
    """
    intervalo_esperado = INTERVALO_MS_POR_LABEL.get(interval_label, 900000)
    gaps = []
    for i in range(1, len(candles)):
        delta = candles[i]['t'] - candles[i - 1]['t']
        if delta > intervalo_esperado:
            gaps.append({
                'apos_ts': candles[i - 1]['t'], 'antes_ts': candles[i]['t'],
                'delta_minutos': round(delta / 60000, 1),
            })
    maior_gap = max((g['delta_minutos'] for g in gaps), default=0)
    return {
        'numero_de_gaps': len(gaps),
        'maior_gap_minutos': maior_gap,
        'gaps_principais': sorted(gaps, key=lambda g: g['delta_minutos'], reverse=True)[:10],
    }


def _validar_e_limpar_candles(candles_brutos, interval_label):
    """
    Pipeline completo, na ordem pedida:
    raw -> remove incompleto -> dedup -> ordena -> valida timestamps -> detecta gaps
    """
    relatorio = {'candles_brutos': len(candles_brutos)}

    candles_sem_forming, removeu_forming = _remover_candle_em_formacao(candles_brutos, interval_label)
    relatorio['candle_em_formacao_removido'] = removeu_forming

    candles_limpos, n_dup = _deduplicar_e_ordenar_candles(candles_sem_forming)
    relatorio['duplicados_removidos'] = n_dup

    timestamps_validos = all(isinstance(c.get('t'), int) and c['t'] > 0 for c in candles_limpos)
    relatorio['timestamps_validos'] = timestamps_validos

    relatorio['gaps'] = _detectar_gaps(candles_limpos, interval_label)
    relatorio['candles_finais'] = len(candles_limpos)

    return candles_limpos, relatorio



def _fetch_bybit_klines_historico(symbol, interval, dias_historico, fim_ts_ms=None, audit_metrics=None):
    """
    Busca candles históricos direto da Bybit V5, com paginação (a API
    limita a 1000 candles por request). Só usado pelo replay — nunca
    pelo pipeline de produção, que recebe candles já prontos de fora.

    fim_ts_ms — PARÂMETRO OPCIONAL, ADITIVO. Default None preserva
    100% o comportamento original (janela rolante a partir de "agora",
    idêntico a antes desta mudança — nenhum chamador existente é
    afetado). Quando fornecido, ancora o fim da janela nesse timestamp
    fixo, tornando o período reproduzível (não desloca com o tempo
    real entre execuções).
    """
    intervalo_ms = {'M': 2592000000, 'W': 604800000, 'D': 86400000, '240': 14400000, '60': 3600000, '30': 1800000, '15': 900000, '5': 300000, '1': 60000}.get(interval, 900000)
    total_candles_necessarios = int((dias_historico * 86400000) / intervalo_ms) + 20
    todos = []
    end_ts = fim_ts_ms

    while len(todos) < total_candles_necessarios:
        url = f'https://api.bybit.com/v5/market/kline?category=linear&symbol={symbol}&interval={interval}&limit=1000'
        if end_ts:
            url += f'&end={end_ts}'
        request_started_ms = int(time.time() * 1000)
        resp = None
        try:
            from kairos_bybit_data import get_kline_json
            data, http_status, transport = get_kline_json(url, requests.get, timeout=10)
            lista = data.get('result', {}).get('list', [])
            if audit_metrics is not None:
                audit_metrics.append({
                    'request_started_ms': request_started_ms,
                    'request_finished_ms': int(time.time() * 1000),
                    'latency_ms': int(time.time() * 1000) - request_started_ms,
                    'http_status': http_status,
                    'retCode': data.get('retCode') if isinstance(data, dict) else None,
                    'retMsg': data.get('retMsg') if isinstance(data, dict) else None,
                    'candles_returned': len(lista),
                    'page': len(audit_metrics) + 1,
                    'error': None,
                    'transport': transport,
                })
        except Exception as e:
            if audit_metrics is not None:
                audit_metrics.append({
                    'request_started_ms': request_started_ms,
                    'request_finished_ms': int(time.time() * 1000),
                    'latency_ms': int(time.time() * 1000) - request_started_ms,
                    'http_status': getattr(getattr(e, 'response', None), 'status_code', None),
                    'retCode': None,
                    'retMsg': None,
                    'candles_returned': 0,
                    'page': len(audit_metrics) + 1,
                    'error': f"{type(e).__name__}: {e}",
                })
            print(f"[replay] erro ao buscar candles de {symbol} ({interval}): {e}")
            break
        if not lista:
            break
        candles_pagina = [
            {'t': int(k[0]), 'o': float(k[1]), 'h': float(k[2]), 'l': float(k[3]), 'c': float(k[4]), 'v': float(k[5]) if len(k) > 5 else 0}
            for k in lista
        ]
        candles_pagina.sort(key=lambda c: c['t'])
        todos = candles_pagina + todos
        if len(candles_pagina) < 1000:
            break
        end_ts = candles_pagina[0]['t'] - 1

    todos.sort(key=lambda c: c['t'])
    return todos


HORIZONTES_CANDLES = [1, 3, 5, 10, 20]
NIVEIS_ALVO_FAVORAVEL_PCT = [0.25, 0.50, 0.75, 1.00, 1.50, 2.00]
NIVEIS_ALVO_ADVERSO_PCT = [0.25, 0.50, 0.75, 1.00]
CENARIOS_RR_FIXOS = [(0.5, 0.5), (0.75, 0.5), (1.0, 0.5), (1.5, 0.75), (2.0, 1.0)]  # (tp_pct, sl_pct)
RR_MAX_LOOKAHEAD_CANDLES = 50


def _percentil(valores_ordenados, p):
    if not valores_ordenados:
        return None
    idx = int(len(valores_ordenados) * p / 100)
    idx = min(idx, len(valores_ordenados) - 1)
    return round(valores_ordenados[idx], 4)



def _resolver_tp_sl_futuro(candles_gatilho_futuros, direcao, entry, sl, tp1, tp2, max_candles):
    """
    Cálculo causal de momentum: anda
    candle a candle nos candles FUTUROS reais (nunca usa preço do
    momento em que o replay roda), verifica qual nível é atingido
    primeiro. Sem lookahead: só olha pra frente do candle de entrada,
    nunca usa resultado futuro pra decidir se o setup existia.

    Se TP e SL forem tocados no MESMO candle, marca AMBIGUO (não
    inventa ordem intrabar). Se nada for tocado dentro de max_candles,
    marca NENHUM.
    """
    janela = candles_gatilho_futuros[:max_candles]
    if not janela:
        return {'resultado': 'NENHUM', 'candles_ate_resolucao': None, 'mfe_pct': 0.0, 'mae_pct': 0.0}

    mfe = 0.0
    mae = 0.0

    for idx, c in enumerate(janela):
        if direcao == 'alta':
            avanco = c['h'] - entry
            recuo = entry - c['l']
        else:
            avanco = entry - c['l']
            recuo = c['h'] - entry
        mfe = max(mfe, avanco)
        mae = max(mae, recuo)

        if direcao == 'alta':
            bateu_sl = c['l'] <= sl
            bateu_tp1 = tp1 is not None and c['h'] >= tp1
            bateu_tp2 = tp2 is not None and c['h'] >= tp2
        else:
            bateu_sl = c['h'] >= sl
            bateu_tp1 = tp1 is not None and c['l'] <= tp1
            bateu_tp2 = tp2 is not None and c['l'] <= tp2

        if bateu_sl and (bateu_tp1 or bateu_tp2):
            return {
                'resultado': 'AMBIGUO', 'candles_ate_resolucao': idx + 1,
                'mfe_pct': round(mfe / entry * 100, 4), 'mae_pct': round(mae / entry * 100, 4),
            }
        if bateu_tp2:
            return {
                'resultado': 'TP2', 'candles_ate_resolucao': idx + 1,
                'mfe_pct': round(mfe / entry * 100, 4), 'mae_pct': round(mae / entry * 100, 4),
            }
        if bateu_tp1:
            return {
                'resultado': 'TP1', 'candles_ate_resolucao': idx + 1,
                'mfe_pct': round(mfe / entry * 100, 4), 'mae_pct': round(mae / entry * 100, 4),
            }
        if bateu_sl:
            return {
                'resultado': 'SL', 'candles_ate_resolucao': idx + 1,
                'mfe_pct': round(mfe / entry * 100, 4), 'mae_pct': round(mae / entry * 100, 4),
            }

    return {
        'resultado': 'NENHUM', 'candles_ate_resolucao': None,
        'mfe_pct': round(mfe / entry * 100, 4), 'mae_pct': round(mae / entry * 100, 4),
    }



def _resolver_gestao_2r_3r_be(candles_futuros, direction, entry, sl, tp2, max_candles):
    """Resolve o plano operacional do Kairos sem inventar ordem intrabar.

    Antes de 2R: SL original continua válido.
    Ao tocar 2R: parcial é considerada atingida e, a partir do candle
    SEGUINTE, o stop do restante vai para BE (entry).
    TP final: 3R. Se 2R e SL original aparecem no mesmo candle, AMBIGUO.
    Se 2R e 3R aparecem no mesmo candle sem SL original, TP.
    """
    janela = candles_futuros[:max_candles]
    if not janela:
        return {'resultado':'NENHUM','candles_ate_resolucao':None,'mfe_pct':0.0,'mae_pct':0.0}

    risk = abs(entry - sl)
    if risk <= 0:
        return {'resultado':'AMBIGUO','candles_ate_resolucao':None,'mfe_pct':0.0,'mae_pct':0.0}
    sign = 1.0 if direction == 'LONG' else -1.0
    tp1 = entry + sign * 2.0 * risk
    be_ativo = False
    mfe = 0.0
    mae = 0.0

    for idx, candle in enumerate(janela):
        if direction == 'LONG':
            mfe = max(mfe, candle['h'] - entry)
            mae = max(mae, entry - candle['l'])
            hit_tp1 = candle['h'] >= tp1
            hit_tp2 = candle['h'] >= tp2
            hit_sl_original = candle['l'] <= sl
            hit_be = be_ativo and candle['l'] <= entry
        else:
            mfe = max(mfe, entry - candle['l'])
            mae = max(mae, candle['h'] - entry)
            hit_tp1 = candle['l'] <= tp1
            hit_tp2 = candle['l'] <= tp2
            hit_sl_original = candle['h'] >= sl
            hit_be = be_ativo and candle['h'] >= entry

        stats = {
            'candles_ate_resolucao': idx + 1,
            'mfe_pct': round(mfe / entry * 100, 4),
            'mae_pct': round(mae / entry * 100, 4),
        }

        if not be_ativo:
            if hit_sl_original and (hit_tp1 or hit_tp2):
                return {'resultado':'AMBIGUO', **stats}
            if hit_tp2:
                return {'resultado':'TP', **stats}
            if hit_sl_original:
                return {'resultado':'SL', **stats}
            if hit_tp1:
                be_ativo = True
                continue
        else:
            if hit_tp2 and hit_be:
                return {'resultado':'AMBIGUO', **stats}
            if hit_tp2:
                return {'resultado':'TP', **stats}
            if hit_be:
                return {'resultado':'BE', **stats}

    return {
        'resultado':'NENHUM','candles_ate_resolucao':None,
        'mfe_pct':round(mfe / entry * 100,4),'mae_pct':round(mae / entry * 100,4),
    }

JANELAS_MFE_MAE_PADRAO = (20, 50)


def _medir_mfe_mae_janela(candles_futuros, direcao, entry, janela):
    """
    Mede MFE/MAE numa única janela, reaproveitando exatamente a mesma
    fórmula causal compartilhada (não duplicada
    por reimplementação diferente, só reescrita isolada pra aceitar
    qualquer janela, não só as fixas de HORIZONTES_CANDLES). Se houver
    menos candles disponíveis que a janela pedida, NÃO inventa dado —
    devolve None e reporta quantos candles realmente existiam
    (mesmo padrão de 'horizontes_resultado[h] = None' já usado na
    função original).
    """
    candles_janela = candles_futuros[:janela]
    disponiveis = len(candles_janela)
    if disponiveis < janela:
        return {'mfe_pct': None, 'mae_pct': None, 'candles_disponiveis': disponiveis, 'janela_completa': False}

    if direcao == 'alta':
        mfe = max(0, max(c['h'] for c in candles_janela) - entry)
        mae = max(0, entry - min(c['l'] for c in candles_janela))
    else:  # 'baixa'
        mfe = max(0, entry - min(c['l'] for c in candles_janela))
        mae = max(0, max(c['h'] for c in candles_janela) - entry)

    return {
        'mfe_pct': round(mfe / entry * 100, 4) if entry else None,
        'mae_pct': round(mae / entry * 100, 4) if entry else None,
        'candles_disponiveis': disponiveis, 'janela_completa': True,
    }


def _percentil_lista(valores, p):
    """Reaproveita a mesma lógica de _percentil() já existente
    (percentil por índice sobre lista ordenada), só aceita a lista
    não-ordenada e ordena aqui — evita depender da ordem externa."""
    if not valores:
        return None
    return _percentil(sorted(valores), p)


def _agregar_mfe_mae(lista_medicoes, janelas):
    """
    Agrega MFE/MAE de uma lista de medições (já calculadas por
    _medir_mfe_mae_janela em cada setup), pra cada janela pedida.
    Só inclui na estatística os casos com janela_completa=True (mesmo
    padrão já usado pelo código existente — None não entra na conta),
    mas reporta explicitamente quantos foram excluídos por candles
    insuficientes, sem nunca excluir silenciosamente.
    """
    resultado = {}
    for j in janelas:
        mfe_validos = [m[f'j{j}']['mfe_pct'] for m in lista_medicoes if m[f'j{j}']['janela_completa']]
        mae_validos = [m[f'j{j}']['mae_pct'] for m in lista_medicoes if m[f'j{j}']['janela_completa']]
        n_insuficientes = sum(1 for m in lista_medicoes if not m[f'j{j}']['janela_completa'])

        def stats(lst):
            if not lst:
                return None
            return {
                'media': round(sum(lst) / len(lst), 4),
                'mediana': _percentil_lista(lst, 50),
                'p75': _percentil_lista(lst, 75),
                'p90': _percentil_lista(lst, 90),
                'n': len(lst),
            }

        resultado[f'janela_{j}'] = {
            'mfe': stats(mfe_validos), 'mae': stats(mae_validos),
            'total_medicoes': len(lista_medicoes),
            'candles_insuficientes': n_insuficientes,
            'incluidos_na_estatistica': len(mfe_validos),
        }
    return resultado


KAIROS_TF_ORDEM = ('MN', 'W1', 'D1', 'H4', 'H1', 'M30', 'M15', 'M5', 'M1')
KAIROS_TF_PESO = {'MN': 9, 'W1': 8, 'D1': 7, 'H4': 6, 'H1': 5, 'M30': 4, 'M15': 3, 'M5': 2, 'M1': 1}
KAIROS_SWEEP_LEFT = 20
KAIROS_SWEEP_RIGHT = 20
KAIROS_SWEEP_CONFIRM_BARS = 3


def _kairos_confirmed_pivots(candles, left=KAIROS_SWEEP_LEFT, right=KAIROS_SWEEP_RIGHT):
    """Pivôs simétricos estilo Sweep Institutional, mas com causalidade explícita.
    O preço do pivô pertence ao candle origin_idx; ele só fica elegível em
    confirm_idx=origin_idx+right. Nunca devolvemos um pivot antes da confirmação.
    """
    out = []
    n = len(candles)
    if n < left + right + 1:
        return out
    for origin_idx in range(left, n - right):
        c = candles[origin_idx]
        lows_l = [x['l'] for x in candles[origin_idx-left:origin_idx]]
        lows_r = [x['l'] for x in candles[origin_idx+1:origin_idx+right+1]]
        highs_l = [x['h'] for x in candles[origin_idx-left:origin_idx]]
        highs_r = [x['h'] for x in candles[origin_idx+1:origin_idx+right+1]]
        confirm_idx = origin_idx + right
        if c['l'] <= min(lows_l + lows_r):
            out.append({'tipo':'low','nivel':c['l'],'origin_idx':origin_idx,'confirm_idx':confirm_idx,
                        'origin_ts':c['t'],'confirm_ts':candles[confirm_idx]['t']})
        if c['h'] >= max(highs_l + highs_r):
            out.append({'tipo':'high','nivel':c['h'],'origin_idx':origin_idx,'confirm_idx':confirm_idx,
                        'origin_ts':c['t'],'confirm_ts':candles[confirm_idx]['t']})
    out.sort(key=lambda x: (x['confirm_idx'], x['origin_idx']))
    return out


def _kairos_fvg_states(candles, lookback=250):
    """User-supplied Ludo FVG plus separately identified Lux IFVG extension.

    All inputs are native candles supplied by the existing closed-bar pipeline.
    Removed mothers remain audit records, not active POIs or HTF alerts.
    """
    from kairos_ludo_fvg import combined_fvg_states
    return combined_fvg_states(candles, lookback)


def auditar_fvg_ifvg_h1_btc(dias=7, fim_ts_ms=None, lo=85000.0, hi=87000.0):
    """Auditoria read-only: prova geometria 3-candles e lifecycle FVG/IFVG H1."""
    raw=_fetch_bybit_klines_historico('BTCUSDT','60',dias,fim_ts_ms)
    candles,_=_validar_e_limpar_candles(raw,'H1')
    states=_kairos_fvg_states(candles,lookback=max(250,len(candles)))
    out=[]
    for z in states:
        if z.get('top',0) < lo or z.get('bottom',0) > hi:
            continue
        a=z.get('source_a') or {}; m=z.get('source_mid') or {}; cc=z.get('source_c') or {}
        flip=z.get('flip_candle') or {}
        geometry_ok = (
            (z.get('direcao')=='alta' and cc.get('l') is not None and a.get('h') is not None and cc['l']>a['h'])
            or (z.get('direcao')=='baixa' and cc.get('h') is not None and a.get('l') is not None and cc['h']<a['l'])
            or z.get('tipo','').startswith('IFVG_')
        )
        mother_type = 'FVG_bullish' if z.get('id','').endswith('_B') else 'FVG_bearish'
        flip_ok=None
        if z.get('flip_ts') is not None:
            flip_ok = (flip.get('c') < z.get('bottom')) if mother_type=='FVG_bullish' else (flip.get('c') > z.get('top'))
        out.append({
            'id':z.get('id'),'mother_fvg_id':z.get('mother_fvg_id'),'mother_type':mother_type,'current_type':z.get('tipo'),
            'state':z.get('state'),'bottom':z.get('bottom'),'top':z.get('top'),
            'created_ts':z.get('created_ts'),'flip_ts':z.get('flip_ts'),
            'first_touch_ts':z.get('first_touch_ts'),'invalidated_ts':z.get('invalidated_ts'),
            'source_a':a,'source_mid':m,'source_c':cc,'flip_candle':flip or None,
            'geometry_3c_ok':geometry_ok,'flip_close_ok':flip_ok,
        })
    return {'pair':'BTCUSD','market_symbol':'BTCUSDT','tf':'H1','range':[lo,hi],'candles':len(candles),'zones':out}

def _kairos_momentum_z(candles, period=50):
    if len(candles) < period + 1:
        return None
    changes=[candles[i]['c']-candles[i-1]['c'] for i in range(1,len(candles))]
    w=changes[-period:]
    avg=sum(w)/len(w)
    var=sum((x-avg)**2 for x in w)/len(w)
    std=var**0.5
    return 0.0 if std == 0 else (w[-1]-avg)/std


def _kairos_ob_from_break(candles, break_idx, direcao, search_back=10, structure=None):
    """LuxAlgo default ATR OB: parsed extreme from broken pivot to break (exclusive).

    search_back is retained for call compatibility; it never limits the pivot leg.
    Volatility is evaluated on each source candle with causal ATR(200), seeded
    from the first 200 true ranges, including the initial high-low range.
    """
    if not isinstance(break_idx,int) or not 0 < break_idx < len(candles):
        return None
    if not structure:
        structure=next((e for e in compute_lux_internal_structure(candles[:break_idx+1],swing_size=5)
                        if e.get('index')==break_idx and e.get('direcao')==direcao),None)
    origin=(structure or {}).get('broken_swing_origin_ts')
    start=next((i for i,c in enumerate(candles[:break_idx]) if c['t']==origin),None)
    if start is None or direcao not in ('alta','baixa'):
        return None
    parsed=[]; trs=[]; atr=None
    for i,c in enumerate(candles[:break_idx]):
        tr=c['h']-c['l'] if i==0 else max(c['h']-c['l'],abs(c['h']-candles[i-1]['c']),abs(c['l']-candles[i-1]['c']))
        trs.append(tr)
        if i==199: atr=sum(trs)/200.0
        elif i>=200: atr=(atr*199.0+tr)/200.0
        volatile=atr is not None and c['h']-c['l']>=2.0*atr
        parsed.append((c['l'],c['h']) if volatile else (c['h'],c['l']))
    field=0 if direcao=='baixa' else 1
    values=[parsed[i][field] for i in range(start,break_idx)]
    extreme=max(values) if direcao=='baixa' else min(values)
    idx=start+values.index(extreme)
    top,bottom=parsed[idx]
    return {'tipo':'OB_bullish' if direcao=='alta' else 'OB_bearish','direcao':direcao,
            'top':top,'bottom':bottom,'t':candles[idx]['t'],'idx':idx,'break_idx':break_idx,
            'break_ts':candles[break_idx]['t'],'broken_swing_origin_ts':origin,'lux_ob':True}


def _kairos_volume_context(candles, bins=24, lookback=200):
    """Volume/VP aproximado com OHLCV: distribui cada candle no seu preço típico.
    Não é order-flow por tick; serve como contexto/score, nunca trava obrigatória.
    """
    c=candles[-lookback:] if len(candles)>lookback else candles
    if not c:
        return None
    vols=[x.get('v',0) or 0 for x in c]
    avg=sum(vols)/len(vols) if vols else 0
    rel=(vols[-1]/avg) if avg else None
    lo=min(x['l'] for x in c); hi=max(x['h'] for x in c)
    if hi <= lo:
        return {'relative_volume':rel,'poc':c[-1]['c'],'hvn':[],'lvn':[]}
    step=(hi-lo)/bins
    hist=[0.0]*bins
    for x in c:
        typical=(x['h']+x['l']+x['c'])/3.0
        idx=min(bins-1,max(0,int((typical-lo)/step)))
        hist[idx]+=x.get('v',0) or 0
    poc_i=max(range(bins), key=lambda i: hist[i])
    centers=[lo+(i+0.5)*step for i in range(bins)]
    ranked=sorted(range(bins), key=lambda i: hist[i], reverse=True)
    lowrank=sorted(range(bins), key=lambda i: hist[i])
    return {'relative_volume':round(rel,3) if rel is not None else None,
            'poc':round(centers[poc_i],6),
            'hvn':[round(centers[i],6) for i in ranked[:3]],
            'lvn':[round(centers[i],6) for i in lowrank[:3]]}


def _kairos_liquidity_state(candles, tipo, nivel, confirm_ts):
    """Estado causal de um pool: ATIVA até o primeiro trade através do nível."""
    for c in candles:
        if c['t'] <= confirm_ts:
            continue
        if tipo in ('high','EQH') and c['h'] > nivel:
            return 'SWEPT', c['t']
        if tipo in ('low','EQL') and c['l'] < nivel:
            return 'SWEPT', c['t']
    return 'ATIVA', None


def _kairos_lux_equal_levels(candles, size=3, threshold=0.1):
    """Literal LuxAlgo EQH/EQL formation: leg(size), previous same-side pivot,
    strict threshold * native ATR(200) at confirmation, latest pivot price.
    confirm_ts is the native bar OPEN; registry eligibility uses its CLOSE.
    Captured/active is Kairos operational bookkeeping, not a Lux drawing state.
    """
    out=[]; leg=0; previous={'high':None,'low':None}; trs=[]; atr=None
    for i,c in enumerate(candles):
        tr=c['h']-c['l'] if i==0 else max(c['h']-c['l'],abs(c['h']-candles[i-1]['c']),abs(c['l']-candles[i-1]['c']))
        trs.append(tr)
        if i==199: atr=sum(trs)/200.0
        elif i>=200: atr=(199.0*atr+tr)/200.0
        if i < size: continue
        origin=i-size; pivot=candles[origin]; window=candles[origin+1:i+1]
        new_leg=leg
        if pivot['h'] > max(x['h'] for x in window): new_leg=0
        elif pivot['l'] < min(x['l'] for x in window): new_leg=1
        if new_leg != leg:
            side='low' if new_leg==1 else 'high'; typ='EQL' if new_leg==1 else 'EQH'
            level=pivot['l' if side=='low' else 'h']; old=previous[side]
            if old is not None and atr is not None and abs(old['level']-level) < threshold*atr:
                state,swept_ts=_kairos_liquidity_state(candles,typ,level,c['t'])
                out.append({'tipo':typ,'nivel':level,'toques':2,'confirm_ts':c['t'],
                            'confirm_idx':i,'origin_ts':old['t'],'pivot_origin_ts':pivot['t'],
                            'previous_level':old['level'],'atr_at_confirmation':atr,
                            'tolerance':threshold*atr,'confirmation_bars':size,
                            'state':state,'swept_ts':swept_ts,'source':'LUX_EQ'})
            previous[side]={'level':level,'t':pivot['t']}
        leg=new_leg
    return out



def _kairos_liquidity_pools(candles, pivots=None, atr=None, min_touches=2):
    """Pools operacionais de liquidez, não pivôs isolados.

    Um pool nasce quando 2+ pivôs CONFIRMADOS do mesmo lado ficam na mesma
    faixa de preço (tolerância = 0.10 * ATR200). Esta extensão de clusters
    não é o detector EQH/EQL Lux de 3 barras. O pool guarda uma ZONA [bottom, top],
    número de toques, timestamps de origem/confirmação e estado causal.

    BUY_SIDE  = cluster de highs.
    SELL_SIDE = cluster de lows.
    """
    if not candles:
        return []
    if pivots is None:
        pivots=_kairos_confirmed_pivots(candles)
    if atr is None:
        atrs=compute_atr(candles, 200)
        atr=next((v for v in reversed(atrs) if v is not None), None)
    if not atr or atr <= 0:
        return []
    tol=0.10*atr
    pools=[]
    for typ,side,label in (('high','BUY_SIDE','POOL_HIGH'),('low','SELL_SIDE','POOL_LOW')):
        pts=sorted([p for p in pivots if p.get('tipo')==typ], key=lambda x:x['confirm_ts'])
        clusters=[]
        for p in pts:
            best=None; best_d=None
            for cl in clusters:
                center=sum(x['nivel'] for x in cl)/len(cl)
                d=abs(p['nivel']-center)
                if d <= tol and (best_d is None or d<best_d):
                    best=cl; best_d=d
            if best is None:
                clusters.append([p])
            else:
                best.append(p)
        for cl in clusters:
            if len(cl) < min_touches:
                continue
            levels=[x['nivel'] for x in cl]
            center=sum(levels)/len(levels)
            # pool é zona real dos toques; pequeno buffer evita tratar décimos de tick como outro pool
            bottom=min(levels)-tol*0.15
            top=max(levels)+tol*0.15
            confirm_ts=max(x['confirm_ts'] for x in cl)
            origin_ts=min(x['origin_ts'] for x in cl)
            swept_ts=None
            sweep_extreme=None
            for c in candles:
                if c['t'] <= confirm_ts:
                    continue
                if side=='BUY_SIDE' and c['h'] > top:
                    swept_ts=c['t']; sweep_extreme=c['h']; break
                if side=='SELL_SIDE' and c['l'] < bottom:
                    swept_ts=c['t']; sweep_extreme=c['l']; break
            pools.append({
                'id':f"{side}_{origin_ts}_{confirm_ts}", 'side':side, 'tipo':label,
                'nivel':center, 'bottom':bottom, 'top':top, 'toques':len(cl),
                'origin_ts':origin_ts, 'confirm_ts':confirm_ts,
                'touches':[{'nivel':x['nivel'],'origin_ts':x['origin_ts'],'confirm_ts':x['confirm_ts']} for x in cl],
                'state':'SWEPT' if swept_ts is not None else 'ATIVA',
                'swept_ts':swept_ts, 'sweep_extreme':sweep_extreme,
            })
    pools.sort(key=lambda x:(x['confirm_ts'],x['nivel']))
    return pools


def _kairos_order_blocks_map(candles, swing_size=50, lookback=300):
    """LuxAlgo parsed-extreme formation and default High/Low lifecycle."""
    from kairos_lux_ob import order_block_states
    if not candles or len(candles)<20:
        return []
    events=(compute_lux_internal_structure(candles,5) if swing_size==5
            else compute_lux_structure_events(candles,swing_size=swing_size))
    return order_block_states(candles,events,_kairos_ob_from_break,lookback=lookback)


def _kairos_pool_poi_overlaps(pool, zones=None, order_blocks=None):
    """POIs que contêm/intersectam o pool. Isto é confluência geométrica real,
    não score. Retorna FVG/IFVG/OB ativos que efetivamente cruzam o pool.
    """
    hits=[]
    pb,pt=pool['bottom'],pool['top']
    for z in zones or []:
        if z.get('state') not in ('ATIVA','TOCADA','PARCIAL','IFVG'):
            continue
        if z.get('top') is None or z.get('bottom') is None: continue
        if z['top'] >= pb and z['bottom'] <= pt:
            hits.append({'tipo':z.get('tipo'),'top':z['top'],'bottom':z['bottom'],
                         'origin_ts':z.get('origin_ts'),'created_ts':z.get('created_ts'),'state':z.get('state')})
    for ob in order_blocks or []:
        if ob.get('state')!='ATIVA': continue
        if ob['top'] >= pb and ob['bottom'] <= pt:
            hits.append({'tipo':ob.get('tipo'),'top':ob['top'],'bottom':ob['bottom'],
                         'origin_ts':ob.get('t'),'created_ts':ob.get('break_ts'),'state':ob.get('state')})
    return hits


def _kairos_pool_sweeps(candles, pools):
    """Sweep contra POOLS confirmados (não contra swing isolado).
    Algoryze-style: atravessa o pool, recupera o nível médio no próprio candle
    e mantém 3 fechamentos do lado recuperado. Cada pool gera no máximo 1 evento.
    """
    out=[]
    for pool in pools:
        for i,c in enumerate(candles):
            if c['t'] <= pool['confirm_ts']:
                continue
            if pool['side']=='SELL_SIDE':
                raw=(c['l'] < pool['bottom'] and c['c'] > pool['nivel'] and c['o'] > pool['nivel'])
                direcao='alta'
            else:
                raw=(c['h'] > pool['top'] and c['c'] < pool['nivel'] and c['o'] < pool['nivel'])
                direcao='baixa'
            if not raw:
                continue
            confirmed=False; confirm_ts=None
            if i+3 < len(candles):
                if direcao=='alta':
                    confirmed=all(candles[j]['c'] > pool['nivel'] for j in (i+1,i+2,i+3))
                else:
                    confirmed=all(candles[j]['c'] < pool['nivel'] for j in (i+1,i+2,i+3))
                if confirmed: confirm_ts=candles[i+3]['t']
            out.append({'direcao':direcao,'side':pool['side'],'nivel':pool['nivel'],
                        'pool_bottom':pool['bottom'],'pool_top':pool['top'],'toques':pool['toques'],
                        'extremo':c['l'] if direcao=='alta' else c['h'],
                        'sweep_idx':i,'sweep_ts':c['t'],'confirmado_3b':confirmed,'confirm_ts':confirm_ts,
                        'liquidity_origin_ts':pool['origin_ts'],'liquidity_confirm_ts':pool['confirm_ts'],
                        'pool_id':pool['id'],'pool_poi':pool.get('poi_overlaps',[])})
            break
    out.sort(key=lambda x:x['sweep_ts'])
    return out

def _kairos_liquidity_map_tf(candles, tf):
    pivots=_kairos_confirmed_pivots(candles)
    atrs=compute_atr(candles, 200)
    atr=next((v for v in reversed(atrs) if v is not None), None)
    enriched=[]
    for p in pivots:
        q=dict(p)
        q['state'],q['swept_ts']=_kairos_liquidity_state(candles,p['tipo'],p['nivel'],p['confirm_ts'])
        enriched.append(q)
    eq=_kairos_lux_equal_levels(candles)
    fvg=_kairos_fvg_states(candles)
    obs=_kairos_order_blocks_map(candles)
    pools=_kairos_liquidity_pools(candles,pivots=enriched,atr=atr,min_touches=2)
    for p in pools:
        p['poi_overlaps']=_kairos_pool_poi_overlaps(p,fvg,obs)
    sweeps=_kairos_pool_sweeps(candles,pools)
    return {'tf':tf,'pivots':enriched[-40:],'equal_liquidity':eq[-30:],
            'liquidity_pools':pools[-40:],'sweeps':sweeps[-30:],
            'zones':fvg,'order_blocks':obs[-60:],'volume':_kairos_volume_context(candles)}


# ═══════════════════════════════════════════════════════════════════════
# BTC — AUDITORIA MATEMÁTICA INDEPENDENTE (SÓ LEITURA / SEM ALTERAR TRADES)
# Valida pivôs 20/20, pools 2+ toques, overlap POI, sweeps e causalidade.
# Não entra na decisão operacional, não envia Telegram e não grava DB.
# ═══════════════════════════════════════════════════════════════════════

KAIROS_REAL_LIQUIDITY_AUDIT_TFS = {
    'MN': ('M', 3650),
    'W1': ('W', 1825),
    'D1': ('D', 730),
    'H4': ('240', 120),
    'H1': ('60', 45),
    'M30': ('30', 25),
    'M15': ('15', 12),
    'M5': ('5', 5),
    'M1': ('1', 2),
}


def _kairos_audit_lux50_structural_levels(candles, tf, now_ts, sample_limit=100):
    """Audita a genealogia causal dos Swing High/Low Lux50 sem alterar produção."""
    interval = {'MN':'M','W1':'W','D1':'D','H4':'240','H1':'60','M30':'30','M15':'15','M5':'5','M1':'1'}.get(tf)
    candles = _kairos_candles_fechados_ate(candles, interval, now_ts)
    levels = _kairos_lux50_structural_levels(candles, tf, now_ts)
    by_ts = {c['t']: i for i, c in enumerate(candles)}
    checks = []
    for lv in levels[-sample_limit:]:
        oi = by_ts.get(lv.get('origin_ts'))
        expected_ci = None if oi is None else oi + KAIROS_STRUCTURAL_SWING_SIZE
        ci_ok = expected_ci is not None and expected_ci < len(candles)
        expected_confirm = _kairos_candle_close_ts(candles[expected_ci]['t'], interval) if ci_ok else None
        typ = lv.get('type')
        expected_level = None
        if oi is not None:
            expected_level = candles[oi]['h'] if typ == 'SWING_HIGH' else candles[oi]['l']
        first_capture = None
        if ci_ok and expected_level is not None:
            for cc in candles[expected_ci + 1:]:
                crossed = (typ == 'SWING_HIGH' and cc['h'] > expected_level) or (typ == 'SWING_LOW' and cc['l'] < expected_level)
                if crossed:
                    first_capture = cc['t']
                    break
        checks.append({
            'tf': tf, 'type': typ, 'level': lv.get('level'),
            'origin_ts': lv.get('origin_ts'), 'confirmed_ts': lv.get('confirmed_ts'),
            'captured_ts': lv.get('captured_ts'),
            'origin_price_ok': expected_level == lv.get('level'),
            'confirmation_delay_ok': ci_ok and expected_confirm == lv.get('confirmed_ts'),
            'known_before_capture': lv.get('captured_ts') is None or (lv.get('confirmed_ts') is not None and lv.get('confirmed_ts') <= lv.get('captured_ts')),
            'first_capture_ok': first_capture == lv.get('captured_ts'),
            'lookahead_ok': lv.get('confirmed_ts') is not None and lv.get('confirmed_ts') <= now_ts,
        })
    for x in checks:
        x['pass'] = bool(x['origin_price_ok'] and x['confirmation_delay_ok'] and x['known_before_capture'] and x['first_capture_ok'] and x['lookahead_ok'])
    return {
        'tf': tf, 'candles': len(candles), 'swing_size': KAIROS_STRUCTURAL_SWING_SIZE,
        'total': len(checks), 'pass': sum(1 for x in checks if x['pass']),
        'fail': sum(1 for x in checks if not x['pass']),
        'swing_high': sum(1 for x in checks if x['type'] == 'SWING_HIGH'),
        'swing_low': sum(1 for x in checks if x['type'] == 'SWING_LOW'),
        'all_math_pass': all(x['pass'] for x in checks),
        'samples': checks[-20:],
    }


def auditar_liquidez_real_todos_tfs(pair='BTCUSD', sample_limit=100, fim_ts_ms=None):
    """Auditoria on-demand MN→M1 dos Swing High/Low Lux50, sem tocar no motor de sinais."""
    pair = str(pair or 'BTCUSD').upper()
    if pair not in PARES_MONITORADOS_REPLAY:
        raise ValueError('par fora da lista monitorada')
    sample_limit = max(10, min(int(sample_limit or 100), 300))
    now_ts = int(fim_ts_ms) if fim_ts_ms else int(time.time() * 1000)
    resultado = {}
    for tf, (interval, dias) in KAIROS_REAL_LIQUIDITY_AUDIT_TFS.items():
        candles = _fetch_bybit_klines_historico(pair, interval, dias, fim_ts_ms=fim_ts_ms)
        resultado[tf] = _kairos_audit_lux50_structural_levels(candles, tf, now_ts, sample_limit)
    total = sum(r['total'] for r in resultado.values())
    total_fail = sum(r['fail'] for r in resultado.values())
    return {
        'pair': pair, 'swing_math': 'LUX50', 'timeframes': list(KAIROS_REAL_LIQUIDITY_AUDIT_TFS.keys()),
        'total_levels_checked': total, 'total_fail': total_fail,
        'all_math_pass': total > 0 and total_fail == 0,
        'resultado': resultado,
        'nota': 'Prova origem→confirmacao→primeira captura→zero lookahead dos Swing High/Low Lux50. Somente auditoria; nao altera setup/entry/SL/TP.'
    }



def _kairos_audit_structure_sl_parity_tf(candles, tf, swing_size=5, sample_limit=100):
    """Audita BOS/CHoCH -> broken swing -> protected swing de forma causal.

    Importante: um pivot Lux só é "conhecido" quando a mudança de leg o
    CONFIRMA. O timestamp de origem sozinho não basta. Eventos sem swing
    oposto confirmado são inelegíveis para SL e não contam como erro de
    paridade — o motor deve simplesmente não abrir trade neles.
    """
    events=compute_lux_structure_events(candles, swing_size=swing_size)
    swings=_extrair_swings_lux_algo(candles, swing_size=swing_size)
    by_ts={x.get('t'):x for x in candles}
    idx_by_ts={x.get('t'):i for i,x in enumerate(candles)}

    # A própria matemática Lux confirma o pivot swing_size candles depois
    # da origem (na mudança de leg). Guardamos isso explicitamente para a
    # auditoria nunca usar um pivot futuro só porque a origem já existia.
    confirmed_swings=[]
    for s in swings:
        oi=idx_by_ts.get(s.get('t'))
        ci=(oi+swing_size) if oi is not None else None
        confirm_ts=candles[ci]['t'] if ci is not None and ci < len(candles) else None
        confirmed_swings.append({**s,'confirm_ts':confirm_ts})
    swing_keys={(s.get('t'),str(s.get('tipo')).upper(),float(s.get('valor'))) for s in confirmed_swings}

    rows=[]; fails=0; eligible=0; skipped_no_anchor=0
    for e in events[-max(1,int(sample_limit)):]:
        direction='LONG' if e.get('direcao')=='alta' else 'SHORT'
        expected_protected='LOW' if direction=='LONG' else 'HIGH'
        broken_type='HIGH' if direction=='LONG' else 'LOW'
        broken_ts=e.get('broken_swing_origin_ts')
        protected_ts=e.get('protected_swing_origin_ts')
        broken=float(e.get('nivel')) if e.get('nivel') is not None else None
        protected=float(e.get('protected_swing_level')) if e.get('protected_swing_level') is not None else None
        break_ts=e.get('t')
        break_candle=by_ts.get(break_ts)
        broken_candle=by_ts.get(broken_ts)
        protected_candle=by_ts.get(protected_ts)

        # Só swings já CONFIRMADOS até o candle da quebra podem participar.
        known=[s for s in confirmed_swings if s.get('confirm_ts') is not None and break_ts is not None and s['confirm_ts']<=break_ts]
        known_opposite=[s for s in known if str(s.get('tipo')).upper()==expected_protected]
        latest=max(known_opposite,key=lambda s:(s['confirm_ts'],s['t'])) if known_opposite else None

        broken_price_ok=bool(broken_candle and broken is not None and abs(float(broken_candle['h' if broken_type=='HIGH' else 'l'])-broken)<=1e-9)
        broken_is_lux=bool(broken is not None and (broken_ts,broken_type,broken) in swing_keys)
        close_break_ok=bool(break_candle and broken is not None and (break_candle['c']>broken if direction=='LONG' else break_candle['c']<broken))
        type_ok=e.get('protected_swing_type')==expected_protected

        # Sem swing oposto causalmente confirmado = sem âncora de SL = sem trade.
        # Isso é comportamento correto, não falha matemática.
        no_anchor = latest is None
        if no_anchor:
            skipped_no_anchor += 1
            rows.append({
                'pass':True,'eligible_for_sl':False,'reason':'SEM_SWING_OPOSTO_CONFIRMADO',
                'tf':tf,'event_type':e.get('tipo'),'direction':direction,
                'break_ts':break_ts,'broken_level':broken,'broken_origin_ts':broken_ts
            })
            continue

        eligible += 1
        protected_price_ok=bool(protected_candle and protected is not None and abs(float(protected_candle['l' if expected_protected=='LOW' else 'h'])-protected)<=1e-9)
        protected_is_lux=bool(protected is not None and (protected_ts,expected_protected,protected) in swing_keys)
        latest_ok=bool(protected_ts==latest.get('t') and protected is not None and abs(protected-float(latest.get('valor')))<=1e-9)
        protected_confirm_ts=latest.get('confirm_ts') if latest_ok else None
        causal_ok=bool(
            broken_ts is not None and protected_ts is not None and break_ts is not None
            and broken_ts<break_ts and protected_ts<break_ts
            and protected_confirm_ts is not None and protected_confirm_ts<=break_ts
        )

        ok=all((broken_price_ok,protected_price_ok,broken_is_lux,protected_is_lux,close_break_ok,causal_ok,type_ok,latest_ok))
        if not ok: fails+=1
        rows.append({
            'pass':ok,'eligible_for_sl':True,'tf':tf,'event_type':e.get('tipo'),'direction':direction,
            'break_ts':break_ts,'break_close':break_candle.get('c') if break_candle else None,
            'broken_type':broken_type,'broken_level':broken,'broken_origin_ts':broken_ts,
            'protected_type':e.get('protected_swing_type'),'protected_level':protected,
            'protected_origin_ts':protected_ts,'protected_confirm_ts':protected_confirm_ts,
            'checks':{'broken_price_ok':broken_price_ok,'protected_price_ok':protected_price_ok,
                      'broken_is_lux':broken_is_lux,'protected_is_lux':protected_is_lux,
                      'close_break_ok':close_break_ok,'causal_ok':causal_ok,'type_ok':type_ok,
                      'latest_opposite_swing_ok':latest_ok}
        })
    return {'tf':tf,'swing_size':swing_size,'events_checked':len(rows),
            'eligible_for_sl':eligible,'skipped_no_anchor':skipped_no_anchor,
            'fail':fails,'all_pass':eligible>0 and fails==0,'events':rows}

def auditar_structure_sl_btc(sample_limit=100, fim_ts_ms=None):
    """Prova auditavel do elo estrutura Lux -> protected swing usado pelo SL em M15/M5."""
    result={}
    specs={'M15':('15',8),'M5':('5',4)}
    for tf,(interval,dias) in specs.items():
        candles=_fetch_bybit_klines_historico('BTCUSD',interval,dias,fim_ts_ms=fim_ts_ms)
        result[tf]=_kairos_audit_structure_sl_parity_tf(candles,tf,swing_size=5,sample_limit=sample_limit)
    total=sum(x['events_checked'] for x in result.values())
    fail=sum(x['fail'] for x in result.values())
    out={'pair':'BTCUSD','audit':'LUX_BREAK_PROTECTED_SWING_SL_PARITY','total_events_checked':total,
         'total_fail':fail,'all_pass':total>0 and fail==0,'resultado':result,
         'nota':'Auditoria somente leitura. Confere origem do swing quebrado, close da quebra, swing protegido oposto, causalidade e se era o ultimo swing Lux oposto conhecido no instante do BOS/CHoCH.'}
    print('[STRUCTURE_SL_PARITY] '+json.dumps({'pair':'BTCUSD','total':total,'fail':fail,'all_pass':out['all_pass']}),flush=True)
    return out


@explicacao_bp.route('/kairos_v2/auditoria_structure_sl_btc', methods=['GET'])
def auditoria_structure_sl_btc_endpoint():
    try:
        n=max(1,min(int(request.args.get('eventos','100')),300))
        fim=request.args.get('fim_ts_ms')
        fim=int(fim) if fim else None
        return jsonify(auditar_structure_sl_btc(sample_limit=n,fim_ts_ms=fim)),200
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({'erro':str(e)}),500


@explicacao_bp.route('/kairos_v2/auditoria_liquidez_real', methods=['GET'])
def auditoria_liquidez_real_endpoint():
    try:
        pair = request.args.get('pair', 'BTCUSD')
        n = int(request.args.get('eventos', 100))
        fim = request.args.get('fim_ts_ms')
        fim = int(fim) if fim else None
        return jsonify(auditar_liquidez_real_todos_tfs(pair=pair, sample_limit=n, fim_ts_ms=fim)), 200
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({'erro': str(e)}), 500


KAIROS_BTC_AUDIT_TFS = {
    'H4': ('240', 45),
    'H1': ('60', 20),
    'M30': ('30', 12),
    'M15': ('15', 8),
    'M5': ('5', 4),
    'M1': ('1', 2),
}


def _kairos_audit_pivot_independente(candles, pivot, left=20, right=20):
    """Recalcula o pivô sem chamar _kairos_confirmed_pivots()."""
    oi = pivot.get('origin_idx')
    ci = pivot.get('confirm_idx')
    tipo = pivot.get('tipo')
    if oi is None or ci is None or oi < left or oi + right >= len(candles):
        return {'pass': False, 'reason': 'INDICES_INVALIDOS'}
    if ci != oi + right:
        return {'pass': False, 'reason': 'CONFIRM_IDX_INVALIDO', 'esperado': oi + right, 'recebido': ci}
    c = candles[oi]
    if pivot.get('origin_ts') != c['t'] or pivot.get('confirm_ts') != candles[ci]['t']:
        return {'pass': False, 'reason': 'TIMESTAMP_INVALIDO'}
    if pivot.get('nivel') != (c['h'] if tipo == 'high' else c['l']):
        return {'pass': False, 'reason': 'NIVEL_NAO_BATE_CANDLE_ORIGEM'}
    if tipo == 'high':
        esquerda = max(x['h'] for x in candles[oi-left:oi])
        direita = max(x['h'] for x in candles[oi+1:oi+right+1])
        ok = c['h'] >= esquerda and c['h'] >= direita
    elif tipo == 'low':
        esquerda = min(x['l'] for x in candles[oi-left:oi])
        direita = min(x['l'] for x in candles[oi+1:oi+right+1])
        ok = c['l'] <= esquerda and c['l'] <= direita
    else:
        return {'pass': False, 'reason': 'TIPO_INVALIDO'}
    return {
        'pass': bool(ok), 'reason': 'OK' if ok else 'FORMULA_20_20_FALHOU',
        'origin_idx': oi, 'confirm_idx': ci, 'origin_ts': c['t'], 'confirm_ts': candles[ci]['t'],
        'tipo': tipo, 'nivel': pivot.get('nivel'), 'left_extreme': esquerda, 'right_extreme': direita,
        'causal': candles[ci]['t'] > c['t'],
    }


def _kairos_audit_pool_independente(candles, pool, atr):
    """Confere exatamente os toques declarados, pivôs 20/20, tolerância e causalidade."""
    if not atr or atr <= 0:
        return {'pass': False, 'reason': 'SEM_ATR200'}
    tol = 0.1 * atr
    side = pool.get('side')
    wanted = 'high' if side == 'BUY_SIDE' else 'low'
    declared = pool.get('touches') or []
    if len(declared) < 2 or pool.get('toques') != len(declared):
        return {'pass': False, 'reason': 'TOQUES_DECLARADOS_INVALIDOS',
                'toques': pool.get('toques'), 'touches_len': len(declared)}

    # Índice por timestamps dos pivôs realmente confirmados pela fórmula 20/20.
    real = _kairos_confirmed_pivots(candles)
    by_key = {(p['origin_ts'], p['confirm_ts'], p['tipo']): p for p in real}
    checks=[]
    levels=[]
    for t in declared:
        rp = by_key.get((t.get('origin_ts'), t.get('confirm_ts'), wanted))
        if not rp:
            checks.append(False); continue
        same_level = abs(float(rp['nivel']) - float(t.get('nivel'))) <= 1e-12
        aud = _kairos_audit_pivot_independente(candles, rp)
        checks.append(bool(same_level and aud.get('pass') and aud.get('causal')))
        levels.append(float(rp['nivel']))

    center_expected = sum(levels)/len(levels) if levels else None
    center_ok = center_expected is not None and abs(center_expected - float(pool.get('nivel'))) <= 1e-9
    tolerance_ok = bool(levels) and all(abs(x - float(pool['nivel'])) <= tol for x in levels)
    bounds_expected_bottom = min(levels) - tol*0.15 if levels else None
    bounds_expected_top = max(levels) + tol*0.15 if levels else None
    bounds_ok = bool(levels) and abs(bounds_expected_bottom - float(pool.get('bottom'))) <= 1e-9 and abs(bounds_expected_top - float(pool.get('top'))) <= 1e-9
    confirm_expected = max(t['confirm_ts'] for t in declared) if declared else None
    origin_expected = min(t['origin_ts'] for t in declared) if declared else None
    timestamps_ok = pool.get('confirm_ts') == confirm_expected and pool.get('origin_ts') == origin_expected
    causal_ok = bool(declared) and all(t['confirm_ts'] <= pool['confirm_ts'] for t in declared)
    pass_all = all(checks) and center_ok and tolerance_ok and bounds_ok and timestamps_ok and causal_ok
    return {
        'pass': bool(pass_all), 'reason': 'OK' if pass_all else 'POOL_INVALIDO',
        'side': side, 'nivel': pool.get('nivel'), 'bottom': pool.get('bottom'), 'top': pool.get('top'),
        'toques': pool.get('toques'), 'tolerancia': tol, 'touches_reais': sum(checks),
        'center_ok': center_ok, 'tolerance_ok': tolerance_ok, 'bounds_ok': bounds_ok,
        'timestamps_ok': timestamps_ok, 'causal_ok': causal_ok,
    }


def _kairos_audit_sweep_independente(candles, sweep, pools):
    """Recalcula travessia + recuperação + confirmação 3 barras."""
    i = sweep.get('sweep_idx')
    if i is None or i < 0 or i >= len(candles):
        return {'pass': False, 'reason': 'SWEEP_IDX_INVALIDO'}
    pool = next((p for p in pools if p.get('id') == sweep.get('pool_id')), None)
    if not pool:
        return {'pass': False, 'reason': 'POOL_DO_SWEEP_NAO_ENCONTRADO'}
    if pool.get('confirm_ts', 0) >= candles[i]['t']:
        return {'pass': False, 'reason': 'SWEEP_ANTES_DA_CONFIRMACAO_POOL'}
    c = candles[i]
    if sweep.get('direcao') == 'alta':
        crossed = c['l'] < pool['bottom']
        recovered = c['c'] > pool['nivel']
        confirms = i + 3 < len(candles) and all(candles[j]['c'] > pool['nivel'] for j in (i+1, i+2, i+3))
    else:
        crossed = c['h'] > pool['top']
        recovered = c['c'] < pool['nivel']
        confirms = i + 3 < len(candles) and all(candles[j]['c'] < pool['nivel'] for j in (i+1, i+2, i+3))
    declared = bool(sweep.get('confirmado_3b'))
    pass_all = crossed and recovered and (declared == confirms)
    return {
        'pass': bool(pass_all), 'reason': 'OK' if pass_all else 'SWEEP_FORMULA_FALHOU',
        'pool_id': pool.get('id'), 'pool_side': pool.get('side'), 'pool_nivel': pool.get('nivel'),
        'sweep_ts': c['t'], 'crossed': crossed, 'recovered': recovered,
        'confirm_3bars_recalc': confirms, 'confirm_3bars_declared': declared,
        'causal': pool.get('confirm_ts', 0) < c['t'],
    }


def _kairos_auditar_tf_btc(candles, tf, sample_limit=100):
    mapa = _kairos_liquidity_map_tf(candles, tf)
    atrs = compute_atr(candles, 200)
    atr = next((v for v in reversed(atrs) if v is not None), None)
    pivots_all = _kairos_confirmed_pivots(candles)
    pools_all = _kairos_liquidity_pools(candles, pivots=pivots_all, atr=atr, min_touches=2)
    fvgs = _kairos_fvg_states(candles)
    obs = _kairos_order_blocks_map(candles)
    for p in pools_all:
        p['poi_overlaps'] = _kairos_pool_poi_overlaps(p, fvgs, obs)
    sweeps_all = _kairos_pool_sweeps(candles, pools_all)

    pivot_checks = [_kairos_audit_pivot_independente(candles, p) for p in pivots_all[-sample_limit:]]
    pool_checks = [_kairos_audit_pool_independente(candles, p, atr) for p in pools_all[-sample_limit:]]
    sweep_checks = [_kairos_audit_sweep_independente(candles, s, pools_all) for s in sweeps_all[-sample_limit:]]

    def resumo(xs):
        return {'total': len(xs), 'pass': sum(1 for x in xs if x.get('pass')), 'fail': sum(1 for x in xs if not x.get('pass'))}

    # Amostras úteis pro gráfico: últimos eventos, já com timestamps e preços.
    samples = {
        'pivots': pivot_checks[-10:],
        'pools': [dict(p, audit=_kairos_audit_pool_independente(candles, p, atr)) for p in pools_all[-10:]],
        'sweeps': [dict(s, audit=_kairos_audit_sweep_independente(candles, s, pools_all)) for s in sweeps_all[-10:]],
    }
    # Verifica overlap declarado POI geometricamente.
    overlap_fail = 0
    overlap_total = 0
    for p in pools_all[-sample_limit:]:
        for z in p.get('poi_overlaps', []):
            overlap_total += 1
            if not (p['top'] >= z.get('bottom', float('inf')) and p['bottom'] <= z.get('top', float('-inf'))):
                overlap_fail += 1

    return {
        'tf': tf, 'candles': len(candles), 'atr200': atr,
        'pivots': resumo(pivot_checks), 'pools': resumo(pool_checks), 'sweeps': resumo(sweep_checks),
        'poi_overlap': {'total': overlap_total, 'pass': overlap_total-overlap_fail, 'fail': overlap_fail},
        'all_math_pass': all(x.get('pass') for x in pivot_checks + pool_checks + sweep_checks) and overlap_fail == 0,
        'samples': samples,
    }


def auditar_btc_liquidez_matematica(sample_limit=100, fim_ts_ms=None):
    """Auditoria on-demand só de BTCUSD; não altera produção."""
    sample_limit = max(10, min(int(sample_limit or 100), 300))
    resultados = {}
    for tf, (interval, dias) in KAIROS_BTC_AUDIT_TFS.items():
        candles = _fetch_bybit_klines_historico('BTCUSD', interval, dias, fim_ts_ms=fim_ts_ms)
        resultados[tf] = _kairos_auditar_tf_btc(candles, tf, sample_limit=sample_limit)
    total_fail = sum(
        r['pivots']['fail'] + r['pools']['fail'] + r['sweeps']['fail'] + r['poi_overlap']['fail']
        for r in resultados.values()
    )
    return {
        'pair': 'BTCUSD', 'sample_limit_por_tf': sample_limit,
        'timeframes': list(KAIROS_BTC_AUDIT_TFS.keys()),
        'total_fail': total_fail, 'all_math_pass': total_fail == 0,
        'resultado': resultados,
        'nota': 'Auditoria independente de pivô 20/20, pool 2+ toques, overlap POI e sweep causal. Não altera sinal/SL/TP.'
    }


@explicacao_bp.route('/kairos_v2/auditoria_btc_liquidez', methods=['GET'])
def auditoria_btc_liquidez_endpoint():
    try:
        n = int(request.args.get('eventos', 100))
    except Exception:
        n = 100
    try:
        fim = request.args.get('fim_ts_ms')
        fim = int(fim) if fim else None
        r = auditar_btc_liquidez_matematica(sample_limit=n, fim_ts_ms=fim)
        return jsonify(r), 200
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({'erro': str(e), 'pair': 'BTCUSD'}), 500


def _kairos_build_mtf_map(candles_por_tf):
    mapa={}
    for tf in KAIROS_TF_ORDEM:
        cs=candles_por_tf.get(tf) or []
        if cs:
            mapa[tf]=_kairos_liquidity_map_tf(cs, tf)
    return mapa



# ═══════════════════════════════════════════════════════════════════════
# TELEMETRIA DE LIQUIDEZ ESTRUTURAL — SOMENTE OBSERVABILIDADE
# Não altera avaliar_vortex_decision_layer_v2(), Entry, SL, TP, RR,
# sweep selector, scheduler, Telegram ou resolução de resultado.
# ═══════════════════════════════════════════════════════════════════════
# Universo completo do mapa estrutural. M15 continua visível para execução,
# POIs, obstáculos e alvos locais, mas NÃO pode autorizar sozinho o setup.
KAIROS_STRUCTURAL_LIQUIDITY_TFS = ('MN', 'W1', 'D1', 'H4', 'H1', 'M15')
# Liquidez que pode originar a tese principal do Paper V2.2.
# Prioridade institucional: W1/D1/H4; H1 apenas como estrutura intermediária.
KAIROS_PRIMARY_SETUP_LIQUIDITY_TFS = ('W1', 'D1', 'H4', 'H1')
KAIROS_PRIMARY_LIQUIDITY_PRIORITY = {'W1': 4, 'D1': 3, 'H4': 2, 'H1': 1}
KAIROS_STRUCTURAL_SWING_SIZE = 50


def _kairos_periodo_completo(candle, tf, now_ts):
    """True apenas quando o candle do período já fechou no timestamp auditado."""
    if not candle or candle.get('t') is None:
        return False
    if tf == 'MN':
        return _kairos_candle_close_ts(candle['t'], 'M') <= now_ts
    dur = 7 * 86400000 if tf == 'W1' else 86400000 if tf == 'D1' else None
    return bool(dur and candle['t'] + dur <= now_ts)


def _kairos_previous_period_refs(candles_por_tf, now_ts):
    """PDH/PDL/PWH/PWL/PMH/PML vêm somente de períodos COMPLETOS anteriores.
    Open atual e close anterior são contexto, nunca liquidity pool.
    """
    out = {
        'PDH': None, 'PDL': None, 'PWH': None, 'PWL': None, 'PMH': None, 'PML': None,
        'daily_open': None, 'previous_daily_close': None,
        'weekly_open': None, 'previous_weekly_close': None,
        'monthly_open': None, 'previous_monthly_close': None,
    }
    for tf, high_key, low_key, open_key, close_key in (
        ('D1', 'PDH', 'PDL', 'daily_open', 'previous_daily_close'),
        ('W1', 'PWH', 'PWL', 'weekly_open', 'previous_weekly_close'),
        ('MN', 'PMH', 'PML', 'monthly_open', 'previous_monthly_close'),
    ):
        cs = sorted([c for c in (candles_por_tf.get(tf) or []) if c.get('t') is not None and c['t'] <= now_ts], key=lambda x: x['t'])
        if not cs:
            continue
        completos = [c for c in cs if _kairos_periodo_completo(c, tf, now_ts)]
        if completos:
            prev = completos[-1]
            out[high_key] = {'level': prev['h'], 'period_open_ts': prev['t'], 'confirmed_ts': (_kairos_candle_close_ts(prev['t'], 'M') if tf == 'MN' else prev['t'] + (7 * 86400000 if tf == 'W1' else 86400000))}
            out[low_key] = {'level': prev['l'], 'period_open_ts': prev['t'], 'confirmed_ts': (_kairos_candle_close_ts(prev['t'], 'M') if tf == 'MN' else prev['t'] + (7 * 86400000 if tf == 'W1' else 86400000))}
            out[close_key] = {'level': prev['c'], 'period_open_ts': prev['t'], 'confirmed_ts': (_kairos_candle_close_ts(prev['t'], 'M') if tf == 'MN' else prev['t'] + (7 * 86400000 if tf == 'W1' else 86400000)), 'role': 'CONTEXT'}
        # candle vigente: último candle cujo open já aconteceu e cujo período ainda não terminou.
        current = next((c for c in reversed(cs) if not _kairos_periodo_completo(c, tf, now_ts)), None)
        if current:
            out[open_key] = {'level': current['o'], 'period_open_ts': current['t'], 'role': 'CONTEXT'}
        elif cs:
            # em fronteira exata, o candle mais novo pode já estar completo; open continua apenas contexto.
            out[open_key] = {'level': cs[-1]['o'], 'period_open_ts': cs[-1]['t'], 'role': 'CONTEXT'}
    return out


def _kairos_lux50_structural_levels(candles, tf, now_ts):
    """Reusa _extrair_swings_lux_algo(swing_size=50) e expõe a confirmação
    causal do próprio algoritmo (origin_idx + swing_size). Não redefine swing.
    """
    interval = {'MN':'M','W1':'W','D1':'D','H4':'240','H1':'60','M30':'30','M15':'15','M5':'5','M1':'1'}.get(tf)
    if interval is None:
        return []
    cs = _kairos_candles_fechados_ate(candles, interval, now_ts)
    if len(cs) < KAIROS_STRUCTURAL_SWING_SIZE + 1:
        return []
    swings = _extrair_swings_lux_algo(cs, swing_size=KAIROS_STRUCTURAL_SWING_SIZE)
    by_ts = {c['t']: i for i, c in enumerate(cs)}
    out = []
    for sw in swings:
        oi = by_ts.get(sw.get('t'))
        if oi is None:
            continue
        ci = oi + KAIROS_STRUCTURAL_SWING_SIZE
        if ci >= len(cs):
            continue
        confirm_ts = _kairos_candle_close_ts(cs[ci]['t'], interval)
        if confirm_ts > now_ts:
            continue
        level = sw.get('valor')
        typ = 'SWING_HIGH' if sw.get('tipo') == 'high' else 'SWING_LOW'
        state = 'ACTIVE'
        captured_ts = None
        for c in cs[ci + 1:]:
            if typ == 'SWING_HIGH' and c['h'] > level:
                state, captured_ts = 'CAPTURED', c['t']; break
            if typ == 'SWING_LOW' and c['l'] < level:
                state, captured_ts = 'CAPTURED', c['t']; break
        out.append({
            'tf': tf, 'type': typ, 'level': level,
            'origin_ts': sw.get('t'), 'confirmed_ts': confirm_ts,
            'state': state, 'captured_ts': captured_ts,
        })
    return out[-40:]


def _kairos_structural_poi_overlaps(levels, candles_por_tf, now_ts):
    """Interseção geométrica entre níveis estruturais e FVG/IFVG/OB existentes."""
    hits = []
    for poi_tf in KAIROS_STRUCTURAL_LIQUIDITY_TFS:
        cs = [c for c in (candles_por_tf.get(poi_tf) or []) if c.get('t') is not None and c['t'] <= now_ts]
        if not cs:
            continue
        zones = _kairos_fvg_states(cs)
        obs = _kairos_order_blocks_map(cs)
        pois = []
        for z in zones:
            if z.get('state') in ('ATIVA', 'TOCADA', 'PARCIAL', 'IFVG'):
                pois.append({'poi_tf': poi_tf, 'poi_type': z.get('tipo'), 'bottom': z.get('bottom'), 'top': z.get('top'), 'state': z.get('state'), 'created_ts': z.get('flip_ts') or z.get('created_ts')})
        for ob in obs:
            if ob.get('state') == 'ATIVA':
                pois.append({'poi_tf': poi_tf, 'poi_type': ob.get('tipo'), 'bottom': ob.get('bottom'), 'top': ob.get('top'), 'state': ob.get('state'), 'created_ts': ob.get('break_ts') or ob.get('t')})
        for liq in levels:
            lv = liq.get('level')
            if lv is None:
                continue
            for poi in pois:
                if poi['bottom'] is None or poi['top'] is None:
                    continue
                if poi['bottom'] <= lv <= poi['top']:
                    hits.append({
                        'liquidity_tf': liq.get('tf'), 'liquidity_type': liq.get('type'),
                        'liquidity_level': lv, **poi,
                    })
    return hits[-80:]



def _kairos_previous_period_liquidity(candles_por_tf, now_ts):
    """Shared period levels and causal capture state for registry and telemetry."""
    levels=[]
    refs=_kairos_previous_period_refs(candles_por_tf, now_ts)
    for key,tf in (('PDH','D1'),('PDL','D1'),('PWH','W1'),('PWL','W1'),('PMH','MN'),('PML','MN')):
        rec=refs.get(key)
        if not rec:
            continue
        typ=key; level=rec['level']; confirmed_ts=rec['confirmed_ts']
        m15=_kairos_candles_fechados_ate(candles_por_tf.get('M15') or [], '15', now_ts)
        history=[(c,'M15') for c in m15]
        if tf == 'MN':
            # A monthly level can be consumed before the short M15 history begins.
            first_m15=min((c['t'] for c in m15),default=now_ts)
            older=_kairos_candles_fechados_ate(candles_por_tf.get('D1') or [], 'D', now_ts)
            # Include the closed day overlapping a partial M15 history too.
            # D1 proves consumption but does not identify an exact intraday touch.
            history=[(c,'D1') for c in older if c['t'] < first_m15]+history
        history.sort(key=lambda x:x[0]['t'])
        is_high=typ in ('PDH','PWH','PMH')
        captured=None; captured_tf=None; capture_confirm_ts=None
        for c,source_tf in history:
            if c['t'] < confirmed_ts:
                continue
            if (is_high and c['h'] > level) or ((not is_high) and c['l'] < level):
                captured=c['t']; captured_tf=source_tf
                capture_confirm_ts=c['t'] + (86400000 if source_tf == 'D1' else 900000)
                break
        levels.append({'tf':tf,'type':typ,'level':level,'origin_ts':rec['period_open_ts'],
                       'confirmed_ts':confirmed_ts,'state':'CAPTURED' if captured is not None else 'ACTIVE',
                       'captured_ts':captured,'captured_tf':captured_tf,'capture_confirm_ts':capture_confirm_ts})
    return levels


def _kairos_structural_registry(candles_por_tf, now_ts):
    """Registro operacional causal de TODA liquidez estrutural relevante.

    Principal: Lux50 MN/W1/D1/H4/H1/M15 + PDH/PDL/PWH/PWL.
    Adicional: EQH/EQL confirmados nos mesmos TFs quando o mapa causal dispõe deles.
    FVG/IFVG/OB continuam POIs; não são convertidos em liquidez por conveniência.
    """
    levels=[]
    for tf in KAIROS_STRUCTURAL_LIQUIDITY_TFS:
        cs=[c for c in (candles_por_tf.get(tf) or []) if c.get('t') is not None and c['t'] <= now_ts]
        levels.extend(_kairos_lux50_structural_levels(cs, tf, now_ts))
        # EQH/EQL follow Lux formation; availability begins at the native confirmation CLOSE.
        if cs:
            interval={'MN':'M','W1':'W','D1':'D','H4':'240','H1':'60','M30':'30','M15':'15','M5':'5','M1':'1'}[tf]
            closed=_kairos_candles_fechados_ate(cs,interval,now_ts)
            data=_kairos_liquidity_map_tf(closed, tf)
            for eq in data.get('equal_liquidity', []):
                level=eq.get('nivel'); cts=_kairos_candle_close_ts(eq.get('confirm_ts'),interval)
                if level is None or cts is None or cts > now_ts:
                    continue
                levels.append({
                    'tf':tf,'type':eq.get('tipo'),'level':level,
                    'origin_ts':eq.get('origin_ts'),'confirmed_ts':cts,
                    'state':'CAPTURED' if eq.get('state')=='SWEPT' else 'ACTIVE',
                    'captured_ts':eq.get('swept_ts'),'touches':eq.get('toques'),
                })
    levels.extend(_kairos_previous_period_liquidity(candles_por_tf, now_ts))
    out=[]; seen=set()
    for x in levels:
        if x.get('level') is None: continue
        k=(x.get('tf'),x.get('type'),round(float(x.get('level')),10),x.get('origin_ts'))
        if k in seen: continue
        seen.add(k); out.append(x)
    return out


def _kairos_select_structural_first_capture_sweep(candles_por_tf, now_ts, liquidity_policy=None):
    """Primeira captura estrutural NEUTRA.

    A liquidez localiza o evento; NÃO escolhe LONG/SHORT. A primeira captura
    fica congelada e nunca é substituída por uma captura posterior mais bonita.
    Reclaim/rejeição e aceitação/continuação são classificados depois no M15.
    """
    levels=_kairos_structural_registry(candles_por_tf, now_ts)
    # M15 permanece no registry/auditoria, mas não pode ser a liquidez
    # primária que autoriza um setup. MN fica como mapa macro/contexto.
    setup_levels=([x for x in levels if x.get('type') in ('PDH','PDL')] if liquidity_policy=='PDH_PDL_ONLY' else [x for x in levels if x.get('tf') in KAIROS_PRIMARY_SETUP_LIQUIDITY_TFS])
    m15=sorted((c for c in (candles_por_tf.get('M15') or [])
                if c.get('t') is not None and c['t']+900000<=now_ts),key=lambda c:c['t'])
    if len(m15) < 3:
        return None, {'levels':levels,'candidates':[]}
    candidates=[]
    for liq in setup_levels:
        level=liq.get('level'); confirm_ts=liq.get('confirmed_ts')
        if level is None or confirm_ts is None or confirm_ts > now_ts:
            continue
        is_high=liq.get('type') in ('SWING_HIGH','PDH','PWH','PMH','EQH')

        # The LEVEL must already be confirmed on its native TF. A subsequent
        # crossing is observable from a CLOSED M15 without waiting for the
        # currently forming native candle to close. Earlier native consumption
        # still blocks a repeated touch outside the available M15 history.
        native_capture_ts=liq.get('captured_ts')
        capture_end=None
        if native_capture_ts is not None:
            evidence_tf=liq.get('captured_tf') or liq.get('tf')
            evidence_ms={'M15':900000,'H1':3600000,'H4':14400000,
                         'D1':86400000,'W1':604800000}.get(evidence_tf)
            capture_end=native_capture_ts+evidence_ms if evidence_ms else native_capture_ts
            # Native capture timestamps locate the candle OPEN, not the touch.
            # An overlapping native bar must preserve its observed M15 capture
            # after it closes. Only a fully prehistory capture is excluded.
            if capture_end<=m15[0]['t']:
                continue

        first_idx=None
        for i,c in enumerate(m15):
            if c['t'] < confirm_ts:
                continue
            if native_capture_ts is not None and not (native_capture_ts<=c['t']<capture_end):
                continue
            if (is_high and c['h'] > level) or ((not is_high) and c['l'] < level):
                first_idx=i; break
        if first_idx is None:
            continue
        c=m15[first_idx]
        # A partial native bar may hide an earlier crossing. Require coverage
        # since the level became available or since that native bar opened;
        # otherwise a repeated tail crossing cannot prove FIRST capture.
        coverage_start=confirm_ts
        if liq.get('type') in ('SWING_HIGH','SWING_LOW','EQH','EQL'):
            native_ms={'H1':3600000,'H4':14400000,'D1':86400000,'W1':604800000}[liq['tf']]
            week_offset=345600000 if liq['tf']=='W1' else 0
            native_open=((c['t']-week_offset)//native_ms)*native_ms+week_offset
            coverage_start=max(confirm_ts,native_open)
        coverage=[x['t'] for x in m15[:first_idx+1] if x['t']>=coverage_start]
        if (not coverage or coverage[0]!=coverage_start or
                any(b-a!=900000 for a,b in zip(coverage,coverage[1:]))):
            continue
        # Re-evaluate the causal reaction on each CLOSED M15 prefix. Only two
        # adjacent closes strictly on the same side confirm a state. Preserve
        # the first capture; stamp only actual state transitions, not every bar.
        state='UNRESOLVED_REACTION'; reaction_open=None
        for j in range(first_idx+1,len(m15)):
            previous,current=m15[j-1],m15[j]
            if current['t']!=previous['t']+900000:
                continue  # Never combine closes separated by missing evidence.
            above=previous['c']>level and current['c']>level
            below=previous['c']<level and current['c']<level
            next_state=('ACCEPTANCE_CONTINUATION' if (above if is_high else below)
                        else 'REJECTION_RECLAIM' if (below if is_high else above)
                        else None)
            if next_state is not None and next_state!=state:
                state=next_state; reaction_open=current['t']
        reclaimed=state=='REJECTION_RECLAIM'
        accepted=state=='ACCEPTANCE_CONTINUATION'
        rec={'liquidity_tf':liq['tf'],'liquidity_type':liq['type'],'nivel':level,
             'liquidity_origin_ts':liq.get('origin_ts'),'liquidity_confirm_ts':confirm_ts,
             # Compatibility field: availability now comes from M15 evidence,
             # not the future close of the native candle containing the touch.
             'native_capture_confirm_ts':c['t']+900000,
             'capture_confirm_ts':c['t']+900000,'capture_evidence_tf':'M15',
             'capture_confirmation_basis':'CLOSED_M15_CROSS_OF_CONFIRMED_HTF_LEVEL',
             'capture_tf':'M15','first_capture_ts':c['t'],'first_capture_idx':first_idx,
             'extremo':c['h'] if is_high else c['l'],'liquidity_side':'HIGH' if is_high else 'LOW',
             'post_capture_state':state,'first_capture_reclaimed':bool(reclaimed),
             'first_capture_accepted':bool(accepted),'sweep_ts':c['t'],'tf':liq['tf'],
             'confirm_ts':reaction_open,
             'reaction_confirm_ts':reaction_open+900000 if reaction_open is not None else None}
        age=now_ts-c['t']; rec['age_ms']=age
        rec['status']='VALID_FIRST_CAPTURE_NEUTRAL' if state!='UNRESOLVED_REACTION' else 'AWAITING_REACTION'
        candidates.append(rec)
    valid=[x for x in candidates if x.get('status')=='VALID_FIRST_CAPTURE_NEUTRAL']
    if not valid:
        return None, {'levels':levels,'candidates':candidates}
    # Um capture HTF não congela o intraday inteiro. Depois que uma captura
    # posterior H1/H4/D1/W1 já está causalmente confirmada, ela representa um
    # novo evento de liquidez e pode abrir uma nova tese dentro do mesmo range.
    # A hierarquia HTF continua sendo contexto; para a TESE OPERACIONAL escolhemos
    # o evento válido mais recente. O peso do TF desempata capturas simultâneas.
    valid.sort(key=lambda x:(x['sweep_ts'],KAIROS_PRIMARY_LIQUIDITY_PRIORITY.get(x['liquidity_tf'],0)), reverse=True)
    selected=valid[0]
    return selected, {'levels':levels,'setup_levels':setup_levels,'candidates':candidates,
                      'valid_capture_count':len(valid),
                      'selection_rule':'LATEST_VALID_CAPTURE_THEN_HTF_PRIORITY',
                      'selected_capture':{k:selected.get(k) for k in ('liquidity_tf','liquidity_type','nivel','sweep_ts','confirm_ts','post_capture_state')}}


def _kairos_select_htf_poi_location(mapa, m15_candles, now_ts):
    """Última INTERAÇÃO causal com POI HTF: entrada fora->dentro, não último candle dentro."""
    if not m15_candles:
        return None
    candidates=[]
    for tf in ('W1','D1','H4','H1'):
        data=mapa.get(tf) or {}
        zones=list(data.get('zones',[]))+list(data.get('order_blocks',[]))
        for z in zones:
            if z.get('state') not in ('ATIVA','TOCADA','PARCIAL','IFVG'):
                continue
            top=z.get('top'); bottom=z.get('bottom')
            if top is None or bottom is None:
                continue
            born=z.get('flip_ts') or z.get('break_ts') or z.get('created_ts') or z.get('t')
            if born is None:
                continue

            # Um toque é o INÍCIO de uma interação: candle entra na zona vindo de fora.
            # Enquanto os candles seguintes permanecerem dentro/overlap, o touch_ts fica
            # congelado no primeiro candle; assim um BOS/CHoCH posterior não é apagado.
            last_entry=None
            prev_inside=False
            for c in m15_candles:
                if c['t'] < born or c['t'] > now_ts:
                    continue
                inside=(c['h'] >= bottom and c['l'] <= top)
                if inside and not prev_inside:
                    last_entry=c
                prev_inside=inside
            if last_entry:
                candidates.append({'tf':tf,'tipo':z.get('tipo','HTF_POI'),'top':top,'bottom':bottom,
                                   'origin_ts':born,'touch_ts':last_entry['t'],'touch_price':last_entry['c'],
                                   'poi_direction':z.get('direcao'),'source':'HTF_POI_INTERACTION_ENTRY'})
    if not candidates:
        return None
    return max(candidates,key=lambda x:(x['touch_ts'],KAIROS_TF_PESO.get(x['tf'],1)))

print('[KAIROS_FVG_ENTRY] installed=true origin=HTF_FVG_TOUCH structure_sizes=50/5 fvg_reference=LUDO_FVG_LUX_IFVG_EXTENSION', flush=True)


def _kairos_fvg_touch_intent(mapa, m15_candles, m5_candles, now_ts, candles_por_tf=None):
    """FVG is a distinct causal origin; closed Major50 + Internal5 choose direction.

    Reuses native Lux geometry and structure events. A touch is not a sweep.
    Only observed outside->inside M5 transitions after the HTF formation close
    can start a thesis. No implicit historical touch at the data-window edge.
    """
    from kairos_ludo_entry import htf_touch_locations
    m15=[c for c in m15_candles if c['t']+900000 <= now_ts]
    locations=htf_touch_locations(mapa, m15_candles, m5_candles, now_ts, candles_por_tf)
    audit={'origin_kind':'HTF_FVG_TOUCH','touch_candidates':len(locations),
           'verdict':'NO_CONFIRMED_FVG_INTERACTION'}
    if not locations:
        return None,None,None,audit
    locations.sort(key=lambda x:(x['touch_ts'],KAIROS_TF_PESO.get(x['tf'],1)),reverse=True)
    major_events=sorted([x for x in compute_lux_structure_events(m15,50)
                         if x.get('tipo') in ('CHoCH','BOS')],key=lambda x:x['t'])
    internal_events=sorted([x for x in compute_lux_internal_structure(m15,5)
                            if x.get('tipo') in ('CHoCH','BOS')],key=lambda x:x['t'])
    for location in locations:
        touch_close=location['touch_confirm_close_ts']
        for internal in internal_events:
            # The whole confirmation candle must follow the observed touch.
            if internal['t'] < touch_close:
                continue
            major=next((x for x in reversed(major_events) if x['t'] <= internal['t']),None)
            if (major is None or major['t'] < touch_close or
                    major.get('direcao') != internal.get('direcao') or
                    internal.get('direcao') not in ('alta','baixa')):
                continue
            segment=[c for c in m15 if touch_close <= c['t'] <= internal['t']]
            if (not segment or segment[0]['t'] != ((touch_close+899999)//900000)*900000 or
                    any(b['t']-a['t'] != 900000 for a,b in zip(segment,segment[1:]))):
                continue
            direction=internal['direcao']
            index=next((i for i,c in enumerate(m15) if c['t']==internal['t']),None)
            if index is None:
                continue
            # Compatibility anchor for shared POI/refinement timing only.
            # Deliberately has no liquidity side/type/level and is never radar capture.
            anchor={'sweep_ts':location['touch_ts'],'first_capture_ts':location['touch_ts'],
                    'event_confirmation_close_ts':touch_close,
                    'origin_kind':'HTF_FVG_TOUCH',
                    'origin_key':location['tf']+'|'+location['zone_id']}
            intent={'direction':'LONG' if direction=='alta' else 'SHORT',
                    'direcao':direction,'mode':'POI_REACTION',
                    'major_structure':major,'structure':{**internal,'full_idx':index},
                    'momentum_z':None}
            audit.update(verdict='AUTHORIZED_BY_POST_TOUCH_MAJOR_AND_INTERNAL',
                         major_open_ts=major['t'],internal_open_ts=internal['t'])
            return anchor,intent,location,audit
    audit['verdict']='WAITING_POST_TOUCH_MAJOR_AND_INTERNAL'
    return None,None,locations[0],audit


def _kairos_direction_after_first_capture(candles, capture, swing_size=5):
    """Lifecycle causal M15: futuro nunca invalida retroativamente uma autorização passada.

    O swing50 vigente na captura é o estado maior inicial. Depois da captura,
    percorremos eventos em ordem temporal. Um internal5 só confirma se, naquele
    instante, o último swing50 conhecido concorda com a reação esperada.
    Um swing50 contrário posterior invalida somente dali em diante.
    """
    if not candles or not capture:
        return None
    side=capture.get('liquidity_side'); state=capture.get('post_capture_state')
    if side not in ('HIGH','LOW') or state not in ('REJECTION_RECLAIM','ACCEPTANCE_CONTINUATION'):
        return None
    expected=('baixa' if side=='HIGH' else 'alta') if state=='REJECTION_RECLAIM' else ('alta' if side=='HIGH' else 'baixa')
    capture_ts=capture.get('sweep_ts',0)
    reaction_open=capture.get('confirm_ts')

    major_events=sorted([e for e in compute_lux_structure_events(candles,swing_size=50)
                         if e.get('tipo') in ('CHoCH','BOS')],key=lambda e:e.get('t',0))
    major_at_capture=next((e for e in reversed(major_events) if e.get('t',0)<=capture_ts),None)
    if major_at_capture is None:
        capture['thesis_lifecycle']='WAITING_MAJOR_M15_STATE'
        return None

    internal_events=sorted([e for e in compute_lux_internal_structure(candles,swing_size=swing_size)
                            if e.get('tipo') in ('CHoCH','BOS') and e.get('t',0)>capture_ts
                            and (reaction_open is None or e.get('t',0)>=reaction_open)],
                           key=lambda e:e.get('t',0))

    for internal in internal_events:
        if internal.get('direcao') != expected:
            continue
        # Estado maior conhecido EXATAMENTE no instante deste internal.
        active_major=next((m for m in reversed(major_events) if m.get('t',0)<=internal.get('t',0)),None)
        if active_major is None or active_major.get('direcao') != expected:
            continue
        full_idx=next((j for j,x in enumerate(candles) if x.get('t')==internal.get('t')),None)
        if full_idx is None:
            continue
        capture['thesis_lifecycle']='AUTHORIZED_CAUSALLY_BY_ACTIVE_MAJOR_AND_INTERNAL'
        capture['thesis_authorized_ts']=internal.get('t')
        capture['major_state_ts']=active_major.get('t')
        capture['major_state_direction']=active_major.get('direcao')
        capture['major_state_source']=('PREEXISTING_CONFIRMED_STATE' if active_major.get('t',0)<=capture_ts
                                       else 'POST_CAPTURE_UPDATE_BEFORE_INTERNAL')
        return {'direction':'LONG' if expected=='alta' else 'SHORT','direcao':expected,
                'mode':'REVERSAL' if state=='REJECTION_RECLAIM' else 'CONTINUATION',
                'major_structure':active_major,
                'structure':{**internal,'full_idx':full_idx},'momentum_z':None}

    # Diagnóstico do estado no corte atual, sem reescrever o passado.
    latest_major=major_events[-1] if major_events else None
    capture['thesis_lifecycle']=('NO_INTERNAL_CONFIRMED_WHILE_MAJOR_MATCHED'
                                 if latest_major and latest_major.get('direcao')==expected
                                 else 'MAJOR_M15_STATE_CURRENTLY_OPPOSES_REACTION')
    return None

def _kairos_m5_refine_zone(m5_candles, m15_zone, sweep_ts, structure_ts, direction, structure_level=None, structure_origin_ts=None):
    """M5 refina a tese já confirmada no M15; não cria uma segunda tese estrutural.

    Procura POI M5 causal da perna M15 e contido/overlap no POI M15.
    FVG/IFVG usa a própria matemática/lifecycle existente. OB M5 é derivado
    do displacement que culmina na confirmação M15, sem exigir novo BOS M5.
    O reteste continua obrigatório e só pode ocorrer após structure_ts.
    """
    if not m5_candles or not m15_zone:
        return None

    zones=[]
    for z in _kairos_fvg_states(m5_candles):
        created=z.get('created_ts')
        eff=z.get('flip_ts') or created or 0
        if created is None or created < sweep_ts or created > structure_ts:
            continue
        if eff > structure_ts or z.get('direcao') != direction:
            continue
        if z.get('state') not in ('ATIVA','TOCADA','PARCIAL','IFVG'):
            continue
        if z.get('top') is None or z.get('bottom') is None:
            continue
        if z['top'] < m15_zone['bottom'] or z['bottom'] > m15_zone['top']:
            continue
        q=dict(z)
        q['source_tf']='M5'
        q['refinement_basis']='M15_CONFIRMED_LEG_FVG'
        zones.append(q)
    if zones:
        return max(zones,key=lambda z:z.get('flip_ts') or z.get('created_ts') or 0)

    # M15 already authorizes the thesis. Find its first closed M5 displacement
    # and select the Lux parsed extreme over the same broken-pivot interval.
    leg=[(i,c) for i,c in enumerate(m5_candles)
         if sweep_ts <= c.get('t',0) < structure_ts]
    break_m5=None
    if structure_level is not None:
        for _idx,_c in leg:
            _close=_c.get('c')
            if _close is not None and ((_close > structure_level) if direction=='alta' else (_close < structure_level)):
                break_m5=(_idx,_c)
                break
    if break_m5 is None:
        return None
    break_idx,break_candle=break_m5
    # Refinement shares the confirmed M15 pivot and displacement; it does not
    # pretend that the M15 level is an independently confirmed M5 pivot.
    origin=structure_origin_ts
    ob=_kairos_ob_from_break(m5_candles,break_idx,direction,
                            structure={'broken_swing_origin_ts':origin})
    if not ob or ob['top'] < ob['bottom'] or ob['t'] < sweep_ts:
        return None
    if ob['top'] < m15_zone['bottom'] or ob['bottom'] > m15_zone['top']:
        return None
    from kairos_lux_ob import ob_eligible_through_retest
    if not ob_eligible_through_retest(ob,m5_candles,max(structure_ts,ob['break_ts']+300000)):
        return None
    return {**ob,'created_ts':break_candle['t'],'origin_ts':ob['t'],
            'state':'ATIVA','source_tf':'M5','origin_candle':dict(m5_candles[ob['idx']]),
            'causal_break_m5':dict(break_candle),'causal_break_level_m15':structure_level,
            'refinement_basis':'M15_BREAK_LUX_PARSED_EXTREME_M5'}


def _kairos_m5_continuation_zone(m5_candles, m15_candles, authorization_ts, direction, cutoff_ts):
    """New Lux M5 BOS OB under the still-authorized M15 thesis, closed data only.

    A contrary major OR internal M15 break ends continuation eligibility at its
    close. Earlier observed retests remain historical evidence. The OB origin
    and broken M5 pivot must both belong to the post-authorization leg.
    """
    if not authorization_ts or direction not in ('alta', 'baixa') or cutoff_ts is None:
        return None
    m15=[c for c in m15_candles if c['t']+900000 <= cutoff_ts]
    m5=[c for c in m5_candles if c['t']+300000 <= cutoff_ts]
    if not m15 or not m5:
        return None
    streams=[compute_lux_structure_events(m15,50), compute_lux_internal_structure(m15,5)]
    states=[next((x for x in reversed(es) if x['t']+900000 <= authorization_ts),None) for es in streams]
    if any(not s or s['direcao'] != direction for s in states):
        return None
    invalidation=min((x['t']+900000 for es in streams for x in es
                      if x['t']+900000 > authorization_ts and x['direcao'] != direction),default=None)
    boundary=states[1].get('protected_swing_level')
    if boundary is None:
        return None
    # Missing candles cannot prove an uninterrupted thesis or first retest.
    for cs,dur in ((m15,900000),(m5,300000)):
        relevant=[c for c in cs if c['t'] >= authorization_ts]
        if not relevant or relevant[0]['t'] != authorization_ts:
            return None
        if any(b['t']-a['t'] != dur for a,b in zip(relevant,relevant[1:])):
            return None
    from kairos_lux_ob import order_block_states,ob_eligible_through_retest
    internal_events=compute_lux_internal_structure(m5,5)
    native_obs=order_block_states(m5,internal_events,_kairos_ob_from_break,lookback=len(m5))
    candidates=[]
    for event in internal_events:
        ready=event['t']+300000
        if event['tipo'] != 'BOS' or event['direcao'] != direction or ready <= authorization_ts:
            continue
        if invalidation is not None and ready >= invalidation:
            continue
        if (event.get('broken_swing_origin_ts') or 0) < authorization_ts:
            continue
        prefix=m5[:event['index']+1]
        ob=_kairos_ob_from_break(prefix,event['index'],direction,structure=event)
        if not ob or ob['top'] < ob['bottom'] or ob['t'] < authorization_ts:
            continue
        if (direction=='baixa' and ob['top'] > boundary) or (direction=='alta' and ob['bottom'] < boundary):
            continue
        record=next((z for z in native_obs if z['break_ts']==ob['break_ts'] and z['t']==ob['t']),None)
        if record and record.get('removed_ts') is not None:
            ob['capacity_removed_ts']=record['removed_ts']
        if not ob_eligible_through_retest(ob,m5,ready,stream=record):
            continue
        touch=None; dead=False
        for candle in m5[event['index']+1:]:
            if invalidation is not None and candle['t']+300000 >= invalidation:
                break
            from kairos_lux_ob import ob_invalidated
            removed=ob.get('capacity_removed_ts')
            if removed is not None and candle['t']>removed:
                dead=True;break
            invalid=ob_invalidated(ob,candle) or (removed is not None and candle['t']==removed)
            if candle['h'] >= ob['bottom'] and candle['l'] <= ob['top']:
                touch=dict(candle)
                if invalid:
                    touch.update(poi_invalidated_same_bar=True,fill_assumed=False,intrabar_sequence='UNRESOLVED',
                                 poi_removal_basis='LUX_CAPACITY' if removed==candle['t'] else 'LUX_HIGH_LOW')
                break
            if invalid:
                dead=True; break
        if dead or (touch is None and invalidation is not None):
            continue
        candidates.append({**ob,'created_ts':event['t'],'origin_ts':ob['t'],
            'ready_ts':ready,'retest':touch,'state':'ATIVA','source_tf':'M5',
            'refinement_basis':'M15_AUTHORIZED_M5_CONTINUATION_BOS_OB',
            'm15_authorization_ts':authorization_ts,'m15_protected_boundary':boundary,
            'm15_invalidation_close_ts':invalidation,
            'causal_break_m5':dict(m5[event['index']]),'causal_structure_m5':dict(event),
            'origin_candle':dict(m5[ob['idx']])})
    return max(candidates,key=lambda x:x['ready_ts']) if candidates else None


def _kairos_last_causal_m5_sweep(m5_candles, direction, leg_start_ts, confirm_ts):
    """Último sweep M5 causal antes da confirmação M15, sem lookahead.

    Liquidez local = pivot Lux interno size=5 já CONFIRMADO antes do candle do sweep.
    LONG: wick abaixo do LOW confirmado e fecho de volta acima do nível.
    SHORT: wick acima do HIGH confirmado e fecho de volta abaixo do nível.
    O sweep tem de pertencer à perna causal M15 e existir antes do fecho confirmador.
    """
    if not m5_candles or direction not in ('LONG','SHORT'):
        return None, {'motivo':'SEM_DADOS_M5','candidatos':[]}
    dur=INTERVALO_MS_POR_LABEL['5']
    swings=_extrair_swings_lux_algo(m5_candles, swing_size=5)
    wanted='low' if direction=='LONG' else 'high'
    candidates=[]
    for c in m5_candles:
        ts=c.get('t')
        if ts is None or ts < (leg_start_ts or 0) or ts >= confirm_ts:
            continue
        # Um pivot Lux size=5 só é conhecido 5 candles depois da origem.
        known=[x for x in swings if x.get('tipo')==wanted and
               x.get('t') is not None and x['t'] + 5*dur <= ts]
        if not known:
            continue
        # Só níveis ainda à frente do wick/fecho podem ter sido varridos neste candle.
        swept=[]
        for liq in known:
            lv=float(liq['valor'])
            if direction=='LONG':
                ok=c.get('l') is not None and c.get('c') is not None and c['l'] < lv and c['c'] > lv
            else:
                ok=c.get('h') is not None and c.get('c') is not None and c['h'] > lv and c['c'] < lv
            if ok:
                swept.append(liq)
        if not swept:
            continue
        # Cada pool de liquidez só pode ser consumido UMA vez. O primeiro
        # sweep/reclaim válido encerra aquele nível; candles seguintes não podem
        # reciclar a mesma liquidez como novos sweeps.
        liq=(max(swept,key=lambda x:float(x['valor'])) if direction=='LONG'
             else min(swept,key=lambda x:float(x['valor'])))
        key=(wanted,liq['t'],round(float(liq['valor']),10))
        if any(x.get('_liquidity_key')==key for x in candidates):
            continue
        candidates.append({
            'tf':'M5','liquidity_type':'LUX_INTERNAL_SWING_'+wanted.upper(),
            'liquidity_level':float(liq['valor']),'liquidity_origin_ts':liq['t'],
            'liquidity_confirmed_ts':liq['t']+5*dur,
            'sweep_ts':ts,'sweep_extreme':float(c['l'] if direction=='LONG' else c['h']),
            'sweep_candle':dict(c),'reclaimed_on_sweep_close':True,
            '_liquidity_key':key
        })
    if not candidates:
        return None, {'motivo':'SEM_SWEEP_M5_CAUSAL_CONFIRMADO','candidatos':[]}
    selected=max(candidates,key=lambda x:x['sweep_ts'])
    return selected, {'motivo':'OK_LAST_CAUSAL_M5_SWEEP','candidatos':candidates,'selected':selected}


def _kairos_structural_targets(candles_por_tf, now_ts, entry, direction, limit=12):
    """Próxima liquidez estrutural ATIVA do lado do trade, sem score."""
    levels=_kairos_structural_registry(candles_por_tf, now_ts)
    out=[]
    for x in levels:
        if x.get('state')!='ACTIVE':
            continue
        lv=x.get('level')
        if lv is None: continue
        if direction=='LONG' and lv<=entry: continue
        if direction=='SHORT' and lv>=entry: continue
        q=dict(x); q['nivel']=lv; q['tipo']=x.get('type'); q['dist']=abs(lv-entry); q['classe']='LIQUIDEZ_ESTRUTURAL'
        # M15 pode ser alvo/local obstacle, mas TP2 estrutural deve apontar
        # primeiro para H1/H4/D1/W1 quando houver liquidez ativa nessa direção.
        q['primary_target']=x.get('tf') in KAIROS_PRIMARY_SETUP_LIQUIDITY_TFS
        out.append(q)
    # Alvo = liquidez ATIVA mais próxima e relevante na direção do trade.
    # Não força H1/H4/D1/W1 quando M15/EQH/EQL/swing válido estiver antes.
    # Hierarquia HTF continua como contexto; distância causal decide o primeiro alvo.
    out.sort(key=lambda x:(x['dist'],-KAIROS_TF_PESO.get(x.get('tf'),1)))
    return out[:limit]

def _kairos_build_structural_liquidity_telemetry(candles_por_tf, now_ts, signal_result=None):
    """Snapshot paralelo/auditável. Não participa da autorização do trade."""
    structural = []
    for tf in KAIROS_STRUCTURAL_LIQUIDITY_TFS:
        structural.extend(_kairos_lux50_structural_levels(candles_por_tf.get(tf) or [], tf, now_ts))

    refs = _kairos_previous_period_refs(candles_por_tf, now_ts)
    structural.extend(_kairos_previous_period_liquidity(candles_por_tf, now_ts))

    # Lux EQH/EQL and separate 20/20 cluster pools are complementary HTF/M15 layers.
    equal_liquidity = []
    liquidity_pools = []
    for tf in KAIROS_STRUCTURAL_LIQUIDITY_TFS:
        cs = [c for c in (candles_por_tf.get(tf) or []) if c.get('t') is not None and c['t'] <= now_ts]
        if not cs:
            continue
        data = _kairos_liquidity_map_tf(cs, tf)
        for e in data.get('equal_liquidity', []):
            equal_liquidity.append({'tf': tf, **e})
        for pool in data.get('liquidity_pools', []):
            liquidity_pools.append({'tf': tf, **pool})

    overlaps = _kairos_structural_poi_overlaps(structural, candles_por_tf, now_ts)
    result = signal_result or {}
    entry = result.get('entry')
    direction = result.get('direction')
    nearest = None
    if entry is not None and structural:
        wanted = [x for x in structural if (direction == 'LONG' and x['level'] > entry) or (direction == 'SHORT' and x['level'] < entry)]
        if wanted:
            nearest = min(wanted, key=lambda x: abs(x['level'] - entry)).copy()
            nearest['distance_abs'] = abs(nearest['level'] - entry)

    attacked = None
    sweep_level = result.get('sweep_level')
    if sweep_level is not None and structural:
        attacked = min(structural, key=lambda x: abs(x['level'] - sweep_level)).copy()
        attacked['distance_to_existing_sweep'] = abs(attacked['level'] - sweep_level)
        attacked['match_basis'] = 'NEAREST_TO_EXISTING_PAPER_SWEEP'

    return {
        'telemetry_version': 'STRUCTURAL_LIQUIDITY_V2_ACTIVE',
        'asof_ts': now_ts,
        'structural_tfs': list(KAIROS_STRUCTURAL_LIQUIDITY_TFS),
        'structural_liquidity': structural[-160:],
        'previous_periods': {k: refs.get(k) for k in ('PDH', 'PDL', 'PWH', 'PWL', 'PMH', 'PML')},
        'context_refs': {
            'daily_open': refs.get('daily_open'),
            'previous_daily_close': refs.get('previous_daily_close'),
            'weekly_open': refs.get('weekly_open'),
            'previous_weekly_close': refs.get('previous_weekly_close'),
            'monthly_open': refs.get('monthly_open'),
            'previous_monthly_close': refs.get('previous_monthly_close'),
        },
        'equal_liquidity': equal_liquidity[-80:],
        'liquidity_pools': liquidity_pools[-80:],
        'poi_overlaps': overlaps,
        'nearest_structural_liquidity': nearest,
        'attacked_liquidity': attacked,
        'existing_paper_sweep': {
            'tf': result.get('sweep_tf'), 'level': result.get('sweep_level'),
            'extreme': result.get('sweep_extreme'),
        } if result.get('sweep_tf') else None,
        'structure_event': {
            'choch_timestamp': result.get('choch_timestamp'),
            'choch_level': result.get('choch_level'),
            'execution_tf': result.get('execution_tf'),
        },
        'entry_zone': {
            'type': result.get('zone_type'), 'source': result.get('zone_source'),
            'bottom': result.get('zone_bottom'), 'top': result.get('zone_top'),
            'liquidity_inside_zone': result.get('liquidity_inside_zone') or [],
        },
        'non_gating': False,
    }

def _kairos_opposing_zone_obstacles(mapa, entry, direction, target_level=None, limit=8, allowed_tfs=None):
    """FVG/IFVG/OB contrário no caminho até o pool-alvo."""
    obs=[]
    allowed_tfs=set(allowed_tfs) if allowed_tfs else None
    for tf,data in mapa.items():
        if allowed_tfs is not None and tf not in allowed_tfs:
            continue
        candidates=[]
        for z in data.get('zones',[]):
            if z.get('state') in ('ATIVA','TOCADA','PARCIAL','IFVG'):
                candidates.append(z)
        for ob in data.get('order_blocks',[]):
            if ob.get('state')=='ATIVA': candidates.append(ob)
        for z in candidates:
            zd=z.get('direcao')
            if direction=='LONG' and zd!='baixa': continue
            if direction=='SHORT' and zd!='alta': continue
            bottom=z.get('bottom'); top=z.get('top')
            if bottom is None or top is None: continue
            level=bottom if direction=='LONG' else top
            if direction=='LONG':
                if level<=entry or (target_level is not None and level>=target_level): continue
            else:
                if level>=entry or (target_level is not None and level<=target_level): continue
            # O obstáculo precisa existir causalmente no momento da entrada.
            created_ts = z.get('flip_ts') or z.get('break_ts') or z.get('created_ts') or z.get('t')
            if created_ts is not None and z.get('tipo','').startswith('FVG_'):
                created_ts = z.get('created_ts')
            obs.append({'tf':tf,'tipo':z.get('tipo','POI_OPPOSTA'),'nivel':level,'top':top,'bottom':bottom,
                        'peso':KAIROS_TF_PESO.get(tf,1),'dist':abs(level-entry),'classe':'OBSTACULO_POI',
                        'state':z.get('state'),'created_ts':created_ts,
                        'first_touch_ts':z.get('first_touch_ts'),'mitigated_ts':z.get('mitigated_ts'),
                        'invalidated_ts':z.get('invalidated_ts')})
    obs.sort(key=lambda x:(x['dist'],-x['peso']))
    dedup=[]
    for o in obs:
        tol=max(abs(entry)*1e-7,1e-9)
        if any(abs(d['nivel']-o['nivel'])<=tol and d['tipo']==o['tipo'] for d in dedup): continue
        dedup.append(o)
    return dedup[:limit]


def _kairos_zone_contains_liquidity(zone, mapa, max_items=10):
    """Somente pools 2+ toques contam como liquidez dentro da POI."""
    if not zone: return []
    hits=[]
    for tf,data in mapa.items():
        for p in data.get('liquidity_pools',[]):
            if p.get('state')!='ATIVA': continue
            # interseção de zonas, não apenas centro dentro
            if zone['top'] >= p['bottom'] and zone['bottom'] <= p['top']:
                hits.append({'tf':tf,'tipo':p['tipo'],'side':p['side'],'nivel':p['nivel'],
                             'bottom':p['bottom'],'top':p['top'],'toques':p['toques'],
                             'poi_overlaps':p.get('poi_overlaps',[])})
    hits.sort(key=lambda x:(-KAIROS_TF_PESO.get(x['tf'],1),-x.get('toques',0)))
    return hits[:max_items]

def _kairos_select_structural_sl(mapa, exec_tf, exec_candles, context_sweep, structure, retest, direction):
    """SL 1:1 com a mesma matemática Lux/internal que gerou o BOS/CHoCH.

    O próprio evento estrutural carrega o swing protegido que existia no
    instante da quebra. Não reconstruímos pivôs depois, não usamos HTF como
    fallback e não criamos uma segunda matemática para o stop.
    """
    if not exec_candles or not structure or not retest:
        return None, {'motivo':'DADOS_SL_INSUFICIENTES','candidatos':[]}

    entry=float(retest['c'])
    retest_ts=retest['t']
    expected_type='LOW' if direction=='LONG' else 'HIGH'
    base=structure.get('protected_swing_level')
    base_ts=structure.get('protected_swing_origin_ts')
    actual_type=structure.get('protected_swing_type')

    audit=[{
        'tf':exec_tf,
        'classe':'LUX_PROTECTED_SWING_FROM_BREAK',
        'structure_ts':structure.get('t'),
        'structure_type':structure.get('tipo'),
        'broken_level':structure.get('nivel'),
        'protected_type':actual_type,
        'anchor_ts':base_ts,
        'sweep_level':base,
        'sweep_extreme':base,
    }]

    if base is None or base_ts is None or actual_type != expected_type:
        audit[0]['status']='SEM_PROTECTED_SWING_NO_EVENTO'
        return None, {'motivo':'SEM_SWING_PROTEGIDO_EXEC_TF','candidatos':audit}

    base=float(base)
    if (direction=='LONG' and base>=entry) or (direction=='SHORT' and base<=entry):
        audit[0]['status']='LADO_ERRADO'
        return None, {'motivo':'SWING_PROTEGIDO_LADO_ERRADO','candidatos':audit}

    known=[x for x in exec_candles if x['t']<=retest_ts]
    sl=aplicar_buffer_stop_atr(base,'alta' if direction=='LONG' else 'baixa',known)
    audit[0]['sl_buffered']=sl
    if sl is None:
        audit[0]['status']='SEM_SL'
        return None, {'motivo':'SEM_SL_BUFFER','candidatos':audit}

    # Se o swing protegido já foi violado antes da entrada, a tese local morreu.
    posteriores=[x for x in exec_candles if base_ts < x['t'] < retest_ts]
    violation=next((x for x in posteriores if (x['l']<=sl if direction=='LONG' else x['h']>=sl)),None)
    if violation:
        audit[0]['status']='INVALIDADA_ANTES_ENTRY'
        audit[0]['invalidated_ts']=violation['t']
        return None, {'motivo':'SWING_PROTEGIDO_INVALIDADO_ANTES_ENTRY','candidatos':audit}

    audit[0]['status']='VALIDA'
    return {
        'sl':sl,'sl_base':base,'sl_tf':exec_tf,
        'sl_classe':'LUX_PROTECTED_SWING_FROM_BREAK',
        'sl_sweep_ts':base_ts,'sl_sweep_level':base,'sl_sweep_extreme':base
    }, {'motivo':'OK_LUX_SAME_EVENT','candidatos':audit}

def _kairos_select_entry_zone(exec_candles, sweep, structure, mapa):
    """Zona causal sem score: IFVG/FVG/OB ligados ao evento, por ordem temporal."""
    if not structure:
        return None
    direction=sweep['direcao']
    st=structure['t']
    leg_start=structure.get('leg_start_ts') or structure.get('protected_swing_origin_ts')
    if leg_start is None:
        return None
    # O POI causal desta tese não pode existir antes da manipulação/captura
    # que iniciou a cadeia. FVG/IFVG/OB antigos continuam válidos no mapa como
    # contexto/obstáculo, mas não podem autorizar a execução desta nova tese.
    capture_start=sweep.get('sweep_ts') or sweep.get('first_capture_ts')
    if capture_start is not None:
        leg_start=max(leg_start,capture_start)
    zones=[]
    for z in _kairos_fvg_states(exec_candles):
        effective_ts=z.get('flip_ts') or z.get('created_ts') or 0
        if z.get('direcao') != direction:
            continue
        if z.get('state') not in ('ATIVA','TOCADA','PARCIAL','IFVG'):
            continue
        # O POI de entrada tem de NASCER da perna estrutural e existir até o break.
        # A geometria pode começar no candle do sweep, mas nunca antes dele nem depois do MSS/BOS.
        if not (leg_start <= effective_ts <= st):
            continue
        if z.get('created_ts') is not None and z.get('created_ts') < leg_start:
            # IFVG também precisa de FVG-mãe criada dentro da perna causal; não aceitamos
            # inverter uma FVG antiga e chamá-la de POI produzido pelo displacement atual.
            continue
        src=[z.get('source_a'),z.get('source_mid'),z.get('source_c')]
        if not all(isinstance(x,dict) and x.get('t') is not None for x in src):
            continue
        if min(x['t'] for x in src) < leg_start or max(x['t'] for x in src) > st:
            continue
        z2=dict(z); z2['liquidity_inside']=_kairos_zone_contains_liquidity(z2,mapa)
        z2['leg_start_ts']=leg_start; z2['leg_end_ts']=st
        zones.append(z2)

    # PRIORIDADE FECHADA: FVG Lux produzido na perna que efetivamente termina
    # no BOS/CHoCH. Entre FVGs válidos da mesma perna, o mais próximo temporalmente
    # do break tem prioridade. Liquidez dentro da zona desempata, mas não transforma
    # IFVG/OB em prioridade acima do FVG causal da quebra.
    fvg=[z for z in zones if z['tipo'].startswith('FVG_') and (z.get('ludo_fvg') is True or z.get('lux_fvg') is True)]
    if fvg:
        return max(fvg,key=lambda z:(1 if z.get('liquidity_inside') else 0,z.get('created_ts') or 0))
    # IFVG continua elegível somente quando nasceu de FVG-mãe Lux da mesma perna.
    ifvg=[z for z in zones if z['tipo'].startswith('IFVG_') and z.get('mother_fvg_id')]
    if ifvg:
        return max(ifvg,key=lambda z:(1 if z.get('liquidity_inside') else 0,z.get('flip_ts') or z.get('created_ts') or 0))

    # OB é derivado diretamente do break e só entra se não houver FVG/IFVG causal.
    ob=_kairos_ob_from_break(exec_candles, structure.get('full_idx'), direction, structure=structure)
    if ob and ob['top'] >= ob['bottom']:
        from kairos_lux_ob import ob_eligible_through_retest
        streams=_kairos_order_blocks_map(exec_candles,swing_size=5,lookback=len(exec_candles))
        record=next((z for z in streams if z['break_ts']==ob['break_ts'] and z['t']==ob['t']),None)
        if record and record.get('removed_ts') is not None:
            ob['capacity_removed_ts']=record['removed_ts']
        if not ob_eligible_through_retest(ob,exec_candles,ob['break_ts']+900000,stream=record):
            ob=None
    if ob and ob['top'] >= ob['bottom']:
        origin_ts=ob.get('origin_ts') or ob.get('created_ts') or ob.get('t')
        # Lux OB uses the broken-pivot -> break interval, not the latest
        # protected pivot used by FVG selection. Equal extremes can put its
        # legitimate source before that protected pivot (SOL 07/10 07:30).
        ob_leg_start=structure.get('broken_swing_origin_ts')
        if ob_leg_start is None:
            return None
        if capture_start is not None:
            ob_leg_start=max(ob_leg_start,capture_start)
        if origin_ts is None or not (ob_leg_start <= origin_ts <= st):
            return None
        ob['liquidity_inside']=_kairos_zone_contains_liquidity(ob,mapa)
        ob['leg_start_ts']=ob_leg_start; ob['leg_end_ts']=st
        return ob
    return None

def _kairos_shadow_validate_poi(zone, candles, sweep=None, structure=None, tf='M15'):
    """Auditoria paralela FVG/IFVG/OB. NÃO altera autorização do trade.

    Recalcula a origem geométrica/casual do POI selecionado e devolve PASS/FAIL
    com evidência suficiente para reproduzir no gráfico. FVG/IFVG usa a mesma
    regra 3-candles em qualquer TF; IFVG exige FVG-mãe + flip posterior. OB
    exige candle oposto anterior ao break e break posterior ao sweep.
    """
    out={'shadow_only':True,'tf':tf,'pass':False,'reason':None,'tipo':zone.get('tipo') if zone else None}
    if not zone:
        out['reason']='SEM_ZONA'; return out
    typ=str(zone.get('tipo') or '')
    if typ.startswith(('FVG_','IFVG_')):
        a=zone.get('source_a'); b=zone.get('source_mid'); c=zone.get('source_c')
        if not all(isinstance(x,dict) for x in (a,b,c)):
            out['reason']='SEM_CANDLES_ORIGEM_ABC'; return out
        ordered=(a.get('t') is not None and b.get('t') is not None and c.get('t') is not None and a['t'] < b['t'] < c['t'])
        bull_geom=(c.get('l') is not None and a.get('h') is not None and c['l'] > a['h'])
        bear_geom=(c.get('h') is not None and a.get('l') is not None and c['h'] < a['l'])
        mother='FVG_bullish' if bull_geom else ('FVG_bearish' if bear_geom else None)
        bounds_ok=False
        if mother=='FVG_bullish': bounds_ok=abs(float(zone['bottom'])-float(a['h']))<1e-9 and abs(float(zone['top'])-float(c['l']))<1e-9
        elif mother=='FVG_bearish': bounds_ok=abs(float(zone['top'])-float(a['l']))<1e-9 and abs(float(zone['bottom'])-float(c['h']))<1e-9
        created_ok=zone.get('created_ts')==c.get('t')
        causal_ok=True
        if sweep: causal_ok=causal_ok and zone.get('created_ts',0) >= sweep.get('sweep_ts',0)
        if structure: causal_ok=causal_ok and (zone.get('flip_ts') or zone.get('created_ts') or 0) <= structure.get('t',0)
        lux_delta=zone.get('lux_bar_delta_percent'); lux_threshold=zone.get('lux_threshold')
        lux_close_ok=bool((mother=='FVG_bullish' and b.get('c') is not None and a.get('h') is not None and b['c']>a['h']) or
                          (mother=='FVG_bearish' and b.get('c') is not None and a.get('l') is not None and b['c']<a['l']))
        lux_threshold_ok=bool(lux_delta is not None and lux_threshold is not None and
                              ((mother=='FVG_bullish' and lux_delta>lux_threshold) or
                               (mother=='FVG_bearish' and -lux_delta>lux_threshold)))
        out.update({'mother_type':mother,'ordered_abc':ordered,'geometry_ok':bool(mother),'bounds_ok':bounds_ok,
                    'created_ts_ok':created_ok,'causal_window_ok':causal_ok,'source_a':a,'source_mid':b,'source_c':c,
                    'top':zone.get('top'),'bottom':zone.get('bottom'),'created_ts':zone.get('created_ts'),'flip_ts':zone.get('flip_ts'),
                    'lux_fvg':zone.get('lux_fvg'),'lux_bar_delta_percent':lux_delta,'lux_threshold':lux_threshold,
                    'lux_middle_close_ok':lux_close_ok,'lux_threshold_ok':lux_threshold_ok})
        if typ.startswith('IFVG_'):
            flip=zone.get('flip_candle'); fts=zone.get('flip_ts')
            flip_after=bool(isinstance(flip,dict) and fts==flip.get('t') and fts and fts>zone.get('created_ts',0))
            if mother=='FVG_bearish': flip_geom=bool(flip and flip.get('c') is not None and max(flip['o'],flip['c']) > zone['top'] and typ=='IFVG_bullish')
            elif mother=='FVG_bullish': flip_geom=bool(flip and flip.get('c') is not None and min(flip['o'],flip['c']) < zone['bottom'] and typ=='IFVG_bearish')
            else: flip_geom=False
            out.update({'flip_after_creation':flip_after,'flip_geometry_ok':flip_geom,'flip_candle':flip})
            ok=ordered and bool(mother) and bounds_ok and created_ok and causal_ok and flip_after and flip_geom
            out['pass']=bool(ok); out['reason']='OK' if ok else 'IFVG_SEM_CADEIA_MAE_FLIP_CAUSAL_VALIDA'
            return out
        expected='FVG_bullish' if mother=='FVG_bullish' else ('FVG_bearish' if mother=='FVG_bearish' else None)
        ok=ordered and bool(mother) and typ==expected and bounds_ok and created_ok and causal_ok and (zone.get('ludo_fvg') is True or (zone.get('lux_fvg') is True and lux_close_ok and lux_threshold_ok))
        out['pass']=bool(ok); out['reason']='OK' if ok else 'FVG_GEOMETRIA_OU_CAUSALIDADE_INVALIDA'
        return out
    if typ.startswith('OB_'):
        t=zone.get('t'); idx=zone.get('idx'); break_idx=zone.get('break_idx')
        idx_ok=isinstance(idx,int) and 0<=idx<len(candles) and candles[idx].get('t')==t
        break_ok=isinstance(break_idx,int) and 0<=break_idx<len(candles) and idx_ok and idx<break_idx
        direction='alta' if typ=='OB_bullish' else 'baixa'
        candle=candles[idx] if idx_ok else None
        opposite=bool(candle and ((direction=='alta' and candle['c']<candle['o']) or (direction=='baixa' and candle['c']>candle['o'])))
        bounds_ok=bool(candle and abs(float(zone['top'])-float(candle['h']))<1e-9 and abs(float(zone['bottom'])-float(candle['l']))<1e-9)
        causal_ok=True
        if sweep and break_ok: causal_ok=candles[break_idx]['t']>sweep.get('sweep_ts',0)
        if structure and break_ok: causal_ok=causal_ok and candles[break_idx]['t']==structure.get('t')
        expected=_kairos_ob_from_break(candles,break_idx,direction,structure=structure or {'broken_swing_origin_ts':zone.get('broken_swing_origin_ts')}) if break_ok else None
        bounds_ok=bool(expected and expected['idx']==idx and abs(float(zone['top'])-float(expected['top']))<1e-9 and abs(float(zone['bottom'])-float(expected['bottom']))<1e-9)
        ok=idx_ok and break_ok and zone.get('lux_ob') is True and zone['top'] >= zone['bottom'] and bounds_ok and causal_ok
        break_candle=candles[break_idx] if break_ok else None
        out.update({'pass':bool(ok),'reason':'OK' if ok else 'OB_ORIGEM_OU_BREAK_CAUSAL_INVALIDO','origin_candle':candle,
                    'break_candle':break_candle,'idx_ok':idx_ok,'break_ok':break_ok,'lux_extreme_ok':bool(expected and expected['idx']==idx),
                    'bounds_ok':bounds_ok,'causal_ok':causal_ok})
        return out
    out['reason']='TIPO_POI_DESCONHECIDO'; return out


_KAIROS_POI_SHADOW_SEEN = set()
_KAIROS_POI_SHADOW_SEEN_MAX = 5000

def _kairos_shadow_log_poi(pair, zone, audit):
    """Shadow log deduplicado. Nunca altera a decisão do trade."""
    try:
        pair_label = pair or 'NA'
        tf = audit.get('tf')
        tipo = audit.get('tipo')
        bottom, top = zone.get('bottom'), zone.get('top')
        created = zone.get('created_ts') or zone.get('t')
        flip_ts = zone.get('flip_ts')
        key = (pair_label, tf, tipo, created, flip_ts, bottom, top, audit.get('reason'), bool(audit.get('pass')))
        if key in _KAIROS_POI_SHADOW_SEEN:
            return
        if len(_KAIROS_POI_SHADOW_SEEN) >= _KAIROS_POI_SHADOW_SEEN_MAX:
            _KAIROS_POI_SHADOW_SEEN.clear()
        _KAIROS_POI_SHADOW_SEEN.add(key)

        base = (f"[POI_SHADOW_AUDIT] pair={pair_label} tf={tf} tipo={tipo} "
                f"pass={audit.get('pass')} reason={audit.get('reason')} "
                f"zone=[{bottom},{top}] created={created} flip={flip_ts}")

        if str(tipo or '').startswith(('FVG_', 'IFVG_')):
            print(base
                  + f" mother={audit.get('mother_type')}"
                  + f" geometry_ok={audit.get('geometry_ok')}"
                  + f" bounds_ok={audit.get('bounds_ok')}"
                  + f" created_ok={audit.get('created_ts_ok')}"
                  + f" causal_ok={audit.get('causal_window_ok')}"
                  + f" flip_after={audit.get('flip_after_creation')}"
                  + f" flip_geometry_ok={audit.get('flip_geometry_ok')}"
                  + f" A={audit.get('source_a')}"
                  + f" B={audit.get('source_mid')}"
                  + f" C={audit.get('source_c')}"
                  + f" FLIP={audit.get('flip_candle')}")
        elif str(tipo or '').startswith('OB_'):
            print(base
                  + f" origin={audit.get('origin_candle')}"
                  + f" break={audit.get('break_candle')}"
                  + f" idx_ok={audit.get('idx_ok')}"
                  + f" break_ok={audit.get('break_ok')}"
                  + f" lux_extreme_ok={audit.get('lux_extreme_ok')}"
                  + f" bounds_ok={audit.get('bounds_ok')}"
                  + f" causal_ok={audit.get('causal_ok')}")
        else:
            print(base)
    except Exception as exc:
        print(f"[POI_SHADOW_AUDIT_ERR] {exc}")

def _kairos_retest_zone(candles, zone, after_ts, tf=None):
    """First causal touch; same-bar OB deletion is evidence, never a fill."""
    if not zone:
        return None
    zone_ready_ts=zone.get('flip_ts') or zone.get('created_ts') or zone.get('break_ts') or zone.get('t') or 0
    duration=300000 if tf=='5' else 900000
    if str(zone.get('tipo','')).startswith(('FVG_', 'IFVG_')):
        zone_ready_ts+=duration
    elif zone.get('break_ts') is not None:
        zone_ready_ts=max(zone_ready_ts,zone['break_ts']+duration)
    ready_ts=max(after_ts or 0,zone_ready_ts)
    from kairos_lux_ob import ob_invalidated
    is_ob=str(zone.get('tipo','')).startswith('OB_')
    for c in candles:
        start_ts=(zone.get('break_ts') or 0) if is_ob else ready_ts
        if c['t'] < start_ts:
            continue
        removed=zone.get('capacity_removed_ts') if is_ob else None
        if removed is not None and c['t']>removed:
            return None
        invalid=is_ob and (ob_invalidated(zone,c) or (removed is not None and c['t']==removed))
        if c['t']>=ready_ts and c['h'] >= zone['bottom'] and c['l'] <= zone['top']:
            if invalid:
                return dict(c,poi_invalidated_same_bar=True,fill_assumed=False,intrabar_sequence='UNRESOLVED',
                            poi_removal_basis='LUX_CAPACITY' if removed==c['t'] else 'LUX_HIGH_LOW')
            return c
        if invalid:
            return None
    return None


def _kairos_lux_dealing_range(candles, swing_size=50, tf=None):
    """Range estrutural auditável derivado dos pivôs Lux confirmados; EQ=50%.

    Não é gatilho. Serve apenas para localização premium/discount. Usa somente
    pivôs que a matemática Lux já confirmou causalmente.
    """
    swings=_extrair_swings_lux_algo(candles,swing_size=swing_size)
    highs=[x for x in swings if x.get('tipo')=='high']
    lows=[x for x in swings if x.get('tipo')=='low']
    if not highs or not lows:
        return None
    high=highs[-1]; low=lows[-1]
    hi=float(high['valor']); lo=float(low['valor'])
    if hi<=lo:
        return None
    eq=lo+(hi-lo)*0.5; px=float(candles[-1]['c'])
    return {'tf':tf,'high':hi,'low':lo,'equilibrium':eq,
            'location':'EQUILIBRIUM' if abs(px-eq)<1e-12 else ('PREMIUM' if px>eq else 'DISCOUNT'),
            'high_origin_ts':high.get('t'),'low_origin_ts':low.get('t'),
            'swing_size':swing_size,'source':'TF_ISOLATED_LUX_TRAILING_EXTREMES'}



def _kairos_previous_day_dealing_range(candles_por_tf, now_ts):
    """Range do ultimo D1 FECHADO: PDH/PDL + EQ 50% + premium/discount.

    Camada de localizacao apenas. Nao cria direcao, sweep, sinal ou entrada.
    Mantem-se separada do dealing range estrutural Lux50.
    """
    refs=_kairos_previous_period_refs(candles_por_tf, now_ts)
    pdh=refs.get('PDH'); pdl=refs.get('PDL')
    if not pdh or not pdl:
        return None
    hi=float(pdh['level']); lo=float(pdl['level'])
    if hi <= lo:
        return None
    eq=lo+(hi-lo)*0.5
    d1=sorted([x for x in (candles_por_tf.get('D1') or []) if x.get('t') is not None and x['t'] <= now_ts], key=lambda x:x['t'])
    px=None
    if d1:
        px=float(d1[-1]['c'])
    else:
        for tf in ('H1','M15','M5'):
            cs=candles_por_tf.get(tf) or []
            if cs:
                px=float(cs[-1]['c']); break
    loc=None if px is None else ('EQUILIBRIUM' if abs(px-eq)<1e-12 else ('PREMIUM' if px>eq else 'DISCOUNT'))
    return {'high':hi,'low':lo,'equilibrium':eq,'location':loc,
            'period_open_ts':pdh.get('period_open_ts'),
            'confirmed_ts':max(pdh.get('confirmed_ts') or 0,pdl.get('confirmed_ts') or 0),
            'source':'PREVIOUS_CLOSED_D1_RANGE'}


def _kairos_context_bias(candles_por_tf):
    """Narrativa HTF hierárquica; contexto, NUNCA trava de direção.

    MN/W1/D1 descrevem o fluxo macro. H4/H1 descrevem a perna interna.
    Não existe votação: cada TF mantém sua própria leitura. `final` é apenas
    a referência operacional mais próxima disponível (D1 -> W1 -> MN -> H4 -> H1).
    A direção do trade continua vindo da reação pós-liquidez + estrutura M15.
    """
    out={}
    for tf,size in (('MN',50),('W1',50),('D1',50),('H4',50),('H1',50)):
        cs=candles_por_tf.get(tf) or []
        out[tf]=compute_lux_structure_bias(cs,swing_size=min(size,max(5,len(cs)//3))) if len(cs)>=12 else 'neutro'
    final='neutro'
    for tf in ('D1','W1','MN','H4','H1'):
        if out.get(tf) in ('alta','baixa'):
            final=out[tf]; break
    out['macro']={'MN':out.get('MN'),'W1':out.get('W1'),'D1':out.get('D1')}
    out['internal']={'H4':out.get('H4'),'H1':out.get('H1')}
    out['final']=final
    return out



def _kairos_experimental_zone_id(z):
    if not z:
        return None
    return (z.get('tipo'), z.get('created_ts'), z.get('flip_ts'), z.get('bottom'), z.get('top'))

def _kairos_experimental_eligible_entry_zones(exec_candles, sweep, structure, mapa):
    """Experimental mirror of current eligibility rules; branch-only."""
    if not structure:
        return []
    direction=sweep['direcao']; st=structure['t']; zones=[]
    for z in _kairos_fvg_states(exec_candles):
        effective_ts=z.get('flip_ts') or z.get('created_ts') or 0
        if z.get('direcao') != direction: continue
        if z.get('state') not in ('ATIVA','TOCADA','PARCIAL','IFVG'): continue
        if not (sweep['sweep_ts'] <= effective_ts <= st): continue
        if z.get('created_ts') is not None and z.get('created_ts') < sweep['sweep_ts']: continue
        z2=dict(z); z2['liquidity_inside']=_kairos_zone_contains_liquidity(z2,mapa); zones.append(z2)
    ob=_kairos_ob_from_break(exec_candles, structure.get('full_idx'), direction, structure=structure)
    if ob and ob['top'] >= ob['bottom']:
        from kairos_lux_ob import ob_eligible_through_retest
        streams=_kairos_order_blocks_map(exec_candles,swing_size=5,lookback=len(exec_candles))
        record=next((z for z in streams if z['break_ts']==ob['break_ts'] and z['t']==ob['t']),None)
        if record and record.get('removed_ts') is not None:
            ob['capacity_removed_ts']=record['removed_ts']
        if not ob_eligible_through_retest(ob,exec_candles,ob['break_ts']+900000,stream=record):
            ob=None
    if ob and ob['top'] >= ob['bottom']:
        ob['liquidity_inside']=_kairos_zone_contains_liquidity(ob,mapa); zones.append(ob)
    return zones

def _kairos_experimental_apply_poi_policy(current, exec_candles, sweep, structure, mapa, policy, state, audit=None):
    """Branch-only A/B/C lifecycle. Default evaluator never calls this unless policy is explicit."""
    thesis=(sweep.get('sweep_ts'), structure.get('t'), sweep.get('direcao'))
    current_id=_kairos_experimental_zone_id(current)
    if not policy or policy == 'A_CURRENT':
        if audit is not None:
            audit.update({'thesis_id':thesis,'event':'CURRENT','current_id':current_id,'selected_id':current_id,'previous_id':None})
        return current
    if state is None:
        if audit is not None:
            audit.update({'thesis_id':thesis,'event':'NO_STATE','current_id':current_id,'selected_id':current_id,'previous_id':None})
        return current
    eligible=_kairos_experimental_eligible_entry_zones(exec_candles,sweep,structure,mapa)
    by_id={_kairos_experimental_zone_id(z):z for z in eligible}
    prev=state.get(thesis); prev_id=_kairos_experimental_zone_id(prev)
    if prev is None:
        if current: state[thesis]=dict(current)
        if audit is not None:
            audit.update({'thesis_id':thesis,'event':'INIT','current_id':current_id,'selected_id':current_id,'previous_id':None,'eligible_count':len(eligible)})
        return current
    if prev_id in by_id:
        selected=by_id[prev_id]
        if audit is not None:
            audit.update({'thesis_id':thesis,'event':'KEEP','current_id':current_id,'selected_id':prev_id,'previous_id':prev_id,'eligible_count':len(eligible)})
        return selected
    if policy == 'B_FREEZE':
        if audit is not None:
            audit.update({'thesis_id':thesis,'event':'EXPIRED_FREEZE','current_id':current_id,'selected_id':None,'previous_id':prev_id,'eligible_count':len(eligible)})
        return None
    if policy == 'C_LIFECYCLE':
        if current: state[thesis]=dict(current)
        if audit is not None:
            audit.update({'thesis_id':thesis,'event':'REPLACE' if current else 'EXPIRED_NO_REPLACEMENT','current_id':current_id,'selected_id':current_id,'previous_id':prev_id,'eligible_count':len(eligible)})
        return current
    raise ValueError('experimental_poi_policy invalida: '+str(policy))


def avaliar_vortex_decision_layer_v2(m15_ate_agora, m5_ate_agora, d1_ate_agora=None,
                                      candles_por_tf=None, audit_pair=None,
                                      experimental_poi_policy=None, experimental_poi_state=None, liquidity_policy=None, cutoff_ts=None, audit_entries_only=False):
    """KAIROS — liquidity capture OR confirmed HTF FVG touch, M15 authorizes, M5 refines.

    Cadeia autorizadora:
    W1/D1/H4/H1 structural liquidity -> neutral FIRST capture -> rejection/reclaim OR acceptance/continuation -> intention/displacement -> M15 MSS/CHoCH/BOS
    OR W1/D1/H4/H1 FVG touch -> post-touch Major50 break + aligned Internal5.
    Both origins -> causal M15 FVG/IFVG/OB -> optional M5 refinement -> retest
    -> SL behind causal sweep -> nearest active structural liquidity/obstacle TP.

    W1/D1/H4 podem originar a tese principal; H1 pode atuar como estrutura intermediária relevante.\n    M15/M5 executam, refinam e podem servir como alvo/obstáculo local; não autorizam sozinhos o setup. M1 não participa.
    """
    resultado={
        'signal':False,'direction':None,'bias':None,'zone_type':None,'zone_top':None,'zone_bottom':None,'zone_source':None,
        'choch_confirmed':False,'choch_timestamp':None,'choch_level':None,'entry':None,'sl':None,'sl_regra':None,
        'tp':None,'tp_origem':None,'rr':None,'reason':None,'timestamp':m15_ate_agora[-1]['t'] if m15_ate_agora else None,
        'valid':False,'failure_reason':None,'variante':'KAIROS_V2_2_TP1_TP2_CORRIGIDO',
        'setup_type':None,'context_bias':None,'sweep_tf':None,'sweep_level':None,'sweep_extreme':None,
        'liquidity_tf':None,'liquidity_type':None,'capture_tf':None,'first_capture_ts':None,'sweep_confirm_ts':None,
        'execution_tf':None,'refinement_tf':None,'momentum_z':None,'liquidity_inside_zone':[],
        'next_liquidity_targets':[],'target_obstacles':[],'first_liquidity_target':None,'tp_final_liquidez':None,
        'tp1_obstacle':None,'tp1':None,'tp1_origem':None,'tp1_rr':None,'tp2':None,'tp2_origem':None,'tp2_rr':None,'tp_horizon_tfs':[],'tp_horizon_mode':'STRUCTURAL_INTRADAY',
        'mtf_summary':{},'sl_audit':None,'sl_anchor_tf':None,'sl_anchor_class':None,
        'sl_anchor_sweep_ts':None,'sl_anchor_extreme':None,'structural_sweep_audit':None,
        'prealert_limit':None,'prealert_sl':None,'prealert_tp':None,'prealert_rr':None,
        'prealert_tp_origem':None,'prealert_tp1':None,'prealert_tp1_origem':None,'prealert_tp1_rr':None,'prealert_tp2':None,'prealert_tp2_origem':None,'prealert_tp2_rr':None,'prealert_zone_tf':None,
    }
    if not m15_ate_agora or not m5_ate_agora:
        resultado['failure_reason']='CANDLES_INSUFICIENTES'; return resultado
    if candles_por_tf is None:
        candles_por_tf={'D1':d1_ate_agora or [],'M15':m15_ate_agora,'M5':m5_ate_agora}
    else:
        candles_por_tf=dict(candles_por_tf)
        candles_por_tf.setdefault('D1',d1_ate_agora or [])
        candles_por_tf.setdefault('M15',m15_ate_agora)
        candles_por_tf.setdefault('M5',m5_ate_agora)

    now_ts = int(cutoff_ts) if cutoff_ts is not None else max((cs[-1]['t'] for cs in candles_por_tf.values() if cs),default=resultado['timestamp'] or 0)
    mapa=_kairos_build_mtf_map(candles_por_tf)
    # Optional presentation export: reuse the map already calculated above.
    # No detector, authorization or price is changed by this snapshot.
    import os as _context_os
    if _context_os.environ.get('KAIROS_DAILY_BRIEF_ENABLED','false').strip().lower()=='true':
        resultado['context_map_source']={'asof_ts':now_ts,'zones':{
            tf:list((mapa.get(tf) or {}).get('zones') or [])+
               list((mapa.get(tf) or {}).get('order_blocks') or [])
            for tf in ('H4','H1')}}
    contexto=_kairos_context_bias(candles_por_tf)
    resultado['context_bias']=contexto; resultado['bias']=contexto.get('final')
    resultado['dealing_ranges']={}
    resultado['previous_day_range']=_kairos_previous_day_dealing_range(candles_por_tf, now_ts)
    for _tf in ('W1','D1','H4','H1'):
        _cs=candles_por_tf.get(_tf) or []
        _size=50
        if len(_cs) >= _size + 1:
            resultado['dealing_ranges'][_tf]=_kairos_lux_dealing_range(_cs,swing_size=_size,tf=_tf)
    resultado['mtf_summary']={tf:{
        'pivots':len(d.get('pivots',[])),'eq':len(d.get('equal_liquidity',[])),
        'liq_ativas':sum(1 for x in d.get('liquidity_pools',[]) if x.get('state')=='ATIVA'),
        'liquidity_pools':len(d.get('liquidity_pools',[])),'pools_em_poi':sum(1 for x in d.get('liquidity_pools',[]) if x.get('poi_overlaps')),
        'sweeps':len(d.get('sweeps',[])),'sweeps_confirmados':sum(1 for x in d.get('sweeps',[]) if x.get('confirmado_3b')),
        'zones':len(d.get('zones',[])),'order_blocks':len(d.get('order_blocks',[])),'volume':d.get('volume')
    } for tf,d in mapa.items()}

    sweep,sweep_audit=_kairos_select_structural_first_capture_sweep(candles_por_tf,now_ts,liquidity_policy=liquidity_policy)
    resultado['structural_sweep_audit']=sweep_audit
    # Exporta a captura no ponto exato em que o motor a reconhece.
    if sweep:
        resultado['_radar_capture']={
            'liquidity_tf':sweep.get('liquidity_tf'),
            'liquidity_type':sweep.get('liquidity_type'),
            'nivel':sweep.get('nivel'),
            'sweep_ts':sweep.get('first_capture_ts') or sweep.get('sweep_ts'),
            'extremo':sweep.get('extremo'),
        }

    # Two distinct origins converge only AFTER M15 authorization.
    # Existing liquidity authorization has precedence and remains unchanged.
    exec_tf='M15'; exec_candles=candles_por_tf.get('M15') or []
    location=None
    intent=_kairos_direction_after_first_capture(exec_candles,sweep,swing_size=5) if sweep else None
    if intent:
        resultado['authorization_path']='STRUCTURAL_LIQUIDITY_CAPTURE'
        resultado['sweep_tf']=sweep['liquidity_tf']; resultado['liquidity_tf']=sweep['liquidity_tf']
        resultado['liquidity_type']=sweep['liquidity_type']; resultado['capture_tf']='M15'
        resultado['first_capture_ts']=sweep['first_capture_ts']; resultado['sweep_confirm_ts']=sweep.get('confirm_ts')
        resultado['sweep_level']=round(sweep['nivel'],6); resultado['sweep_extreme']=round(sweep['extremo'],6)
    else:
        anchor,fvg_intent,location,fvg_audit=_kairos_fvg_touch_intent(
            mapa,exec_candles,candles_por_tf.get('M5') or [],now_ts,candles_por_tf=candles_por_tf)
        resultado['htf_location']=location
        resultado['fvg_intent_audit']=fvg_audit
        if fvg_intent:
            sweep=anchor; intent=fvg_intent
            resultado['authorization_path']='HTF_FVG_TOUCH'
            resultado['causal_origin']={'kind':'HTF_FVG_TOUCH',**location}
        elif not sweep:
            resultado['authorization_path']='BLOCKED_NO_AUTHORIZED_ORIGIN'
            resultado['failure_reason']=('SEM_INTENCAO_M15_APOS_FVG_HTF' if location else 'SEM_SWEEP_FIRST_CAPTURE')
            return resultado
        else:
            # Preserve original liquidity failure diagnostics when neither path authorizes.
            resultado['authorization_path']='STRUCTURAL_LIQUIDITY_CAPTURE'
            resultado['sweep_tf']=sweep['liquidity_tf']; resultado['liquidity_tf']=sweep['liquidity_tf']
            resultado['liquidity_type']=sweep['liquidity_type']; resultado['capture_tf']='M15'
            resultado['first_capture_ts']=sweep['first_capture_ts']; resultado['sweep_confirm_ts']=sweep.get('confirm_ts')
            resultado['sweep_level']=round(sweep['nivel'],6); resultado['sweep_extreme']=round(sweep['extremo'],6)

    # A cadeia M15 é uma só: a estrutura MAIOR autoriza a intenção e o interno
    # apenas confirma/tima. O POI causal pertence à perna da quebra MAIOR;
    # usar a perna do interno aqui corta fora o displacement que criou o POI.
    if intent and intent.get('major_structure'):
        major=intent['major_structure']
        internal=intent['structure']
        structure={**major,
                   'full_idx':next((j for j,cc in enumerate(exec_candles) if cc.get('t')==major.get('t')),None),
                   'internal_confirmation':internal,
                   'internal_confirmation_ts':internal.get('t')}
        intent['structure']=structure

    resultado['intent_m15_found']=bool(intent)
    if not intent:
        # READ-ONLY: espelha exatamente o gate atual (estado major50 vigente + captura + internal5).
        _side=sweep.get('liquidity_side'); _state=sweep.get('post_capture_state')
        _expected=(('baixa' if _side=='HIGH' else 'alta') if _state=='REJECTION_RECLAIM'
                   else ('alta' if _side=='HIGH' else 'baixa') if _state=='ACCEPTANCE_CONTINUATION' else None)
        _capture_ts=sweep.get('sweep_ts',0)
        _maj_all=sorted([e for e in compute_lux_structure_events(exec_candles,swing_size=50)
                         if e.get('tipo') in ('CHoCH','BOS')],key=lambda e:e.get('t',0))
        _major_at_capture=next((e for e in reversed(_maj_all) if e.get('t',0)<=_capture_ts),None)
        _post_major=[e for e in _maj_all if e.get('t',0)>_capture_ts]
        _first_post=_post_major[0] if _post_major else None
        _active_major=_first_post if _first_post is not None else _major_at_capture
        _ints=compute_lux_internal_structure(exec_candles,swing_size=5)
        _int=None
        if _active_major and _active_major.get('direcao')==_expected:
            for _e in _ints:
                if (_e.get('t',0)<=_capture_ts or
                    (sweep.get('confirm_ts') is not None and _e.get('t',0)<sweep['confirm_ts']) or
                    _e.get('direcao')!=_expected or _e.get('tipo') not in ('CHoCH','BOS')):
                    continue
                _latest_major=next((m for m in reversed(_maj_all) if m.get('t',0)<=_e.get('t',0)),None)
                if _latest_major and _latest_major.get('direcao')==_expected:
                    _int=_e; break
        _verdict=('NO_MAJOR_M15_STATE_AT_CAPTURE' if not _active_major else
                  'MAJOR_M15_STATE_OPPOSES_REACTION' if _active_major.get('direcao')!=_expected else
                  'NO_INTERNAL_CONFIRMATION_WITH_ACTIVE_MAJOR' if not _int else
                  'UNEXPECTED_INTENT_MISS')
        resultado['intent_gate_audit']={
            'capture':{'tf':sweep.get('liquidity_tf'),'type':sweep.get('liquidity_type'),
                       'level':sweep.get('nivel'),'sweep_ts':_capture_ts,
                       'confirm_ts':sweep.get('confirm_ts'),'side':_side,'reaction':_state},
            'expected_direction':_expected,
            'major_state_at_capture':_major_at_capture,
            'first_major_after_capture':_first_post,
            'active_major_state':_active_major,
            'active_major_source':('POST_CAPTURE_UPDATE' if _first_post is not None else
                                   'PREEXISTING_CONFIRMED_STATE' if _major_at_capture is not None else None),
            'active_major_matches_expected':bool(_active_major and _active_major.get('direcao')==_expected),
            'internal_after_capture_same_direction':_int,
            'verdict':_verdict
        }
        resultado['failure_reason']='SEM_INTENCAO_M15_APOS_CAPTURA_ESTRUTURAL'; return resultado
    direction=intent['direction']; structure=intent['structure']
    # A estrutura MAIOR mantém a autorização/estado. O internal confirmado é a
    # quebra executável que produz o POI causal desta tese. Não deixamos o micro
    # escolher a narrativa; apenas ligamos o POI à quebra interna já autorizada.
    internal_structure=structure.get('internal_confirmation') or structure
    if internal_structure.get('full_idx') is None and internal_structure.get('t') is not None:
        internal_structure={**internal_structure,
                            'full_idx':next((j for j,cc in enumerate(exec_candles)
                                             if cc.get('t')==internal_structure.get('t')),None)}
    sweep['direcao']=intent['direcao']
    resultado['direction']=direction; resultado['execution_tf']=exec_tf; resultado['choch_confirmed']=True
    resultado['choch_timestamp']=internal_structure['t']; resultado['choch_level']=round(internal_structure['nivel'],6)
    z=intent.get('momentum_z'); resultado['momentum_z']=round(z,3) if z is not None else None

    ctx=contexto.get('final'); trade_dir=intent['direcao']
    if ctx==trade_dir: resultado['setup_type']='TREND'
    elif intent['mode']=='CONTINUATION': resultado['setup_type']='INTERNAL_CONTINUATION'
    elif ctx in ('alta','baixa'): resultado['setup_type']='PULLBACK_REVERSAL'
    else: resultado['setup_type']='LOCAL'

    zone=_kairos_select_entry_zone(exec_candles,sweep,internal_structure,mapa)
    if experimental_poi_policy:
        lifecycle_audit={}
        zone=_kairos_experimental_apply_poi_policy(zone,exec_candles,sweep,internal_structure,mapa,experimental_poi_policy,experimental_poi_state,lifecycle_audit)
        resultado['experimental_poi_lifecycle']=lifecycle_audit
    if not zone:
        resultado['failure_reason']=f'SEM_FVG_IFVG_OB_{exec_tf}_CAUSAL'; return resultado
    # SHADOW ONLY: prova matemática/causal do POI escolhido. Não bloqueia nem altera sinal.
    try:
        poi_shadow=_kairos_shadow_validate_poi(zone, exec_candles, sweep=sweep, structure=internal_structure, tf=exec_tf)
        resultado['poi_shadow_audit']=poi_shadow
        _kairos_shadow_log_poi(audit_pair, zone, poi_shadow)
    except Exception as _poi_shadow_exc:
        resultado['poi_shadow_audit']={'shadow_only':True,'pass':False,'reason':f'AUDIT_EXCEPTION:{_poi_shadow_exc}'}
    resultado['zone_type']=zone['tipo']; resultado['zone_top']=round(zone['top'],6); resultado['zone_bottom']=round(zone['bottom'],6)
    resultado['zone_source']=f"{zone['tipo']}_{exec_tf}_"+('APOS_FVG_HTF' if sweep.get('origin_kind')=='HTF_FVG_TOUCH' else 'APOS_SWEEP'); resultado['liquidity_inside_zone']=zone.get('liquidity_inside',[])
    # Auditoria causal da zona: não altera seleção/entrada; apenas expõe os candles exatos.
    resultado['zone_created_ts']=zone.get('created_ts')
    resultado['zone_origin_ts']=zone.get('origin_ts')
    resultado['zone_flip_ts']=zone.get('flip_ts')
    resultado['zone_source_a']=zone.get('source_a')
    resultado['zone_source_mid']=zone.get('source_mid')
    resultado['zone_source_c']=zone.get('source_c')
    resultado['zone_flip_candle']=zone.get('flip_candle')
    zone_ts=zone.get('flip_ts') or zone.get('created_ts') or zone.get('t') or structure['t']
    major_confirm_ts=_kairos_candle_close_ts(structure['t'], '15') or structure['t']
    internal=structure.get('internal_confirmation') or {}
    internal_open_ts=internal.get('t')
    internal_confirm_ts=(_kairos_candle_close_ts(internal_open_ts, '15') or internal_open_ts) if internal_open_ts is not None else None
    # A estrutura maior autoriza; a interna confirma/tima. Micro só pode executar
    # quando AMBAS já são conhecidas por candle fechado.
    structure_confirm_ts=max(major_confirm_ts, internal_confirm_ts or major_confirm_ts)
    resultado['m15_major_confirmation_close_ts']=major_confirm_ts
    resultado['m15_internal_confirmation_open_ts']=internal_open_ts
    resultado['m15_internal_confirmation_close_ts']=internal_confirm_ts
    after_ts=max(structure_confirm_ts,zone_ts)

    # M15 maior autorizou e o interno confirmou; M5 só refina a execução da MESMA tese.
    # Nunca volta a decidir direção nem cria tese independente.
    m5=candles_por_tf.get('M5') or []
    # Refine the selected POI's audited native interval; a later protected
    # pivot must not cut off the legitimate Lux OB source on M5 either.
    refinement_start=zone.get('leg_start_ts') or internal_structure.get('leg_start_ts') or sweep['sweep_ts']
    refined=_kairos_m5_refine_zone(m5,zone,refinement_start,structure_confirm_ts,sweep['direcao'],internal_structure.get('nivel'),structure_origin_ts=internal_structure.get('broken_swing_origin_ts'))
    # Entry-only forward/replay: continue the authorized thesis without changing
    # the legacy management engine. Preserve an already retested initial POI.
    if audit_entries_only:
        continuation_authorization=max(structure_confirm_ts,
            sweep.get('event_confirmation_close_ts') or (sweep.get('confirm_ts') or sweep['first_capture_ts'])+900000,
            sweep.get('native_capture_confirm_ts') or 0)
        initial_touch=(_kairos_retest_zone(m5,refined,structure_confirm_ts,tf='5')
                       if refined else None)
        continuation=_kairos_m5_continuation_zone(
            m5,exec_candles,continuation_authorization,sweep['direcao'],
            cutoff_ts if cutoff_ts is not None else (m5[-1]['t']+300000 if m5 else None))
        # If both have retested, preserve the earlier observation, rather than
        # letting a later original-zone touch replace an earlier continuation.
        continuation_first=bool(continuation and continuation.get('retest') and
            initial_touch and continuation['retest']['t'] < initial_touch['t'])
        if continuation and (initial_touch is None or continuation_first):
            refined=continuation
        resultado['m5_continuation_selected']=bool(refined and refined.get('refinement_basis')=='M15_AUTHORIZED_M5_CONTINUATION_BOS_OB')
    resultado['m5_refinement_candidate_found']=bool(refined)
    resultado['m5_refinement_candidate_type']=refined.get('tipo') if refined else None
    resultado['m5_refinement_candidate_top']=round(refined['top'],6) if refined and refined.get('top') is not None else None
    resultado['m5_refinement_candidate_bottom']=round(refined['bottom'],6) if refined and refined.get('bottom') is not None else None
    resultado['m5_refinement_candidate_ts']=(refined.get('flip_ts') or refined.get('created_ts') or refined.get('t')) if refined else None
    retest=None; active_zone=zone; entry_tf=exec_tf
    if audit_entries_only and not refined:
        resultado['failure_reason']='SEM_REFINAMENTO_M5'; return resultado
    if refined:
        rz_ts=refined.get('flip_ts') or refined.get('created_ts') or refined.get('t') or structure['t']
        r5=(refined.get('retest') if refined.get('refinement_basis')=='M15_AUTHORIZED_M5_CONTINUATION_BOS_OB'
            else _kairos_retest_zone(m5,refined,max(structure_confirm_ts,rz_ts),tf='5'))
        resultado['m5_refinement_retest_found']=bool(r5)
        resultado['m5_refinement_retest_after_ts']=max(structure_confirm_ts,rz_ts)
        if r5:
            retest=r5; active_zone=refined; entry_tf='M5'; resultado['refinement_tf']='M5'
            resultado['zone_type']=refined.get('tipo',resultado['zone_type'])
            resultado['zone_top']=round(refined['top'],6); resultado['zone_bottom']=round(refined['bottom'],6)
            resultado['zone_source']=f"{refined.get('tipo','POI')}_M5_"+('CONTINUACAO_M15' if refined.get('ready_ts') else 'REFINO_DENTRO_M15')
    if retest is None and not refined:
        retest=_kairos_retest_zone(exec_candles,zone,after_ts,tf='15')
    # Freeze the prospective execution level BEFORE the retest, independent of SL.
    preview_zone=refined or zone
    preview_tf='M5' if refined else exec_tf
    preview_retest=r5 if refined else retest
    preview_level=float(preview_zone['top'] if direction=='LONG' else preview_zone['bottom'])
    ready_ts=max(structure_confirm_ts,
                 sweep.get('event_confirmation_close_ts') or (sweep.get('confirm_ts') or sweep['first_capture_ts'])+900000,
                 sweep.get('native_capture_confirm_ts') or 0,
                 preview_zone.get('ready_ts') or 0)
    setup_key=repr((sweep.get('liquidity_tf'),sweep.get('liquidity_type'),sweep.get('liquidity_origin_ts'),
                   sweep['first_capture_ts'],internal_structure['t'],direction,preview_tf,
                   preview_zone['bottom'],preview_zone['top']))
    if sweep.get('origin_kind')=='HTF_FVG_TOUCH':
        setup_key+=':HTF_FVG_TOUCH:'+sweep['origin_key']
    if preview_zone.get('refinement_basis')=='M15_AUTHORIZED_M5_CONTINUATION_BOS_OB':
        setup_key+=':CONTINUATION:'+str(preview_zone['ready_ts'])
    resultado['entry_setup']={
        'key':setup_key,'ready_ts':ready_ts,'tf':preview_tf,'direction':direction,
        'level':round(preview_level,6),'bottom':preview_zone['bottom'],'top':preview_zone['top'],
        'zone_type':preview_zone['tipo'],'retest':dict(preview_retest) if preview_retest else None,
        'parent_retest':dict(retest) if refined and not preview_retest and retest else None,
        'capture_tf':sweep.get('liquidity_tf'),'capture_level':sweep.get('nivel'),
        'major_confirm_ts':major_confirm_ts,'internal_confirm_ts':internal_confirm_ts,
        'poi':dict(preview_zone),
        **({'origin_kind':'HTF_FVG_TOUCH','htf_location':dict(location)}
           if sweep.get('origin_kind')=='HTF_FVG_TOUCH' else {}),
    }
    resultado['poi_invalidated_same_bar']=bool(retest and retest.get('poi_invalidated_same_bar'))
    if not retest:
        # PRE-ALERTA: o setup já está armado, mas o preço ainda NÃO retestou a zona.
        # Usa o proximal do refinamento M5 já conhecido. Ainda não houve reteste nem fill.
        pre_limit = preview_level
        resultado['prealert_limit'] = round(pre_limit, 6)
        resultado['prealert_zone_tf'] = preview_tf

        if not audit_entries_only:
            # SL de referência estritamente atrás do sweep estrutural narrativo + buffer ATR,
            # sem permitir que o pré-alerta invente uma âncora local diferente.
            try:
                if intent.get('mode')=='CONTINUATION':
                    seg=[c for c in exec_candles if sweep['sweep_ts'] <= c['t'] <= structure['t']]
                    base=(min(c['l'] for c in seg) if direction=='LONG' else max(c['h'] for c in seg)) if seg else sweep.get('extremo')
                    pre_sl=aplicar_buffer_stop_atr(base, sweep['direcao'], exec_candles)
                else:
                    pre_sl=aplicar_buffer_stop_atr(sweep.get('extremo'), sweep['direcao'], exec_candles)
            except Exception:
                pre_sl = None
            if pre_sl is not None:
                right_side = (pre_sl < pre_limit) if direction == 'LONG' else (pre_sl > pre_limit)
                if right_side:
                    pre_risk = abs(pre_limit - pre_sl)
                    resultado['prealert_sl'] = round(pre_sl, 6)
                    if pre_risk > 0:
                        pre_ts=structure['t']
                        pre_tf_map={tf:[c for c in cs if c.get('t') is not None and c['t'] <= pre_ts] for tf,cs in candles_por_tf.items()}
                        pre_targets = _kairos_structural_targets(
                            pre_tf_map, pre_ts, pre_limit, direction, limit=12
                        )
                        if pre_targets:
                            pre_target = pre_targets[0]
                            pre_obstacles = _kairos_opposing_zone_obstacles(
                                _kairos_build_mtf_map(pre_tf_map), pre_limit, direction,
                                target_level=pre_target['nivel'], limit=8,
                                allowed_tfs=('M15','H1','H4','D1','W1')
                            )
                            # Pré-alerta espelha a gestão causal atual:
                            # +1R é gatilho de BE; o alvo continua sendo liquidez estrutural.
                            pre_sign = 1.0 if direction == 'LONG' else -1.0
                            pre_struct_rr = abs(float(pre_target['nivel']) - pre_limit) / pre_risk
                            resultado['prealert_be_trigger_1r'] = round(pre_limit + pre_sign * pre_risk, 6)
                            resultado['prealert_be_price'] = round(pre_limit, 6)
                            resultado['prealert_target'] = round(float(pre_target['nivel']), 6)
                            resultado['prealert_target_rr'] = round(pre_struct_rr, 3)
                            resultado['prealert_target_origem'] = pre_target.get('type') or pre_target.get('tipo') or 'STRUCTURAL_LIQUIDITY'
                            resultado['prealert_obstacles'] = pre_obstacles or []

        resultado['failure_reason']='AGUARDANDO_RETESTE_ZONA'; return resultado
    entry=(float(active_zone['top']) if direction=='LONG' else float(active_zone['bottom'])) if entry_tf=='M5' else retest['c']; resultado['entry']=round(entry,6); resultado['timestamp']=retest['t']
    resultado['entry_tf']=entry_tf
    resultado['m15_break_candle_open_ts']=structure.get('t')
    resultado['m15_confirmation_ts']=structure_confirm_ts
    resultado['m15_confirmation_close_ts']=structure_confirm_ts
    resultado['m15_confirmation_type']=structure.get('tipo')
    resultado['m15_confirmation_level']=round(structure['nivel'],6) if structure.get('nivel') is not None else None
    resultado['m5_refinement_used']=bool(entry_tf=='M5')
    if entry_tf=='M5':
        resultado['m5_refinement_created_ts']=active_zone.get('created_ts') or active_zone.get('t')
        resultado['m5_refinement_type']=active_zone.get('tipo')
        resultado['m5_refinement_source_a']=active_zone.get('source_a')
        resultado['m5_refinement_source_mid']=active_zone.get('source_mid')
        resultado['m5_refinement_source_c']=active_zone.get('source_c')
        # TELEMETRIA SOMENTE: expõe a genealogia já usada pelo refinamento.
        # Não altera seleção, direção, entry, SL, TP ou qualquer gate.
        resultado['refinement_basis']=active_zone.get('refinement_basis')
        resultado['causal_break_m5']=active_zone.get('causal_break_m5')
        resultado['causal_break_level_m15']=active_zone.get('causal_break_level_m15')
        resultado['m5_refinement_origin_candle']=active_zone.get('origin_candle')

    if audit_entries_only:
        # Read-only replay: expose the chain up to entry, never authorize a trade.
        resultado['entry_audit_only']=True
        resultado['failure_reason']='AUDIT_ENTRY_IDENTIFIED'
        resultado['entry_audit_evidence']={
            **({'origin':dict(resultado['causal_origin'])} if sweep.get('origin_kind')=='HTF_FVG_TOUCH'
               else {'capture':dict(sweep)}), 'intent':dict(intent),
            'm15_zone':dict(zone), 'execution_zone':dict(active_zone),
            'retest':dict(retest),
            'authorization_ts':max(structure_confirm_ts, active_zone.get('flip_ts') or active_zone.get('created_ts') or active_zone.get('t') or structure_confirm_ts),
        }
        return resultado

    # M15 confirma a tese; M5 apenas refina. O SL fica atrás do ÚLTIMO
    # sweep local causal real: um pivot Lux M5 já confirmado foi varrido por wick
    # e reclamado no fecho, dentro da perna que antecede a confirmação M15.
    if entry_tf=='M5':
        local_sweep,sl_audit=_kairos_last_causal_m5_sweep(
            m5,direction,structure.get('leg_start_ts'),structure_confirm_ts)
        if local_sweep:
            # O sweep tem de invalidar a tese se for perdido SEM depender do
            # buffer para atravessar a Entry. LONG exige extremo < Entry;
            # SHORT exige extremo > Entry.
            valid_side=((float(local_sweep['sweep_extreme']) < entry) if direction=='LONG'
                        else (float(local_sweep['sweep_extreme']) > entry))
            if not valid_side:
                valid_candidates=[x for x in sl_audit.get('candidatos',[]) if
                                  ((float(x['sweep_extreme']) < entry) if direction=='LONG'
                                   else (float(x['sweep_extreme']) > entry))]
                local_sweep=max(valid_candidates,key=lambda x:x['sweep_ts']) if valid_candidates else None
                if local_sweep is None:
                    sl_info=None
                    sl_audit['motivo']='SEM_SWEEP_M5_NO_LADO_ESTRUTURAL_DA_ENTRY'
            if local_sweep is not None:
                # IMPORTANT: local_sweep pode ter sido substituído acima pelo último
                # candidato estrutural do lado correto da Entry. Reancora extremo e
                # timestamp no candidato efetivamente escolhido antes de calcular SL
                # e testar invalidação; nunca misturar genealogia de dois sweeps.
                extreme=float(local_sweep['sweep_extreme'])
                extreme_ts=local_sweep['sweep_ts']
                known_to_entry=[c for c in m5 if c.get('t',0)<=retest['t']]
                sl=aplicar_buffer_stop_atr(extreme,'alta' if direction=='LONG' else 'baixa',known_to_entry)
                violation=next((c for c in m5 if extreme_ts < c.get('t',0) < retest['t'] and
                                ((c.get('l') is not None and c['l']<=sl) if direction=='LONG'
                                 else (c.get('h') is not None and c['h']>=sl))),None)
                if violation is None:
                    sl_info={'sl':sl,'sl_tf':'M5','sl_classe':'M5_LAST_CAUSAL_SWEEP',
                             'sl_sweep_ts':extreme_ts,'sl_sweep_extreme':extreme}
                    sl_audit.update({
                        'classe':'M5_LAST_CAUSAL_SWEEP','liquidity_level':local_sweep['liquidity_level'],
                        'liquidity_origin_ts':local_sweep['liquidity_origin_ts'],
                        'liquidity_confirmed_ts':local_sweep['liquidity_confirmed_ts'],
                        'sweep_ts':extreme_ts,'sweep_extreme':extreme,
                        'atr_period':14,'atr_buffer_mult':ATR_BUFFER_MULT,
                        'atr_value':((extreme-sl)/ATR_BUFFER_MULT if direction=='LONG' and ATR_BUFFER_MULT else
                                     (sl-extreme)/ATR_BUFFER_MULT if direction=='SHORT' and ATR_BUFFER_MULT else None),
                        'buffer_abs':abs(float(sl)-float(extreme)),'sl_buffered':sl,
                        'known_to_entry_last_ts':known_to_entry[-1].get('t') if known_to_entry else None})
                else:
                    sl_info=None
                    sl_audit.update({'motivo':'LAST_CAUSAL_M5_SWEEP_INVALIDADO_ANTES_ENTRY',
                                     'invalidated_ts':violation.get('t'),'sl_buffered':sl})
            else:
                sl_info=None
        else:
            sl_info=None
    else:
        sl_info,sl_audit=_kairos_select_structural_sl(mapa,'M15',exec_candles,sweep,structure,retest,direction)
    resultado['sl_audit']=sl_audit
    if not sl_info:
        resultado['failure_reason']='SEM_ANCORA_SL_CAUSAL_VALIDA'; return resultado
    sl=sl_info['sl']; risk=abs(entry-sl)
    if risk<=0:
        resultado['failure_reason']='RISCO_ZERO_SL'; return resultado
    resultado['sl']=round(sl,6)
    resultado['sl_regra']=f"{sl_info.get('sl_classe','STRUCTURAL')}_atr_buffer"
    resultado['sl_anchor_tf']=sl_info.get('sl_tf')
    resultado['sl_anchor_class']=sl_info.get('sl_classe')
    resultado['sl_anchor_sweep_ts']=sl_info.get('sl_sweep_ts')
    resultado['sl_anchor_extreme']=round(sl_info['sl_sweep_extreme'],6) if sl_info.get('sl_sweep_extreme') is not None else None

    # TP = primeira liquidez ATIVA, válida e mais próxima do lado do trade. POI contrário permanece contexto/risco.
    # Congela mapa/targets no timestamp da entrada: nenhum candle posterior ao
    # reteste pode criar, consumir ou mover a liquidez usada como TP.
    entry_ts=retest['t']
    target_tf_map={tf:[c for c in cs if c.get('t') is not None and c['t'] <= entry_ts] for tf,cs in candles_por_tf.items()}
    targets=_kairos_structural_targets(target_tf_map,entry_ts,entry,direction,limit=12)
    for t in targets: t['rr']=round(t['dist']/risk,2) if risk else None
    resultado['next_liquidity_targets']=targets[:8]
    if not targets:
        resultado['failure_reason']='SEM_LIQUIDEZ_ESTRUTURAL_ALVO'; return resultado
    target=targets[0]; resultado['first_liquidity_target']=dict(target); resultado['tp_final_liquidez']=round(target['nivel'],6)

    obstacle_tfs=('M15','H1','H4','D1','W1')
    obstacles=_kairos_opposing_zone_obstacles(_kairos_build_mtf_map(target_tf_map),entry,direction,target_level=target['nivel'],limit=8,allowed_tfs=obstacle_tfs)
    for o in obstacles: o['rr']=round(o['dist']/risk,2) if risk else None
    resultado['target_obstacles']=obstacles
    # Gestão: +1R é somente gatilho de BE; alvo vem da liquidez selecionada acima.
    sign = 1.0 if direction == 'LONG' else -1.0

    # Estado do obstáculo no instante da entrada: o mapa já foi truncado em
    # entry_ts. Não basta a zona existir; distinguimos fresh vs previamente
    # tocada/mitigada para auditoria e exigimos que ela ainda esteja válida.
    active_obstacles=[]
    for o in obstacles:
        created=o.get('created_ts')
        invalidated=o.get('invalidated_ts')
        if created is not None and created > entry_ts:
            continue
        if invalidated is not None and invalidated <= entry_ts:
            continue
        touch=o.get('first_touch_ts')
        raw_state=o.get('state')
        o['entry_state']='FRESH_ACTIVE' if touch is None or touch >= entry_ts else 'MITIGATED_ACTIVE'
        # Gate de risco: zona já tocada/parcialmente mitigada não recebe o mesmo
        # poder de veto de uma POI fresh. Ela continua no mapa/telemetria, mas só
        # FRESH/ATIVA ou IFVG efetivamente flipada podem bloquear o trade.
        # Um POI contrário só é hard-block se estiver À FRENTE da entrada.
        # Se a entrada já abriu além da borda proximal da zona, o preço já está
        # negociando através/para dentro do POI; nesse caso ele vira contexto/TP
        # conservador, não veto automático. Isso evita o falso bloqueio observado
        # no BTC SHORT: entry 85379.3 acima da FVG D1 bullish cujo top era 85066.3.
        proximal = float(o.get('bottom')) if direction=='LONG' else float(o.get('top'))
        ahead_of_entry = (proximal > entry) if direction=='LONG' else (proximal < entry)
        o['ahead_of_entry'] = ahead_of_entry
        # Hierarquia MTF: W1/D1/H4 definem contexto/narrativa; não são
        # paredes binárias para um scalp interno M15/M5. H1/M15 podem vetar a
        # execução quando uma POI oposta fresh/IFVG está realmente à frente.
        # POIs HTF continuam preservadas em target_obstacles_at_entry para
        # contexto, reação, alvo e auditoria.
        execution_block_tf = o.get('tf') in ('H1','M15')
        o['role_at_entry'] = 'EXECUTION_OBSTACLE' if execution_block_tf else 'HTF_CONTEXT'
        # POI/FVG contrario nao decide direcao sozinho. Neste ponto a cadeia
        # causal ja provou sweep -> reaction/intention -> MSS/CHoCH -> displacement
        # -> POI causal -> reteste. Portanto uma zona H1/M15 contraria e fresh
        # continua como RISCO/CONTEXTO, mas nao veta cegamente uma intencao ja
        # confirmada. Hard-block fica reservado a IFVG contrario confirmado
        # (flip estrutural real), que representa mudanca de estado da propria zona.
        o['intention_direction_at_entry'] = direction
        o['causal_intention_confirmed'] = True

        # IFVG nao e parede automatica. No timestamp da entrada, classifica a
        # relacao REAL do preco com a zona usando apenas candles ja fechados.
        # - ACCEPTED_THROUGH: fechou para alem da borda distal na direcao do trade.
        # - REJECTED_AGAINST: tocou a zona e fechou de volta contra o trade.
        # - UNRESOLVED: ainda nao ha prova suficiente; preserva o bloqueio.
        # Isto mantem a IFVG como risco estrutural sem deixar a polaridade decidir
        # a direcao depois de sweep -> intencao -> MSS/CHoCH ja confirmados.
        interaction_state = 'NOT_APPLICABLE'
        interaction_ts = None
        if raw_state == 'IFVG' and execution_block_tf and ahead_of_entry:
            zone_bottom=float(o.get('bottom')); zone_top=float(o.get('top'))
            # Julga a zona no timeframe DELA, nunca no TF de execucao.
            # Ex.: IFVG H1 => somente candles H1 fechados ate a entrada.
            obstacle_tf=o.get('tf')
            obstacle_candles=(target_tf_map.get(obstacle_tf) or [])
            known_obstacle=[cc for cc in obstacle_candles if cc.get('t') is not None and cc['t'] <= entry_ts]
            interaction_state='UNRESOLVED'
            for cc in known_obstacle:
                if direction=='LONG':
                    touched=float(cc['h']) >= zone_bottom
                    accepted=float(cc['c']) > zone_top
                    rejected=touched and float(cc['c']) < zone_bottom
                else:
                    touched=float(cc['l']) <= zone_top
                    accepted=float(cc['c']) < zone_bottom
                    rejected=touched and float(cc['c']) > zone_top
                if accepted:
                    interaction_state='ACCEPTED_THROUGH'; interaction_ts=cc['t']
                elif rejected:
                    interaction_state='REJECTED_AGAINST'; interaction_ts=cc['t']
        o['interaction_state_at_entry']=interaction_state
        o['interaction_state_ts']=interaction_ts
        o['blocks_entry'] = bool(
            execution_block_tf
            and ahead_of_entry
            and raw_state=='IFVG'
            and interaction_state != 'ACCEPTED_THROUGH'
        )
        active_obstacles.append(o)
    resultado['target_obstacles_at_entry']=active_obstacles
    blocking_obstacles=[o for o in active_obstacles if o.get('blocks_entry')]
    resultado['blocking_obstacles_at_entry']=blocking_obstacles
    first_obstacle = blocking_obstacles[0] if blocking_obstacles else None
    if first_obstacle:
        obstacle_level = float(first_obstacle['nivel'])
        obstacle_rr = abs(obstacle_level - entry) / risk
        resultado['tp1_obstacle'] = dict(first_obstacle)
        # Obstáculo é risco/contexto. Não fabrica TP fixo nem invalida sozinho
        # uma cadeia causal já confirmada. O alvo continua estrutural.
        resultado['swing_obstacle_rr']=round(obstacle_rr,2)

    # O alvo é sempre a primeira liquidez estrutural causal conhecida na entrada.
    # RR apenas mede a distância; não cria TP 1R/2R/3R e não veta por threshold fixo.
    structural_rr = abs(float(target['nivel']) - entry) / risk
    # Plano normal: a estrutura escolhe o alvo. RR apenas mede o espaço.
    # Ao atingir +1R, o risco vai para BE; depois o trade segue até a primeira
    # liquidez estrutural causal já conhecida no timestamp da entrada.
    structural_target=float(target['nivel'])
    structural_rr=abs(structural_target-entry)/risk
    resultado['tp1']=round(entry + sign*risk,6)
    resultado['tp1_rr']=1.0
    resultado['tp1_origem']='BE_TRIGGER_1R'
    resultado['tp2']=round(structural_target,6)
    resultado['tp2_rr']=round(structural_rr,2)
    resultado['tp2_origem']=f"LIQUIDEZ_ESTRUTURAL_{target['tf']}_{target['tipo']}"
    resultado['tp']=resultado['tp2']
    resultado['rr']=round(structural_rr,2)
    resultado['tp_origem']=resultado['tp2_origem']
    resultado['be_trigger']=resultado['tp1']
    resultado['be_price']=round(entry,6)
    resultado['trade_mode']='STRUCTURAL_TARGET_BE_1R'
    resultado['structural_target_context']=round(structural_target,6)
    resultado['structural_target_context_origin']=resultado['tp2_origem']

    resultado['signal']=True; resultado['valid']=True
    resultado['reason']=(
        (f"HTF_FVG_TOUCH={location['tf']}:{location['bottom']}-{location['top']}@{location['touch_ts']} -> "
         if sweep.get('origin_kind')=='HTF_FVG_TOUCH' else
         f"LIQ={sweep['liquidity_tf']}:{sweep['liquidity_type']}@{sweep['nivel']} -> FIRST_CAPTURE_M15@{sweep['sweep_ts']} -> ") +
        f"{sweep.get('post_capture_state')} -> INTENT={intent['mode']}:{direction} -> {structure['tipo']}_M15 -> DISPLACEMENT(z={resultado['momentum_z']}) -> "
        f"{resultado['zone_source']} -> RETEST_{entry_tf} -> SL={sl_info.get('sl_classe')} -> {resultado['tp_origem']} RR={resultado['rr']} -> "
        f"SETUP={resultado['setup_type']}"
    )
    return resultado


# ═══════════════════════════════════════════════════════════════════════
# REPLAY — avaliar_vortex_decision_layer_v2 — item aprovado do ticket.
# SOMENTE REPLAY/AUDITORIA, sem deploy, sem alterar produção. Roda o
# pipeline experimental candle a candle, causal, sem lookahead, e
# agrega funil completo + distribuição de R:R + exemplos + MFE/MAE
# causal (reaproveitando _medir_mfe_mae_janela/_agregar_mfe_mae já
# testados). Executa somente a decision layer Paper V2.2 atual.
# ═══════════════════════════════════════════════════════════════════════

KAIROS_DECISION_LAYER_V2_VERSAO = 'KAIROS V2.2 — HTF LIQUIDITY→FIRST CAPTURE→REACTION→DISPLACEMENT→M15 MSS/CHoCH/BOS→CAUSAL FVG/IFVG/OB→RETEST→STRUCTURAL SL→TP1/TP2'


def _kairos_monthly_capture_context(tf_map, now_ts):
    """Previous-month capture evidence only; never a setup authorization."""
    m15=_kairos_candles_fechados_ate(tf_map.get('M15') or [], '15', now_ts)
    by_ts={c['t']:i for i,c in enumerate(m15)}
    out=[]
    for liq in _kairos_previous_period_liquidity(tf_map, now_ts):
        if liq['tf']!='MN' or liq['state']!='CAPTURED':
            continue
        opened=liq['captured_ts']; confirmed=liq['capture_confirm_ts']
        evidence_tf=liq.get('captured_tf')
        # Keep the first available proof for notifications. A subsequently closed
        # overlapping D1 must not replace an already observed M15 with a new key
        # and a later timestamp. The conservative registry remains unchanged.
        if evidence_tf=='D1':
            exact=next((c for c in m15 if c['t']>=liq['confirmed_ts'] and
                        ((c['h']>liq['level']) if liq['type']=='PMH' else (c['l']<liq['level']))),None)
            if exact is not None and exact['t']+900000<confirmed:
                opened=exact['t'];confirmed=opened+900000;evidence_tf='M15'
        if opened is None or confirmed is None or confirmed>now_ts:
            continue
        reaction='UNRESOLVED_REACTION'; reaction_open=None
        i=by_ts.get(opened) if evidence_tf=='M15' else None
        if i is not None and i+1<len(m15) and m15[i+1]['t']==opened+900000:
            c,nxt=m15[i],m15[i+1]; level=liq['level']
            is_high=liq['type']=='PMH'
            reclaimed=(c['c']<level and nxt['c']<level) if is_high else (c['c']>level and nxt['c']>level)
            accepted=(c['c']>level and nxt['c']>level) if is_high else (c['c']<level and nxt['c']<level)
            reaction='REJECTION_RECLAIM' if reclaimed else ('ACCEPTANCE_CONTINUATION' if accepted else 'UNRESOLVED_REACTION')
            if reaction!='UNRESOLVED_REACTION':reaction_open=nxt['t']
        out.append({'liquidity_tf':'MN','liquidity_type':liq['type'],'nivel':liq['level'],
                    'liquidity_origin_ts':liq['origin_ts'],'first_capture_ts':opened,
                    'native_capture_confirm_ts':confirmed,'capture_confirm_ts':confirmed,
                    'capture_evidence_tf':evidence_tf,'context_only':True,
                    'post_capture_state':reaction,'confirm_ts':reaction_open})
    return out


def _kairos_capture_radar_events(result, tf_map, now_ts):
    """Informational HTF capture alert, independent of entry eligibility."""
    candidates = list((result.get('structural_sweep_audit') or {}).get('candidates') or [])
    candidates.extend(_kairos_monthly_capture_context(tf_map,now_ts))
    known = []
    for capture in candidates:
        if capture.get('liquidity_tf') not in ('MN', 'W1', 'D1', 'H4', 'H1'):
            continue
        opened = capture.get('first_capture_ts')
        if opened is None or capture.get('nivel') is None:
            continue
        confirmed = max(opened + 900000, capture.get('native_capture_confirm_ts') or opened + 900000)
        reaction = capture.get('post_capture_state') or 'UNRESOLVED_REACTION'
        if reaction != 'UNRESOLVED_REACTION':
            reaction_open = capture.get('confirm_ts')
            if reaction_open is None:
                continue
            confirmed = max(confirmed, reaction_open + 900000)
        if confirmed <= now_ts:
            known.append((confirmed, capture, reaction))
    events = []
    for confirmed, capture, reaction in known:
        key = repr((capture.get('liquidity_tf'), capture.get('liquidity_type'), capture.get('liquidity_origin_ts'), capture.get('nivel'), capture.get('first_capture_ts'), reaction))
        if capture.get('reaction_confirm_ts') is not None:
            key += ':REACTION:'+str(capture['reaction_confirm_ts'])
        intervals = {'MN':'M','W1':'W','D1':'D','H4':'240','H1':'60'}
        events.append({
            'key': key, 'timestamp': confirmed, 'capture_confirm_ts': capture.get('capture_confirm_ts') or capture['first_capture_ts'] + 900000,
            'context_only':bool(capture.get('context_only')),
            'capture_evidence_tf':capture.get('capture_evidence_tf') or 'M15',
            'liquidity_tf': capture['liquidity_tf'], 'liquidity_type': capture.get('liquidity_type'),
            'level': capture['nivel'], 'capture_open_ts': capture['first_capture_ts'],
            'reaction': reaction,
            'context': {tf: compute_lux_structure_bias(_kairos_candles_fechados_ate(tf_map.get(tf) or [], iv, confirmed), swing_size=50) for tf, iv in intervals.items()},
        })
    return events


def _kairos_apply_entry_phase(state, result, cutoff_ts, start_ts, events):
    """Emit prospective levels once; closed retests are observations, never live fills."""
    setup=result.get('entry_setup')
    if not setup or setup.get('ready_ts') is None or setup['ready_ts']>cutoff_ts:
        return
    key=setup['key']; rec=state.setdefault(key,{'armed':False,'touched':False})
    retest=setup.get('retest')
    def suppress(reason):
        result['post_entry_gate_reason']=result.get('failure_reason')
        result['failure_reason']=reason
        result['valid']=False
    parent=setup.get('parent_retest')
    if parent and parent['t']+900000<=cutoff_ts:
        suppress('M15_RETEST_NOT_M5_EXECUTION')
        return
    if retest:
        duration=300000 if setup['tf']=='M5' else 900000
        opened=retest['t']; closed=opened+duration
        result['retest_open_ts']=opened
        result['retest_confirm_close_ts']=closed
        result['observed_retest_close']=retest.get('c')
        if opened<start_ts:
            suppress('ENTRY_BEFORE_REPLAY_WINDOW');rec['touched']=True;return
        if closed>cutoff_ts:
            suppress('RETEST_NOT_CLOSED');return
        if rec['touched']:
            suppress('ENTRY_ALREADY_OBSERVED');return
        if not rec['armed'] and any((v.get('signal_snapshot') or {}).get('retest_confirm_close_ts')==closed
                                    and (v.get('signal_snapshot') or {}).get('armed_before_retest') is True for v in state.values()):
            rec['touched']=True
            suppress('RETEST_REPLACED_BY_PREARMED_POI_OBSERVATION');return
        rec['touched']=True
        # Never turn a retrospective retest into a fresh execution notification.
        if closed<cutoff_ts:
            suppress('RETEST_ALREADY_PAST_AT_FIRST_OBSERVATION');return
        events.append({**setup,'key':key+':RETEST_OBSERVED','setup_key':key,
                       'phase':'RETEST_OBSERVED','timestamp':closed,
                       'retest_open_ts':opened,'observed_close':retest.get('c'),
                       'armed_before_retest':rec['armed'],
                       'note':'Historical retest level; observed close is separate. No fill assumed.'})
        result['armed_before_retest']=bool(rec['armed'] and rec.get('armed_observed_ts',cutoff_ts+1)<=opened)
        result['armed_alert_delivered_before_retest']=bool(rec.get('armed_alert_delivered_ts') is not None and rec['armed_alert_delivered_ts']<=opened)
        result['fill_assumed']=False
        result['entry_observation_confirmed']=bool(result.get('entry_audit_only') and setup['tf']=='M5')
        return
    if rec['touched'] or rec['armed']:
        return
    rec['armed']=True
    from kairos_setup_tracking import remember_armed
    remember_armed(state,rec,result,setup,cutoff_ts)
    events.append({**setup,**({'selection_change':rec['selection_change']} if rec.get('selection_change') else {}),'key':key+':ARMED','setup_key':key,
                   'phase':'ARMED','timestamp':cutoff_ts,'retest':None,
                   'note':'Prospective proximal level; awaiting retest. Not a filled trade.'})


def _kairos_record_entry_audit(store, result, cutoff_ts, start_ts):
    """Keep first observed entry evidence; stale candidates remain explicitly stale."""
    if not result.get('entry_audit_only'):
        return
    ts=result.get('timestamp')
    key=repr((result.get('direction'),ts,result.get('entry'),result.get('choch_timestamp'),
              result.get('zone_type'),result.get('zone_bottom'),result.get('zone_top')))
    if key in store:
        return
    evidence=result.get('entry_audit_evidence') or {}
    retest=evidence.get('retest') or {}
    auth=evidence.get('authorization_ts')
    major=result.get('m15_major_confirmation_close_ts')
    internal=result.get('m15_internal_confirmation_close_ts')
    checks={
        'entry_not_future': ts is not None and ts<=cutoff_ts,
        'retest_after_authorization': ts is not None and auth is not None and ts>=auth,
        'major_before_internal': major is not None and internal is not None and major<=internal,
        'retest_touches_zone': (retest.get('h') is not None and retest.get('l') is not None and
                               result.get('zone_bottom') is not None and result.get('zone_top') is not None and
                               retest['h']>=result['zone_bottom'] and retest['l']<=result['zone_top']),
    }
    known=[major,internal,result.get('m5_refinement_created_ts'),auth]
    checks['confirmations_known_at_cutoff']=all(t<=cutoff_ts for t in known if t is not None)
    store[key]={
        'key':key,'first_seen_cutoff_ts':cutoff_ts,'evaluations':1,
        'window_status':('ENTRY_BEFORE_WINDOW' if ts is not None and ts<start_ts else
                         'ENTRY_IN_WINDOW' if ts is not None and ts<=cutoff_ts else 'ENTRY_FUTURE_INVALID'),
        'checks':checks,'timing_geometry_pass':all(checks.values()),
        'snapshot':dict(result),
        'note':'Timing/overlap audit only; upstream chain evidence is exported for independent review. No SL, BE, TP or P&L.',
    }


def _kairos_snapshot_freshness(tf_map, cutoff):
    """Each native TF must include its latest fully closed bar, calendar-aware."""
    intervals={'MN':'M','W1':'W','D1':'D','H4':'240','H1':'60','M30':'30','M15':'15','M5':'5','M1':'1'}
    stale={}
    for tf,iv in intervals.items():
        cs=tf_map.get(tf) or []
        if not cs:
            stale[tf]='NO_CLOSED_CANDLES';continue
        last_close=_kairos_candle_close_ts(cs[-1]['t'],iv)
        next_close=_kairos_candle_close_ts(last_close,iv) if last_close is not None else None
        if last_close is None or next_close is None or not (last_close<=cutoff<next_close):
            stale[tf]={'last_close':last_close,'next_close':next_close,'cutoff':cutoff}
    return stale


def _kairos_scan_latest_closed(pair, observed_ts, phase_state):
    """Forward snapshot: one decision evaluation, same native history and closed clock."""
    cutoff=int(observed_ts)//300000*300000
    from kairos_fast_flow_watch import enabled as fast_watch_enabled
    from kairos_unified_flow import mode as unified_mode
    flow_mode = unified_mode()
    fast_cutoff = int(observed_ts) // 60000 * 60000 if fast_watch_enabled() or flow_mode in ('LIVE', 'SHADOW') else cutoff
    symbol=pair.upper().replace('USD','USDT')
    specs={'MN':('M',3650),'W1':('W',901),'D1':('D',261),'H4':('240',121),
           'H1':('60',36),'M30':('30',19),'M15':('15',10),'M5':('5',5),'M1':('1',2)}
    tf_map={}; validation={}; fetch_audit={tf:[] for tf in specs}
    try:
        import inspect
        fetch_params = inspect.signature(_fetch_bybit_klines_historico).parameters
        fetch_supports_audit = ('audit_metrics' in fetch_params or
                                any(p.kind == inspect.Parameter.VAR_KEYWORD for p in fetch_params.values()))
    except (TypeError, ValueError):
        fetch_supports_audit = False
    for tf,(iv,days) in specs.items():
        fetch_cutoff = fast_cutoff if tf == 'M1' else cutoff
        if fetch_supports_audit:
            raw=_fetch_bybit_klines_historico(symbol,iv,days,fim_ts_ms=fetch_cutoff,audit_metrics=fetch_audit[tf])
        else:
            raw=_fetch_bybit_klines_historico(symbol,iv,days,fim_ts_ms=fetch_cutoff)
        clean,validation[tf]=_validar_e_limpar_candles(raw,iv)
        tf_map[tf]=_kairos_candles_fechados_ate(clean,iv,cutoff)
        if tf == 'M1':
            fast_minutes = _kairos_candles_fechados_ate(clean,iv,fast_cutoff)
    candles_audit = {
        tf: {
            'candles_brutos': validation[tf].get('candles_brutos', 0),
            'candles_finais_apos_validacao': validation[tf].get('candles_finais', 0),
            'candles_fechados_ate_cutoff': len(tf_map[tf]),
            'candles_em_formacao_removidos': validation[tf].get('candle_em_formacao_removido', False),
            'duplicados_removidos': validation[tf].get('duplicados_removidos', 0),
            'timestamps_validos': validation[tf].get('timestamps_validos'),
            'gaps': (validation[tf].get('gaps') or {}).get('numero_de_gaps'),
        } for tf in specs
    }
    base_audit = {
        'cutoff_ts': cutoff,
        'validacao_dados': validation,
        'candles_por_tf_audit': candles_audit,
        'fetch_audit_por_tf': fetch_audit,
    }
    if len(tf_map['M15'])<40 or len(tf_map['M5'])<80:
        deficits = {
            'M15': max(0, 40 - len(tf_map['M15'])),
            'M5': max(0, 80 - len(tf_map['M5'])),
        }
        failing = {tf: 'INSUFFICIENT_CLOSED_CANDLES' for tf, deficit in deficits.items() if deficit > 0}
        from kairos_bybit_data import invalidate_pages
        invalidate_pages(symbol, {specs[tf][0] for tf in failing})
        return {
            **base_audit,
            'erro': 'INSUFFICIENT_CLOSED_CANDLES',
            'failure_reason_counts': {tf: 1 for tf in failing},
            'failure_reason_by_tf': failing,
            'candles_deficit_by_tf': {tf: deficits[tf] for tf in failing},
        }
    stale=_kairos_snapshot_freshness(tf_map,cutoff)
    if stale:
        from kairos_bybit_data import invalidate_pages
        invalidate_pages(symbol, {specs[tf][0] for tf in stale})
        failure_by_tf = {
            tf: ('NO_CLOSED_CANDLES' if reason == 'NO_CLOSED_CANDLES'
                 else 'STALE_CLOSED_CANDLES')
            for tf, reason in stale.items()
        }
        return {
            **base_audit,
            'erro': 'STALE_CLOSED_CANDLES',
            'stale_tfs': stale,
            'failure_reason_counts': {tf: 1 for tf in failure_by_tf},
            'failure_reason_by_tf': failure_by_tf,
            'candles_deficit_by_tf': {},
        }
    # Ludo is the sole active live entry path when selected. Never evaluate,
    # resume or fall back to the offline Lux Major/Internal entry phases.
    from kairos_ludo_entry import enabled as ludo_only, snapshot as ludo_snapshot
    if ludo_only():
        import sys
        try:
            result=ludo_snapshot(pair,tf_map,cutoff,sys.modules[__name__])
            result.update(base_audit)
            fast_liquidity = result.pop('_fast_flow_liquidity_levels', [])
            if fast_watch_enabled() or flow_mode in ('LIVE', 'SHADOW'):
                if flow_mode == 'LIVE':
                    result['htf_fvg_structure_events'] = []
                    result['htf_fvg_touch_events'] = []
                fast_map = dict(tf_map, M1=fast_minutes)
                maps = _kairos_build_mtf_map(tf_map)
                if flow_mode in ('LIVE', 'SHADOW'):
                    try:
                        from kairos_unified_flow import build_events, observe
                        levels = [*fast_liquidity, *result.pop('_unified_ludo_levels', [])]
                        events = build_events(maps, fast_map, fast_cutoff, levels)
                        if flow_mode == 'LIVE':
                            result['htf_fvg_structure_events'].extend(events)
                            if os.environ.get('KAIROS_SETUP_EVIDENCE_SHADOW') == 'true':
                                try:
                                    observe(pair, events, fast_cutoff, candles=fast_map)
                                except Exception as audit_exc:
                                    print(f'[KAIROS_SETUP_EVIDENCE_SHADOW] pair={pair} error={type(audit_exc).__name__}', flush=True)
                        else:
                            observe(pair, events, fast_cutoff, candles=fast_map)
                    except Exception as exc:
                        print(f'[KAIROS_UNIFIED_FLOW] pair={pair} error={type(exc).__name__}', flush=True)
                if fast_watch_enabled() and flow_mode != 'LIVE':
                    try:
                        from kairos_fast_flow_watch import build_events as legacy_fast_events
                        result['htf_fvg_structure_events'].extend(legacy_fast_events(maps, fast_map, fast_cutoff, fast_liquidity))
                        result['_fast_chart_candles'] = {tf: fast_map[tf][-280:] for tf in ('M1', 'M5')}
                    except Exception as fast_exc:
                        print(f'[KAIROS_FAST_FLOW] pair={pair} error={type(fast_exc).__name__}',flush=True)
            return result
        except Exception as ludo_exc:
            print(f'[KAIROS_ENTRY_MODEL] provider error pair={pair}: {type(ludo_exc).__name__}',flush=True)
            return {**base_audit,'pair':pair,'entry_structure_model':'LUDO',
                    'erro':'LUDO_ENTRY_PROVIDER_UNAVAILABLE','sinais_unicos_completos':[],
                    'entry_phase_events':[],'pending_setup_keys':[]}
    r=avaliar_vortex_decision_layer_v2(
        tf_map['M15'],tf_map['M5'],tf_map['D1'],candles_por_tf=tf_map,
        audit_pair=pair,experimental_poi_policy='A_CURRENT',experimental_poi_state={},cutoff_ts=cutoff,
        audit_entries_only=True)
    # Additive Ludo structure observer: never replaces r or feeds entry phases.
    # It shares the existing native candles and capture evidence; no new fetches.
    try:
        from kairos_ludo_structure import record_shadow
        record_shadow(pair, tf_map, cutoff, r)
    except Exception as shadow_exc:
        print(f"[KAIROS_LUDO_SHADOW] error pair={pair} cutoff={cutoff}: {shadow_exc}", flush=True)
    events=[]
    # Observe frozen prospective levels before recomputing the current selection.
    from kairos_setup_tracking import observe_armed
    import sys
    observe_armed(phase_state,r,tf_map['M5'],cutoff,sys.modules[__name__])
    _kairos_apply_entry_phase(phase_state,r,cutoff,cutoff-900000,events)
    setup=r.get('entry_setup') or {}
    rec=phase_state.get(setup.get('key')) or {}
    pending=bool(setup and not setup.get('retest') and not setup.get('parent_retest')
                 and setup['ready_ts']<=cutoff and not rec.get('touched'))
    for event in events:
        if event['phase']=='ARMED':
            event['timestamp']=int(observed_ts)
            rec['armed_observed_ts']=int(observed_ts)
            rec['armed_event']=dict(event)
    if pending and rec.get('armed_event') and not any(e['phase']=='ARMED' for e in events):
        events.append(dict(rec['armed_event']))
    if r.get('entry_observation_confirmed') and rec:
        rec['signal_snapshot']=dict(r)
    signals=[value['signal_snapshot'] for value in phase_state.values() if value.get('signal_snapshot')]
    daily_brief = None
    try:
        from kairos_daily_delivery import scan_report
        daily_brief = scan_report(pair, tf_map, cutoff, sys.modules[__name__], r)
    except Exception as daily_exc:
        print(f'[KAIROS_DAILY_BRIEF] report error pair={pair}: {type(daily_exc).__name__}', flush=True)

    # Independent per-capture observation/outbox, opt-in; never feeds r or phases.
    try:
        from kairos_capture_chains import scan as scan_capture_chains
        scan_capture_chains(pair, tf_map, cutoff, r, sys.modules[__name__])
    except Exception as chain_exc:
        print(f'[KAIROS_CAPTURE_CHAIN] scan error pair={pair}: {type(chain_exc).__name__}', flush=True)

    return {'pair':pair,'scan_mode':'LATEST_CLOSED_SNAPSHOT','evaluations':1,
            'daily_brief':daily_brief,
            'cutoff_ts':cutoff,'validacao_dados':validation,
            'sinais_unicos_completos':signals,
            'radar_captures':_kairos_capture_radar_events(r,tf_map,cutoff),
            'entry_phase_events':events,'entry_setup_states':phase_state,
            'pending_setup_keys':[setup['key']] if pending else [],
            'distribuicao_motivos_todos_ciclos':{r.get('failure_reason') or 'SINAL_VALIDO':1}}


def replay_vortex_decision_layer_v2(pair, dias_historico=7, janelas_mfe_mae=JANELAS_MFE_MAE_PADRAO, fim_ts_ms=None, experimental_poi_policy=None, liquidity_policy=None, audit_entries_only=False):
    """
    Replay causal completo do KAIROS V2.2 (HTF liquidity→FIRST CAPTURE→
    reaction/displacement→M15 MSS/CHoCH/BOS→causal FVG/IFVG/OB→retest→ENTRY→SL→TP1/TP2). Mesma metodologia já aprovada (fetch único por
    timeframe, truncamento causal m15/d1 pelo mesmo ts_corte do ciclo
    M5). Deduplica sinais válidos por (choch_timestamp, direction,
    zone_type) — o mesmo sinal permanece "válido" em vários ciclos
    consecutivos até ser invalidado; reportamos tanto o total bruto de
    avaliações quanto os sinais únicos.

    fim_ts_ms — PARÂMETRO OPCIONAL, ADITIVO (default None = janela
    rolante a partir de "agora", comportamento idêntico ao das
    execuções anteriores). Quando fornecido, ancora o fim da janela
    histórica nesse timestamp fixo (ms) — a janela [inicio, fim] fica
    reproduzível, não desloca com o tempo real entre execuções. Se não
    for passado explicitamente, esta função fixa "agora" no início da
    chamada (int(time.time()*1000)) e registra esse valor no
    resultado, pra permitir reprodução exata numa chamada futura.
    """
    if fim_ts_ms is None:
        fim_ts_ms = int(time.time() * 1000)

    symbol_map = {
        'BTCUSD': 'BTCUSDT', 'ETHUSD': 'ETHUSDT', 'SOLUSD': 'SOLUSDT', 'XRPUSD': 'XRPUSDT',
        'LINKUSD': 'LINKUSDT', 'ADAUSD': 'ADAUSDT', 'AVAXUSD': 'AVAXUSDT', 'BNBUSD': 'BNBUSDT',
        'AAVEUSD': 'AAVEUSDT', 'NEARUSD': 'NEARUSDT', 'PENDLEUSD': 'PENDLEUSDT', 'INJUSD': 'INJUSDT',
        'ONDOUSD': 'ONDOUSDT',
    }
    symbol = symbol_map.get(pair.upper(), pair.upper().replace('USD', 'USDT'))

    # REPLAY V2.2 ATUAL: mesmos TFs e mesma decision layer do Paper/Forward.
    # Mantemos pre-historia suficiente para formar swings/ATR/POIs antes do inicio
    # da janela auditada; somente os ts_corte dentro [inicio,fim] viram ciclos.
    mn_bruto  = _fetch_bybit_klines_historico(symbol, 'M',  3650, fim_ts_ms=fim_ts_ms)
    w1_bruto  = _fetch_bybit_klines_historico(symbol, 'W',   dias_historico + 900, fim_ts_ms=fim_ts_ms)
    d1_bruto  = _fetch_bybit_klines_historico(symbol, 'D',   dias_historico + 260, fim_ts_ms=fim_ts_ms)
    h4_bruto  = _fetch_bybit_klines_historico(symbol, '240', dias_historico + 120, fim_ts_ms=fim_ts_ms)
    h1_bruto  = _fetch_bybit_klines_historico(symbol, '60',  dias_historico + 35, fim_ts_ms=fim_ts_ms)
    m30_bruto = _fetch_bybit_klines_historico(symbol, '30',  dias_historico + 18, fim_ts_ms=fim_ts_ms)
    m15_bruto = _fetch_bybit_klines_historico(symbol, '15',  dias_historico + 9, fim_ts_ms=fim_ts_ms)
    m5_bruto  = _fetch_bybit_klines_historico(symbol, '5',   dias_historico + 4, fim_ts_ms=fim_ts_ms)
    m1_bruto  = _fetch_bybit_klines_historico(symbol, '1',   dias_historico + 1, fim_ts_ms=fim_ts_ms)

    mn, val_mn   = _validar_e_limpar_candles(mn_bruto, 'M')
    w1, val_w1   = _validar_e_limpar_candles(w1_bruto, 'W')
    d1, val_d1   = _validar_e_limpar_candles(d1_bruto, 'D')
    h4, val_h4   = _validar_e_limpar_candles(h4_bruto, '240')
    h1, val_h1   = _validar_e_limpar_candles(h1_bruto, '60')
    m30, val_m30 = _validar_e_limpar_candles(m30_bruto, '30')
    m15, val_m15 = _validar_e_limpar_candles(m15_bruto, '15')
    m5, val_m5   = _validar_e_limpar_candles(m5_bruto, '5')
    m1, val_m1   = _validar_e_limpar_candles(m1_bruto, '1')

    inicio_ts_ms = fim_ts_ms - dias_historico * 86400000

    MIN_M5_IDX = 60
    if len(m15) < 40 or len(m5) < MIN_M5_IDX + 20:
        return {'erro': f'dados insuficientes pra {pair} (M15={len(m15)}, M5={len(m5)})',
                'validacao_m15': val_m15, 'validacao_m5': val_m5}

    funil = {
        'total_ciclos_avaliados': 0, 'bias_ok': 0, 'zona_encontrada': 0,
        'zona_tipo_fvg': 0, 'zona_tipo_ifvg': 0, 'zona_tipo_ob': 0,
        'choch_confirmado': 0, 'choch_invalidado_antes_gatilho': 0,
        'sl_ok': 0, 'tp_ok': 0, 'sinais_validos_brutos': 0,
    }
    distribuicao_motivos = {}
    sinais_completos_brutos = []
    radar_captures = {}
    entry_audit_candidates = {}
    entry_phase_state = {}
    entry_phase_events = []
    pending_setup_keys = []
    experimental_obstacle_blocks = [] if experimental_poi_policy else None
    experimental_poi_state = {} if experimental_poi_policy else None
    experimental_poi_audit = [] if experimental_poi_policy else None
    experimental_sl_failures = [] if experimental_poi_policy else None
    experimental_retest_wait_audit = [] if experimental_poi_policy else None
    experimental_intent_gate_audit = [] if experimental_poi_policy else None

    _kairos_v7_armed=None
    _kairos_v7_consumed=set()
    _kairos_v7_signals=set()

    for i in range(MIN_M5_IDX, len(m5)):
        # Avaliamos o estado imediatamente APÓS o fecho deste M5.
        ts_corte = m5[i]['t'] + INTERVALO_MS_POR_LABEL['5']
        if ts_corte < inicio_ts_ms or ts_corte > fim_ts_ms:
            continue
        m5_ate_agora = _kairos_candles_fechados_ate(m5, '5', ts_corte)
        m15_ate_agora = _kairos_candles_fechados_ate(m15, '15', ts_corte)
        d1_ate_agora = _kairos_candles_fechados_ate(d1, 'D', ts_corte)
        if len(m15_ate_agora) < 30:
            continue

        funil['total_ciclos_avaliados'] += 1
        tf_map = {
            'MN': _kairos_candles_fechados_ate(mn, 'M', ts_corte),
            'W1': _kairos_candles_fechados_ate(w1, 'W', ts_corte),
            'D1': d1_ate_agora,
            'H4': _kairos_candles_fechados_ate(h4, '240', ts_corte),
            'H1': _kairos_candles_fechados_ate(h1, '60', ts_corte),
            'M30': _kairos_candles_fechados_ate(m30, '30', ts_corte),
            'M15': m15_ate_agora,
            'M5': m5_ate_agora,
            'M1': _kairos_candles_fechados_ate(m1, '1', ts_corte),
        }
        try:
            r = avaliar_vortex_decision_layer_v2(
                m15_ate_agora, m5_ate_agora, d1_ate_agora, candles_por_tf=tf_map,
                audit_pair=pair,
                experimental_poi_policy=experimental_poi_policy,
                experimental_poi_state=experimental_poi_state,
                liquidity_policy=liquidity_policy, cutoff_ts=ts_corte, audit_entries_only=audit_entries_only
            )

            _cap=r.get('_radar_capture') or {}
            _cap_tf=_cap.get('liquidity_tf')
            _cap_ts=_cap.get('sweep_ts')
            if _kairos_v7_armed is None and _cap_tf in ('W1','D1','H4','H1') and _cap_ts is not None:
                _key=(_cap_tf,_cap.get('liquidity_type'),_cap.get('nivel'),_cap_ts)
                if _key not in _kairos_v7_consumed:
                    _kairos_v7_armed=dict(_cap)
                    _kairos_v7_armed['_radar_key']=_key
                    print(f"[KAIROS_SWEEP_ARMED] pair={pair} htf={_cap_tf} type={_cap.get('liquidity_type')} level={_cap.get('nivel')} sweep_ts={_cap_ts} extreme={_cap.get('extremo')}",flush=True)

            if _kairos_v7_armed is not None:
                _st=_kairos_v7_armed['sweep_ts']
                _m15=_kairos_radar_first_closed_choch(tf_map.get('M15') or [],_st,50,'15')
                _m5=_kairos_radar_first_closed_choch(tf_map.get('M5') or [],_st,5,'5')
                _available=[x for x in (_m15,_m5) if x and x['close_ts']<=ts_corte]
                _choch=min(_available,key=lambda x:x['close_ts']) if _available else None
                if _choch:
                    _a=_kairos_v7_armed
                    _sig=(_a['_radar_key'],_choch['tf'],_choch['close_ts'],_choch['direction'])
                    if _sig not in _kairos_v7_signals:
                        _kairos_v7_signals.add(_sig)
                        print(f"[KAIROS_STRUCTURAL_RADAR_SIGNAL] pair={pair} direction={_choch['direction']} htf={_a.get('liquidity_tf')} liquidity_type={_a.get('liquidity_type')} liquidity_level={_a.get('nivel')} sweep_ts={_a.get('sweep_ts')} structure_tf={_choch['tf']} structure_type=CHoCH structure_level={_choch['level']} structure_close_ts={_choch['close_ts']}",flush=True)
                    _kairos_v7_consumed.add(_a['_radar_key'])
                    _kairos_v7_armed=None
        except Exception as e:
            distribuicao_motivos[f'EXCECAO: {e}'] = distribuicao_motivos.get(f'EXCECAO: {e}', 0) + 1
            continue

        _kairos_record_entry_audit(entry_audit_candidates, r, ts_corte, inicio_ts_ms)
        _kairos_apply_entry_phase(entry_phase_state, r, ts_corte, inicio_ts_ms, entry_phase_events)
        pending=r.get('entry_setup') or {}
        pending_setup_keys=([pending['key']] if pending and not pending.get('retest')
                            and not pending.get('parent_retest') and pending['ready_ts']<=ts_corte
                            and not entry_phase_state.get(pending['key'],{}).get('touched') else [])

        for radar_event in _kairos_capture_radar_events(r, tf_map, ts_corte):
            radar_captures.setdefault(radar_event['key'], radar_event)

        if r['bias'] in ('alta', 'baixa'):
            funil['bias_ok'] += 1
        if r['zone_top'] is not None:
            funil['zona_encontrada'] += 1
            zt=str(r['zone_type'] or '')
            if zt.startswith('FVG_'):
                funil['zona_tipo_fvg'] += 1
            elif zt.startswith('IFVG_'):
                funil['zona_tipo_ifvg'] += 1
            elif zt.startswith('OB_'):
                funil['zona_tipo_ob'] += 1
        if r['choch_confirmed']:
            funil['choch_confirmado'] += 1
        if r['failure_reason'] == 'CHOCH_INVALIDADO_ANTES_DO_GATILHO':
            funil['choch_invalidado_antes_gatilho'] += 1
        if r['sl'] is not None:
            funil['sl_ok'] += 1
        if r['tp'] is not None:
            funil['tp_ok'] += 1

        motivo_chave = 'SINAL_VALIDO' if r['valid'] else (r['failure_reason'] or 'MOTIVO_DESCONHECIDO')
        distribuicao_motivos[motivo_chave] = distribuicao_motivos.get(motivo_chave, 0) + 1
        if experimental_poi_audit is not None and r.get('experimental_poi_lifecycle'):
            a=dict(r['experimental_poi_lifecycle'])
            a.update({'ts_corte':ts_corte,'failure_reason':r.get('failure_reason'),'zone_type':r.get('zone_type'),
                      'zone_created_ts':r.get('zone_created_ts'),'zone_bottom':r.get('zone_bottom'),'zone_top':r.get('zone_top')})
            experimental_poi_audit.append(a)
        if experimental_intent_gate_audit is not None and r.get('failure_reason')=='SEM_INTENCAO_M15_APOS_CAPTURA_ESTRUTURAL' and r.get('intent_gate_audit'):
            experimental_intent_gate_audit.append({'ts_corte':ts_corte, **r['intent_gate_audit']})
        if experimental_retest_wait_audit is not None and r.get('failure_reason')=='AGUARDANDO_RETESTE_ZONA':
            # AUDITORIA READ-ONLY independente do helper de reteste:
            # usa diretamente os M5 brutos já fechados neste ts_corte e testa
            # interseção geométrica high>=bottom && low<=top somente após autorização.
            zbot=r.get('zone_bottom'); ztop=r.get('zone_top')
            auth_ts=max(x for x in [r.get('m15_major_confirmation_close_ts'),
                                    r.get('m15_internal_confirmation_close_ts'),
                                    r.get('zone_created_ts'), r.get('zone_flip_ts')] if x is not None)
            raw_after=[c for c in m5_ate_agora if c.get('t') is not None and c['t'] >= auth_ts]
            raw_touches=[]
            if zbot is not None and ztop is not None:
                raw_touches=[{'t':c['t'],'o':c['o'],'h':c['h'],'l':c['l'],'c':c['c']}
                             for c in raw_after
                             if float(c['h']) >= float(zbot) and float(c['l']) <= float(ztop)]
            experimental_retest_wait_audit.append({
                'ts_corte':ts_corte,'direction':r.get('direction'),
                'zone_type':r.get('zone_type'),'zone_bottom':zbot,'zone_top':ztop,
                'zone_created_ts':r.get('zone_created_ts'),'zone_flip_ts':r.get('zone_flip_ts'),
                'major_confirm_close_ts':r.get('m15_major_confirmation_close_ts'),
                'internal_confirm_close_ts':r.get('m15_internal_confirmation_close_ts'),
                'authorization_ts':auth_ts,'m5_closed_after_authorization':len(raw_after),
                'raw_touch_found':bool(raw_touches),'raw_touch_count':len(raw_touches),
                'first_raw_touch':raw_touches[0] if raw_touches else None,
                'engine_retest_found':bool(r.get('m5_refinement_retest_found')),
                'verdict':('BUG_ENGINE_MISSED_RAW_TOUCH' if raw_touches else 'CORRECT_NO_RAW_TOUCH_YET')
            })
        if experimental_sl_failures is not None and r.get('failure_reason')=='SEM_ANCORA_SL_CAUSAL_VALIDA':
            experimental_sl_failures.append({
                'ts_corte':ts_corte,'direction':r.get('direction'),'entry':r.get('entry'),'entry_ts':r.get('timestamp'),
                'entry_tf':r.get('entry_tf'),'zone_type':r.get('zone_type'),'zone_bottom':r.get('zone_bottom'),'zone_top':r.get('zone_top'),
                'first_capture_ts':r.get('first_capture_ts'),'liquidity_tf':r.get('liquidity_tf'),'liquidity_type':r.get('liquidity_type'),
                'sweep_level':r.get('sweep_level'),'sweep_extreme':r.get('sweep_extreme'),
                'm15_confirmation_ts':r.get('m15_confirmation_ts'),'m15_confirmation_level':r.get('m15_confirmation_level'),
                'refinement_basis':r.get('refinement_basis'),'sl_audit':r.get('sl_audit')
            })
        if experimental_obstacle_blocks is not None and r.get('failure_reason') in ('OBSTACULO_ESTRUTURAL_ANTES_2R','OBSTACULO_ESTRUTURAL_ANTES_1R'):
            o=dict(r.get('tp1_obstacle') or {})
            experimental_obstacle_blocks.append({
                'ts_corte':ts_corte,'entry_executable_ts':r.get('timestamp'),'entry':r.get('entry'),'sl':r.get('sl'),'direction':r.get('direction'),
                'risk':abs(float(r['entry'])-float(r['sl'])) if r.get('entry') is not None and r.get('sl') is not None else None,
                'obstacle':o,'obstacle_rr':r.get('rr'),'target':r.get('first_liquidity_target'),
                'thesis':(r.get('first_capture_ts'),r.get('choch_timestamp'),r.get('direction')),
                'zone':(r.get('zone_type'),r.get('zone_created_ts'),r.get('zone_bottom'),r.get('zone_top')),
                'obstacle_state_at_entry': o.get('entry_state'),
                'obstacle_raw_state': o.get('state'),
                'obstacle_created_ts': o.get('created_ts'),
                'obstacle_first_touch_ts': o.get('first_touch_ts'),
                'obstacle_mitigated_ts': o.get('mitigated_ts'),
                'obstacle_invalidated_ts': o.get('invalidated_ts'),
                'obstacle_blocks_entry': o.get('blocks_entry'),
            })

        if r['valid']:
            funil['sinais_validos_brutos'] += 1
            sinais_completos_brutos.append({**r, 'idx_m5': i, 'pair': pair})

    sinais_unicos = []
    chaves_vistas = set()
    for s in sinais_completos_brutos:
        chave = ((s['choch_timestamp'], s['direction'], s['zone_type'], s.get('zone_created_ts'), s.get('zone_bottom'), s.get('zone_top'))
                 if experimental_poi_policy else (s['choch_timestamp'], s['direction'], s['zone_type']))
        if chave not in chaves_vistas:
            chaves_vistas.add(chave)
            sinais_unicos.append(s)

    contagem_repeticoes = {}
    for s in sinais_completos_brutos:
        chave = ((s['choch_timestamp'], s['direction'], s['zone_type'], s.get('zone_created_ts'), s.get('zone_bottom'), s.get('zone_top'))
                 if experimental_poi_policy else (s['choch_timestamp'], s['direction'], s['zone_type']))
        contagem_repeticoes[chave] = contagem_repeticoes.get(chave, 0) + 1
    repeticoes_por_sinal_unico = [
        {'choch_timestamp': s['choch_timestamp'], 'direction': s['direction'], 'zone_type': s['zone_type'],
         'repeticoes': contagem_repeticoes[((s['choch_timestamp'], s['direction'], s['zone_type'], s.get('zone_created_ts'), s.get('zone_bottom'), s.get('zone_top')) if experimental_poi_policy else (s['choch_timestamp'], s['direction'], s['zone_type']))]}
        for s in sinais_unicos
    ]
    lista_repeticoes = [r['repeticoes'] for r in repeticoes_por_sinal_unico]
    auditoria_dedup = {
        'total_avaliacoes_brutas': len(sinais_completos_brutos),
        'total_sinais_estruturalmente_diferentes': len(sinais_unicos),
        'repeticoes_media_por_sinal': round(sum(lista_repeticoes) / len(lista_repeticoes), 2) if lista_repeticoes else None,
        'repeticoes_mediana_por_sinal': _percentil(sorted(lista_repeticoes), 50) if lista_repeticoes else None,
        'repeticoes_min': min(lista_repeticoes) if lista_repeticoes else None,
        'repeticoes_max': max(lista_repeticoes) if lista_repeticoes else None,
        'detalhe_por_sinal': repeticoes_por_sinal_unico,
        'nota': (
            'Cada "sinal único" já representa um CHoCH estruturalmente diferente (timestamp '
            'distinto). "repeticoes" = quantos ciclos M5 consecutivos esse MESMO CHoCH '
            'permaneceu válido (sem invalidação) até ser substituído ou expirado. Não é '
            'ruído/erro — é o tempo de vida causal de cada setup dentro do replay.'
        ),
    }

    sinais_long = [s for s in sinais_unicos if s['direction'] == 'LONG']
    sinais_short = [s for s in sinais_unicos if s['direction'] == 'SHORT']

    rrs = sorted(s['rr'] for s in sinais_unicos if s['rr'] is not None)

    def stats_rr(lista):
        if not lista:
            return None
        return {
            'n': len(lista), 'media': round(sum(lista) / len(lista), 3),
            'mediana': _percentil(lista, 50), 'min': lista[0], 'max': lista[-1],
            'p25': _percentil(lista, 25), 'p75': _percentil(lista, 75),
        }

    medicoes_mfe_mae = []
    for s in sinais_unicos:
        idx = s['idx_m5']
        entry = s['entry']
        direcao_mfe = 'alta' if s['direction'] == 'LONG' else 'baixa'
        candles_futuros = m5[idx + 1:]
        med = {'pair': pair, 'direction': s['direction'], 'rr': s['rr']}
        for j in janelas_mfe_mae:
            med[f'j{j}'] = _medir_mfe_mae_janela(candles_futuros, direcao_mfe, entry, j)
        medicoes_mfe_mae.append(med)

    mfe_mae_long = _agregar_mfe_mae([m for m in medicoes_mfe_mae if m['direction'] == 'LONG'], janelas_mfe_mae)
    mfe_mae_short = _agregar_mfe_mae([m for m in medicoes_mfe_mae if m['direction'] == 'SHORT'], janelas_mfe_mae)
    mfe_mae_global = _agregar_mfe_mae(medicoes_mfe_mae, janelas_mfe_mae)

    return {
        'pair': pair, 'dias_historico': dias_historico,
        'cohort': 'REPLAY', 'strategy_variant': PAPER_TRADING_V2_STRATEGY_VARIANT,
        'versao_pipeline': KAIROS_DECISION_LAYER_V2_VERSAO,
        'janela_fixa': {
            'data_inicio_ts_ms': inicio_ts_ms,
            'data_fim_ts_ms': fim_ts_ms,
            'data_inicio_iso': datetime.fromtimestamp(inicio_ts_ms / 1000, tz=timezone.utc).isoformat(),
            'data_fim_iso': datetime.fromtimestamp(fim_ts_ms / 1000, tz=timezone.utc).isoformat(),
            'quantidade_candles_m5': len(m5),
            'quantidade_candles_m15': len(m15),
            'quantidade_candles_d1': len(d1),
            'quantidade_candles_h1': len(h1), 'quantidade_candles_h4': len(h4),
            'quantidade_candles_w1': len(w1), 'quantidade_candles_mn': len(mn),
            'nota': (
                'Janela histórica FIXA e reproduzível — para repetir exatamente este período '
                'numa chamada futura, passe fim_ts_ms=' + str(fim_ts_ms) + ' explicitamente.'
            ),
        },
        'nota_metodologica': (
            'REPLAY SOMENTE AUDITORIA — MESMA avaliar_vortex_decision_layer_v2() V2.2 usada pelo Paper/Forward, '
            'com mapa MN/W1/D1/H4/H1/M30/M15/M5/M1 truncado causalmente. Não altera a matemática causal de MSS/CHoCH, FVG/IFVG/OB, '
            'SL/TP existentes. Mesma '
            'metodologia causal já aprovada — cada ciclo só enxerga candles com t <= ts_corte. '
            'Sinais deduplicados por (choch_timestamp, direction, zone_type) — o mesmo CHoCH pode '
            'permanecer "válido" em vários ciclos M5 consecutivos até ser invalidado.'
        ),
        'validacao_dados': {'MN': val_mn, 'W1': val_w1, 'D1': val_d1, 'H4': val_h4, 'H1': val_h1, 'M30': val_m30, 'M15': val_m15, 'M5': val_m5, 'M1': val_m1},
        'funil': funil,
        'distribuicao_motivos_todos_ciclos': distribuicao_motivos,
        'experimental_poi_audit': experimental_poi_audit,
        'experimental_obstacle_blocks': experimental_obstacle_blocks,
        'experimental_sl_failures': experimental_sl_failures,
        'experimental_retest_wait_audit': experimental_retest_wait_audit,
        'experimental_intent_gate_audit': experimental_intent_gate_audit,
        'experimental_intent_gate_summary': ({
            'counts': dict(__import__('collections').Counter(x.get('verdict') for x in experimental_intent_gate_audit)),
            'unique_samples': list({(
                (x.get('capture') or {}).get('tf'), (x.get('capture') or {}).get('type'),
                (x.get('capture') or {}).get('level'), (x.get('capture') or {}).get('sweep_ts'),
                x.get('expected_direction'), (x.get('active_major_state') or {}).get('t'),
                (x.get('internal_after_capture_same_direction') or {}).get('t'),
                x.get('verdict')): x for x in experimental_intent_gate_audit}.values())[:20]
        } if experimental_intent_gate_audit is not None else None),
        'total_sinais_unicos': len(sinais_unicos),
        'auditoria_dedup': auditoria_dedup,
        'sinais_long': len(sinais_long), 'sinais_short': len(sinais_short),
        'distribuicao_rr': {
            'global': stats_rr(rrs), 'LONG': stats_rr(sorted(s['rr'] for s in sinais_long if s['rr'] is not None)),
            'SHORT': stats_rr(sorted(s['rr'] for s in sinais_short if s['rr'] is not None)),
        },
        'exemplos_sinais_completos': sinais_unicos[:10],
        'mfe_mae_causal': {'global': mfe_mae_global, 'LONG': mfe_mae_long, 'SHORT': mfe_mae_short},
        'sinais_unicos_completos': sinais_unicos,
        'radar_captures': list(radar_captures.values()),
        'entry_audit_candidates': [x for x in entry_audit_candidates.values() if x['window_status']=='ENTRY_IN_WINDOW'],
        'historical_entry_candidates': [x for x in entry_audit_candidates.values() if x['window_status']!='ENTRY_IN_WINDOW'],
        'entry_phase_events': entry_phase_events,
        'entry_setup_states': entry_phase_state,
        'pending_setup_keys': pending_setup_keys,
        'audit_entries_only': bool(audit_entries_only),
        'm5_completo': m5,
    }


def replay_poi_lifecycle_abc_sol(dias_historico=7, fim_ts_ms=None, pair='SOLUSD', policies=None):
    """Branch-only causal A/B/C benchmark replay. Pair-selectable; no DB/Telegram writes."""
    pair=(pair or 'SOLUSD').upper()
    if fim_ts_ms is None:
        fim_ts_ms=int(time.time()*1000)
    out={}
    policies = tuple(policies or ('A_CURRENT','B_FREEZE','C_LIFECYCLE'))
    allowed = {'A_CURRENT','B_FREEZE','C_LIFECYCLE'}
    if not policies or any(p not in allowed for p in policies):
        raise ValueError(f'policies invalidas: {policies}')
    for policy in policies:
        t0=time.time()
        print(f'[POI_ABC_PROGRESS] policy={policy} phase=REPLAY_START', flush=True)
        r=replay_vortex_decision_layer_v2(pair,dias_historico=dias_historico,fim_ts_ms=fim_ts_ms,
                                          experimental_poi_policy=policy)
        print(f'[POI_ABC_PROGRESS] policy={policy} phase=REPLAY_DONE seconds={round(time.time()-t0,2)} signals={r.get("total_sinais_unicos") if isinstance(r,dict) else None}', flush=True)
        if 'erro' in r:
            out[policy]=r
            print(f'[POI_ABC_PROGRESS] policy={policy} phase=ERROR error={r.get("erro")}', flush=True)
            continue
        m5=r.get('m5_completo') or []
        # Same strict condition as before (candle.t > entry_ts), but find the
        # first future candle by binary search instead of rescanning all M5
        # candles for every signal. Trading math and the 300-candle resolver
        # are unchanged.
        m5_ts=[x.get('t',0) for x in m5]
        import bisect
        events=[]; proxy=[]; resolved_signal_autopsy=[]
        sinais=r.get('sinais_unicos_completos',[])
        print(f'[POI_ABC_PROGRESS] policy={policy} phase=RESOLVE_START signals={len(sinais)} m5={len(m5)}', flush=True)
        for s in sinais:
            entry_ts=s.get('timestamp')
            idx=bisect.bisect_right(m5_ts,entry_ts) if entry_ts is not None else len(m5)
            future=m5[idx:idx+300]
            if s.get('trade_mode') == 'SCALP_CAUSAL_1R':
                # O sinal 1R não possui TP2 por definição. Resolver TP1 vs SL,
                # sem alterar entry/SL/TP nem fabricar gestão 2R/3R.
                _dir_legacy = 'alta' if s['direction'] == 'LONG' else 'baixa'
                res=_resolver_tp_sl_futuro(future,_dir_legacy,s['entry'],s['sl'],s.get('tp1'),None,300)
                if res.get('resultado') == 'TP1':
                    res=dict(res); res['resultado']='TP'
            else:
                res=_resolver_gestao_2r_3r_be(future,s['direction'],s['entry'],s['sl'],s['tp2'],300)
            ev=res.get('resultado'); events.append(ev)
            n_res=res.get('candles_ate_resolucao')
            resolved_signal_autopsy.append({'signal':s,'resolution':res,'resolution_candle_m5':(future[n_res-1] if n_res and n_res <= len(future) else None),'future_m5_until_resolution':(future[:n_res] if n_res else [])})
            if ev=='TP': proxy.append(1.0 if s.get('trade_mode')=='SCALP_CAUSAL_1R' else 3.0)
            elif ev=='SL': proxy.append(-1.0)
            elif ev=='BE': proxy.append(0.0)
        counts={k:events.count(k) for k in ('TP','SL','BE','AMBIGUO','NENHUM')}
        binary=counts['TP']+counts['SL']
        equity=0.0; peak=0.0; maxdd=0.0; streak=0; maxstreak=0
        for x in proxy:
            equity+=x; peak=max(peak,equity); maxdd=max(maxdd,peak-equity)
            if x<0: streak+=1; maxstreak=max(maxstreak,streak)
            elif x>0: streak=0
        gross_win=sum(x for x in proxy if x>0); gross_loss=-sum(x for x in proxy if x<0)
        out[policy]={
            'N':len(events),'TP':counts['TP'],'SL':counts['SL'],'BE':counts['BE'],
            'AMBIGUO':counts['AMBIGUO'],'NENHUM':counts['NENHUM'],
            'win_rate_binary_pct':round(100*counts['TP']/binary,2) if binary else None,
            'expectancy_proxy_R':round(sum(proxy)/len(proxy),4) if proxy else None,
            'profit_factor_proxy':round(gross_win/gross_loss,4) if gross_loss else (None if not gross_win else 'INF'),
            'max_drawdown_proxy_R':round(maxdd,4),'max_sl_streak':maxstreak,
            'nota_R':'PROXY conservador: TP=+3R, SL=-1R, BE=0R; parcial TP1 nao tem percentagem definida, portanto expectancy/PF monetarios exatos continuam indisponiveis.',
            'total_sinais_unicos':r.get('total_sinais_unicos'),
            'distribuicao_motivos':r.get('distribuicao_motivos_todos_ciclos'),
            'resolved_signal_autopsy':resolved_signal_autopsy,
            'sl_failure_autopsy':(r.get('experimental_sl_failures') or [])[:30],
            'experimental_intent_gate_summary':r.get('experimental_intent_gate_summary'),
        }
        audit=r.get('experimental_poi_audit') or []
        event_counts={}
        transition_examples=[]
        for a in audit:
            ev=a.get('event')
            event_counts[ev]=event_counts.get(ev,0)+1
            if ev in ('INIT','KEEP','REPLACE','EXPIRED_FREEZE','EXPIRED_NO_REPLACEMENT') and len(transition_examples)<40:
                transition_examples.append(a)
        out[policy]['poi_lifecycle_audit']={
            'events':event_counts,
            'theses':len({str(a.get('thesis_id')) for a in audit}),
            'transitions_sample':transition_examples,
        }
        # Shadow autopsy of candidates rejected ONLY because an opposing
        # structural obstacle was <2R. The live gate stays untouched.
        blocks=r.get('experimental_obstacle_blocks') or []
        unique_blocks=[]; seen_blocks=set()
        for b in blocks:
            key=(b.get('thesis'),b.get('zone'),b.get('entry'),b.get('sl'),
                 (b.get('obstacle') or {}).get('tf'),(b.get('obstacle') or {}).get('tipo'),
                 (b.get('obstacle') or {}).get('nivel'))
            if key in seen_blocks: continue
            seen_blocks.add(key); unique_blocks.append(b)
        shadow_counts={'TP3':0,'SL':0,'BE':0,'AMBIGUO':0,'NENHUM':0}
        shadow_rows=[]
        obstacle_groups={}
        for b in unique_blocks:
            entry=b.get('entry'); sl=b.get('sl'); risk=b.get('risk'); direction=b.get('direction')
            if entry is None or sl is None or not risk: continue
            sign=1.0 if direction=='LONG' else -1.0
            tp3=float(entry)+sign*(3.0*float(risk))
            entry_exec_ts=b.get('entry_executable_ts') or b.get('ts_corte') or 0
            idx=bisect.bisect_right(m5_ts,entry_exec_ts)
            future=m5[idx:idx+300]
            res=_resolver_gestao_2r_3r_be(future,direction,float(entry),float(sl),tp3,300)
            ev=res.get('resultado')
            mapped='TP3' if ev=='TP' else ev
            if mapped in shadow_counts: shadow_counts[mapped]+=1
            o=b.get('obstacle') or {}
            g=f"{o.get('tf')}:{o.get('tipo')}"
            obstacle_groups[g]=obstacle_groups.get(g,0)+1

            # Limita a autopsia ao instante em que a gestao 2R/3R realmente resolve.
            # Evita atribuir ao trade atravessamentos ocorridos depois de TP/SL/BE.
            n_res=res.get('candles_ate_resolucao')
            interaction_future=future[:n_res] if n_res else future
            resolution_ts=(interaction_future[-1].get('t') if n_res and interaction_future else None)

            # Autopsia causal do obstaculo: tocou/atravessou e MFE/MAE em R.
            obstacle_level=o.get('nivel')
            obstacle_top=o.get('top')
            obstacle_bottom=o.get('bottom')
            touched=False; crossed=False; rejected=False; first_touch_ts=None
            mfe_r=0.0; mae_r=0.0
            post_touch_extreme=None
            for fc in interaction_future:
                hi=float(fc.get('h',fc.get('c',entry))); lo=float(fc.get('l',fc.get('c',entry)))
                if direction=='LONG':
                    mfe_r=max(mfe_r,(hi-float(entry))/float(risk))
                    mae_r=max(mae_r,(float(entry)-lo)/float(risk))
                    hit = obstacle_bottom is not None and hi >= float(obstacle_bottom)
                    full_cross = obstacle_top is not None and hi > float(obstacle_top)
                    if hit and not touched:
                        touched=True; first_touch_ts=fc.get('t'); post_touch_extreme=hi
                    if touched:
                        post_touch_extreme=max(post_touch_extreme or hi,hi)
                    crossed = crossed or full_cross
                else:
                    mfe_r=max(mfe_r,(float(entry)-lo)/float(risk))
                    mae_r=max(mae_r,(hi-float(entry))/float(risk))
                    hit = obstacle_top is not None and lo <= float(obstacle_top)
                    full_cross = obstacle_bottom is not None and lo < float(obstacle_bottom)
                    if hit and not touched:
                        touched=True; first_touch_ts=fc.get('t'); post_touch_extreme=lo
                    if touched:
                        post_touch_extreme=min(post_touch_extreme if post_touch_extreme is not None else lo,lo)
                    crossed = crossed or full_cross
            # A classificacao atual mede somente toque/atravessamento da zona;
            # nao chama "rejeicao" sem uma excursao objetiva para longe do POI.
            interaction='NAO_TOCADO'
            if touched: interaction='ATRAVESSADO' if crossed else 'TOCOU_SEM_ATRAVESSAR'

            # Se a liquidez estrutural seguinte nem oferece 2R, o obstaculo nao
            # e o unico gate que mataria o trade. Se oferece >=2R, este candidato
            # e gate-exclusive e serve para auditar a trava de obstaculo.
            target_rr=(b.get('target') or {}).get('rr')
            gate_class='GATE_EXCLUSIVE' if target_rr is not None and float(target_rr)>=2.0 else 'DOWNSTREAM_REJECT_ANYWAY'

            # Shadow paralelo do micro-scalp: mede 1R sem mudar a regra oficial.
            # Primeiro candle futuro que toca +1R ou SL decide; mesmo candle = ambiguo.
            tp1=float(entry)+sign*float(risk)
            micro_result='NENHUM'; micro_resolution_ts=None; micro_minutes=None
            for fc in future:
                hi=float(fc.get('h',fc.get('c',entry))); lo=float(fc.get('l',fc.get('c',entry)))
                hit_tp = hi>=tp1 if direction=='LONG' else lo<=tp1
                hit_sl = lo<=float(sl) if direction=='LONG' else hi>=float(sl)
                if hit_tp and hit_sl:
                    micro_result='AMBIGUO'; micro_resolution_ts=fc.get('t'); break
                if hit_tp:
                    micro_result='TP1R'; micro_resolution_ts=fc.get('t'); break
                if hit_sl:
                    micro_result='SL'; micro_resolution_ts=fc.get('t'); break
            entry_executable_ts=entry_exec_ts
            if micro_resolution_ts is not None and entry_executable_ts is not None:
                micro_minutes=round((int(micro_resolution_ts)-int(entry_executable_ts))/60000.0,1)

            if len(shadow_rows)<50:
                shadow_rows.append({**b,'shadow_tp3':round(tp3,6),'shadow_result':mapped,
                                    'shadow_resolution_ts':resolution_ts,'shadow_r':res.get('r_obtido'),
                                    'structural_target_rr':target_rr,'counterfactual_class':gate_class,
                                    'micro_1r_target':round(tp1,6),'micro_1r_result':micro_result,
                                    'micro_1r_resolution_ts':micro_resolution_ts,'micro_1r_minutes_from_entry':micro_minutes,
                                    'obstacle_interaction':interaction,'obstacle_touched':touched,
                                    'obstacle_crossed':crossed,'obstacle_first_touch_ts':first_touch_ts,
                                    'mfe_R':round(mfe_r,3),'mae_R':round(mae_r,3)})
        interaction_counts={}; interaction_outcomes={}
        counterfactual_counts={}; counterfactual_outcomes={}
        micro_1r_counts={}; micro_1r_gate_exclusive_counts={}
        thesis_sets={'GATE_EXCLUSIVE':set(),'DOWNSTREAM_REJECT_ANYWAY':set()}
        micro_tp_minutes=[]
        for row in shadow_rows:
            k=row.get('obstacle_interaction','NAO_TOCADO')
            interaction_counts[k]=interaction_counts.get(k,0)+1
            ko=f"{k}:{row.get('shadow_result')}"
            interaction_outcomes[ko]=interaction_outcomes.get(ko,0)+1
            cc=row.get('counterfactual_class')
            counterfactual_counts[cc]=counterfactual_counts.get(cc,0)+1
            co=f"{cc}:{row.get('shadow_result')}"
            counterfactual_outcomes[co]=counterfactual_outcomes.get(co,0)+1
            if cc in thesis_sets: thesis_sets[cc].add(str(row.get('thesis')))
            mr=row.get('micro_1r_result')
            micro_1r_counts[mr]=micro_1r_counts.get(mr,0)+1
            if cc=='GATE_EXCLUSIVE':
                micro_1r_gate_exclusive_counts[mr]=micro_1r_gate_exclusive_counts.get(mr,0)+1
                if mr=='TP1R' and row.get('micro_1r_minutes_from_entry') is not None:
                    micro_tp_minutes.append(row.get('micro_1r_minutes_from_entry'))
        # Unidade estatistica primaria = TESE, nao variante/candidato. Escolhe apenas
        # o primeiro candidato cronologicamente executavel de cada tese para impedir
        # selecao ex-post da melhor variante.
        primary_by_thesis={}
        for row in sorted(shadow_rows,key=lambda x: (x.get('entry_executable_ts') or 0)):
            tk=str(row.get('thesis'))
            if tk not in primary_by_thesis:
                primary_by_thesis[tk]=row
        primary_rows=list(primary_by_thesis.values())
        primary_gate=[x for x in primary_rows if x.get('counterfactual_class')=='GATE_EXCLUSIVE']
        primary_gate_shadow={}; primary_gate_micro={}
        for row in primary_gate:
            sr=row.get('shadow_result'); mr=row.get('micro_1r_result')
            primary_gate_shadow[sr]=primary_gate_shadow.get(sr,0)+1
            primary_gate_micro[mr]=primary_gate_micro.get(mr,0)+1

        out[policy]['obstacle_shadow_audit']={
            'blocked_cycles':len(blocks),'unique_candidates':len(unique_blocks),
            'outcomes_300_m5':shadow_counts,'obstacle_groups':obstacle_groups,
            'interaction_counts':interaction_counts,'interaction_outcomes':interaction_outcomes,
            'counterfactual_counts':counterfactual_counts,'counterfactual_outcomes':counterfactual_outcomes,
            'independent_theses_by_class':{k:len(v) for k,v in thesis_sets.items()},
            'primary_independent_theses_total':len(primary_rows),
            'primary_gate_exclusive_theses':len(primary_gate),
            'primary_gate_exclusive_shadow_2r3r':primary_gate_shadow,
            'primary_gate_exclusive_micro_1r':primary_gate_micro,
            'micro_1r_all_candidates':micro_1r_counts,
            'micro_1r_gate_exclusive':micro_1r_gate_exclusive_counts,
            'micro_1r_gate_exclusive_tp_median_minutes_from_entry':(
                sorted(micro_tp_minutes)[len(micro_tp_minutes)//2] if micro_tp_minutes else None
            ),
            'sample':shadow_rows,
            'note':'SHADOW ONLY: producao/gates intactos. Entry executavel = timestamp real do reteste devolvido pelo motor. Interacao do obstaculo termina na resolucao 2R/3R. Metricas PRIMARY usam somente o primeiro candidato executavel de cada tese, evitando selecao ex-post.'
        }
        print(f'[POI_OBSTACLE_AUDIT] policy={policy} blocked_cycles={len(blocks)} unique={len(unique_blocks)} outcomes={shadow_counts} groups={obstacle_groups} sample={shadow_rows[:12]}', flush=True)
        print(f'[POI_ABC_LIFECYCLE] policy={policy} events={event_counts} theses={out[policy]["poi_lifecycle_audit"]["theses"]} sample={transition_examples[:12]}', flush=True)
        print(f'[POI_ABC_PROGRESS] policy={policy} phase=DONE seconds={round(time.time()-t0,2)} metrics={out[policy]}', flush=True)
    return {
        'pair':pair,'dias_historico':dias_historico,'fim_ts_ms':fim_ts_ms,
        'policies':out,'production_impact':'NONE_BRANCH_ONLY',
        'causal_note':'Mesma janela e mesmo cutoff causal para A/B/C; unica variavel e lifecycle da POI.'
    }


PARES_MONITORADOS_REPLAY = [
    'BTCUSD', 'ETHUSD', 'SOLUSD', 'XRPUSD', 'LINKUSD', 'ADAUSD',
    'AVAXUSD', 'BNBUSD', 'AAVEUSD', 'NEARUSD', 'PENDLEUSD', 'INJUSD', 'ONDOUSD',
]


def replay_vortex_decision_layer_v2_todos_pares(dias_historico=7, pares=None, fim_ts_ms=None):
    """Roda replay_vortex_decision_layer_v2() (sem alteração) pra cada
    par, agrega funil/RR/MFE-MAE globalmente. Erro num par não derruba
    os demais."""
    pares = pares or PARES_MONITORADOS_REPLAY
    resultados_por_pair = {}
    pares_com_erro = []

    for p in pares:
        try:
            r = replay_vortex_decision_layer_v2(p, dias_historico=dias_historico, fim_ts_ms=fim_ts_ms)
        except Exception as e:
            r = {'erro': str(e)}
        resultados_por_pair[p] = r
        if 'erro' in r:
            pares_com_erro.append(p)

    todos_sinais_unicos = []
    funil_agregado = {}
    for p, r in resultados_por_pair.items():
        if 'erro' in r:
            continue
        for k, v in r.get('funil', {}).items():
            funil_agregado[k] = funil_agregado.get(k, 0) + v
        todos_sinais_unicos.extend(r.get('sinais_unicos_completos', []))

    sinais_long_g = [s for s in todos_sinais_unicos if s['direction'] == 'LONG']
    sinais_short_g = [s for s in todos_sinais_unicos if s['direction'] == 'SHORT']
    rrs_g = sorted(s['rr'] for s in todos_sinais_unicos if s['rr'] is not None)

    def stats_rr(lista):
        if not lista:
            return None
        return {
            'n': len(lista), 'media': round(sum(lista) / len(lista), 3),
            'mediana': _percentil(lista, 50), 'min': lista[0], 'max': lista[-1],
        }

    return {
        'dias_historico': dias_historico, 'pares_testados': pares, 'pares_com_erro': pares_com_erro,
        'benchmark_principal': 'BTCUSD',
        'funil_agregado': funil_agregado,
        'total_sinais_unicos_global': len(todos_sinais_unicos),
        'sinais_long_global': len(sinais_long_g), 'sinais_short_global': len(sinais_short_g),
        'distribuicao_rr_global': {
            'global': stats_rr(rrs_g),
            'LONG': stats_rr(sorted(s['rr'] for s in sinais_long_g if s['rr'] is not None)),
            'SHORT': stats_rr(sorted(s['rr'] for s in sinais_short_g if s['rr'] is not None)),
        },
        'exemplos_sinais_completos_global': todos_sinais_unicos[:15],
        'nota_metodologica': (
            'Cada par processado de forma totalmente independente, chamando '
            'replay_vortex_decision_layer_v2() sem nenhuma alteração. Erro num par não '
            'derruba os demais. Para MFE/MAE e funil detalhado por par, ver '
            'resultados_por_pair[PAR] — cada um já traz o bloco completo.'
        ),
        'resultados_por_pair': resultados_por_pair,
    }


PAPER_TRADING_V2_JANELA_LOOKBACK_DIAS = 5
PAPER_TRADING_V2_EXPIRACAO_DIAS = 15
PAPER_TRADING_V2_FORWARD_WATERMARK_MS = 1789485718000
PAPER_TRADING_V2_STRATEGY_VARIANT = 'KAIROS_V2_2_TP1_TP2_DIRECTION_NEUTRAL'


def init_paper_trading_v2_db(db_file):
    """Cria a tabela de paper trading v2, se não existir. Auto-blindada
    — não depende de init no boot do app.py. Tabela PRÓPRIA e ISOLADA,
    nunca compartilhada com scalp_replay_jobs, live_signals ou
    qualquer tabela de produção existente. UNIQUE constraint garante
    deduplicação a nível de banco — sobrevive a reinício, tick
    duplicado, candle reprocessado."""
    try:
        with sqlite3.connect(db_file) as conn:
            conn.execute('''
                CREATE TABLE IF NOT EXISTS paper_trading_v2_sinais (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    pair TEXT NOT NULL,
                    direction TEXT NOT NULL,
                    choch_timestamp INTEGER NOT NULL,
                    zone_type TEXT NOT NULL,
                    zone_source TEXT,
                    zone_top REAL, zone_bottom REAL,
                    choch_level REAL,
                    entry REAL, sl REAL, tp REAL, rr REAL,
                    tp_origem TEXT, sl_regra TEXT, reason TEXT,
                    candle_confirmacao_ts INTEGER,
                    detectado_em INTEGER,
                    status TEXT DEFAULT 'PENDING',
                    resultado_timestamp INTEGER,
                    candles_ate_evento INTEGER,
                    r_obtido REAL, mfe_pct REAL, mae_pct REAL,
                    spread_no_sinal TEXT DEFAULT 'NAO_MEDIDO',
                    telemetria_liquidity TEXT,
                    updated_at INTEGER,
                    UNIQUE(pair, choch_timestamp, direction, zone_type)
                )
            ''')
            conn.execute('''
                CREATE INDEX IF NOT EXISTS idx_paper_v2_status ON paper_trading_v2_sinais(status)
            ''')
            conn.execute('''
                CREATE INDEX IF NOT EXISTS idx_paper_v2_pair ON paper_trading_v2_sinais(pair)
            ''')
            conn.commit()
    except Exception as e:
        print(f"[paper_trading_v2] erro ao criar tabela: {e}")

    _migrar_colunas_notificacao_paper_v2(db_file)
    _migrar_coluna_telemetria_liquidity_paper_v2(db_file)
    _migrar_colunas_cohort_paper_v2(db_file)


def _migrar_coluna_telemetria_liquidity_paper_v2(db_file):
    """
    Migração aditiva e idempotente da telemetria V2.2.
    Não recria a tabela, não apaga nem altera sinais históricos.
    """
    try:
        with sqlite3.connect(db_file) as conn:
            colunas = {
                row[1]
                for row in conn.execute("PRAGMA table_info(paper_trading_v2_sinais)").fetchall()
            }
            if not colunas:
                # A tabela ainda não existe; init_paper_trading_v2_db() cuidará da criação.
                return False
            if 'telemetria_liquidity' not in colunas:
                conn.execute(
                    'ALTER TABLE paper_trading_v2_sinais '
                    'ADD COLUMN telemetria_liquidity TEXT'
                )
                conn.commit()
                print('[paper_trading_v2] migração OK: coluna telemetria_liquidity adicionada')
            return True
    except Exception as e:
        print(f'[paper_trading_v2] erro na migração telemetria_liquidity: {e}')
        return False


def _migrar_colunas_cohort_paper_v2(db_file):
    """Migração aditiva/idempotente REPLAY x FORWARD. Não altera decisões."""
    try:
        with sqlite3.connect(db_file) as conn:
            cols = {row[1] for row in conn.execute("PRAGMA table_info(paper_trading_v2_sinais)").fetchall()}
            if not cols:
                return False
            if 'cohort' not in cols:
                conn.execute("ALTER TABLE paper_trading_v2_sinais ADD COLUMN cohort TEXT")
            if 'strategy_variant' not in cols:
                conn.execute("ALTER TABLE paper_trading_v2_sinais ADD COLUMN strategy_variant TEXT")
            conn.execute("""
                UPDATE paper_trading_v2_sinais
                SET cohort = CASE
                    WHEN COALESCE(candle_confirmacao_ts, choch_timestamp) >= ? THEN 'FORWARD'
                    ELSE 'REPLAY'
                END
                WHERE cohort IS NULL OR cohort = ''
            """, (PAPER_TRADING_V2_FORWARD_WATERMARK_MS,))
            conn.execute("""
                UPDATE paper_trading_v2_sinais SET strategy_variant = ?
                WHERE strategy_variant IS NULL OR strategy_variant = ''
            """, (PAPER_TRADING_V2_STRATEGY_VARIANT,))
            conn.execute("CREATE INDEX IF NOT EXISTS idx_paper_v2_cohort ON paper_trading_v2_sinais(cohort)")
            conn.commit()
        return True
    except Exception as e:
        print(f"[paper_trading_v2] erro na migração cohort: {e}")
        return False


def _paper_v2_classificar_cohort(candle_confirmacao_ts):
    try:
        ts = int(candle_confirmacao_ts or 0)
    except Exception:
        ts = 0
    return 'FORWARD' if ts >= PAPER_TRADING_V2_FORWARD_WATERMARK_MS else 'REPLAY'


def _migrar_colunas_notificacao_paper_v2(db_file):
    """
    Migração ADITIVA, idempotente — adiciona as colunas de controle de
    notificação (notificado_novo_sinal, notificado_resultado) via
    ALTER TABLE, se ainda não existirem. IMPORTANTE: na primeira vez
    que as colunas são criadas (e SÓ nessa vez — detectado pelo
    ALTER TABLE ter tido sucesso, não falhado por coluna já existir),
    faz um BACKFILL marcando TODOS os sinais já existentes na tabela
    como já notificados (notificado_novo_sinal=1, notificado_resultado=1)
    — isso garante que sinais históricos (ex: os 67 já gravados antes
    desta feature existir) NUNCA disparam notificação retroativa como
    se fossem novos, satisfazendo a exigência explícita do ticket.
    Chamadas subsequentes (colunas já existem) não fazem nada.
    """
    coluna_foi_criada_agora = False
    try:
        with sqlite3.connect(db_file) as conn:
            conn.execute('ALTER TABLE paper_trading_v2_sinais ADD COLUMN notificado_novo_sinal INTEGER DEFAULT 0')
            conn.commit()
            coluna_foi_criada_agora = True
    except Exception:
        pass  # coluna já existe — normal em toda chamada depois da primeira

    try:
        with sqlite3.connect(db_file) as conn:
            conn.execute('ALTER TABLE paper_trading_v2_sinais ADD COLUMN notificado_resultado INTEGER DEFAULT 0')
            conn.commit()
    except Exception:
        pass

    if coluna_foi_criada_agora:
        try:
            with sqlite3.connect(db_file) as conn:
                conn.execute('''
                    UPDATE paper_trading_v2_sinais SET notificado_novo_sinal=1, notificado_resultado=1
                ''')
                conn.commit()
                print("[paper_trading_v2] migração de notificação: sinais históricos marcados como já notificados (evita spam retroativo)")
        except Exception as e:
            print(f"[paper_trading_v2] erro no backfill de notificação: {e}")



def _garantir_tabela_prealerta_paper_v2(db_file):
    """Estado mínimo e persistente do pré-alerta. Não toca na tabela de sinais."""
    try:
        with sqlite3.connect(db_file) as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS paper_trading_v2_prealertas (
                    setup_key TEXT PRIMARY KEY,
                    pair TEXT NOT NULL,
                    direction TEXT,
                    liquidity_tf TEXT,
                    liquidity_type TEXT,
                    sweep_level REAL,
                    first_capture_ts INTEGER,
                    sweep_confirm_ts INTEGER,
                    choch_timestamp INTEGER,
                    choch_level REAL,
                    zone_type TEXT,
                    zone_top REAL,
                    zone_bottom REAL,
                    limit_price REAL,
                    sl_ref REAL,
                    tp_ref REAL,
                    rr_ref REAL,
                    criado_em INTEGER NOT NULL
                )
            """)
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_paper_v2_prealert_pair "
                "ON paper_trading_v2_prealertas(pair, criado_em)"
            )
            conn.commit()
        return True
    except Exception as e:
        print(f"[paper_v2_prealert] erro ao garantir tabela: {e}")
        return False


def _paper_v2_prealert_setup_key(pair, r):
    """Identidade causal: novo sweep/estrutura/zona = novo setup; ticks repetidos = mesma chave."""
    parts = [
        pair, r.get('direction'), r.get('liquidity_tf'), r.get('liquidity_type'),
        r.get('sweep_level'), r.get('first_capture_ts'), r.get('sweep_confirm_ts'),
        r.get('choch_timestamp'), r.get('choch_level'), r.get('zone_type'),
        r.get('zone_top'), r.get('zone_bottom'),
    ]
    raw = "|".join("" if x is None else str(x) for x in parts)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _formatar_mensagem_prealerta_paper_v2(pair, r):
    ts_ms = r.get('choch_timestamp') or r.get('sweep_confirm_ts')
    ts_str = (
        datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc).strftime('%Y-%m-%d %H:%M UTC')
        if ts_ms else 'N/A'
    )
    mom = r.get('momentum_z')
    mom_txt = f"{mom:+.3f}Z" if isinstance(mom, (int, float)) else "N/A"
    return (
        f"🔥 <b>KAIROS — SETUP ARMADO / LIMIT MENTAL</b>\n"
        f"Par: {pair}\n"
        f"Direção: {r.get('direction')}\n"
        f"Liquidez varrida: {r.get('liquidity_tf')} {r.get('liquidity_type')} @ {r.get('sweep_level')}\n"
        f"First capture: CONFIRMADO\n"
        f"CHoCH/MSS M15: {r.get('choch_level')}\n"
        f"Displacement: {mom_txt}\n"
        f"Zona: {r.get('zone_type')} {r.get('prealert_zone_tf') or 'M15'} "
        f"[{r.get('zone_bottom')} — {r.get('zone_top')}]\n"
        f"🎯 LIMIT mental (CE 50%): {r.get('prealert_limit')}\n"
        f"🛑 SL ref.: {r.get('prealert_sl')}\n"
        f"🟢 +1R → BE: {r.get('prealert_be_trigger_1r') or 'N/A'}\n"
        f"BE price: {r.get('prealert_be_price') or 'N/A'}\n"
        f"🎯 Alvo estrutural: {r.get('prealert_target') or 'N/A'}\n"
        f"R:R matemático até alvo: {r.get('prealert_target_rr') or 'N/A'}\n"
        f"Origem alvo: {r.get('prealert_target_origem') or 'N/A'}\n"
        f"Horário estrutura: {ts_str}\n"
        f"⏳ AGUARDANDO RETESTE — A LIMIT AINDA NÃO FOI PREENCHIDA.\n"
        f"⚠️ Pré-alerta experimental/paper; não é ordem real."
    )


def _paper_v2_tentar_prealerta(db_file, pair, r, agora_ts_ms):
    """Envia UMA vez por setup causal. Reserva a chave no SQLite antes do Telegram para matar spam."""
    if r.get('failure_reason') != 'AGUARDANDO_RETESTE_ZONA':
        return False
    if r.get('prealert_limit') is None:
        return False
    if not _garantir_tabela_prealerta_paper_v2(db_file):
        return False

    setup_key = _paper_v2_prealert_setup_key(pair, r)
    try:
        with sqlite3.connect(db_file) as conn:
            cur = conn.execute("""
                INSERT OR IGNORE INTO paper_trading_v2_prealertas (
                    setup_key, pair, direction, liquidity_tf, liquidity_type,
                    sweep_level, first_capture_ts, sweep_confirm_ts,
                    choch_timestamp, choch_level, zone_type, zone_top, zone_bottom,
                    limit_price, sl_ref, tp_ref, rr_ref, criado_em
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                setup_key, pair, r.get('direction'), r.get('liquidity_tf'), r.get('liquidity_type'),
                r.get('sweep_level'), r.get('first_capture_ts'), r.get('sweep_confirm_ts'),
                r.get('choch_timestamp'), r.get('choch_level'), r.get('zone_type'),
                r.get('zone_top'), r.get('zone_bottom'), r.get('prealert_limit'),
                r.get('prealert_sl'), r.get('prealert_tp'), r.get('prealert_rr'), agora_ts_ms,
            ))
            conn.commit()
            novo = cur.rowcount > 0
        if not novo:
            return False

        ok = _paper_trading_v2_enviar_telegram(_formatar_mensagem_prealerta_paper_v2(pair, r))
        if ok:
            print(
                f"[paper_v2_prealert] ENVIADO {pair} key={setup_key[:12]} "
                f"limit={r.get('prealert_limit')} zone={r.get('zone_type')}"
            )
            if str(r.get('zone_type') or '').startswith('IFVG'):
                print(
                    f"[paper_v2_ifvg_audit] {pair} type={r.get('zone_type')} "
                    f"bottom={r.get('zone_bottom')} top={r.get('zone_top')} "
                    f"origin_ts={r.get('zone_origin_ts')} created_ts={r.get('zone_created_ts')} "
                    f"flip_ts={r.get('zone_flip_ts')} A={r.get('zone_source_a')} "
                    f"MID={r.get('zone_source_mid')} C={r.get('zone_source_c')} "
                    f"FLIP={r.get('zone_flip_candle')}"
                )
        else:
            print(f"[paper_v2_prealert] Telegram não confirmou envio {pair} key={setup_key[:12]}")
        return ok
    except Exception as e:
        print(f"[paper_v2_prealert] erro em {pair}: {e}")
        return False


# KAIROS_HTF_STRUCTURE_RADAR_V7_CAPTURE_POINT
# Radar independente: HTF sweep reconhecido -> ARMED -> primeiro CHoCH fechado M15/M5.
def _kairos_radar_first_closed_choch(candles, sweep_ts, swing_size, tf):
    out=[]
    for ev in compute_lux_structure_events(candles, swing_size=swing_size):
        if ev.get('tipo') != 'CHoCH':
            continue
        ots=ev.get('t')
        if ots is None:
            continue
        cts=_kairos_candle_close_ts(ots,tf)
        if cts is not None and cts>sweep_ts:
            out.append((cts,ev))
    if not out:
        return None
    cts,ev=min(out,key=lambda x:x[0])
    return {'tf':tf,'direction':'LONG' if ev.get('direcao')=='alta' else 'SHORT','level':ev.get('nivel'),'close_ts':cts}

def _paper_trading_v2_enviar_telegram(mensagem):
    """
    Envio de notificação Telegram — SECUNDÁRIO, nunca pode derrubar o
    paper trading. Qualquer falha (token ausente, rede fora, API
    Telegram indisponível) é engolida e logada, NUNCA propagada.
    Token/chat_id lidos de variável de ambiente — nunca hardcoded.
    Prioriza PAPER_TRADING_TELEGRAM_TOKEN/PAPER_TRADING_TELEGRAM_CHAT_ID
    (canal dedicado, recomendado — evita misturar teste com alertas
    reais de produção); se não configurados, cai para
    TELEGRAM_TOKEN/TELEGRAM_CHAT_ID (mesmo canal já usado em produção
    — só usar se você realmente quiser o paper misturado com alertas
    reais, o que normalmente NÃO é recomendado).
    """
    token = os.environ.get('PAPER_TRADING_TELEGRAM_TOKEN') or os.environ.get('TELEGRAM_TOKEN')
    chat_id = os.environ.get('PAPER_TRADING_TELEGRAM_CHAT_ID') or os.environ.get('TELEGRAM_CHAT_ID')
    if not token or not chat_id:
        return False
    try:
        requests.post(
            f'https://api.telegram.org/bot{token}/sendMessage',
            json={'chat_id': chat_id, 'text': mensagem, 'parse_mode': 'HTML'},
            timeout=8,
        )
        return True
    except Exception as e:
        print(f"[paper_trading_v2] Telegram indisponível, sinal continua salvo normalmente: {e}")
        return False


def _formatar_mensagem_novo_sinal_paper_v2(pair, sinal, cohort=None):
    ts_str = datetime.fromtimestamp(sinal['choch_timestamp'] / 1000, tz=timezone.utc).strftime('%Y-%m-%d %H:%M UTC')
    cohort = cohort or sinal.get('cohort') or _paper_v2_classificar_cohort(sinal.get('timestamp') or sinal.get('candle_confirmacao_ts'))
    titulo = "🟢 <b>FORWARD — NOVO SINAL</b>" if cohort == 'FORWARD' else "🔵 <b>REPLAY/HISTÓRICO — SINAL</b>"
    be_trigger = sinal.get('be_trigger') or sinal.get('tp1') or 'N/A'
    obstacle = sinal.get('tp1_obstacle') or {}
    obstacle_txt = 'N/A'
    if obstacle:
        obstacle_txt = f"{obstacle.get('tf')} {obstacle.get('tipo')} @ {obstacle.get('nivel')} (~{sinal.get('swing_obstacle_rr') or obstacle.get('rr')}R)"
    return (
        f"{titulo}\n"
        f"Par: {pair}\n"
        f"Direção: {sinal['direction']}\n"
        f"Timestamp: {ts_str}\n"
        f"Entry: {sinal['entry']}\n"
        f"SL: {sinal['sl']}\n"
        f"+1R / MOVER SL PARA BE: {be_trigger}\n"
        f"BE: {sinal.get('be_price') or sinal['entry']}\n"
        f"Obstáculo no caminho: {obstacle_txt}\n"
        f"Alvo estrutural: {sinal['tp']}\n"
        f"R:R até alvo estrutural: {sinal['rr']}\n"
        f"Origem alvo: {sinal['tp_origem']}\n"
        f"Modo: {sinal.get('trade_mode') or 'N/A'}\n"
        f"Estado: PENDING\n"
        f"⚠️ FORWARD experimental — execução manual em demo; zero ordem automática."
    )


def _formatar_mensagem_resultado_paper_v2(sinal_row, resultado_status, r_obtido, ts_evento_ms):
    ts_str = datetime.fromtimestamp(ts_evento_ms / 1000, tz=timezone.utc).strftime('%Y-%m-%d %H:%M UTC') if ts_evento_ms else 'N/A'
    emoji = {'TP': '✅', 'SL': '❌', 'BE': '🟰', 'AMBIGUO': '⚠️', 'EXPIRED': '⌛'}.get(resultado_status, 'ℹ️')
    r_str = f"{r_obtido:+.2f}R" if r_obtido is not None else "N/A"
    try:
        cohort = sinal_row['cohort']
    except Exception:
        cohort = None
    if not cohort:
        try:
            cohort = _paper_v2_classificar_cohort(sinal_row['candle_confirmacao_ts'])
        except Exception:
            cohort = 'REPLAY'
    titulo = f"{emoji} <b>FORWARD — RESULTADO</b>" if cohort == 'FORWARD' else f"{emoji} <b>REPLAY/HISTÓRICO — RESULTADO</b>"
    return (
        f"{titulo}\n"
        f"Par: {sinal_row['pair']}\n"
        f"Direção: {sinal_row['direction']}\n"
        f"Entry: {sinal_row['entry']}\n"
        f"SL: {sinal_row['sl']}\n"
        f"TP: {sinal_row['tp']}\n"
        f"Resultado: {resultado_status}\n"
        f"R realizado: {r_str}\n"
        f"Horário da resolução: {ts_str}\n"
        f"⚠️ 100% experimental — paper trading, zero dinheiro real."
    )




def _paper_v2_diag_resumo(pair, r):
    """Telemetria compacta do MESMO Paper V2. Não altera decisão, banco,
    dedup ou Telegram; só expõe nos logs o encadeamento matemático usado.
    """
    try:
        ctx = r.get('context_bias') or {}
        mtf = r.get('mtf_summary') or {}
        liq_inside = r.get('liquidity_inside_zone') or []
        targets = r.get('next_liquidity_targets') or []
        obstacles = r.get('target_obstacles') or []
        alvo = targets[0] if targets else None
        obst = obstacles[0] if obstacles else None
        alvo_txt = 'N/A'
        obst_txt = 'N/A'
        if alvo:
            alvo_txt = f"{alvo.get('tf')}:{alvo.get('tipo')}@{alvo.get('nivel')} rr={alvo.get('rr')}"
        if obst:
            obst_txt = f"{obst.get('tf')}:{obst.get('tipo')}@{obst.get('nivel')} rr={obst.get('rr')}"
        tf_parts = []
        for tf in KAIROS_TF_ORDEM:
            d = mtf.get(tf)
            if not d:
                continue
            tf_parts.append(
                f"{tf}[piv={d.get('pivots',0)},eq={d.get('eq',0)},sw={d.get('sweeps',0)},z={d.get('zones',0)}]"
            )
        return (
            f"[paper_v2_diag] {pair} "
            f"valid={r.get('valid')} setup={r.get('setup_type')} dir={r.get('direction')} "
            f"ctx={ctx.get('final')} sweep={r.get('sweep_tf')}:{r.get('sweep_level')} ext={r.get('sweep_extreme')} "
            f"exec={r.get('execution_tf')} choch={r.get('choch_level')}@{r.get('choch_timestamp')} "
            f"momZ={r.get('momentum_z')} zone={r.get('zone_type')}[{r.get('zone_bottom')},{r.get('zone_top')}] "
            f"liq_inside={'SIM' if liq_inside else 'NAO'}({len(liq_inside)}) "
            f"entry={r.get('entry')} sl={r.get('sl')} sl_regra={r.get('sl_regra')} "
            f"tp={r.get('tp')} tp_origem={r.get('tp_origem')} rr={r.get('rr')} "
            f"next_liq={alvo_txt} first_obstacle={obst_txt} tp_final_liq={r.get('tp_final_liquidez')} "
            f"mtf={' '.join(tf_parts)}"
        )
    except Exception as e:
        return f"[paper_v2_diag] {pair} erro_formatando={e}"


def _paper_v2_diag_rejeicao(pair, r):
    """Linha curta para saber exatamente em que etapa um candidato morreu."""
    sl_audit = r.get('sl_audit') or {}
    sl_cands = sl_audit.get('candidatos') or []
    sl_txt = 'N/A'
    if sl_cands:
        sl_txt = ';'.join(
            f"{x.get('classe')}:{x.get('tf')}:{x.get('status')} ext={x.get('sweep_extreme')} sl={x.get('sl_buffered')}"
            for x in sl_cands[:3]
        )
    return (
        f"[paper_v2_reject] {pair} reason={r.get('failure_reason')} "
        f"ctx={(r.get('context_bias') or {}).get('final')} "
        f"sweep={r.get('sweep_tf')}:{r.get('sweep_level')} "
        f"exec={r.get('execution_tf')} choch={r.get('choch_level')} "
        f"momZ={r.get('momentum_z')} zone={r.get('zone_type')} "
        f"entry={r.get('entry')} sl_audit={sl_txt}"
    )


def paper_trading_v2_tick(pair, db_file, agora_ts_ms=None):
    """
    ÚNICO ponto de entrada por par. Busca candles recentes (janela
    curta — PAPER_TRADING_V2_JANELA_LOOKBACK_DIAS), reavalia os
    últimos ciclos M5 causalmente com avaliar_vortex_decision_layer_v2
    (SEM ALTERAÇÃO), grava (INSERT OR IGNORE — dedup garantida pelo
    UNIQUE constraint da tabela) qualquer sinal novo encontrado como
    PENDING, e resolve TP/SL/AMBIGUO dos sinais PENDING já existentes
    desse par usando _resolver_tp_sl_futuro (já existente, testada).
    Idempotente: rodar o mesmo tick 2x, ou reiniciar o processo, nunca
    duplica nem corrompe nada — o estado vive só no banco.
    NUNCA envia ordem pra nenhuma exchange — só lê candles públicos
    (mesmo _fetch_bybit_klines_historico já usado no replay) e grava
    na tabela própria.
    """
    # Garantia de schema no próprio caminho automático: deployments antigos
    # podem ter a tabela persistida no volume sem a coluna nova da V2.2.
    # Esta migração é aditiva/idempotente e preserva todo o histórico.
    _migrar_coluna_telemetria_liquidity_paper_v2(db_file)
    _migrar_colunas_cohort_paper_v2(db_file)

    if agora_ts_ms is None:
        agora_ts_ms = int(time.time() * 1000)

    symbol_map = {
        'BTCUSD': 'BTCUSDT', 'ETHUSD': 'ETHUSDT', 'SOLUSD': 'SOLUSDT', 'XRPUSD': 'XRPUSDT',
        'LINKUSD': 'LINKUSDT', 'ADAUSD': 'ADAUSDT', 'AVAXUSD': 'AVAXUSDT', 'BNBUSD': 'BNBUSDT',
        'AAVEUSD': 'AAVEUSDT', 'NEARUSD': 'NEARUSDT', 'PENDLEUSD': 'PENDLEUSDT', 'INJUSD': 'INJUSDT',
        'ONDOUSD': 'ONDOUSDT',
    }
    symbol = symbol_map.get(pair.upper(), pair.upper().replace('USD', 'USDT'))

    # Mesmo Paper V2; apenas ampliamos o mapa que alimenta a decisão.
    # Janelas escolhidas para manter candles suficientes aos pivôs/ATR sem
    # multiplicar paginação desnecessariamente.
    mn_bruto  = _fetch_bybit_klines_historico(symbol, 'M',  3650, fim_ts_ms=agora_ts_ms)
    w1_bruto  = _fetch_bybit_klines_historico(symbol, 'W',   900, fim_ts_ms=agora_ts_ms)
    d1_bruto  = _fetch_bybit_klines_historico(symbol, 'D',   260, fim_ts_ms=agora_ts_ms)
    h4_bruto  = _fetch_bybit_klines_historico(symbol, '240', 120, fim_ts_ms=agora_ts_ms)
    h1_bruto  = _fetch_bybit_klines_historico(symbol, '60',   35, fim_ts_ms=agora_ts_ms)
    m30_bruto = _fetch_bybit_klines_historico(symbol, '30',   18, fim_ts_ms=agora_ts_ms)
    m15_bruto = _fetch_bybit_klines_historico(symbol, '15',    9, fim_ts_ms=agora_ts_ms)
    m5_bruto  = _fetch_bybit_klines_historico(symbol, '5',     4, fim_ts_ms=agora_ts_ms)
    m1_bruto  = _fetch_bybit_klines_historico(symbol, '1',     1, fim_ts_ms=agora_ts_ms)

    mn, _  = _validar_e_limpar_candles(mn_bruto, 'M')
    w1, _  = _validar_e_limpar_candles(w1_bruto, 'W')
    d1, _  = _validar_e_limpar_candles(d1_bruto, 'D')
    h4, _  = _validar_e_limpar_candles(h4_bruto, '240')
    h1, _  = _validar_e_limpar_candles(h1_bruto, '60')
    m30, _ = _validar_e_limpar_candles(m30_bruto, '30')
    m15, _ = _validar_e_limpar_candles(m15_bruto, '15')
    m5, _  = _validar_e_limpar_candles(m5_bruto, '5')
    m1, _  = _validar_e_limpar_candles(m1_bruto, '1')

    novos_detectados = 0
    rejeicoes_diag = {}
    ultimo_rejeitado = None
    if len(m15) >= 40 and len(m5) >= 80:
        idx_inicio = max(60, len(m5) - 300)
        for i in range(idx_inicio, len(m5)):
            ts_corte = m5[i]['t']
            m5_ate_agora = m5[:i + 1]
            m15_ate_agora = [c for c in m15 if c['t'] <= ts_corte]
            d1_ate_agora = [c for c in d1 if c['t'] <= ts_corte]
            if len(m15_ate_agora) < 30:
                continue
            tf_map = {
                'MN': [c for c in mn if c['t'] <= ts_corte],
                'W1': [c for c in w1 if c['t'] <= ts_corte],
                'D1': d1_ate_agora,
                'H4': [c for c in h4 if c['t'] <= ts_corte],
                'H1': [c for c in h1 if c['t'] <= ts_corte],
                'M30': [c for c in m30 if c['t'] <= ts_corte],
                'M15': m15_ate_agora,
                'M5': m5_ate_agora,
                'M1': [c for c in m1 if c['t'] <= ts_corte],
            }
            try:
                r = avaliar_vortex_decision_layer_v2(
                    m15_ate_agora, m5_ate_agora, d1_ate_agora,
                    candles_por_tf=tf_map,
                    audit_pair=pair,
                )
            except Exception as e:
                print(f"[paper_trading_v2] erro na decisão MTF de {pair}: {e}")
                continue
            if not r['valid']:
                motivo = r.get('failure_reason') or 'DESCONHECIDO'
                rejeicoes_diag[motivo] = rejeicoes_diag.get(motivo, 0) + 1
                ultimo_rejeitado = r
                # PRÉ-ALERTA somente para o estado MAIS RECENTE do mercado.
                # Nunca envia os AGUARDANDO_RETESTE históricos percorridos pelo replay de 300 M5.
                if motivo == 'AGUARDANDO_RETESTE_ZONA' and i == len(m5) - 1:
                    try:
                        _paper_v2_tentar_prealerta(db_file, pair, r, agora_ts_ms)
                    except Exception as e_pre:
                        print(f"[paper_v2_prealert] falha isolada em {pair}: {e_pre}")
                continue
            # Telemetria paralela: não muda nenhuma decisão do Paper V2.
            try:
                telemetria_liquidity = _kairos_build_structural_liquidity_telemetry(tf_map, ts_corte, signal_result=r)
                telemetria_liquidity_json = json.dumps(telemetria_liquidity, ensure_ascii=False, separators=(',', ':'))
            except Exception as e_tel:
                print(f"[paper_trading_v2] telemetria estrutural indisponível em {pair}: {e_tel}")
                telemetria_liquidity_json = None
            try:
                with sqlite3.connect(db_file) as conn:
                    cursor = conn.execute('''
                        INSERT OR IGNORE INTO paper_trading_v2_sinais (
                            pair, direction, choch_timestamp, zone_type, zone_source,
                            zone_top, zone_bottom, choch_level, entry, sl, tp, rr,
                            tp_origem, sl_regra, reason, candle_confirmacao_ts,
                            detectado_em, status, spread_no_sinal, telemetria_liquidity, updated_at,
                            cohort, strategy_variant
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', 'NAO_MEDIDO', ?, ?, ?, ?)
                    ''', (
                        pair, r['direction'], r['choch_timestamp'], r['zone_type'], r['zone_source'],
                        r['zone_top'], r['zone_bottom'], r['choch_level'], r['entry'], r['sl'], r['tp'], r['rr'],
                        r['tp_origem'], r['sl_regra'], r['reason'], r['timestamp'],
                        agora_ts_ms, telemetria_liquidity_json, agora_ts_ms,
                        _paper_v2_classificar_cohort(r['timestamp']), PAPER_TRADING_V2_STRATEGY_VARIANT,
                    ))
                    conn.commit()
                    if cursor.rowcount > 0:
                        novos_detectados += 1
                        print(_paper_v2_diag_resumo(pair, r))
                        cohort_sinal = _paper_v2_classificar_cohort(r['timestamp'])
                        print(f"[paper_v2_cohort] {pair} cohort={cohort_sinal} event_ts={r['timestamp']} watermark={PAPER_TRADING_V2_FORWARD_WATERMARK_MS}")
                        try:
                            _paper_trading_v2_enviar_telegram(_formatar_mensagem_novo_sinal_paper_v2(pair, r, cohort=cohort_sinal))
                        except Exception as e_tg:
                            print(f"[paper_trading_v2] erro ao notificar novo sinal de {pair}: {e_tg}")
                        try:
                            with sqlite3.connect(db_file) as conn2:
                                conn2.execute(
                                    "UPDATE paper_trading_v2_sinais SET notificado_novo_sinal=1 WHERE id=?",
                                    (cursor.lastrowid,),
                                )
                                conn2.commit()
                        except Exception as e_flag:
                            print(f"[paper_trading_v2] erro ao marcar notificado_novo_sinal de {pair}: {e_flag}")
            except Exception as e:
                print(f"[paper_trading_v2] erro ao gravar sinal de {pair}: {e}")

    # Uma linha agregada por par/tick: evita spam de centenas de candles rejeitados,
    # mas mostra exatamente onde a matemática está travando.
    if rejeicoes_diag:
        top_rej = sorted(rejeicoes_diag.items(), key=lambda kv: kv[1], reverse=True)[:6]
        print(f"[paper_v2_funnel] {pair} novos={novos_detectados} rejeicoes={dict(top_rej)}")
        if novos_detectados == 0 and ultimo_rejeitado is not None:
            print(_paper_v2_diag_rejeicao(pair, ultimo_rejeitado))

    resolvidos = 0
    try:
        with sqlite3.connect(db_file) as conn:
            conn.row_factory = sqlite3.Row
            pendentes = conn.execute(
                "SELECT * FROM paper_trading_v2_sinais WHERE pair=? AND status='PENDING'", (pair,)
            ).fetchall()

        for sinal in pendentes:
            idx_candle_entrada = None
            for j, c in enumerate(m5):
                if c['t'] == sinal['candle_confirmacao_ts']:
                    idx_candle_entrada = j
                    break
            if idx_candle_entrada is None:
                idade_dias = (agora_ts_ms - sinal['choch_timestamp']) / 86400000
                if idade_dias > PAPER_TRADING_V2_EXPIRACAO_DIAS:
                    with sqlite3.connect(db_file) as conn:
                        conn.execute(
                            "UPDATE paper_trading_v2_sinais SET status='EXPIRED', updated_at=? WHERE id=?",
                            (agora_ts_ms, sinal['id']),
                        )
                        conn.commit()
                    try:
                        _paper_trading_v2_enviar_telegram(
                            _formatar_mensagem_resultado_paper_v2(sinal, 'EXPIRED', None, agora_ts_ms)
                        )
                    except Exception as e_tg:
                        print(f"[paper_trading_v2] erro ao notificar EXPIRED de {pair}: {e_tg}")
                    try:
                        with sqlite3.connect(db_file) as conn2:
                            conn2.execute(
                                "UPDATE paper_trading_v2_sinais SET notificado_resultado=1 WHERE id=?", (sinal['id'],)
                            )
                            conn2.commit()
                    except Exception as e_flag:
                        print(f"[paper_trading_v2] erro ao marcar notificado_resultado (EXPIRED) de {pair}: {e_flag}")
                continue

            candles_futuros = m5[idx_candle_entrada + 1:]
            direcao_lower = 'alta' if sinal['direction'] == 'LONG' else 'baixa'
            res = _resolver_gestao_2r_3r_be(
                candles_futuros, sinal['direction'], sinal['entry'], sinal['sl'], sinal['tp'],
                max_candles=len(candles_futuros),
            )
            evento = res['resultado']

            if evento in ('TP', 'SL', 'BE', 'AMBIGUO'):
                r_obtido = (3.0 if evento == 'TP' else (-1.0 if evento == 'SL' else None))
                ts_evento = None
                if res['candles_ate_resolucao'] and res['candles_ate_resolucao'] - 1 < len(candles_futuros):
                    ts_evento = candles_futuros[res['candles_ate_resolucao'] - 1]['t']
                with sqlite3.connect(db_file) as conn:
                    conn.execute('''
                        UPDATE paper_trading_v2_sinais
                        SET status=?, resultado_timestamp=?, candles_ate_evento=?,
                            r_obtido=?, mfe_pct=?, mae_pct=?, updated_at=?
                        WHERE id=?
                    ''', (evento, ts_evento, res['candles_ate_resolucao'], r_obtido,
                          res['mfe_pct'], res['mae_pct'], agora_ts_ms, sinal['id']))
                    conn.commit()
                resolvidos += 1
                try:
                    _paper_trading_v2_enviar_telegram(
                        _formatar_mensagem_resultado_paper_v2(sinal, evento, r_obtido, ts_evento)
                    )
                except Exception as e_tg:
                    print(f"[paper_trading_v2] erro ao notificar resultado de {pair}: {e_tg}")
                try:
                    with sqlite3.connect(db_file) as conn2:
                        conn2.execute(
                            "UPDATE paper_trading_v2_sinais SET notificado_resultado=1 WHERE id=?", (sinal['id'],)
                        )
                        conn2.commit()
                except Exception as e_flag:
                    print(f"[paper_trading_v2] erro ao marcar notificado_resultado de {pair}: {e_flag}")
            else:
                idade_dias = (agora_ts_ms - sinal['choch_timestamp']) / 86400000
                if idade_dias > PAPER_TRADING_V2_EXPIRACAO_DIAS:
                    with sqlite3.connect(db_file) as conn:
                        conn.execute(
                            "UPDATE paper_trading_v2_sinais SET status='EXPIRED', updated_at=? WHERE id=?",
                            (agora_ts_ms, sinal['id']),
                        )
                        conn.commit()
                    try:
                        _paper_trading_v2_enviar_telegram(
                            _formatar_mensagem_resultado_paper_v2(sinal, 'EXPIRED', None, agora_ts_ms)
                        )
                    except Exception as e_tg:
                        print(f"[paper_trading_v2] erro ao notificar EXPIRED de {pair}: {e_tg}")
                    try:
                        with sqlite3.connect(db_file) as conn2:
                            conn2.execute(
                                "UPDATE paper_trading_v2_sinais SET notificado_resultado=1 WHERE id=?", (sinal['id'],)
                            )
                            conn2.commit()
                    except Exception as e_flag:
                        print(f"[paper_trading_v2] erro ao marcar notificado_resultado (EXPIRED) de {pair}: {e_flag}")
    except Exception as e:
        print(f"[paper_trading_v2] erro ao resolver pendentes de {pair}: {e}")

    return {'pair': pair, 'novos_detectados': novos_detectados, 'resolvidos_neste_tick': resolvidos}


def paper_trading_v2_tick_todos_pares(db_file, pares=None, agora_ts_ms=None):
    """Roda paper_trading_v2_tick() (sem alteração) pra cada par.
    Erro num par NUNCA derruba os demais nem qualquer outro caminho do
    sistema — cada par é isolado em seu próprio try/except."""
    pares = pares or PARES_MONITORADOS_REPLAY
    resultados = {}
    for p in pares:
        try:
            resultados[p] = paper_trading_v2_tick(p, db_file, agora_ts_ms=agora_ts_ms)
        except Exception as e:
            resultados[p] = {'pair': p, 'erro': str(e)}
    return resultados


def paper_trading_v2_relatorio(db_file):
    """Telemetria completa — SOMENTE LEITURA da tabela própria de
    paper trading. Nunca escreve, nunca chama V2, nunca envia ordem."""
    with sqlite3.connect(db_file) as conn:
        conn.row_factory = sqlite3.Row
        todos = conn.execute("SELECT * FROM paper_trading_v2_sinais ORDER BY choch_timestamp ASC").fetchall()
        todos = [dict(r) for r in todos]

    total = len(todos)
    pendentes = [s for s in todos if s['status'] == 'PENDING']
    tp = [s for s in todos if s['status'] == 'TP']
    sl = [s for s in todos if s['status'] == 'SL']
    be = [s for s in todos if s['status'] == 'BE']
    ambiguo = [s for s in todos if s['status'] == 'AMBIGUO']
    expired = [s for s in todos if s['status'] == 'EXPIRED']

    # BE é resolução neutra do restante após TP1; não entra como win nem loss
    # no win-rate binário, mas é exposto separadamente no relatório.
    resolvidos = tp + sl
    rs = [s['r_obtido'] for s in resolvidos if s['r_obtido'] is not None]
    win_rate = round(100 * len(tp) / len(resolvidos), 2) if resolvidos else None
    expectancy = round(sum(rs) / len(rs), 4) if rs else None
    mediana_r = _percentil(sorted(rs), 50) if rs else None

    def bloco_direcao(lista_status):
        r_dir = [s['r_obtido'] for s in lista_status if s['status'] in ('TP', 'SL') and s['r_obtido'] is not None]
        wins = sum(1 for s in lista_status if s['status'] == 'TP')
        losses = sum(1 for s in lista_status if s['status'] == 'SL')
        n_resolvido = wins + losses
        return {
            'sinais': len(lista_status), 'tp': wins, 'sl': losses,
            'wr': round(100 * wins / n_resolvido, 2) if n_resolvido else None,
            'expectancy': round(sum(r_dir) / len(r_dir), 4) if r_dir else None,
            'mediana_R': _percentil(sorted(r_dir), 50) if r_dir else None,
        }

    long_sinais = [s for s in todos if s['direction'] == 'LONG']
    short_sinais = [s for s in todos if s['direction'] == 'SHORT']

    por_par = {}
    for s in todos:
        por_par.setdefault(s['pair'], []).append(s)
    resultado_por_par = {p: bloco_direcao(lista) for p, lista in por_par.items()}

    cronologico = sorted([s for s in todos if s['status'] in ('TP', 'SL')], key=lambda s: s['choch_timestamp'])
    max_win, max_loss, cur_win, cur_loss = 0, 0, 0, 0
    for s in cronologico:
        if s['status'] == 'TP':
            cur_win += 1
            cur_loss = 0
        else:
            cur_loss += 1
            cur_win = 0
        max_win = max(max_win, cur_win)
        max_loss = max(max_loss, cur_loss)

    resultado_diario = {}
    for s in resolvidos:
        dia = datetime.fromtimestamp(s['choch_timestamp'] / 1000, tz=timezone.utc).strftime('%Y-%m-%d')
        resultado_diario.setdefault(dia, []).append(s['r_obtido'])
    resultado_diario_agregado = {
        dia: {'n': len(rs_dia), 'soma_R': round(sum(rs_dia), 3)} for dia, rs_dia in resultado_diario.items()
    }

    return {
        'total_sinais': total, 'pendentes': len(pendentes), 'tp': len(tp), 'sl': len(sl), 'be': len(be),
        'ambiguo': len(ambiguo), 'expired': len(expired),
        'win_rate_pct': win_rate, 'expectancy_R': expectancy, 'mediana_R': mediana_r,
        'max_win_streak': max_win, 'max_loss_streak': max_loss,
        'LONG': bloco_direcao(long_sinais), 'SHORT': bloco_direcao(short_sinais),
        'resultado_por_par': resultado_por_par,
        'resultado_diario': resultado_diario_agregado,
        'nota_spread': 'spread_no_sinal sempre NAO_MEDIDO — candles Bybit são OHLC, sem bid/ask disponível.',
        'nota_custos': 'Resultado 100% BRUTO — nenhum fee/slippage/funding foi simulado ou inventado.',
        'nota_metodologica': (
            'FORWARD TEST / PAPER TRADING — 100% experimental, ZERO dinheiro real, ZERO ordem '
            'enviada a qualquer exchange. Reaproveita avaliar_vortex_decision_layer_v2() e '
            '_resolver_gestao_2r_3r_be() para gestão 2R→BE→3R. BE fica separado e sem R realizado porque o tamanho da parcial ainda não foi definido. Tabela isolada '
            '(paper_trading_v2_sinais), nunca compartilhada com produção.'
        ),
    }


@explicacao_bp.route("/kairos_v2/paper_trading_tick", methods=["GET"])
def paper_trading_v2_tick_endpoint():
    """
    Roda paper_trading_v2_tick_todos_pares() SINCRONAMENTE (rápido —
    só janela curta de lookback, não replay histórico completo).
    Chamar periodicamente (ex: a cada fechamento de M5, via cron
    externo/Railway scheduled job) para manter o paper trading ativo.
    NUNCA envia ordem.

    PROTEGIDO por segredo — lido da variável de ambiente
    PAPER_TRADING_TICK_SECRET (nunca hardcoded, nunca versionado).
    Aceita o segredo via header 'X-Paper-Tick-Secret' (preferencial —
    não fica em logs de acesso nem em histórico de navegador) ou via
    query param '&token=' (fallback, pra serviços de cron gratuitos
    que só suportam URL simples, sem header customizado).

    Uso: ?confirm=RODAR_PAPER_TICK&token=<segredo>
    ou header: X-Paper-Tick-Secret: <segredo>

    FAIL-CLOSED: se PAPER_TRADING_TICK_SECRET não estiver configurado
    no ambiente, o endpoint recusa TODAS as chamadas (nunca abre
    acesso público por omissão).
    """
    segredo_configurado = os.environ.get('PAPER_TRADING_TICK_SECRET')
    if not segredo_configurado:
        return jsonify({
            "erro": "endpoint desabilitado — variável de ambiente PAPER_TRADING_TICK_SECRET não configurada",
            "como_resolver": "defina PAPER_TRADING_TICK_SECRET nas variáveis de ambiente do Railway antes de usar este endpoint",
        }), 503

    segredo_recebido = request.headers.get('X-Paper-Tick-Secret') or request.args.get('token')
    if not segredo_recebido or segredo_recebido != segredo_configurado:
        return jsonify({"erro": "não autorizado"}), 401

    if request.args.get('confirm') != 'RODAR_PAPER_TICK':
        return jsonify({
            "erro": "endpoint protegido contra chamada acidental",
            "como_usar": "adiciona &confirm=RODAR_PAPER_TICK na URL",
        }), 400

    db_file = _db_file_explicacao()
    init_paper_trading_v2_db(db_file)
    try:
        resultado = paper_trading_v2_tick_todos_pares(db_file)
        return jsonify({"status": "ok", "resultados_por_par": resultado})
    except Exception as e:
        return jsonify({"erro": f"erro no tick de paper trading: {e}"}), 500


@explicacao_bp.route("/kairos_v2/paper_trading_relatorio", methods=["GET"])
def paper_trading_v2_relatorio_endpoint():
    """Telemetria completa do paper trading — somente leitura."""
    db_file = _db_file_explicacao()
    init_paper_trading_v2_db(db_file)
    try:
        return jsonify(paper_trading_v2_relatorio(db_file))
    except Exception as e:
        return jsonify({"erro": f"erro ao gerar relatório: {e}"}), 500


def paper_trading_v2_export_completo(db_file, limit=None, offset=None, desde_ts_ms=None):
    """
    Export somente-leitura de TODOS os registros crus da tabela
    paper_trading_v2_sinais — sem nenhuma agregação, sem nenhum
    cálculo, sem nenhuma transformação de dados (diferente de
    paper_trading_v2_relatorio(), que agrega estatísticas). Serve para
    autópsia manual (planilha/notebook externo) dos sinais já
    detectados/resolvidos pelo paper trading v2.

    Reaproveita a MESMA tabela paper_trading_v2_sinais já usada por
    paper_trading_v2_tick() e paper_trading_v2_relatorio() — não cria
    tabela nova, não altera nenhum registro (só SELECT, nunca UPDATE/
    INSERT/DELETE).

    Filtros OPCIONAIS — nenhum deles muda a natureza da query base
    ("SELECT * FROM paper_trading_v2_sinais ORDER BY choch_timestamp
    ASC"), só restringem o conjunto retornado:
    - desde_ts_ms: só sinais com choch_timestamp >= desde_ts_ms
    - limit: número máximo de linhas retornadas
    - offset: pula as N primeiras linhas (só tem efeito junto com limit)
    """
    with sqlite3.connect(db_file) as conn:
        conn.row_factory = sqlite3.Row
        query = "SELECT * FROM paper_trading_v2_sinais"
        params = []
        if desde_ts_ms is not None:
            query += " WHERE choch_timestamp >= ?"
            params.append(desde_ts_ms)
        query += " ORDER BY choch_timestamp ASC"
        if limit is not None:
            query += " LIMIT ?"
            params.append(limit)
            if offset is not None:
                query += " OFFSET ?"
                params.append(offset)
        rows = conn.execute(query, params).fetchall()
        sinais = [dict(r) for r in rows]

    return {"total": len(sinais), "sinais": sinais}


@explicacao_bp.route("/kairos_v2/paper_trading_export", methods=["GET"])
def paper_trading_v2_export_endpoint():
    """
    Export somente-leitura de TODOS os registros crus da tabela
    paper_trading_v2_sinais, para autópsia manual dos sinais já
    detectados/resolvidos. NÃO altera nenhum registro (só SELECT).

    Mesmo padrão de autenticação de paper_trading_v2_tick_endpoint():
    segredo lido de PAPER_TRADING_TICK_SECRET (nunca hardcoded), aceito
    via header 'X-Paper-Tick-Secret' (preferencial) ou query param
    '&token=' (fallback). FAIL-CLOSED: se a variável de ambiente não
    estiver configurada, recusa TODAS as chamadas.

    Diferença deliberada em relação ao tick: este endpoint é somente
    leitura, então NÃO exige '&confirm=RODAR_PAPER_TICK' — essa trava
    existe no tick para evitar disparo acidental de um ciclo de
    detecção/gravação; aqui não há nada a disparar, só consulta.

    Uso: ?token=<segredo>
    ou header: X-Paper-Tick-Secret: <segredo>
    Opcional: &limit=500&offset=0&desde_ts_ms=1700000000000
    """
    segredo_configurado = os.environ.get('PAPER_TRADING_TICK_SECRET')
    if not segredo_configurado:
        return jsonify({
            "erro": "endpoint desabilitado — variável de ambiente PAPER_TRADING_TICK_SECRET não configurada",
            "como_resolver": "defina PAPER_TRADING_TICK_SECRET nas variáveis de ambiente do Railway antes de usar este endpoint",
        }), 503

    segredo_recebido = request.headers.get('X-Paper-Tick-Secret') or request.args.get('token')
    if not segredo_recebido or segredo_recebido != segredo_configurado:
        return jsonify({"erro": "não autorizado"}), 401

    limit_param = request.args.get('limit')
    offset_param = request.args.get('offset')
    desde_ts_ms_param = request.args.get('desde_ts_ms')

    limit = int(limit_param) if limit_param else None
    offset = int(offset_param) if offset_param else None
    desde_ts_ms = int(desde_ts_ms_param) if desde_ts_ms_param else None

    db_file = _db_file_explicacao()
    init_paper_trading_v2_db(db_file)
    try:
        resultado = paper_trading_v2_export_completo(db_file, limit=limit, offset=offset, desde_ts_ms=desde_ts_ms)
        return jsonify(resultado)
    except Exception as e:
        return jsonify({"erro": f"erro no export de paper trading: {e}"}), 500


# ═══════════════════════════════════════════════════════════════════════
# paper_trading_v2_diagnostico_bias — item aprovado do ticket. SOMENTE
# DIAGNÓSTICO/LEITURA — não escreve nada, não altera nenhuma tabela,
# não decide nada. Reaproveita EXCLUSIVAMENTE
# avaliar_vortex_decision_layer_v2() (SEM ALTERAÇÃO NENHUMA) sobre a
# MESMA janela/metodologia que paper_trading_v2_tick usa, mas em vez
# de gravar sinais, conta a distribuição de BIAS e, pra ciclos com
# BIAS=SHORT especificamente, em qual etapa cada avaliação parou —
# exatamente pra responder "existiu BIAS SHORT e, se sim, onde foi
# eliminado?" sem usar resultado futuro pra decidir nada (cada ciclo
# é avaliado isoladamente e causalmente, igual ao replay/paper já
# aprovados).
# ═══════════════════════════════════════════════════════════════════════

