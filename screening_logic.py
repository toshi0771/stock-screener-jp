# -*- coding: utf-8 -*-
"""スクリーニングの判定ロジック（通信なし・numpyのみ）

本番（daily_data_collection.py）と検証（analysis/compare_logic.py）が
同じ関数を使うため、検証した条件がそのまま本番で動く。

各関数は古い順の配列 o, h, l, c, v（始値・高値・安値・終値・出来高）を受け取り、
末尾を「当日」として判定する。戻り値は (結果dict または None, 落ちた理由)。
しきい値は下の BB / PB だけを変更すればよい。
"""
import numpy as np

# ── ボリンジャー: 静かな持ち合いからの±3σ放れ ──────────────
BB = {
    "min_bars": 65,            # 必要な最小営業日数
    "base_days": 40,           # 持ち合いとみなす期間（当日は含めない）
    "box_max_pct": 12.0,       # 持ち合い期間の終値の値幅（高値÷安値-1）上限
    "atr_max_pct": 2.5,        # 1日の平均的な値動き（ATR20÷株価）上限 = 高ボラ銘柄を除外
    "drift_max_pct": 6.0,      # 持ち合い期間の前半平均→後半平均の変化上限（絶対値）
    "move_min_pct": 1.5,       # 当日の値動きの下限（ほぼ動かない銘柄の誤検出を除外）
    "move_max_pct": 15.0,      # 当日の値動きの上限（TOB等の飛びつきを除外）
    "volume_min_ratio": 1.5,   # 出来高 ÷ 直前20日平均
    "turnover_min_yen": 3e7,   # 直前20日の平均売買代金
    "include_lower": True,     # -3σ（持ち合い下放れ）も検出するか
}

# ── 200日新高値押し目: きれいなジグザグ上昇の押し目 ─────────
PB = {
    "min_bars": 200,           # 必要な最小営業日数（200日高値を正しく出すため）
    "high_within_days": 40,    # 200日高値をつけてからの営業日数の上限
    "pullback_min_pct": 4.0,   # 高値からの押しの下限
    "pullback_max_pct": 18.0,  # 高値からの押しの上限
    "trend_days": 120,         # トレンドのきれいさを見る期間
    "r2_min": 0.75,            # 株価（対数）と直線の当てはまり。1に近いほどきれいな上昇
    "gain_min_pct": 12.0,      # trend_days 間の上昇率（直線で測定）の下限
    "surge10_max_pct": 15.0,   # 直近1か月の中で「2週間」での最大上昇率の上限
    "surge21_max_pct": 22.0,   # 直近1か月の中で「1か月」での最大上昇率の上限
    "day_jump_max_pct": 9.0,   # 直近1か月の1日の最大上昇率の上限
    "ema50_rise_min_pct": 3.0, # EMA50の20営業日の上昇率の下限
    "ema50_dip_days": 60,      # EMA50に下降カーブがないかを見る期間
    "ema50_dip_max_pct": 0.5,  # 上の期間にEMA50が山から下がった幅の上限
    "zigzag_min_pct": 4.0,     # ジグザグの1波とみなす最小の値幅
    "zigzag_atr_mult": 2.0,    # 同上（ATRの何倍か。大きいほうを採用）
    "turnover_min_yen": 3e7,   # 直前20日の平均売買代金
}


def ema(x, span):
    a = 2.0 / (span + 1)
    out = np.empty(len(x))
    p = out[0] = float(x[0])
    for i in range(1, len(x)):
        p = a * float(x[i]) + (1 - a) * p
        out[i] = p
    return out


def atr_pct(h, l, c, n=20):
    """直近n日の平均的な値動き（真の値幅の平均 ÷ 終値, %）"""
    hh, ll, pc = h[-n:], l[-n:], c[-n - 1:-1]
    tr = np.maximum(hh - ll, np.maximum(np.abs(hh - pc), np.abs(ll - pc)))
    return float(tr.mean() / c[-1] * 100)


def zigzag(h, l, pct):
    """高値・安値の折り返し点を古い順に返す [('H'|'L', 位置, 価格)]。

    pct% 以上反対に動いて初めて確定とする。末尾のまだ確定していない波は含めない。
    """
    piv, k = [], 1 + pct / 100.0
    hi_i = lo_i = 0
    direction = 0
    for i in range(1, len(h)):
        if direction >= 0 and h[i] > h[hi_i]:
            hi_i = i
        if direction <= 0 and l[i] < l[lo_i]:
            lo_i = i
        if direction >= 0 and i > hi_i and h[hi_i] >= l[i] * k:
            piv.append(("H", hi_i, float(h[hi_i])))
            direction, lo_i = -1, i
        elif direction <= 0 and i > lo_i and h[i] >= l[lo_i] * k:
            piv.append(("L", lo_i, float(l[lo_i])))
            direction, hi_i = 1, i
    return piv


def has_split_gap(c):
    """株式分割・併合が調整されずに混ざった段差があるか。

    前日300円以上なら値幅制限は27%以下なので、それを超える段差は
    （ごくまれな制限拡大を除き）データの継ぎ目とみなせる。
    """
    p, q = c[:-1], c[1:]
    ok = p >= 300
    r = q[ok] / p[ok]
    return bool(np.any((r <= 0.70) | (r >= 1.40)))


