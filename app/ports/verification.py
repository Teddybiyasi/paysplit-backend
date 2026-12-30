"""Verification port. Core services depend only on these types, never on a vendor adapter."""

from abc import ABC, abstractmethod
from dataclasses import dataclass, field


@dataclass
class KycStartRequest:
    reference: str
    id_type: str  # bvn | nin | passport ...
    id_number: str
    first_name: str
    last_name: str
    date_of_birth: str | None = None


@dataclass
class KycResult:
    provider: str
    provider_reference: str
    status: str  # pending | in_review | approved | rejected
    reason: str | None = None
    raw: dict = field(default_factory=dict)


@dataclass
class LivenessResult:
    passed: bool
    probability: float | None
    raw: dict = field(default_factory=dict)


@dataclass
class KycWebhookEvent:
    event_id: str
    provider_reference: str | None
    status: str  # pending | in_review | approved | rejected
    reason: str | None = None
    raw: dict = field(default_factory=dict)


class VerificationError(Exception):
    pass


class WebhookSignatureError(Exception):
    pass


class VerificationProvider(ABC):
    name: str

    @abstractmethod
    def start_kyc(self, request: KycStartRequest) -> KycResult:
        """Submit the identity check (NIN/BVN for Nigeria) and return a normalized result."""

    @abstractmethod
    def check_liveness(self, image_base64: str) -> LivenessResult:
        """Run the liveness/selfie check."""

    @abstractmethod
    def get_status(self, provider_reference: str) -> KycResult:
        """Fetch the provider's current status for a verification."""

    @abstractmethod
    def handle_webhook(self, raw_body: bytes, headers: dict[str, str]) -> KycWebhookEvent:
        """Validate the webhook signature and normalize the event. Raises WebhookSignatureError."""
