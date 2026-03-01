import { useState, useEffect, useRef } from "react"
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query"
import { getMatches, getLeagues, scrapeEspnAll, scrapeUnderstatAll, predictBatch, predictMatch, getPredictStatus } from "../api/client"
import MatchCard from "../components/MatchCard"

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
  const [scrapeCountdown, setScrapeCountdown] = useState(null)
  const [cartIds, setCartIds] = useState(new Set())
  const [cartTasks, setCartTasks] = useState({})
  const [cartDone, setCartDone] = useState(0)
  const [isCartGenerating, setIsCartGenerating] = useState(false)
  const countdownRef = useRef(null)
  const cartPollRef = useRef(null)
  const qc = useQueryClient()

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
    clearInterval(cartPollRef.current)
  }, [])

  const { data: leagues = [] } = useQuery({
    queryKey: ["leagues"],
    queryFn: getLeagues,
  })

  const { data: matches = [], isLoading, isError } = useQuery({
    queryKey: ["matches", { league, daysAhead, status }],
    queryFn: () =>
      getMatches({
        league: league || undefined,
        status,
        days_ahead: daysAhead,
      }),
  })

  const scrapeAll = useMutation({
    mutationFn: scrapeEspnAll,
    onSuccess: () => startCountdown(60),
  })

  const scrapeStats = useMutation({
    mutationFn: scrapeUnderstatAll,
    onSuccess: () => startCountdown(300), // Understat ~4-5 menit
  })

  const batchPredict = useMutation({
    mutationFn: () => predictBatch(daysAhead, league || null),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["matches"] }),
  })

  const toggleCart = (id) => {
    setCartIds((prev) => {
      const next = new Set(prev)
      if (next.has(id)) next.delete(id)
      else next.add(id)
      return next
    })
  }

  const clearCart = () => setCartIds(new Set())

  const generateCart = async () => {
    if (cartIds.size === 0) return
    setIsCartGenerating(true)
    setCartDone(0)

    // Submit semua sekaligus (paralel)
    const taskMap = {}
    await Promise.all([...cartIds].map(async (matchId) => {
      try {
        const { task_id } = await predictMatch(matchId)
        taskMap[matchId] = { taskId: task_id, status: "processing" }
      } catch {
        taskMap[matchId] = { taskId: null, status: "error" }
      }
    }))
    setCartTasks({ ...taskMap })

    // Polling 10s — cek semua pending tasks
    clearInterval(cartPollRef.current)
    cartPollRef.current = setInterval(async () => {
      const pending = Object.entries(taskMap).filter(([, t]) => t.status === "processing")
      if (pending.length === 0) {
        clearInterval(cartPollRef.current)
        setIsCartGenerating(false)
        setCartIds(new Set())
        setCartTasks({})
        qc.invalidateQueries({ queryKey: ["matches"] })
        return
      }
      for (const [matchId, task] of pending) {
        if (!task.taskId) continue
        try {
          const res = await getPredictStatus(task.taskId)
          if (res.status === "done" || res.status === "error") {
            taskMap[matchId].status = res.status
            setCartDone((d) => d + 1)
          }
        } catch {}
      }
      setCartTasks({ ...taskMap })
    }, 10000)
  }

  const cartTotal = cartIds.size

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
            {scrapeStats.isPending ? "Scraping Stats..." : "📊 Scrape Stats"}
          </button>
          <button
            className="btn-primary"
            onClick={cartTotal > 0 ? generateCart : () => batchPredict.mutate()}
            disabled={batchPredict.isPending || isCartGenerating}
          >
            {isCartGenerating
              ? `🔄 ${cartDone}/${cartTotal} selesai`
              : batchPredict.isPending
              ? "Memproses..."
              : cartTotal > 0
              ? `⚡ Generate (${cartTotal})`
              : "⚡ Predict Semua"}
          </button>
        </div>
      </div>

      {/* Filters */}
      <div className="card mb-6">
        <div className="flex flex-wrap gap-4">
          {/* Liga filter */}
          <div className="flex flex-col gap-1">
            <label className="text-xs text-gray-400">Liga</label>
            <select
              value={league}
              onChange={(e) => setLeague(e.target.value)}
              className="bg-gray-800 border border-gray-700 rounded-lg px-3 py-1.5 text-sm text-white"
            >
              <option value="">Semua Liga</option>
              {leagues.map((l) => (
                <option key={l.id} value={l.name}>
                  {l.name}
                </option>
              ))}
            </select>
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
        {scrapeAll.isSuccess && scrapeCountdown !== null && (
          <p className="text-green-400 text-xs mt-3">
            ✓ Scraping berjalan... auto-refresh dalam{" "}
            <span className="font-bold">{scrapeCountdown}s</span>
          </p>
        )}
        {scrapeAll.isSuccess && scrapeCountdown === null && (
          <p className="text-green-400 text-xs mt-3">✓ Data diperbarui</p>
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

      {/* Cart bar */}
      {cartTotal > 0 && (
        <div className="flex items-center gap-3 mb-4 px-4 py-2.5 bg-gray-800 border border-gray-700 rounded-lg">
          <span className="text-sm text-gray-300">
            🛒 <span className="font-semibold text-white">{cartTotal}</span> match dipilih
          </span>
          <button
            onClick={clearCart}
            disabled={isCartGenerating}
            className="text-xs text-gray-400 hover:text-red-400 transition-colors disabled:opacity-50"
          >
            × Hapus Semua
          </button>
          <button
            onClick={generateCart}
            disabled={isCartGenerating}
            className="ml-auto btn-primary text-sm py-1 px-4"
          >
            {isCartGenerating
              ? `🔄 ${cartDone}/${cartTotal} selesai`
              : `⚡ Generate (${cartTotal})`}
          </button>
        </div>
      )}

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
        {matches.map((match) => (
          <MatchCard
            key={match.id}
            match={match}
            isInCart={cartIds.has(match.id)}
            onToggleCart={toggleCart}
          />
        ))}
      </div>
    </div>
  )
}
