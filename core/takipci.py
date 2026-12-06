# -*- coding: utf-8 -*-
"""TAKİPÇİ — MAVİ (EMA50) / PEMBE (HULL9) çizgi kuralı (5 dk).

KULLANICI KURALI (2026-11-30, 5 dk periyot)

Grafik çizgileri ve renkleri (ALGO-GRAF ile aynı eşleme):
    TURUNCU = EMA20        #f7a35c
    MAVİ    = EMA50        #4fc3f7  (açık mavi / turkuaz)
    PEMBE   = HULL 9       #ff8fb1
    YEŞİL   = VWMA20       #7dd6a0  (açık yeşil / mint)

    EMA200 ve SMA200 grafikte yoktur ve hiçbir kuralda kullanılmaz.

SHORT
  * MAVİ (EMA50) EN ÜSTTE ve PEMBE (HULL9) iki hızlı çizginin
    (YEŞİL + TURUNCU) ALTINDA olduğu sürece SHORT açık kalır.
  * PEMBE yukarı yönlü çıkmaya başlayıp iki hızlı çizgiyi de yukarı
    kestiğinde (artık ikisinin de üstünde olduğunda) SHORT kapatılır
    ve AYNI ANDA LONG açılır.

LONG
  * PEMBE MAVİ + TURUNCU + YEŞİL üçünün de ÜSTÜNDE olduğu sürece
    LONG açık kalır.
  * PEMBE en üstteyken aşağı yönlü diş yapıp iki hızlı çizginin de
    ALTINA indiğinde LONG kapatılır ve AYNI ANDA SHORT açılır.

GEÇİŞ (kullanıcı kuralı)
  * Bir pozisyonun KAPANIŞI diğerinin AÇILIŞIDIR: SHORT kapanınca
    LONG, LONG kapanınca SHORT açılır; arada nakit bekleme yoktur.
  * İki hızlı çizgi arasındaki ölü bantta (PEMBE çizgiler arasında)
    mevcut yön KORUNUR; bu bantta sürekli aç/kapa (komisyon) olmaz.
  * Düz (pozisyon yok) iken: PEMBE üç çizginin de üstündeyse LONG,
    MAVİ en üstte ve PEMBE iki hızlı çizginin de altındaysa SHORT;
    aksi halde NÖTR (bekle).

Kural serisi NEDENSELDİR: i. bar yalnızca 0..i barlarına bakar.

TEPE/DİP KIRILIMI ERKEN ÇIKIŞI (2026-12-06)
  * Normal kural PEMBE iki hızlı çizgiyi kesene kadar beklediği için
    tepe/dip dönüşünde kârın büyük kısmı geri veriliyordu (kullanıcı
    15m grafik bildirimi: LONG tepede, SHORT dipte dönüyor).
  * Açık pozisyonda PEMBE'nin zirvesi/dibi izlenir. PEMBE son
    `REV_LOOKBACK` bardaki ortalama adımının LONG için
    `REV_GIVEBACK_LONG`, SHORT için `REV_GIVEBACK_SHORT` katı kadar
    zirveden geri döner / dipten yükselir VE eğimi son `REV_SLOPE_BARS`
    barda ters yöndeyse pozisyon AL-KAPAT / SAT-KAPAT ile kapatılır.
    Böylece dönüş geometrisi (zirve/dip + eğim) kullanılır; normal
    kesişim beklenmez.
  * Erken çıkıştan sonra aynı yöne hemen girilmez: PEMBE eski zirveyi
    aşar (LONG) / eski dibin altına iner (SHORT) veya dizilim bozulursa
    kilit açılır. Ters yön yalnız normal kesişim onayıyla açılır.
  * `PAPER_TAKIPCI_REVERSAL_EXIT=False` eski davranışı birebir korur.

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

    * ``short_entry``: MAVİ en üstte VE PEMBE iki hızlı çizginin de altında.
    * ``long_entry`` : PEMBE üç çizginin de (MAVİ + TURUNCU + YEŞİL) üstünde.
    * ``short_exit`` : PEMBE iki hızlı çizgiyi de yukarı geçti (SHORT -> LONG).
    * ``long_exit``  : PEMBE iki hızlı çizginin de altına indi (LONG -> SHORT).

    İki hızlı çizgi arasındaki bantta iki çıkış koşulu da YANLIŞTIR; bu
    yüzden mevcut yön korunur (titreme/aşırı işlem önlenir).
    """
    # SHORT girişi: MAVİ (EMA50) en üstte, PEMBE iki hızlı çizginin altında.
    mavi_top = (_above(mavi, t, eps) and _above(mavi, yesil, eps)
                and _above(mavi, pembe, eps))
    pembe_bottom = (_below(pembe, t, eps) and _below(pembe, yesil, eps))
    short_entry = mavi_top and pembe_bottom

    # LONG girişi: PEMBE üç çizginin de üstünde.
    long_entry = (_above(pembe, mavi, eps) and _above(pembe, t, eps)
                  and _above(pembe, yesil, eps))

    # Geçiş eşikleri: iki hızlı çizginin ZARFI (en üst / en alt).
    # PEMBE yukarıda ikisini de geçmişse SHORT kapanır; aşağıda ikisinin
    # de altına inmişse LONG kapanır. Arada kalan bantta yön korunur.
    hizli_ust = max(t, yesil)
    hizli_alt = min(t, yesil)
    short_exit = _above(pembe, hizli_ust, eps)
    long_exit = _below(pembe, hizli_alt, eps)

    return {"short_entry": short_entry, "long_entry": long_entry,
            "short_exit": short_exit, "long_exit": long_exit,
            "mavi_top": mavi_top, "pembe_bottom": pembe_bottom}


