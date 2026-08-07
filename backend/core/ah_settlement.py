"""Settlement Asian Handicap granular — SATU sumber kebenaran.

KENAPA MODUL INI ADA
────────────────────
`PredictionService._evaluate_prediction` mengembalikan `bool | None`, dan itu
BENAR untuk kontraknya: `AccuracyLog.was_correct` adalah kolom boolean, jadi
half-win dipetakan ke True dan half-loss ke False. Tapi pemetaan itu MEMUSNAHKAN
informasi tepat di batas penulisan korpus — terukur 2026-08-07: dari 18.872 baris
`accuracy_log` hanya **2** yang NULL, padahal 15,8% korpus AH sebenarnya
half-win/half-loss.

Konsekuensinya bukan kosmetik. Bias-nya BERTANDA BERLAWANAN tergantung tanda
garis, karena hasil SERI jatuh ke sisi yang berbeda:

  garis −0.25  → seri = half-LOSS → dicatat kalah PENUH  → sistematis DIREMEHKAN
  garis +0.25  → seri = half-WIN  → dicatat menang PENUH → sistematis DILEBIHKAN

Terukur di 205 baris AH (jendela 90 hari, 2026-08-07):

  seleksi       evaluator   stake-weighted   full-only
  Home -0.25      50,0%        (naik)          70,8%
  Away +0.25      53,6%        (turun)         43,5%

Evaluator memeringkat `Away +0.25` DI ATAS `Home -0.25`; ekonominya kebalikan
total. Karena `_AH_PRIOR` dan daftar hard-exclusion best-bet di `market_service`
di-fit di ukuran itu, peringkat yang salah ikut mengalir ke seleksi best-bet.

APA YANG MODUL INI *TIDAK* LAKUKAN
──────────────────────────────────
Ia TIDAK menyentuh `_evaluate_prediction` maupun `AccuracyLog`. Mengubah
evaluator akan mengubah MAKNA korpus historis secara retroaktif — 18.872 baris
yang di-fit Platt, prior, dan gate akan berubah arti tanpa satu pun baris
ditulis ulang. Modul ini dipakai di jalur FITTING/AUDIT, yang membaca skor
mentah dari `matches` dan karena itu tak bergantung pada boolean yang sudah
terlanjur kasar.

KONTRAK YANG DIJAGA TEST
────────────────────────
`settle_ah(...).as_bool()` WAJIB identik dengan `_evaluate_prediction` untuk
setiap (side, line, skor). Itu yang membuat modul ini **penghalusan** dari
evaluator produksi, bukan pesaingnya — dan itu yang mencegah kelahiran sumber
kebenaran kedua yang diam-diam menyimpang. Diuji lewat sweep menyeluruh
(bukan spot-check) di `tests/test_ah_settlement.py`.
"""

from __future__ import annotations

from dataclasses import dataclass

__all__ = ["AhSettlement", "settle_ah", "effective_rate", "WIN", "HALF_WIN",
           "PUSH", "HALF_LOSS", "LOSS"]

WIN = "win"
HALF_WIN = "half_win"
PUSH = "push"
HALF_LOSS = "half_loss"
LOSS = "loss"

_EPS = 1e-9


@dataclass(frozen=True)
class AhSettlement:
    """Hasil settlement satu taruhan AH bermodal 1 unit.

    `won_stake` / `risked_stake` sengaja dipisah dari `outcome` karena itulah yang
    membuat AH bisa DIBANDINGKAN dengan market biner (O/U, BTTS, DC) di dalam
    `_bb_scores = conf × prior`. Untuk market biner rasio ini runtuh jadi
    wins/(wins+losses) — jadi memakainya tidak mengistimewakan AH, ia cuma
    berhenti menghitung setengah stake yang di-refund seolah taruhan penuh.
    """

    outcome: str
    won_stake: float      # bagian stake yang menang (0 / 0.5 / 1)
    risked_stake: float   # bagian stake yang BENAR-BENAR berisiko (bukan refund)

    def as_bool(self) -> bool | None:
        """Kasarkan ke kontrak `_evaluate_prediction` (`bool | None`).

        Dipakai test ekuivalensi. JANGAN pakai ini untuk fitting — memanggilnya
        di jalur fitting membuang persis informasi yang jadi alasan modul ini ada.
        """
        if self.outcome == PUSH:
            return None
        return self.outcome in (WIN, HALF_WIN)


