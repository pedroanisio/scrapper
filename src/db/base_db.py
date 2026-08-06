import hashlib


class BaseDB:
    """Shared helpers for database adapters."""

    @staticmethod
    def generate_content_hash(content: str) -> str:
        """Return a stable SHA-256 fingerprint for scraped content."""
        return hashlib.sha256(content.encode("utf-8")).hexdigest()
