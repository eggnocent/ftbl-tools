"""Permukaan Best Bet untuk telemetri forward-eval.

`_python_select_markets` mengembalikan `bb_excluded_markets` — dinyatakan di sana
sebagai **kanal GATE, bukan telemetri** — yang memuat seluruh market yang di-exclude
dari kompetisi best-bet pada match itu: kebijakan tingkat-market
(`POLICY_EXCLUDED_MARKETS`) PLUS exclusion dinamis yang terkumpul sepanjang seleksi
(`Away +0.50`, `|line| ≥ 1.00`, guard prior AH, NT-guard, dst.).

KENAPA MODUL INI ADA: exclusion dinamis masuk ke `_BB_HARD_EXCLUDED` dan
`best_bet_hard_exclusion_reasons`, tetapi TIDAK menyentuh `result["gated"]`. Karena
tabel forward-eval hanya merekam `is_gated`, baris yang di-exclude dari best-bet
tampak identik dengan baris yang lolos — sehingga ROI permukaan yang SEBENARNYA
direkomendasikan tak bisa dihitung dari tabel itu, dan setiap gate BB-only yang
dipasang berikutnya buta efeknya.

Catatan semantik yang penting: `bb_excluded` dan `gated` adalah DUA status berbeda.
`gated` = "tak ada estimasi terkalibrasi di sini" (conf jatuh ke 0,52, sinyal
struktural). `bb_excluded` = "bukan kandidat best-bet, tetapi pandangan analitisnya
tetap berdiri". Menyetel `gated` untuk yang kedua akan mengubah tampilan produksi,
jadi keduanya direkam terpisah.
"""
from __future__ import annotations

from typing import Any


def bb_surface_debug(result: dict[str, Any] | None, market: str) -> dict[str, Any]:
    """Sisipan debug standar untuk permukaan BB satu market.

    Mengembalikan dict KOSONG bila kanal `bb_excluded_markets` tidak ada di
    `result`. Itu disengaja: ketiadaan kanal bukan bukti bahwa market ini
    di-rekomendasikan, dan menuliskannya sebagai `False` akan membuat baris yang
    tak terekam tampak seperti baris yang lolos seleksi.

    `bb_selected` (pemenang kontes best-bet) hanya ditulis bila `result` memang
    membawa `best_bet`. Sebelumnya hanya AH yang merekam ini, lewat telemetri
    `best_bet_selected` — sehingga untuk market lain pertanyaan "apakah pick ini
    yang benar-benar disarankan?" tak bisa dijawab dari tabel eval.
    """
    raw = (result or {}).get("bb_excluded_markets")
    if raw is None:
        return {}
    excluded = sorted({str(m) for m in raw})
    debug = {
        "bb_excluded": market in excluded,
        "bb_excluded_markets": excluded,
    }
    if "best_bet" in (result or {}):
        # `best_bet=None` (disuppress) berarti tak ada yang terpilih → False, dan
        # itu klaim yang benar. Yang dihindari adalah mengklaim tanpa `best_bet`
        # sama sekali.
        chosen = ((result or {}).get("best_bet") or {}).get("market")
        debug["bb_selected"] = str(chosen or "") == market
    return debug


def bb_surface_from_debug(debug: dict[str, Any] | None, *,
                          excluded_key: str = "bb_excluded") -> bool | None:
    """Baca kembali permukaan BB dari `entry_debug_json`.

    `None` berarti TIDAK TEREKAM (baris lama), dan itu memang jawaban yang benar —
    bukan "di-rekomendasikan". Pemanggil wajib memperlakukannya sebagai bucket
    terpisah, bukan menggabungkannya ke salah satu sisi.
    """
    value = (debug or {}).get(excluded_key)
    return bool(value) if value is not None else None
