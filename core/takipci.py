# -*- coding: utf-8 -*-
"""TAKİPÇİ — MAVİ (EMA50) / PEMBE (HULL9) çizgi kuralı (5 dk).

KULLANICI KURALI (2026-11-29, 5 dk periyot)

Grafik çizgileri ve renkleri (ALGO-GRAF ile aynı eşleme):
    TURUNCU = EMA20        #f7a35c
    MAVİ    = EMA50        #4fc3f7  (açık mavi / turkuaz)
    PEMBE   = HULL 9       #ff8fb1
    YEŞİL   = VWMA20       #7dd6a0  (açık yeşil / mint)

    EMA200 ve SMA200 grafikte yoktur ve hiçbir kuralda kullanılmaz.

Kurallar (iki kuraldan hangisi geçerliyse o yön; pozisyon kapatılıp
geçiş yapılır):

  SHORT : MAVİ (EMA50) DÖRT çizginin de ÜSTÜNDE olduğu sürece
          (mavi en üstte) SHORT açık kalır.
  LONG  : PEMBE (HULL9) MAVİ'nin ÜSTÜNE çıktığında (en üste çıkıp
          mavinin üstünde kaldığında) VEYA PEMBE hem YEŞİL (VWMA20)
          hem TURUNCU (EMA20) çizgisinin ÜSTÜNE çıktığında LONG aç.
  GEÇİŞ : İki kuraldan hangisi geçerliyse mevcut pozisyon kapatılır ve
          o yöne geçilir. LONG koşulu ile SHORT koşulu aynı barda
          birlikte sağlanırsa (mavi en üstte ama PEMBE yeşil+turuncu
          üstüne çıkmışsa) LONG önceliklidir.
  NÖTR  : İki kural da sağlanmıyorsa pozisyon kapatılır, yeni pozisyon
          açılmaz (nakitte bekle).

Çıkış ayrı bir "değme" kuralı DEĞİLDİR: yön, karşı kural geçerli olana
kadar korunur; karşı kural geçerli olunca pozisyon kapatılıp ters yöne
geçilir. Kural serisi NEDENSELDİR: i. bar yalnızca 0..i barlarına bakar.

ÜÇ VARYANT (ALGO-GRAF ile aynı desen):
    takipci       : iki yön — LONG ve SHORT birlikte (sırayla)
    takipci_long  : yalnız LONG
    takipci_short : yalnız SHORT

YÜRÜTME KATMANI (`paper._algograf`) bu modlarda da geçerlidir:
  * ZARAR FRENİ: net zarar `PAPER_ALGOGRAF_LOSS_USD` (varsayılan 5$) olunca
    pozisyon kapanır. Kapanış sonrası bekleme = arayüzdeki "Min. bekleme"
    (0 = bekleme yok).
  * KÂR BANKASI: açık kâr `PAPER_ALGOGRAF_BANK_USD` (varsayılan 10$) olunca
    pozisyon kapanır, NET kârın TAMAMI cüzdana (bakiyeye) yazılır ve aynı
    yönde, aynı ana para × kaldıraç notional ile ANINDA yeniden girilir
    (pozisyon kaybolmaz; bankalanan kâr pozisyonu büyütmez).
  * KORUYUCU STOP bu modlarda KAPALIDIR; çıkış kuraldan, kâr bankasından
    veya zarar freninden gelir.
  * TÜM aç/kapa LIMIT (maker) sayılır: komisyon düşer.
"""
from __future__ import annotations

import math
from typing import Optional

import numpy as np

import config
from core.algograf import LINE_KEYS

# Kullanıcı isteğindeki üç varyant.
MODES: tuple[str, ...] = ("takipci", "takipci_long", "takipci_short")

LABELS: tuple[str, ...] = ("AL", "SAT", "NÖTR", "AL-KAPAT", "SAT-KAPAT")


def is_takipci_mode(mode: object) -> bool:
    """Mod TAKİPÇİ ailesinden mi?"""
    return str(mode or "").strip() in MODES


def side_for_mode(mode: object) -> Optional[int]:
    """Varyantın izin verdiği yön: +1 long-only, -1 short-only, None iki yön."""
    m = str(mode or "").strip()
    if m == "takipci_long":
        return 1
    if m == "takipci_short":
        return -1
    return None


def touch_ratio() -> float:
    """Aynı seviye / ölü bant toleransı (fiyat oranı). Varsayılan 0 = sıkı."""
    try:
        return max(0.0, float(getattr(config, "PAPER_TAKIPCI_TOUCH", 0.0)))
    except (TypeError, ValueError):
        return 0.0


def _above(a: float, b: float, eps: float) -> bool:
    return a > b + eps


def _below(a: float, b: float, eps: float) -> bool:
    return a < b - eps


