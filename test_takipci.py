# -*- coding: utf-8 -*-
"""TAKİPÇİ — MAVİ (EMA50) / PEMBE (HULL9) çizgi kuralı testi (2026-11-29).

Kullanıcı kuralı (5 dk, 4 çizgi — EMA200/SMA200 kullanılmaz):
  * Çizgiler: PEMBE=HULL9, MAVİ=EMA50, YEŞİL=VWMA20, TURUNCU=EMA20.
  * SHORT: MAVİ dört çizginin de ÜSTÜNDE (mavi en üstte) olduğu sürece
    açık kalır.
  * LONG: PEMBE MAVİ'nin ÜSTÜNE çıkınca VEYA PEMBE YEŞİL + TURUNCU'nun
    üstüne çıkınca açılır.
  * İki kuraldan hangisi geçerliyse mevcut pozisyon kapatılıp ona geçilir;
    ikisi birlikte sağlanırsa LONG önceliklidir.
  * İkisi de yoksa NÖTR (nakitte bekle).
  * Varyantlar: takipci (iki yön), takipci_long, takipci_short.
  * Zarar freni: net zarar 5$ (varsayılan) -> kapanır; sonrası "Min.
    bekleme" kadar yeni giriş yok (0 = bekleme yok).
  * Kâr bankası: açık kâr eşiğe ulaşınca kapanır, NET kârın tamamı
    cüzdana yazılır ve aynı yönde, aynı ana para × kaldıraç notional ile
    ANINDA yeniden açılır.
  * Koruyucu stop TAKİPÇİ'de kapalıdır.
  * Tüm aç/kapa LIMIT (maker).

Çalıştırma:
    python test_takipci.py
"""
import os
import sys

sys.path.insert(0, ".")

os.environ.setdefault("PYTHONIOENCODING", "utf-8")

try:                        # Windows konsolu: Turkce karakterler
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:           # noqa: BLE001
    pass

import numpy as np   # noqa: E402

from core import takipci   # noqa: E402
from core.paper import LONG, SHORT, PaperTrader   # noqa: E402

_GECEN = 0
_KALAN = 0


def kontrol(ad, kosul):
    global _GECEN, _KALAN
    if kosul:
        _GECEN += 1
        print("  GECTI ", ad)
    else:
        _KALAN += 1
        print("  KALDI ", ad)


def ma(rows):
    """(turuncu, mavi, pembe, yesil) satirlarindan ma_series."""
    a = np.asarray(rows, dtype=float).T
    return {"ema20": a[0], "ema50": a[1], "hma": a[2], "vwma": a[3],
            # Kullanilmayan seriler: kural bunlari OKUMAMALI.
            "ema200": a[1] * 1.2, "sma200": a[1] * 1.3,
            "ichimoku": a[1] * 1.4}


def trader(mode="takipci"):
    p = PaperTrader("BTCUSDT")
    p.configure(balance=1000.0, leverage=10, fee_rate=0.0005,
                wallet_fraction=0.8, mode=mode)
    p.running = True
    p._quiet = True
    return p


# Hazır dizilimler (fiyat ~100):
#   (TURUNCU, MAVI, PEMBE, YESIL)
RS = (101.0, 104.0, 98.0, 100.0)       # MAVI en ustte -> SHORT
RS_KAL = (101.0, 104.0, 99.5, 100.0)   # MAVI hala en ustte -> SAT
R_CROSS = (101.0, 104.0, 102.0, 100.0)  # PEMBE yesil+turuncu ustunde -> LONG
RL = (99.0, 97.0, 104.0, 100.0)        # PEMBE MAVI'nin ustunde -> LONG
RL_KAL = (99.0, 97.0, 100.5, 100.0)    # PEMBE hala MAVI'nin ustunde -> AL
RNEUT = (101.0, 100.0, 98.0, 100.0)    # MAVI en ustte degil, PEMBE de degil -> NOTR

# ==================================================================
print("1) Mod ailesi ve cizgi eslemesi")
s = takipci.summary()
kontrol("1.1 uc varyant",
        sorted(s["modes"]) == ["takipci", "takipci_long",
                               "takipci_short"])
kontrol("1.2 PEMBE=HULL9 (hma)", takipci.LINE_KEYS["PEMBE"] == "hma")
kontrol("1.3 MAVI=EMA50", takipci.LINE_KEYS["MAVİ"] == "ema50")
kontrol("1.4 YESIL=VWMA20", takipci.LINE_KEYS["YEŞİL"] == "vwma")
kontrol("1.5 TURUNCU=EMA20", takipci.LINE_KEYS["TURUNCU"] == "ema20")
kontrol("1.6 EMA200/SMA200 kullanilmiyor",
        "ema200" not in takipci.LINE_KEYS.values()
        and "sma200" not in takipci.LINE_KEYS.values())
