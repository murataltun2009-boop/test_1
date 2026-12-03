"""
Kaldıracli islem simulasyonu (paper trading).

Bu bir EMLERDIR: hiçbir emir Binance'e gonderilmez, borsa hesabi
temas edilmez. Yalnizca oluşan mumlardan karar verip sanal bir cuzdan
tutulur.

Kullanicinin koydugu kurallar:
  * LONG  -> fiyat grafigin EN TABAN noktasindan alinir.
  * SHORT -> fiyat "dusus egilimine girdigi" noktada (pencere zirvesi)
             verilir; ANCAK en son LONG fiyatini GECMEMELIDIR, aksi halde
             islem kaybeden baslar.
  * Cuzdanin %80'i kaldiraclı pozisyona kullanilir.
  * Alim ve satis komisyonlari kar/zarar icinde hesaplanir.
"""
from __future__ import annotations

import csv
import logging
import os
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Optional

import config
from core import indicators as ind
from core import trend as trend_mod
from core import muro as muro_mod
from core import ppst
from core import fib as fib_mod
from core import tk2_rules
from core import algograf
from core import takipci
from core import hareketli_yeni

logger = logging.getLogger("ta.paper")

# Birim testleri ve arastirma betikleri GERCEK islem gunlugunu
# kirletmesin: yalnizca canli uygulama sureci (main.py / main_desktop.py)
# yazar. Test/arastirma icinde `trader.trade_log = True` ile acilabilir.
_KOMUT = os.path.basename(sys.argv[0] or "").lower()
_TEST_SURECI = _KOMUT.startswith(
    ("test_", "pytest", "research_", "analiz_"))

LONG = "LONG"
SHORT = "SHORT"


@dataclass
class Position:
    side: str                 # LONG | SHORT
    entry: float
    qty: float
    margin: float             # kullanilan teminat (teminat / kaldirac)
    notional: float           # pozisyon degeri = margin * kaldirac
    fee_open: float
    liq_price: float
    opened_at: float
    timeframe: str = ""
    reason: str = ""
    # GIRIS ANINDA dondurulan pencere uclari. Kapanis bu SABIT seviyeye
    # gore yapilir; yoksa yuvaralanan pencere girişten bir sonraki barda
    # "dibden zirveye" zipliyor ve her istek tek barda kapaniyordu.
    target: float = 0.0
    window_low: float = 0.0
    window_high: float = 0.0
    # ---- Trend (Supertrend) modu -----------------------------------
    # stop_price : ATR tabanli giris/takip stopu (0 = stop yok)
    # trail_mult : kapanista guncellenen takip stopu carpani (x ATR)
    # eff_leverage: risk bazli boyutlandirmada GERCEKTE kullanilan
    #               kaldirac. Likidasyon bu degere gore hesaplanir.
    stop_price: float = 0.0
    trail_mult: float = 0.0
    eff_leverage: float = 0.0
    # MURO: kâr kilitleme sonrası "bedava" bacak. trailing stop bu
    # noktadan sonra devreye girer.
    trail_frac: float = 0.0
    locked: bool = False
    # Başabaş koruması: pozisyonun açıldığı bar (epoch ms). KORUMA bu
    # barda DEĞİL, sonraki bardan itibaren devreye girer — giriş
    # salınımı pozisyonu anında kapatmasın.
    entry_bar: int = 0
    # ALGO-GRAF kâr bankası: sıradaki bankalama kâr eşiği ($).
    # 0 = henüz kurulmadı (ilk kontrolde algo_bank_usd ile başlatılır).
    bank_next_usd: float = 0.0


@dataclass
class Trade:
    side: str
    entry: float
    exit: float
    qty: float
    margin: float
    gross_pnl: float
    fee_open: float
    fee_close: float
    net_pnl: float
    opened_at: float
    closed_at: float
    timeframe: str
    reason: str
    exit_reason: str
    symbol: str
    mode: str = "live"          # "backtest" | "live"


def _px(value: float) -> str:
    """Fiyat bicimi — ondalik adedi degerin buyuklugune gore degisir.

    Coin listesi genisletildiginde (1000PEPE = 0,0038) sabit 4 ondalik
    yetersiz kaldi ve 2 ondalik fiyati TAMAMEN sifirliyordu ("0,00").
    Simdi core.analysis.format_number ile ayni kurali kullanir.
    """
    from core.analysis import format_number
    return format_number(value, digits=None)


def _onceki_kapanis(candles: list, price: float) -> float:
    """Bir onceki barin kapanisi (yoksa mevcut fiyat).

    Takip eden (trailing) stop, bir SONRAKI bar icin hesaplanir; bu
    yuzden icinde bulunulan barin fiyati degil, onceki barin kapanisi
    kullanilir. Aksi halde stop, icinde bulunulan barin dip/zirvesi
    tarafindan ayni barda tetiklenirdi (olcümde: iki motor 3 kat farkli
    islem sayisi cikardi).
    """
    if candles and len(candles) >= 2:
        return float(candles[-2].close)
    return float(price)


