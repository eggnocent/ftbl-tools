import axios from "axios"

const api = axios.create({
  baseURL: "/api",
  timeout: 30000,
})

// ─── Matches ──────────────────────────────────────────────────────────────────

export const getMatches = (params = {}) =>
  api.get("/matches", { params }).then((r) => r.data)

export const getMatchDetail = (id) =>
  api.get(`/matches/${id}`).then((r) => r.data)

// ─── Stats & Standings ────────────────────────────────────────────────────────

export const getStats = (params = {}) =>
  api.get("/stats", { params }).then((r) => r.data)

export const getStandings = (league) =>
  api.get("/standings", { params: { league } }).then((r) => r.data)

// ─── Leagues ──────────────────────────────────────────────────────────────────

export const getLeagues = () =>
  api.get("/leagues").then((r) => r.data)

// ─── Scraping ─────────────────────────────────────────────────────────────────

export const scrapeFixtures = (league) =>
  api.post("/scrape/fixtures", null, { params: { league } }).then((r) => r.data)

export const scrapeStats = (league) =>
  api.post("/scrape/stats", null, { params: { league } }).then((r) => r.data)

export const scrapeEspnFixtures = (league) =>
  api.post("/scrape/espn/fixtures", null, { params: { league } }).then((r) => r.data)

export const scrapeEspnStandings = (league) =>
  api.post("/scrape/espn/standings", null, { params: { league } }).then((r) => r.data)

export const scrapeEspnAll = () =>
  api.post("/scrape/espn/all").then((r) => r.data)

export const scrapeSofascoreStatsAll = () =>
  api.post("/scrape/sofascore/stats/all").then((r) => r.data)

export const scrapeSofascoreStatsContinent = (continent) =>
  api.post(`/scrape/sofascore/stats/continent/${continent}`).then((r) => r.data)

export const scrapeSofascoreStatsAllContinents = () =>
  api.post("/scrape/sofascore/stats/continents/all").then((r) => r.data)

export const getSofascoreContinentsInfo = () =>
  api.get("/scrape/sofascore/stats/continents").then((r) => r.data)

export const scrapeSofascoreStats = (league) =>
  api.post(`/scrape/sofascore/stats/${encodeURIComponent(league)}`).then((r) => r.data)

export const computeXgAll = () =>
  api.post("/scrape/sofascore/compute-xg-all").then((r) => r.data)

// ─── Predictions ──────────────────────────────────────────────────────────────

// Submit predict → langsung return { task_id, status: "processing" }
export const predictMatch = (id) =>
  api.post(`/predict/${id}`).then((r) => r.data)

// Backtest: predict finished match → evaluasi vs hasil aktual
export const predictMatchBacktest = (id) =>
  api.post(`/predict/${id}?backtest=true`).then((r) => r.data)

// Poll status: { status: "processing"|"done"|"error", result?, error? }
export const getPredictStatus = (taskId) =>
  api.get(`/predict/task/${taskId}`).then((r) => r.data)

export const predictBatch = (daysAhead = 3, league = null) =>
  api.post("/predict/batch", null, { params: { days_ahead: daysAhead, league }, timeout: 600000 }).then((r) => r.data)

export const getBacktestSummary = (league = null) =>
  api.get("/predict/backtest/summary", { params: league ? { league } : {} }).then((r) => r.data)

export const getBacktestCandidates = (league = null, includeDone = false) =>
  api.get("/predict/backtest/candidates", {
    params: { ...(league ? { league } : {}), ...(includeDone ? { include_done: true } : {}) },
  }).then((r) => r.data)

// ─── Sofascore Lineup ─────────────────────────────────────────────────────────

export const getLineup = (id) =>
  api.get(`/scrape/sofascore/${id}`).then((r) => r.data)

export const scrapeLineup = (id) =>
  api.post(`/scrape/sofascore/${id}`).then((r) => r.data)

// ─── H2H ──────────────────────────────────────────────────────────────────────

export const scrapeH2H = (id) =>
  api.post(`/scrape/h2h/${id}`).then((r) => r.data)

// ─── Forebet ──────────────────────────────────────────────────────────────────

export const getForebetData = (id) =>
  api.get(`/scrape/forebet/${id}`).then((r) => r.data)

export const scrapeForebetData = (id, url) =>
  api.post(`/scrape/forebet/${id}`, { url }).then((r) => r.data)

export const scrapeForebetAuto = (daysAhead = 0, daysFrom = 0) =>
  api.post("/scrape/forebet/auto", null, { params: { days_ahead: daysAhead, days_from: daysFrom } }).then((r) => r.data)

export const getForebetAutoTask = (taskId) =>
  api.get(`/scrape/forebet/auto/task/${taskId}`).then((r) => r.data)

export const scrapeWhoScoredAuto = (daysAhead = 3) =>
  api.post("/scrape/whoscored/auto", null, { params: { days_ahead: daysAhead } }).then((r) => r.data)

// ─── Odds ─────────────────────────────────────────────────────────────────────

export const getMatchOdds = (id) =>
  api.get(`/odds/${id}`).then((r) => r.data)

export const scrapeMatchOdds = (id) =>
  api.post(`/scrape/odds/${id}`).then((r) => r.data)

export const scrapeOddsAll = (daysAhead = 7) =>
  api.post("/scrape/odds/all", null, { params: { days_ahead: daysAhead } }).then((r) => r.data)

// ─── Player Stats ─────────────────────────────────────────────────────────────

export const getPlayerStats = (matchId) =>
  api.get(`/players/match/${matchId}`).then((r) => r.data)

export const scrapePlayerStats = (matchId) =>
  api.post(`/scrape/players/match/${matchId}`).then((r) => r.data)

export const getPlayerStatsTask = (taskId) =>
  api.get(`/scrape/players/task/${taskId}`).then((r) => r.data)

export const getWhoScoredUrl = (matchId) =>
  api.get(`/scrape/whoscored/url/${matchId}`).then((r) => r.data)

export const saveWhoScoredUrl = (matchId, url) =>
  api.post(`/scrape/whoscored/url/${matchId}`, { url }).then((r) => r.data)

// ─── Sequential Queue ─────────────────────────────────────────────────────────

export const enqueueQueue = (matchIds) =>
  api.post("/queue/enqueue", { match_ids: matchIds }).then((r) => r.data)

export const getQueueStatus = () =>
  api.get("/queue/status").then((r) => r.data)

export const clearQueueApi = () =>
  api.delete("/queue/clear").then((r) => r.data)

// ─── History ──────────────────────────────────────────────────────────────────

export const getPredictionsHistory = (days = 14) =>
  api.get("/predictions/history", { params: { days } }).then((r) => r.data)

// ─── National Teams ───────────────────────────────────────────────────────────

export const getNtCompetitions = () =>
  api.get("/scrape/nt/competitions").then((r) => r.data)

export const scrapeNtFixtures = (competition, daysAhead = 30) =>
  api.post("/scrape/nt/fixtures", null, { params: { competition, days_ahead: daysAhead } }).then((r) => r.data)

export const scrapeNtStats = (competition) =>
  api.post("/scrape/nt/stats", null, { params: { competition } }).then((r) => r.data)

// ─── Health ───────────────────────────────────────────────────────────────────

export const checkOllamaHealth = () =>
  api.get("/health/ollama").then((r) => r.data)

export default api
