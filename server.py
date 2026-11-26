"""MCP server for finding low-fare flight offers from Beijing to three US cities."""

from __future__ import annotations

import json
import os
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from threading import Lock
from typing import Any

import requests
from fastmcp import FastMCP

SERVER_NAME = "beijing-us-flight-deals"
ORIGIN_CITY_CODE = "BJS"
DESTINATIONS = {
    "Los Angeles": "LAX",
    "San Francisco": "SFO",
    "New York": "NYC",
}
MAX_SEARCH_DAYS = 14
MAX_RESULTS_PER_DESTINATION = 10
REQUEST_TIMEOUT_SECONDS = 20

mcp = FastMCP(SERVER_NAME)


class AmadeusAPIError(RuntimeError):
    """Raised when the Amadeus API cannot return a usable response."""


class AmadeusClient:
    """Small client for Amadeus Self-Service Flight Offers Search."""

    def __init__(self, client_id: str, client_secret: str, base_url: str) -> None:
        self.client_id = client_id
        self.client_secret = client_secret
        self.base_url = base_url.rstrip("/")
        self._access_token: str | None = None
        self._token_expires_at = 0.0
        self._token_lock = Lock()

    def _get_access_token(self) -> str:
        import time

        with self._token_lock:
            if self._access_token and time.time() < self._token_expires_at - 60:
                return self._access_token

            response = requests.post(
                f"{self.base_url}/v1/security/oauth2/token",
                data={
                    "grant_type": "client_credentials",
                    "client_id": self.client_id,
                    "client_secret": self.client_secret,
                },
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                timeout=REQUEST_TIMEOUT_SECONDS,
            )
            self._raise_for_api_error(response, "OAuth token request")
            payload = response.json()
            token = payload.get("access_token")
            if not token:
                raise AmadeusAPIError("Amadeus token response did not include an access token.")

            self._access_token = token
            self._token_expires_at = time.time() + int(payload.get("expires_in", 0))
            return token

    def search_day(
        self,
        destination_code: str,
        departure_date: date,
        adults: int,
        trip_type: str,
        return_date: date | None,
        currency_code: str,
    ) -> list[dict[str, Any]]:
        params: dict[str, str | int] = {
            "originLocationCode": ORIGIN_CITY_CODE,
            "destinationLocationCode": destination_code,
            "departureDate": departure_date.isoformat(),
            "adults": adults,
            "currencyCode": currency_code,
            "max": MAX_RESULTS_PER_DESTINATION,
        }
        if trip_type == "round_trip" and return_date is not None:
            params["returnDate"] = return_date.isoformat()

        response = requests.get(
            f"{self.base_url}/v2/shopping/flight-offers",
            params=params,
            headers={"Authorization": f"Bearer {self._get_access_token()}"},
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
        self._raise_for_api_error(response, "Flight offers request")
        payload = response.json()
        return payload.get("data", [])

    @staticmethod
    def _raise_for_api_error(response: requests.Response, operation: str) -> None:
        try:
            response.raise_for_status()
        except requests.HTTPError as exc:
            try:
                detail = response.json().get("errors", [])
                message = json.dumps(detail, ensure_ascii=False)
            except (ValueError, AttributeError):
                message = response.text[:500]
            raise AmadeusAPIError(
                f"{operation} failed with HTTP {response.status_code}: {message}"
            ) from exc


def _make_client() -> AmadeusClient:
    client_id = os.getenv("AMADEUS_CLIENT_ID")
    client_secret = os.getenv("AMADEUS_CLIENT_SECRET")
    if not client_id or not client_secret:
        raise ValueError(
            "Set AMADEUS_CLIENT_ID and AMADEUS_CLIENT_SECRET before searching flight offers."
        )

    environment = os.getenv("AMADEUS_ENV", "test").strip().lower()
    if environment not in {"test", "production"}:
        raise ValueError("AMADEUS_ENV must be either 'test' or 'production'.")
    base_url = (
        "https://api.amadeus.com" if environment == "production" else "https://test.api.amadeus.com"
    )
    return AmadeusClient(client_id, client_secret, base_url)


def _parse_date(value: str, field_name: str) -> date:
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} must use YYYY-MM-DD format.") from exc


