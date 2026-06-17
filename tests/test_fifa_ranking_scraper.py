from __future__ import annotations

import json

from backend.services.fifa_ranking_service import parse_fotmob_fifa_ranking


def test_parse_ranking_rows_from_next_payload_html():
    next_data = {
        "props": {
            "pageProps": {
                "fallback": {
                    "/api/data/fifarankings/period?gender=men": [
                        {"periodId": "20260611", "periodName": "11.06.2026"}
                    ],
                    "/api/data/fifarankings/ranking?gender=men&periodId=20260611": [
                        {"name": "Argentina", "id": 6706, "rank": 1, "totalPoints": 1877}
                    ],
                }
            }
        }
    }
    html = f'<html><script id="__NEXT_DATA__" type="application/json">{json.dumps(next_data)}</script></html>'

    rows = parse_fotmob_fifa_ranking(html)

    assert rows == [{"name": "Argentina", "id": 6706, "rank": 1, "totalPoints": 1877}]
