import { ref, computed } from 'vue'

export interface TourStep {
  id: string
  title: string
  body: string
  target: string | null       // CSS selector — null = centered modal
  route: string | null        // navigate before showing step; null = stay on current page
  position: 'top' | 'bottom' | 'left' | 'right' | 'center' | 'bottom-left' | 'top-left'
  isMatchDetail?: boolean     // step butuh navigate ke halaman detail match
  openEvent?: string          // CustomEvent di-dispatch sebelum elemen dicari (untuk buka dropdown)
  closeEvent?: string         // CustomEvent di-dispatch saat meninggalkan step ini
}

export const TOUR_STEPS: TourStep[] = [
  {
    id: 'welcome',
    title: '👋 Selamat Datang di ftbl-tools!',
    body: 'Walkthrough ini akan membimbingmu melalui alur kerja lengkap — dari scrape jadwal hingga generate prediksi.\n\nIkuti setiap langkah untuk memahami cara kerja sistem ini. Tekan → atau klik "Lanjut" untuk melanjutkan.',
    target: null,
    route: '/',
    position: 'center',
  },
  {
    id: 'sidebar-nav',
    title: '📌 Navigasi Utama',
    body: 'Sidebar ini berisi semua halaman aplikasi:\n• Dashboard — daftar pertandingan\n• Value Bets — prediksi dengan edge tinggi\n• Standings — klasemen liga\n• Akurasi — track record model\n• Backtest — evaluasi historis\n• Riwayat — semua match selesai\n• Manual Book — panduan ini',
    target: '[data-tour="sidebar-nav"]',
    route: '/',
    position: 'right',
  },
  {
    id: 'league-filter',
    title: '⚽ Filter Liga',
    body: 'Pilih liga untuk memfilter pertandingan di dashboard. Liga dikelompokkan per benua → negara → kompetisi.\n\nKlik nama liga untuk mengaktifkan filter, klik lagi untuk menghapusnya. Badge "Cup" menandai kompetisi piala.',
    target: '[data-tour="league-filter"]',
    route: '/',
    position: 'right',
  },
  {
    id: 'filter-bar',
    title: '🗓️ Filter Waktu & Status',
    body: 'Filter pertandingan berdasarkan:\n• Rentang waktu: Hari ini / Besok / 3 Hari / 7 Hari / Semua\n• Status: Akan Datang / Selesai / Semua\n\nDefault: 7 Hari ke depan + status Akan Datang.',
    target: '[data-tour="filter-bar"]',
    route: '/',
    position: 'bottom',
  },
  {
    id: 'tools-overview',
    title: '🔧 Menu Tools — Pusat Kontrol',
    body: 'Tombol "Tools" membuka menu scraping dan kalkulasi. Semua fungsi pengumpulan data ada di sini. Kita akan lihat satu per satu.',
    target: '[data-tour="tools-btn"]',
    route: '/',
    position: 'bottom-left',
    closeEvent: 'tour:open-tools',  // buka dropdown saat meninggalkan step ini ke step berikutnya
  },
  {
    id: 'step-espn',
    title: '📅 Langkah 1: Scrape Jadwal ESPN',
    body: '"Refresh ESPN" mengambil fixture terbaru dari ESPN API untuk semua liga sekaligus.\n\n✅ Jalankan setiap hari atau sebelum mulai analisis\n✅ Proses ~5 detik, halaman auto-refresh setelah selesai\n✅ Data: fixture 14 hari ke depan + hasil 30 hari ke belakang',
    target: '[data-tour="tool-refresh-espn"]',
    route: '/',
    position: 'left',
    openEvent: 'tour:open-tools',
  },
  {
    id: 'step-stats',
    title: '📊 Langkah 2: Scrape Statistik Tim',
    body: '"Semua Benua" scrape statistik tim dari Sofascore untuk semua liga sekaligus.\n\nData yang diambil:\n• Possession, shots on target\n• Big chances created/conceded\n• Passes per game, PPDA\n• Duels won/lost\n\n✅ Jalankan tiap minggu atau setelah matchweek selesai',
    target: '[data-tour="tool-stats-all"]',
    route: '/',
    position: 'left',
    openEvent: 'tour:open-tools',
  },
  {
    id: 'step-xg',
    title: '📈 Langkah 3: Hitung xG',
    body: '"Hitung xG" menghitung ulang xG per match dari data Sofascore yang sudah tersimpan di DB.\n\n✅ Jalankan setelah scrape stats selesai\n⚠️ xG tersedia untuk Top 5 liga Eropa + beberapa liga lain\n⚠️ Liga Indonesia & lower leagues tidak ada xG — model fallback ke goals saja',
    target: '[data-tour="tool-hitung-xg"]',
    route: '/',
    position: 'left',
    openEvent: 'tour:open-tools',
  },
  {
    id: 'step-forebet',
    title: '⚡ Langkah 4: Scrape Forebet',
    body: '"Forebet Hari Ini" auto-scrape probabilitas Poisson dari Forebet untuk semua match hari ini.\n\nData yang diambil:\n• Prob home/draw/away (%)\n• Predicted score\n• Over/Under & BTTS probability\n• Form string & H2H\n\n✅ Di-inject ke prompt LLM sebagai referensi algoritmik independen\n✅ "Forebet Besok" untuk match esok hari',
    target: '[data-tour="tool-forebet"]',
    route: '/',
    position: 'left',
    openEvent: 'tour:open-tools',
    closeEvent: 'tour:close-tools',
  },
  {
    id: 'match-card',
    title: '🃏 Kartu Pertandingan',
    body: 'Setiap kartu menampilkan:\n• Nama kedua tim + skor (jika sudah selesai)\n• Liga & tanggal/jam kickoff\n• Badge prediksi jika sudah di-generate\n• Icon ⭐ untuk Best Bet\n\nKlik kartu untuk membuka halaman detail match — tempat kamu scrape lineup, odds, dan generate prediksi.',
    target: '[data-tour="match-card"]',
    route: '/',
    position: 'bottom',
  },
  {
    id: 'match-lineup',
    title: '👥 Langkah 5: Scrape Lineup',
    body: 'Tab "Lineup" menampilkan starting XI, formasi, dan pemain absen dari Sofascore.\n\nKlik tombol "Scrape Lineup (Sofascore)" untuk mengambil data:\n• Starting XI kedua tim\n• Formasi (misal: 4-3-3)\n• Pemain absen/cedera\n\n⏰ Tersedia ~1 jam sebelum kickoff\n⚠️ WAJIB di-scrape sebelum odds! sofascore_event_id dari lineup diperlukan untuk fetch odds.',
    target: '[data-tour="lineup-section"]',
    route: null,
    position: 'left',
    isMatchDetail: true,
    openEvent: 'tour:tab-lineup',
  },
  {
    id: 'match-odds',
    title: '💰 Langkah 6: Scrape Odds',
    body: 'Tab "Odds" menampilkan odds bet365 via Sofascore.\n\nKlik tombol "Scrape Odds" untuk mengambil:\n• 1X2 (home/draw/away)\n• Asian Handicap\n• Over/Under\n• BTTS\n\n✅ Value bet otomatis terdeteksi: edge ≥ 7% vs implied probability ditandai badge khusus.\n⚠️ Lineup harus ada terlebih dahulu.',
    target: '[data-tour="odds-section"]',
    route: null,
    position: 'left',
    isMatchDetail: true,
    openEvent: 'tour:tab-odds',
  },
  {
    id: 'match-predict',
    title: '🤖 Langkah 7: Generate Prediksi',
    body: 'Tab "Prediksi" — klik "Generate Prediksi" untuk menjalankan pipeline:\n\n1️⃣ Ensemble matrix — NB 65% + Poisson 35% + Dixon-Coles\n2️⃣ GAP score — O/U & BTTS (Wheatcroft 2020)\n3️⃣ LLM Turn 1 (ReAct) — menentukan arah pick\n4️⃣ Python market selection — edge & confidence\n\n⏳ Background task, polling otomatis. Timeout 25 menit.',
    target: '[data-tour="prediksi-section"]',
    route: null,
    position: 'left',
    isMatchDetail: true,
    openEvent: 'tour:tab-prediksi',
  },
  {
    id: 'value-bets',
    title: '💎 Value Bets — Peluang Terbaik',
    body: 'Halaman Value Bets menampilkan semua prediksi dengan edge ≥ 7% vs implied probability pasar.\n\nSortir berdasarkan:\n• Edge tertinggi — peluang terbaik secara matematika\n• Confidence — keyakinan model\n• Liga/tanggal\n\nGunakan halaman ini untuk prioritas analisis harian.',
    target: '[data-tour="value-bets-link"]',
    route: '/value-bets',
    position: 'right',
  },
  {
    id: 'accuracy',
    title: '📐 Pantau Akurasi Model',
    body: 'Halaman Akurasi menampilkan track record prediksi:\n• Per market (1X2, Asian Handicap, O/U, BTTS, EU HDP)\n• Per confidence bucket (tinggi/sedang/rendah)\n• Tren akurasi dari waktu ke waktu\n\nJika akurasi turun → refit GAP model:\nPOST /api/gap/fit\nPOST /api/gap/fit/btts',
    target: '[data-tour="accuracy-link"]',
    route: '/accuracy',
    position: 'right',
  },
  {
    id: 'done',
    title: '🎉 Walkthrough Selesai!',
    body: 'Kamu sudah memahami alur kerja lengkap ftbl-tools.\n\n📋 Urutan ideal sebelum match:\n1. Refresh ESPN (jadwal)\n2. Scrape Stats per benua\n3. Hitung xG\n4. Scrape Lineup (~1 jam sebelum kickoff)\n5. Scrape Odds\n6. Generate Prediksi\n\nBuka Manual Book kapan saja untuk referensi cepat. Selamat menganalisis! ⚽',
    target: null,
    route: null,
    position: 'center',
  },
]

