# -*- coding: utf-8 -*-
"""TAKİPÇİ — MAVİ (EMA50) / PEMBE (HULL9) çizgi kuralı testi (2026-11-30).

Kullanıcı kuralı (5 dk, 4 çizgi — EMA200/SMA200 kullanılmaz):
  * Çizgiler: PEMBE=HULL9, MAVİ=EMA50, YEŞİL=VWMA20, TURUNCU=EMA20.
  * SHORT: MAVİ en üstte VE PEMBE iki hızlı çizginin (YEŞİL+TURUNCU)
    altında olduğu sürece açık kalır. PEMBE yukarı dönüp iki hızlı çizgiyi
    de yukarı keserse SHORT kapanır, AYNI ANDA LONG açılır.
  * LONG: PEMBE MAVİ+TURUNCU+YEŞİL üçünün de üstünde olduğu sürece açık
    kalır. PEMBE en üstteyken aşağı dönüp iki hızlı çizginin de altına
    inerse LONG kapanır, AYNI ANDA SHORT açılır.
  * Bir pozisyonun kapanışı diğerinin açılışıdır (arada nakit bekleme yok).
  * İki hızlı çizgi arasındaki bantta mevcut yön korunur (titreme yok).
  * Düz iken: PEMBE üç çizginin de üstündeyse LONG; MAVİ en üstte ve PEMBE
    iki hızlı çizginin de altındaysa SHORT; aksi halde NÖTR.
  * Varyantlar: takipci (iki yön), takipci_long, takipci_short.
  * Zarar freni: net zarar 5$ (varsayılan) -> kapanır; sonrası "Min.
    bekleme" kadar yeni giriş yok (0 = bekleme yok).
  * Kâr bankası (2026-12-02/03): eşikte kapanır, NET kâr cüzdana yazılır.
    Varsayılan `PAPER_TAKIPCI_BANK_REENTRY="wait1"`: banka sonrası 1 bar
    beklenir; sinyal hâlâ aynıysa AYNI yönde devam edilir. "wait" =
    sinyal değişene kadar bekle (trendde takılır), "immediate" = anında.
  * Koruyucu stop (2026-12-02/03): `PAPER_TAKIPCI_SL_ATR=1.75` -> girişe
    ATR × 1,75 mesafede LIMIT (maker) stop; her yeni girişte tazelenir.
    0,75 çok dardı (normal geri çekilmede stop oluyordu).
  * Stop sonrası devam (2026-12-03): `STOP_REENTRY_BARS=3` + fiyat
    stoplanan girişin `STOP_CONFIRM_ATR=0.75` ATR ötesine geçince aynı
    yönde yeniden girer. Varsayılan 0 = KAPALI (gerçek backtest'te churn).
  * Tepe/dip kırılımı erken çıkışı (2026-12-06): açık pozisyonda PEMBE
    (HULL9) zirveden/dipten son `REV_LOOKBACK` barın ortalama adımının
    LONG için 4× / SHORT için 1,5× kadar geri dönüp eğimi 3 bar ters
    çevirince pozisyon AL-KAPAT / SAT-KAPAT ile erken kapanır. Aynı yöne
    hemen girilmez (yeni zirve/dip veya dizilim bozulması beklenir).
    `PAPER_TAKIPCI_REVERSAL_EXIT=False` eski davranışı korur.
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


def mumlar(n=20, high=100.2, low=99.8, close=100.0):
    """ATR testi icin kapanmis mumlar (ATR% = %0,4)."""
    from core.binance_client import Candle
    return [Candle(open_time=i * 300000, open=close, high=high, low=low,
                   close=close, volume=1.0,
                   close_time=i * 300000 + 1, closed=True)
            for i in range(n)]


# Hazır dizilimler (fiyat ~100):
#   (TURUNCU, MAVI, PEMBE, YESIL)
RS = (101.0, 104.0, 98.0, 100.0)       # MAVI en ustte + PEMBE en altta -> SHORT
RS_KAL = (101.0, 104.0, 99.5, 100.0)   # PEMBE hala iki hizli cizginin altinda -> SAT
RS_BANT = (101.0, 104.0, 100.5, 100.0)  # iki hizli cizgi ARASINDA -> SAT kalir
RS_CIK = (101.0, 104.0, 101.5, 100.0)  # PEMBE iki hizli cizgiyi de gecti -> LONG'a gecis
RL = (99.0, 97.0, 104.0, 100.0)        # PEMBE ucunun de ustunde -> LONG
RL_KAL = (99.0, 97.0, 100.5, 100.0)    # PEMBE hala iki hizli cizginin ustunde -> AL
RL_BANT = (99.0, 97.0, 99.5, 100.0)    # iki hizli cizgi ARASINDA -> AL kalir
RL_DUS = (101.0, 104.0, 98.5, 100.0)   # PEMBE iki hizli cizginin de altinda -> SHORT'a gecis
RNEUT = (101.0, 100.0, 98.0, 100.0)    # MAVI en ustte degil, PEMBE de ucun ustunde degil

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
print("2) SHORT: MAVI en ustte + PEMBE en altta -> ac/koru; "
      "hizli cizgi ciftini yukari gecince LONG'a gec")
seri = takipci.series(ma([RS]))
kontrol("2.1 giris SAT", seri[0] == "SAT")
seri = takipci.series(ma([RS, RS_KAL]))
kontrol("2.2 PEMBE iki hizli cizginin altinda kaldikca SAT",
        seri == ["SAT", "SAT"])

# PEMBE iki hizli cizgi arasinda (bant) -> mevcut yon KORUNUR.
seri = takipci.series(ma([RS, RS_BANT]))
kontrol("2.3 bantta SAT korunur (titreme yok)",
        seri == ["SAT", "SAT"])

# PEMBE iki hizli cizgiyi de yukari gecti -> SHORT kapanir, LONG acilir.
seri = takipci.series(ma([RS, RS_CIK]))
kontrol("2.4 PEMBE hizli cifti yukari gecince SHORT -> LONG (KAPAT yok)",
        seri == ["SAT", "AL"])

# ==================================================================
print("3) LONG: PEMBE uc cizginin de ustunde -> ac/koru; "
      "hizli cizgi ciftini asagi gecince SHORT'a gec")
seri = takipci.series(ma([RL]))
kontrol("3.1 giris AL", seri[0] == "AL")
seri = takipci.series(ma([RL, RL_KAL]))
kontrol("3.2 PEMBE iki hizli cizginin ustunde kaldikca AL",
        seri == ["AL", "AL"])

# PEMBE iki hizli cizgi arasinda (bant) -> mevcut yon KORUNUR.
seri = takipci.series(ma([RL, RL_BANT]))
kontrol("3.3 bantta AL korunur (titreme yok)",
        seri == ["AL", "AL"])

# PEMBE iki hizli cizginin de altina indi -> LONG kapanir, SHORT acilir.
seri = takipci.series(ma([RL, RL_DUS]))
kontrol("3.4 PEMBE hizli cifti asagi gecince LONG -> SHORT (KAPAT yok)",
        seri == ["AL", "SAT"])

# ==================================================================
print("4) NOTR, duz giris ve varyantlar")
seri = takipci.series(ma([RNEUT]))
kontrol("4.1 iki kural da yok -> NOTR", seri[0] == "NÖTR")
seri = takipci.series(ma([(100.0, 100.0, 100.0, 100.0)]))
kontrol("4.2 tam cakisma -> NOTR", seri[0] == "NÖTR")

# Duz iken PEMBE hizli ciftin ustunde ama MAVI'nin altinda: giris YOK.
seri = takipci.series(ma([RS_CIK]))
kontrol("4.3 duz: PEMBE hizli ciftin ustunde ama MAVI altinda -> NOTR",
        seri[0] == "NÖTR")

# Duz iken tam kosullar.
seri = takipci.series(ma([RL]))
kontrol("4.4 duz: PEMBE uc cizginin de ustunde -> AL", seri[0] == "AL")
seri = takipci.series(ma([RS]))
kontrol("4.5 duz: MAVI en ustte + PEMBE en altta -> SAT", seri[0] == "SAT")

# Varyantlar.
seri = takipci.series(ma([RS]), side=1)
kontrol("4.6 takipci_long SHORT diziliminde NOTR", seri[0] == "NÖTR")
seri = takipci.series(ma([RL]), side=-1)
kontrol("4.7 takipci_short LONG diziliminde NOTR", seri[0] == "NÖTR")
seri = takipci.series(ma([RL]), side=1)
kontrol("4.8 takipci_long LONG diziliminde AL", seri[0] == "AL")
seri = takipci.series(ma([RS]), side=-1)
kontrol("4.9 takipci_short SHORT diziliminde SAT", seri[0] == "SAT")

# Iki yon: dogrudan karsi yone gecis (arada KAPAT yok).
seri = takipci.series(ma([RS, RL]))
kontrol("4.10 iki yon: SAT -> AL (dogrudan gecis)",
        seri == ["SAT", "AL"])
seri = takipci.series(ma([RL, RS]))
kontrol("4.11 iki yon: AL -> SAT (dogrudan gecis)",
        seri == ["AL", "SAT"])
seri = takipci.series(ma([RS, RS_BANT, RS_CIK]))
kontrol("4.12 iki yon: SAT -> SAT (bant) -> AL",
        seri == ["SAT", "SAT", "AL"])
seri = takipci.series(ma([RL, RL_BANT, RL_DUS]))
kontrol("4.13 iki yon: AL -> AL (bant) -> SAT",
        seri == ["AL", "AL", "SAT"])

# Yalniz varyantlarda karsi kosul pozisyonu KAPATIR (ters yone gecmez).
seri = takipci.series(ma([RL, RL_DUS]), side=1)
kontrol("4.14 takipci_long: LONG kapanir, SHORT acilmaz",
        seri == ["AL", "AL-KAPAT"])
seri = takipci.series(ma([RS, RS_CIK]), side=-1)
kontrol("4.15 takipci_short: SHORT kapanir, LONG acilmaz",
        seri == ["SAT", "SAT-KAPAT"])

# ==================================================================
print("5) Yurutme: TAKIPCI iki yon acar (HULL fiyat onayi GEREKMEZ)")
p = trader("takipci")
p._algograf(100.0, "5m", "AL")
kontrol("5.1 AL -> LONG acildi",
        p.position is not None and p.position.side == LONG)
kontrol("5.2 notional ana para x kaldiraç (tk_fraction ile)",
        abs(p.position.notional - 4000.0) < 1e-6)
kontrol("5.3 mum yoksa TAKIPCI stopu kurulmaz (ATR bilinmiyor)",
        p.position.stop_price == 0.0)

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

# Dogrudan yon degisimi: SHORT acikken AL -> kapat + LONG ac.
p = trader("takipci")
p._algograf(100.0, "5m", "SAT")
p._algograf(100.0, "5m", "AL")
kontrol("5.8 AL gelince SHORT kapanip LONG acilir",
        p.position is not None and p.position.side == LONG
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
print("7) Kâr bankasi: kapat, NET kâri cüzdana yaz, kisa teyitle devam")
p = trader("takipci")
p.algo_bank_usd = 10.0
p.min_hold_bars = 0
p._algograf(100.0, "5m", "AL")
bakiye0 = p.balance
p._algograf(100.25, "5m", "AL", None, 100.30)
kontrol("7.1 esik -> pozisyon kapandi, ANINDA donus YOK",
        p.position is None and len(p.trades) == 1)
kontrol("7.2 net kar cüzdana yazildi",
        p.banked_profit > 0.0 and p.balance > bakiye0)
kontrol("7.3 ayni yone giris kilidi (1 bar teyit)",
        p._algo_stop_kilit == LONG)
p._algograf(100.30, "5m", "AL", None, 100.40)
kontrol("7.4 sinyal hala AL, ayni bar -> yeniden giris yok",
        p.position is None)
p._algograf(100.30, "5m", "NÖTR")
p._algograf(100.30, "5m", "AL")
kontrol("7.5 taze AL -> yeniden giris (ana para x kaldiraç)",
        p.position is not None and p.position.side == LONG
        and abs(p.position.notional
                / (p.balance + p.position.fee_open) - 4.0) < 1e-9)
p._algograf(100.30, "5m", "AL", None, 100.35)
kontrol("7.6 yeni esik taze algo_bank_usd",
        abs(p.position.bank_next_usd - 10.0) < 1e-9)

# Eski davranis: "immediate" -> banka sonrasi ayni yonde aninda doner.
p = trader("takipci")
p.takipci_bank_reentry = "immediate"
p.algo_bank_usd = 10.0
p.min_hold_bars = 0
p._algograf(100.0, "5m", "AL")
p._algograf(100.25, "5m", "AL", None, 100.30)
kontrol("7.7 immediate: banka sonrasi aninda yeniden acilir",
        p.position is not None and p.position.side == LONG
        and len(p.trades) == 1)

# "wait1" (varsayilan): banka sonrasi 1 bar bekle; sinyal ayni ise DEVAM.
p = trader("takipci")
p.algo_bank_usd = 10.0
p.min_hold_bars = 0
p._algograf(100.0, "5m", "AL", None, None, None, mumlar())
p._algograf(100.25, "5m", "AL", None, 100.30, None, mumlar())
kontrol("7.8 wait1: banka sonrasi ayni bar giris yok", p.position is None)
p._bars_held += 1
p._algograf(100.30, "5m", "AL", None, None, None, mumlar())
kontrol("7.9 1 bar sonra sinyal ayni -> LONG devam eder",
        p.position is not None and p.position.side == LONG
        and len(p.trades) == 1)
kontrol("7.10 devam girisinde taze stop (100,30 - 0,7021)",
        abs(p.position.stop_price - 99.5979) < 1e-4)

# Eski "wait": sinyal degismedikce kac bar gecerse gecsin girmez.
p = trader("takipci")
p.takipci_bank_reentry = "wait"
p.algo_bank_usd = 10.0
p.min_hold_bars = 0
p._algograf(100.0, "5m", "AL", None, None, None, mumlar())
p._algograf(100.25, "5m", "AL", None, 100.30, None, mumlar())
p._bars_held += 5
p._algograf(100.30, "5m", "AL", None, None, None, mumlar())
kontrol("7.11 wait: sinyal degismedikce giris yok", p.position is None)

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
print("9) Koruyucu stop (ATR tabanli, LIMIT/maker)")
p = trader("takipci")
p.algo_bank_usd = 0.0
p.min_hold_bars = 0
p._algograf(100.0, "5m", "AL", None, None, None, mumlar())
kontrol("9.1 giriste stop kuruldu (ATR%0,4 x 1,75 = 0,70)",
        p.position is not None
        and abs(p.position.stop_price - 99.3) < 1e-6)
kontrol("9.2 stop LIMIT: pozisyon 99,2'de kapanir",
        p._algograf(99.2, "5m", "AL", 99.2, 100.0, None, mumlar())
        is not None and p.position is None and len(p.trades) == 1)
t = p.trades[0]
kontrol("9.3 stop cikisi MAKER komisyonlu",
        abs(t.fee_close - 99.2 * t.qty * p.maker_rate) < 1e-6)
kontrol("9.4 stop sonrasi ayni yone kilit",
        p._algo_stop_kilit == LONG)
p._algograf(99.6, "5m", "AL", None, 100.0, None, mumlar())
kontrol("9.5 kilit acilmadan yeni LONG yok", p.position is None)
p._algograf(99.6, "5m", "NÖTR")
p._algograf(99.6, "5m", "AL", None, None, None, mumlar())
kontrol("9.6 kural sifirlaninca yeniden girer",
        p.position is not None and p.position.side == LONG)

p = trader("takipci")
p.algo_bank_usd = 0.0
p.min_hold_bars = 0
p._algograf(100.0, "5m", "SAT", None, None, None, mumlar())
kontrol("9.7 SHORT stopu ustte (100,70)",
        p.position is not None
        and abs(p.position.stop_price - 100.7) < 1e-6)
p._algograf(100.8, "5m", "SAT", 100.0, 100.8, None, mumlar())
kontrol("9.8 SHORT stopu tetiklendi", p.position is None)

p = trader("takipci")
p.takipci_sl_atr = 0.0
p.min_hold_bars = 0
p._algograf(100.0, "5m", "AL", None, None, None, mumlar())
kontrol("9.9 SL_ATR=0 -> stop kapali", p.position.stop_price == 0.0)

# Stop sonrasi 3 bar + 0,75 ATR teyidi ile ayni yonde DEVAM (opsiyonel;
# varsayilan kapali, bu test acikca acar).
p = trader("takipci")
p.algo_bank_usd = 0.0
p.min_hold_bars = 0
p.takipci_sl_atr = 0.75
p.takipci_stop_reentry_bars = 3
p.takipci_stop_confirm_atr = 0.75
p._algograf(100.0, "5m", "AL", None, None, None, mumlar())
p._algograf(99.6, "5m", "AL", 99.6, 100.0, None, mumlar())
kontrol("9.10 stop sonrasi kilit kuruldu",
        p.position is None and p._algo_stop_kilit == LONG)
p._bars_held += 1
p._algograf(100.0, "5m", "AL", None, None, None, mumlar())
kontrol("9.11 1 bar sonra giris yok (3 bar beklenir)", p.position is None)
p._bars_held += 2
p._algograf(100.0, "5m", "AL", None, None, None, mumlar())
kontrol("9.12 3 bar doldu ama 0,75 ATR teyidi yok -> giris yok",
        p.position is None)
p._algograf(100.4, "5m", "AL", None, None, None, mumlar())
kontrol("9.13 3 bar + teyit -> LONG devam eder",
        p.position is not None and p.position.side == LONG)
kontrol("9.14 devam girisinde taze stop (100,4 - 0,3012)",
        abs(p.position.stop_price - 100.0988) < 1e-6)

# Teyit kapatilirsa: 3 bar sonra fiyat nerede olursa olsun devam.
p = trader("takipci")
p.algo_bank_usd = 0.0
p.min_hold_bars = 0
p.takipci_sl_atr = 0.75
p.takipci_stop_reentry_bars = 3
p.takipci_stop_confirm_atr = 0.0
p._algograf(100.0, "5m", "AL", None, None, None, mumlar())
p._algograf(99.6, "5m", "AL", 99.6, 100.0, None, mumlar())
p._bars_held += 3
p._algograf(100.0, "5m", "AL", None, None, None, mumlar())
kontrol("9.15 teyit kapali -> 3 bar sonra devam", p.position is not None)

# 0 = eski davranis: stop sonrasi sinyal degisene kadar girme.
p = trader("takipci")
p.algo_bank_usd = 0.0
p.min_hold_bars = 0
p.takipci_sl_atr = 0.75
p.takipci_stop_reentry_bars = 0
p._algograf(100.0, "5m", "AL", None, None, None, mumlar())
p._algograf(99.6, "5m", "AL", 99.6, 100.0, None, mumlar())
p._bars_held += 10
p._algograf(100.5, "5m", "AL", None, None, None, mumlar())
kontrol("9.16 STOP_REENTRY_BARS=0 -> eski kilit (giris yok)",
        p.position is None)

# Varsayilanlar (2026-12-03 gerçek backtest): stop 1,75 ATR; stop sonrasi
# yeniden giris kapali; banka sonrasi 1 bar teyitle devam.
p = trader("takipci")
kontrol("9.17 varsayilan stop 1,75 ATR",
        abs(p.takipci_sl_atr - 1.75) < 1e-9)
kontrol("9.18 varsayilan stop sonrasi yeniden giris KAPALI",
        p.takipci_stop_reentry_bars == 0)
kontrol("9.19 varsayilan banka sonrasi 1 bar teyit (wait1)",
        p.takipci_bank_reentry == "wait1"
        and p.takipci_bank_wait_bars == 1)

# ==================================================================
print("10) Tepe/dip kirilimi erken cikisi (2026-12-06)")
# LONG: PEMBE uc cizginin ustunde yukselip zirve yapar, sonra hala
# hizli cizgilerin USTUNDE iken geri doner. Normal long_exit (PEMBE
# hizli cizgi ciftinin altina iner) HENUZ yokken erken AL-KAPAT gelmeli.
LONG_YUK = [(100.0, 99.0, 100.5 + 0.5 * i, 100.0) for i in range(8)]
LONG_DUS = [(100.0, 99.0, 104.0 - 0.2 * j, 100.0) for j in range(1, 13)]
LONG_ROWS = LONG_YUK + LONG_DUS
seri = takipci.series(ma(LONG_ROWS))
kontrol("10.1 LONG tepede erken kapanis (AL-KAPAT)",
        "AL-KAPAT" in seri)
if "AL-KAPAT" in seri:
    _i = seri.index("AL-KAPAT")
    kontrol("10.2 erken kapanis normal SAT'tan ONCE",
            "SAT" not in seri[:_i] and seri[_i] == "AL-KAPAT")
    kontrol("10.3 kirilim sonrasi ayni yone aninda giris yok",
            all(x != "AL" for x in seri[_i + 1:_i + 3]))
else:
    kontrol("10.2 erken kapanis normal SAT'tan ONCE", False)
    kontrol("10.3 kirilim sonrasi ayni yone aninda giris yok", False)
# Yeni zirve (PEMBE eski tepeden yukari) kilidi acar -> LONG yeniden.
LONG_YENI = LONG_ROWS + [(100.0, 99.0, 104.2, 100.0),
                         (100.0, 99.0, 104.6, 100.0)]
seri_yeni = takipci.series(ma(LONG_YENI))
kontrol("10.4 yeni zirve -> kilit acilir, LONG yeniden girer",
        seri_yeni[-1] == "AL")

# SHORT: PEMBE hizli cizgilerin ALTINDA dibe iner, sonra hala onlarin
# altinda iken doner; normal short_exit yokken erken SAT-KAPAT gelmeli.
SHORT_DUS = [(100.0, 101.0, 99.5 - 0.5 * i, 100.0) for i in range(8)]
SHORT_YUK = [(100.0, 101.0, 96.0 + 0.2 * j, 100.0) for j in range(1, 13)]
SHORT_ROWS = SHORT_DUS + SHORT_YUK
seri = takipci.series(ma(SHORT_ROWS))
kontrol("10.5 SHORT dipte erken kapanis (SAT-KAPAT)",
        "SAT-KAPAT" in seri)
if "SAT-KAPAT" in seri:
    _i = seri.index("SAT-KAPAT")
    kontrol("10.6 erken kapanis normal AL'dan ONCE",
            "AL" not in seri[:_i] and seri[_i] == "SAT-KAPAT")
else:
    kontrol("10.6 erken kapanis normal AL'dan ONCE", False)

# Varyantlar: yalniz-LONG tepede AL-KAPAT, yalniz-SHORT dipte SAT-KAPAT.
kontrol("10.7 takipci_long tepede AL-KAPAT",
        "AL-KAPAT" in takipci.series(ma(LONG_ROWS), side=1))
kontrol("10.8 takipci_short dipte SAT-KAPAT",
        "SAT-KAPAT" in takipci.series(ma(SHORT_ROWS), side=-1))

# Ozellik kapatilinca eski davranis birebir korunur (erken kapanis yok).
kontrol("10.9 reversal=False -> erken kapanis yok",
        "AL-KAPAT" not in takipci.series(ma(LONG_ROWS), reversal=False)
        and "SAT-KAPAT" not in takipci.series(ma(SHORT_ROWS),
                                               reversal=False))

# Varsayilanlar: acik, LONG 4x / SHORT 1,5x ortalama PEMBE adimi, 3 bar.
kontrol("10.10 varsayilan erken cikis acik",
        bool(getattr(takipci.config, "PAPER_TAKIPCI_REVERSAL_EXIT", False)))
kontrol("10.11 varsayilan LONG geri cekilme 4,0 x ortalama adim",
        abs(float(getattr(takipci.config,
                          "PAPER_TAKIPCI_REV_GIVEBACK_LONG", 0.0)) - 4.0)
        < 1e-9)
kontrol("10.12 varsayilan SHORT geri cekilme 1,5 x ortalama adim",
        abs(float(getattr(takipci.config,
                          "PAPER_TAKIPCI_REV_GIVEBACK_SHORT", 0.0)) - 1.5)
        < 1e-9)
kontrol("10.13 varsayilan egim teyidi 3 bar",
        int(getattr(takipci.config,
                    "PAPER_TAKIPCI_REV_SLOPE_BARS", 0)) == 3)

# ==================================================================
print()
print(f"SONUC: {_GECEN} gecti, {_KALAN} kaldi")
if _KALAN:
    sys.exit(1)