def _arrays(ma_series: dict) -> Optional[tuple]:
    try:
        return tuple(np.asarray(ma_series[k], dtype=float)
                     for k in (LINE_KEYS["TURUNCU"], LINE_KEYS["MAVİ"],
                               LINE_KEYS["PEMBE"], LINE_KEYS["YEŞİL"]))
    except (KeyError, TypeError):
        return None


def target_at(t: float, mavi: float, pembe: float, yesil: float,
              eps: float, *, side: Optional[int] = None,
              state: int = 0) -> int:
    """Bir barın hedef pozisyonu: +1 LONG, -1 SHORT, 0 düz.

    Karar ÖNCEKİ duruma (``state``) bağlıdır:
      * Açık LONG  -> PEMBE iki hızlı çizginin altına inerse SHORT'a geç.
      * Açık SHORT -> PEMBE iki hızlı çizgiyi yukarı geçerse LONG'a geç.
      * Düz        -> PEMBE üç çizginin üstündeyse LONG, MAVİ en üstte ve
                      PEMBE iki hızlı çizginin altındaysa SHORT.
    Bantta (çıkış koşulu yok) mevcut yön korunur; böylece bir pozisyonun
    kapanışı diğerinin açılışı olur ve sürekli flip (komisyon) olmaz.

    ``side`` verilirse yalnız o yöne izin verilir (varyant filtresi).
    """
    c = conditions(t, mavi, pembe, yesil, eps)
    if state > 0:
        hedef = -1 if c["long_exit"] else 1
    elif state < 0:
        hedef = 1 if c["short_exit"] else -1
    else:
        if c["long_entry"]:
            hedef = 1
        elif c["short_entry"]:
            hedef = -1
        else:
            hedef = 0
    if side is not None:
        yon = 1 if int(side) > 0 else -1
        if hedef != yon:
            hedef = 0
    return hedef


def _rev_params() -> tuple[bool, int, float, float, int]:
    """Tepe/dip kırılımı erken çıkış parametreleri (config).

    Dönüş: (açık, lookback, long_giveback, short_giveback, slope_bars).
    LONG/SHORT eşikleri ayrıdır: yükseliş trendinin sığ geri çekilmeleri
    erken çıkışı tetiklemesin diye LONG eşiği daha geniştir.
    """
    try:
        on = bool(getattr(config, "PAPER_TAKIPCI_REVERSAL_EXIT", True))
        look = max(3, int(getattr(config, "PAPER_TAKIPCI_REV_LOOKBACK", 20)))
        taban = max(0.0, float(getattr(config,
                                       "PAPER_TAKIPCI_REV_GIVEBACK", 1.0)))
        give_l = max(0.0, float(getattr(
            config, "PAPER_TAKIPCI_REV_GIVEBACK_LONG", taban)))
        give_s = max(0.0, float(getattr(
            config, "PAPER_TAKIPCI_REV_GIVEBACK_SHORT", taban)))
        slope = max(1, int(getattr(config, "PAPER_TAKIPCI_REV_SLOPE_BARS", 3)))
    except (TypeError, ValueError):
        return True, 20, 4.0, 1.5, 3
    return on, look, give_l, give_s, slope