def _validate_search(
    start_date: str,
    end_date: str,
    adults: int,
    trip_type: str,
    return_date: str | None,
    currency_code: str,
) -> tuple[date, date, date | None, str]:
    first_day = _parse_date(start_date, "start_date")
    last_day = _parse_date(end_date, "end_date")
    if last_day < first_day:
        raise ValueError("end_date must be on or after start_date.")
    if last_day - first_day >= timedelta(days=MAX_SEARCH_DAYS):
        raise ValueError(f"The departure window may include at most {MAX_SEARCH_DAYS} days.")
    if first_day < date.today():
        raise ValueError("start_date must be today or later.")
    if not 1 <= adults <= 9:
        raise ValueError("adults must be between 1 and 9.")
    if trip_type not in {"one_way", "round_trip"}:
        raise ValueError("trip_type must be 'one_way' or 'round_trip'.")

    parsed_return_date = None
    if trip_type == "round_trip":
        if not return_date:
            raise ValueError("return_date is required when trip_type is 'round_trip'.")
        parsed_return_date = _parse_date(return_date, "return_date")
        if parsed_return_date <= last_day:
            raise ValueError("return_date must be after every departure date in the window.")
    elif return_date:
        raise ValueError("return_date can only be used with trip_type 'round_trip'.")

    currency = currency_code.strip().upper()
    if len(currency) != 3 or not currency.isalpha():
        raise ValueError("currency_code must be a three-letter currency code such as CNY or USD.")
    return first_day, last_day, parsed_return_date, currency


def _duration_minutes(value: str) -> int:
    """Parse the ISO-8601 durations returned for an itinerary."""
    import re

    normalised = value.strip().replace(" ", "").upper()
    match = re.fullmatch(r"(?:PT)?(?:(\d+)H)?(?:(\d+)M)?", normalised)
    if not match:
        return 10**9
    hours, minutes = match.groups()
    return int(hours or 0) * 60 + int(minutes or 0)


def _format_duration(value: str) -> str:
    minutes = _duration_minutes(value)
    if minutes == 10**9:
        return value
    hours, remainder = divmod(minutes, 60)
    return f"{hours}h {remainder}m"


def _normalise_offer(
    offer: dict[str, Any],
    destination_name: str,
    destination_code: str,
    trip_type: str,
) -> dict[str, Any] | None:
    itineraries = offer.get("itineraries") or []
    if not itineraries or not itineraries[0].get("segments"):
        return None

    first_itinerary = itineraries[0]
    first_segment = first_itinerary["segments"][0]
    last_segment = first_itinerary["segments"][-1]
    try:
        total_price = Decimal(str(offer["price"]["total"]))
    except (KeyError, InvalidOperation, TypeError):
        return None

    segments = []
    for segment in first_itinerary["segments"]:
        departure = segment.get("departure", {})
        arrival = segment.get("arrival", {})
        segments.append(
            {
                "from": departure.get("iataCode"),
                "to": arrival.get("iataCode"),
                "departure": departure.get("at"),
                "arrival": arrival.get("at"),
                "airline": segment.get("carrierCode"),
                "flight_number": f"{segment.get('carrierCode', '')}{segment.get('number', '')}",
            }
        )

    departure_at = first_segment.get("departure", {}).get("at")
    arrival_at = last_segment.get("arrival", {}).get("at")
    if not departure_at or not arrival_at:
        return None

    return {
        "destination": destination_name,
        "destination_code": destination_code,
        "trip_type": trip_type,
        "price": format(total_price, "f"),
        "currency": offer.get("price", {}).get("currency", ""),
        "departure": departure_at,
        "arrival": arrival_at,
        "duration": _format_duration(first_itinerary.get("duration", "")),
        "stops": max(0, len(segments) - 1),
        "segments": segments,
    }


def _offer_sort_key(offer: dict[str, Any]) -> tuple[Decimal, int, str]:
    return (
        Decimal(offer["price"]),
        _duration_minutes(offer["duration"]),
        offer["departure"],
    )


