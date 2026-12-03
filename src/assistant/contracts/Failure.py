"""Expected failures shared by application and external adapters."""


class Failure(Exception):
    def __init__(
        self,
        status: int,
        code: str,
        detail: str = '',
        *,
        message_key: str | None = None,
    ) -> None:
        self.status = status
        self.code = code
        self.detail = detail
        self.message_key = message_key or code
        self.retry_conversation: str | None = None
        self.recover_request = False
        super().__init__(detail or code)
