"""Shrinkage venue-xG ke rata-rata musim, berbobot ukuran sampel (2026-08-17).

MASALAH. Rantai prioritas λ memilih `xg_home_pm`/`xg_away_pm` SEBELUM
`xg_per_match` lewat `_first_not_none` — tanpa melihat berapa laga yang
membentuknya. Rata-rata 3 laga karena itu mengalahkan rata-rata 31 laga, bukan
karena lebih baik, melainkan karena lebih dulu di daftar.

Terbaca di match 46267 (Samsunspor-Göztepe, 2026-08-18):

    xg_home_pm  = 0,68   dari  3 laga
    xg_away_pm  = 1,118  dari  5 laga
    xg_per_match= 1,29   dari 31 laga        <- terabaikan

Ketiganya bahkan mustahil secara aritmetika (1,29 tak bisa di atas kedua
komponen venue-nya) — tanda kedua kolom datang dari sumber berbeda yang tak
sepakat. λ_sum jadi 1,87, model bilang Under 2.5 di 70,4% lawan pasar 51,2%,
hasil aktual 3-3.

BUKTI. Walk-forward n=7.435 sisi-tim, 51 liga, Sep 2024-Agu 2026: estimator
dihitung HANYA dari laga sebelumnya lalu dinilai terhadap gol aktual laga itu.

    estimator                     NLL/laga   vs status quo
    status quo (venue menang)       1,4752        --
    abaikan venue sepenuhnya        1,4665    -0,0087
    ambang keras terbaik (T=5)      1,4631    -0,0121
    shrinkage k=8                   1,4609    -0,0143

Status quo TERBURUK dari semua opsi — bahkan membuang venue sepenuhnya lebih
baik. Berpasangan: Δ=+0,0142 ± 0,0041, z=6,84, p=7,7e-12.

Kerusakannya terkonsentrasi persis di sampel tipis, monoton, dan lenyap di n>=8:

    n_venue   n obs    Δ NLL      z
      1-2       221   +0,070   2,77
      3-4     2.150   +0,034   6,53
      5-7     1.986   +0,006   1,69
      >=8     3.077   +0,002   0,97

Itu konfirmasi MEKANISTIK: kerugiannya berskala terbalik dengan ukuran sampel,
persis seperti derau sampling — bukan sekadar korelasi.

KENAPA SHRINKAGE, BUKAN AMBANG KERAS. Ambang menciptakan tebing arbitrer (n=4
dibuang total, n=5 dipercaya penuh); shrinkage memberi bobot sesuai bukti. Dan
shrinkage menang di setiap ambang yang diuji.

KENAPA k=8. Basin-nya DATAR (k=4..20 → 1,4620..1,4619) dan stabil lintas waktu:
k* = 8 (semua), 6 (paruh-1), 10 (paruh-2). Kedua paruh sepakat status quo
terburuk. Datar + stabil = kita tidak menempel di optimum tajam hasil sapuan
sendiri. k* per-liga tersebar liar (0 s/d inf) pada n≈250-760 — itu DERAU, jadi
nilai per-liga sengaja TIDAK dipakai.

BESARAN, jujur: perbaikan rata-ratanya kecil (MAE λ_sum vs gol aktual
1,329 → 1,310, ~1%). Nilainya ada di EKOR — median geseran 0,095 tapi p99 0,553
dan max 1,300; 19,7% sisi bergeser >0,20 dan λ_sum melintasi ambang 2,5 di 8,9%
laga. Yang dicabut adalah kelas kegagalan seperti 46267, bukan bias rata-rata.

CAKUPAN. Hanya `xg_home_pm`/`xg_away_pm` — itu yang diukur. `xga_*_pm` punya
bentuk masalah yang SAMA (sumber & sampel identik) tapi BELUM diukur, jadi
sengaja tak disentuh. Baris tanpa jumlah sampel (mis. `nt_service`, yang
menurunkan venue dari RASIO musim, bukan sub-sampel) tak berubah sama sekali.

Killswitch `VENUE_XG_SHRINK_LEGACY=1`; `VENUE_XG_SHRINK_K` menyetel k.
"""

from __future__ import annotations

import os

__all__ = [
    "shrink_venue_xg",
    "shrink_nb_variance",
    "VENUE_SHRINK_K",
    "VENUE_SHRINK_LEGACY",
]

VENUE_SHRINK_K = float(os.environ.get("VENUE_XG_SHRINK_K", "8"))
VENUE_SHRINK_LEGACY = os.environ.get("VENUE_XG_SHRINK_LEGACY", "0").lower() in (
    "1", "true", "yes",
)

_SIDE_KEYS = {
    "home": ("xg_home_pm", "xg_home_matches"),
    "away": ("xg_away_pm", "xg_away_matches"),
}


