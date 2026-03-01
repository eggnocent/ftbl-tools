import { useState, useEffect, useRef } from "react"
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query"
import { getStandings, getLeagues, scrapeEspnStandings } from "../api/client"

export default function Standings() {
  const [league, setLeague] = useState("Premier League")
  const [countdown, setCountdown] = useState(null)
  const countdownRef = useRef(null)
  const qc = useQueryClient()

  const startCountdown = (seconds) => {
    setCountdown(seconds)
    clearInterval(countdownRef.current)
    countdownRef.current = setInterval(() => {
      setCountdown((prev) => {
        if (prev <= 1) {
          clearInterval(countdownRef.current)
          qc.invalidateQueries({ queryKey: ["standings"] })
          return null
        }
        return prev - 1
      })
    }, 1000)
  }

  useEffect(() => () => clearInterval(countdownRef.current), [])

  const { data: leagues = [] } = useQuery({
    queryKey: ["leagues"],
    queryFn: getLeagues,
  })

  const { data: standings = [], isLoading } = useQuery({
    queryKey: ["standings", league],
    queryFn: () => getStandings(league),
    enabled: !!league,
  })

  const scrape = useMutation({
    mutationFn: () => scrapeEspnStandings(league),
    onSuccess: () => startCountdown(30),
  })

  return (
    <div>
      <div className="flex items-center justify-between mb-6">
        <h1 className="text-2xl font-bold text-white">Klasemen</h1>
        <button
          className="btn-ghost"
          onClick={() => scrape.mutate()}
          disabled={scrape.isPending}
        >
          {scrape.isPending ? "Scraping..." : "🔄 Update Klasemen"}
        </button>
      </div>

      {/* League tabs */}
      <div className="flex flex-wrap gap-2 mb-6">
        {leagues.map((l) => (
          <button
            key={l.id}
            className={`btn text-sm px-4 py-1.5 ${
              league === l.name
                ? "bg-green-700 text-white"
                : "bg-gray-800 text-gray-300 hover:bg-gray-700"
            }`}
            onClick={() => setLeague(l.name)}
          >
            {l.name}
          </button>
        ))}
      </div>

      {scrape.isSuccess && countdown !== null && (
        <p className="text-green-400 text-xs mb-4">
          ✓ Scraping berjalan... auto-refresh dalam{" "}
          <span className="font-bold">{countdown}s</span>
        </p>
      )}
      {scrape.isSuccess && countdown === null && (
        <p className="text-green-400 text-xs mb-4">✓ Klasemen diperbarui</p>
      )}

      {isLoading ? (
        <div className="text-center text-gray-500 py-16">Memuat klasemen...</div>
      ) : standings.length === 0 ? (
        <div className="text-center text-gray-500 py-16">
          <p className="text-3xl mb-2">📋</p>
          <p>Data klasemen belum tersedia.</p>
          <p className="text-sm mt-1">Klik "Update Klasemen" untuk mengambil data.</p>
        </div>
      ) : (
        <div className="card overflow-hidden p-0">
          <table className="w-full text-sm">
            <thead>
              <tr className="bg-gray-800 text-gray-400 text-xs uppercase">
                <th className="px-4 py-3 text-left w-8">#</th>
                <th className="px-4 py-3 text-left">Tim</th>
                <th className="px-3 py-3 text-center">M</th>
                <th className="px-3 py-3 text-center">W</th>
                <th className="px-3 py-3 text-center">D</th>
                <th className="px-3 py-3 text-center">L</th>
                <th className="px-3 py-3 text-center">GF</th>
                <th className="px-3 py-3 text-center">GA</th>
                <th className="px-3 py-3 text-center">GD</th>
                <th className="px-3 py-3 text-center font-bold text-white">Pts</th>
              </tr>
            </thead>
            <tbody>
              {standings.map((row, i) => (
                <tr
                  key={row.team_name}
                  className={`border-t border-gray-800 hover:bg-gray-800/50 transition-colors ${
                    i < 4 ? "border-l-2 border-l-blue-500" :
                    i < 6 ? "border-l-2 border-l-orange-500" :
                    i >= standings.length - 3 ? "border-l-2 border-l-red-500" : ""
                  }`}
                >
                  <td className="px-4 py-3 text-gray-400 font-medium">{row.position}</td>
                  <td className="px-4 py-3 font-semibold text-white">{row.team_name}</td>
                  <td className="px-3 py-3 text-center text-gray-300">{row.matches_played}</td>
                  <td className="px-3 py-3 text-center text-green-400">{row.wins}</td>
                  <td className="px-3 py-3 text-center text-gray-400">{row.draws}</td>
                  <td className="px-3 py-3 text-center text-red-400">{row.losses}</td>
                  <td className="px-3 py-3 text-center text-gray-300">{row.goals_for}</td>
                  <td className="px-3 py-3 text-center text-gray-300">{row.goals_against}</td>
                  <td className="px-3 py-3 text-center text-gray-300">
                    {row.goal_difference > 0 ? `+${row.goal_difference}` : row.goal_difference}
                  </td>
                  <td className="px-3 py-3 text-center font-bold text-white">{row.points}</td>
                </tr>
              ))}
            </tbody>
          </table>

          <div className="flex gap-4 text-xs text-gray-500 px-4 py-3 border-t border-gray-800">
            <span className="flex items-center gap-1.5">
              <span className="w-2 h-2 bg-blue-500 rounded-sm" /> Champions League
            </span>
            <span className="flex items-center gap-1.5">
              <span className="w-2 h-2 bg-orange-500 rounded-sm" /> Europa League
            </span>
            <span className="flex items-center gap-1.5">
              <span className="w-2 h-2 bg-red-500 rounded-sm" /> Degradasi
            </span>
          </div>
        </div>
      )}
    </div>
  )
}
