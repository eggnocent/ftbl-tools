const TYPE_LABELS = {
  "1x2": "1X2",
  asian_handicap: "AH",
  over_under: "O/U",
  btts: "BTTS",
  eu_handicap: "EU",
}

const RESULT_COLORS = {
  Home: "bg-blue-900 text-blue-300",
  Away: "bg-purple-900 text-purple-300",
  Draw: "bg-gray-700 text-gray-300",
  Over: "bg-green-900 text-green-300",
  Under: "bg-red-900 text-red-300",
  Yes: "bg-green-900 text-green-300",
  No: "bg-red-900 text-red-300",
}

export default function PredictionBadge({ type, prediction }) {
  if (!prediction) return null

  const label = TYPE_LABELS[type] ?? type
  const value = prediction.prediction ?? prediction.side ?? prediction.recommendation ?? "?"
  const line = prediction.line ?? ""
  const colorClass = RESULT_COLORS[value] ?? "bg-gray-700 text-gray-300"

  return (
    <div className="flex flex-col gap-0.5">
      <span className="text-xs text-gray-500">{label}</span>
      <span className={`badge ${colorClass}`}>
        {value} {line}
      </span>
    </div>
  )
}
