import { useState, useEffect, useRef } from "react"
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query"
import { getStandings, getLeagues, scrapeEspnStandings } from "../api/client"

export default function Standings() {
  const [country, setCountry] = useState(null)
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

  // /leagues returns [{country, competitions: [{name, id, is_cup}]}]
  const { data: leagueGroups = [] } = useQuery({
    queryKey: ["leagues"],
    queryFn: getLeagues,
  })

  // Init country to first group
  useEffect(() => {
    if (leagueGroups.length > 0 && !country) {
      setCountry(leagueGroups[0].country)
    }
  }, [leagueGroups])

  // Leagues for selected country (non-cup only)
  const countryLeagues = leagueGroups
    .find((g) => g.country === country)
    ?.competitions.filter((c) => !c.is_cup) ?? []

  // Auto-select first league when country changes
  useEffect(() => {
    if (countryLeagues.length > 0) {
      setLeague(countryLeagues[0].name)
    }
  }, [country])

  const { data: standings = [], isLoading } = useQuery({
    queryKey: ["standings", league],
    queryFn: () => getStandings(league),
    enabled: !!league,
  })

  const scrape = useMutation({
    mutationFn: () => scrapeEspnStandings(league),
    onSuccess: () => startCountdown(60),
  })

  return (
    <div>
      <div className="flex items-center justify-between mb-6">
        <h1 className="text-2xl font-bold text-white">Klasemen</h1>
        <button
          className="btn-ghost"
          onClick={() => scrape.mutate()}
          disabled={scrape.isPending || !league}
        >
          {scrape.isPending ? "Scraping..." : "🔄 Update Klasemen"}
        </button>
      </div>

      {/* Country selector */}
      <div className="flex flex-wrap gap-1.5 mb-3">
        {leagueGroups.map((g) => (
          <button
            key={g.country}
            className={`px-3 py-1 rounded text-xs font-medium transition-colors ${
              country === g.country
                ? "bg-green-700 text-white"
                : "bg-gray-800 text-gray-400 hover:bg-gray-700 hover:text-white"
            }`}
            onClick={() => setCountry(g.country)}
          >
            {g.country}
          </button>
        ))}
      </div>

      {/* League selector (non-cup) */}
      {countryLeagues.length > 0 && (
        <div className="flex flex-wrap gap-1.5 mb-5">
          {countryLeagues.map((l) => (
            <button
              key={l.id}
              className={`px-3 py-1 rounded text-xs transition-colors ${
                league === l.name
                  ? "bg-blue-700 text-white"
                  : "bg-gray-800 text-gray-400 hover:bg-gray-700 hover:text-white"
              }`}
              onClick={() => setLeague(l.name)}
            >
              {l.name}
            </button>
          ))}
        </div>
      )}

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
          <p>Data klasemen belum tersedia untuk <span className="text-white">{league}</span>.</p>
          <p className="text-sm mt-1">Klik "Update Klasemen" untuk mengambil data.</p>
        </div>
      ) : (
        <div className="card overflow-hidden p-0">
          <div className="px-4 py-2 bg-gray-800/50 text-xs text-gray-400 font-medium">
            {country} — {league}
          </div>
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
              <span className="w-2 h-2 bg-blue-500 rounded-sm" /> UCL / Top 4
            </span>
            <span className="flex items-center gap-1.5">
              <span className="w-2 h-2 bg-orange-500 rounded-sm" /> Europa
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
