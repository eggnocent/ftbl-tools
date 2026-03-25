import { useState, useEffect, useRef } from "react"
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query"
import { getMatches, getLeagues, scrapeEspnAll, scrapeSofascoreStatsContinent, scrapeSofascoreStatsAllContinents, predictBatch, scrapeForebetAuto, getForebetAutoTask, scrapeWhoScoredAuto, computeXgAll, getNtCompetitions, scrapeNtFixtures, scrapeNtStats } from "../api/client"
import MatchCard from "../components/MatchCard"
import Pagination from "../components/Pagination"
import { useCart } from "../contexts/CartContext"

const PAGE_SIZE = 15

const DAYS_OPTIONS = [
  { label: "Hari ini", value: 1, from: 0 },
  { label: "Besok",    value: 1, from: 1 },
  { label: "3 hari",  value: 3, from: 0 },
  { label: "7 hari",  value: 7, from: 0 },
  { label: "Semua",   value: 30, from: 0 },
]

const HOUR_OPTIONS = [
  { label: "Semua", start: null, end: null },
  { label: "00–03", start: 0,  end: 3  },
  { label: "03–06", start: 3,  end: 6  },
  { label: "06–09", start: 6,  end: 9  },
  { label: "09–12", start: 9,  end: 12 },
  { label: "12–15", start: 12, end: 15 },
  { label: "15–18", start: 15, end: 18 },
  { label: "18–21", start: 18, end: 21 },
  { label: "21–24", start: 21, end: 24 },
]

