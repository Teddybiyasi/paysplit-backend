from abc import ABC, abstractmethod


class EmailProvider(ABC):
    name: str

    @abstractmethod
    def send(self, to: str, subject: str, text: str, html: str | None = None) -> bool:
        """Send one transactional email. Returns True when accepted for delivery."""
