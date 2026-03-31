<script setup lang="ts">
import {
  Calendar,
  BarChart2,
  TrendingUp,
  Users,
  Ticket,
  DollarSign,
  Brain,
  FlaskConical,
  CheckCircle2,
  AlertCircle,
  Info,
  ChevronRight,
  Play,
} from 'lucide-vue-next'
import { useTour } from '~/composables/useTour'

useHead({ title: 'Manual Book — ftbl-tools' })

const { startTour } = useTour()
const config = useRuntimeConfig()

async function handleStartTour() {
  // Ambil match ID pertama — coba scheduled dulu, fallback ke semua
  let firstMatchId: number | undefined
  try {
    const res = await $fetch<{ id: number }[]>('/matches', {
      baseURL: config.public.apiBase,
      query: { status: 'scheduled', limit: 1 },
    })
    firstMatchId = Array.isArray(res) ? res[0]?.id : undefined
  } catch { /* skip */ }

  if (!firstMatchId) {
    try {
      const res = await $fetch<{ id: number }[]>('/matches', {
        baseURL: config.public.apiBase,
        query: { limit: 1 },
      })
      firstMatchId = Array.isArray(res) ? res[0]?.id : undefined
    } catch { /* skip */ }
  }

  startTour(firstMatchId)
}

const steps = [
  {
    id: 1,
    icon: Calendar,
    color: 'text-blue-500',
    bg: 'bg-blue-500/10',
    border: 'border-blue-500/20',
    title: 'Scrape Jadwal (Fixtures)',
    description: 'Langkah pertama — ambil daftar pertandingan dari ESPN.',
    endpoints: [
      { method: 'POST', path: '/api/scrape/espn/all', desc: 'Scrape semua liga sekaligus (rekomenasi)' },
      { method: 'POST', path: '/api/scrape/espn/fixtures?league=eng.1', desc: 'Scrape satu liga saja' },
      { method: 'POST', path: '/api/scrape/espn/standings?league=eng.1', desc: 'Update klasemen' },
    ],
    notes: [
      'Jalankan ini pertama kali atau setiap hari untuk mendapat fixture terbaru.',
      'ESPN ID disimpan di kolom sofascore_id (legacy naming — jangan rename).',
      'Range default: 14 hari ke depan + 30 hari ke belakang.',
    ],
  },
  {
    id: 2,
    icon: TrendingUp,
    color: 'text-emerald-500',
    bg: 'bg-emerald-500/10',
    border: 'border-emerald-500/20',
    title: 'Scrape xG & Statistik Tim',
    description: 'Ambil data xG, xGA, PPDA, dan statistik musim per tim.',
    endpoints: [
      { method: 'POST', path: '/api/scrape/xg?league=eng.1', desc: 'Scrape xG satu liga (Understat → fallback thestatsdontlie)' },
      { method: 'POST', path: '/api/scrape/understat/all', desc: 'Scrape xG semua liga Understat (~4 menit)' },
      { method: 'POST', path: '/api/scrape/sofascore/team-stats?league=eng.1', desc: 'Sofascore team stats (possession, shots, big chances)' },
    ],
    notes: [
      'xG tersedia: Top 5 Eropa + beberapa liga lain via thestatsdontlie.com.',
      'Liga Indonesia & Second divisions tidak punya xG — model fallback ke goals saja.',
      'Jalankan tiap minggu atau setelah matchweek selesai.',
    ],
  },
  {
    id: 3,
    icon: BarChart2,
    color: 'text-violet-500',
    bg: 'bg-violet-500/10',
    border: 'border-violet-500/20',
    title: 'Scrape Statistik Pemain',
    description: 'Data pemain dari WhoScored untuk inject ke prompt LLM.',
    endpoints: [
      { method: 'POST', path: '/api/scrape/whoscored/team?team=Manchester City', desc: 'Scrape satu tim (perlu ada di WHOSCORED_TEAMS)' },
      { method: 'POST', path: '/api/scrape/whoscored/url/{match_id}', desc: 'Set URL match preview WhoScored dulu' },
      { method: 'POST', path: '/api/scrape/whoscored/match/{match_id}', desc: 'Scrape kedua tim sekaligus via match URL' },
    ],
    notes: [
      'WhoScored pakai AngularJS — butuh Playwright Firefox (lambat, ~30 detik/tab).',
      'Scrape pemain opsional — lineup Sofascore lebih penting.',
      'Data pemain meliputi: rating, goals, assists, key passes, tackles, xG.',
    ],
  },
  {
    id: 4,
    icon: Users,
    color: 'text-orange-500',
    bg: 'bg-orange-500/10',
    border: 'border-orange-500/20',
    title: 'Scrape Lineup & H2H',
    description: 'Ambil lineup starting XI + head-to-head dari Sofascore. Tersedia ~1 jam sebelum kickoff.',
    endpoints: [
      { method: 'POST', path: '/api/scrape/sofascore/{match_id}', desc: 'Scrape lineup + H2H + match stats' },
      { method: 'GET', path: '/api/scrape/sofascore/{match_id}', desc: 'Ambil data lineup yang sudah tersimpan' },
    ],
    notes: [
      'Lineup tersedia sekitar 1 jam sebelum kickoff — jangan terlalu awal.',
      'sofascore_event_id dari lineup ini WAJIB ada sebelum scrape odds.',
      'H2H otomatis di-scrape bersamaan dengan lineup.',
      'Jika Sofascore gagal, coba FotMob untuk lineup terakhir (Championship/League One/Two).',
    ],
  },
  {
    id: 5,
    icon: DollarSign,
    color: 'text-yellow-500',
    bg: 'bg-yellow-500/10',
    border: 'border-yellow-500/20',
    title: 'Scrape Odds',
    description: 'Ambil odds bet365 via Sofascore. WAJIB scrape lineup dulu.',
    endpoints: [
      { method: 'POST', path: '/api/scrape/odds/{match_id}', desc: 'Scrape odds satu match' },
      { method: 'POST', path: '/api/scrape/odds/all', desc: 'Scrape odds semua match scheduled' },
    ],
    notes: [
      'Lineup harus ada terlebih dahulu (sofascore_event_id diperlukan).',
      'Jika odds tidak muncul, cek apakah lineup sudah di-scrape.',
      'Value bet threshold: edge ≥ 7% vs implied probability pasar.',
      'Bulk scrape via CLI: venv/bin/python bulk_scrape_odds.py --limit 50',
    ],
    warning: 'Cloudflare memblokir request langsung — fetch odds dijalankan dalam browser context Playwright.',
  },
  {
    id: 6,
    icon: Ticket,
    color: 'text-pink-500',
    bg: 'bg-pink-500/10',
    border: 'border-pink-500/20',
    title: 'Scrape Forebet (Opsional)',
    description: 'Ambil probabilitas Poisson dari Forebet sebagai referensi tambahan.',
    endpoints: [
      { method: 'POST', path: '/api/scrape/forebet/{match_id}', desc: 'Body: {"url": "https://www.forebet.com/..."}' },
      { method: 'GET', path: '/api/scrape/forebet/{match_id}', desc: 'Ambil data Forebet yang sudah tersimpan' },
    ],
    notes: [
      'URL harus diisi manual — paste URL dari forebet.com.',
      'Data: prob 1X2, predicted score, O/U%, BTTS%, form, H2H.',
      'Di-inject ke prompt LLM sebagai referensi algoritmik independen.',
    ],
  },
  {
    id: 7,
    icon: Brain,
    color: 'text-cyan-500',
    bg: 'bg-cyan-500/10',
    border: 'border-cyan-500/20',
    title: 'Generate Prediksi',
    description: 'Jalankan pipeline prediksi. Polling task_id hingga selesai.',
    endpoints: [
      { method: 'POST', path: '/api/predict/{match_id}', desc: 'Trigger prediksi (return task_id)' },
      { method: 'GET', path: '/api/predict/task/{task_id}', desc: 'Poll status (pending/running/done/error)' },
    ],
    notes: [
      'Pipeline: Ensemble matrix (NB 65% + Poisson 35% + Dixon-Coles) → GAP score → LLM Turn 1 → PySelect.',
      'LLM hanya menentukan arah (Home/Draw/Away) — semua kalkulasi edge & confidence dilakukan Python.',
      'Timeout: 25 menit (untuk model dengan think block seperti DeepSeek-R1).',
      'Max 2 prediksi berjalan bersamaan (ThreadPoolExecutor).',
      'Bad-form gate: jika home L5 ≤1 menang + lam_gap <1.0, pick di-override ke Away/Draw.',
    ],
  },
  {
    id: 8,
    icon: FlaskConical,
    color: 'text-rose-500',
    bg: 'bg-rose-500/10',
    border: 'border-rose-500/20',
    title: 'Backtest & Evaluasi',
    description: 'Re-run prediksi pada match yang sudah selesai untuk evaluasi model.',
    endpoints: [
      { method: 'GET', path: '/api/accuracy', desc: 'Statistik akurasi per market' },
      { method: 'GET', path: '/api/backtest', desc: 'Hasil backtest per confidence bucket' },
    ],
    notes: [
      'Script CLI: python -u backtest_25.py (3 bucket: LOW ≥0.66, MEDIUM 0.62–0.65, HIGH <0.62).',
      'Quarter-ball AH: half win/half lose = None (tidak dievaluasi).',
      'Refit GAP: POST /api/gap/fit dan POST /api/gap/fit/btts (min 30 sampel).',
    ],
  },
]