export default function Dashboard() {
  const [league, setLeague] = useState("")
  const [daysAhead, setDaysAhead] = useState(7)
  const [daysFrom, setDaysFrom] = useState(0)
  const [hourFilter, setHourFilter] = useState({ start: null, end: null })
  const [status, setStatus] = useState("scheduled")
  const [teamSearch, setTeamSearch] = useState("")
  const [page, setPage] = useState(1)
  const [scrapeCountdown, setScrapeCountdown] = useState(null)
  const [statsMenuOpen, setStatsMenuOpen] = useState(false)
  const [scrapingContinent, setScrapingContinent] = useState(null)
  const countdownRef = useRef(null)
  const qc = useQueryClient()
  const { cartItems, setIsDrawerOpen, isGenerating } = useCart()

  useEffect(() => {
    if (!statsMenuOpen) return
    const close = () => setStatsMenuOpen(false)
    const timer = setTimeout(() => document.addEventListener("click", close, { once: true }), 0)
    return () => { clearTimeout(timer); document.removeEventListener("click", close) }
  }, [statsMenuOpen])
  const cartTotal = cartItems.length

  // Auto-refresh countdown setelah scrape
  const startCountdown = (seconds) => {
    setScrapeCountdown(seconds)
    clearInterval(countdownRef.current)
    countdownRef.current = setInterval(() => {
      setScrapeCountdown((prev) => {
        if (prev <= 1) {
          clearInterval(countdownRef.current)
          qc.invalidateQueries({ queryKey: ["matches"] })
          return null
        }
        return prev - 1
      })
    }, 1000)
  }

  useEffect(() => () => {
    clearInterval(countdownRef.current)
    clearInterval(forebetPollRef.current)
  }, [])

  const { data: leagueGroups = [] } = useQuery({
    queryKey: ["leagues"],
    queryFn: getLeagues,
  })

  // Flatten all competitions for the filter dropdown + helper
  const allCompetitions = leagueGroups.flatMap((g) => g.competitions)

  const { data: matches = [], isLoading, isError } = useQuery({
    queryKey: ["matches", { league, daysAhead, daysFrom, status, hourFilter }],
    queryFn: () =>
      getMatches({
        league: league || undefined,
        status,
        days_ahead: daysAhead,
        days_from: daysFrom,
        hour_from: hourFilter.start ?? undefined,
        hour_to: hourFilter.end ?? undefined,
      }),
  })

  // Reset ke halaman 1 saat filter berubah
  useEffect(() => { setPage(1) }, [league, daysAhead, status, teamSearch])

  const filteredMatches = teamSearch.trim()
    ? matches.filter((m) => {
        const q = teamSearch.toLowerCase()
        return m.home_team.toLowerCase().includes(q) || m.away_team.toLowerCase().includes(q)
      })
    : matches

  const totalPages = Math.ceil(filteredMatches.length / PAGE_SIZE)
  const pagedMatches = filteredMatches.slice((page - 1) * PAGE_SIZE, page * PAGE_SIZE)

  const scrapeAll = useMutation({
    mutationFn: scrapeEspnAll,
    onSuccess: () => startCountdown(60),
  })

  const scrapeStats = useMutation({
    mutationFn: (continent) => scrapeSofascoreStatsContinent(continent),
    onMutate: (continent) => setScrapingContinent(continent),
    onSettled: () => { setScrapingContinent(null); setStatsMenuOpen(false); startCountdown(300) },
  })

  const scrapeAllContinents = useMutation({
    mutationFn: scrapeSofascoreStatsAllContinents,
    onMutate: () => setScrapingContinent("all"),
    onSettled: () => { setScrapingContinent(null); setStatsMenuOpen(false); startCountdown(300) },
  })

  const computeXg = useMutation({
    mutationFn: computeXgAll,
    onSettled: () => setStatsMenuOpen(false),
  })

  const CONTINENT_OPTIONS = [
    { key: "europe",   label: "🌍 Eropa" },
    { key: "asia",     label: "🌏 Asia" },
    { key: "americas", label: "🌎 Amerika" },
  ]

  const batchPredict = useMutation({
    mutationFn: () => predictBatch(daysAhead, league || null),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["matches"] }),
  })

  const [forebetProgress, setForebetProgress] = useState(null)
  const [forebetMenuOpen, setForebetMenuOpen] = useState(false)
  const forebetPollRef = useRef(null)

  useEffect(() => {
    if (!forebetMenuOpen) return
    const close = () => setForebetMenuOpen(false)
    const timer = setTimeout(() => document.addEventListener("click", close, { once: true }), 0)
    return () => { clearTimeout(timer); document.removeEventListener("click", close) }
  }, [forebetMenuOpen])

  const forebetAuto = useMutation({
    mutationFn: ({ daysFrom }) => scrapeForebetAuto(0, daysFrom),
    onSuccess: (data) => {
      const taskId = data?.task_id
      if (!taskId) return
      setForebetProgress({ status: "processing", scraped: 0, matched: 0, total: 0, failed: 0 })
      let tries = 0
      forebetPollRef.current = setInterval(async () => {
        tries++
        try {
          const task = await getForebetAutoTask(taskId)
          setForebetProgress(task)
          if (task?.status === "done" || task?.status === "error" || tries >= 60) {
            clearInterval(forebetPollRef.current)
          }
        } catch {
          clearInterval(forebetPollRef.current)
        }
      }, 3000)
    },
  })

  const whoScoredAuto = useMutation({ mutationFn: () => scrapeWhoScoredAuto(3) })

  const [ntMenuOpen, setNtMenuOpen] = useState(false)
  const [ntAction, setNtAction] = useState(null) // "fixtures" | "stats"
  useEffect(() => {
    if (!ntMenuOpen) return
    const close = () => setNtMenuOpen(false)
    const timer = setTimeout(() => document.addEventListener("click", close, { once: true }), 0)
    return () => { clearTimeout(timer); document.removeEventListener("click", close) }
  }, [ntMenuOpen])

  const { data: ntData } = useQuery({ queryKey: ["nt-competitions"], queryFn: getNtCompetitions })
  const NT_COMPS = ntData?.competitions ?? []

  const scrapeNtFix = useMutation({
    mutationFn: (comp) => scrapeNtFixtures(comp, 60),
    onSuccess: () => { setNtAction(null); startCountdown(30) },
  })
  const scrapeNtSt = useMutation({
    mutationFn: (comp) => scrapeNtStats(comp),
    onSuccess: () => { setNtAction(null); startCountdown(10) },
  })

  return (
    <div>
      {/* Header */}
      <div className="flex items-center justify-between mb-6">
        <div>
          <h1 className="text-2xl font-bold text-white">Dashboard</h1>
          <p className="text-gray-400 text-sm mt-1">
            {filteredMatches.length} pertandingan ditemukan
            {teamSearch.trim() && <span className="text-gray-500"> (dari {matches.length})</span>}
          </p>
        </div>
        <div className="flex gap-2">
          <button
            className="btn-ghost"
            onClick={() => scrapeAll.mutate()}
            disabled={scrapeAll.isPending || scrapeStats.isPending}
          >
            {scrapeAll.isPending ? "Scraping..." : "🔄 Scrape Fixtures"}
          </button>
          <div className="relative">
            <button
              className="btn-ghost"
              onClick={() => setNtMenuOpen((v) => !v)}
              disabled={scrapeNtFix.isPending || scrapeNtSt.isPending}
            >
              {scrapeNtFix.isPending ? "Scraping NT..." : scrapeNtSt.isPending ? "Stats NT..." : "🌍 Timnas ▾"}
            </button>
            {ntMenuOpen && (
              <div className="absolute left-0 mt-1 w-64 bg-gray-800 border border-gray-700 rounded shadow-lg z-50 max-h-96 overflow-y-auto">
                {ntAction === null ? (
                  <>
                    <div className="px-4 py-2 text-xs text-gray-400 border-b border-gray-700">Pilih aksi:</div>
                    <button
                      className="w-full text-left px-4 py-2 text-sm text-cyan-300 hover:bg-gray-700 border-b border-gray-700"
                      onClick={(e) => { e.stopPropagation(); setNtAction("fixtures") }}
                    >
                      📅 Scrape Fixtures
                    </button>
                    <button
                      className="w-full text-left px-4 py-2 text-sm text-yellow-300 hover:bg-gray-700"
                      onClick={(e) => { e.stopPropagation(); setNtAction("stats") }}
                    >
                      📊 Scrape Stats (Sofascore)
                    </button>
                  </>
                ) : (
                  <>
                    <div className="px-4 py-2 text-xs text-gray-400 border-b border-gray-700 flex justify-between">
                      <span>Pilih kompetisi:</span>
                      <button className="text-gray-500 hover:text-white" onClick={(e) => { e.stopPropagation(); setNtAction(null) }}>← Kembali</button>
                    </div>
                    {NT_COMPS.map((comp) => (
                      <button
                        key={comp}
                        className="w-full text-left px-4 py-2 text-sm text-gray-200 hover:bg-gray-700"
                        onClick={() => {
                          setNtMenuOpen(false)
                          if (ntAction === "fixtures") scrapeNtFix.mutate(comp)
                          else scrapeNtSt.mutate(comp)
                          setNtAction(null)
                        }}
                      >
                        {comp}
                      </button>
                    ))}
                  </>
                )}
              </div>
            )}
          </div>
          <div className="relative">
            <button
              className="btn-ghost"
              onClick={() => setStatsMenuOpen((v) => !v)}
              disabled={scrapeAll.isPending || scrapeStats.isPending || scrapeAllContinents.isPending}
            >
              {scrapeAllContinents.isPending
                ? "Scraping semua benua..."
                : scrapeStats.isPending
                ? `Scraping ${scrapingContinent}...`
                : "📊 Scrape Statistik ▾"}
            </button>
            {statsMenuOpen && (
              <div className="absolute right-0 mt-1 w-48 bg-gray-800 border border-gray-700 rounded shadow-lg z-50">
                <button
                  className="w-full text-left px-4 py-2 text-sm text-cyan-300 hover:bg-gray-700 border-b border-gray-700 font-medium"
                  onClick={() => computeXg.mutate()}
                  disabled={computeXg.isPending || scrapeStats.isPending || scrapeAllContinents.isPending}
                  title="Hitung ulang xG venue split + var_goals dari MatchStatistics yang sudah ada"
                >
                  {computeXg.isPending ? "Menghitung..." : "🧮 Hitung xG (dari Match Stats)"}
                </button>
                <button
                  className="w-full text-left px-4 py-2 text-sm text-yellow-300 hover:bg-gray-700 border-b border-gray-700 font-medium"
                  onClick={() => scrapeAllContinents.mutate()}
                  disabled={scrapeStats.isPending || scrapeAllContinents.isPending || computeXg.isPending}
                >
                  🌐 Semua Benua
                </button>
                {CONTINENT_OPTIONS.map((opt) => (
                  <button
                    key={opt.key}
                    className="w-full text-left px-4 py-2 text-sm text-gray-200 hover:bg-gray-700"
                    onClick={() => scrapeStats.mutate(opt.key)}
                    disabled={scrapeStats.isPending || scrapeAllContinents.isPending}
                  >
                    {opt.label}
                  </button>
                ))}
              </div>
            )}
          </div>
          <div className="relative">
            <button
              className="btn-ghost"
              onClick={() => setForebetMenuOpen((v) => !v)}
              disabled={forebetAuto.isPending || forebetProgress?.status === "processing"}
            >
              {forebetAuto.isPending || forebetProgress?.status === "processing"
                ? `🔮 ${forebetProgress?.scraped ?? 0}/${forebetProgress?.matched ?? 0} scraped...`
                : "🔮 Forebet Auto ▾"}
            </button>
            {forebetMenuOpen && (
              <div className="absolute right-0 mt-1 w-36 bg-gray-800 border border-gray-700 rounded shadow-lg z-50">
                {[
                  { label: "📅 Hari ini", daysFrom: 0 },
                  { label: "📅 Besok",    daysFrom: 1 },
                ].map((opt) => (
                  <button
                    key={opt.label}
                    className="w-full text-left px-4 py-2 text-sm text-gray-200 hover:bg-gray-700"
                    onClick={() => {
                      setForebetMenuOpen(false)
                      setForebetProgress(null)
                      forebetAuto.mutate({ daysFrom: opt.daysFrom })
                    }}
                  >
                    {opt.label}
                  </button>
                ))}
              </div>
            )}
          </div>
          <button
            className="btn-ghost"
            onClick={() => whoScoredAuto.mutate()}
            disabled={whoScoredAuto.isPending}
            title="Auto-scrape WhoScored player stats untuk tim di upcoming matches"
          >
            {whoScoredAuto.isPending ? "Scraping..." : "👤 WhoScored Auto"}
          </button>
          {cartTotal > 0 ? (
            <button
              className="btn-primary"
              onClick={() => setIsDrawerOpen(true)}
              disabled={isGenerating}
            >
              {isGenerating ? `🔄 Memproses...` : `🛒 Keranjang (${cartTotal})`}
            </button>
          ) : (
            <button
              className="btn-primary"
              onClick={() => batchPredict.mutate()}
              disabled={batchPredict.isPending}
            >
              {batchPredict.isPending ? "Memproses..." : "⚡ Predict Semua"}
            </button>
          )}
        </div>
      </div>

      {/* Filters */}
      <div className="card mb-6">
        <div className="flex flex-wrap gap-4">
          {/* Search tim */}
          <div className="flex flex-col gap-1">
            <label className="text-xs text-gray-400">Cari Tim</label>
            <div className="relative">
              <input
                type="text"
                value={teamSearch}
                onChange={(e) => setTeamSearch(e.target.value)}
                placeholder="Nama tim..."
                className="bg-gray-800 border border-gray-700 rounded-lg pl-3 pr-8 py-1.5 text-sm text-white placeholder-gray-500 focus:outline-none focus:border-green-600 w-44"
              />
              {teamSearch && (
                <button
                  onClick={() => setTeamSearch("")}
                  className="absolute right-2 top-1/2 -translate-y-1/2 text-gray-500 hover:text-white text-xs"
                >
                  ✕
                </button>
              )}
            </div>
          </div>

          {/* Country + Competition filter */}
          <div className="flex gap-2">
            <div className="flex flex-col gap-1">
              <label className="text-xs text-gray-400">Negara</label>
              <select
                value={league ? (leagueGroups.find((g) => g.competitions.some((c) => c.name === league))?.country ?? "") : ""}
                onChange={(e) => {
                  const country = e.target.value
                  if (!country) { setLeague(""); return }
                  const group = leagueGroups.find((g) => g.country === country)
                  setLeague(group?.competitions[0]?.name ?? "")
                }}
                className="bg-gray-800 border border-gray-700 rounded-lg px-3 py-1.5 text-sm text-white"
              >
                <option value="">Semua</option>
                {leagueGroups.map((g) => (
                  <option key={g.country} value={g.country}>{g.country}</option>
                ))}
              </select>
            </div>
            <div className="flex flex-col gap-1">
              <label className="text-xs text-gray-400">Kompetisi</label>
              <select
                value={league}
                onChange={(e) => setLeague(e.target.value)}
                className="bg-gray-800 border border-gray-700 rounded-lg px-3 py-1.5 text-sm text-white"
              >
                <option value="">Semua Kompetisi</option>
                {(() => {
                  const selectedCountry = leagueGroups.find((g) => g.competitions.some((c) => c.name === league))?.country
                  const groups = selectedCountry
                    ? leagueGroups.filter((g) => g.country === selectedCountry)
                    : leagueGroups
                  return groups.map((g) => (
                    <optgroup key={g.country} label={g.country}>
                      {g.competitions.map((c) => (
                        <option key={c.name} value={c.name}>
                          {c.name}{c.is_cup ? " 🏆" : ""}
                        </option>
                      ))}
                    </optgroup>
                  ))
                })()}
              </select>
            </div>
          </div>

          {/* Rentang waktu */}
          <div className="flex flex-col gap-1">
            <label className="text-xs text-gray-400">Rentang</label>
            <div className="flex gap-1">
              {DAYS_OPTIONS.map((opt) => (
                <button
                  key={opt.label}
                  className={`btn text-xs px-3 py-1.5 ${
                    daysAhead === opt.value && daysFrom === opt.from
                      ? "bg-green-700 text-white"
                      : "bg-gray-800 text-gray-300 hover:bg-gray-700"
                  }`}
                  onClick={() => { setDaysAhead(opt.value); setDaysFrom(opt.from) }}
                >
                  {opt.label}
                </button>
              ))}
            </div>
          </div>

          {/* Filter jam */}
          <div className="flex flex-col gap-1">
            <label className="text-xs text-gray-400">Jam (WIB)</label>
            <div className="flex flex-wrap gap-1">
              {HOUR_OPTIONS.map((opt) => (
                <button
                  key={opt.label}
                  className={`btn text-xs px-2 py-1.5 ${
                    hourFilter.start === opt.start && hourFilter.end === opt.end
                      ? "bg-blue-700 text-white"
                      : "bg-gray-800 text-gray-300 hover:bg-gray-700"
                  }`}
                  onClick={() => setHourFilter({ start: opt.start, end: opt.end })}
                >
                  {opt.label}
                </button>
              ))}
            </div>
          </div>

          {/* Status */}
          <div className="flex flex-col gap-1">
            <label className="text-xs text-gray-400">Status</label>
            <div className="flex gap-1">
              {["scheduled", "finished"].map((s) => (
                <button
                  key={s}
                  className={`btn text-xs px-3 py-1.5 ${
                    status === s
                      ? "bg-green-700 text-white"
                      : "bg-gray-800 text-gray-300 hover:bg-gray-700"
                  }`}
                  onClick={() => setStatus(s)}
                >
                  {s === "scheduled" ? "Upcoming" : "Selesai"}
                </button>
              ))}
            </div>
          </div>
        </div>

        {/* Feedback scrape/predict */}
        {(scrapeAll.isSuccess || scrapeStats.isSuccess) && scrapeCountdown !== null && (
          <p className="text-green-400 text-xs mt-3">
            ✓ Scraping berjalan... auto-refresh dalam{" "}
            <span className="font-bold">{scrapeCountdown}s</span>
          </p>
        )}
        {(scrapeAll.isSuccess || scrapeStats.isSuccess) && scrapeCountdown === null && (
          <p className="text-green-400 text-xs mt-3">✓ Data diperbarui</p>
        )}
        {scrapeStats.isError && (
          <p className="text-red-400 text-xs mt-3">
            ✗ Gagal scrape statistik: {scrapeStats.error?.response?.data?.detail ?? scrapeStats.error?.message ?? "Unknown error"}
          </p>
        )}
        {computeXg.isSuccess && (
          <p className="text-cyan-400 text-xs mt-3">
            ✓ xG dihitung: {computeXg.data?.teams_updated ?? 0} tim diperbarui ({computeXg.data?.leagues_processed ?? 0} liga)
          </p>
        )}
        {computeXg.isError && (
          <p className="text-red-400 text-xs mt-3">
            ✗ Gagal hitung xG: {computeXg.error?.response?.data?.detail ?? computeXg.error?.message ?? "Unknown error"}
          </p>
        )}

        {forebetProgress?.status === "processing" && (
          <p className="text-blue-400 text-xs mt-3">
            🔮 Forebet: discovered {forebetProgress.total} · matched {forebetProgress.matched} · scraped {forebetProgress.scraped}
            {forebetProgress.failed > 0 && <span className="text-red-400"> · failed {forebetProgress.failed}</span>}
          </p>
        )}
        {forebetProgress?.status === "done" && (
          <p className="text-green-400 text-xs mt-3">
            ✓ Forebet selesai — {forebetProgress.scraped} match di-scrape dari {forebetProgress.matched} yang cocok
            {forebetProgress.failed > 0 && <span className="text-red-400"> ({forebetProgress.failed} gagal)</span>}
          </p>
        )}
        {forebetProgress?.status === "error" && (
          <p className="text-red-400 text-xs mt-3">✗ Forebet auto error: {forebetProgress.error}</p>
        )}
        {forebetAuto.isError && !forebetProgress && (
          <p className="text-red-400 text-xs mt-3">✗ Forebet auto gagal: {forebetAuto.error?.message}</p>
        )}
        {whoScoredAuto.isSuccess && (
          <p className="text-green-400 text-xs mt-3">✓ WhoScored auto-scrape dimulai (background)</p>
        )}
        {whoScoredAuto.isError && (
          <p className="text-red-400 text-xs mt-3">✗ WhoScored auto gagal: {whoScoredAuto.error?.message}</p>
        )}
        {scrapeNtFix.isSuccess && (
          <p className="text-green-400 text-xs mt-3">✓ NT fixtures scraping dimulai (background)</p>
        )}
        {scrapeNtFix.isError && (
          <p className="text-red-400 text-xs mt-3">✗ NT fixtures gagal: {scrapeNtFix.error?.message}</p>
        )}
        {scrapeNtSt.isSuccess && (
          <p className="text-green-400 text-xs mt-3">✓ NT stats scraping dimulai (background)</p>
        )}
        {scrapeNtSt.isError && (
          <p className="text-red-400 text-xs mt-3">✗ NT stats gagal: {scrapeNtSt.error?.message}</p>
        )}

        {batchPredict.isSuccess && (
          <p className="text-green-400 text-xs mt-3">
            ✓ Prediksi selesai: {batchPredict.data?.processed} match diproses
          </p>
        )}
        {batchPredict.isError && (
          <p className="text-red-400 text-xs mt-3">
            ✗{" "}
            {batchPredict.error?.code === "ECONNABORTED"
              ? "Timeout — Ollama terlalu lama. Coba kurangi jumlah match."
              : batchPredict.error?.response?.data?.detail ?? "Gagal batch predict"}
          </p>
        )}
      </div>

      {/* Match grid */}
      {isLoading && (
        <div className="text-center text-gray-500 py-16">Memuat data...</div>
      )}
      {isError && (
        <div className="text-center text-red-400 py-16">
          Gagal memuat data. Pastikan backend berjalan di port 8001.
        </div>
      )}
      {!isLoading && filteredMatches.length === 0 && (
        <div className="text-center text-gray-500 py-16">
          <p className="text-4xl mb-3">📭</p>
          {teamSearch.trim() && matches.length > 0 ? (
            <p>Tidak ada tim yang cocok dengan "<span className="text-white">{teamSearch}</span>".</p>
          ) : (
            <>
              <p>Tidak ada pertandingan ditemukan.</p>
              <p className="text-sm mt-1">Coba klik "Scrape Data" untuk mengambil data terbaru.</p>
            </>
          )}
        </div>
      )}

      <div className="grid grid-cols-1 md:grid-cols-2 xl:grid-cols-3 gap-4">
        {pagedMatches.map((match) => (
          <MatchCard key={match.id} match={match} />
        ))}
      </div>

      <Pagination page={page} totalPages={totalPages} onPageChange={setPage} />
    </div>
  )
}
