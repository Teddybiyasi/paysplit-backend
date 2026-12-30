"""Payments port. Core services depend only on these types, never on a vendor adapter."""

from abc import ABC, abstractmethod
from dataclasses import dataclass, field


@dataclass
class CollectionAccountRequest:
    reference: str
    customer_email: str
    customer_name: str
    external_id: str
    identity_type: str | None  # Bvn | Nin
    identity_number: str | None
    currency: str = "NGN"


@dataclass
class CollectionAccountResult:
    provider: str
    provider_reference: str
    provider_account_id: str | None
    account_number: str | None
    account_name: str | None
    bank_name: str | None
    bank_code: str | None
    status: str  # active | pending | failed
    raw: dict = field(default_factory=dict)


@dataclass
class PayInResult:
    provider: str
    provider_reference: str
    status: str  # pending | success | failed
    checkout_url: str | None = None
    raw: dict = field(default_factory=dict)


@dataclass
class TransferRequest:
    reference: str
    idempotency_key: str
    amount_kobo: int
    bank_code: str
    account_number: str
    account_name: str | None
    narration: str
    currency: str = "NGN"


@dataclass
class TransferResult:
    provider: str
    provider_reference: str
    status: str  # pending | success | failed | retrying
    fee_kobo: int = 0
    failure_reason: str | None = None
    raw: dict = field(default_factory=dict)


@dataclass
class AccountNameResult:
    bank_code: str
    account_number: str
    account_name: str
    bank_name: str | None = None


@dataclass
class PaymentWebhookEvent:
    event_id: str
    kind: str  # salary_credit | transfer_update | ignored
    provider_reference: str | None = None
    account_reference: str | None = None
    account_number: str | None = None
    amount_kobo: int | None = None
    currency: str = "NGN"
    status: str | None = None  # success | failed | pending | reversed
    sender_name: str | None = None
    failure_reason: str | None = None
    raw: dict = field(default_factory=dict)


class PaymentError(Exception):
    """Provider rejected or could not process the request. uncertain means the outcome is unknown."""

    def __init__(self, message: str, uncertain: bool = False):
        super().__init__(message)
        self.uncertain = uncertain


class WebhookSignatureError(Exception):
    pass


class PaymentProvider(ABC):
    name: str

    @abstractmethod
    def create_collection_account(self, request: CollectionAccountRequest) -> CollectionAccountResult:
        """Provision a dedicated virtual salary collection account."""

    @abstractmethod
    def pay_in(self, account_reference: str, amount_kobo: int, reference: str) -> PayInResult:
        """Initiate a (test) salary pay-in into a collection account."""

    @abstractmethod
    def verify_transaction(self, reference: str) -> TransferResult:
        """Fetch the provider's current state of a transfer/transaction."""

    @abstractmethod
    def transfer(self, request: TransferRequest) -> TransferResult:
        """Send money to an external bank account. Must be idempotent on the idempotency key."""

    @abstractmethod
    def resolve_account(self, bank_code: str, account_number: str) -> AccountNameResult | None:
        """Name enquiry. Returns None when lookup is unsupported or the account is not found."""

    @abstractmethod
    def handle_webhook(self, raw_body: bytes, headers: dict[str, str]) -> PaymentWebhookEvent:
        """Validate the webhook signature and normalize the event. Raises WebhookSignatureError."""