def _zaman_metni(value: Any) -> str:
    """Epoch (ms veya sn) -> 'YYYY-MM-DD HH:MM:SS'. Gecersizse bos."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return ""
    if v <= 0:
        return ""
    if v > 1e11:               # milisaniye (canli girisler open_time)
        v /= 1000.0
    try:
        return datetime.fromtimestamp(v).strftime("%Y-%m-%d %H:%M:%S")
    except (OSError, OverflowError, ValueError):
        return ""


def _kapali_mumlar(candles: list) -> list:
    """
    KAPANMIS mumlar (son olusan bar haric).

    ONEMLI: Supertrend/MURO sinyali OLUSAN bar uzerinden hesaplanirsa
    yon bar icinde tik tik degisir. Canli akista analiz 0,5 sn'de bir
    calistigi icin simulator saniyede bir kez LONG/SHORT degistiriyor,
    her islem komisyona gidiyordu (HYPE logu). Bu yuzden sinyal
    yalnizca kapanmis barlardan uretilir.
    """
    if not candles:
        return []
    son = candles[-1]
    if getattr(son, "closed", True):
        return list(candles)
    return list(candles[:-1])


def _ema_last(closes: list, n: int) -> Optional[float]:
    """Kapanis listesinin SON degeri icin EMA(n) (SMA tohumlu)."""
    if n <= 0 or not closes or len(closes) < n:
        return None
    k = 2.0 / (n + 1.0)
    e = sum(closes[:n]) / float(n)
    for x in closes[n:]:
        e = float(x) * k + e * (1.0 - k)
    return e


def _atr_pct(candles: list, n: int = 14) -> Optional[float]:
    """Son KAPALI n barin True Range ortalamasinin fiyata orani.

    Stop mesafesi bu olcede esneklenir: 1m chop'ta sabit %0,3 stop
    gurultu icinde kalir (canli 2026-11-01: 23 islemin 19'u stop).
    """
    c = _kapali_mumlar(candles)
    if len(c) < n + 1:
        return None
    trs = []
    pc = float(c[-n - 1].close)
    for x in c[-n:]:
        h = float(getattr(x, "high", 0.0))
        l = float(getattr(x, "low", 0.0))
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
        pc = float(x.close)
    son = float(c[-1].close)
    if son <= 0:
        return None
    return sum(trs) / float(n) / son


def _ma_ribbon(candles: list, mode: str = "cross",
               deadband: float = 0.0) -> int:
    """GRAFIK CIZGI KESISIMI (kullanici kurali, 2026-10-30).

    Referans, hizli cizgi (kirmizi=EMA20) ile yavas cizginin
    (yesil=EMA50) ILK KESISTIGI noktadir:
      * kirmizi yesilin USTUNE cikti  -> +1: SHORT cikis, LONG giris
      * yesil kirmizinin USTUNE cikti -> -1: LONG cikis, SHORT giris
    `mode`:
      "cross"    : yalniz EMA20/EMA50 kesisimi (ilk kesisme noktasi)
      "cross200" : kesisim + hizli cizgi EMA200'un dogru tarafinda
      "stack"    : tam dizilim EMA20>EMA50>EMA200 (eski, gec kalir)
    `deadband`: iki EMA arasi fark fiyatin bu oranindan kucukse
    kesisme SAYILMAZ (0 doner) — chop'ta mikro-kesisme filtresi.
    Yildiz hesabina DOKUNMAZ.
    """
    c = _kapali_mumlar(candles)
    n = len(c)
    if n < 60:
        return 0
    closes = [float(x.close) for x in c]
    e20 = _ema_last(closes, 20)
    e50 = _ema_last(closes, 50)
    if e20 is None or e50 is None:
        return 0
    yon = 1 if e20 > e50 else (-1 if e20 < e50 else 0)
    if yon == 0:
        return 0
    if deadband > 0 and closes[-1] > 0 and \
            abs(e20 - e50) / closes[-1] < deadband:
        return 0
    if mode == "cross":
        return yon
    if n < 200:
        return 0
    e200 = _ema_last(closes, 200)
    if e200 is None:
        return 0
    if mode == "cross200":
        # Hizli cizgi uzun ortalamanin dogru tarafinda olmali.
        return yon if ((yon > 0 and e20 > e200) or
                       (yon < 0 and e20 < e200)) else 0
    # "stack": tam dizilim
    if yon > 0 and e20 > e50 > e200:
        return 1
    if yon < 0 and e20 < e50 < e200:
        return -1
    return 0


def _bar_acilisi(candles: list, price: float) -> float:
    """Mevcut barin acilis fiyati (yoksa mevcut fiyat).

    Stop bir "gap" ile atlandiginda cikis, barin acilisinda olur
    (daha kotu fiyat). Bu, geriye donuk testin gercekci olmasi icin
    gereklidir.
    """
    if candles:
        try:
            return float(candles[-1].open)
        except (AttributeError, TypeError, ValueError):
            pass
    return float(price)


class PaperTrader:
    """
    Sanal cuzdan + kaldirac + komisyon.

    Parametreler arayuzden degistirilebilir; motor agdan bagimsizdir.
    """

    def __init__(self,
                 symbol: str = config.SYMBOL,
                 balance: float = config.PAPER_INITIAL_BALANCE,
                 leverage: float = config.PAPER_LEVERAGE,
                 fee_rate: float = config.PAPER_FEE_RATE,
                 wallet_fraction: float = config.PAPER_WALLET_FRACTION,
                 lookback: int = config.PAPER_LOOKBACK,
                 on_event=None) -> None:
        self.symbol = symbol
        self.balance = float(balance)
        self.leverage = float(leverage)
        self.fee_rate = float(fee_rate)
        self.wallet_fraction = float(wallet_fraction)
        self.lookback = int(lookback)

        # DIKKAT - is parcacigi:
        #   * analiz dongusu (servis thread'i) on_price() cagirir
        #   * backtest() web istek thread'inden cagrilir
        # Ikisi AYNI nesne uzerinde yaziyor. Kilit olmazsa hesap bozulur
        # (pozisyon kaybolur, bakiye yanlislikla artar).
        self._lock = threading.RLock()
        # Donus teyidi (yeşil/kırmızı mum) varsayılan KAPALI: ölçümde
        # sinyali bar başına %9-19'dan %1,5-4,7'ye düşürüyordu.
        self.confirm = bool(config.PAPER_CONFIRM)
        # SHORT kurali: "pullback" (varsayilan) | "entry"
        self.short_rule = config.PAPER_SHORT_RULE
        # Karar mekanizmasi:
        #   "range"  -> fiyat penceresinin taban/zirvesi (varsayilan)
        #   "signal" -> gosterge analizinin AL/SAT sinyali
        self.mode = config.PAPER_MODE
        self.last_signal = None
        # Sinyal modunda surekli ac-kapa (ve komisyon) engellemek icin
        # minimum tutma suresi (bar). 0 = kisit yok.
        self.min_hold_bars = int(config.PAPER_MIN_HOLD_BARS)
        # Islem gunlugu: None = otomatik (yalniz canli surecte yaz),
        # True = zorla ac, False = kapat. Testler True ile dogrular.
        self.trade_log: Optional[bool] = None
        # ---- Trend (Supertrend) modu ---------------------------------
        # Bu degerler arayuzden degistirilebilir (configure(risk_pct=...)).
        self.trend_period = int(config.PAPER_TREND_PERIOD)
        self.trend_mult = float(config.PAPER_TREND_MULT)
        self.trend_stop_atr = float(config.PAPER_TREND_STOP_ATR)
        self.trend_trail_atr = float(config.PAPER_TREND_TRAIL_ATR)
        self.trend_risk_pct = float(config.PAPER_TREND_RISK_PCT)
        self.trend_max_lev = float(config.PAPER_TREND_MAX_LEV)
        # Trend modunda KÂR KİLİDİ: fiyat %3 ilerleyince pozisyon kapanır,
        # kâr cüzdana yazılır, kısa bir bekleme sonrası pozisyon TEKRAR
        # DEĞERLENDİRİLİR (kullanıcı isteği).
        self.trend_lock_pct = float(config.PAPER_TREND_LOCK_PCT)
        # Kâr kilidi sonrası davranış:
        #   "protected" : aynı yönde HEMEN yeniden pozisyon açılır, stop
        #                 kârın yazıldığı seviyede (bankalanan kâr korunur)
        #   "wait"      : kısa bekleme, sonra pozisyon yeniden değerlendirilir
        self.trend_lock_reentry = str(
            getattr(config, "PAPER_TREND_LOCK_REENTRY", "protected"))
        # Girişte "optimum nokta" filtresi: long icin tepeye, short icin
        # dibe yakin fiyatlarda giris yapilmaz (0 = kapalı).
        self.trend_pull_atr = float(
            getattr(config, "PAPER_TREND_PULL_ATR", 0.0))
        self.trend_pull_bars = int(
            getattr(config, "PAPER_TREND_PULL_BARS", 20))
        # Pozisyon değişimi (LONG <-> SHORT) sonrası bekleme: yeni pozisyon
        # açılmaz, piyasa biraz durulur. Kullanıcı isteği: 5 dakika.
        self.flip_cooldown_ms = float(config.PAPER_FLIP_COOLDOWN_SEC) * 1000
        # Kâr kilidi sonrası bekleme (1-2 dakika).
        self.lock_cooldown_ms = float(config.PAPER_LOCK_COOLDOWN_SEC) * 1000
        # ---- EVRENSEL KURALLAR (tüm modlar, kullanıcı kuralı) ----------
        # 1) KÂR BANKASI: açık pozisyon KENDİ GİRİŞ FİYATINA göre +%X
        #    kârda nakde çevrilir; kâr cüzdanda kalır, sonra sinyal
        #    yeniden değerlendirilip en uygun yönde devam edilir.
        #    (trend/muro kendi kilit bloklarını kullanır; onların
        #    varsayılanları da %2'ye eşitlendi.)
        # 2) BAŞABAŞ KORUMASI: pozisyon ZARARA GEÇEMEZ — fiyat giriş
        #    fiyatına geri dönüp dokunursa pozisyon kapatılır. Tam
        #    girişte değil, giriş + komisyon payı kadar önce (yoksa
        #    net kâr 0'ın altına düşer). Giriş barında devreye girmez.
        self.bank_pct = float(getattr(config, "PAPER_BANK_PCT", 0.02))
        self.breakeven_buf = float(
            getattr(config, "PAPER_BREAKEVEN_BUF", 0.0012))
        # Yeni pozisyon açılamayacak ana kadar (piyasa zamanı, ms).
        self._no_entry_until = 0.0
        self._backtesting = False
        # STOP SONRASI RE-ENTRY KURALI (trend modu)
        #
        # Stop'a yakilan pozisyondan sonra ayni yone hemen girilmez: fiyat
        # once STOP SEVIYESINI GERI ALMALI (reclaim). Aksi halde (a) ayni
        # fiyattan tekrar stop olur (dongu), (b) "kazani sat, kaybedeni
        # tut" tuzagina dusulur.
        #
        # ONEMLI: Bu kural olmadan stop sonrasi yeni pozisyon hic
        # acilmadigi icin KAR KILIDME de hic calismiyordu.
        self._reclaim_side = ""      # "LONG" / "SHORT" / ""
        self._reclaim_level = 0.0
        # Reclaim sartinin dusecegi BAR SAYISI; 0 = sart yok (dustu).
        # Bar bazlidir: 4h/1d modlarinda 2 saat anlamsiz; 12 bar her dilimde
        # tutarli (5m'de 1 saat).
        self._reclaim_out_bars = 0
        # Durum olayi yazma suyu (ms): ayni engel spamini onler.
        self._state_log_until = 0.0
        self.trend_lock_reentry = str(
            getattr(config, "PAPER_TREND_LOCK_REENTRY", "protected"))
        # Girişte "optimum nokta" filtresi: long icin tepeye, short icin
        # dibe yakin fiyatlarda giris yapilmaz (0 = kapalı).
        self.trend_pull_atr = float(
            getattr(config, "PAPER_TREND_PULL_ATR", 0.0))
        self.trend_pull_bars = int(
            getattr(config, "PAPER_TREND_PULL_BARS", 20))
        # ---- 1m Optimized modu --------------------------------------------
        # Multi-timeframe: 15m Supertrend trend + 5m confirmation + 1m EMA20 pullback
        # Filters: ADX>20, Vol z-score > -1.5, ATR percentile 10-90%, Session 00-06 UTC
        # Cooldown: 100 bars, Min hold: 30 bars
        # Risk: 0.3%/trade, Max effective leverage 5x, Stop 3*ATR (min 0.15%), Trail 5*ATR
        # Session filter: 00-06 UTC
        self.mode_1m_trend_period = int(config.PAPER_1M_TREND_PERIOD)
        self.mode_1m_trend_mult = float(config.PAPER_1M_TREND_MULT)
        self.mode_1m_pullback_ema = int(config.PAPER_1M_PULLBACK_EMA)
        self.mode_1m_pullback_atr = float(config.PAPER_1M_PULLBACK_ATR)
        self.mode_1m_cooldown = int(config.PAPER_1M_COOLDOWN)
        self.mode_1m_min_hold = int(config.PAPER_1M_MIN_HOLD)
        self.mode_1m_adx_min = int(config.PAPER_1M_ADX_MIN)
        self.mode_1m_vol_z_min = float(config.PAPER_1M_VOL_Z_MIN)
        self.mode_1m_atr_pct_min = float(config.PAPER_1M_ATR_PCT_MIN)
        self.mode_1m_atr_pct_max = float(config.PAPER_1M_ATR_PCT_MAX)
        self.mode_1m_stop_atr = float(config.PAPER_1M_STOP_ATR)
        self.mode_1m_trail_atr = float(config.PAPER_1M_TRAIL_ATR)
        self.mode_1m_min_stop_pct = float(config.PAPER_1M_MIN_STOP_PCT)
        self.mode_1m_max_stop_pct = float(config.PAPER_1M_MAX_STOP_PCT)
        self.mode_1m_risk_pct = float(config.PAPER_1M_RISK_PCT)
        self.mode_1m_max_lev = float(config.PAPER_1M_MAX_LEV)
        self.mode_1m_session_filter = bool(config.PAPER_1M_SESSION_FILTER)
        # ---- PPT (Pivot Point Supertrend) modu --------------------------
        # Kullanıcı isteği: 5 dk periyodu + PP-Supertrend karar
        # mekanizması (core/ppst.py). Trend ailesiyle aynı pozisyon
        # yönetimi (stop/trail/kâr kilidi/reclaim).
        self.mode_ppt_period = int(config.PAPER_PPT_PERIOD)
        self.mode_ppt_mult = float(config.PAPER_PPT_MULT)
        self.mode_ppt_pull_atr = float(config.PAPER_PPT_PULL_ATR)
        self.mode_ppt_pull_bars = int(config.PAPER_PPT_PULL_BARS)
        self.mode_ppt_stop_atr = float(config.PAPER_PPT_STOP_ATR)
        self.mode_ppt_trail_atr = float(config.PAPER_PPT_TRAIL_ATR)
        self.mode_ppt_min_stop_pct = float(config.PAPER_PPT_MIN_STOP_PCT)
        self.mode_ppt_max_stop_pct = float(config.PAPER_PPT_MAX_STOP_PCT)
        self.mode_ppt_risk_pct = float(config.PAPER_PPT_RISK_PCT)
        self.mode_ppt_max_lev = float(config.PAPER_PPT_MAX_LEV)
        # ---- MURO modu -------------------------------------------------
        # Yeni algoritma: Supertrend yonu + geri cekilme girisi +
        # kâr kilitleme (kâr cüzdana yazilir, ayni yönde yeniden girilir).
        self.muro_cfg = muro_mod.MuroConfig.from_config()
        self.muro_risk_pct = float(config.PAPER_MURO_RISK_PCT)
        self.muro_max_lev = float(config.PAPER_TREND_MAX_LEV)
        # ---- AUTO FIB (skor tabanli + aralic motor) -------------------------
        # Skor modlari (sadece MA / sadece osilator / sinyal) karar
        # serisine ve aralik pencere motoruna AUTO FIB retracement:
        # altin cebede GÜÇLÜ, ucda engel (skor modlari) / altin cebede
        # ek giris (aralik motor). Olcum: tools/research_fib2.py.
        self.fib_score_on = bool(
            getattr(config, "PAPER_FIB_SCORE_ON", False))
        self.fib_range_on = bool(
            getattr(config, "PAPER_FIB_RANGE_ON", False))
        self.fib_window = int(getattr(config, "PAPER_FIB_WINDOW", 160))
        self.fib_gate = float(getattr(config, "PAPER_FIB_GATE", 0.15))
        # ---- DUZELTICI (seri kilidi) -------------------------------------
        # Zarar biten islemden sonra K BAR yeni giris yok; cikislar
        # (stop/banka/likidasyon) her zaman serbest. TESHIS:
        # tools/research_teshis.py — kayip serileri kumali.
        self.corr_on = bool(getattr(config, "PAPER_CORR_ON", False))
        self.corr_pause_bars = int(
            getattr(config, "PAPER_CORR_PAUSE_BARS", 4))
        self._corr_until = 0
        # Skor modlarinda (corr_on=True iken) basabas tamponi DUZELTICI
        # degerini kullanir: dar tampon (%0.12) komisyon-trip kayip
        # uretir; genis tampon fiyat geldiginde +tampon mikrokâr verir.
        self.corr_be_buf = float(
            getattr(config, "PAPER_CORR_BE_BUF", 0.0))
        # OLCUM yardimcisi: True iken stake start_balance'tan sabit
        # alinir (compounding yok) — konfig karsilastirmalari adil olsun.
        self.fixed_stake = False
        # Skor modlarinda buyuk tolerans stop (giris x (1-stop_down)).
        # Koken: mikro-klip (BE buffer) pozisyonlari +"micro" kesip
        # +2% bankaya ulastirmiyordu (olcum: tools/research_be2.py);
        # kaba tolerans stop + banka kombinasyonu tek duzeltme yolu.
        self.corr_stop_down = float(
            getattr(config, "PAPER_CORR_STOP_DOWN", 0.0))
        self.corr_tfs = set(getattr(config, "PAPER_CORR_TFS", {"1h"}))
        # ARM: zarar yonune ters sinyal gelmeden yeni giris acilmaz.
        self.corr_arm_on = bool(getattr(config, "PAPER_CORR_ARM_ON", False))
        self._corr_arm = ""                     # zarar yonu (LONG/SHORT)
        # Sadece GÜÇLÜ sinyaller giris acar (zayif AL/SAT -> NÖTR).
        self.corr_strong_only = bool(
            getattr(config, "PAPER_CORR_STRONG_ONLY", False))
        # GUC yen yazimi gate ONCESI (arm kurali zayif sinyalden
        # etkilenmesin): olcum tools/research_karar2.py.
        self.corr_strong_first = bool(
            getattr(config, "PAPER_CORR_STRONG_FIRST", False))
        # LIMIT-dolum cikislarda maker ucreti (resting emir gercekcigi).
        self.maker_rate = float(getattr(config, "PAPER_MAKER_RATE", 0.0002))
        # ---- TICK (super-hizli limit scalper) ----
        self.tk_on = bool(getattr(config, "PAPER_TK_ON", False))
        self.tk_tp = float(getattr(config, "PAPER_TK_TP", 0.002))
        self.tk_sl = float(getattr(config, "PAPER_TK_SL", 0.003))
        self.tk_window = int(getattr(config, "PAPER_TK_WIN", 60))
        self.tk_theta_max = float(getattr(config, "PAPER_TK_THETA_MAX", 0.85))
        self.tk_theta_min = float(getattr(
            config, "PAPER_TK_THETA_MIN", 0.44))
        self.tk_vol_mult = float(getattr(config, "PAPER_TK_VOL_MULT", 1.0))
        self.tk_fill = float(getattr(config, "PAPER_TK_FILL", 0.55))
        self.tk_trend = bool(getattr(config, "PAPER_TK_TREND", False))
        # ---- TIK duzeltici knob'lar (canli HBAR cogor teshisi) ----
        # Stop-sonrasi K bar bekletme: secikici "azap degirmeni" (stop ->
        # ters yon giris -> stop zinciri) elenir. 0 = kapali.
        self.tk_pause_bars = int(getattr(
            config, "PAPER_TK_PAUSE_BARS", 0))
        # BE kogusu: fayda TP mesafesinin trig Kadarina ulasinca stop
        # girise cekilir (basabas klip, honest bar-dolum); kayiplarin
        # bir kismi ~sifira konelisir. False = kapali.
        self.tk_be = bool(getattr(config, "PAPER_TK_BE", False))
        self.tk_be_trig = float(getattr(config, "PAPER_TK_BE_TRIG", 0.5))
        self.tk_be_lock = float(getattr(config, "PAPER_TK_BE_LOCK", 0.0))
        # Ayni salinim yonune PEKISME yeniden giris yok (cift giris
        # israfi). False = kapali.
        self.tk_leg_flip = bool(getattr(
            config, "PAPER_TK_LEG_FLIP", False))
        # ---- TK yildiz durumu (ac/kapa kurali grafik yildizina
        # bagli: yesil->LONG, kirmizi->SHORT, gri->TERS) ----
        self.tk_sig_son = ""          # son ISLENMIS yildiz etiketi
        self.tk_hedef = 0             # +1 LONG / -1 SHORT / 0 bekle
        self.tk_hedef_kaynak = ""     # hedefi kuran yildiz etiketi
        #   (AL/GÜÇLÜ AL/SAT/GÜÇLÜ SAT/NÖTR — gri akislar icin tek-gecerlik)
        self.tk_pend_close = None     # flip kapanis dokunma seviyesi
        self.tk_pend_entry = None     # (yon, seviye) giris limit ARM
        self.tk_pend_bar = 0          # ARM edildigi bar acilis zamani
        # ---- TİK2 (2026-11-11, list3 (1).xlsx): AL/SAT + KAPAT ----
        # Karar, core/tk2_rules.py 199 satırlık durum tablosundan üretilir:
        # yazılan durumlar aynen eşleşir, en özel satır kazanır. AL LONG,
        # SAT SHORT, AL-KAPAT açık LONG'u, SAT-KAPAT açık SHORT'u kapatır;
        # NÖTR her pozisyonu kapatır. Üç varyant: tk2 (iki yön),
        # tk2_long (yalnız AL/AL-KAPAT), tk2_short (yalnız SAT/SAT-KAPAT).
        self._tk2_yesil = False       # yerlesen yesil gordu mu (gri tipi)
        self._tk2_min_hold = int(getattr(
            config, "PAPER_TK2_MIN_HOLD", 0) or 0)
        self._tk_son_islem_t = 0.0    # son ac/kapa bar zamani (1 dk bekleme)
        self.tk_after_ms = float(getattr(
            config, "PAPER_TK_AFTER_SEC", 60)) * 1000.0
        self.tk_confirm = int(getattr(config, "PAPER_TK_CONFIRM_BARS", 2))
        self.tk_sar = bool(getattr(config, "PAPER_TK_SAR", True))
        self.tk_sar_mean = int(getattr(config, "PAPER_TK_SAR_MEAN", 10))
        self.tk_sar_minpct = float(
            getattr(config, "PAPER_TK_SAR_MINPCT", 0.002))
        # ---- GRAFIK CIZGI SIRASI (MA ribbon) kilidi ----
        # EMA20>EMA50>EMA200 (yukselis dizilimi) iken yalniz LONG,
        # ters dizilimde yalniz SHORT. Yildiz hesabi degismez.
        self.tk_ribbon = bool(getattr(config, "PAPER_TK_RIBBON", True))
        self.tk_ribbon_flip = bool(
            getattr(config, "PAPER_TK_RIBBON_FLIP", True))
        self.tk_ribbon_mode = str(
            getattr(config, "PAPER_TK_RIBBON_MODE", "cross"))
        # Chop teshisi (2026-10-31, canli): EMA20/EMA50 mikro-kesismeleri
        # her 1-2 dk'da yon ceviriyor; girisler donus tepelerine denk
        # geliyor. Iki yumusatma:
        #   * deadband: |EMA20-EMA50| fiyatin bu oranindan kucukse
        #     kesisme SAYILMAZ (onceki yon korunur).
        #   * confirm: yeni yon ancak bu kadar KAPALI bar ayni kaldiysa
        #     gecerli (onceki yon korunur).
        self.tk_rib_deadband = float(
            getattr(config, "PAPER_TK_RIB_DEADBAND", 0.0005))
        self.tk_rib_confirm = int(
            getattr(config, "PAPER_TK_RIB_CONFIRM", 2))
        self._tk_rib_hist: list = []
        # GIRIS TETIGI (chop): 0 = sinyal fiyatindan ANINDA gir.
        # >0 = yildiz yonunde bu kadar OTEDE stop-tetik bekle (fiyat
        # sinyal yonunde ilerlemezse giris olmaz -> tukenmis donus
        # tepelerine alim/satim elenir).
        self.tk_entry_offset = float(
            getattr(config, "PAPER_TK_ENTRY_OFFSET", -0.001))
        # Trend yoksa (rib==0) yildiz tek basina giris acmasin.
        self.tk_require_trend = bool(
            getattr(config, "PAPER_TK_REQUIRE_TREND", True))
        # ---- PIYASA HAFIZASI (2026-10-31, canli ENA deseni) ----------
        # ENA 1m: 8 islem, 2K/6Z. Uc kayip AYNI seviyede ust uste:
        # LONG 0,1945 / 0,1944 / 0,1946 -> hepsi 0,1938-0,1939'da stop.
        # Ders: (a) seri halinde zarar = rejim bozuk, islem acmayi birak;
        # (b) zarar edilen giris SEVIYESI bir sure "yanmis" sayilir,
        # ayni yonde oraya tekrar girilmez (seviye hafizasi).
        self.tk_streak_n = int(getattr(config, "PAPER_TK_STREAK_N", 2))
        self.tk_streak_bars = int(
            getattr(config, "PAPER_TK_STREAK_BARS", 1))
        self.tk_level_ban = float(
            getattr(config, "PAPER_TK_LEVEL_BAN", 0.002))
        self.tk_level_bars = int(getattr(config, "PAPER_TK_LEVEL_BARS", 1))
        # Trend egimi esigi: EMA20 son K barda fiyatin bu orani kadar
        # kaymiyorsa trend "yatay" sayilir, giris yok (0=kapali).
        self.tk_trend_slope = float(
            getattr(config, "PAPER_TK_TREND_SLOPE", 0.0))
        self.tk_slope_bars = int(getattr(config, "PAPER_TK_SLOPE_BARS", 5))
        self._tk_seri = 0             # arka arkaya zarar sayaci
        self._tk_seri_t = 0.0         # frenin basladigi bar zamani
        self._tk_kayip_giris = 0.0    # son zararli islemin GIRIS fiyati
        self._tk_kayip_giris_t = 0.0  # o giris zaman damgasi (ms)
        self._tk_rib_bar = 0          # ribbon onbellegi: kapanan bar
        self._tk_rib_val = 0          # +1 / -1 / 0
        self.tk_bank_pct = float(getattr(config, "PAPER_TK_BANK_PCT", 0.035))
        # TİK2 SABİT KÂR BANKASI (2026-11-11 kullanıcı kuralı): açık
        # pozisyonun DOLAR kârı bu eşiğe ulaşınca kapanır ve kazanç
        # cüzdana yazılır. İki yönde de geçerli; varsayılan 10$. 0 = kapalı.
        self.tk2_bank_usd = float(
            getattr(config, "PAPER_TK2_BANK_USD", 10.0))
        # ---- VOLATILITE DUYARLILIGI (2026-11-01, canli IK deseni) ---
        # IK 1m: 23 islem (4K/19Z), net -140$. Butun kayiplar tam
        # %0,30 stop: sabit stop 1m gurultu genisligi icinde kalir,
        # giris "stop avina" doner. Stop ARTIK fiyatin ATR'siyle
        # esnekler: stop = max(SL, ATR*SL_ATR). Banka esigi riskle
        # orantili buyudugu icin R:R tabani korunur.
        self.tk_sl_atr = float(getattr(config, "PAPER_TK_SL_ATR", 0.0))
        # ---- RISK-TABANLI BE (kâr koruma klip) ----
        # Acik kar, stop mesafesinin tk_be_risk katina ulastiysa stop
        # girise (komisyon dahil) cekilir -> "once +0,3% sonrada geri
        # donus" tipi tam-kayip islemleri ~0'a (basabas) iner.
        self.tk_be_risk = float(getattr(config, "PAPER_TK_BE_RISK", 0.0))
        # ---- ZAMAN STOPU ----
        # Islem tk_time_bars bar boyunca sonuca ulasmadiysa kapanir:
        # chop'ta pozisyon tutmak drift kaybidir.
        self.tk_time_bars = int(getattr(config, "PAPER_TK_TIME_BARS", 0))
        # ---- CANLI ZARAR DUZELTMESI (2026-10-31) --------------------
        # Canli olcum (66 islem, net -330$): stop kaybi ~bakiyenin
        # %2,4'u + komisyon, banka kazanci ~%2,5 -> brut R:R ~1:1 ve
        # komisyonla negatif beklenti. Uc knop:
        #   * tk_fraction: TK pozisyonu cuzdan fraksiyonunun bu kadari
        #     (mutlak kayip kuculur, sermaye daha uzun yasar).
        #   * tk_bank_rr: banka esigi EN AZ stop mesafesinin bu kati
        #     (kazanc stop kaybini komisyonla birlikte karsilar).
        #   * tk_pause_bars: zarar sonrasi K bar ayni yonde yeni giris
        #     yok (chop azap degirmeni).
        self.tk_fraction = float(getattr(config, "PAPER_TK_FRACTION", 0.50))
        # ALGO-GRAF koruyucu stop (giris fiyatindan ters yon orani).
        # 0 = kapali; kural cikislari her zaman gecerlidir.
        self.algo_sl = float(getattr(config, "PAPER_ALGOGRAF_SL", 0.01))
        # ALGO-GRAF KÂR BANKASI (2026-11-14 kullanici kurali): acik
        # pozisyonun kari bu DOLAR tutarina ulasinca pozisyon kapatilir,
        # net kar cuzdana yazilir ve AYNI yonde, AYNI ana para × kaldiraç
        # notional ile ANINDA yeniden girilir (pozisyon kaybolmaz,
        # bankalanan kar pozisyonu BUYUTMEZ). Yeni esik taze +tutar kardir.
        # Arayuzden "Uygula" ile acik pozisyona aninda uygulanir; 0 = kapali.
        self.algo_bank_usd = float(
            getattr(config, "PAPER_ALGOGRAF_BANK_USD", 10.0))
        # ALGO-GRAF ZARAR FRENİ (2026-11-21/24 kullanici kurali — TÜM
        # ALGO-GRAF modlari: `algograf` / `algograf_short` / `algograf_long`):
        # acik pozisyonun NET zarari bu DOLAR tutarina ulasinca pozisyon
        # LIMIT (maker) cikisiyla kapatilir ve `algo_loss_pause_ms` boyunca
        # (varsayilan 1 dakika) yeni giris yapilmaz. Arayuzden
        # degistirilebilir; 0 = kapali.
        self.algo_loss_usd = float(
            getattr(config, "PAPER_ALGOGRAF_LOSS_USD", 5.0))
        self.algo_loss_pause_ms = float(
            getattr(config, "PAPER_ALGOGRAF_LOSS_PAUSE_MS", 60_000))
        # TAKİPÇİ flip kaybı düzeltmesi (2026-12-02/03):
        #   * bank_reentry: "wait1" -> banka sonrası 1 bar bekle, sinyal
        #     hâlâ aynıysa devam. "wait" = sinyal değişene kadar bekle
        #     (trendde takılır), "immediate" = eski anında dönüş.
        #   * sl_atr: girişe kurulan LIMIT koruyucu stop (ATR katı;
        #     0 = kapalı). Banka +10$ iken flip kaybı -30…-45$ oluyordu.
        self.takipci_bank_reentry = str(
            getattr(config, "PAPER_TAKIPCI_BANK_REENTRY",
                    "immediate")).strip().lower()
        self.takipci_bank_wait_bars = int(
            getattr(config, "PAPER_TAKIPCI_BANK_WAIT_BARS", 1))
        self.takipci_sl_atr = float(
            getattr(config, "PAPER_TAKIPCI_SL_ATR", 0.0))
        # Stop sonrasi ayni yone yeniden giris (2026-12-03): en az
        # `stop_reentry_bars` bar bekle + fiyat stoplanan girisimizin
        # `stop_confirm_atr` ATR otesine gecsin. 0 = eski kilit.
        self.takipci_stop_reentry_bars = int(
            getattr(config, "PAPER_TAKIPCI_STOP_REENTRY_BARS", 0))
        self.takipci_stop_confirm_atr = float(
            getattr(config, "PAPER_TAKIPCI_STOP_CONFIRM_ATR", 0.0))
        # Zarar freni sonrasi bekleme bitis ani (ms).
        self._algo_loss_pause_until = 0.0
        # Stop/banka sonrasi ayni yonde yeniden giris kilidi (LONG/SHORT/"").
        self._algo_stop_kilit = ""
        # Kilidin kuruldugu bar, referans giris fiyati ve kaynagi
        # ("bank" / "stop"). Suresi dolunca trend teyidiyle acilir.
        self._algo_kilit_bar = 0
        self._algo_kilit_giris = 0.0
        self._algo_kilit_kaynak = ""
        self.tk_bank_rr = float(getattr(config, "PAPER_TK_BANK_RR", 1.8))
        self._tk_kayip_t = 0.0        # son zararli kapanis bar zamani
        self._tk_kayip_yon = 0        # son zararli kapanis yonu (+1/-1)
        self._tk_kayip_giris = 0.0    # son zararli islemin GIRIS fiyati
        self._tk_kayip_giris_t = 0.0  # o giris zaman damgasi (ms)
        self._tk_seri = 0             # arka arkaya zarar sayaci
        self._tk_seri_t = 0.0         # seri freni baslangic zamani
        self._tk_hist_bar = 0         # son kapali bar zaman mhr
        self._tk_hist_y1 = ""         # son kapali barin yildizi
        self._tk_hist_bar2 = 0        # onceki kapali bar zaman mhr
        self._tk_hist_y2 = ""         # onceki kapali barin yildizi
        self._bars_held = 0
        self._last_bar_time = 0
        # Son LONG'dan bu yana ulasilan en yuksek fiyat. SHORT karari
        # "buradan geri cekildi mi" sorusuna dayanir.
        self.long_peak = 0.0
        self._on_event = on_event
        self._short_hull_al_pending = False
        self._long_hull_sat_pending = False
        # Beklemenin basladigi bar (bir sonraki mumda onay aranir).
        self._short_hull_al_bar = 0
        self._long_hull_sat_bar = 0
        self.running = False
        self.position: Optional[Position] = None
        self.last_long_price: Optional[float] = None
        self.long_peak: float = 0.0
        self.trades: list[Trade] = []

        # Geriye donuk test (backtest) ozeti. Simulator BASLATILDIGINDA
        # grafikteki mumlarin BASINDAN simule edilir; boylece "simdiye
        # kadar ne kadar kazanirdi" sorusu olculmus olur.
        self.backtest_stats: Optional[dict] = None
        self._quiet = False        # backtest sirasinda olay basilmaz
        # Canli odagin basladigi an (yalnizca "Trade Basla" akisinda).
        self._live_started_at: Optional[float] = None

        # Kâr/zarar bu değere göre hesaplanır. Kullanıcı başlangıç bakiyesini
        # değiştirirse burası da güncellenir; aksi halde "başlangıç 1000,
        # bakiye 5000" durumunda %400 kâr görünürdü.
        self.start_balance = float(balance)

        # istatistikler
        self.gross_pnl = 0.0
        self.commission_paid = 0.0
        self.wins = 0
        self.losses = 0
        # ALGO-GRAF kismi kar bankasinda cuzdana yazilan toplam kar.
        self.banked_profit = 0.0

    # ------------------------------------------------------------------
    # Ayarlar
    # ------------------------------------------------------------------
    def configure(self, balance: Optional[float] = None,
                  leverage: Optional[float] = None,
                  fee_rate: Optional[float] = None,
                  wallet_fraction: Optional[float] = None,
                  lookback: Optional[int] = None,
                  confirm: Optional[bool] = None,
                  short_rule: Optional[str] = None,
                  mode: Optional[str] = None,
                  min_hold: Optional[int] = None,
                  risk_pct: Optional[float] = None,
                  lock_pct: Optional[float] = None,
                  pull_atr: Optional[float] = None,
                  tk2_bank_usd: Optional[float] = None,
                  algo_bank_usd: Optional[float] = None,
                  algo_loss_usd: Optional[float] = None) -> None:
        with self._lock:
            self._configure(balance, leverage, fee_rate, wallet_fraction,
                            lookback, confirm, short_rule, mode, min_hold,
                            risk_pct, lock_pct, pull_atr, tk2_bank_usd,
                            algo_bank_usd, algo_loss_usd)

    def _configure(self, balance: Optional[float] = None,
                   leverage: Optional[float] = None,
                   fee_rate: Optional[float] = None,
                   wallet_fraction: Optional[float] = None,
                   lookback: Optional[int] = None,
                   confirm: Optional[bool] = None,
                   short_rule: Optional[str] = None,
                   mode: Optional[str] = None,
                   min_hold: Optional[int] = None,
                   risk_pct: Optional[float] = None,
                   lock_pct: Optional[float] = None,
                   pull_atr: Optional[float] = None,
                   tk2_bank_usd: Optional[float] = None,
                   algo_bank_usd: Optional[float] = None,
                   algo_loss_usd: Optional[float] = None) -> None:
        if balance is not None and balance > 0:
            self.balance = float(balance)
            # Yeni baslangic bakiyesi: kâr/zarar buna gore olcerilir.
            # Pozisyon aciksa kâr hesabini bozmamak icin eski kalibrasyon
            # korunur (kimse yanlis "sifir kâr" gormesin).
            if self.position is None:
                self.start_balance = self.balance
        if leverage is not None and 1 <= leverage <= 125:
            self.leverage = float(leverage)
        if fee_rate is not None and 0 <= fee_rate < 0.01:
            self.fee_rate = float(fee_rate)
        if wallet_fraction is not None and 0 < wallet_fraction <= 1:
            self.wallet_fraction = float(wallet_fraction)
        if lookback is not None and 3 <= int(lookback) <= 200:
            self.lookback = int(lookback)
        if confirm is not None:
            self.confirm = bool(confirm)
        if short_rule in ("pullback", "entry"):
            self.short_rule = short_rule
        if mode in ("range", "signal", "signal_long", "signal_exit",
                    "ma_only", "osc_only", "trend", "muro", "1m", "ppt",
                    "tk", "tk2", "tk2_long", "tk2_short",
                    "hareketli_yeni", "hareketli_yeni_long", "hareketli_yeni_short") \
                or algograf.is_algograf_mode(mode) \
                or takipci.is_takipci_mode(mode) \
                or hareketli_yeni.is_mode(mode):
            if mode != self.mode:
                # Mod degisti: onceki sinyal gecersiz.
                self.last_signal = None
                # Stop sonrasi yeniden giris kilidi de moda baglidir.
                self._algo_stop_kilit = ""
                # Onceki modun zarar freni / Min. bekleme suresi yeni
                # moda tasinmaz (TAKIPCI'de bar bazli uzun olabilir).
                self._algo_loss_pause_until = 0.0
            self.mode = mode
        if algograf.is_algograf_mode(self.mode):
            # Koruyucu stop orani config'ten taze okunur (restart ile
            # degisir; arayuzden mod secimi stopu kapatmaz).
            self.algo_sl = float(getattr(config, "PAPER_ALGOGRAF_SL",
                                         self.algo_sl))
        if takipci.is_takipci_mode(self.mode):
            # TAKİPÇİ koruma ayarları da config'ten taze okunur.
            self.takipci_sl_atr = float(getattr(
                config, "PAPER_TAKIPCI_SL_ATR", self.takipci_sl_atr))
            self.takipci_bank_reentry = str(getattr(
                config, "PAPER_TAKIPCI_BANK_REENTRY",
                self.takipci_bank_reentry)).strip().lower()
            self.takipci_bank_wait_bars = int(getattr(
                config, "PAPER_TAKIPCI_BANK_WAIT_BARS",
                self.takipci_bank_wait_bars))
            self.takipci_stop_reentry_bars = int(getattr(
                config, "PAPER_TAKIPCI_STOP_REENTRY_BARS",
                self.takipci_stop_reentry_bars))
            self.takipci_stop_confirm_atr = float(getattr(
                config, "PAPER_TAKIPCI_STOP_CONFIRM_ATR",
                self.takipci_stop_confirm_atr))
        if hareketli_yeni.is_mode(self.mode):
            # HAREKETLİ_YENİ ayarları: TAKİPÇİ ile aynı davranış
            # Kâr bankası, zarar freni, Min. bekleme
            # Koruyucu stop KAPALI
            pass
        if mode == "tk" or tk2_rules.is_tk2_mode(mode):
            # YILDIZ KURALI (2026-10-28, kullanici istegi): pozisyon
            # yildiz DEGISIMINE kadar tutulur — bu yuzden TP ve BE
            # klip KAPALI (kylip yildizdan once kapatirdi ve grafikte
            # "yesil yildiz ama uzun pozisyon yoku" gorunurdü).
            # Cikislar: yildiz flip (maker kapanis) veya SL (taker,
            # koruyucu). SL kaldirildiysa pozisyon kontrolsuz kalir.
            self.tk_on = True
            self.tk_tp = 0.0                       # TP kapali: yildizda tut
            self.tk_be = False                     # BE klip kapali: ayni
            # Canli zarar duzeltmesi knoplari (config'ten taze okunur).
            self.tk_fraction = float(getattr(
                config, "PAPER_TK_FRACTION", self.tk_fraction))
            self.tk_bank_rr = float(getattr(
                config, "PAPER_TK_BANK_RR", self.tk_bank_rr))
            self.tk_pause_bars = int(getattr(
                config, "PAPER_TK_PAUSE_BARS", self.tk_pause_bars))
            self.tk_rib_deadband = float(getattr(
                config, "PAPER_TK_RIB_DEADBAND", self.tk_rib_deadband))
            self.tk_rib_confirm = int(getattr(
                config, "PAPER_TK_RIB_CONFIRM", self.tk_rib_confirm))
            self.tk_entry_offset = float(getattr(
                config, "PAPER_TK_ENTRY_OFFSET", self.tk_entry_offset))
            self.tk_require_trend = bool(getattr(
                config, "PAPER_TK_REQUIRE_TREND",
                self.tk_require_trend))
            self.tk_streak_n = int(getattr(
                config, "PAPER_TK_STREAK_N", self.tk_streak_n))
            self.tk_streak_bars = int(getattr(
                config, "PAPER_TK_STREAK_BARS", self.tk_streak_bars))
            self.tk_level_ban = float(getattr(
                config, "PAPER_TK_LEVEL_BAN", self.tk_level_ban))
            self.tk_level_bars = int(getattr(
                config, "PAPER_TK_LEVEL_BARS", self.tk_level_bars))
            self.tk_sl_atr = float(getattr(
                config, "PAPER_TK_SL_ATR", self.tk_sl_atr))
            self.tk_be_risk = float(getattr(
                config, "PAPER_TK_BE_RISK", self.tk_be_risk))
            self.tk_time_bars = int(getattr(
                config, "PAPER_TK_TIME_BARS", self.tk_time_bars))
            # Ac/kapa beklemesi mod degisiminde sifirlanmasin: TK1 60 sn.
            self.tk_after_ms = float(getattr(
                config, "PAPER_TK_AFTER_SEC", 60)) * 1000.0
            if "BTC" in self.symbol:
                self.tk_theta_max = 0.678          # (legacy: cikis only)
                self.tk_theta_min = 0.44
                self.tk_sl = 0.005                 # BTC: genis SL
                self.tk_vol_mult = 1.0
            else:
                # yogun seti: SL %0.3
                self.tk_sl = 0.003
                self.tk_vol_mult = 1.0
                self.tk_leg_flip = False
            if tk2_rules.is_tk2_mode(mode):
                # TİK2 (kullanici kurali 2026-11-11, list3 (1).xlsx): karar
                # kaynagi core/tk2_rules.py 199 satirlik POZİYON tablosudur;
                # yazilan durumlar aynen eslesir, en ozel satir kazanir.
                # AL=LONG, SAT=SHORT, AL-KAPAT/SAT-KAPAT ilgili yonu
                # kapatir, NÖTR pozisyonu kapatir. Varyant (tk2 / tk2_long /
                # tk2_short) seri uretiminde filtrelenir. HULL/VWMA kapali.
                # SAR (stop→ters) ve ribbon-flip mekaniksel olarak
                # ENGELLENIR (kural disi yon uretmemeli).
                self.tk_sar = False
                self.tk_ribbon_flip = False
                # AC/KAPA SONRASI BEKLEME: 2026-11-07 kullanici karariyla
                # KALDIRILDI (0 sn). Onceki kural 2 dakikaydi; canlida
                # pozisyonu kaciriyordu. TK1'in 60 sn'si DEGISMEZ.
                self.tk_after_ms = float(getattr(
                    config, "PAPER_TK2_AFTER_SEC", 0)) * 1000.0
                # GIRIS: TİK2 yildiz kurali "o anda" calisir; TK1'in
                # pullback limiti dusuk dilimlerde hic dolmuyor ya da
                # gec giriyordu (olcum: config.PAPER_TK2_ENTRY_OFFSET).
                # Yildiz hesabi degismez, yalniz dolum mekanigi.
                self.tk_entry_offset = float(getattr(
                    config, "PAPER_TK2_ENTRY_OFFSET", 0.0))
                self._tk2_min_hold = int(getattr(
                    config, "PAPER_TK2_MIN_HOLD", 0) or 0)
                # Sabit DOLAR kâr bankası (varsayılan 10$). Arayüzden
                # değiştirilebilir; 0 = kapalı.
                self.tk2_bank_usd = float(getattr(
                    config, "PAPER_TK2_BANK_USD", self.tk2_bank_usd))
        if tk2_bank_usd is not None and float(tk2_bank_usd) >= 0:
            self.tk2_bank_usd = float(tk2_bank_usd)
        if algo_bank_usd is not None and float(algo_bank_usd) >= 0:
            yeni_tutar = float(algo_bank_usd)
            # Tutar GERCEKTEN degistiyse acik pozisyona ANINDA uygula:
            # bank_next_usd sifirlanir, bir sonraki tick'te yeni tutarla
            # yeniden kurulur (0 = banka tamamen kapanir).
            if abs(yeni_tutar - self.algo_bank_usd) > 1e-9:
                self.algo_bank_usd = yeni_tutar
                if self.position is not None:
                    self.position.bank_next_usd = 0.0
        if algo_loss_usd is not None and float(algo_loss_usd) >= 0:
            # Zarar freni tutari ANINDA uygulanir: acik pozisyonun net
            # zarari yeni tutara ulasirsa bir sonraki tick'te kapanir
            # (0 = fren tamamen kapanir).
            self.algo_loss_usd = float(algo_loss_usd)
        if min_hold is not None and 0 <= int(min_hold) <= 500:
            self.min_hold_bars = int(min_hold)
        if risk_pct is not None and 0 < float(risk_pct) <= 0.50:
            # Islem basina sermaye riski (trend + MURO + 1m + PPT modlari).
            # %50 ustu anlamsiz: tek bir stop hesabin yarisini siler.
            self.trend_risk_pct = float(risk_pct)
            self.muro_risk_pct = float(risk_pct)
            self.mode_1m_risk_pct = float(risk_pct)
            self.mode_ppt_risk_pct = float(risk_pct)
        if pull_atr is not None and 0 <= float(pull_atr) <= 5.0:
            # Girişte optimum nokta filtresi (ATR cinsinden).
            self.trend_pull_atr = float(pull_atr)
            self.mode_ppt_pull_atr = float(pull_atr)
        if lock_pct is not None and 0 <= float(lock_pct) <= 0.20:
            # Kâr bankalama eşiği (fiyat %). 0 = kilitleme KAPALI.
            # Kullanıcı kuralı: TÜM MODELLERDE aynı +%X bankalama.
            #   trend -> trend_lock_pct, MURO -> muro_cfg.lock_pct,
            #   1m -> trend_lock_pct, diğerleri -> bank_pct.
            lv = float(lock_pct)
            self.bank_pct = lv
            if self.mode == "muro":
                self.muro_cfg.lock_pct = lv
            elif self.mode in ("trend", "1m", "ppt"):
                self.trend_lock_pct = lv

    def reset(self, symbol: Optional[str] = None) -> None:
        """Simulasyonu sifirlar (coin degisiminde de cagrilir)."""
        with self._lock:
            if symbol:
                self.symbol = symbol
            self.running = False
            self.position = None
            self.last_long_price = None
            self.long_peak = 0.0
            self.trades = []
            self.last_signal = None
            self._bars_held = 0
            self._last_bar_time = 0
            self._tk_kayip_t = 0.0
            self._tk_kayip_yon = 0
            self._tk_kayip_giris = 0.0
            self._tk_kayip_giris_t = 0.0
            self._tk_seri = 0
            self._tk_seri_t = 0.0
            self._algo_stop_kilit = ""
            self._algo_kilit_bar = 0
            self._algo_kilit_giris = 0.0
            self._algo_kilit_kaynak = ""
            self._algo_loss_pause_until = 0.0
            self._short_hull_al_pending = False
            self._long_hull_sat_pending = False
            self._short_hull_al_bar = 0
            self._long_hull_sat_bar = 0
            self.balance = float(config.PAPER_INITIAL_BALANCE)
            self.start_balance = self.balance
            self.backtest_stats = None
            self.gross_pnl = 0.0
            self.commission_paid = 0.0
            self.wins = 0
            self.losses = 0
            self.banked_profit = 0.0

    # ------------------------------------------------------------------
    # Hesaplar
    # ------------------------------------------------------------------
    def unrealized(self, price: float) -> float:
        """
        Acik pozisyonun anlik kar/zarari.

        DIKKAT: acilis komisyonu (fee_open) ACILIS ANINDA bakiyeden
        dusulur. Burada bir daha dusulurse equity ayni komisyonu IKI
        kez sayar (olcum: acik pozisyon varken equity ~%0,1 eksik
        gosteriliyordu ve MURO'da pozisyon boyutu bu yuzden kucuk
        kaliyordu).
        """
        p = self.position
        if p is None:
            return 0.0
        raw = (price - p.entry) * p.qty if p.side == LONG \
            else (p.entry - price) * p.qty
        return raw

    def equity(self, price: float) -> float:
        return self.balance + self.unrealized(price)

    # ------------------------------------------------------------------
    # Bekleme (cooldown) — pozisyon dalgalanmasını engeller
    # ------------------------------------------------------------------
    def _simdi_ms(self, candles: list) -> float:
        """
        Şimdiki zaman (ms).

        Canlıda duvar saati (saniye hassasiyetinde bekleme şart).
        Geriye dönük testte barın PİYASA zamanı — testte saniyeler
        sıkışmaz, bar bar işlem olur.
        """
        if self._backtesting and candles:
            try:
                return float(candles[-1].open_time)
            except (AttributeError, TypeError, ValueError):
                pass
        return time.time() * 1000.0

    def _algo_simdi_ms(self) -> float:
        """ALGO-GRAF zaman referansi (ms).

        Canlida duvar saati; geriye donuk testte son barin piyasa zamani.
        `_algograf` dogrudan cagrildiginda candles olmadigi icin ayri
        tutulur.
        """
        if self._backtesting and self._last_bar_time:
            return float(self._last_bar_time)
        return time.time() * 1000.0

    def _bekleme_kaldi_ms(self, candles: list) -> float:
        """Yeni pozisyon açmak için kalan süre (ms). 0 = bekleme yok."""
        kalan = self._no_entry_until - self._simdi_ms(candles)
        return kalan if kalan > 0 else 0.0

    def _bekleme_baslat(self, ms: float, candles: list) -> None:
        """Yeni pozisyon açılmayacağı süreyi başlat."""
        self._no_entry_until = self._simdi_ms(candles) + max(0.0, ms)

    def _durum_bildir(self, text: str, candles: list) -> None:
        """
        "Sessiz engel" durumlarini KISITLI aralikla olay akisina yazar.

        Kullanici sorunu: simulator pozisyon acmiyor ama NEDEN gosterilmiyordu
        (reclaim sarti kalicilik kilidi, pull filtresinin tepe beklemesi).
        Ayrinti burada raporlanir; ayni engel icin her
        PAPER_STATE_LOG_SEC'de bir kez yazilir (spam olmasin).
        """
        simdi = self._simdi_ms(candles)
        if simdi < self._state_log_until:
            return
        self._state_log_until = simdi + config.PAPER_STATE_LOG_SEC * 1000.0
        self._emit("info", f"Durum: {text}")

    # ------------------------------------------------------------------
    # Kural motoru
    # ------------------------------------------------------------------
    def _window(self, candles: list) -> list:
        return candles[-self.lookback:] if len(candles) > self.lookback \
            else list(candles)

    @staticmethod
    def _position_in_range(w: list, price: float) -> float:
        """
        Fiyatin pencere icindeki YERI: 0 = en taban, 1 = en zirve.

        Neden "fiyat == en dusuk" degil?
        ------------------------------
        Mum kapandiginda kapanis fiyati en dusuk noktadan AYRILMIS olur;
        birebir esitlik kontrolu hicbir zaman dogru degildi. Bunun yerine
        fiyatin pencere araligindaki KONUMU kullanilir:
            pos = (fiyat - enDusuk) / (enYuksek - enDusuk)
        0'a yakinse "grafikteki en taban noktasinda", 1'e yakinse
        "dusus eğilimine girdiği noktada" (zirve) demektir. Bu olcek
        bagimsizdir (dolar/jcoin fark etmez) ve her enstrumanda calisir.
        """
        low = min(c.low for c in w)
        high = max(c.high for c in w)
        # Savunma: bozuk (0/NaN) mum araligi sifirdan cikmasin. Binance
        # yeni acilan barda arada low=0 gonderiyor; onarim core'da yapilir
        # ama burada da tekrar kontrol ediyoruz.
        if not (low > 0) or not (high > 0):
            return 0.5
        if high - low <= 0:
            return 0.5                      # duz bant, anlam yok
        pos = (price - low) / (high - low)
        return max(0.0, min(1.0, pos))

    @staticmethod
    def _fib_state(w: list) -> tuple:
        """
        Pencere icindeki AUTO FIB salinim durumu: (leg, theta).

        leg   : salinim yonu (+1 yukari, -1 asagi, 0 bilinmiyor)
        theta : son kapanisin geri cekilme derinligi (0=uc, 0.618
                altin oran; NaN = aralik yok). Aralik motorunun
                "altin cebe" kurali bunu kullanir.
        """
        if len(w) < 5:
            return 0, float("nan")
        leg, _hi, _lo, th = fib_mod.retrace_series(
            [c.high for c in w], [c.low for c in w],
            [c.close for c in w], len(w))
        return int(leg[-1]), float(th[-1])

    def _long_signal(self, candles: list, price: float) -> Optional[str]:
        """
        LONG: fiyat pencerenin TABAN bolgesinde mi?

        Teyit (confirm) varsayilan KAPALI. Sebebi olcumdir:
            konum kriteri tek basina  bar basina  %9-19  -> 15m'de ~2 saatte bir
            + "yesil mum" teyidi ile   bar basina  %1,5-4,7 -> 4h'de ~70 saatte
        Ikincisi canli izlemesi imkansiz bir simulatordur. Ayrica tabanda
        olan mum DUSUS yonunde kapanmistir (dibi yapan mum odur), yani
        "yesil mum" diye beklemek dogru donus noktasini tamamen gecirir.
        """
        w = self._window(candles)
        if len(w) < 5:
            return None
        pos = self._position_in_range(w, price)
        if pos > config.PAPER_BOTTOM_POS:
            # AUTO FIB (fib_range_on): taban sarti yetmediyse ALTIN
            # CEBE kurali — penceredeki asagi salinim %44-68 geri
            # cekilme yapip donus bekliyorsa LONG acilir.
            if self.fib_range_on:
                leg, th = self._fib_state(w)
                if fib_mod.at_golden_pocket(th):
                    if self.confirm and \
                            not (w[-1].close > w[-1].open):
                        return None           # ayni donus teyidi
                    return ("altın cebe (fib geri çekilme " f"%{th*100:.0f}, konum %{pos*100:.0f})")
            return None                       # henuz tabanda değil
        if self.confirm and not (w[-1].close > w[-1].open):
            return None                       # istege bagli donus teyidi
        return f"pencere tabanında (konum %{pos*100:.0f})"

    def _short_signal(self, candles: list, price: float) -> Optional[str]:
        """
        SHORT: fiyat "dusus egilimine girdigi" noktada mi?

        Iki kural desteklenir (config.PAPER_SHORT_RULE / arayuzden secilir):

        "pullback" (varsayilan)
            Fiyat, son LONG'dan bu yana ulastigi ZIRVEDEN belirgin sekilde
            geri cekilmis olmali ve hala pencerenin ust bolgesinde olmali.
            Yani fiyat zirveyi yapti, sonra geri cekildi -> zirve teyit
            edildi, dusus basladi. Bu gercek bir "lower high" formasyonudur.

        "entry" (ilk formul)
            Fiyat son LONG'un GIRIS fiyatinin altinda olmali. Olcudde bu
            sart 4h'de 197/480 barin tamamini engelliyordu: SHORT hicbir
            zaman acilmadi.
        """
        w = self._window(candles)
        if len(w) < 5:
            return None

        pos = self._position_in_range(w, price)

        if self.short_rule == "entry":
            if self.last_long_price is None:
                return None        # referans yok -> karar vermiyoruz
            if price >= self.last_long_price:
                return None        # long fiyatini gecmis olurdu
            if pos < config.PAPER_TOP_POS:
                return None
            return (f"düşüş eğilimi başladı (pencere zirvesi, konum "
                    f"%{pos*100:.0f}), son LONG fiyatının altında")

        if pos < config.PAPER_TOP_POS and self.fib_range_on:
            # AUTO FIB: zirve bolgesi sarti yetmediyse ALTIN CEBE —
            # yukari salinim (tepe pencerede) %44-68 geri cekilme
            # yapiyor: donus bekleniyor, zirveden once satilir.
            leg, th = self._fib_state(w)
            if leg > 0 and fib_mod.at_golden_pocket(th):
                cek2 = (1.0 - float(th)) * 100.0
                return (f"altin cebe short (fib tepe geri çekilme "
                        f"%{cek2:.0f}, konum %{pos*100:.0f})")
        # --- pullback ---
        if self.long_peak <= 0:
            return None            # henuz LONG yok, zirve referansı yok
        if pos < config.PAPER_TOP_POS:
            return None            # zirve bölgesinde değil
        zirve = self.long_peak
        if price >= zirve * (1.0 - config.PAPER_PULLBACK):
            return None            # zirveden henuz geri çekilmedi
        cekilme = (zirve - price) / zirve * 100.0
        if self.confirm and not (w[-1].close < w[-1].open):
            return None            # istege bagli teyit
        return (f"zirve {zirve:,.4f}'den %{cekilme:.2f} geri çekildi "
                f"(pencere zirvesi, konum %{pos*100:.0f})")

    def _exit_for_long(self, candles: list, price: float) -> Optional[str]:
        """LONG kapisi: girişte dondurulan zirve seviyesine ulasildi mi?"""
        return None      # artik pozisyonun sabit hedefi kullanilir

    def _exit_for_short(self, candles: list, price: float) -> Optional[str]:
        return None

    # ------------------------------------------------------------------
    # Ana giris noktasi: her mum guncellemesinde cagrilir
    # ------------------------------------------------------------------
    def on_price(self, price: float, candles: list, timeframe: str,
                   signal: Optional[str] = None,
                   bar_low: Optional[float] = None,
                   bar_high: Optional[float] = None,
                   hull_ma: Optional[float] = None) -> Optional[str]:
        """
        Fiyat geldi. Acik pozisyon varsa kapatmayi dener, yoksa yeni
        pozisyon acmayi dener. Geri donus: olusan olayin aciklamasi
        (yoksa None).

        signal: gorege analizinin anlik karari ("AL", "SAT", "NÖTR", ...).
        Yalnizca mode == "signal" iken kullanilir.

        hull_ma: son KAPANMIS barin HULL9 degeri. `algograf_short` icin
        bar kapanisini beklemeden HULL "AL" (canli fiyat > HULL9 + ölü
        bant) tespitinde acik SHORT'u aninda kapatir. Verilmezse yalnizca
        bar kapanisi etiketi gecerlidir.

        KILIT NOTU: analiz dongusu (servis thread'i) ve backtest (web
        thread'i) ayni anda burayi cagirabilir; kilit olmadan hesap
        bozulur.
        """
        with self._lock:
            return self._on_price(price, candles, timeframe, signal,
                                  bar_low, bar_high, hull_ma)

    def _on_price(self, price: float, candles: list,
                  timeframe: str,
                  signal: Optional[str] = None,
                  bar_low: Optional[float] = None,
                  bar_high: Optional[float] = None,
                  hull_ma: Optional[float] = None) -> Optional[str]:
        if not self.running or price <= 0 or len(candles) < 10:
            return None

        # Zirve takibi: gorulen en yuksek fiyat. SHORT karari "fiyat bu
        # zirveden geri cekildi mi" sorusuna dayandigi icin her fiyatta
        # guncellenir.
        if price > self.long_peak:
            self.long_peak = price

        # Yeni bar mi? (bar sayaci yalnizca yeni mumda artar; canli akista
        # saniyede onlarca kez on_price cagrilir, sayac olmasaydi
        # "kac bar tutuldu" sayimi anlamli olmazdi.)
        yeni_bar = False
        if candles:
            t_bar = candles[-1].open_time
            if t_bar != self._last_bar_time:
                self._last_bar_time = t_bar
                self._bars_held += 1
                yeni_bar = True

        # DUZELTICI (seri kilidi): zarar sonrasi K barda YENI GIRIS yok.
        # Pozisyon VARSA gate devreye girmez — cikis/stop/banka her zaman
        # calisir; bu koruma yalnizca yeni GIRISSI durdurur.
        # DÜZELTİCİ (seri kilidi + arm): zarar sonrasi K barda YENI GIRIS
        # yok; K dolunca ARM aktifse zarar yonune TERS sinyal gelmeden
        # girilmez (azap-degirmeni engeli: ayni sinyal stoplari yeniden
        # ucret prompt eder). Pozisyon VARSA gate devreye girmez -
        # cikis/stop/banka her zaman calisir; yalnizca YENI GIRISI durdurur.
        if self.corr_on and self.corr_strong_first and \
                self.corr_strong_only and self._guc_scope() and \
                signal in ("AL", "SAT"):
            signal = "NÖTR"

        if self.corr_on and self.mode != "tk" and \
                not tk2_rules.is_tk2_mode(self.mode) and \
                not algograf.is_algograf_mode(self.mode) and \
                not takipci.is_takipci_mode(self.mode) and \
                not hareketli_yeni.is_mode(self.mode) and \
                self.position is None:
            if self._bars_held < self._corr_until:
                return None
            if self._corr_arm:
                yon = ("LONG" if signal in ("AL", "GÜÇLÜ AL")
                       else "SHORT" if signal in ("SAT", "GÜÇLÜ SAT")
                       else "")
                if yon == self._corr_arm:
                    # Zarar yonune yeniden girme yok: ters sinyal beklenir.
                    return None
                if yon and yon != self._corr_arm:
                    self._corr_arm = ""     # ters sinyal geldi: arm dustu

        # GÜÇÜ FIRTINA yen yazimi (PAPER_CORR_STRONG_ONLY): zayif AL/SAT
        # -> NÖTR. Pozisyon varsa NÖTR kurali kapanir ve bekler; yeni
        # giris acilmaz. Koken: zayif sinyaller giriş kalitesini
        # tasimiyor; olcum tools/research_karar.py GUC kolonlari.
        if self.corr_on and self.corr_strong_only and \
                self._guc_scope() and signal in ("AL", "SAT"):
            signal = "NÖTR"

        if self.mode == "tk" or tk2_rules.is_tk2_mode(self.mode):
            return self._tk(price, candles, timeframe,
                            bar_low, bar_high, signal)

        # ALGO-GRAF (2026-11-13): yalnızca grafik çizgi sıralaması kuralı.
        # TP/banka/ribbon yok; kural çıkışına kadar tutulur. Tek ek:
        # `PAPER_ALGOGRAF_SL` kadar koruyucu stop (acil çıkış).
        # HULL ters durum kapanisi `_algograf` icinde, bir SONRAKI mumun
        # onayiyla yapilir (bekleyen bayraklar orada yonetilir).
        if algograf.is_algograf_mode(self.mode) \
                or takipci.is_takipci_mode(self.mode) \
                or hareketli_yeni.is_mode(self.mode):
            return self._algograf(price, timeframe, signal,
                                  bar_low, bar_high, hull_ma, candles)

        # 1) likidasyon kontrolu
        p = self.position
        if p is not None:
            # 1c) takip eden stop — yalnizca YENI BARDA guncellenir.
            # Her tick'te guncellemek stopu fiyata yapistirip pozisyonu
            # gereksiz kapatirdi.
            #
            # ONEMLI: bir onceki barin KAPANISI kullanilir, mevcut
            # fiyat degil. Boylece stop, bir sonraki bar icin onceki
            # barin kapanisina gore hesaplanir (stop kontrolunden SONRA
            # uygulanmis olur). Aksi halde stop, icinde bulunulan barin
            # dip/zirvesi tarafindan ayni barda tetiklenirdi.
            if self.mode in ("trend", "1m", "ppt") and p.trail_mult > 0 and yeni_bar:
                a = trend_mod.atr_value([c.high for c in candles],
                                        [c.low for c in candles],
                                        [c.close for c in candles])
                if a > 0:
                    mesafe = p.trail_mult * a
                    ref = _onceki_kapanis(candles, price)
                    if p.side == LONG:
                        p.stop_price = max(p.stop_price, ref - mesafe)
                    else:
                        p.stop_price = min(p.stop_price, ref + mesafe)

            # 1c-2) MURO: trailing stop. Kâr kilitlemeden sonraki
            # "bedava" bacakta devreye girer (fiyat yüzdesi).
            # trail_always = True ise kilitten ÖNCE de devrede.
            if self.mode == "muro" and p is not None and \
                    (p.locked or self.muro_cfg.trail_always) and \
                    p.trail_frac > 0 and yeni_bar:
                ref = _onceki_kapanis(candles, price)
                if p.side == LONG:
                    p.stop_price = max(p.stop_price,
                                       ref * (1.0 - p.trail_frac))
                else:
                    p.stop_price = min(p.stop_price,
                                       ref * (1.0 + p.trail_frac))

            # 1a) STOP (trend + MURO) — LİKİDASYONDAN ÖNCE kontrol edilir.
            #
            # NEDEN SIRA ÖNEMLİ: Fiyat stop'a doğru yolunda likidasyon
            # fiyatından ÖNCE gelir. Önce likidasyon kontrol edilirse,
            # stop'a yetişemeden pozisyon sıfırlanır (ölçümde: aynı veri
            # üzerinde iki motor 3 kat farklı işlem sayısı çıkardı).
            #
            # Bar ici dusuk/yuksek GERIYE DONUK TESTTE verilir, canlida
            # verilmez: canlida pozisyon barin ortasinda acilmis olabilir;
            # o barin low/high'i giristen ONCE olusmus olabilir ve stop
            # yanlislikla tetiklenirdi. Canlida yalnizca anlik fiyat.
            if self.mode in ("trend", "muro", "1m", "ppt") and p.stop_price > 0:
                if p.side == LONG:
                    vurdu = price <= p.stop_price or \
                        (bar_low is not None and bar_low <= p.stop_price)
                else:
                    vurdu = price >= p.stop_price or \
                        (bar_high is not None and bar_high >= p.stop_price)
                if vurdu:
                    # GAP durumu: bar, stop'un OTUNDE acildiysa cikis
                    # fiyati barin ACILIS fiyatidir (daha kotu). Diger
                    # durumda stop fiyatinda cikilir.
                    acilis = _bar_acilisi(candles, price)
                    cikis = (min(p.stop_price, acilis) if p.side == LONG
                             else max(p.stop_price, acilis))
                    # GAP likidasyonu: bar, stop'un OTUNDE acildiysa ve
                    # likidasyon seviyesinin ALTINDA acildiysa pozisyon
                    # likidasyonda kapanir (borsa likidasyon fiyatinda
                    # kapatir, acilista degil).
                    if (p.side == LONG and cikis <= p.liq_price) or \
                            (p.side == SHORT and cikis >= p.liq_price):
                        self._close(p.liq_price, "LİKİDASYON (kaldıraç "
                                    "kaybı)", timeframe,
                                    )
                        if self.mode in ("trend", "1m", "ppt"):
                            self._bekleme_baslat(self.flip_cooldown_ms,
                                                 candles)
                        return "Likidasyon"
                    self._close(cikis, f"stop ({_px(p.stop_price)})",
                                timeframe,
                                )
                    if self.mode in ("trend", "1m", "ppt"):
                        # Ayni yone girilmeden once fiyat stop seviyesini
                        # geri almali (reclaim). Sart tarifli: TTL sonra
                        # dusur (kalici kilit olmasin).
                        self._reclaim_side = p.side
                        self._reclaim_level = p.stop_price
                        self._reclaim_out_bars = self._bars_held + \
                            config.PAPER_RECLAIM_TTL_BARS
                        # STOP SONRASI BEKLEME.
                        #
                        # KÖK NEDEN (ölçüm): stop'a yakılan pozisyon
                        # hemen aynı sinyal ile yeniden açılıyor ve aynı
                        # fiyattan tekrar stop oluyordu (BTC 1g'de 33 yerine
                        # 171 işlem!). Bu döngü komisyonu yiyordu.
                        # Şimdi stop sonrası 5 dk beklenir: fiyat yerleşir,
                        # sonra yeni bir stop ile yeniden girilir.
                        self._bekleme_baslat(self.flip_cooldown_ms, candles)
                    return "Stop"

            # 1b) LİKİDASYON
            if (p.side == LONG and price <= p.liq_price) or \
               (p.side == SHORT and price >= p.liq_price):
                self._close(price, "LİKİDASYON (kaldıraç kaybı)", timeframe,
                            )
                if self.mode in ("trend", "1m", "ppt"):
                    self._reclaim_side = p.side
                    self._reclaim_level = p.liq_price
                    self._reclaim_out_bars = self._bars_held + \
                        config.PAPER_RECLAIM_TTL_BARS
                    # Likidasyondan sonra da bekleme: ayni fiyattan
                    # tekrar likidasyon dongusu kurulmasin.
                    self._bekleme_baslat(self.flip_cooldown_ms, candles)
                return "Likidasyon"

            # 1b-2) MURO: KÂR KİLİDİ — fiyat %X ilerlediyse pozisyon
            # kapanır, kâr CÜZDANA yazılır ve AYNI YÖNDE yeniden pozisyon
            # açılır (stop = kilitlenen kâr seviyesinin altında).
            # Böylece trend devam etse bile kâr birikir, trend dönse bile
            # kâr cüzdanda kalır.
            if self.mode == "muro" and p is not None:
                lock = self.muro_cfg.lock_pct
                # KİLİT FİYATI = limit emir: fiyat o seviyeye DOKUNMALI.
                # Geriye donuk testte bar ici en yuksek/dusuk kullanilir
                # (dokunma = emir doldu). Canlida anlik fiyat kullanilir
                # (tick seviyeyi gectiyse emir dolmustur).
                # DIKKAT: kapanis fiyati seviyenin USTUNDE olmak dokunma
                # demek DEGILDIR; o durumda limit emir dolmamis olabilir.
                if p.side == LONG:
                    lock_px = p.entry * (1.0 + lock)
                    vurdu = (bar_high >= lock_px) if bar_high is not None \
                        else (price >= lock_px)
                else:
                    lock_px = p.entry * (1.0 - lock)
                    vurdu = (bar_low <= lock_px) if bar_low is not None \
                        else (price <= lock_px)
                if vurdu:
                    # Yeni stop ayni risk mesafesinde (basi bas seviyesi
                    # stop OLMAZ: mesafe ~0 olursa gurultude kapanir).
                    dist = (abs(p.entry - p.stop_price) / p.entry
                            if p.entry > 0 and p.stop_price > 0
                            else self.muro_cfg.min_stop_pct)
                    new_dist = min(dist, lock)
                    side = p.side
                    self._close(lock_px, "kâr kilidi", timeframe,
                                maker=True)
                    self._open(side, lock_px, "kâr kilidi sonrası", timeframe,
                               candles, stop_dist=new_dist, locked=True)
                    return (f"Kâr kilidi — {side} {lock*100:.1f}% kâr "
                            f"cüzdana yazıldı, aynı yönde yeniden açıldı")

            # 1b-3) TREND: KÂR KİLİDİ — fiyat %3 ilerlediyse pozisyon
            # kapanır, kâr CÜZDANA yazılır, kısa bir bekleme sonrası
            # pozisyon TEKRAR DEĞERLENDİRİLİR (kullanıcı isteği:
            # "hangi pozisyonda olurda olsun %3 kazanç sağladığında
            #  pozisyonu durdur, kazancı cüzdana aktar").
            #
            # KİLİT FİYATI limit emir gibidir: fiyat o seviyeye
            # dokunmalıdır. Canlida anlık fiyat, geriye dönük testte
            # bar içi en yüksek/düşük.
            if self.mode in ("trend", "ppt") and p is not None and \
                    self.trend_lock_pct > 0:
                lock = self.trend_lock_pct
                if p.side == LONG:
                    lock_px = p.entry * (1.0 + lock)
                    vurdu = (bar_high >= lock_px) if bar_high is not None \
                        else (price >= lock_px)
                else:
                    lock_px = p.entry * (1.0 - lock)
                    vurdu = (bar_low <= lock_px) if bar_low is not None \
                        else (price <= lock_px)
                if vurdu:
                    yon = p.side
                    self._close(lock_px, "kâr kilidi", timeframe,
                                maker=True)
                    if self.trend_lock_reentry == "protected":
                        # KORUMALI YENİ GİRİŞ (MURO mantığı): kâr
                        # cüzdana yazıldıktan SONRA aynı yönde yeni
                        # pozisyon açılır, ama stop KİLİT SEVİYESİNDE
                        # olur — yani bankalanan kâr geri verilemez.
                        # (Limit emir mantığı: fiyat o seviyeye dokundu,
                        #  orada dolduk.)
                        # Yeni stop: kilit seviyesinin ALTINDA, ayni risk
                        # mesafesi kadar (MURO mantigi). Boylece bankalanan
                        # kâr geri verilemez; yeni bacak en kotu durumda
                        # başa baş kapanir.
                        dist = (abs(p.entry - p.stop_price) / p.entry
                                if p.entry > 0 and p.stop_price > 0
                                else lock)
                        new_dist = min(dist, lock)
                        self._open(yon, lock_px, "kâr kilidi sonrası",
                                   timeframe, candles, stop_dist=new_dist,
                                   locked=True)
                        return (f"Kâr kilidi — {yon} %{lock*100:.1f} kâr "
                                f"cüzdana yazıldı, aynı yönde yeniden açıldı "
                                f"(stop kilit seviyesinde)")
                    # "wait & re-evaluate": kısa bekleme, sonra pozisyon
                    # yeniden değerlendirilir.
                    self._bekleme_baslat(self.lock_cooldown_ms, candles)
                    return (f"Kâr kilidi — {yon} %{lock*100:.1f} kâr cüzdana "
                            f"yazıldı, {self.lock_cooldown_ms/60000:.1f} dk "
                            f"bekleniyor (pozisyon yeniden değerlendirilecek)")

            # 1b-4) EVRENSEL KÂR BANKASI (tüm modlar) — kullanıcı kuralı:
            # "açılan pozisyonun KENDİ kazancı +%X olunca nakde çevir;
            #  kâr cüzdanda kalsın, sonra en uygun girişte devam et".
            # trend/muro kendi kilid bloklarını kullandığı için buraya
            # gelmez (varsayılanları da %2'ye eşitlendi). Diğer modların
            # (ma_only/osc_only/sinyal/1m/aralık) tek kâr çıkışı budur.
            #
            # KİLİT FİYATI limit emir gibidir: fiyat seviyeye
            # dokunmalıdır (bar içi ekstrem / anlık fiyat).
            #
            # SINYAL TEMİZLEME (reset_signal varsayılan = True): kâr
            # bankalandıktan sonra aynı sinyal TEKRAR geçerli sayılır —
            # kısa bekleme (lock_cooldown) sonrası sistem sinyali yeniden
            # değerlendirir ve EN UYGUN yone (AL -> LONG, SAT -> SHORT)
            # yeniden girer. Böylece "banka + devam" şeklinde işler.
            p2 = self.position
            if p2 is not None and \
                    self.mode not in ("trend", "muro", "ppt") and \
                    self.bank_pct > 0:
                lock = self.bank_pct
                if p2.side == LONG:
                    lock_px = p2.entry * (1.0 + lock)
                    vurdu = (bar_high is not None and bar_high >= lock_px) \
                        or (price >= lock_px)
                else:
                    lock_px = p2.entry * (1.0 - lock)
                    vurdu = (bar_low is not None and bar_low <= lock_px) \
                        or (price <= lock_px)
                if vurdu:
                    self._close(lock_px,
                                f"kâr bankası +%{lock*100:.0f}", timeframe,
                            maker=True)
                    self._bekleme_baslat(self.lock_cooldown_ms, candles)
                    return (f"Kâr bankası — {p2.side} %{lock*100:.0f} kâr "
                            f"cüzdana yazıldı; "
                            f"{self.lock_cooldown_ms/60000:.1f} dk sonra "
                            f"sinyal yeniden değerlendirilir")

            # 1b-5) BAŞABAŞ KORUMASI (TÜM MODLAR) — kullanıcı kuralı:
            # "pozisyon zarara geçmeden kapat": fiyat giriş fiyatına
            # GERİ DÖNMEYE başladıysa (giriş + komisyon payı seviyesine
            # dokunursa) pozisyon kapatılır; net zarar ~0 civarı kalır.
            #
            #   LONG  : çıkış eşiği = entry * (1 + komisyon payı)
            #   SHORT : çıkış eşiği = entry * (1 - komisyon payı)
            #
            # GİRİŞ BARINDA devreye girmez (giriş salınımı trips); sonraki
            # bardan itibaren aktiftir. Durak/likidasyondan SONRA
            # kontrol edilir; kâr bankaları önce gelir (favori taraf).
            # 1b-5b) DUZELTICI CEKIRDEK (skor modlari): genis tolerans
            # stop. Eski mikro-klip yerine:
            #   * GIRIS x (1 - corr_stop_down) altini kapanis veya bar
            #     acilisi gorurse MARKET cikis (adil: fiyat=veri).
            #   * Mikro-klip YOK: pozisyon +2% bankaya kadar yasayabilir
            #     (kullanici kurali: evrensel +%2 kâr bankasi).
            #   * Zarar sourasi: satlar stop_out = -(stop_down) x
            #     kaldirac x kese... lose sorunu olcume bagli.
            p3 = self.position
            if p3 is not None and p3.entry_bar and self._corr_active() and \
                    int(candles[-1].open_time) != int(p3.entry_bar):
                stop_frac = self.corr_stop_down
                tetik = False
                if p3.side == LONG:
                    stop_px = p3.entry * (1.0 - stop_frac)
                    acilis = float(candles[-1].open) if candles else price
                    if acilis < stop_px:
                        # Bar stopun ALTINDA acildi: market acilisi.
                        tetik, cikis = True, acilis
                    elif candles[-1].close < stop_px:
                        # Kapanis stopun altinda: bar kapanisinda market.
                        tetik, cikis = True, candles[-1].close
                    else:
                        tetik = False
                else:
                    stop_px = p3.entry * (1.0 + stop_frac)
                    acilis = float(candles[-1].open) if candles else price
                    if acilis > stop_px:
                        tetik, cikis = True, acilis
                    elif candles[-1].close > stop_px:
                        tetik, cikis = True, candles[-1].close
                    else:
                        tetik = False
                if tetik:
                    self._close(cikis, "duzeltici stop", timeframe)
                    self._bekleme_baslat(self.lock_cooldown_ms, candles)
                    return f"Duzeltici stop - {p3.side} parf. %{stop_frac*100:.1f} asti ({_px(cikis)})"
            p3 = self.position
            be_buf = self._be_buf(
                p3.timeframe if p3 is not None else None)
            if p3 is not None and p3.entry_bar and \
                    int(candles[-1].open_time) != int(p3.entry_bar) and \
                    be_buf > 0:
                acilis = float(candles[-1].open) if candles else price
                tetik = False
                maker_dolum = False
                if p3.side == LONG:
                    be_px = p3.entry * (1.0 + be_buf)
                    if acilis < p3.entry:
                        # Bar girisin ALTINDA acildi: esikteki limit
                        # DOLMAZ, pozisyon zaten tersine dondu — "koruma"
                        # anlamini kaybetmesin: ACILIS fiyatindan (market)
                        # cikilir.
                        tetik, cikis, maker_dolum = True, acilis, False
                    elif bar_high is not None and bar_low is not None and \
                            bar_low <= be_px <= bar_high:
                        # ESIK BAR ARALIGININ ICINDE: fiyatin o barda
                        # seviyeye dokundugu belli -> sell-limit dolu
                        # sayilir. Bar esige hic gitmisse (high < esik)
                        # dolmez, pozisyon yasar (adil dolum kurali).
                        tetik, cikis, maker_dolum = True, be_px, True
                    elif bar_high is None and price <= be_px:
                        # Canli (bar araligi yok): tick esigi asti (market).
                        tetik, cikis, maker_dolum = True, price, False
                else:
                    be_px = p3.entry * (1.0 - be_buf)
                    if acilis > p3.entry:
                        # Bar girisin USTUNDE acildi: buy-limit dolmaz,
                        # pozisyon tersine dondu — acilis fiyatindan
                        # (market) cikilir.
                        tetik, cikis, maker_dolum = True, acilis, False
                    elif bar_high is not None and bar_low is not None and \
                            bar_low <= be_px <= bar_high:
                        # ESIK BAR ARALIGININ ICINDE -> buy-limit dolu.
                        tetik, cikis, maker_dolum = True, be_px, True
                    elif bar_low is None and price >= be_px:
                        # Canli (bar araligi yok): tick esigi asti (market).
                        tetik, cikis, maker_dolum = True, price, False

                if tetik:
                    # Kapanışta sinyal TEMİZLENİR + kısa bekleme: aksi
                    # halde eşik çevresinde aç-kapa döngüsü (komisyon
                    # yeme) kurulur. Bekleme bitince sinyal YENİDEN
                    # değerlendirilir ve en uygun yone girilir.
                    self._close(cikis, "başabaş koruması", timeframe,
                                maker=maker_dolum)
                    if self.mode in ("trend", "1m", "ppt"):
                        # Aynı yone girmeden önce eşik geri alınmalı
                        # (stop-after-reclaim kuralıyla aynı mantık).
                        self._reclaim_side = p3.side
                        self._reclaim_level = be_px
                        self._reclaim_out_bars = self._bars_held + \
                            config.PAPER_RECLAIM_TTL_BARS
                        self._bekleme_baslat(self.flip_cooldown_ms, candles)
                    elif self.mode == "muro":
                        self._bekleme_baslat(self.flip_cooldown_ms, candles)
                    else:
                        self._bekleme_baslat(self.lock_cooldown_ms, candles)
                    return (f"Başabaş koruması — {p3.side} zarara geçmeden "
                            f"kapatıldı ({_px(cikis)})")

            # 2) GIRISTE DONDURULAN hedefe ulasildi mi?
            #    (Yuvarlanan pencere kullanılmıyor: pencere bir bar kayınca
            #     "dibden zirveye" zıplayıp her pozisyonu tek barda
            #     kapatıyordu.)
            if p.target > 0:
                if (p.side == LONG and price >= p.target) or \
                   (p.side == SHORT and price <= p.target):
                    self._close(price,
                                f"hedefe ulaşıldı ({p.target:,.4f})",
                                timeframe)
                    return "Hedefe ulaşıldı"

            # 2b) YALNIZCA MA / YALNIZCA OSILATÖR modlari.
            #
            # KULLANICI KURALI (guncel):
            #   "Sadece hareketli ortalamalara göre SHORT LONG yap."
            #   "Sadece osilatörlere göre SHORT LONG yap."
            #   "LONG'dan NÖTR geçtiğinde veya SHORT'tan NÖTR geldiğinde
            #    karşı pozisyona GECMESIN, pozisyonu kapatsın. Beklesin.
            #    NÖTR'de ne SHORT ne de LONG yapsın."
            #
            # DÖNGÜ:
            #   * Art arda LONG  → LONG zaten açık, İŞLEM YAPILMAZ
            #   * SAT geldi      → LONG kapanır, SHORT açılır
            #   * NÖTR geldi     → pozisyon KAPANIR, ters yön AÇILMAZ
            #                      (nakitte bekleme)
            #   * Art arda SHORT → SHORT zaten açık, İŞLEM YAPILMAZ
            #   * AL geldi       → SHORT kapanır, LONG açılır
            #   * NÖTR geldi     → pozisyon KAPANIR, ters yön AÇILMAZ
            #
            # NÖTR SONRASI: yeni sinyal gelene kadar beklenir. AL gelirse
            # LONG, SAT gelirse SHORT acilir (pozisyon yoksa giris blogu).
            #
            # Bu blok POZISYON ACIKKEN calisir — aksi halde asagidaki
            # sinyal bloguna hic ulasilamaz (proje tarihinde yasanmis hata).
            if self.mode in ("ma_only", "osc_only", "trend", "1m", "ppt") and signal:
                if signal == self.last_signal:
                    return None                 # ayni yon: dokunma
                if self._bars_held < self.min_hold_bars:
                    # Bekleme suresi dolmadi. SIKICI: last_signal BURADA
                    # guncellenmez; yoksa ayni sinyal gelmeye devam ettigi
                    # icin "sinyal degisti" kontrolu bir sonraki tick'te
                    # True olur ve pozisyon SONSUZA kadar bekler.
                    # (Testte yakalandi: min_hold=5 iken kapanma hic olmadi.)
                    return None
                self.last_signal = signal       # bekleme gecti, simdi kaydet

                dusus = signal in ("SAT", "GÜÇLÜ SAT")
                yukselis = signal in ("AL", "GÜÇLÜ AL")
                nötr = signal == "NÖTR"
                kaynak = ("hareketli ortalamalar" if self.mode == "ma_only"
                          else "osilatörler" if self.mode == "osc_only"
                          else "Supertrend" if self.mode == "trend"
                          else "PP-Supertrend" if self.mode == "ppt"
                          else "MTF (1m)")

                # ---- NÖTR: KAPAT VE BEKLE, TERS YÖN ACMA ----
                if nötr:
                    # NÖTR-HOLD (ölçüm varyantı, ntr_hold=True): NÖTR
                    # hemen market kapatmak yerine pozisyonu BE klip
                    # (kâra dönünce maker çıkış) ve düzeltici stopuna
                    # korumasına bırakır. Üretim default'u KAPALI.
                    if getattr(self, "ntr_hold", False):
                        return (f"{p.side} tutuldu — NÖTR "
                                f"(klip/stop koruması devrede)")
                    # Kullanici kurali: ne LONG ne SHORT acilir.
                    self._close(price, f"{signal} ({kaynak})", timeframe)
                    return (f"{p.side} kapandı — {signal} · {kaynak} "
                            f"(nakitte bekleniyor)")

                if p.side == LONG and not yukselis:
                    # SAT: LONG kapanır.
                    #
                    # TREND MODUNDA karşı yön HEMEN AÇILMAZ: önce piyasa
                    # biraz durulur (5 dk), sonra sinyal yeniden
                    # değerlendirilir. Aksi halde yön her tikte değişir ve
                    # komisyon kazancı yer (HYPE logu).
                    #
                    # ma_only/osc_only modlarında eski davranış korunur
                    # (anında ters yön) — o modların kendi kuralları ve
                    # testleri var.
                    yon = p.side
                    self._close(price, f"{signal} ({kaynak})", timeframe)
                    if self.mode in ("trend", "ppt"):
                        # Yon degisti: reclaim blogu gecersiz.
                        self._reclaim_side = ""
                        self._reclaim_level = 0.0
                        self._reclaim_out_bars = 0
                        self._bekleme_baslat(self.flip_cooldown_ms, candles)
                        return (f"{yon} kapandı — {signal} · {kaynak} "
                                f"({self.flip_cooldown_ms/60000:.0f} dk "
                                f"bekleme, sonra yön yeniden "
                                f"değerlendirilecek)")
                    self._open(SHORT, price, f"{signal} ({kaynak})",
                               timeframe, candles)
                    return (f"SHORT açıldı — {signal} · {kaynak} "
                            f"({yon} kapandı)")

                if p.side == SHORT and not dusus:
                    yon = p.side
                    self._close(price, f"{signal} ({kaynak})", timeframe)
                    if self.mode in ("trend", "ppt"):
                        # Yon degisti: reclaim blogu gecersiz.
                        self._reclaim_side = ""
                        self._reclaim_level = 0.0
                        self._reclaim_out_bars = 0
                        self._bekleme_baslat(self.flip_cooldown_ms, candles)
                        return (f"{yon} kapandı — {signal} · {kaynak} "
                                f"({self.flip_cooldown_ms/60000:.0f} dk "
                                f"bekleme, sonra yön yeniden "
                                f"değerlendirilecek)")
                    self._open(LONG, price, f"{signal} ({kaynak})",
                               timeframe, candles)
                    return (f"LONG açıldı — {signal} · {kaynak} "
                            f"({yon} kapandı)")
                return None

            # 3) SİNYAL TERS YÖN: pozisyon kapatılır ve tersi açılır.
            #    SAT geldiyse LONG kapanır + SHORT açılır.
            #    (Bu kontrol POZISYON ACIKKEN yapilir; aksi halde sinyal
            #     bloguna hic ulasilamaz ve hicbir sinyal islenmez.)
            #
            # NOTR KURALI (kullanıcı, tüm sinyal modlarına):
            #   "LONG'dan NÖTR geçtiğinde veya SHORT'tan NÖTR geldiğinde
            #    karşı pozisyona GECMESIN, pozisyonu kapatsın. Beklesin."
            #
            #   signal_exit HARIC: girisi araliktan gelir; sadece SAT
            #   sinyali kapatir (asili zararda kalmasin diye).
            if self.mode in ("signal", "signal_long", "signal_exit") and signal:
                # Kâr bankası sonrasi kısa bekleme: bankalanan kâr
                # cüzdanda kalır, pozisyon hemen yeniden açılmaz.
                if self._bekleme_kaldi_ms(candles) > 0:
                    return None
                if signal == self.last_signal:
                    return None
                self.last_signal = signal
                dusus = signal in ("SAT", "GÜÇLÜ SAT")
                yukselis = signal in ("AL", "GÜÇLÜ AL")
                nötr = signal == "NÖTR"

                # GIRIS aralık kuralindan, CIKIS sinyalden:
                # acik LONG, SAT sinyalinde kapanir (asili zararda kalmasin).
                if self.mode == "signal_exit":
                    if p.side == LONG and dusus:
                        self._close(price, f"{signal} sinyali", timeframe)
                        return f"LONG kapandı — {signal} sinyali (nötrde beklendi)"
                    return None

                # ---- NÖTR: KAPAT VE BEKLE, TERS YÖN ACMA ----
                if nötr:
                    self._close(price, f"{signal} sinyali", timeframe)
                    return (f"{p.side} kapandı — {signal} sinyali "
                            f"(nakitte bekleniyor)")

                if p.side == LONG and dusus:
                    # Sinyal_LONG modunda sadece KAPATIR; SHORT acmaz.
                    # signal modunda min. bekleme suresi gecerlidir.
                    if self.mode == "signal" and self._bars_held < self.min_hold_bars:
                        return None        # cok yeni, bekle
                    self._close(price, f"{signal} sinyali", timeframe)
                    if self.mode == "signal":
                        self._open(SHORT, price, f"{signal} sinyali",
                                   timeframe, candles)
                        return (f"SHORT açıldı — {signal} sinyali "
                                f"(LONG kapandı)")
                    return f"LONG kapandı — {signal} sinyali (nötrde beklendi)"

                if p.side == SHORT and yukselis:
                    if self.mode == "signal" and self._bars_held < self.min_hold_bars:
                        return None
                    self._close(price, f"{signal} sinyali", timeframe)
                    if self.mode == "signal":
                        self._open(LONG, price, f"{signal} sinyali",
                                   timeframe, candles)
                        return (f"LONG açıldı — {signal} sinyali "
                                f"(SHORT kapandı)")
                    return f"SHORT kapandı — {signal} sinyali"
            # MURO'da akis DEVAM etmeli: aksiyon (AL/SAT/KAPAT) asagida,
            # pozisyonun disinda islenir. Diger modlarda burada biter.
            if self.mode != "muro":
                return None

        # ------------------------------------------------------------------
        # 2c) MURO — yeni algoritma
        #
        # Aksiyonlar (core.muro):
        #   AL / SAT         : giris (ters yon aciksa once kapatilir)
        #   LONG_KAPAT       : yapı kırıldı -> long kapanır
        #   SHORT_KAPAT      : yapı kırıldı -> short kapanır
        #
        # TERS YÖN KURALI: "short'a zarar ederek girmesin" — ters yön
        # sinyali geldiğinde mevcut pozisyon kapanır ve yeni pozisyon
        # aynı fiyattan açılır; kâr kilidi ile bankalanan kâr cüzdanda
        # kalır (geri verilmez).
        # ------------------------------------------------------------------
        if self.mode == "muro" and signal:
            # BEKLEME: yön değişiminden/kilitten sonra yeni pozisyon
            # açılmaz (pozisyon dalgalanması olmasın).
            if self._bekleme_kaldi_ms(candles) > 0:
                return None
            if signal == self.last_signal:
                return None                 # ayni aksiyon: dokunma
            self.last_signal = signal
            cur = self.position

            if signal == muro_mod.LONG_KAPAT:
                if cur is not None and cur.side == LONG:
                    self._close(price, "yapı kırıldı", timeframe)
                    self._bekleme_baslat(self.flip_cooldown_ms, candles)
                    return ("LONG kapandı — yapı kırıldı (MURO) · "
                            f"{self.flip_cooldown_ms/60000:.0f} dk bekleme")
                return None

            if signal == muro_mod.SHORT_KAPAT:
                if cur is not None and cur.side == SHORT:
                    self._close(price, "yapı kırıldı", timeframe)
                    self._bekleme_baslat(self.flip_cooldown_ms, candles)
                    return ("SHORT kapandı — yapı kırıldı (MURO) · "
                            f"{self.flip_cooldown_ms/60000:.0f} dk bekleme")
                return None

            if signal == muro_mod.AL:
                if cur is not None and cur.side == SHORT:
                    self._close(price, "ters yön", timeframe)
                    # Karşı yön HEMEN açılmaz: önce bekleme (pozisyon
                    # dalgalanması olmasın), sonra yeniden değerlendirilir.
                    self._bekleme_baslat(self.flip_cooldown_ms, candles)
                    return ("SHORT kapandı — ters yön (MURO) · "
                            f"{self.flip_cooldown_ms/60000:.0f} dk bekleme")
                if self.position is None:
                    self._open(LONG, price,
                               "AL (Supertrend + geri çekilme)",
                               timeframe, candles)
                    return "LONG açıldı — MURO AL"
                return None

            if signal == muro_mod.SAT:
                if cur is not None and cur.side == LONG:
                    self._close(price, "ters yön", timeframe)
                    self._bekleme_baslat(self.flip_cooldown_ms, candles)
                    return ("LONG kapandı — ters yön (MURO) · "
                            f"{self.flip_cooldown_ms/60000:.0f} dk bekleme")
                if self.position is None:
                    self._open(SHORT, price,
                               "SAT (Supertrend + geri çekilme)",
                               timeframe, candles)
                    return "SHORT açıldı — MURO SAT"
                return None

        # ------------------------------------------------------------------
        # 2b-A) PPST SESSIZ BEKLEME RAPORU: pozisyon YOK + karar NÖTR/"".
        #
        # pull filtresi optimum nokta beklerken karar "" (bos) gelir:
        # yon +1/-1 olabilir ama girilmez. Kullanici "hic acmiyor"
        # goruyordu; NEDENI burada raporlanir (PAPER_STATE_LOG_SEC'de bir).
        # ------------------------------------------------------------------
        if self.mode == "ppt" and self.position is None and \
                signal in (None, "", "NÖTR") and \
                self._bekleme_kaldi_ms(candles) == 0 and candles:
            try:
                _, dseri = ppst.ppsupertrend(
                    [c.high for c in candles], [c.low for c in candles],
                    [c.close for c in candles],
                    self.mode_ppt_period, self.mode_ppt_mult)
                yon_v = int(dseri[-1]) if dseri.size else 0
            except Exception:      # noqa: BLE001
                yon_v = 0
            if yon_v > 0:
                self._durum_bildir(
                    "PP-Supertrend yönü AL, pozisyon açılmadı — fiyat "
                    "dönen tepeye yakın; optimum nokta filtresi geri "
                    "çekilmeyi bekliyor", candles)
            elif yon_v < 0:
                self._durum_bildir(
                    "PP-Supertrend yönü SAT, pozisyon açılmadı — fiyat "
                    "dönen dibe yakın; optimum nokta filtresi tepenin "
                    "dönüşünü bekliyor", candles)

        # ------------------------------------------------------------------
        # 2b) YALNIZCA MA / OSILATÖR — pozisyon YOKKEN giris
        #
        # NÖTR geldiğinde pozisyon açılmaz (bekle). Sıralı sinyal
        # (LONG → SAT → LONG) ilk pozisyonu zaten yukarıdaki açık
        # pozisyon bloğu açıyor.
        # ------------------------------------------------------------------
        if self.mode in ("ma_only", "osc_only", "trend", "1m", "ppt") and signal:
            # BEKLEME (cooldown): pozisyon kapandıktan sonra yeni
            # pozisyon açılmaz. Kullanıcı isteği: "pozisyon
            # değişmlerinde mevcut pozisyonu kapattıktan sonra 5 dk
            # bekle ki stabilite sağlansın".
            #
            # last_signal BURADA guncellenmez; aksi halde ayni sinyal
            # geldigi icin bekleme bitince de pozisyon acilamazdi.
            if self._bekleme_kaldi_ms(candles) > 0:
                return None
            if signal == self.last_signal:
                return None
            # STOP SONRASI RECLAIM: ayni yone, fiyat stop seviyesini geri
            # almadan girilmez. Boylece (a) stop dongusu kurulmaz,
            # (b) kaybeden pozisyon hemen yenisiyle degistirilmez.
            # SART TARIFLIDIR: 12 bar sonra (PAPER_RECLAIM_TTL_BARS) blok
            # duser — yoksa kalici "hic acmiyor" kilidi kuruluyordu.
            if self.mode in ("trend", "1m", "ppt") and self._reclaim_side:
                if self._bars_held >= self._reclaim_out_bars:
                    # 12 bar doldu: sart dustu — blok temizlenir.
                    self._reclaim_side = ""
                    self._reclaim_level = 0.0
                    self._reclaim_out_bars = 0
                else:
                    long_mu = signal in ("AL", "GÜÇLÜ AL")
                    short_mu = signal in ("SAT", "GÜÇLÜ SAT")
                    if self._reclaim_side == LONG and long_mu and \
                            price < self._reclaim_level:
                        self._durum_bildir(
                            f"{signal} bekliyor — stop seviyesi "
                            f"({_px(self._reclaim_level)}) geri alınmadan "
                            "aynı yone girilmez (reclaim şartı)", candles)
                        return None
                    if self._reclaim_side == SHORT and short_mu and \
                            price > self._reclaim_level:
                        self._durum_bildir(
                            f"{signal} bekliyor — stop seviyesi "
                            f"({_px(self._reclaim_level)}) geri alınmadan "
                            "aynı yone girilmez (reclaim şartı)", candles)
                        return None
                    # Reclaim oldu ya da yon degisti -> blok temizlenir.
                    self._reclaim_side = ""
                    self._reclaim_level = 0.0
                    self._reclaim_out_bars = 0
            self.last_signal = signal
            kaynak = ("hareketli ortalamalar" if self.mode == "ma_only"
                      else "osilatörler" if self.mode == "osc_only"
                      else "Supertrend" if self.mode == "trend"
                      else "PP-Supertrend" if self.mode == "ppt"
                      else "MTF (1m)")

            if signal in ("SAT", "GÜÇLÜ SAT"):
                self._open(SHORT, price, f"{signal} ({kaynak})", timeframe,
                           candles)
                return f"SHORT açıldı — {signal} · {kaynak}"
            if signal in ("AL", "GÜÇLÜ AL"):
                self._open(LONG, price, f"{signal} ({kaynak})", timeframe,
                           candles)
                return f"LONG açıldı — {signal} · {kaynak}"
            return None                      # NÖTR: giris yok

        # ------------------------------------------------------------------
        # 3) SİNYAL MODU: gösterge analizi karar verir
        #    SAT (veya GÜÇLÜ SAT) gelince LONG kapanır, SHORT açılır.
        #    AL (veya GÜÇLÜ AL) gelince SHORT kapanır, LONG açılır.
        # ------------------------------------------------------------------
        if self.mode in ("signal", "signal_long") and signal:
            # Sinyal DEGİŞTİĞİNDE aksiyon al. Aynı sinyal her fiyatta
            # gelir; sürekli aç-kapa yapmamak için geçiş şart.
            if signal == self.last_signal:
                return None
            self.last_signal = signal

            if signal in ("SAT", "GÜÇLÜ SAT"):
                if self.mode == "signal":
                    if self.position is not None and self.position.side == LONG:
                        self._close(price, f"{signal} sinyali", timeframe)
                    self._open(SHORT, price, f"{signal} sinyali", timeframe,
                               candles)
                    return f"SHORT açıldı — {signal} sinyali"
                return None          # signal_long: SHORT acilmaz

            if signal in ("AL", "GÜÇLÜ AL"):
                if self.position is not None and self.position.side == SHORT:
                    self._close(price, f"{signal} sinyali", timeframe)
                self._open(LONG, price, f"{signal} sinyali", timeframe, candles)
                return f"LONG açıldı — {signal} sinyali"
            return None

        # ------------------------------------------------------------------
        # 4) ARALIK MODU: fiyat penceresinin taban/zirvesi karar verir
        #
        # DIKKAT: bu blok MOD kontrolu olmadan calisirdi. Diger modlar
        # yukaridaki bloklarda her zaman dondugu icin sorun gorunmuyordu;
        # ancak MURO'da akis buraya kadar gelince "aralik modu" pozisyonlari
        # AÇILIYORDU (yanlis kural, cok fazla islem). Duzeltildi.
        # signal_exit GİRİŞİ aralık mantığıyla yapar (sadece ÇIKIŞI
        # sinyalden olur) — o yuzden o da bu bloga dahil.
        # ------------------------------------------------------------------
        if self.mode not in ("range", "signal_exit"):
            return None

        long_reason = self._long_signal(candles, price)
        if long_reason:
            self._open(LONG, price, long_reason, timeframe, candles)
            return f"LONG açıldı — {long_reason}"

        short_reason = self._short_signal(candles, price)
        if short_reason:
            self._open(SHORT, price, short_reason, timeframe, candles)
            return f"SHORT açıldı — {short_reason}"
        return None

    # ------------------------------------------------------------------
    def start_live(self) -> None:
        """
        Yalnizca CANLI islem: hesap sifirlanir, gecmis oynatilmaz.

        "Trade Basla" butonunun arkasinin dengi. Kullanicinin sordugu:
        cüzdandaki USDT ile o andan itibaren islem acilsin, sonraki
        kâr/zarar canli izlensin.
        """
        with self._lock:
            # reset() bakiyeyi PAPER_INITIAL_BALANCE'a cekiyor; oysa
            # kullanici panelden kendi USDT'sini girdi. Baslangic
            # bakiyesini reset ONCESI koruyoruz.
            baslangic = self.balance
            self.reset(self.symbol)
            self.balance = baslangic
            self.start_balance = baslangic
            self.running = True
            self._live_started_at = time.time()

    # ------------------------------------------------------------------
    def _build_signal_series(self, candles: list,
                             timeframe: str) -> list:
        """
        Geriye donuk test icin bar basina sinyal dizisi uretir.

        Kural moduna gore KAYNAK degisir (bkz. service._signal_for_mode):
          signal / signal_long / signal_exit : bilesik skor
          ma_only     : 15 hareketli ortalamanin skoru
          osc_only    : 11 osilatorun skoru
          tk2         : kullanici kural listesi (core/tk2_rules.py)
          algograf    : grafik cizgi siralama kurali (core/algograf.py)
          takipci     : MAVI/PEMBE cizgi kurali (core/takipci.py)

        Osilator modunda daha kucuk esikler kullanilir; bilesik esikler
        11 osilatorun ortalamasi icin neredeyse hic asilmaz.
        """
        from core.analysis import analyze
        import config as cfg

        # YENI: trend modu analyze() cagirmaz — Supertrend tek basina
        # yeterli ve daha hizli. Ayni fonksiyon canlida da kullanilir.
        if self.mode == "trend":
            # Karar serisi: yon (Supertrend) + optimum nokta filtresi +
            # guclu sinyal bypass'i. Canli akis AYNI fonksiyonu kullanir
            # (core/trend.py::decide_series) -> test ve canli ayni.
            strong = None
            try:
                res = analyze(
                    symbol=self.symbol or "TESTUSDT", timeframe=timeframe,
                    open_times=[c.open_time for c in candles],
                    o=[c.open for c in candles], h=[c.high for c in candles],
                    l=[c.low for c in candles], c=[c.close for c in candles],
                    v=[c.volume for c in candles],
                    close_times=[c.close_time for c in candles],
                    strong_threshold=self.thresholds()[1],
                    base_threshold=self.thresholds()[0])
                strong = trend_mod.strong_series(res.signals)
            except Exception:      # noqa: BLE001
                strong = None
            return trend_mod.decide_series(
                [c.high for c in candles],
                [c.low for c in candles],
                [c.close for c in candles],
                strong=strong,
                period=self.trend_period, mult=self.trend_mult,
                pull_atr=self.trend_pull_atr,
                pull_bars=self.trend_pull_bars)

        # 1M OPTIMIZED: Multi-TF trend follow with 1m pullback entry
        if self.mode == "1m":
            # Karar serisi: yon (15m+5m Supertrend) + optimum nokta filtresi +
            # guclu sinyal bypass'i. Canli akis AYNI fonksiyonu kullanir
            # (core/trend.py::decide_series) -> test ve canli ayni.
            strong = None
            try:
                res = analyze(
                    symbol=self.symbol or "TESTUSDT", timeframe=timeframe,
                    open_times=[c.open_time for c in candles],
                    o=[c.open for c in candles], h=[c.high for c in candles],
                    l=[c.low for c in candles], c=[c.close for c in candles],
                    v=[c.volume for c in candles],
                    close_times=[c.close_time for c in candles],
                    strong_threshold=self.thresholds()[1],
                    base_threshold=self.thresholds()[0])
                strong = trend_mod.strong_series(res.signals)
            except Exception:      # noqa: BLE001
                strong = None
            return trend_mod.decide_series(
                [c.high for c in candles],
                [c.low for c in candles],
                [c.close for c in candles],
                strong=strong,
                period=self.mode_1m_trend_period, mult=self.mode_1m_trend_mult,
                pull_atr=self.mode_1m_pullback_atr,
                pull_bars=self.mode_1m_pullback_ema)

        # PPT: Pivot Point Supertrend karari — trend ile ayni akis.
        if self.mode == "ppt":
            # Karar serisi: yon (PP-Supertrend) + optimum nokta filtresi +
            # guclu sinyal bypass'i. Canli akis AYNI fonksiyonu kullanir
            # (core/ppst.py::decide_series) -> test ve canli ayni.
            strong = None
            try:
                res = analyze(
                    symbol=self.symbol or "TESTUSDT", timeframe=timeframe,
                    open_times=[c.open_time for c in candles],
                    o=[c.open for c in candles], h=[c.high for c in candles],
                    l=[c.low for c in candles], c=[c.close for c in candles],
                    v=[c.volume for c in candles],
                    close_times=[c.close_time for c in candles],
                    strong_threshold=self.thresholds()[1],
                    base_threshold=self.thresholds()[0])
                strong = trend_mod.strong_series(res.signals)
            except Exception:      # noqa: BLE001
                strong = None
            return ppst.decide_series(
                [c.high for c in candles],
                [c.low for c in candles],
                [c.close for c in candles],
                strong=strong,
                period=self.mode_ppt_period, mult=self.mode_ppt_mult,
                pull_atr=self.mode_ppt_pull_atr,
                pull_bars=self.mode_ppt_pull_bars)

        # MURO: aksiyon serisi (AL / SAT / LONG_KAPAT / SHORT_KAPAT).
        # Canli akista da ayni kod kullanilir (core.muro).
        if self.mode == "muro":
            return muro_mod.actions(
                [c.open for c in candles],
                [c.high for c in candles],
                [c.low for c in candles],
                [c.close for c in candles],
                self.muro_cfg)

        strong = self.thresholds()[1]
        base = self.thresholds()[0]

        # ONCE TEK SEFERDE TUM GECMISI ANALIZ ET.
        #
        # analyze() TEK CAGRIDA tum gecmisin bar basina skoru uretiyor
        # VE NEDENSELDIR: signals[i] yalnizca i'ye kadar olan mumlara bakar
        # (150/150 kesme testiyle dogrulanmis). Bu yuzden "her bar icin
        # ayri analyze()" yerine TEK cagri yeterlidir.
        #
        # PERFORMANS: bar basina yeniden hesap 500 bar x ~55 ms = ~26 sn
        # suruyordu; tek cagri ~50 ms.
        try:
            res = analyze(
                symbol=self.symbol, timeframe=timeframe,
                open_times=[c.open_time for c in candles],
                o=[c.open for c in candles], h=[c.high for c in candles],
                l=[c.low for c in candles], c=[c.close for c in candles],
                v=[c.volume for c in candles],
                close_times=[c.close_time for c in candles])
        except Exception:      # noqa: BLE001
            return [None] * len(candles)

        # TİK2 KURAL SERİSİ (2026-11-06, kullanıcı kuralı): karar yildiz
        # hesaplarindan DEGIL, osilator + hareketli ortalama ciftlerinin
        # bar bazli kararlarindan uretilir. analyze() cikisi yalnizca
        # OKUNUR; gosterge/grafik hesaplarina dokunulmaz.
        # STABİLİZASYON (2026-11-07): HULL giriş kapısı + isteğe bağlı
        # onay/tutma filtreleri. Canlı ve geriye dönük test AYNI fonksiyonu
        # kullanır (config.PAPER_TK2_STAB_*).
        if tk2_rules.is_tk2_mode(self.mode):
            return tk2_rules.series_stable(
                res.osc_codes, res.ma_codes,
                side=tk2_rules.side_for_mode(self.mode))

        # ALGO-GRAF (2026-11-13): grafik cizgi siralama kurali. Karar
        # serisi ma_series'ten (ema20/ema50/ema200/hma/vwma) uretilir;
        # sma200 kullanilmaz. Canli akis AYNI fonksiyonu kullanir.
        if algograf.is_algograf_mode(self.mode):
            return algograf.series(
                res.ma_series,
                side=algograf.side_for_mode(self.mode),
                prices=res.c)

        # TAKIPCI (2026-11-30): MAVI en ustte + PEMBE iki hizli cizginin
        # (YESIL+TURUNCU) altinda -> SHORT; PEMBE hizli cifti yukari
        # gecince SHORT kapanir, LONG acilir; hizli ciftin altina inince
        # LONG kapanir, SHORT acilir (kapanis = digerinin acilisi).
        if takipci.is_takipci_mode(self.mode):
            return takipci.series(
                res.ma_series,
                side=takipci.side_for_mode(self.mode))

        # HAREKETLİ_YENİ (2026-11-28): 15 MA AL/SAT/NÖTR sayımı kuralı.
        # LONG: AL>SAT&NÖTR açar; AL≤NÖTR|SAT kapatır; HULL SAT çıkış.
        # SHORT: SAT>AL&NÖTR açar; SAT≤NÖTR|AL kapatır; HULL AL çıkış.
        if hareketli_yeni.is_mode(self.mode):
            return hareketli_yeni.series(
                res.ma_codes,
                side=hareketli_yeni.side_for_mode(self.mode))

        if self.mode == "ma_only":
            seriler = res.ma_scores
        elif self.mode == "osc_only":
            seriler = res.oscillator_scores
        else:
            # ONEMLI: res.signals bir LISTE DE Signal ENUM'U dondurur
            # (Signal.SELL), metin DEGIL. _on_price string karsilastirmasi
            # yaptigi icin enum liste donulurse HICBIR sinyal islenmez
            # (olcum: signal/signal_long 0 islem veriyordu).
            vals = [s.value if hasattr(s, "value") else s
                    for s in res.signals]
            # AUTO FIB: sinyal ailesine (signal/signal_long/signal_exit)
            # fib gate uygulanir; ARALIK modu uygulanmaz (aralik girişleri
            # kendi pencere motorudur, asagida).
            if self.mode in ("signal", "signal_long", "signal_exit") \
                    and self.fib_score_on:
                vals = fib_mod.gate_labels(
                    vals, [c.high for c in candles],
                    [c.low for c in candles],
                    [c.close for c in candles], True,
                    self.fib_window, self.fib_gate)
            return vals

        if self.mode == "osc_only":
            s2 = cfg.PAPER_OSC_STRONG_THRESHOLD
            b2 = cfg.PAPER_OSC_BASE_THRESHOLD
        else:
            s2, b2 = strong, base

        out: list = []
        for i in range(len(candles)):
            x = seriler[i] if i < len(seriler) else None
            if x is None or x != x:            # None / NaN
                out.append(None)
            elif x >= s2:
                out.append("GÜÇLÜ AL")
            elif x >= b2:
                out.append("AL")
            elif x <= -s2:
                out.append("GÜÇLÜ SAT")
            elif x <= -b2:
                out.append("SAT")
            else:
                out.append("NÖTR")
        # AUTO FIB: skor serisine fib gate (altın cebe GÜÇLÜ, uç engel).
        # Canlida da AYNI kural isler (service.mode_signal_series).
        if self.fib_score_on:
            out = fib_mod.gate_labels(
                out, [c.high for c in candles], [c.low for c in candles],
                [c.close for c in candles], True,
                self.fib_window, self.fib_gate)
        return out

    # ------------------------------------------------------------------
    def thresholds(self) -> tuple[float, float]:
        """(AL/SAT esigi, GÜÇLÜ esigi) — arayuz ayarlari. Varsayilan
        config'den gelir."""
        return (float(getattr(self, "_base_threshold",
                              config.PAPER_BASE_THRESHOLD)),
                float(getattr(self, "_strong_threshold",
                              config.PAPER_STRONG_THRESHOLD)))

    # ------------------------------------------------------------------
    def backtest(self, candles: list, timeframe: str,
                   signals: Optional[list] = None) -> dict[str, Any]:
        """
        Grafikteki mumlarin BASINDAN bugune kadar hizli tekrar.

        Amac: "bu bot simdiye kadar ne kadar kazanirdi?" sorusunu
        OLCULEBILIR kilmak. Hesap sifirlanir, tum gecmis mumlar tek tek
        canlandirilir, sonuc gunumuzdeki (canli) durumda birakilir;
        ardindan canli akis ayni hesapla devam eder.

        Bu tek yonlu (her mumun kapanisinda) bir tekardir; mum ici
        fiyat hareketi simule edilmez. Bu yuzden sonuclar gercek
        goturuden farkli olabilir.

        Donus: ozet sozluk.
        """
        with self._lock:
            self.reset(self.symbol)
            self.running = True
            self._quiet = True               # her islem icin log basma
            self._live_started_at = None    # geriye donuk test canli degil
            # Bekleme (cooldown) sureleri PIYASA zamani ile olcer:
            # geriye donuk testte bar bar ilerler.
            self._backtesting = True
            self._no_entry_until = 0.0

            start = self.lookback
            n = len(candles)
            if n <= start + 1:
                self._quiet = False
                self.running = False
                self.backtest_stats = {"bars": n, "trades": 0, "wins": 0,
                                       "losses": 0, "net": 0.0,
                                       "commission": 0.0, "error": "yetersiz mum"}
                return self.backtest_stats

            t0 = time.monotonic()
            # TÜM ALGO-GRAF modlari (`algograf` / `algograf_short` /
            # `algograf_long`): bar kapanisinda HULL9 (PEMBE) serisi bir kez
            # hesaplanir; geriye donuk testte canli akisin "HULL ters
            # duruma gecince bir sonraki mumda kapat" kuraliyla ayni sonucu
            # verir.
            hull_seri = None
            if algograf.is_algograf_mode(self.mode):
                try:
                    hull_seri = ind.hma([c.close for c in candles], 9)
                except Exception:      # noqa: BLE001
                    hull_seri = None
            try:
                if signals is None and self.mode in ("signal", "signal_long",
                                                     "signal_exit",
                                                     "ma_only", "osc_only",
                                                     "trend", "muro", "1m",
                                                     "ppt", "tk", "tk2",
                                                     "tk2_long", "tk2_short",
                                                     "algograf",
                                                     "algograf_long",
                                                     "algograf_short",
                                                     "takipci",
                                                     "takipci_long",
                                                     "takipci_short"):
                    # Sinyal listesi YOKSA ve karar modu sinyal tabanliysa
                    # burada analiz yapip signal listesini kendimiz uretiriz.
                    #
                    # ONCEDEN: signals=None dogrudan geciliyordu ve
                    # _on_price signal=None aliyordu -> sinyal bloklari
                    # hic calismiyor, TUM MODLAR AYNI SONUCU VERIYORDU
                    # (olcum: range/signal/ma_only/osc_only hepsi 981,50).
                    #
                    # Sinyal yalnizca KAPANMIS barlardan uretilir: olusan
                    # bar icinde yon tik tik degisiyor ve geriye donuk
                    # testte de pozisyon dalgalanmasi olusuyordu.
                    signals = self._build_signal_series(
                        _kapali_mumlar(candles), timeframe)
                for i in range(start, n):
                    # Pencere: karar modlari son `lookback` bari kullanir;
                    # TK cizgi sirasi (EMA200) icin 260 barlik isinma
                    # gecmisi verilir (yoksa ribbon hic hesaplanamaz).
                    w0 = max(0, i - max(self.lookback, 260) + 1)
                    window = candles[w0:i + 1]
                    sig = signals[i] if signals and i < len(signals) else None
                    hm = None
                    if hull_seri is not None and i < len(hull_seri):
                        _hv = float(hull_seri[i])
                        if _hv == _hv and _hv > 0:      # NaN/gecersiz
                            hm = _hv
                    self._on_price(candles[i].close, window, timeframe, sig,
                                   candles[i].low, candles[i].high, hm)
            finally:
                self._quiet = False
                self._backtesting = False

            for t in self.trades:
                t.mode = "backtest"

            stats = {
                "bars": n,
                "from": int(candles[start].open_time),
                "to": int(candles[-1].open_time),
                "timeframe": timeframe,
                "mode": self.mode,
                "trades": len(self.trades),
                "wins": self.wins,
                "losses": self.losses,
                "gross_pnl": round(self.gross_pnl, 2),
                "commission": round(self.commission_paid, 2),
                "balance": round(self.balance, 2),
                "equity": round(self.equity(candles[-1].close), 2),
                "profit": round(self.equity(candles[-1].close)
                                - self.start_balance, 2),
                "return_pct": round(
                    (self.equity(candles[-1].close) / self.start_balance - 1)
                    * 100, 2) if self.start_balance else 0.0,
                "open_position": self.position.side if self.position else None,
                "elapsed_ms": int((time.monotonic() - t0) * 1000),
            }
            self.backtest_stats = stats
            logger.info("Geriye dönük test: %s", stats)
            return stats

    # ------------------------------------------------------------------
    def _open(self, side: str, price: float, reason: str, timeframe: str,
              candles_for_target: Optional[list] = None,
              stop_dist: Optional[float] = None,
              locked: bool = False,
              maker: bool = False,
              notional: Optional[float] = None) -> None:
        # Parametre adi yerel boyutlandirma degiskeniyle ayni; override
        # degerini yerel atamadan ONCE sakla.
        notional_override = notional
        if price <= 0:
            return
        eq = self.equity(price)
        if eq <= 0:
            return

        # Varsayilan (eski) boyutlandirma: teminat x kaldirac.
        # fixed_stake (olcum modu): compounding yok; yoksa farkli islem
        # sayisina sahip konfigler karsilastirilamaz halde olurdu.
        stake_eq = self.start_balance if self.fixed_stake else eq
        margin = stake_eq * self.wallet_fraction
        notional = margin * self.leverage
        eff_lev = self.leverage
        if self.mode == "tk" or tk2_rules.is_tk2_mode(self.mode) \
                or algograf.is_algograf_mode(self.mode) \
                or takipci.is_takipci_mode(self.mode):
            # TK POZISYON KISITI (canli teshis 2026-10-31): 10x + %80
            # teminatla stop kaybi bakiyenin ~%2,4'u oluyordu; banka
            # hedefi ~%2,5 -> komisyonla negatif beklenti. TK pozisyonu
            # kisilir; R:R banka tarafinda PAPER_TK_BANK_RR ile kurulur.
            margin *= max(0.0, min(1.0, self.tk_fraction))
            notional = margin * self.leverage
        stop_price = 0.0
        trail_mult = 0.0
        trail_frac = 0.0
        liq_dist = 0.0

        if stop_dist is not None:
            # Kâr kilidi sonrası yeniden giriş: aynı risk mesafesi.
            stop_price = (price * (1.0 - stop_dist) if side == LONG
                          else price * (1.0 + stop_dist))
            stop_frac = abs(price - stop_price) / price
            if stop_frac <= 0:
                return
            eff_lev = min(self.leverage, self.muro_max_lev,
                          0.6 / stop_frac)
            notional = eq * self.muro_risk_pct / stop_frac
            notional = min(notional, eq * self.wallet_fraction * eff_lev)
            if notional <= 0:
                return
            liq_dist = 1.5 * stop_frac
            margin = notional * liq_dist
            trail_frac = self.muro_cfg.trail_pct
        elif self.mode == "muro":
            # MURO: yapısal stop + risk bazlı boyutlandırma.
            #
            # Stop = girişten sonraki en dip (long) / en tepe (short),
            # risk kapisi ile sınırlı. Pozisyon, stop mesafesi kadar
            # ters gidince sermayenin risk_pct kadari gidecek şekilde
            # açılır: notional = equity * risk / stop_mesafesi(%)
            # Kaldıraç yalnızca ÜST SINIRDIR (likidasyon stop'tan önce).
            seg = (candles_for_target or [])[-self.muro_cfg.k - 1:]
            lows = [c.low for c in seg]
            highs = [c.high for c in seg]
            stop_price = muro_mod.structural_stop(
                1 if side == LONG else -1, price, lows, highs,
                self.muro_cfg.k + 1, self.muro_cfg)
            if stop_price <= 0:
                return
            stop_frac = abs(price - stop_price) / price
            if stop_frac <= 0:
                return
            eff_lev = min(self.leverage, self.muro_max_lev,
                          0.6 / stop_frac)
            notional = eq * self.muro_risk_pct / stop_frac
            notional = min(notional, eq * self.wallet_fraction * eff_lev)
            if notional <= 0:
                return
            # Likidasyon stop'un 1,5 katinda (teminat = notional*liq_dist)
            liq_dist = 1.5 * stop_frac
            margin = notional * liq_dist
            trail_frac = self.muro_cfg.trail_pct
        elif self.mode == "trend":
            # RISK BAZLI BOYUTLANDIRMA.
            #
            # Kullanicinin istedigi 10x/20x burada UST SINIRDIR. Pozisyon,
            # stop mesafesi kadar ters gidince sermayenin trend_risk_pct
            # kadari gidecek sekilde acilir:
            #       notional = equity * risk / stop_mesafesi(%)
            # Boylece kaldirac, stop'un likidasyondan ONCE gelmesini
            # garantileyen bir tavan olur; gercekte ~0,1-0,6x kullanilir.
            a = 0.0
            if candles_for_target:
                a = trend_mod.atr_value(
                    [c.high for c in candles_for_target],
                    [c.low for c in candles_for_target],
                    [c.close for c in candles_for_target])
            if a <= 0:
                return              # ATR yok (isinma) -> islem acma
            stop_dist = self.trend_stop_atr * a
            stop_frac = stop_dist / price
            if stop_frac <= 0:
                return
            # Likidasyon stop'tan SONRA gelmeli (liq mesafesi ~ 1/lev).
            eff_lev = min(self.leverage, self.trend_max_lev,
                          0.6 / stop_frac)
            notional = eq * self.trend_risk_pct / stop_frac
            notional = min(notional, eq * self.wallet_fraction * eff_lev)
            margin = notional / eff_lev if eff_lev > 0 else 0.0
            stop_price = price - (stop_dist if side == LONG else -stop_dist)
            trail_mult = self.trend_trail_atr
        elif self.mode in ("1m", "ppt"):
            # 1M / PPT OPTIMIZED: trend ile ayni risk-tabanli sema, KENDI
            # parametreleriyle (daha dar stop, sinirli kaldirac).
            # PPT: Pivot Point Supertrend modu — ayni yapi, PAPER_PPT_*
            # parametreleri.
            if self.mode == "1m":
                stop_atr = self.mode_1m_stop_atr
                trail_atr = self.mode_1m_trail_atr
                min_stop = self.mode_1m_min_stop_pct
                max_stop = self.mode_1m_max_stop_pct
                risk_pct = self.mode_1m_risk_pct
                max_lev = self.mode_1m_max_lev
            else:
                stop_atr = self.mode_ppt_stop_atr
                trail_atr = self.mode_ppt_trail_atr
                min_stop = self.mode_ppt_min_stop_pct
                max_stop = self.mode_ppt_max_stop_pct
                risk_pct = self.mode_ppt_risk_pct
                max_lev = self.mode_ppt_max_lev
            a = 0.0
            if candles_for_target:
                a = trend_mod.atr_value(
                    [c.high for c in candles_for_target],
                    [c.low for c in candles_for_target],
                    [c.close for c in candles_for_target])
            if a <= 0:
                return              # ATR yok (isinma) -> islem acma
            stop_dist = stop_atr * a
            stop_frac = stop_dist / price
            # ATR dabası cok dar gelirse gurultude kapanmasin:
            stop_frac = max(stop_frac, min_stop)
            stop_frac = min(stop_frac, max_stop)
            if stop_frac <= 0:
                return
            stop_dist = stop_frac * price
            # Likidasyon stop'tan SONRA gelmeli (liq mesafesi ~ 1/lev).
            eff_lev = min(self.leverage, max_lev,
                          0.6 / stop_frac)
            notional = eq * risk_pct / stop_frac
            notional = min(notional, eq * self.wallet_fraction * eff_lev)
            margin = notional / eff_lev if eff_lev > 0 else 0.0
            stop_price = price - (stop_dist if side == LONG else -stop_dist)
            trail_mult = trail_atr

        if notional_override is not None and notional_override > 0:
            # KÂR BANKASI SONRASI YENİDEN GİRİŞ (2026-11-14 kullanıcı
            # kuralı): pozisyon ANA PARA × KALDIRAÇ ile AYNI büyüklükte
            # kalır. Bakiyedeki bankalanan kâr yeni pozisyonu BÜYÜTMEZ
            # (bileşik büyüme yok); teminat = notional / kaldıraç.
            notional = float(notional_override)
            eff_lev = self.leverage if self.leverage > 0 else eff_lev
            if eff_lev <= 0:
                return
            margin = notional / eff_lev
            liq_dist = 1.0 / eff_lev

        qty = notional / price if price > 0 else 0.0
        if qty <= 0 or margin <= 0 or notional <= 0:
            return
        # Pasif (resting) LIMIT giris = maker ucreti; market analiz
        # girisleri taker kalir. Tk (super-hizli limit scalper) burada
        # komisyon terazi sini kayar: roundtrip %0.10 -> %0.04.
        o_fee = self.maker_rate if maker else self.fee_rate
        fee_open = notional * o_fee
        self.balance -= fee_open
        self.commission_paid += fee_open

        # likidasyon fiyati: teminatin tamamen bitigi seviye
        # (MURO'da teminat = notional*liq_dist; diger modlarda
        #  teminat x kaldirac modeli)
        if not liq_dist:
            liq_dist = 1.0 / eff_lev if eff_lev > 0 else 0.0
        liq = price * (1.0 - liq_dist) if side == LONG \
            else price * (1.0 + liq_dist)

        # Hedef = giris anindaki pencerenin zirvesi (LONG) / dibi (SHORT).
        # Dondurulur: pencere kaydikca degismez.
        w = self._window(candles_for_target) if candles_for_target else []
        if w:
            win_low = min(c.low for c in w)
            win_high = max(c.high for c in w)
        else:
            win_low = win_high = price
        if self.mode in ("trend", "muro", "1m", "ppt"):
            # Trend / MURO / 1m / PPT modunda sabit hedef YOK: cikis stop,
            # trail veya sinyal (+kâr kilidi) ile.
            target = 0.0
        else:
            target = win_high if side == LONG else win_low

        # Hedefin anlamsiz oldugu iki durum var:
        #
        #  a) Giriş fiyatinin YANINDA kalmasi (pencere dar, zirve girişin
        #     altinda kalmis).
        #  b) Giriş fiyatina EŞİT olmasi.
        #
        # (b) KESINLIKLE Düzeltilmeliydi: hedef = giriş yapilirsa
        # kapanma kontrolü `fiyat <= target` (LONG) / `fiyat >= target`
        # (SHORT) POZISYONUN ACILDIKI ANDA doğru olur ve simule
        # oluşmadan kapanirdi. Testte yakalandi: "SAT → SHORT açıldı"
        # sonrası bir sonraki fiyatta "Hedefe ulaşıldı" ile kapaniyordu.
        #
        # Düzeltme: hedef girişle aynıysa HEDEF YOK say (0) — kapanma
        # yalnizca likidasyon veya sinyal ile olur.
        if (side == LONG and target <= price) or \
           (side == SHORT and target >= price):
            # Pencere, giris fiyatinin tamamen disinda kalmis (fiyat
            # pencerenin disina cikmis). Hedef burada anlamsiz.
            #
            # ONCEDEN: target = price yapiliyordu. Bu, kapanma kontrolunu
            # (`fiyat >= target` SHORT icin) POZISYONUN ACILDIKI ANDA
            # dogru yapiyordu -> "SAT ile SHORT açıldı" sonrasi ilk
            # fiyatta "Hedefe ulaşıldı" ile kapaniyor, sinyal dongusu
            # hic calismiyordu. Testte yakalandi.
            #
            # SIMDI: hedef yok sayilir (0). Kapanma yalnizca likidasyon
            # veya sinyal ile olur.
            target = 0.0

        self.position = Position(
            side=side, entry=price, qty=qty, margin=margin, notional=notional,
            fee_open=fee_open, liq_price=liq,
            opened_at=(int(candles_for_target[-1].open_time)
                       if candles_for_target else time.time()),
            timeframe=timeframe, reason=reason,
            target=target, window_low=win_low, window_high=win_high,
            stop_price=stop_price, trail_mult=trail_mult,
            eff_leverage=eff_lev, trail_frac=trail_frac, locked=locked,
            entry_bar=(int(candles_for_target[-1].open_time)
                       if candles_for_target else 0))
        # ALGO-GRAF / TAKIPCI kâr bankası: ilk eşik giriş anında kurulur.
        if (algograf.is_algograf_mode(self.mode)
                or takipci.is_takipci_mode(self.mode)) \
                and self.algo_bank_usd > 0:
            self.position.bank_next_usd = float(self.algo_bank_usd)
        self._bars_held = 0        # yeni pozisyon: bekleme sayaci sifirlanir
        if side == LONG:
            self.last_long_price = price
            # Zirve referansi buradan yeniden baslar: LONG'dan sonraki
            # yukselisin tepe noktasi, SHORT'un referansidir.
            if self.long_peak <= price:
                self.long_peak = price

        if self.mode == "muro":
            self._emit("trade",
                       f"{side} açıldı @ {_px(price)} · "
                       f"efektif {eff_lev:.2f}x · teminat {margin:,.2f} · "
                       f"stop {_px(stop_price)} · "
                       f"kâr kilidi %{self.muro_cfg.lock_pct*100:.1f} · "
                       f"risk %{self.muro_risk_pct*100:.1f} · {reason}")
        elif self.mode == "trend":
            self._emit("trade",
                       f"{side} açıldı @ {_px(price)} · "
                       f"efektif {eff_lev:.2f}x · teminat {margin:,.2f} · "
                       f"stop {_px(stop_price)} · "
                       f"risk %{self.trend_risk_pct*100:.1f} · "
                       f"komisyon {fee_open:,.4f} · {reason}")
        elif self.mode == "ppt":
            self._emit("trade",
                       f"{side} açıldı @ {_px(price)} · "
                       f"efektif {eff_lev:.2f}x · teminat {margin:,.2f} · "
                       f"stop {_px(stop_price)} · "
                       f"risk %{self.mode_ppt_risk_pct*100:.1f} · "
                       f"komisyon {fee_open:,.4f} · {reason}")
        else:
            self._emit("trade",
                       f"{side} açıldı @ {_px(price)} · "
                       f"{self.leverage:g}x · teminat {margin:,.2f} · "
                       f"komisyon {fee_open:,.4f} · hedef {_px(target)} · "
                       f"{reason}")

    def _be_buf(self, tf: Optional[str] = None) -> float:
        """Basabas tamponu (bar araliginda dokunma ile dolum).
        DUZELTICI mikro-klipsi SADECE corr_tfs icindeki TF'lerde getiri
        uretir: buyuk bar araligi (1h ~%0.5-1.5) tamponun dokunulup
        adil dolmasini mumkun kilar; kucuk TF'lerde (5m ~%0.1) tampon
        bar araligini asip HAYALI dolum uretiyor (olcum: tools/
        research_be2.py honest-fill kolonu)."""
        if tf is None or self.mode not in ("ma_only", "osc_only",
                                           "signal", "signal_long",
                                           "signal_exit", "range"):
            return self.breakeven_buf
        if self.corr_on and self.corr_be_buf > 0 and tf in self.corr_tfs:
            return self.corr_be_buf
        return self.breakeven_buf

    def _guc_scope(self) -> bool:
        """GÜÇLÜ-only yen yazimi yalnizca skor tabanli modlarda: muro
        aksiyon akisi AL/SAT uzerinde kurulu — komple NÖTR'e cevirince
        mod hic islem acmaz (olcum: tools/research_uretim.py)."""
        return self.mode in ("ma_only", "osc_only", "signal",
                             "signal_long", "signal_exit", "range")

    def _corr_active(self) -> bool:
        """DUZELTICI stop-rejimi skor tabanli modlarda aktif mi?"""
        return bool(self.corr_on and self.corr_stop_down > 0 and
                    self.mode in ("ma_only", "osc_only", "signal",
                                  "signal_long", "signal_exit", "range"))

    def _tk_yon(self, v: str):
        """Yildiz etiketini yon kardinaline cevirir.
        AL/GÜÇLÜ AL -> +1, SAT/GÜÇLÜ SAT -> -1, NÖTR -> mevcut hedefin
        tersi (gri=TERS kurali), bileseni bilinmiyorsa None."""
        if v in ("AL", "GÜÇLÜ AL"):
            return 1
        if v in ("SAT", "GÜÇLÜ SAT"):
            return -1
        if v == "NÖTR":
            return -self.tk_hedef if self.tk_hedef != 0 else 0
        return None

    def _takipci_bekleme_ms(self, timeframe: str) -> float:
        """TAKİPÇİ kapanış sonrası bekleme (ms).

        Arayüzdeki "Min. bekleme" (bar) ayarı kullanılır: 0 = bekleme yok,
        N > 0 = N bar süre kadar yeni giriş yapılmaz. Zaman tabanı aktif
        dilimin saniyesidir (5 dk varsayılan).
        """
        n = int(getattr(self, "min_hold_bars", 0) or 0)
        if n <= 0:
            return 0.0
        try:
            sec = float(config.TF_SECONDS.get(str(timeframe), 300))
        except Exception:      # noqa: BLE001
            sec = 300.0
        return float(n) * sec * 1000.0

    def _takipci_kapanis_bekle(self, timeframe: str) -> None:
        """TAKİPÇİ kural kapanışından sonra yeni girişi beklet."""
        if not takipci.is_takipci_mode(self.mode):
            return
        ms = self._takipci_bekleme_ms(timeframe)
        if ms > 0:
            self._algo_loss_pause_until = self._algo_simdi_ms() + ms

    def _takipci_stop_fiyat(self, side: str, price: float,
                            atr_pct: Optional[float]) -> float:
        """TAKİPÇİ LIMIT koruyucu stop seviyesi (0 = stop yok).

        Mesafe = fiyat × ATR% × `takipci_sl_atr` (en az %0,15).
        Girişte ve banka sonrası yeniden girişte aynı kural.
        """
        if self.takipci_sl_atr <= 0 or not atr_pct or price <= 0:
            return 0.0
        d = max(price * float(atr_pct) * self.takipci_sl_atr, price * 0.0015)
        return price - d if side == LONG else price + d

    def _kilit_kur(self, yon: str, kaynak: str, giris: float) -> None:
        """Ayni yonde yeniden giris kilidini kur (TAKİPÇİ).

        `kaynak`: "bank" (kâr bankası) veya "stop" (koruyucu stop).
        Kilit, `_kilit_coz` ile süre + trend teyidi dolunca açılır.
        """
        self._algo_stop_kilit = yon
        self._algo_kilit_bar = int(self._bars_held)
        self._algo_kilit_giris = float(giris or 0.0)
        self._algo_kilit_kaynak = kaynak

    def _kilit_coz(self, lab: str, price: float,
                   atr_pct: Optional[float]) -> None:
        """TAKİPÇİ kilidini süre/teyit dolunca aç (sinyal hâlâ aynıysa).

        * banka kilidi: `takipci_bank_wait_bars` bar sonra devam.
        * stop kilidi: en az `takipci_stop_reentry_bars` bar + fiyat
          stoplanan girişin `takipci_stop_confirm_atr` ATR ötesinde.
        Sinyal değiştiyse kilit zaten yukarıda (çağıran tarafta) düşer.
        """
        kilit = self._algo_stop_kilit
        if not kilit:
            return
        ayni = ((kilit == LONG and lab in ("AL", "GÜÇLÜ AL"))
                or (kilit == SHORT and lab in ("SAT", "GÜÇLÜ SAT")))
        if not ayni:
            return
        if self._algo_kilit_kaynak == "bank":
            if self.takipci_bank_reentry != "wait1":
                return                       # "wait": süre sınırı yok
            n = max(1, self.takipci_bank_wait_bars)
            hazir = self._bars_held - self._algo_kilit_bar >= n
        else:
            if self.takipci_stop_reentry_bars <= 0:
                return                       # 0 = eski kilit (süresiz)
            n = max(1, self.takipci_stop_reentry_bars)
            hazir = self._bars_held - self._algo_kilit_bar >= n
            if hazir and self.takipci_stop_confirm_atr > 0:
                need = (self.takipci_stop_confirm_atr * atr_pct * price
                        if atr_pct else price * 0.0015)
                if kilit == LONG:
                    hazir = price >= self._algo_kilit_giris + need
                else:
                    hazir = price <= self._algo_kilit_giris - need
        if hazir:
            self._algo_stop_kilit = ""
            self._algo_kilit_kaynak = ""

    def _algograf(self, price: float, timeframe: str,
                  signal: Optional[str],
                  bar_low: Optional[float] = None,
                  bar_high: Optional[float] = None,
                  hull_ma: Optional[float] = None,
                  candles: Optional[list] = None) -> Optional[str]:
        """ALGO-GRAF / TAKİPÇİ yürütücüsü (2026-11-13, kullanici kurali).

        Karar `core/algograf.py` (ALGO-GRAF) veya `core/takipci.py`
        (TAKİPÇİ) serisinden gelir (AL / SAT / AL-KAPAT / SAT-KAPAT /
        NÖTR). Kural SADEDIR: TP, bekleme ve ribbon filtresi
        YOKTUR — kullanici kurali "pozisyonda kal" der. Pozisyon kuralin
        çıkış etiketiyle kapanır. Iki ek vardir: koruyucu stop (`algo_sl`,
        YALNIZ ALGO-GRAF) ve kâr bankası (`algo_bank_usd`; NET kârın
        tamamı cüzdana yazılır, pozisyon aynı ana para × kaldıraç notional
        ile yeniden açılır). TAKİPÇİ'de kâr bankası da ALGO-GRAF gibi
        yeniden açar (2026-11-29 kullanıcı düzeltmesi); önceden kapanıp
        kural sıfırlanana kadar kilitli kalıyordu.

        TÜM ALGO-GRAF modlarinda (`algograf` / `algograf_short` /
        `algograf_long`) iki ek koruma (2026-11-21/24):
          * HULL TERS DURUM ONAYI: son kapanmis barin HULL9'u ile canli
            fiyat karsilastirilir. LONG'da HULL "SAT", SHORT'ta HULL "AL"
            goruldugunde hemen kapatilmaz; o mumun kapanmasi beklenir ve
            BIR SONRAKI mumda HULL hâlâ ters durumdaysa pozisyon kapatilir.
            HULL tekrar NÖTR/uygun duruma donerse bekleme iptal edilir.
          * ZARAR FRENİ (`algo_loss_usd`, varsayilan 5$ yani -5$): net
            zarar tutara ulasinca pozisyon kapatilir ve `algo_loss_pause_ms`
            (varsayilan 1 dakika) yeni giris yapilmaz. 0 = kapali.

        KORUYUCU STOP (kullanici onayi 2026-11-13): kural setinde çıkış
        yalnizca çizgi diziliminden geldigi icin 10x boyutlamada tek bir
        ters trend hesabi tuketebiliyordu. `algo_sl` orani kadar ters
        hareket pozisyonu kapatir; KURAL DEGISMEZ, yalnizca acil cikis
        eklenir. Stop sonrasi kural sifirlanana (AL/SAT disina cikana)
        kadar ayni yonde yeni giris yapilmaz.

        TAKİPÇİ FLIP KAYBİ DUZELTMESI (kullanici onayi 2026-12-02):
        canli 15m olcumunde 5 buyuk kaybin tamami "kar bankasi (+10$)
        sonrasi AYNI yonde aninda yeniden giris -> tepe/dip donusu"
        kalibindaydi (banka +10$, flip -30…-45$). Iki kural eklendi,
        ikisi de config ile kapatilabilir:
          * `takipci_bank_reentry`: "wait1" (varsayilan) = banka sonrasi
            1 bar bekle, sinyal hâlâ aynıysa devam; "wait" = sinyal
            değişene kadar bekle; "immediate" = eski anında dönüş.
          * `takipci_sl_atr>0`: giris/banka-donusu fiyatindan ATR × kat
            kadar LIMIT (maker) koruyucu stop.

        TEK YONLU TREND DUZELTMESI (kullanici bildirimi 2026-12-03):
        03-12'de BTC 58k -> 51k (-%13) duserken TAKİPÇİ SAT'i 10+ saat
        kesintisiz sürdü. Banka pozisyonu kapatınca "taze sinyal"
        gelmedi ve bir daha girmedi. Artık banka kilidi
        `takipci_bank_wait_bars` (1) bar sonra, sinyal hâlâ aynı yöndeyse
        otomatik açılır (wait1). Her yeni girişte stop taze ATR ile
        yeniden kurulur.
        Stop sonrası agresif yeniden giriş (`stop_reentry_bars`) kodu
        duruyor ama varsayılan KAPALI: uygulamanın gerçek backtest'inde
        3 bar & 0,75 ATR churn yarattı (5 gün +16$ -> +4$).
        Asıl kazanç stop genişliği: 0,75 -> 1,75 ATR (30 gün -57$ -> +2$;
        dört çeyreğin dördü de pozitif).

        Ac/kapa LIMIT (maker) sayilir: sinyal girisleri, kapanislari,
        HULL ters durum kapanisi, zarar freni ve TAKİPÇİ koruyucu stop
        makere; yalnizca ALGO-GRAF koruyucu stopu market (taker)
        sayilir. Boylece komisyon duser (2026-11-23 kullanici istegi).
        Bar ici dip/zirve yalnizca geriye donuk testte verilir.
        """
        lab = str(signal or "").strip()
        p = self.position
        tk_mode = takipci.is_takipci_mode(self.mode)
        # TAKİPÇİ koruyucu stopu ATR tabanli: son KAPANMIS barlarin
        # ATR'si / fiyat. Mumlar yoksa (dogrudan cagri) stop kurulmaz.
        tk_atr = None
        if tk_mode and self.takipci_sl_atr > 0 and candles:
            tk_atr = _atr_pct(candles)
        # Gunluk/islem nedeni etiketi: mod ailesine gore.
        ad = "TAKİPÇİ" if tk_mode else "ALGO-GRAF"

        # ---- 0) ZARAR FRENI SONRASI BEKLEME (varsayilan 1 dk) ----
        # Fren bir pozisyonu kapattiysa `_algo_loss_pause_until` ileri
        # atilir; sure dolana kadar yeni giris yapilmaz. Cikislar zaten
        # pozisyon yokken calismaz.
        if p is None and self._algo_loss_pause_until > self._algo_simdi_ms():
            return None

        # ---- 1) KORUYUCU STOP ------------------------------------
        # ALGO-GRAF: `algo_sl` (yuzde, market/taker).
        # TAKİPÇİ: `takipci_sl_atr` (ATR kati, LIMIT/maker) — 2026-12-02.
        # Ikisi de 0 ise stop yoktur; cikis yalnizca kuraldan gelir.
        if p is not None and p.stop_price > 0:
            if tk_mode and self.takipci_sl_atr > 0:
                if p.side == LONG:
                    vurdu = price <= p.stop_price or (
                        bar_low is not None and bar_low <= p.stop_price)
                else:
                    vurdu = price >= p.stop_price or (
                        bar_high is not None and bar_high >= p.stop_price)
                if vurdu:
                    cikis = (min(p.stop_price, price) if p.side == LONG
                             else max(p.stop_price, price))
                    yon = p.side
                    giris = p.entry
                    self._close(cikis, f"{ad}: koruyucu stop "
                                f"({_px(p.stop_price)}, LIMIT)", timeframe,
                                maker=True)
                    # Stop sonrasi ayni yon kilidi: süre + trend teyidi
                    # dolunca `_kilit_coz` açar (2026-12-03).
                    self._kilit_kur(yon, "stop", giris)
                    return (f"{ad}: koruyucu stop — pozisyon kapandi "
                            f"({_px(p.stop_price)})")
            elif self.algo_sl > 0 and not tk_mode:
                if p.side == LONG:
                    vurdu = price <= p.stop_price or (
                        bar_low is not None and bar_low <= p.stop_price)
                else:
                    vurdu = price >= p.stop_price or (
                        bar_high is not None and bar_high >= p.stop_price)
                if vurdu:
                    # GAP: fiyat stop'un otesindeyse dolum anlik fiyattan
                    # (daha kotu); degilse stop seviyesinden.
                    cikis = (min(p.stop_price, price) if p.side == LONG
                             else max(p.stop_price, price))
                    yon = p.side
                    self._close(cikis, "ALGO-GRAF: koruyucu stop "
                                f"({_px(p.stop_price)})", timeframe)
                    # Ayni yonde yeniden giris kilidi: kural sifirlanana
                    # kadar bekle (stop->tekrar stop dongusunu onler).
                    self._algo_stop_kilit = yon
                    return "ALGO-GRAF: koruyucu stop — pozisyon kapandi"

        # ---- 2) HULL TERS DURUMUNDA KAPATMA (2026-11-21/23/24) -----------
        # Kural: HULL satiri LONG'da "SAT" (fiyat HULL9 alti), SHORT'ta "AL"
        # (fiyat HULL9 ustu) oldugunda acik pozisyon KAPATILIR.
        # YENI KURAL (2026-11-24): HULL ters durumuna gectiginde hemen
        # KAPATMAYIZ. O anki mumun kapanmasi beklenir; BIR SONRAKI mumda
        # HULL hâlâ ters durumdaysa (AL/SAT) pozisyon kapatilir. HULL tekrar
        # NÖTR/uygun duruma donerse bekleme iptal edilir.
        # Kapanis LIMIT (maker) sayilir (2026-11-23 komisyon istegi).
        p = self.position
        if p is not None and algograf.is_algograf_mode(self.mode):
            simdi_bar = self._last_bar_time
            # 2a) Bekleyen HULL AL/SAT kapanislari — yalniz bir SONRAKI mumda
            if self._short_hull_al_pending and p.side == SHORT:
                if simdi_bar != self._short_hull_al_bar:
                    if algograf.hull_al(price, hull_ma):
                        # Yeni mum da AL -> onaylandi, pozisyonu kapat
                        self._close(price, "ALGO-GRAF: HULL AL (onaylandi) — "
                                    "SHORT kapatildi", timeframe, maker=True)
                        self._short_hull_al_pending = False
                        return ("ALGO-GRAF: HULL AL — SHORT kapatildi "
                                "(onaylandi)")
                    # Yeni mum AL degil (NÖTR/SAT) -> bekleme iptal
                    self._short_hull_al_pending = False
            if self._long_hull_sat_pending and p.side == LONG:
                if simdi_bar != self._long_hull_sat_bar:
                    if algograf.hull_sat(price, hull_ma):
                        # Yeni mum da SAT -> onaylandi, pozisyonu kapat
                        self._close(price, "ALGO-GRAF: HULL SAT (onaylandi) — "
                                    "LONG kapatildi", timeframe, maker=True)
                        self._long_hull_sat_pending = False
                        return ("ALGO-GRAF: HULL SAT — LONG kapatildi "
                                "(onaylandi)")
                    # Yeni mum SAT degil (NÖTR/AL) -> bekleme iptal
                    self._long_hull_sat_pending = False

            # 2b) HULL ters durumuna GEÇIS tespiti -> bekleme baslat
            # (sadece bekleme yokken ve pozisyon acikken)
            if p.side == SHORT and not self._short_hull_al_pending:
                if algograf.hull_al(price, hull_ma):
                    # HULL AL durumuna gecti -> bu mumun kapanisini bekle
                    self._short_hull_al_pending = True
                    self._short_hull_al_bar = simdi_bar
            if p.side == LONG and not self._long_hull_sat_pending:
                if algograf.hull_sat(price, hull_ma):
                    # HULL SAT durumuna gecti -> bu mumun kapanisini bekle
                    self._long_hull_sat_pending = True
                    self._long_hull_sat_bar = simdi_bar

        # ---- 3) ZARAR FRENİ (2026-11-21/24, TÜM ALGO-GRAF modlari) ----
        # Acik pozisyonun NET zarari `algo_loss_usd` dolarina ulasinca
        # pozisyon LIMIT (maker) ile kapatilir. Boylece HULL ters durumunu
        # / cizgi degisimini beklerken olusan zarar sinirlanir. Kapanistan
        # sonra `algo_loss_pause_ms` (varsayilan 1 dakika) yeni giris
        # yapilmaz. Tutar arayuzden degistirilirse bir sonraki tick'te
        # gecerlidir; 0 = kapali.
        p = self.position
        if (p is not None and p.qty > 0 and self.algo_loss_usd > 0
                and (algograf.is_algograf_mode(self.mode)
                     or takipci.is_takipci_mode(self.mode))):
            fee_close = p.qty * price * self.maker_rate
            gross = ((price - p.entry) * p.qty if p.side == LONG
                     else (p.entry - price) * p.qty)
            net = gross - p.fee_open - fee_close
            if net <= -float(self.algo_loss_usd):
                self._close(price, f"{ad}: zarar freni "
                            f"({net:+,.2f}$ ≥ "
                            f"-{self.algo_loss_usd:,.2f}$)", timeframe,
                            maker=True)
                # TAKIPCI: bekleme arayuzdeki "Min. bekleme" ayarindan
                # gelir (0 = bekleme yok). ALGO-GRAF: 1 dakika (varsayilan).
                bekleme = (self._takipci_bekleme_ms(timeframe)
                           if takipci.is_takipci_mode(self.mode)
                           else max(0.0, self.algo_loss_pause_ms))
                self._algo_loss_pause_until = (self._algo_simdi_ms()
                                               + bekleme)
                self._short_hull_al_pending = False
                self._long_hull_sat_pending = False
                if bekleme > 0:
                    return (f"{ad}: zarar freni — pozisyon kapandi "
                            f"({net:+,.2f}$) · "
                            f"{bekleme / 1000.0:.0f} sn bekleme")
                return (f"{ad}: zarar freni — pozisyon kapandi "
                        f"({net:+,.2f}$)")

        # ---- 4) KÂR BANKASI (2026-11-14 kullanıcı kuralı) ------------
        # Açık pozisyonun kârı `algo_bank_usd` dolarına ulaşınca:
        #   1) pozisyon dolum fiyatından kapatılır (maker),
        #   2) NET kârın TAMAMI cüzdana (bakiyeye) yazılır,
        #   3) AYNI yönde, AYNI notional (ana para × kaldıraç) ile ANINDA
        #      yeniden girilir; eşik taze `algo_bank_usd` olur.
        # Örnek: 1000$ ana para 1010$ olunca 10$ kâr bankalanır ve pozisyon
        # yine 1000$ × kaldıraç notional ile devam eder. Böylece bankalanan
        # kâr sonraki pozisyonu BÜYÜTMEZ (bileşik büyüme yok) ve pozisyon
        # "kaybolmaz". Bar içi zirve/dip birden fazla adım tetikleyebilir
        # (10$, 20$, 30$ ... merdiveni); dolum asla tetik seviyesinden
        # KÖTÜ olmaz (gap'te daha iyi fiyattan dolar).
        #
        # TAKİPÇİ (2026-11-29 kullanıcı düzeltmesi): banka artık ALGO-GRAF
        # ile AYNI davranır. Önceden pozisyon kapanıp kural sıfırlanana
        # kadar kilitli kalıyordu ("bir daha pozisyon açmıyor"); şimdi
        # kâr cüzdana yazılır ve aynı yönde aynı ana para × kaldıraç
        # notional ile ANINDA yeniden girilir.
        p = self.position
        if p is not None and self.algo_bank_usd > 0 and p.qty > 0:
            adim = float(self.algo_bank_usd)
            if p.bank_next_usd <= 0:
                p.bank_next_usd = adim
            for _ in range(100):
                p = self.position
                if p is None or p.qty <= 0:
                    break
                esik = float(p.bank_next_usd or adim)
                if p.side == LONG:
                    seviye = p.entry + esik / p.qty
                    vurdu = ((bar_high is not None and bar_high >= seviye)
                             or price >= seviye)
                else:
                    seviye = p.entry - esik / p.qty
                    vurdu = ((bar_low is not None and bar_low <= seviye)
                             or price <= seviye)
                if not vurdu:
                    break
                # Dolum: tetik seviyesi veya daha iyi (gap) fiyat.
                fiyat = (max(price, seviye) if p.side == LONG
                         else min(price, seviye))
                yon = p.side
                notional_once = float(p.notional)
                # Bankalanacak NET kâr (giriş + çıkış komisyonu düşülmüş).
                fee_close = p.qty * fiyat * self.maker_rate
                gross = ((fiyat - p.entry) * p.qty if yon == LONG
                         else (p.entry - fiyat) * p.qty)
                net = gross - p.fee_open - fee_close
                self._close(fiyat, f"{ad}: kâr bankası "
                            f"({net:+,.2f}$ cüzdana)", timeframe, maker=True)
                self.banked_profit += max(0.0, net)
                # TAKİPÇİ (2026-12-02/03): banka sonrası ANINDA dönüş
                # yerine kısa teyit. "wait1" = 1 bar bekle, sinyal hâlâ
                # aynıysa `_kilit_coz` devam ettirir. "wait" = sinyal
                # değişene kadar bekle (trendde takılır).
                if tk_mode and self.takipci_bank_reentry in ("wait",
                                                             "wait1"):
                    self._kilit_kur(yon, "bank", fiyat)
                    _nasil = ("1 bar teyit sonrası devam" if
                              self.takipci_bank_reentry == "wait1" else
                              "taze sinyal bekleniyor (anında dönüş yok)")
                    self._emit("trade",
                               f"{ad}: kâr bankalandı {net:+,.2f}$ · "
                               f"{_nasil}")
                    break
                if notional_once <= 0:
                    break
                # Aynı yönde, AYNI ana para × kaldıraç notional ile dön.
                self._open(yon, fiyat, f"{ad}: kâr bankası sonrası "
                           "yeniden giriş (ana para × kaldıraç)",
                           timeframe, maker=True, notional=notional_once)
                yeni = self.position
                if yeni is None:
                    break
                # TAKİPÇİ stopu LIMIT/maker (ATR tabanli), ALGO-GRAF
                # stopu yuzde + market.
                if tk_mode:
                    yeni.stop_price = self._takipci_stop_fiyat(
                        yon, fiyat, tk_atr)
                elif self.algo_sl > 0:
                    yeni.stop_price = (fiyat * (1.0 - self.algo_sl)
                                       if yon == LONG
                                       else fiyat * (1.0 + self.algo_sl))
                yeni.bank_next_usd = adim
                self._emit("trade",
                           f"{ad}: kâr bankalandı {net:+,.2f}$ · "
                           f"ana para {yeni.margin:,.2f}$ × "
                           f"{yeni.eff_leverage:g}x = "
                           f"{yeni.notional:,.2f}$ notional ile devam · "
                           f"sonraki eşik {adim:,.2f}$ kâr")

        p = self.position
        if not lab:
            return None

        # Kilidi yalnizca kural o yonden CIKINCA dusur.
        if self._algo_stop_kilit == LONG and lab not in ("AL", "GÜÇLÜ AL"):
            self._algo_stop_kilit = ""
        if self._algo_stop_kilit == SHORT and lab not in ("SAT",
                                                         "GÜÇLÜ SAT"):
            self._algo_stop_kilit = ""
        # TAKİPÇİ (2026-12-03): süre + trend teyidi dolunca kilidi aç.
        # Aksi halde tek yönlü trendde (SAT saatlerce sürer) banka/stop
        # sonrası pozisyon bir daha açılmıyordu.
        if tk_mode and self._algo_stop_kilit:
            self._kilit_coz(lab, price, tk_atr)

        if lab in ("AL", "GÜÇLÜ AL"):
            # TAKİPÇİ yalnız-SHORT varyantı LONG açmaz (savunma hattı).
            if takipci.is_takipci_mode(self.mode) \
                    and takipci.side_for_mode(self.mode) == -1:
                return None
            if p is not None and p.side == LONG:
                return None
            if self._algo_stop_kilit == LONG:
                return None
            # LONG girişi: hem `algograf_long` hem `algograf` (iki yonlu) modunda
            # icin gecerli. Sart: canli fiyat HULL "AL" (fiyat HULL9 ustunde).
            # HULL "NÖTR" veya "SAT" iken yeni LONG AÇILMAZ.
            if self.mode in ("algograf_long", "algograf") and hull_ma is not None:
                if not algograf.hull_al(price, hull_ma):
                    return None
            if p is not None:
                # Seri normalde once AL-KAPAT uretir; yine de guvenlik:
                # ters yonde acmadan once mevcut pozisyonu kapat.
                self._close(price, f"{ad}: yon degisimi (maker)",
                            timeframe, maker=True)
            self._open(LONG, price, f"{ad}: cizgi dizilimi LONG",
                       timeframe, maker=True)
            if self.position is not None:
                if tk_mode:
                    self.position.stop_price = self._takipci_stop_fiyat(
                        LONG, price, tk_atr)
                elif self.algo_sl > 0:
                    self.position.stop_price = price * (1.0 - self.algo_sl)
            return f"{ad}: LONG acildi (maker)"

        if lab in ("SAT", "GÜÇLÜ SAT"):
            # TAKİPÇİ yalnız-LONG varyantı SHORT açmaz (savunma hattı).
            if takipci.is_takipci_mode(self.mode) \
                    and takipci.side_for_mode(self.mode) == 1:
                return None
            if p is not None and p.side == SHORT:
                return None
            if self._algo_stop_kilit == SHORT:
                return None
            # SHORT girişi: hem `algograf_short` hem `algograf` (iki yonlu) modunda
            # icin gecerli. Sart: canli fiyat HULL "SAT" (fiyat HULL9 altinda).
            # HULL "NÖTR" veya "AL" iken yeni SHORT AÇILMAZ.
            if self.mode in ("algograf_short", "algograf") and hull_ma is not None:
                if not algograf.hull_sat(price, hull_ma):
                    return None
            if algograf.is_algograf_mode(self.mode) \
                    and algograf.hull_al(price, hull_ma):
                return None
            if p is not None:
                self._close(price, f"{ad}: yon degisimi (maker)",
                            timeframe, maker=True)
            self._open(SHORT, price, f"{ad}: cizgi dizilimi SHORT",
                       timeframe, maker=True)
            if self.position is not None:
                if tk_mode:
                    self.position.stop_price = self._takipci_stop_fiyat(
                        SHORT, price, tk_atr)
                elif self.algo_sl > 0:
                    self.position.stop_price = price * (1.0 + self.algo_sl)
            return f"{ad}: SHORT acildi (maker)"

        if lab in ("AL-KAPAT", "SAT-KAPAT", "NÖTR"):
            if p is None:
                return None
            if lab == "AL-KAPAT" and p.side != LONG:
                return None
            if lab == "SAT-KAPAT" and p.side != SHORT:
                return None
            self._close(price, f"{ad}: {lab} (maker)", timeframe,
                        maker=True)
            # TAKIPCI: kapanistan sonra arayuzdeki "Min. bekleme" kadar
            # yeni giris yok (0 = bekleme yok).
            self._takipci_kapanis_bekle(timeframe)
            return f"{ad}: {lab} — pozisyon kapandi (maker)"

        return None

    def _tk2_karar(self) -> None:
        """TİK2 karar mekanizmasi (2026-11-06, kullanici kurali).

        Karar kaynagi bilesik skor DEGIL, `core/tk2_rules.py` icindeki
        kullanici kural listesidir. Yerlesen (KAPALI barin) yildizi
        okunur; bu yildiz zaten kural serisinden gelir:

          * AL       -> hedef +1 (LONG ac/koru)
          * SAT      -> hedef -1 (SHORT ac/koru)
          * AL-KAPAT -> ACIK LONG'u kapat (hedef 0); SHORT'a dokunma
          * SAT-KAPAT-> ACIK SHORT'u kapat (hedef 0); LONG'a dokunma
          * NÖTR     -> hedef 0 (acik pozisyonu kapat)

        KAPAT etiketleri ters yonde pozisyon ACMAZ; kapatma kosulu
        surerken yeni giris de acilmaz (hedef 0 kalir).

        Kural serisi `_build_signal_series` / `service.tk2_labels`
        tarafindan uretilir; grafik yildizlari da ayni seriyi gosterir.
        Osilator/MA hesaplari ve grafik olusturma DEGISMEDI.
        """
        d = str(self._tk_hist_y1 or self.tk_sig_son or "").strip()
        # VARYANT YÖN KİLİDİ (2026-11-11): seri zaten `side` ile
        # filtrelenir; burada ikinci savunma hattı — ters yön etiketi
        # gelirse yok sayılır (tk2_long asla SHORT, tk2_short asla
        # LONG açmaz). Mevcut hedef korunur.
        _side = tk2_rules.side_for_mode(self.mode)
        if _side is not None:
            if _side > 0 and d in ("SAT", "SAT-KAPAT"):
                return
            if _side < 0 and d in ("AL", "AL-KAPAT"):
                return
        yeni = tk2_rules.decide_target(d, self.tk_hedef)
        if yeni is None:
            return            # henuz yerlesen karar yok: durum korunur
        if d in ("AL", "GÜÇLÜ AL"):
            kaynak = "TİK2-AL"
        elif d in ("SAT", "GÜÇLÜ SAT"):
            kaynak = "TİK2-SAT"
        elif d == "AL-KAPAT":
            kaynak = "TİK2-AL-KAPAT"
        elif d == "SAT-KAPAT":
            kaynak = "TİK2-SAT-KAPAT"
        else:
            kaynak = "TİK2-NOTR"
        if yeni != self.tk_hedef:
            self.tk_hedef = yeni
            self.tk_hedef_kaynak = kaynak

    def _tk_stop_kur(self, q, fiyat: float, candles: list) -> None:
        """TK pozisyonu icin SL seviyesi kurar (ATR esnek) + risk ozu.

        Stop = max(tk_sl, tk_sl_atr * ATR%). Risk mesafesi q.tk_risk_d
        kaydedilir: risk-tabanli BE klip ve banka R:R tabani bu degeri
        kullanir.
        """
        d = float(self.tk_sl)
        mult = float(getattr(self, "tk_sl_atr", 0.0) or 0.0)
        if mult > 0:
            a = _atr_pct(candles)
            if a is not None:
                d = max(d, min(0.05, mult * a))
        d = max(0.0005, min(0.05, d))
        if q.side == LONG:
            q.tk_stop = fiyat * (1.0 - d)
        else:
            q.tk_stop = fiyat * (1.0 + d)
        q.tk_risk_d = abs(float(fiyat) - float(q.tk_stop))
        q.tk_be_armed = False

    def _tk_sar_ac(self, price: float, timeframe: str, candles: list) -> None:
        """STOP->TERS (kullanici kurali, 2026-10-29): stop kaybindan
        sonra pozisyon ters yonde acilir YALNIZCA dusus/ustu TRENDLI
        ise: fiyat son N kapali barin kapanis ortalamasinin o yonun
        karsisinda (veri mesafesi PAPER_TK_SAR_MINPCT kadar) degilse
        ters acilis REDDEDILIR (chop'ta whipsaw maliyeti -> duz stop).
        Orn. ENA dususunde AL yildizi takili kalir; motor yine de ters
        pozisyon acar ve dususu yakalar. Hedef ters kaydedilir — taze
        yildiz eski yonde olsa da pozisyon-yok girisi eski yonde
        ZINCIR olamaz."""
        if not getattr(self, "tk_sar", False):
            return
        if tk2_rules.is_tk2_mode(self.mode):
            # TİK2 (kullanici kurali): stop ters cevirme kural disi yon
            # uretmemeli; TİK2'de SAR zaten kapali.
            return
        if self.tk_hedef == 0:
            return
        yeni_yon = -self.tk_hedef
        # CIZGI SIRASI: trende ters SAR acilmaz (yukselis diziliminde
        # SHORT, dusus diziliminde LONG ters cevirme reddedilir).
        rib = self._tk_ribbon(candles)
        if rib != 0 and yeni_yon != rib:
            return
        # TREND FILTRESI: yeni yon = SHORT ise fiyat ortalamanin
        # (minpct hafiyeyi) ALTINDA olmali; LONG ise USTUNDE olmali.
        c = _kapali_mumlar(candles)
        if c:
            n = min(int(getattr(self, "tk_sar_mean", 10) or 10),
                    len(c))
            ort = sum(float(x.close) for x in c[-n:]) / float(n)
            h_up = 1.0 + float(getattr(self, "tk_sar_minpct", 0.002) or 0.0)
            if yeni_yon > 0 and price <= ort * h_up:
                return            # ortalama ustu mesafede long: dusus devam
            if yeni_yon < 0 and price >= ort / h_up:
                return            # ortalama alti mesafede short: ust devam
        self.tk_hedef = yeni_yon
        self.tk_hedef_kaynak = "STOP"
        fiyat = float(price)
        self._open(LONG if self.tk_hedef > 0 else SHORT, fiyat,
                   "TK: stop→terse çevir (maker)", timeframe, candles,
                   maker=True)
        q = self.position
        if q is not None:
            if self.tk_hedef > 0:
                q.tk_tp = fiyat * (1.0 + self.tk_tp) \
                    if self.tk_tp > 0 else 0.0
            else:
                q.tk_tp = fiyat * (1.0 - self.tk_tp) \
                    if self.tk_tp > 0 else 0.0
            self._tk_stop_kur(q, fiyat, candles)
        self.tk_pend_entry = None
        self.tk_pend_close = None

    def _tk_ribbon(self, candles: list) -> int:
        """Grafik cizgi sirasi (MA ribbon) kilidi — bar basi onbellek.

        +1: EMA20>EMA50>EMA200 (yukselis dizilimi) -> yalniz LONG
        -1: EMA20<EMA50<EMA200 (dusus dizilimi)   -> yalniz SHORT
         0: karisik/isinma -> eski yildiz kurali gecerli
        """
        if not getattr(self, "tk_ribbon", False):
            return 0
        c = _kapali_mumlar(candles)
        bar = int(c[-1].open_time) if c else 0
        if bar != self._tk_rib_bar:
            self._tk_rib_bar = bar
            n = max(1, int(getattr(self, "tk_rib_confirm", 1)))
            c = _kapali_mumlar(candles)
            vals = []
            for k in range(n):
                seg = c[:len(c) - k] if k else c
                vals.append(_ma_ribbon(seg, self.tk_ribbon_mode,
                                       self.tk_rib_deadband))
            raw = vals[0]
            if raw != 0 and all(v == raw for v in vals):
                self._tk_rib_val = raw          # onaylandi: yon gecerli
            elif n <= 1:
                self._tk_rib_val = raw          # onay yok: ham deger
            # aksi halde onceki ONAYLI yon korunur (sticky)
        return self._tk_rib_val

    def _tk_rib_flip(self, px: float, timeframe: str, candles: list,
                     yon: int) -> str:
        """Trende TERS pozisyonu kapatip trend yonunde yeniden acar.

        Kullanici kurali: yukselis diziliminde "hep long modunda tut",
        dusus diziliminde short. Yildiz ters kalsa bile pozisyon
        trendden kopmaz; hedef "ÇİZGİ" kaynagi ile trende sabitlenir.
        Cikis ve giris LIMIT (maker) sayilir.
        """
        yon = 1 if yon > 0 else -1
        px = float(px)
        self._close(px, "TK: çizgi trendi döndü (maker)", timeframe,
                    reset_signal=False, maker=True)
        self._tk_kayip_muhur(
            float(candles[-1].open_time) if candles else 0.0)
        self.tk_hedef = yon
        self.tk_hedef_kaynak = "ÇİZGİ"
        self._open(LONG if yon > 0 else SHORT, px,
                   "TK: çizgi trendi (maker)", timeframe, candles,
                   maker=True)
        q = self.position
        if q is not None:
            if yon > 0:
                q.tk_tp = px * (1.0 + self.tk_tp) if self.tk_tp > 0 else 0.0
            else:
                q.tk_tp = px * (1.0 - self.tk_tp) if self.tk_tp > 0 else 0.0
            self._tk_stop_kur(q, px, candles)
        self.tk_pend_entry = None
        self.tk_pend_close = None
        return "TK: çizgi trendi döndü — ters pozisyon (maker)"

    def _tk_kayip_muhur(self, bar_t: float) -> None:
        """Son kapanan TK islemi zararliysa zarar muhru basar.

        PAPER_TK_PAUSE_BARS boyunca AYNI yonde yeni giris yapilmaz
        (chop azap degirmeni engeli). Karsi yon serbesttir: trend
        donusu yakalanabilir. Karli kapanis muhru temizler.
        """
        if not self.trades:
            return
        t = self.trades[-1]
        if float(getattr(t, "net_pnl", 0.0) or 0.0) < 0:
            self._tk_kayip_t = float(bar_t)
            self._tk_kayip_yon = 1 if t.side == LONG else -1
            # SEVIYE HAFIZASI: zarar edilen GIRIS seviyesi isaretlenir.
            self._tk_kayip_giris = float(getattr(t, "entry", 0.0) or 0.0)
            self._tk_kayip_giris_t = float(bar_t)
            # SERI FRENI: arka arkaya zarar sayaci.
            self._tk_seri = int(getattr(self, "_tk_seri", 0)) + 1
            if self._tk_seri >= max(1, int(self.tk_streak_n)):
                self._tk_seri_t = float(bar_t)
        else:
            # Kar muhru temizler: seviye hafizasi ve seri sifirlanir.
            self._tk_kayip_t = 0.0
            self._tk_kayip_yon = 0
            self._tk_kayip_giris = 0.0
            self._tk_kayip_giris_t = 0.0
            self._tk_seri = 0
            self._tk_seri_t = 0.0

    def _tk(self, price: float, candles: list, timeframe: str,
            bar_low: Optional[float], bar_high: Optional[float],
            signal: Optional[str]) -> Optional[str]:
        """TICK — yildiz-kararli tamamen-LIMIT long/short scalper.

        KULLANICI KURALI (2026-10-28):
          * yesil yildiz (AL/GÜÇLÜ AL)     -> LONG ac, yildiz
            degisene kadar kal
          * kirmizi yildiz (SAT/GÜÇLÜ SAT) -> SHORT ac, yolda kal
          * gri yildiz (NÖTR)              -> TERS pozisyona gec
          * ac/kapa LIMIT (maker)
          * GRAFIK CIZGI KESISIMI (EMA20/EMA50, kullanici kurali):
            kirmizi yesili yukari kestiginde SHORT kapanir LONG
            acilir; asagi kestiginde LONG kapanir SHORT acilir.
            Pozisyon trende ters dustuyse aninda cevrilir.
          * HER ac/kapadan sonra 1 DAKIKA bekle (PAPER_TK_AFTER_SEC):
            yeni acilis/kapanis engellenir; koruyucu SL yine calisir.

        SENKRON DÜZELTMESI (2026-10-28 canli teshis):
          * Pozisyon-yildiz esitligi her tikte kontrol edilir
            (mismatch-driven): sinyal olayi kacirilsa bile pozisyon
            son yildizla esitlenir. "Yesil yildizda pozisyon yok /
            ters pozisyon acilmis" tesadufu kapanir.
          * Canli tik modunda (bar_low=None) giris/kapanis ANINDA
            konur (limit seviyesi = anlik fiyat, maker); geriye-
            donuk testte bar modu dokunma dolumu korunur.
          * Yildiz degistiginde bekleyen bayat ARM dusurulur — eski
            yonun limiti ters pozisyon acamaz.
        """
        p = self.position
        bar_t = int(candles[-1].open_time) if candles else 0

        # GRAFIK CIZGI SIRASI (MA ribbon): +1 yukselis, -1 dusus, 0 notr.
        # Kapanan barlardan hesaplanir; yildiz hesabina DOKUNMAZ.
        # Ribbon aktifken HEDEF trende sabitlenir: yildiz yalnizca
        # zamanlama verir, yonu degistiremez (kullanici kurali).
        rib = self._tk_ribbon(candles)
        if tk2_rules.is_tk2_mode(self.mode):
            # TİK2: ribbon HEDEFİ sabitlemez; yön yalnızca kural
            # tablosundan gelir. Ribbon aşağıdaki kapılarda kullanılır.
            pass
        elif rib != 0 and self.tk_hedef != rib:
            self.tk_hedef = rib
            self.tk_hedef_kaynak = "ÇİZGİ"

        # ------------------------------------------------------------------
        # 0) YILDIZ KARARI — durum HER ZAMAN guncellenir (bekleme
        #    bittigi an pozisyon en guncel yildizla esitlenir).
        #    SABITLEME (PAPER_TK_CONFIRM_BARS): pozisyon degisikligi
        #    yalnizca son K kapali barin yildizlari AYNI yondeyse yapilir.
        #    Yildiz tarihi bar bazli tutulur (tık icerisinde yildiz
        #    zaten degismez; SETTLE ile motor kapali barin yildizini
        #    okur). Tek mumluk yildiz tohunlari aksiyon uretmez.
        # ------------------------------------------------------------------
        sig = str(signal or "").strip()
        if sig:
            self.tk_sig_son = sig
        kap_c = _kapali_mumlar(candles)
        kap_t = int(kap_c[-1].open_time) if kap_c else 0
        if kap_t and kap_t != self._tk_hist_bar:
            # yeni bar kapandi: davasi Onceki kapali yildiza gecir
            self._tk_hist_bar2 = self._tk_hist_bar
            self._tk_hist_y2 = self._tk_hist_y1
            self._tk_hist_bar = kap_t
            self._tk_hist_y1 = sig
        elif sig and sig != self._tk_hist_y1:
            self._tk_hist_y1 = sig     # ayni bar taze okuma (emniyet)
        yeni = self._tk_yon(sig)
        onceki = self._tk_yon(self._tk_hist_y2)
        # MUM Yonu: sabitlenmis yildizin mumu; yesil yildiz kirmizi mum
        # uzerinde veya tersi celiskili gorseldir.
        kap_mum = kap_c[-1] if kap_c else None
        yukselen = bool(kap_mum is not None and
                        getattr(kap_mum, "close", kap_mum.open) >= kap_mum.open)
        if tk2_rules.is_tk2_mode(self.mode):
            # TİK2 KARARI (2026-11-11): AL=LONG, SAT=SHORT,
            # AL-KAPAT=açık LONG'u kapat, SAT-KAPAT=açık SHORT'u kapat,
            # NÖTR=pozisyonu kapat. Mod varyantı (tk2/tk2_long/tk2_short)
            # servis serisinde filtrelenmiştir.
            self._tk2_karar()
        elif rib == 0 and yeni is not None and yeni != self.tk_hedef:
            if sig == "NÖTR":
                # GRI YILDIZ (kullanici kurali): gri, onceki pozisyonun
                # TERSINE cevirir — yalnizca ACIK pozisyon iken ve
                # gri yildiz SABITLENMIS ise (onceki kapali barin
                # yildizi da gri: 2 gri bar). Pozisyon yokken gri tek
                # basina islem yapmaz (kirmizi/yesil yildiz bekler;
                # "kirmizi ve yesil yildiz olmadan ac/kapa yok").
                # Ayni gri dizisi yalnizca BIR kez cevirir (kaynak
                # NÖTR ise tekrar sallanma yasak).
                if (self.tk_confirm > 1 and
                        self._tk_hist_y2 != "NÖTR") or \
                        p is None or \
                        self.tk_hedef_kaynak == "NÖTR":
                    pass
                else:
                    self.tk_hedef = yeni
                    self.tk_hedef_kaynak = "NÖTR"
            elif self.tk_confirm > 1 and self.tk_hedef != 0 and \
                    onceki != yeni:
                # SABITLEME: yeni yon yalnizca SON kapali barda gorundu;
                # bir onceki kapali bar ayni yonde DEGIL — yildiz
                # oturmus degil, pozisyon dokunulmaz.
                pass
            elif yeni != 0 and not (
                    (yeni > 0 and yukselen) or
                    (yeni < 0 and not yukselen)):
                # MUM-YILDIZ UYUSMASI (kullanici kurali): yesil yildiz
                # kirmizi mumun uzerinde cikti (veya tersi) — celiskili
                # durumda pozisyon degistirmeden bekle; mum uzasana
                # kadar yildiz ile mum AYNI yone dönmeli.
                pass
            else:
                self.tk_hedef = yeni
                self.tk_hedef_kaynak = sig

        # --- 1 dk bekleme: son ac/kapa (giris, flip kapanis, stop)
        # sonrasindaki sure; sure dolana kadar yeni acilis/kapanis yok.
        son_islem = float(getattr(self, "_tk_son_islem_t", 0.0) or 0.0)
        bekle = son_islem > 0 and \
            (float(bar_t) - son_islem) < float(self.tk_after_ms)

        # GRAFIK CIZGI SIRASI (MA ribbon): +1 yukselis, -1 dusus, 0 notr.
        # Kapanan barlardan hesaplanir; yildiz hesabina dokunmaz.
        rib = self._tk_ribbon(candles)

        hedef_yani = LONG if self.tk_hedef > 0 else SHORT
        esit = bool(p is not None and self.tk_hedef != 0 and
                    p.side == hedef_yani)

        # ------------------------------------------------------------------
        # 1) ACIK POZISYON: TP klip / BE klip / SL stop + yildiz flip
        # ------------------------------------------------------------------
        if p is not None:
            tp = getattr(p, "tk_tp", 0.0)
            stop = getattr(p, "tk_stop", 0.0)
            acilis = float(candles[-1].open) if candles else price

            # --- KAR BANKASI (cuzdana yazim) — kullanici kurali
            # (2026-10-28 duzeltme): acik pozisyonun PARA cinsinden
            # kari bakiyenin PAPER_TK_BANK_PCT kadrini (bakiye 1000$
            # ise +25$; yanlis anlamilan fiyat-% degil) gectiginde
            # pozisyon KAPANIR ve kazanc cuzdana yazilir. Cikis LIMIT
            # (maker): resting emir seviyeye DOKUNDUKCA/gectikce
            # dolar — taker ucret yok. KULLANICI KURALI (2026-10-28):
            # banka kapanisi da 1 dk bekleme muhrunu BASAR — kazanc
            # yazildiktan sonra kisa gozlem suresi.
            kb = float(getattr(self, "tk_bank_pct", 0.035) or 0.0)
            # TİK2 SABİT DOLAR BANKASI (2026-11-11 kullanıcı kuralı):
            # açık pozisyonun DOLAR kârı eşiğe ulaşınca kapat, kazancı
            # cüzdana yaz. İki yönde de geçerli; arayüzden ayarlanır.
            t2b = float(getattr(self, "tk2_bank_usd", 0.0) or 0.0) \
                if tk2_rules.is_tk2_mode(self.mode) else 0.0
            banka_aktif = (t2b > 0) if tk2_rules.is_tk2_mode(self.mode) \
                else (kb > 0)
            if banka_aktif and p.qty > 0:
                if t2b > 0:
                    # Sabit dolar eşiği: bakiye yüzdesi ve R:R tabanı
                    # UYGULANMAZ (kullanıcı doğrudan dolar belirledi).
                    esik = t2b
                    banka_neden = "TK2: sabit kâr bankası (maker)"
                else:
                    # STOP MESAFESI TABANLI R:R (canli duzeltme 2026-10-31):
                    # yalnizca bakiye yuzdesi kullanilirsa (orn. 670$*%2,5
                    # = 16,75$) hedef, stop mesafesiyle (~%0,3 notional)
                    # ayni kaliyordu -> kazanc/kayip ~1:1 + komisyon.
                    # Esik = max(bakiye*BANK_PCT, stop_riski*BANK_RR).
                    esik = self.balance * kb      # para cinsinden esik
                    stp = float(getattr(p, "tk_stop", 0.0) or 0.0)
                    rr = float(getattr(self, "tk_bank_rr", 0.0) or 0.0)
                    if rr > 0 and stp > 0:
                        risk_money = abs(p.entry - stp) * p.qty
                        esik = max(esik, risk_money * rr)
                    banka_neden = "TK: kâr bankası (maker)"
                if p.side == LONG:
                    seviye = p.entry + esik / p.qty
                    vurdu = (bar_high is not None and
                             bar_high >= seviye) or price >= seviye
                else:
                    seviye = p.entry - esik / p.qty
                    vurdu = (bar_low is not None and
                             bar_low <= seviye) or price <= seviye
                if vurdu:
                    self._close(seviye, banka_neden,
                                timeframe, maker=True)
                    self._tk_kayip_muhur(bar_t)
                    self.tk_pend_entry = None
                    self.tk_pend_close = None
                    # KULLANICI KURALI (2026-10-28): banka kapanisi da
                    # 1 dk beklemeye girer — diger pozisyonun hareketi
                    # gozlemlenir.
                    self._tk_son_islem_t = float(bar_t)
                    return (f"TK: kâr bankası +{esik:.2f}$ cüzdana "
                            f"yazıldı (maker)")

            # --- TP: resting limit (maker) ---
            if tp > 0:
                if p.side == LONG:
                    if bar_low is not None and bar_high is not None:
                        if bar_low <= tp <= bar_high:
                            self._close(tp, "tk hedefe ulaşıldı",
                                        timeframe, maker=True)
                            self._tk_kayip_muhur(bar_t)
                            return "TICK: hedef klip (maker)"
                        elif price >= tp:
                            # Resting-limit pass: fiyat TP'yi gecti
                            # (gap/momentum) — resting emir kitabin
                            # tepesinde kalir ve market emri onu
                            # supurur -> maker dolumu (honest).
                            self._close(tp, "tk hedefe ulaşıldı",
                                        timeframe, maker=True)
                            self._tk_kayip_muhur(bar_t)
                            return "TICK: hedef klip (maker)"
                    elif price >= tp:                      # canli tik
                        self._close(price, "tk hedefe ulaşıldı",
                                    timeframe, maker=True)
                        return "TICK: hedef klip (maker)"
                else:
                    if bar_high is not None and bar_low is not None:
                        if bar_low <= tp <= bar_high:
                            self._close(tp, "tk hedefe ulaşıldı",
                                        timeframe, maker=True)
                            self._tk_kayip_muhur(bar_t)
                            return "TICK: hedef klip (maker)"
                        elif price <= tp:
                            # Resting-limit pass (SHORT: fiyat TP
                            # altina gecti) — maker dolumu (honest).
                            self._close(tp, "tk hedefe ulaşıldı",
                                        timeframe, maker=True)
                            self._tk_kayip_muhur(bar_t)
                            return "TICK: hedef klip (maker)"
                    elif price <= tp:
                        self._close(price, "tk hedefe ulaşıldı",
                                    timeframe, maker=True)
                        return "TICK: hedef klip (maker)"
            # --- BE kogusu (tk_be): TP'ye yakinlaSINCA stop girise ---
            # Fayda trig kadar TP mesafesine ulastiysa resting limit
            # girise ceker; horizontal bar-dolum oLcAGI kalir (maker).
            if self.tk_be and tp > 0:
                # acilis+cikis maker ucredi + opcional yarim-kar kilidi:
                # trig kadar ilerledikten sonra geri donen dalgadan
                # en az (buf) kadar kari tasiyan cikis.
                buf = self.maker_rate * 2.0 + \
                    float(getattr(self, "tk_be_lock", 0.0)) * self.tk_tp
                trig_f = getattr(self, "tk_be_trig", 0.5)
                if p.side == LONG:
                    be_px = p.entry * (1.0 + buf)
                    trig_px = p.entry * (1.0 + trig_f * self.tk_tp)
                    if bar_high is not None and bar_low is not None:
                        if getattr(p, "tk_be_armed", False) and \
                                bar_low <= be_px <= bar_high:
                            self._close(be_px, "tk başabaş klip",
                                        timeframe, maker=True)
                            self._tk_kayip_muhur(bar_t)
                            return "TICK: başabaş klip (maker)"
                        if bar_high >= trig_px:
                            p.tk_be_armed = True
                    elif bar_high is None:          # canli tik
                        if not getattr(p, "tk_be_armed", False):
                            if price >= trig_px:
                                p.tk_be_armed = True
                        elif price <= be_px:
                            self._close(price, "tk başabaş klip",
                                        timeframe)
                            self._tk_kayip_muhur(bar_t)
                            return "TICK: başabaş klip (market)"
                else:
                    be_px = p.entry * (1.0 - buf)
                    trig_px = p.entry * (1.0 - trig_f * self.tk_tp)
                    if bar_high is not None and bar_low is not None:
                        if getattr(p, "tk_be_armed", False) and \
                                bar_low <= be_px <= bar_high:
                            self._close(be_px, "tk başabaş klip",
                                        timeframe, maker=True)
                            self._tk_kayip_muhur(bar_t)
                            return "TICK: başabaş klip (maker)"
                        if bar_low <= trig_px:
                            p.tk_be_armed = True
                    elif bar_high is None:          # canli tik
                        if not getattr(p, "tk_be_armed", False):
                            if price <= trig_px:
                                p.tk_be_armed = True
                        elif price >= be_px:
                            self._close(price, "tk başabaş klip",
                                        timeframe)
                            self._tk_kayip_muhur(bar_t)
                            return "TICK: başabaş klip (market)"

            # --- RISK-TABANLI BE (kâr koruma klip) ---
            # Acik kar, stop mesafesinin tk_be_risk katina ulastiysa
            # stop girise (komisyon dahil) cekilir; chop'ta "once
            # +X sonra geri donus" tipi tam-kayip islemler ~0'a iner.
            # (eski tk_be klip TP-mesafe tabanliydi; bu klip risk
            # mesafesi tabanlidir — TP kapaliyken de calisir.)
            btrig = float(getattr(self, "tk_be_risk", 0.0) or 0.0)
            rd = float(getattr(p, "tk_risk_d", 0.0) or 0.0)
            be_risk_just_armed = False
            if btrig > 0 and rd > 0 and \
                    not getattr(p, "tk_be_armed", False):
                bufer = self.maker_rate * 2.0
                if p.side == LONG:
                    be_px = p.entry * (1.0 + bufer)
                    karsilan = float(price) - p.entry
                    if bar_high is not None:
                        karsilan = max(karsilan, bar_high - p.entry)
                    if karsilan >= btrig * rd:
                        p.tk_stop = max(float(stop), be_px)
                        stop = float(p.tk_stop)
                        p.tk_be_armed = True
                        be_risk_just_armed = True
                else:
                    be_px = p.entry * (1.0 - bufer)
                    karsilan = p.entry - float(price)
                    if bar_low is not None:
                        karsilan = max(karsilan, p.entry - bar_low)
                    if karsilan >= btrig * rd:
                        p.tk_stop = min(float(stop), be_px)
                        stop = float(p.tk_stop)
                        p.tk_be_armed = True
                        be_risk_just_armed = True

            # --- ZAMAN STOPU: sonuca baglilik ---
            # Islem tk_time_bars bar boyunca banka hedefine ya da BE
            # tabancasina tapinmadiysa pozisyon market ile kapanir:
            # chop'ta pozisyon tutmak drift kaybidir.
            tsb = int(getattr(self, "tk_time_bars", 0) or 0)
            if tsb > 0 and float(getattr(p, "opened_at", 0.0) or 0.0) > 0 \
                    and float(bar_t) - float(p.opened_at) >= \
                    tsb * 60000.0:
                self._close(price, "TK: zaman stopu (market)", timeframe)
                self._tk_kayip_muhur(bar_t)
                self._tk_son_islem_t = float(bar_t)
                return "TK: zaman stopu (market)"

            # --- SL: stop-market (taker) ---
            # BE bu cagrida KONULDUYSA yeni stop bir SONRAKI bardan
            # gecerlidir (ayni bar icinde konan BE, barin acilisina
            # geriye-donuk olarak vurulamaz — honest dolum).
            if stop > 0 and not be_risk_just_armed:
                if p.side == LONG:
                    if acilis <= stop:
                        self._close(acilis, "tk stop", timeframe)
                        self._tk_kayip_t = float(
                            candles[-1].open_time) if candles else 0.0
                        self._tk_son_islem_t = float(bar_t)
                        if not bekle:
                            self._tk_sar_ac(acilis, timeframe, candles)
                        self._tk_kayip_muhur(bar_t)
                        return f"TICK: stop ({_px(acilis)})"
                    if bar_low is not None and bar_low <= stop:
                        self._close(stop, "tk stop", timeframe)
                        self._tk_kayip_t = float(
                            candles[-1].open_time) if candles else 0.0
                        self._tk_son_islem_t = float(bar_t)
                        if not bekle:
                            self._tk_sar_ac(stop, timeframe, candles)
                        self._tk_kayip_muhur(bar_t)
                        return f"TICK: stop ({_px(stop)})"
                    if bar_low is None and price <= stop:
                        # Canli tik (bar araligi yok): tick stopu asti.
                        self._close(price, "tk stop", timeframe)
                        self._tk_son_islem_t = float(bar_t)
                        self.tk_pend_close = None
                        if not bekle:
                            self._tk_sar_ac(price, timeframe, candles)
                        self._tk_kayip_muhur(bar_t)
                        return f"TICK: stop ({_px(price)})"
                else:
                    if acilis >= stop:
                        self._close(acilis, "tk stop", timeframe)
                        self._tk_kayip_t = float(
                            candles[-1].open_time) if candles else 0.0
                        self._tk_son_islem_t = float(bar_t)
                        if not bekle:
                            self._tk_sar_ac(acilis, timeframe, candles)
                        self._tk_kayip_muhur(bar_t)
                        return f"TICK: stop ({_px(acilis)})"
                    if bar_high is not None and bar_high >= stop:
                        self._close(stop, "tk stop", timeframe)
                        self._tk_kayip_t = float(
                            candles[-1].open_time) if candles else 0.0
                        self._tk_son_islem_t = float(bar_t)
                        if not bekle:
                            self._tk_sar_ac(stop, timeframe, candles)
                        self._tk_kayip_muhur(bar_t)
                        return f"TICK: stop ({_px(stop)})"
                    if bar_high is None and price >= stop:
                        self._close(price, "tk stop", timeframe)
                        self._tk_son_islem_t = float(bar_t)
                        self.tk_pend_close = None
                        if not bekle:
                            self._tk_sar_ac(price, timeframe, candles)
                        self._tk_kayip_muhur(bar_t)
                        return f"TICK: stop ({_px(price)})"

            # --- GRAFIK CIZGI SIRASI (MA ribbon) — kullanici kurali
            # (2026-10-29): yukselis diziliminde (EMA20>EMA50>EMA200)
            # "hep long modunda tut", dusus diziliminde short. Pozisyon
            # trende ters dustuyse yildiz ne derse desin ANINDA trend
            # yonune cevrilir — dususte short yakalanir, yukseliste
            # long korunur. 1 dk bekleme bu cevirmeyi de kapsar.
            if self.tk_ribbon_flip and \
                    not tk2_rules.is_tk2_mode(self.mode) and \
                    rib != 0 and not bekle:
                istenen = LONG if rib > 0 else SHORT
                if p.side != istenen:
                    # Karar KAPANMIS barin kapanisinda verilir; dolum
                    # ayni fiyattan (maker) — acilis fiyatindan girmek
                    # geriye-donuk testte ileri-bakis olurdu.
                    msg = self._tk_rib_flip(float(price), timeframe,
                                            candles, rib)
                    self._tk_son_islem_t = float(bar_t)
                    return msg

            # --- YILDIZ FLIP (mismatch-driven): pozisyon yonu
            # yildizla uyusmuyorsa kapan. Canli tik: ANINDA (maker);
            # bar modu: ARM + dokunma dolum (dürüst olcum).
            # TİK2'ye ozel: hedef 0'a (TİK2-GRI-KAPA / YESIL-KAPA)
            # dustugunde de pozisyon kapanir — TİK2'de kapanislarda
            # otomatik ters giro yoktu, aksiyon yalnizca KAPANISTIR.
            # TİK2 MINIMUM TUTMA (2026-11-07): sinyal ters dondu diye
            # pozisyonu ilk barda kapatma. Stop/banka cikislari bu
            # kapidan ETKILENMEZ (yukarida aninda calisir).
            t2_hold = bool(tk2_rules.is_tk2_mode(self.mode) and
                           int(getattr(self, "_tk2_min_hold", 0) or 0) > 0
                           and self._bars_held < int(self._tk2_min_hold))
            t2_kapan = tk2_rules.is_tk2_mode(self.mode) and \
                self.tk_hedef == 0 and not t2_hold
            if ((not esit and self.tk_hedef != 0 and not t2_hold)
                    or t2_kapan):
                if bar_high is not None:
                    if self.tk_pend_close is None and not bekle:
                        self.tk_pend_close = price
                        self.tk_pend_bar = bar_t
                elif not bekle:          # canli tik: aninda kapan
                    self._close(price, "TK: yıldız flip kapanış (maker)",
                                timeframe, reset_signal=False, maker=True)
                    self.tk_pend_close = None
                    self.tk_pend_entry = None
                    self._tk_son_islem_t = float(bar_t)
                    self._tk_kayip_muhur(bar_t)
                    return "TK: yıldız flip kapanış (maker)"
            if self.tk_pend_close is not None and not bekle:
                if esit:
                    # Whipsaw: yildiz kote geri dondu ve pozisyon yine
                    # yildizla esit — kapatirma emri IPITAL (bayat
                    # kapanis ayni-yon pozisyonu ucretle saga sola
                    # acamaz; eski kodda da bu iptal vardi).
                    self.tk_pend_close = None
                    return None               # pozisyon yasar
                elif bar_high is None:          # canli tik: aninda kapan
                    self._close(price, "TK: yıldız flip kapanış (maker)",
                                timeframe, reset_signal=False, maker=True)
                    self.tk_pend_close = None
                    self.tk_pend_entry = None
                    self._tk_son_islem_t = float(bar_t)
                    self._tk_kayip_muhur(bar_t)
                    return "TK: yıldız flip kapanış (maker)"
                Lc = self.tk_pend_close
                acilis_c = float(candles[-1].open)
                if p.side == LONG:      # kapan = SELL limit ust seviye
                    doldu = bool(bar_low is not None and bar_high is not None
                                 and acilis_c <= Lc and bar_high >= Lc)
                else:                   # kapan = BUY limit alt seviye
                    doldu = bool(bar_low is not None and bar_high is not None
                                 and acilis_c >= Lc and bar_low <= Lc)
                if doldu:
                    self._close(Lc, "TK: yıldız flip kapanış (maker)",
                                timeframe, reset_signal=False, maker=True)
                    self.tk_pend_close = None
                    # TİK2 kapanislarda hedef 0'dır — otomatik ters
                    # giris ARM'lenmez (0 yon icin ARM kurulamaz).
                    if self.tk_hedef != 0:
                        self.tk_pend_entry = (self.tk_hedef, Lc)
                    self.tk_pend_bar = bar_t
                    self._tk_son_islem_t = float(bar_t)
                    self._tk_kayip_muhur(bar_t)
                    return "TK: yıldız flip kapanış (maker)"
                if bar_t != self.tk_pend_bar:
                    self.tk_pend_close = price     # yeni barda fiyata
                    self.tk_pend_bar = bar_t
            # pozisyon yasar: diger kontrol yok (tk bundan ibaret)
            return None

        # ------------------------------------------------------------------
        # 2) POZISYON YOK: yildiza giris — canli tik ANINDA, bar modu ARM
        # ------------------------------------------------------------------
        self.tk_pend_close = None            # kapanacak pozisyon yok
        if len(candles) < 10 or self.tk_hedef == 0 or bekle:
            # Beklemede ARM dus: bekleme bitince TAZE fiyattan konur
            # (bayat limit ile ters yon/uzak dolum engeli).
            self.tk_pend_entry = None
            return None
        yon = self.tk_hedef

        # ZARAR SONRASI BEKLEME (canli duzeltme 2026-10-31): son TK
        # kapanisi zararla olduysa PAPER_TK_PAUSE_BARS bar boyunca AYNI
        # yonde yeni giris yok (chop'ta ust uste stop yemeyi keser).
        # Karsi yon serbesttir: trend donusu kacirilmaz.
        if self.tk_pause_bars > 0 and self._tk_kayip_t > 0 and \
                yon == self._tk_kayip_yon:
            fark = float(bar_t) - float(self._tk_kayip_t)
            if 0 <= fark < self.tk_pause_bars * 60000:
                self.tk_pend_entry = None
                return None

        # SERI FRENI (2026-10-31, canli ENA deseni): arka arkaya N zarar
        # -> TUM yonlerde K bar yeni giris yok. Uc kayip ust uste gelince
        # rejim bozulmustur; ayni bantta islem acmak kayiplari cogaltir.
        if self.tk_streak_n > 0 and self._tk_seri_t > 0:
            fark = float(bar_t) - float(self._tk_seri_t)
            if 0 <= fark < self.tk_streak_bars * 60000:
                self.tk_pend_entry = None
                return None
            # Fren doldu: temiz sayfa (aksi halde seri kalici yasak olur).
            self._tk_seri = 0
            self._tk_seri_t = 0.0

        # SEVIYE HAFIZASI: son zararli islemin GIRIS seviyesine yakin
        # AYNI yonde tekrar giris yok — ayni duvara ust uste kafa atma
        # (ENA: LONG 0,1945/0,1944/0,1946 -> uc kez stop).
        if self.tk_level_ban > 0 and self._tk_kayip_giris > 0 and \
                self._tk_kayip_giris_t > 0 and yon == self._tk_kayip_yon:
            fark = float(bar_t) - float(self._tk_kayip_giris_t)
            if 0 <= fark < self.tk_level_bars * 60000 and \
                    abs(float(price) - self._tk_kayip_giris) / \
                    self._tk_kayip_giris < self.tk_level_ban:
                self.tk_pend_entry = None
                return None

        # CIZGI SIRASI KAPISI (kullanici kurali): dizilim yukari iken
        # SHORT, asagi iken LONG giris yok — trend yonunde kalinir.
        # Yildiz ters yonde kalsa bile trende karsi pozisyon acilmaz.
        # TİK2 ISTISNASI (2026-11-06): TİK2'de TEK karar kaynagi kullanici
        # kural listesidir; ek trend filtreleri kural sinyalini kesemez.
        if not tk2_rules.is_tk2_mode(self.mode) and rib != 0 and \
                (yon > 0) != (rib > 0):
            self.tk_pend_entry = None
            return None

        # TREND ZORUNLULUGU (chop filtresi, 2026-10-31): rib==0 ise
        # (EMA'lar ayrismamis / olu bant) yildiz tek basina giris
        # acamaz. Canli desen: yatay bantta girisler donus tepelerine
        # denk geliyordu; trend yoksa beklemek kayiptan iyidir.
        # TİK2: ayni istisna (karar kural listesinden gelir).
        if not tk2_rules.is_tk2_mode(self.mode) and \
                getattr(self, "tk_require_trend", False) and rib == 0:
            self.tk_pend_entry = None
            return None

        # TREND EGIMI (2026-10-31): "trend var" demek icin EMA20 sadece
        # dogru tarafta degil, KAYIYOR da olmali. Yatay bantta EMA20
        # egimi ~0 iken yildiz girisleri duvara carpar (ENA deseni).
        if self.tk_trend_slope > 0:
            cc = _kapali_mumlar(candles)
            cl = [float(x.close) for x in cc]
            sb = max(1, int(self.tk_slope_bars))
            e_now = _ema_last(cl, 20)
            e_old = _ema_last(cl[:-sb], 20) \
                if len(cl) > 20 + sb else None
            if e_now is not None and e_old is not None and price > 0:
                slp = (e_now - e_old) / float(price)
                if (yon > 0 and slp < self.tk_trend_slope) or \
                        (yon < 0 and slp > -self.tk_trend_slope):
                    self.tk_pend_entry = None
                    return None

        # TAZE YILDIZ-HDEF UYUMU (pozisyon-yok girisleri): kirmizi/
        # yesil yildiz hedef ile ayni yonde DEGILSE giris YOK — hedef
        # ya confirm (2-bar sabitleme) ya da mum-yildiz uyusmazligi
        # bekliyor demektir (kullanici kurali: sabitlenmeyen yildizla
        # islem acilmaz). TİK2: karar zaten kural serisinden gelir ve
        # hedef dogrudan o seriden kurulur — ek kapi gerekmez.
        if not tk2_rules.is_tk2_mode(self.mode):
            if sig == "NÖTR":
                if self.tk_hedef_kaynak != "NÖTR":
                    self.tk_pend_entry = None
                    return None
            elif yeni is not None and yeni != self.tk_hedef:
                self.tk_pend_entry = None
                return None

            # MUM YONU (kullanici kurali: "kirmizi mum atarken long
            # acmak cok mantiksiz"): giris yonu ile KAPALI bar ayni
            # yonde olmali. Istisna: NÖTR kaynakli TERS giris.
            if (yon > 0 and not yukselen) or (yon < 0 and yukselen):
                if not (sig == "NÖTR" and
                        self.tk_hedef_kaynak == "NÖTR"):
                    self.tk_pend_entry = None
                    return None

        # Yildiz degistiyse bekleyen eski-yon ARM gecersiz (ters acilma).
        if self.tk_pend_entry is not None and self.tk_pend_entry[0] != yon:
            self.tk_pend_entry = None

        if bar_low is None or bar_high is None:
            # CANLI TIK.
            # tk_entry_offset == 0: ANINDA giris (eski davranis).
            # >0: yildiz yonunde offset kadar OTEDE stop-tetik bekle
            #     (tukenmis donus tepelerine giris elenir).
            # <0: yildiz yonunun TERSINE offset kadar geride limit
            #     koy (pullback: ayni sinyal, daha iyi fiyat).
            # Tetik ayni sinyal boyunca sabit kalir (kovalama yok).
            off = float(getattr(self, "tk_entry_offset", 0.0))
            off = max(-0.5, min(0.5, off))
            gir = float(price)
            if off != 0:
                if self.tk_pend_entry is None or \
                        self.tk_pend_entry[0] != yon:
                    trig = price * (1.0 + off) if yon > 0 \
                        else price * (1.0 - off)
                    self.tk_pend_entry = (yon, trig)
                    self.tk_pend_bar = bar_t
                    return None
                yon2, L = self.tk_pend_entry
                if off > 0:      # breakout (momentum) tetigi
                    vurdu = (price >= L) if yon2 > 0 else (price <= L)
                else:            # pullback (daha iyi fiyat) limiti
                    vurdu = (price <= L) if yon2 > 0 else (price >= L)
                if not vurdu:
                    return None
                gir = float(L)                 # tetikten dolum
            self._open(LONG if yon > 0 else SHORT, gir,
                       "TK: yıldız limit (maker)",
                       timeframe, candles, maker=True)
            q = self.position
            if q is not None:
                # TP kapaliysa (tk_tp<=0) attr SIFIR kalmali:
                # tp=entry yazilirsa TP giris fiyatina ceker ve
                # pozisyon komisyona kaybeder (olcum 2026-10-28).
                if yon > 0:
                    q.tk_tp = gir * (1.0 + self.tk_tp) \
                        if self.tk_tp > 0 else 0.0
                else:
                    q.tk_tp = gir * (1.0 - self.tk_tp) \
                        if self.tk_tp > 0 else 0.0
                self._tk_stop_kur(q, gir, candles)
            self.tk_pend_entry = None
            self._tk_son_islem_t = float(bar_t)
            return "TK: yıldız limit doldu (maker)"

        # --- BAR MODU (geriye-donuk test): beklemedeki limitin dolumu
        # (dostum: dokunma dolum). offset>0 STOP-TETIK (breakout),
        # offset<0 LIMIT-TETIK (pullback: daha iyi fiyattan giris),
        # offset==0 aninda giris.
        acilis = float(candles[-1].open)
        off = float(getattr(self, "tk_entry_offset", 0.0))
        off = max(-0.5, min(0.5, off))
        if self.tk_pend_entry is not None:
            yon2, L = self.tk_pend_entry
            if off > 0:                     # STOP (breakout) tetigi
                if yon2 > 0:
                    doldu = bool(bar_high is not None and bar_high >= L)
                    fill = max(acilis, L)
                else:
                    doldu = bool(bar_low is not None and bar_low <= L)
                    fill = min(acilis, L)
            elif off < 0:                   # LIMIT (pullback)
                if yon2 > 0:
                    doldu = bool(bar_low is not None and
                                 acilis >= L and bar_low <= L)
                else:
                    doldu = bool(bar_high is not None and
                                 acilis <= L and bar_high >= L)
                fill = L
            elif yon2 > 0:
                doldu = bool(bar_low is not None and
                             acilis >= L and bar_low <= L)
                fill = L
            else:
                doldu = bool(bar_high is not None and
                             acilis <= L and bar_high >= L)
                fill = L
            if doldu:
                self._open(LONG if yon2 > 0 else SHORT, fill,
                           "TK: yıldız limit (maker)",
                           timeframe, candles, maker=True)
                q = self.position
                if q is not None:
                    if yon2 > 0:
                        q.tk_tp = fill * (1.0 + self.tk_tp) \
                            if self.tk_tp > 0 else 0.0
                    else:
                        q.tk_tp = fill * (1.0 - self.tk_tp) \
                            if self.tk_tp > 0 else 0.0
                    self._tk_stop_kur(q, fill, candles)
                self.tk_pend_entry = None
                self._tk_son_islem_t = float(bar_t)
                return "TK: yıldız limit doldu (maker)"
            # Dolum yoksa yalnizca offset==0 (aninda giris) modunda
            # limit yeni barda fiyata tasinir; dolum yine dokunma
            # anindadir. STOP (offset>0) ve PULLBACK (offset<0)
            # tetikleri SABIT kalir — kovalama yok. Pullback limiti
            # fiyatla birlikte asagi/yukari kaydirilirsa "dusen bicagi
            # yakalama" olur ve girisler yine donus tepelerine denk
            # gelir (canli desen, 2026-10-31).
            if off == 0 and bar_t != self.tk_pend_bar:
                self.tk_pend_entry = (yon2, price)
                self.tk_pend_bar = bar_t
            return None

        # --- ARM: yildiz anindaki fiyata pasif limit / stop-tetik kon ---
        arm = price * (1.0 + off) if yon > 0 else price * (1.0 - off)
        self.tk_pend_entry = (yon, arm)
        self.tk_pend_bar = bar_t
        return None

    def _partial_close(self, qty: float, price: float, reason: str,
                       timeframe: str, maker: bool = True) -> bool:
        """Pozisyonun bir DILIMINI kapatir; kalan pozisyon devam eder.

        NOT (2026-11-14): ALGO-GRAF kâr bankası artık bu yolu KULLANMIYOR
        (banka = tam kapanış + aynı ana para × kaldıraç notional ile
        yeniden giriş). Fonksiyon eski davranışa ihtiyaç duyan araçlar
        için korunmuştur: qty / teminat / notional oransal azalır, GIRIS
        ve STOP değişmez. `trades` listesine yazılmaz.
        """
        p = self.position
        if p is None or qty <= 0 or price <= 0:
            return False
        qty = min(float(qty), p.qty)
        if qty <= 0:
            return False
        if qty >= p.qty - 1e-12:
            self._close(price, reason, timeframe, maker=maker)
            return True

        frac = qty / p.qty
        notional_close = qty * price
        fc_rate = self.maker_rate if maker else self.fee_rate
        fee_close = notional_close * fc_rate
        gross = ((price - p.entry) * qty if p.side == LONG
                 else (p.entry - price) * qty)
        fee_open_share = p.fee_open * frac
        net = gross - fee_open_share - fee_close

        self.balance += gross - fee_close
        self.gross_pnl += gross
        self.commission_paid += fee_close
        self.banked_profit += max(0.0, gross - fee_close)

        p.qty -= qty
        p.margin *= (1.0 - frac)
        p.notional *= (1.0 - frac)
        p.fee_open -= fee_open_share

        self._emit("trade",
                   f"{p.side} kısmi kâr bankası @ {_px(price)} · "
                   f"{qty:.8f} adet ({notional_close:,.2f}$) satıldı · "
                   f"net {net:+,.2f} · kalan {p.qty:.8f} adet · "
                   f"{reason}")
        return True

    def _close(self, price: float, reason: str, timeframe: str,
               reset_signal: bool = True, maker: bool = False) -> None:
        p = self.position
        if p is None:
            return
        notional_close = p.qty * price
        # Cikis komisyonu ayrisma: LIMIT dolumlu cikislar (basabas klip
        # dokunmasi / kâr kilidi / kâr bankasi) resting emirdir -> maker
        # ucreti; NÖTR-flip / stop / likidasyon MARKET'tir -> taker.
        fc_rate = self.maker_rate if maker else self.fee_rate
        fee_close = notional_close * fc_rate
        gross = (price - p.entry) * p.qty if p.side == LONG \
            else (p.entry - price) * p.qty
        net = gross - p.fee_open - fee_close

        self.balance += gross - fee_close
        self.gross_pnl += gross
        self.commission_paid += fee_close
        if net >= 0:
            self.wins += 1
        else:
            self.losses += 1

        trade = Trade(
            side=p.side, entry=p.entry, exit=price, qty=p.qty, margin=p.margin,
            gross_pnl=gross, fee_open=p.fee_open, fee_close=fee_close,
            net_pnl=net, opened_at=p.opened_at, closed_at=time.time(),
            timeframe=timeframe, reason=p.reason, exit_reason=reason,
            symbol=self.symbol,
        )
        self.trades.append(trade)
        self._log_trade_csv(trade)
        self.position = None
        # Pozisyon kapandiysa HULL onay bekleyen bayraklar gecersizdir.
        self._short_hull_al_pending = False
        self._long_hull_sat_pending = False

        # TK modu disinda: zarar sonrasi 8-bar giris engeli + zarar-yonu
        # ARM'i. TK'da bu engel canlida "yesil yildizda pozisyon acilmama"
        # yapti (4/4 kayip oturumunda her zarardan sonra 8 dk aylik);
        # TK kendi 60-sn bekleme kurallini kullaniyor (tk_after_ms).
        if self.corr_on and self.mode != "tk" and \
                not tk2_rules.is_tk2_mode(self.mode) and net < 0:
            if self.corr_pause_bars > 0:
                self._corr_until = self._bars_held + int(self.corr_pause_bars)
            if self.corr_arm_on:
                # ARM: pause_bars=0 olsa bile zarar yonu isaretlenir.
                self._corr_arm = p.side

        # SONRAKI SİNYALİN AYNI OLABİLMESİ İÇİN SIFIRLA.
        #
        # KULLANICI BUGÜN BUNU RAPORLADI:
        #   "NÖTR durumuna geçtikten sonra hareketli ortalamalar SAT
        #    emri verdiyse shorta girmesi lazım, ama hiçbir işlem
        #    yapmadı."
        #
        # KÖK NEDEN: sinyal değişimine göre işlem açılıyor
        # (`signal == self.last_signal` → dokunma). Pozisyon hedef/
        # likidasyon ile kapandığında last_signal ESKI sinyalde kalıyordu.
        # Aynı yönde yeni bir sinyal geldiğinde "değişiklik yok" sanılıp
        # yok sayılıyordu → sistem sessizce işlem açmıyordu.
        #
        # Kapatma her seferinde son sinyali temizler: aynı yönde yeni bir
        # sinyal geldiğinde yeniden pozisyon açılabilir.
        #
        # ISTISNA: STOP ve LİKİDASYON kapanışlarında sinyal TEMİZLENMEZ.
        # Çünkü sinyal değişmedi — sadece pozisyon kapandı. Temizlenirse
        # aynı sinyal bir sonraki tick'te (veya bar'da) yeniden pozisyon
        # açar, aynı fiyattan tekrar stop olur ve komisyon döngüsü kurar
        # (ölçüm: BTC 1g'de 33 yerine 171 işlem!).
        if reset_signal:
            self.last_signal = None

        _gz = _zaman_metni(p.opened_at)
        _gz_metin = f" ({_gz})" if _gz else ""
        _sonuc = "KAR" if net > 0 else ("ZARAR" if net < 0 else "BASABAS")
        self._emit("trade",
                   f"{p.side} kapandı @ {_px(price)} · giriş "
                   f"{_px(p.entry)}{_gz_metin} · {_sonuc} net {net:+,.2f} "
                   f"(brüt {gross:+,.2f}, komisyon {p.fee_open + fee_close:,.4f})"
                   f" · {reason}")

    def _log_trade_csv(self, trade: Trade) -> None:
        """Kapanan islemi `logs/islemler.csv` dosyasina yaz.

        Kullanici istegi (2026-11-07): yon, giris, cikis, kar/zarar,
        komisyon ve zaman tek satirda kayitli olsun. Yalnizca CANLI
        islemler yazilir; geriye donuk test ve birim testleri disarida
        kalir (aksi halde her test calistirmasi gunlugu kirletirdi).
        Hata islem akisini ASLA bozmaz.
        """
        if self._backtesting:
            return
        izin = self.trade_log
        if izin is None:
            izin = not (_TEST_SURECI or self._quiet)
        if not izin:
            return
        path = getattr(config, "TRADE_LOG_FILE", "")
        if not path:
            return
        komisyon = float(trade.fee_open) + float(trade.fee_close)
        net = float(trade.net_pnl)
        sonuc = "KAR" if net > 0 else ("ZARAR" if net < 0 else "BASABAS")
        satir = [
            _zaman_metni(trade.closed_at),
            _zaman_metni(trade.opened_at),
            trade.symbol,
            self.mode,
            trade.side,
            f"{float(trade.entry):.8f}",
            f"{float(trade.exit):.8f}",
            f"{float(trade.qty):.8f}",
            f"{float(trade.gross_pnl):.4f}",
            f"{komisyon:.4f}",
            f"{net:.4f}",
            sonuc,
            f"{float(self.balance):.4f}",
            int(getattr(self, "_bars_held", 0) or 0),
            trade.reason or "",
            trade.exit_reason or "",
        ]
        try:
            yeni = not os.path.exists(path)
            with open(path, "a", encoding="utf-8", newline="") as fh:
                w = csv.writer(fh, delimiter=";")
                if yeni:
                    w.writerow([
                        "kapanis_zamani", "acilis_zamani", "sembol", "mod",
                        "yon", "giris", "cikis", "adet", "brut_kar",
                        "komisyon", "net_kar", "sonuc", "bakiye",
                        "tutulan_bar", "sebep", "cikis_sebebi",
                    ])
                w.writerow(satir)
        except OSError:
            pass

    # ------------------------------------------------------------------
    def set_event_handler(self, handler) -> None:
        """İşlem/banka olaylarını arayüz loguna taşıyan köprüyü ata.

        `handler(kind, message)` her `_emit` çağrısında çalışır (canlı
        akış). Açılış/kapanış ve kâr bankası satırları böylece web log
        panelinde görünür; geriye dönük testte `_quiet` olduğu için
        çağrılmaz.
        """
        self._on_event = handler

    def _emit(self, kind: str, message: str) -> None:
        if self._quiet:
            return                     # backtest sirasında log basılmaz
        logger.info("%s", message)
        if self._on_event:
            try:
                self._on_event(kind, message)
            except Exception:      # noqa: BLE001
                pass

    # ------------------------------------------------------------------
    def state(self, price: float) -> dict[str, Any]:
        """Arayuze gonderilecek anlik goruntu."""
        with self._lock:
            return self._state(price)

    def _state(self, price: float) -> dict[str, Any]:
        eq = self.equity(price)
        p = self.position
        return {
            "type": "wallet",
            "symbol": self.symbol,
            "running": self.running,
            "balance": round(self.balance, 4),
            "equity": round(eq, 4),
            "start_balance": round(self.start_balance, 4),
            "profit": round(eq - self.start_balance, 4),
            "leverage": self.leverage,
            "wallet_fraction": self.wallet_fraction,
            "fee_rate": self.fee_rate,
            "lookback": self.lookback,
            "confirm": self.confirm,
            "short_rule": self.short_rule,
            "mode": self.mode,
            "min_hold_bars": self.min_hold_bars,
            "tk2_bank_usd": round(self.tk2_bank_usd, 2),
            "algo_bank_usd": round(self.algo_bank_usd, 2),
            "algo_loss_usd": round(self.algo_loss_usd, 2),
            "banked_profit": round(self.banked_profit, 2),
            "trend_risk_pct": self.trend_risk_pct,
            "muro_risk_pct": self.muro_risk_pct,
            "ppt_risk_pct": self.mode_ppt_risk_pct,
            "muro_lock_pct": self.muro_cfg.lock_pct,
            "trend_lock_pct": self.trend_lock_pct,
            "ppt_lock_pct": self.trend_lock_pct,
            "trend_pull_atr": self.trend_pull_atr,
            "ppt_pull_atr": self.mode_ppt_pull_atr,
            "flip_cooldown_sec": self.flip_cooldown_ms / 1000.0,
            "lock_cooldown_sec": self.lock_cooldown_ms / 1000.0,
            "no_entry_left_sec": round(self._bekleme_kaldi_ms([]) / 1000.0, 1),
            "last_signal": self.last_signal,
            "long_peak": round(self.long_peak, 8),
            "backtest": self.backtest_stats,
            "last_long_price": self.last_long_price,
            "unrealized": round(self.unrealized(price), 4),
            "margin_used": round(p.margin, 4) if p else 0.0,
            "position": None if p is None else {
                "side": p.side,
                "entry": round(p.entry, 8),
                "qty": round(p.qty, 8),
                "margin": round(p.margin, 4),
                "notional": round(p.notional, 4),
                "liq_price": round(p.liq_price, 8),
                "stop_price": round(p.stop_price, 8),
                "eff_leverage": round(p.eff_leverage, 4),
                "target": round(p.target, 8),
                "window_low": round(p.window_low, 8),
                "window_high": round(p.window_high, 8),
                "unrealized": round(self.unrealized(price), 4),
                "opened_at": p.opened_at,
                "reason": p.reason,
            },
            "totals": {
                "trades": len(self.trades),
                "wins": self.wins,
                "losses": self.losses,
                "gross_pnl": round(self.gross_pnl, 4),
                "commission": round(self.commission_paid, 4),
            },
            # SADECE CANLI islemler. Gecmis test sonuclarini ayirmak icin:
            # kullanici "Trade Basla" dediginde yalnizca o andan sonraki
            # hareketler sayilir.
            "live": self._live_stats(),
            "trades": [self._trade_row(t) for t in self.trades[-25:]][::-1],
        }

    def _live_stats(self) -> dict[str, Any]:
        """Yalnizca mode == "live" olan islemlerin ozeti."""
        canli = [t for t in self.trades if t.mode == "live"]
        kazanc = sum(1 for t in canli if t.net_pnl >= 0)
        brut = sum(t.gross_pnl for t in canli)
        komisyon = sum(t.fee_open + t.fee_close for t in canli)
        return {
            "trades": len(canli),
            "wins": kazanc,
            "losses": len(canli) - kazanc,
            "gross_pnl": round(brut, 4),
            "commission": round(komisyon, 4),
            "net_pnl": round(brut - komisyon, 4),
            "started_at": self._live_started_at,
        }

    @staticmethod
    def _trade_row(t: Trade) -> dict[str, Any]:
        from datetime import datetime
        return {
            "side": t.side,
            "entry": round(t.entry, 8),
            "exit": round(t.exit, 8),
            "qty": t.qty,
            "pnl": round(t.net_pnl, 4),
            "pnl_pct": round(t.net_pnl / t.margin * 100, 2) if t.margin else 0.0,
            "commission": round(t.fee_open + t.fee_close, 6),
            "time": datetime.fromtimestamp(t.closed_at).strftime("%H:%M:%S"),
            "tf": t.timeframe,
            "reason": t.exit_reason,
            "mode": t.mode,
        }