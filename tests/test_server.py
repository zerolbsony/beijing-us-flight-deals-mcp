from __future__ import annotations

import unittest
from datetime import date, timedelta
from unittest.mock import patch

import server


class FakeAmadeusClient:
    def search_day(
        self,
        destination_code: str,
        departure_date: date,
        adults: int,
        trip_type: str,
        return_date: date | None,
        currency_code: str,
    ) -> list[dict]:
        price_by_destination = {"LAX": "8000.00", "SFO": "7200.00", "NYC": "9000.00"}
        day_adjustment = (departure_date - date.today()).days
        price = float(price_by_destination[destination_code]) + day_adjustment
        return [
            {
                "price": {"total": str(price), "currency": currency_code},
                "itineraries": [
                    {
                        "duration": "PT15H30M",
                        "segments": [
                            {
                                "departure": {
                                    "iataCode": "PEK",
                                    "at": f"{departure_date.isoformat()}T09:00:00",
                                },
                                "arrival": {
                                    "iataCode": destination_code,
                                    "at": f"{departure_date.isoformat()}T10:30:00",
                                },
                                "carrierCode": "XX",
                                "number": "123",
                            }
                        ],
                    }
                ],
            }
        ]


class SearchValidationTests(unittest.TestCase):
    def test_rejects_departure_windows_longer_than_fourteen_days(self) -> None:
        start = date.today() + timedelta(days=1)
        end = start + timedelta(days=14)
        with self.assertRaisesRegex(ValueError, "at most 14 days"):
            server.search_best_fares(start.isoformat(), end.isoformat())

    def test_round_trip_requires_a_return_date_after_the_window(self) -> None:
        start = date.today() + timedelta(days=10)
        with self.assertRaisesRegex(ValueError, "return_date is required"):
            server.search_best_fares(
                start.isoformat(), start.isoformat(), trip_type="round_trip"
            )

    def test_rejects_return_date_for_one_way_search(self) -> None:
        start = date.today() + timedelta(days=10)
        return_date = start + timedelta(days=5)
        with self.assertRaisesRegex(ValueError, "only be used"):
            server.search_best_fares(
                start.isoformat(), start.isoformat(), return_date=return_date.isoformat()
            )

    @patch("server._make_client", return_value=FakeAmadeusClient())
    def test_returns_cheapest_offers_for_all_three_destinations(self, _client: object) -> None:
        start = date.today() + timedelta(days=10)
        end = start + timedelta(days=1)
        result = server.search_best_fares(
            start.isoformat(), end.isoformat(), results_per_destination=1
        )

        self.assertEqual(set(result["results"]), set(server.DESTINATIONS))
        self.assertEqual(result["results"]["San Francisco"][0]["destination_code"], "SFO")
        self.assertEqual(result["results"]["San Francisco"][0]["duration"], "15h 30m")
        self.assertEqual(result["warnings"], [])


if __name__ == "__main__":
    unittest.main()
