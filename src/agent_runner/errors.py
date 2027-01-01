"""The one error every use case shares."""


class UnavailableError(Exception):
    """Something this service needs does not answer now, or asks to wait; trying later may work."""

    def __init__(self, retry_after_seconds: float = 0) -> None:
        self.retry_after_seconds = retry_after_seconds
        super().__init__("a service is not available now")