def conditions(t: float, mavi: float, pembe: float, yesil: float,
               eps: float) -> dict[str, bool]:
    """Bir barın TAKİPÇİ koşulları.

    t=TURUNCU(EMA20), mavi=MAVİ(EMA50), pembe=HULL9, yesil=YEŞİL(VWMA20).

    * ``short_on``  : MAVİ dört çizginin de üstünde (mavi en üstte).
    * ``long_top``  : PEMBE MAVİ'nin üstünde (pembe en üste çıkmış).
    * ``long_cross``: PEMBE hem YEŞİL hem TURUNCU'nun üstünde.
    * ``long_on``   : long_top VEYA long_cross (LONG önceliklidir).
    """
    # SHORT: MAVİ (EMA50) en üstte — dört çizginin de üstünde.
    short_on = (_above(mavi, t, eps) and _above(mavi, yesil, eps)
                and _above(mavi, pembe, eps))
    # LONG: PEMBE MAVİ'nin üstünde VEYA PEMBE yeşil + turuncu üstünde.
    long_top = _above(pembe, mavi, eps)
    long_cross = _above(pembe, yesil, eps) and _above(pembe, t, eps)
    long_on = long_top or long_cross
    return {"short_on": short_on, "long_on": long_on,
            "long_top": long_top, "long_cross": long_cross}


def _arrays(ma_series: dict) -> Optional[tuple]:
    try:
        return tuple(np.asarray(ma_series[k], dtype=float)
                     for k in (LINE_KEYS["TURUNCU"], LINE_KEYS["MAVİ"],
                               LINE_KEYS["PEMBE"], LINE_KEYS["YEŞİL"]))
    except (KeyError, TypeError):
        return None


def target_at(t: float, mavi: float, pembe: float, yesil: float,
              eps: float, *, side: Optional[int] = None) -> int:
    """Bir barın hedef pozisyonu: +1 LONG, -1 SHORT, 0 düz.

    LONG koşulu SHORT koşulundan önce kontrol edilir: mavi en üstte olsa
    bile PEMBE yeşil + turuncu üstüne çıkmışsa LONG geçerlidir.
    ``side`` verilirse yalnız o yöne izin verilir.
    """
    c = conditions(t, mavi, pembe, yesil, eps)
    hedef = 1 if c["long_on"] else (-1 if c["short_on"] else 0)
    if side is not None:
        yon = 1 if int(side) > 0 else -1
        if hedef != yon:
            hedef = 0
    return hedef


def series(ma_series: dict, *, side: Optional[int] = None,
           touch: Optional[float] = None) -> list[str]:
    """Bar başına TAKİPÇİ kararı (pozisyona duyarlı).

    `ma_series`: analysis.TimeframeAnalysis.ma_series (ema20/ema50/hma/vwma
    okunur; ema200/sma200 kullanılmaz).

    `side`: +1 yalnız LONG, -1 yalnız SHORT, None iki yön. `paper.py` ve
    `service.py` AYNI fonksiyonu çağırır; canlı, geriye dönük test ve grafik
    yıldızları birebir aynı kararı gösterir.

    Seri NEDENSELDİR: i. bar yalnızca 0..i barlarına bakar.
    """
    arrs = _arrays(ma_series)
    if arrs is None:
        return []
    t_a, m_a, p_a, y_a = arrs
    n = min(len(t_a), len(m_a), len(p_a), len(y_a))
    if n <= 0:
        return []
    eps_oran = touch_ratio() if touch is None else max(0.0, float(touch))
    yon = 0 if side is None else (1 if int(side) > 0 else -1)

    out: list[str] = []
    state = 0              # +1 LONG, -1 SHORT, 0 düz

    for i in range(n):
        t = float(t_a[i])
        mavi = float(m_a[i])
        pembe = float(p_a[i])
        yesil = float(y_a[i])
        if not all(math.isfinite(x) for x in (t, mavi, pembe, yesil)) \
                or t <= 0:
            out.append("NÖTR")
            continue
        eps = abs(t) * eps_oran
        hedef = target_at(t, mavi, pembe, yesil, eps,
                          side=(yon if yon != 0 else None))

        if hedef == state:
            # Yön değişmedi: mevcut kararı sürdür.
            out.append("AL" if state > 0 else "SAT" if state < 0 else "NÖTR")
            continue

        # Yön değişti: mevcut pozisyonu kapat, yeni yöne geç.
        if hedef > 0:
            out.append("AL")
        elif hedef < 0:
            out.append("SAT")
        else:
            out.append("AL-KAPAT" if state > 0 else "SAT-KAPAT")
        state = hedef

    return out


def label_at(ma_series: dict, idx: int, *,
             side: Optional[int] = None) -> str:
    """Tek barın kararı (seri baştan üretilir; nedensel)."""
    s = series(ma_series, side=side)
    if 0 <= int(idx) < len(s):
        return s[int(idx)]
    return "NÖTR"


def summary() -> dict:
    """Test/araştırma için özet."""
    return {
        "modes": list(MODES),
        "labels": list(LABELS),
        "lines": {k: v for k, v in LINE_KEYS.items()},
        "touch": touch_ratio(),
    }