const tips = [
  {
    icon: CheckCircle2,
    color: 'text-emerald-500',
    title: 'Urutan Ideal per Match',
    content: 'Scrape Jadwal → xG/Stats → Lineup (H-1 jam) → Odds → Prediksi',
  },
  {
    icon: AlertCircle,
    color: 'text-yellow-500',
    title: 'Lineup Dulu, Baru Odds',
    content: 'sofascore_event_id dari lineup WAJIB ada sebelum scrape odds. Tanpa ini odds tidak bisa diambil.',
  },
  {
    icon: Info,
    color: 'text-blue-500',
    title: 'Model Default',
    content: 'qwen3.5:4b (3.4GB, GPU penuh di GTX 1650 4GB). Ganti model via param "model" di POST /api/predict/{id}.',
  },
  {
    icon: Info,
    color: 'text-violet-500',
    title: 'Liga tanpa xG',
    content: 'Championship, League One/Two, La Liga 2, Serie B, 2. Bundesliga, Ligue 2, Liga 1/2 Indonesia — model fallback ke goals per match.',
  },
]
</script>

<template>
  <div class="max-w-4xl mx-auto px-6 py-8 space-y-10">
    <!-- Header -->
    <div class="flex items-start justify-between gap-4">
      <div>
        <h1 class="text-2xl font-bold text-foreground">Manual Book</h1>
        <p class="text-sm text-muted-foreground mt-1">
          Panduan lengkap alur kerja ftbl-tools — dari scrape jadwal hingga generate prediksi.
        </p>
      </div>
      <!-- Walkthrough trigger -->
      <button
        class="shrink-0 flex items-center gap-2.5 px-5 py-3 rounded-2xl font-semibold text-sm bg-[#111FA2] text-white hover:bg-[#0d1880] active:scale-95 transition-all shadow-lg shadow-[#111FA2]/25"
        @click="handleStartTour"
      >
        <Play class="w-4 h-4 fill-white" />
        Mulai Walkthrough
      </button>
    </div>

    <!-- Quick Tips -->
    <div class="grid grid-cols-1 sm:grid-cols-2 gap-3">
      <div
        v-for="tip in tips"
        :key="tip.title"
        class="flex gap-3 p-4 rounded-xl border border-border bg-card"
      >
        <component :is="tip.icon" class="w-4 h-4 mt-0.5 shrink-0" :class="tip.color" />
        <div>
          <p class="text-xs font-semibold text-foreground">{{ tip.title }}</p>
          <p class="text-xs text-muted-foreground mt-0.5 leading-relaxed">{{ tip.content }}</p>
        </div>
      </div>
    </div>

    <!-- Alur Singkat -->
    <div>
      <h2 class="text-sm font-bold uppercase tracking-wider text-muted-foreground/60 mb-3">Alur Kerja</h2>
      <div class="flex flex-wrap items-center gap-1 text-xs text-muted-foreground">
        <template v-for="(step, i) in steps" :key="step.id">
          <div
            class="flex items-center gap-1.5 px-3 py-1.5 rounded-full border font-medium"
            :class="[step.bg, step.border, step.color]"
          >
            <component :is="step.icon" class="w-3 h-3" />
            <span>{{ step.id }}. {{ step.title.split(' ')[0] }} {{ step.title.split(' ')[1] ?? '' }}</span>
          </div>
          <ChevronRight v-if="i < steps.length - 1" class="w-3 h-3 text-muted-foreground/30 shrink-0" />
        </template>
      </div>
    </div>

    <!-- Steps -->
    <div class="space-y-6">
      <h2 class="text-sm font-bold uppercase tracking-wider text-muted-foreground/60">Langkah Detail</h2>

      <div
        v-for="step in steps"
        :key="step.id"
        class="rounded-2xl border bg-card overflow-hidden"
        :class="step.border"
      >
        <!-- Step Header -->
        <div class="flex items-start gap-4 p-5 border-b" :class="[step.bg, step.border]">
          <div class="flex items-center justify-center w-8 h-8 rounded-full shrink-0" :class="step.bg">
            <component :is="step.icon" class="w-4 h-4" :class="step.color" />
          </div>
          <div>
            <div class="flex items-center gap-2">
              <span class="text-xs font-bold uppercase tracking-wider" :class="step.color">
                Langkah {{ step.id }}
              </span>
            </div>
            <h3 class="text-sm font-bold text-foreground mt-0.5">{{ step.title }}</h3>
            <p class="text-xs text-muted-foreground mt-1">{{ step.description }}</p>
          </div>
        </div>

        <!-- Endpoints -->
        <div class="p-5 space-y-4">
          <div>
            <p class="text-xs font-semibold text-muted-foreground/60 uppercase tracking-wider mb-2">API Endpoints</p>
            <div class="space-y-1.5">
              <div
                v-for="ep in step.endpoints"
                :key="ep.path"
                class="flex items-start gap-2 text-xs"
              >
                <span
                  class="shrink-0 font-bold px-1.5 py-0.5 rounded text-[10px] font-mono"
                  :class="ep.method === 'POST' ? 'bg-emerald-500/10 text-emerald-600' : 'bg-blue-500/10 text-blue-600'"
                >
                  {{ ep.method }}
                </span>
                <code class="font-mono text-foreground/80 shrink-0">{{ ep.path }}</code>
                <span class="text-muted-foreground">— {{ ep.desc }}</span>
              </div>
            </div>
          </div>

          <!-- Warning -->
          <div
            v-if="step.warning"
            class="flex gap-2 p-3 rounded-lg bg-yellow-500/10 border border-yellow-500/20 text-xs text-yellow-700 dark:text-yellow-400"
          >
            <AlertCircle class="w-3.5 h-3.5 mt-0.5 shrink-0" />
            <span>{{ step.warning }}</span>
          </div>

          <!-- Notes -->
          <div>
            <p class="text-xs font-semibold text-muted-foreground/60 uppercase tracking-wider mb-2">Catatan</p>
            <ul class="space-y-1">
              <li
                v-for="note in step.notes"
                :key="note"
                class="flex items-start gap-2 text-xs text-muted-foreground"
              >
                <span class="mt-1.5 w-1 h-1 rounded-full bg-muted-foreground/40 shrink-0" />
                {{ note }}
              </li>
            </ul>
          </div>
        </div>
      </div>
    </div>

    <!-- Confidence Table -->
    <div class="rounded-2xl border border-border bg-card overflow-hidden">
      <div class="px-5 py-4 border-b border-border bg-muted/20">
        <h3 class="text-sm font-bold text-foreground">Tabel Kalibrasi Confidence</h3>
        <p class="text-xs text-muted-foreground mt-0.5">Confidence ditentukan Python berdasarkan probabilitas model + edge vs pasar.</p>
      </div>
      <div class="overflow-x-auto">
        <table class="w-full text-xs">
          <thead>
            <tr class="border-b border-border bg-muted/10">
              <th class="text-left px-5 py-2.5 font-semibold text-muted-foreground">Kondisi</th>
              <th class="text-right px-5 py-2.5 font-semibold text-muted-foreground">Confidence</th>
            </tr>
          </thead>
          <tbody class="divide-y divide-border">
            <tr v-for="row in [
              { cond: 'P ≥ 70% + edge ≥ 8pp', conf: '0.76', color: 'text-emerald-600' },
              { cond: 'P ≥ 70%', conf: '0.73', color: 'text-emerald-500' },
              { cond: 'P ≥ 62% + edge ≥ 6pp', conf: '0.70', color: 'text-blue-500' },
              { cond: 'P ≥ 60%', conf: '0.67', color: 'text-blue-400' },
              { cond: 'P ≥ 55% + edge ≥ 5pp', conf: '0.65', color: 'text-yellow-500' },
              { cond: 'P ≥ 50% + edge ≥ 4pp', conf: '0.62', color: 'text-orange-400' },
              { cond: 'Lainnya', conf: '0.55', color: 'text-muted-foreground' },
            ]" :key="row.cond" class="hover:bg-muted/20 transition-colors">
              <td class="px-5 py-2.5 text-foreground/80">{{ row.cond }}</td>
              <td class="px-5 py-2.5 text-right font-mono font-bold" :class="row.color">{{ row.conf }}</td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>

    <!-- Model Info -->
    <div class="rounded-2xl border border-border bg-card p-5 space-y-3">
      <h3 class="text-sm font-bold text-foreground">Model & Matematika</h3>
      <div class="grid grid-cols-1 sm:grid-cols-2 gap-3 text-xs text-muted-foreground">
        <div class="space-y-1">
          <p class="font-semibold text-foreground/80">Ensemble Matrix</p>
          <p>NB 65% + Poisson 35% + Dixon-Coles correction</p>
          <p class="text-[11px] opacity-60">Cup: NB 45% + Poisson 55%, rho=0.14</p>
        </div>
        <div class="space-y-1">
          <p class="font-semibold text-foreground/80">GAP Model</p>
          <p>Wheatcroft 2020 — prediksi O/U dan BTTS</p>
          <p class="text-[11px] opacity-60">Refit: POST /api/gap/fit dan /api/gap/fit/btts</p>
        </div>
        <div class="space-y-1">
          <p class="font-semibold text-foreground/80">AH Quarter-ball</p>
          <p>Effective P = avg(P_low, P_high) adjacent lines</p>
          <p class="text-[11px] opacity-60">Integer line: P_win + P_push × 0.5</p>
        </div>
        <div class="space-y-1">
          <p class="font-semibold text-foreground/80">Bad-form Gate</p>
          <p>Override ke Away/Draw jika home L5 ≤1 menang + lam_gap &lt; 1.0 + ph &lt; 60%</p>
        </div>
      </div>
    </div>
  </div>
</template>
