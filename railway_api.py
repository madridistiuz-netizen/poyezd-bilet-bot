"""eticket.uzrailpass.uz saytining ichki API'si bilan ishlash.

Sayt sahifasidagi so'rovlardan aniqlangan endpointlar:
  POST /api/v1/handbook/stations/list   body: {"name": "Samar"}
  POST /api/v3/handbook/trains/list     body: {"directions": {"forward": {
                                              "date": "2026-12-12",
                                              "depStationCode": "2900000",
                                              "arvStationCode": "2900700"}},
                                              "routeType": "INTERCITY"}
Joyi qolmagan poyezdlarda "cars" ro'yxati bo'sh ([]) keladi.
"""

import logging
import os
from dataclasses import dataclass, field

import httpx

log = logging.getLogger(__name__)

BASE_URL = "https://eticket.uzrailpass.uz"
SITE_URL = f"{BASE_URL}/uz/home"

HEADERS = {
    "Content-Type": "application/json",
    "Accept": "application/json",
    "Accept-Language": "uz",
    "X-Custom-Language": "uz",
    "device-type": "BROWSER",
    "Origin": BASE_URL,
    "Referer": SITE_URL,
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
    ),
}


class BlockedError(Exception):
    """Sayt vaqtincha blokladi ("Temporarily blocked!")."""


class ApiError(Exception):
    pass


class NetworkError(Exception):
    """Sayt javob bermadi (timeout / ulanib bo'lmadi)."""


@dataclass
class Car:
    type: str          # O'rindiqli, Plaskartli, Kupe, SV ...
    free_seats: int
    min_price: int | None


@dataclass
class Train:
    number: str        # 764Ф
    brand: str         # Afrosiyob
    departure: str     # "12.12.2026 06:33"
    arrival: str
    time_on_way: str
    cars: list[Car] = field(default_factory=list)

    @property
    def free_seats(self) -> int:
        return sum(c.free_seats for c in self.cars)

    @property
    def dep_time(self) -> str:
        return self.departure.split(" ")[-1]

    @property
    def key(self) -> str:
        """Reysni aniq belgilaydi: raqam + jo'nash vaqti."""
        return f"{self.number}|{self.departure}"


class RailwayClient:
    def __init__(self) -> None:
        # Ixtiyoriy: PROXY_URL=http://user:parol@host:port — so'rovlar shu proxy orqali ketadi
        proxy = os.getenv("PROXY_URL") or None
        if proxy:
            log.info("Saytga so'rovlar proxy orqali yuboriladi")
        self._client = httpx.AsyncClient(
            base_url=BASE_URL, headers=HEADERS, timeout=20, follow_redirects=True, proxy=proxy
        )

    async def close(self) -> None:
        await self._client.aclose()

    async def _refresh_csrf(self) -> None:
        """XSRF-TOKEN cookie'sini oladi (hozircha sayt talab qilmayapti, zaxira uchun)."""
        try:
            await self._client.get("/api/v1/csrf-token")
            token = self._client.cookies.get("XSRF-TOKEN")
            if token:
                self._client.headers["X-XSRF-TOKEN"] = token
        except httpx.HTTPError as e:
            log.warning("CSRF token olinmadi: %s", e)

    async def _post(self, path: str, body: dict) -> dict:
        for attempt in range(2):
            try:
                r = await self._client.post(path, json=body)
            except (httpx.TimeoutException, httpx.NetworkError) as e:
                raise NetworkError(f"{path}: {type(e).__name__}") from e
            # 403 / 429 — sayt IP'ni bloklagan. Qayta urinish blokni uzaytiradi.
            if r.status_code in (403, 429):
                raise BlockedError(f"HTTP {r.status_code}")
            if r.status_code in (401, 419) and attempt == 0:
                await self._refresh_csrf()
                continue
            break

        try:
            data = r.json()
        except ValueError:
            raise ApiError(f"{path}: {r.status_code} JSON emas")

        err = data.get("error") if isinstance(data, dict) else None
        if err:
            msgs = " ".join(e.get("message", "") for e in (err.get("errors") or []))
            if "blocked" in msgs.lower():
                raise BlockedError(msgs)
            raise ApiError(f"{path}: {msgs or err}")
        if r.status_code != 200:
            raise ApiError(f"{path}: HTTP {r.status_code}")
        return data.get("data") or {}

    async def search_stations(self, name: str) -> list[dict]:
        """[{"code": "2900700", "name": "SAMARQAND"}, ...]"""
        data = await self._post("/api/v1/handbook/stations/list", {"name": name})
        return data.get("stations") or []

    async def get_trains(self, dep_code: str, arv_code: str, date_iso: str) -> list[Train]:
        """date_iso: 'YYYY-MM-DD'. Barcha poyezdlar, joyi yo'qlari ham."""
        body = {
            "directions": {
                "forward": {
                    "date": date_iso,
                    "depStationCode": dep_code,
                    "arvStationCode": arv_code,
                }
            },
            "routeType": "INTERCITY",
        }
        data = await self._post("/api/v3/handbook/trains/list", body)
        raw = (((data.get("directions") or {}).get("forward") or {}).get("trains")) or []

        trains = []
        for t in raw:
            cars = []
            for c in t.get("cars") or []:
                prices = [x.get("tariff") for x in c.get("tariffs") or [] if x.get("tariff")]
                cars.append(Car(
                    type=c.get("type", "?"),
                    free_seats=int(c.get("freeSeats") or 0),
                    min_price=min(prices) if prices else None,
                ))
            trains.append(Train(
                number=t.get("number", "?"),
                brand=t.get("brand") or t.get("type") or "",
                departure=t.get("departureDate", ""),
                arrival=t.get("arrivalDate", ""),
                time_on_way=t.get("timeOnWay", ""),
                cars=cars,
            ))
        trains.sort(key=lambda x: x.dep_time)
        return trains
