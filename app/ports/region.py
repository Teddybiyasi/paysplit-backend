"""Region router: selects the verification adapter from the user's country."""

from app.ports.verification import VerificationProvider


class RegionRouter:
    NIGERIA = "NG"

    def __init__(self, nigeria: VerificationProvider, international: VerificationProvider):
        self.nigeria = nigeria
        self.international = international

    def for_country(self, country: str | None) -> VerificationProvider:
        if (country or self.NIGERIA).upper() == self.NIGERIA:
            return self.nigeria
        return self.international

    def for_provider_name(self, name: str) -> VerificationProvider:
        if name == self.international.name:
            return self.international
        return self.nigeria

    def region_for_country(self, country: str | None) -> str:
        return "nigeria" if (country or self.NIGERIA).upper() == self.NIGERIA else "international"