def search_best_fares(
    start_date: str,
    end_date: str,
    adults: int = 1,
    trip_type: str = "one_way",
    return_date: str | None = None,
    currency_code: str = "CNY",
    results_per_destination: int = 3,
) -> dict[str, Any]:
    """Find the lowest-priced offers for Beijing to LAX, SFO, and NYC.

    Search is performed for each departure date in the inclusive date window.
    Results are sorted by total price, then itinerary duration and departure time.
    """
    first_day, last_day, parsed_return_date, currency = _validate_search(
        start_date, end_date, adults, trip_type, return_date, currency_code
    )
    if not 1 <= results_per_destination <= MAX_RESULTS_PER_DESTINATION:
        raise ValueError(
            f"results_per_destination must be between 1 and {MAX_RESULTS_PER_DESTINATION}."
        )

    client = _make_client()
    search_days = [
        first_day + timedelta(days=offset) for offset in range((last_day - first_day).days + 1)
    ]
    search_jobs = [
        (destination_name, destination_code, departure_day)
        for destination_name, destination_code in DESTINATIONS.items()
        for departure_day in search_days
    ]

    offers_by_destination: dict[str, list[dict[str, Any]]] = {
        destination: [] for destination in DESTINATIONS
    }
    warnings: list[str] = []
    with ThreadPoolExecutor(max_workers=5) as executor:
        futures = {
            executor.submit(
                client.search_day,
                destination_code,
                departure_day,
                adults,
                trip_type,
                parsed_return_date,
                currency,
            ): (destination_name, departure_day)
            for destination_name, destination_code, departure_day in search_jobs
        }
        for future in as_completed(futures):
            destination_name, departure_day = futures[future]
            try:
                offers = future.result()
            except (AmadeusAPIError, requests.RequestException) as exc:
                warnings.append(f"{destination_name} {departure_day}: {exc}")
                continue
            for offer in offers:
                normalised = _normalise_offer(
                    offer,
                    destination_name,
                    DESTINATIONS[destination_name],
                    trip_type,
                )
                if normalised is not None:
                    offers_by_destination[destination_name].append(normalised)

    if warnings and len(warnings) == len(search_jobs):
        raise AmadeusAPIError("All flight searches failed. " + " | ".join(warnings[:3]))

    results = {}
    for destination_name, destination_offers in offers_by_destination.items():
        sorted_offers = sorted(destination_offers, key=_offer_sort_key)
        results[destination_name] = sorted_offers[:results_per_destination]

    return {
        "origin": "Beijing",
        "origin_code": ORIGIN_CITY_CODE,
        "departure_window": {"start": first_day.isoformat(), "end": last_day.isoformat()},
        "return_date": parsed_return_date.isoformat() if parsed_return_date else None,
        "currency": currency,
        "results": results,
        "warnings": warnings,
        "price_note": (
            "Offers are search results, not a booking or a guaranteed final fare. "
            "Recheck price and availability with the airline or booking provider before purchase."
        ),
    }


@mcp.tool()
def search_beijing_us_fares(
    start_date: str,
    end_date: str,
    adults: int = 1,
    trip_type: str = "one_way",
    return_date: str | None = None,
    currency_code: str = "CNY",
    results_per_destination: int = 3,
) -> dict[str, Any]:
    """Search the lowest flight offers from Beijing to Los Angeles, San Francisco, and New York.

    Provide an inclusive departure date window in YYYY-MM-DD format. Select trip_type
    as one_way or round_trip. Round trips need a return_date after the full departure
    window. Each destination is queried for each day in the window, up to 14 days.
    """
    return search_best_fares(
        start_date=start_date,
        end_date=end_date,
        adults=adults,
        trip_type=trip_type,
        return_date=return_date,
        currency_code=currency_code,
        results_per_destination=results_per_destination,
    )


@mcp.resource("flights://supported-routes")
def supported_routes() -> str:
    """List supported routes and the default search limits."""
    return json.dumps(
        {
            "origin": {"city": "Beijing", "city_code": ORIGIN_CITY_CODE},
            "destinations": DESTINATIONS,
            "maximum_departure_window_days": MAX_SEARCH_DAYS,
            "maximum_results_per_destination": MAX_RESULTS_PER_DESTINATION,
        },
        ensure_ascii=False,
        indent=2,
    )


@mcp.prompt()
def compare_beijing_flight_fares(
    start_date: str,
    end_date: str,
    trip_type: str = "one_way",
    adults: int = 1,
) -> str:
    """Prompt template for comparing flight offers across supported US destinations."""
    return (
        "Use search_beijing_us_fares to compare offers from Beijing to Los Angeles, "
        "San Francisco, and New York for departure dates from "
        f"{start_date} through {end_date}. Trip type: {trip_type}. Adults: {adults}. "
        "Rank by total price, then duration and departure time. Show each destination "
        "separately, include stops and local departure/arrival timestamps, and state "
        "when no offer is returned. Explain that prices and availability must be "
        "rechecked before booking."
    )


if __name__ == "__main__":
    mcp.run(transport="stdio")
