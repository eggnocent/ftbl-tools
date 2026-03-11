import { useState, useEffect, useRef } from "react"
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query"
import { getMatches, getLeagues, scrapeEspnAll, scrapeSofascoreStatsAll, predictBatch, scrapeForebetAuto, scrapeWhoScoredAuto } from "../api/client"
import MatchCard from "../components/MatchCard"
import Pagination from "../components/Pagination"
import { useCart } from "../contexts/CartContext"

const PAGE_SIZE = 15

const DAYS_OPTIONS = [
  { label: "Hari ini", value: 1 },
  { label: "3 hari", value: 3 },
  { label: "7 hari", value: 7 },
  { label: "Semua", value: 30 },
]

export default function Dashboard() {
  const [league, setLeague] = useState("")
  const [daysAhead, setDaysAhead] = useState(7)
  const [status, setStatus] = useState("scheduled")
  const [page, setPage] = useState(1)
  const [scrapeCountdown, setScrapeCountdown] = useState(null)
  const countdownRef = useRef(null)
  const qc = useQueryClient()
  const { cartItems, setIsDrawerOpen, isGenerating } = useCart()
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
  }, [])

  const { data: leagueGroups = [] } = useQuery({
    queryKey: ["leagues"],
    queryFn: getLeagues,
  })

  // Flatten all competitions for the filter dropdown + helper
  const allCompetitions = leagueGroups.flatMap((g) => g.competitions)

  const { data: matches = [], isLoading, isError } = useQuery({
    queryKey: ["matches", { league, daysAhead, status }],
    queryFn: () =>
      getMatches({
        league: league || undefined,
        status,
        days_ahead: daysAhead,
      }),
  })

  // Reset ke halaman 1 saat filter berubah
  useEffect(() => { setPage(1) }, [league, daysAhead, status])

  const totalPages = Math.ceil(matches.length / PAGE_SIZE)
  const pagedMatches = matches.slice((page - 1) * PAGE_SIZE, page * PAGE_SIZE)

  const scrapeAll = useMutation({
    mutationFn: scrapeEspnAll,
    onSuccess: () => startCountdown(60),
  })

  const scrapeStats = useMutation({
    mutationFn: scrapeSofascoreStatsAll,
    onSuccess: () => startCountdown(300),
  })

  const batchPredict = useMutation({
    mutationFn: () => predictBatch(daysAhead, league || null),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["matches"] }),
  })

  const forebetAuto = useMutation({ mutationFn: () => scrapeForebetAuto(1) })
  const whoScoredAuto = useMutation({ mutationFn: () => scrapeWhoScoredAuto(3) })

  return (
    <div>
      {/* Header */}
      <div className="flex items-center justify-between mb-6">
        <div>
          <h1 className="text-2xl font-bold text-white">Dashboard</h1>
          <p className="text-gray-400 text-sm mt-1">
            {matches.length} pertandingan ditemukan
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
          <button
            className="btn-ghost"
            onClick={() => scrapeStats.mutate()}
            disabled={scrapeAll.isPending || scrapeStats.isPending}
          >
            {scrapeStats.isPending ? "Scraping..." : "📊 Scrape Statistik"}
          </button>
          <button
            className="btn-ghost"
            onClick={() => forebetAuto.mutate()}
            disabled={forebetAuto.isPending}
            title="Auto-discover & scrape Forebet untuk hari ini + besok"
          >
            {forebetAuto.isPending ? "Discovering..." : "🔮 Forebet Auto"}
          </button>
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
                  key={opt.value}
                  className={`btn text-xs px-3 py-1.5 ${
                    daysAhead === opt.value
                      ? "bg-green-700 text-white"
                      : "bg-gray-800 text-gray-300 hover:bg-gray-700"
                  }`}
                  onClick={() => setDaysAhead(opt.value)}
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

        {forebetAuto.isSuccess && (
          <p className="text-green-400 text-xs mt-3">✓ Forebet auto-scrape dimulai (background)</p>
        )}
        {forebetAuto.isError && (
          <p className="text-red-400 text-xs mt-3">✗ Forebet auto gagal: {forebetAuto.error?.message}</p>
        )}
        {whoScoredAuto.isSuccess && (
          <p className="text-green-400 text-xs mt-3">✓ WhoScored auto-scrape dimulai (background)</p>
        )}
        {whoScoredAuto.isError && (
          <p className="text-red-400 text-xs mt-3">✗ WhoScored auto gagal: {whoScoredAuto.error?.message}</p>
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
      {!isLoading && matches.length === 0 && (
        <div className="text-center text-gray-500 py-16">
          <p className="text-4xl mb-3">📭</p>
          <p>Tidak ada pertandingan ditemukan.</p>
          <p className="text-sm mt-1">Coba klik "Scrape Data" untuk mengambil data terbaru.</p>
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