kontrol("1.7 mod tanima",
        takipci.is_takipci_mode("takipci")
        and takipci.is_takipci_mode("takipci_long")
        and takipci.is_takipci_mode("takipci_short")
        and not takipci.is_takipci_mode("algograf"))
kontrol("1.8 yon eslemesi",
        takipci.side_for_mode("takipci_long") == 1
        and takipci.side_for_mode("takipci_short") == -1
        and takipci.side_for_mode("takipci") is None)

# ==================================================================
print("2) SHORT: MAVI en ustte -> ac/koru; kural bozulunca kapat/gecis")
seri = takipci.series(ma([RS, RS_KAL]))
kontrol("2.1 giris SAT", seri[0] == "SAT")
kontrol("2.2 MAVI en ustte kaldikca SAT", seri[1] == "SAT")

# MAVI en ustte degil, PEMBE de yesil+turuncu ustunde degil -> NOTR kapatir.
seri = takipci.series(ma([RS, RNEUT]))
kontrol("2.3 MAVI en ustten inince SAT-KAPAT", seri[1] == "SAT-KAPAT")

# PEMBE yesil+turuncu ustune cikinca LONG'a gecis (MAVI hala en ustte).
seri = takipci.series(ma([RS, R_CROSS]))
kontrol("2.4 PEMBE yesil+turuncu ustune cikinca LONG'a gecis",
        seri[1] == "AL")

# ==================================================================
print("3) LONG: PEMBE MAVI'nin ustunde -> ac/koru; kural bozulunca gecis")
seri = takipci.series(ma([RL, RL_KAL]))
kontrol("3.1 giris AL", seri[0] == "AL")
kontrol("3.2 PEMBE MAVI'nin ustunde kaldikca AL", seri[1] == "AL")

# PEMBE MAVI'nin altina inip MAVI en uste gecince SHORT'a gecis.
seri = takipci.series(ma([RL, RS]))
kontrol("3.3 MAVI en uste gecince SAT'a gecis", seri[1] == "SAT")

# PEMBE MAVI'nin altinda, MAVI de en ustte degil -> AL-KAPAT.
seri = takipci.series(ma([RL, RNEUT]))
kontrol("3.4 kural bitince AL-KAPAT", seri[1] == "AL-KAPAT")

# ==================================================================
print("4) NOTR ve varyantlar")
seri = takipci.series(ma([RNEUT]))
kontrol("4.1 iki kural da yok -> NOTR", seri[0] == "NÖTR")
seri = takipci.series(ma([(100.0, 100.0, 100.0, 100.0)]))
kontrol("4.2 tam cakisma -> NOTR", seri[0] == "NÖTR")

seri = takipci.series(ma([RS]), side=1)
kontrol("4.3 takipci_long SHORT diziliminde NOTR", seri[0] == "NÖTR")
seri = takipci.series(ma([RL]), side=-1)
kontrol("4.4 takipci_short LONG diziliminde NOTR", seri[0] == "NÖTR")
seri = takipci.series(ma([RL]), side=1)
kontrol("4.5 takipci_long LONG diziliminde AL", seri[0] == "AL")
seri = takipci.series(ma([RS]), side=-1)
kontrol("4.6 takipci_short SHORT diziliminde SAT", seri[0] == "SAT")

# Iki yon: dogrudan karsi yone gecis.
seri = takipci.series(ma([RS, RL]))
kontrol("4.7 iki yon: SAT -> AL (dogrudan gecis)",
        seri == ["SAT", "AL"])
seri = takipci.series(ma([RL, RS]))
kontrol("4.8 iki yon: AL -> SAT (dogrudan gecis)",
        seri == ["AL", "SAT"])
seri = takipci.series(ma([RS, RNEUT, RL]))
kontrol("4.9 iki yon: SAT -> SAT-KAPAT -> AL",
        seri == ["SAT", "SAT-KAPAT", "AL"])

# ==================================================================
print("5) Yurutme: TAKIPCI iki yon acar (HULL fiyat onayi GEREKMEZ)")
p = trader("takipci")
p._algograf(100.0, "5m", "AL")
kontrol("5.1 AL -> LONG acildi",
        p.position is not None and p.position.side == LONG)
