class MapsServiceError(Exception):
    def __init__(self, code, detail, status_code, *, retry_after=None):
        super().__init__(detail)
        self.code = code
        self.status_code = status_code
        self.retry_after = retry_after