def _pos(value):
    """Nol adalah sentinel 'kolom kosong' di TeamStats, bukan nilai terukur."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if v > 0 else None


def shrink_venue_xg(stats: dict, side: str) -> dict | None:
    """Tarik venue-xG sisi `side` ke `xg_per_match` sesuai jumlah sampelnya.

    Memutasi `stats` di tempat dan mengembalikan diagnostik, atau None bila tak
    ada yang berubah. Tak berubah bila: killswitch aktif, jumlah sampel tak
    diketahui, venue/musim tak ada, atau hasilnya sama dengan nilai lama.
    """
    if VENUE_SHRINK_LEGACY:
        return None
    keys = _SIDE_KEYS.get(side)
    if keys is None:
        raise ValueError(f"side harus 'home' atau 'away', bukan {side!r}")
    venue_key, count_key = keys

    venue = _pos(stats.get(venue_key))
    season = _pos(stats.get("xg_per_match"))
    if venue is None or season is None:
        return None

    raw_n = stats.get(count_key)
    if raw_n is None:
        # Jumlah sampel TAK DIKETAHUI → jangan menebak. Baris yang venue-nya
        # bukan sub-sampel (NT: rasio dari musim) sengaja tak tersentuh.
        return None
    try:
        n = int(raw_n)
    except (TypeError, ValueError):
        return None
    if n <= 0:
        return None

    k = VENUE_SHRINK_K
    shrunk = round((n * venue + k * season) / (n + k), 4)
    if shrunk == round(venue, 4):
        return None
    stats[venue_key] = shrunk
    return {"side": side, "key": venue_key, "before": venue,
            "after": shrunk, "season": season, "n": n, "k": k}


_NB_VAR_KEYS = {
    "home": ("var_goals_home", "xg_home_matches"),
    "away": ("var_goals_away", "xg_away_matches"),
}


def shrink_nb_variance(stats: dict, side: str) -> dict | None:
    """Tarik varians venue (input NB) ke `var_goals_overall` dengan k yang SAMA.

    KENAPA. Varians venue dihitung dari ~n/2 laga → SE(var) ≈ var·√(2/(n−1)); di
    n=4 itu ≈0,8·var, tak layak dipakai MENTAH sebagai pemicu/veto dispersi NB.
    Mean λ sudah lewat shrinkage k=8 (`shrink_venue_xg`); variance harus lewat jalur
    yang sama — kalau tidak, parameter dispersi NB jadi campuran dua scope, kelas
    bug yang sama dengan yang ditutup modul ini.

    Terukur 2026-10-14 (match 49910): `var_goals_home`=1,667 (n≈4) mematikan NB
    terhadap λ=1,965, padahal `var_goals_overall`=2,111. Tanpa shrinkage, angka
    venue yang tipis yang menentukan — dan `0,0` bahkan lolos lewat jalur berbeda
    (falsy → pembaca jatuh ke overall), jadi semantiknya kecelakaan.

    Aturan aman:
      - killswitch `VENUE_XG_SHRINK_LEGACY` aktif → venue apa adanya
      - `var_goals_<side>` atau `var_goals_overall` kosong → tak menyentuh
      - jumlah sampel venue TIDAK TERCATAT (mis. Tier A: venue-xG dari WhoScored
        sehingga `xg_<side>_matches` NULL) → pakai `var_goals_overall`. Menahan diri
        di sini justru membuat angka venue yang paling tak terpercaya yang
        menentukan (kasus 49910: 1,667 mematikan NB vs λ 1,965) — jadi jatuh ke
        estimasi yang lebih penuh. Baris NT tak terpengaruh: `nt_service` tidak
        menulis `var_goals_*` sama sekali.
    """
    if VENUE_SHRINK_LEGACY:
        return None
    keys = _NB_VAR_KEYS.get(side)
    if keys is None:
        raise ValueError(f"side harus 'home' atau 'away', bukan {side!r}")
    venue_key, count_key = keys

    venue = stats.get(venue_key)
    overall = stats.get("var_goals_overall")
    if venue is None or overall is None:
        return None
    try:
        # Nol di sini NILAI SAH (semua laga venue menghasilkan gol yang sama),
        # bukan sentinel seperti di kolom xG — jadi sengaja tidak lewat `_pos`.
        venue_f = float(venue)
        overall_f = float(overall)
    except (TypeError, ValueError):
        return None
    raw_n = stats.get(count_key)
    try:
        n = int(raw_n) if raw_n is not None else 0
    except (TypeError, ValueError):
        n = 0

    if n <= 0:
        # Sampel venue tak tercatat → pakai estimasi yang lebih penuh (overall).
        if overall_f == venue_f:
            return None
        stats[venue_key] = overall_f
        return {"side": side, "key": venue_key, "before": venue_f, "after": overall_f,
                "overall": overall_f, "n": None, "k": VENUE_SHRINK_K,
                "fallback": "overall"}

    k = VENUE_SHRINK_K
    shrunk = round((n * venue_f + k * overall_f) / (n + k), 4)
    if shrunk == round(venue_f, 4):
        return None
    stats[venue_key] = shrunk
    return {"side": side, "key": venue_key, "before": venue_f, "after": shrunk,
            "overall": overall_f, "n": n, "k": k}