def series(ma_series: dict, *, side: Optional[int] = None,
           touch: Optional[float] = None,
           reversal: Optional[bool] = None) -> list[str]:
    """Bar başına TAKİPÇİ kararı (pozisyona duyarlı).

    `ma_series`: analysis.TimeframeAnalysis.ma_series (ema20/ema50/hma/vwma
    okunur; ema200/sma200 kullanılmaz).

    `side`: +1 yalnız LONG, -1 yalnız SHORT, None iki yön. `paper.py` ve
    `service.py` AYNI fonksiyonu çağırır; canlı, geriye dönük test ve grafik
    yıldızları birebir aynı kararı gösterir.

    `reversal`: tepe/dip kırılımı erken çıkışını zorla aç/kapa (None =
    config `PAPER_TAKIPCI_REVERSAL_EXIT`).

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

    rev_on, rev_look, rev_give_l, rev_give_s, rev_slope = _rev_params()
    if reversal is not None:
        rev_on = bool(reversal) and rev_on

    out: list[str] = []
    state = 0              # +1 LONG, -1 SHORT, 0 düz
    peak: Optional[float] = None      # LONG'da PEMBE zirvesi
    trough: Optional[float] = None    # SHORT'ta PEMBE dibi
    block = 0              # erken çıkış sonrası aynı yön kilidi (+1/-1)
    rev_extreme = 0.0      # kilidin açılması için aşılması gereken zirve/dip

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
        c = conditions(t, mavi, pembe, yesil, eps)

        # ---- TEPE/DİP KIRILIMI (erken çıkış) ---------------------------
        # PEMBE zirveden/dipten anlamlı geri dönüp eğimi ters çevirince
        # pozisyon kapatılır; normal kesişim beklenmez. Kilit, aynı yöne
        # hemen yeniden girmeyi engeller (trend yapısı bozulana veya yeni
        # zirve/dip gelene kadar).
        if rev_on and state != 0:
            if state > 0:
                peak = pembe if peak is None else max(peak, pembe)
            else:
                trough = pembe if trough is None else min(trough, pembe)
            lo = max(1, i - rev_look + 1)
            adimlar = []
            for j in range(lo, i + 1):
                a, b = float(p_a[j]), float(p_a[j - 1])
                if math.isfinite(a) and math.isfinite(b):
                    adimlar.append(abs(a - b))
            scale = (sum(adimlar) / len(adimlar)) if adimlar else 0.0
            rev = 0
            if scale > 0:
                if state > 0 and peak is not None:
                    giveback = peak - pembe
                    falling = (i >= rev_slope
                               and pembe < float(p_a[i - rev_slope]))
                    if giveback >= rev_give_l * scale and falling:
                        rev = 1
                elif state < 0 and trough is not None:
                    rebound = pembe - trough
                    rising = (i >= rev_slope
                              and pembe > float(p_a[i - rev_slope]))
                    if rebound >= rev_give_s * scale and rising:
                        rev = -1
            if rev:
                out.append("AL-KAPAT" if rev > 0 else "SAT-KAPAT")
                block = rev
                rev_extreme = peak if rev > 0 else trough
                state = 0
                peak = None
                trough = None
                continue

        # Kilidi aç: yeni zirve/dip (trend devam etti) veya yapı bozuldu
        # (PEMBE artık giriş koşulunu sağlamıyor) -> taze sinyale izin ver.
        if block > 0 and (pembe > rev_extreme or not c["long_entry"]):
            block = 0
        elif block < 0 and (pembe < rev_extreme or not c["short_entry"]):
            block = 0

        # Normal yön kararı (bloklu yöne giriş yok).
        if state > 0:
            hedef = -1 if c["long_exit"] else 1
        elif state < 0:
            hedef = 1 if c["short_exit"] else -1
        else:
            if c["long_entry"] and block != 1:
                hedef = 1
            elif c["short_entry"] and block != -1:
                hedef = -1
            else:
                hedef = 0

        if side is not None:
            if hedef != yon:
                hedef = 0

        if hedef == state:
            # Yön değişmedi: mevcut kararı sürdür.
            out.append("AL" if state > 0 else "SAT" if state < 0 else "NÖTR")
            continue

        # Yön değişti: bir pozisyonun kapanışı diğerinin açılışıdır.
        if hedef > 0:
            out.append("AL")
        elif hedef < 0:
            out.append("SAT")
        else:
            out.append("AL-KAPAT" if state > 0 else "SAT-KAPAT")
        if hedef != state:
            peak = None
            trough = None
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