// ─── Module-level reactive state ──────────────────────────────────────────────
const isActive     = ref(false)
const stepIndex    = ref(0)
const matchId      = ref<number | null>(null)
const requestedTab = ref<string | null>(null)  // dipakai match detail page untuk auto-switch tab

export function useTour() {
  const currentStep  = computed(() => TOUR_STEPS[stepIndex.value])
  const totalSteps   = TOUR_STEPS.length
  const isFirst      = computed(() => stepIndex.value === 0)
  const isLast       = computed(() => stepIndex.value === totalSteps - 1)
  const progress     = computed(() => Math.round(((stepIndex.value + 1) / totalSteps) * 100))
  const currentIndex = computed(() => stepIndex.value)

  function startTour(firstMatchId?: number) {
    matchId.value  = firstMatchId ?? null
    stepIndex.value = 0
    isActive.value  = true
  }

  function next() {
    if (stepIndex.value < totalSteps - 1) stepIndex.value++
    else endTour()
  }

  function prev() {
    if (stepIndex.value > 0) stepIndex.value--
  }

  function goTo(index: number) {
    if (index >= 0 && index < totalSteps) stepIndex.value = index
  }

  function endTour() {
    isActive.value  = false
    stepIndex.value = 0
  }

  function setMatchId(id: number) {
    matchId.value = id
  }

  function setRequestedTab(tab: string | null) {
    requestedTab.value = tab
  }

  return {
    isActive,
    currentStep,
    currentIndex,
    totalSteps,
    isFirst,
    isLast,
    progress,
    matchId,
    requestedTab,
    startTour,
    next,
    prev,
    goTo,
    endTour,
    setMatchId,
    setRequestedTab,
  }
}