def bollinger_breakout(o, h, l, c, v, p=BB):
    n = p["base_days"]
    if len(c) < p["min_bars"]:
        return None, "データ不足"
    w = c[-20:]
    sma, sd = float(w.mean()), float(w.std(ddof=1))
    up, lo = sma + 3 * sd, sma - 3 * sd
    close = float(c[-1])
    if sd <= 0 or not (close >= up or close <= lo):
        return None, "±3σ未到達"
    side = "upper" if close >= up else "lower"
    if side == "lower" and not p["include_lower"]:
        return None, "-3σは対象外"

    # 以下の「持ち合い」の判定に当日は含めない（放れた日の値動きで判定が崩れるため）
    bc = c[-n - 1:-1]
    box_hi, box_lo = float(bc.max()), float(bc.min())
    box = (box_hi / box_lo - 1) * 100
    if box > p["box_max_pct"]:
        return None, "持ち合いの値幅が広い"
    atr = atr_pct(h[:-1], l[:-1], c[:-1])
    if atr > p["atr_max_pct"]:
        return None, "ボラティリティが高い"
    half = n // 2
    if abs(bc[half:].mean() / bc[:half].mean() - 1) * 100 > p["drift_max_pct"]:
        return None, "横ばいでない"

    move = (close / float(c[-2]) - 1) * 100
    if not p["move_min_pct"] <= abs(move) <= p["move_max_pct"] or (move > 0) != (side == "upper"):
        return None, "当日の値動きが範囲外"
    if (side == "upper" and close <= box_hi) or (side == "lower" and close >= box_lo):
        return None, "持ち合いの内側"
    if float((c[-21:-1] * v[-21:-1]).mean()) < p["turnover_min_yen"]:
        return None, "売買代金が少ない"
    vol_ratio = float(v[-1]) / max(float(v[-21:-1].mean()), 1.0)
    if vol_ratio < p["volume_min_ratio"]:
        return None, "出来高が増えていない"
    return {"side": side, "sma20": sma, "upper3": up, "lower3": lo, "box_pct": box,
            "atr_pct": atr, "move_pct": move, "vol_ratio": vol_ratio}, "検出"


def trend_pullback(o, h, l, c, v, p=PB):
    if len(c) < p["min_bars"]:
        return None, "データ不足"
    close = float(c[-1])
    win = h[-200:]
    hi_pos = len(win) - 1 - int(np.argmax(win[::-1]))
    high = float(win[hi_pos])
    since = len(win) - 1 - hi_pos
    if since > p["high_within_days"]:
        return None, "最近の新高値がない"
    pull = (high - close) / high * 100
    if not p["pullback_min_pct"] <= pull <= p["pullback_max_pct"]:
        return None, "押しの深さが範囲外"

    # 急騰の除外: 直近1か月のどこかで急に上げた銘柄
    s10 = max(c[i] / c[i - 10:i].min() - 1 for i in range(len(c) - 21, len(c))) * 100
    s21 = max(c[i] / c[i - 21:i].min() - 1 for i in range(len(c) - 21, len(c))) * 100
    jump = float((c[-21:] / c[-22:-1]).max() - 1) * 100
    if s10 > p["surge10_max_pct"] or s21 > p["surge21_max_pct"] or jump > p["day_jump_max_pct"]:
        return None, "直近に急騰"

    # きれいな上昇か: 対数株価の直線への当てはまりと傾き
    n = p["trend_days"]
    y, x = np.log(c[-n:]), np.arange(n)
    slope, icpt = np.polyfit(x, y, 1)
    r2 = 1 - float(((y - (slope * x + icpt)) ** 2).sum() / max(((y - y.mean()) ** 2).sum(), 1e-12))
    gain = (float(np.exp(slope * (n - 1))) - 1) * 100
    if gain < p["gain_min_pct"]:
        return None, "上昇が弱い"
    if r2 < p["r2_min"]:
        return None, "上昇がきれいでない"

    e10, e20, e50 = ema(c, 10), ema(c, 20), ema(c, 50)
    rise = (e50[-1] / e50[-21] - 1) * 100
    if rise < p["ema50_rise_min_pct"] or e20[-1] <= e50[-1]:
        return None, "EMAの並び・傾き"
    # EMA50が下降カーブ: 今日または直近5日で下向き、もしくは期間内に下がった場面がある
    m50 = e50[-p["ema50_dip_days"]:]
    dip = float((1 - m50 / np.maximum.accumulate(m50)).max()) * 100
    if e50[-1] <= e50[-2] or e50[-1] <= e50[-6] or dip > p["ema50_dip_max_pct"]:
        return None, "EMA50が下降カーブ"
    touched = [k for k, e in (("10EMA", e10), ("20EMA", e20), ("50EMA", e50))
               if l[-1] <= e[-1] <= h[-1] and close >= e[-1]]
    if not touched:
        return None, "EMAタッチなし"

    # ジグザグ: 直近2つの山と谷がどちらも切り上がり、直前の谷を割っていない
    th = max(p["zigzag_min_pct"], p["zigzag_atr_mult"] * atr_pct(h, l, c))
    piv = zigzag(h[-n:], l[-n:], th)
    highs = [q[2] for q in piv if q[0] == "H"]
    lows = [q[2] for q in piv if q[0] == "L"]
    if len(highs) < 2 or len(lows) < 2 or highs[-1] <= highs[-2] or lows[-1] <= lows[-2] \
            or l[-1] <= lows[-1]:
        return None, "ジグザグ上昇でない"
    if float((c[-21:-1] * v[-21:-1]).mean()) < p["turnover_min_yen"]:
        return None, "売買代金が少ない"
    return {"high": high, "since_high": since, "pullback_pct": pull, "touched": touched,
            "ema10": float(e10[-1]), "ema20": float(e20[-1]), "ema50": float(e50[-1]),
            "r2": r2, "gain_pct": gain, "surge10": s10, "surge21": s21}, "検出"