kontrol("5.2 notional ana para x kaldiraç (tk_fraction ile)",
        abs(p.position.notional - 4000.0) < 1e-6)
kontrol("5.3 TAKIPCI'de koruyucu stop YOK", p.position.stop_price == 0.0)

p = trader("takipci")
p._algograf(100.0, "5m", "SAT")
kontrol("5.4 SAT -> SHORT acildi",
        p.position is not None and p.position.side == SHORT)

p = trader("takipci_long")
p._algograf(100.0, "5m", "SAT")
kontrol("5.5 yalniz-LONG varyanti SHORT acmaz", p.position is None)
p = trader("takipci_short")
p._algograf(100.0, "5m", "AL")
kontrol("5.6 yalniz-SHORT varyanti LONG acmaz", p.position is None)

# Dogrudan yon degisimi: LONG acikken SAT -> kapat + SHORT ac.
p = trader("takipci")
p._algograf(100.0, "5m", "AL")
p._algograf(100.0, "5m", "SAT")
kontrol("5.7 SAT gelince LONG kapanip SHORT acilir",
        p.position is not None and p.position.side == SHORT
        and len(p.trades) == 1)

# ==================================================================
print("6) Zarar freni (varsayilan -5$) ve Min. bekleme")
p = trader("takipci")
p.min_hold_bars = 0
p._algograf(100.0, "5m", "AL")
p._algograf(99.9, "5m", "AL")
kontrol("6.1 net zarar 5$ -> pozisyon kapandi",
        p.position is None and len(p.trades) == 1)
kontrol("6.2 Min. bekleme 0 -> bekleme yok",
        p._algo_loss_pause_until <= p._algo_simdi_ms())
p._algograf(99.9, "5m", "AL")
kontrol("6.3 bekleme 0 iken ayni yonde hemen yeniden girer",
        p.position is not None)

p = trader("takipci")
p.min_hold_bars = 3
p._algograf(100.0, "5m", "AL")
p._algograf(99.9, "5m", "AL")
kontrol("6.4 zarar freni kapatti", p.position is None)
p._algograf(99.9, "5m", "AL")
kontrol("6.5 Min. bekleme 3 -> yeni giris engellendi",
        p.position is None
        and p._algo_loss_pause_until > p._algo_simdi_ms())

# ==================================================================
print("7) Kâr bankasi: kapat, NET kâri cüzdana yaz, AYNI yonde yeniden ac")
p = trader("takipci")
p.algo_bank_usd = 10.0
p.min_hold_bars = 0
p._algograf(100.0, "5m", "AL")
bakiye0 = p.balance
p._algograf(100.25, "5m", "AL", None, 100.30)
kontrol("7.1 esik -> pozisyon kapanip AYNI yonde yeniden acildi",
        p.position is not None and p.position.side == LONG
        and len(p.trades) == 1)
kontrol("7.2 net kar cüzdana yazildi",
        p.banked_profit > 0.0 and p.balance > bakiye0)
kontrol("7.3 yeniden giris ana para x kaldiraç notional (4000)",
        abs(p.position.notional - 4000.0) < 1e-6)
kontrol("7.4 yeni esik taze algo_bank_usd",
        abs(p.position.bank_next_usd - 10.0) < 1e-9)

# ==================================================================
print("8) Kural kapanisi ve Min. bekleme")
p = trader("takipci")
p.min_hold_bars = 2
p.algo_bank_usd = 0.0
p._algograf(100.0, "5m", "AL")
p._algograf(100.5, "5m", "AL-KAPAT")
kontrol("8.1 AL-KAPAT LONG'u kapatti",
        p.position is None and len(p.trades) == 1)
kontrol("8.2 kapanis sonrasi bekleme basladi",
        p._algo_loss_pause_until > p._algo_simdi_ms())
p._algograf(100.5, "5m", "AL")
kontrol("8.3 bekleme sirasinda yeni giris yok", p.position is None)

p = trader("takipci")
p.min_hold_bars = 0
p.algo_bank_usd = 0.0
p._algograf(100.0, "5m", "SAT")
p._algograf(99.5, "5m", "SAT-KAPAT")
kontrol("8.4 Min. bekleme 0 -> kapanistan sonra bekleme yok",
        p._algo_loss_pause_until <= p._algo_simdi_ms())

# ==================================================================
print()
print(f"SONUC: {_GECEN} gecti, {_KALAN} kaldi")
if _KALAN:
    sys.exit(1)
