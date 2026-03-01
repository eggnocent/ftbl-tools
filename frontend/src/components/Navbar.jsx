import { Link, useLocation } from "react-router-dom"
import { checkOllamaHealth } from "../api/client"
import { useQuery } from "@tanstack/react-query"

export default function Navbar() {
  const location = useLocation()

  const { data: ollamaStatus } = useQuery({
    queryKey: ["ollama-health"],
    queryFn: checkOllamaHealth,
    refetchInterval: 30000,
    retry: false,
  })

  return (
    <nav className="bg-gray-900 border-b border-gray-800 sticky top-0 z-50">
      <div className="max-w-7xl mx-auto px-4 h-14 flex items-center justify-between">
        <Link to="/" className="flex items-center gap-2 font-bold text-lg text-white">
          <span className="text-2xl">⚽</span>
          <span>Football Predictor</span>
        </Link>

        <div className="flex items-center gap-6">
          <Link
            to="/"
            className={`text-sm font-medium transition-colors ${
              location.pathname === "/"
                ? "text-green-400"
                : "text-gray-400 hover:text-white"
            }`}
          >
            Dashboard
          </Link>
          <Link
            to="/standings"
            className={`text-sm font-medium transition-colors ${
              location.pathname === "/standings"
                ? "text-green-400"
                : "text-gray-400 hover:text-white"
            }`}
          >
            Klasemen
          </Link>
          <Link
            to="/accuracy"
            className={`text-sm font-medium transition-colors ${
              location.pathname === "/accuracy"
                ? "text-green-400"
                : "text-gray-400 hover:text-white"
            }`}
          >
            Akurasi
          </Link>
          <Link
            to="/backtest"
            className={`text-sm font-medium transition-colors ${
              location.pathname === "/backtest"
                ? "text-green-400"
                : "text-gray-400 hover:text-white"
            }`}
          >
            Backtest
          </Link>

          {/* Ollama status indicator */}
          <div className="flex items-center gap-1.5 text-xs">
            <span
              className={`w-2 h-2 rounded-full ${
                ollamaStatus?.connected ? "bg-green-500" : "bg-red-500"
              }`}
            />
            <span className="text-gray-400">
              {ollamaStatus?.connected
                ? ollamaStatus.model_available
                  ? "Ollama OK"
                  : "Model missing"
                : "Ollama offline"}
            </span>
          </div>
        </div>
      </div>
    </nav>
  )
}
