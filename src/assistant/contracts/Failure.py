"""Expected failures shared by application and external adapters."""

class Failure(Exception):
    def __init__(self, status, code, message):
        self.status, self.code, self.message = status, code, message
        self.retry_conversation: str | None = None
        self.recover_request = False