def _leg(adj: float, whole: bool) -> str:
    """Settle satu leg utuh: menang / push / kalah. Push hanya mungkin di garis bulat."""
    if whole and abs(adj) < _EPS:
        return PUSH
    return WIN if adj > _EPS else LOSS


def settle_ah(side: str, line: float, home_score: int, away_score: int) -> AhSettlement | None:
    """Settle taruhan AH dari skor akhir. `None` bila input tak bisa ditafsirkan.

    Garis quarter (.25/.75) = stake dipecah 50/50 ke dua garis tetangga berjarak
    0,5 (aturan AH baku). Dua leg itu TAK BISA menang-dan-kalah bersamaan: selisih
    adjustment-nya tepat 0,5 sementara margin gol bilangan bulat, jadi begitu leg
    bawah menang leg atas pasti menang juga. Cabang itu karena itu tidak ada —
    bukan terlupa (dijaga test `test_quarter_legs_never_split_win_and_loss`).
    """
    if side not in ("Home", "Away"):
        return None
    try:
        line = float(line)
        hs, a_s = int(home_score), int(away_score)
    except (TypeError, ValueError):
        return None

    def adj(l: float) -> float:
        return (hs + l) - a_s if side == "Home" else (a_s + l) - hs

    frac = abs(abs(line) % 1)
    is_quarter = abs(frac - 0.25) < 0.01 or abs(frac - 0.75) < 0.01

    if not is_quarter:
        whole = abs(line - round(line)) < _EPS
        o = _leg(adj(line), whole)
        if o == PUSH:
            return AhSettlement(PUSH, 0.0, 0.0)
        if o == WIN:
            return AhSettlement(WIN, 1.0, 1.0)
        return AhSettlement(LOSS, 0.0, 1.0)

    low, high = line - 0.25, line + 0.25
    lo = _leg(adj(low), abs(low - round(low)) < _EPS)
    hi = _leg(adj(high), abs(high - round(high)) < _EPS)

    if lo == WIN and hi == WIN:
        return AhSettlement(WIN, 1.0, 1.0)
    if lo == LOSS and hi == LOSS:
        return AhSettlement(LOSS, 0.0, 1.0)
    if PUSH in (lo, hi) and WIN in (lo, hi):
        # separuh stake menang, separuh di-refund → hanya separuh yang berisiko
        return AhSettlement(HALF_WIN, 0.5, 0.5)
    if PUSH in (lo, hi) and LOSS in (lo, hi):
        return AhSettlement(HALF_LOSS, 0.0, 0.5)
    # Kedua leg push mustahil (jaraknya 0,5 → tak bisa dua-duanya bulat), tapi
    # kembalikan PUSH alih-alih menebak: arah gagal yang aman.
    return AhSettlement(PUSH, 0.0, 0.0)


def parse_selection(selection: str) -> tuple[str, float] | None:
    """'Home -0.25' → ('Home', -0.25). `None` bila tak berbentuk itu."""
    parts = (selection or "").split()
    if len(parts) != 2:
        return None
    side = parts[0]
    try:
        return (side, float(parts[1])) if side in ("Home", "Away") else None
    except ValueError:
        return None


def effective_rate(settlements) -> tuple[float | None, float, float]:
    """Σwon / Σrisked → (rate, won, risked). `rate` None bila tak ada stake berisiko.

    Inilah angka yang layak dipakai sebagai PRIOR: ia adalah peluang satu unit
    stake BERISIKO berakhir menang, dan untuk market biner nilainya identik
    dengan hit-rate biasa — sehingga tetap sebanding lintas market di
    `_bb_scores`.
    """
    won = sum(s.won_stake for s in settlements if s)
    risked = sum(s.risked_stake for s in settlements if s)
    return ((won / risked) if risked > 0 else None), won, risked
