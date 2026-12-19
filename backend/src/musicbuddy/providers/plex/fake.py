"""In-memory Plex provider fake for tests and DEMO_MODE."""

from __future__ import annotations

import base64

from musicbuddy.core.security import generate_token
from musicbuddy.providers.plex import PlexAccount, PlexPin, PlexProviderError
from musicbuddy.providers.plex.image import PlexImage

TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8/5+h"
    "HgAHggJ/PchI7wAAAABJRU5ErkJggg=="
)


class FakePlexProvider:
    def __init__(self) -> None:
        self._next_pin_id = 100
        self._pins: dict[int, PlexPin] = {}
        self._codes: dict[str, int] = {}
        self._accounts_by_token: dict[str, PlexAccount] = {}
        self.client_identifiers: list[str] = []
        self.last_pin_id: int | None = None

    def _add_pin(self, pin: PlexPin) -> PlexPin:
        self._pins[pin.pin_id] = pin
        self._codes[pin.code] = pin.pin_id
        self.last_pin_id = pin.pin_id
        return pin

    async def create_pin(self, client_identifier: str) -> PlexPin:
        self.client_identifiers.append(client_identifier)
        pin_id = self._next_pin_id
        self._next_pin_id += 1
        pin = PlexPin(pin_id=pin_id, code=f"{pin_id:04d}")
        return self._add_pin(pin)

    async def get_pin(self, pin_id: int, client_identifier: str) -> PlexPin:
        if client_identifier not in self.client_identifiers:
            self.client_identifiers.append(client_identifier)
        pin = self._pins.get(pin_id)
        if pin is None:
            raise PlexProviderError("Unknown Plex PIN")
        return pin

    async def get_account(self, token: str, client_identifier: str) -> PlexAccount:
        account = self._accounts_by_token.get(token)
        if account is None:
            raise PlexProviderError("Unknown Plex token")
        return account

    def authorize_pin(self, pin_id: int, account: PlexAccount) -> str:
        pin = self._pins.get(pin_id)
        if pin is None:
            raise PlexProviderError("Unknown Plex PIN")
        token = generate_token(24)
        self._pins[pin_id] = PlexPin(pin_id=pin.pin_id, code=pin.code, auth_token=token)
        self._accounts_by_token[token] = account
        return token

    def authorize_code(self, code: str, account: PlexAccount) -> str:
        pin_id = self._codes.get(code)
        if pin_id is None:
            raise PlexProviderError("Unknown Plex PIN code")
        return self.authorize_pin(pin_id, account)


class FakePlexImageProvider:
    """Deterministic fake matching ``PlexImageProvider``."""

    def __init__(
        self,
        *,
        data: bytes = TINY_PNG,
        content_type: str = "image/png",
        error: Exception | None = None,
    ) -> None:
        self.data = data
        self.content_type = content_type
        self.error = error
        self.paths: list[str] = []

    async def fetch_image(self, path: str) -> PlexImage:
        self.paths.append(path)
        if self.error is not None:
            raise self.error
        return PlexImage(data=self.data, content_type=self.content_type)
