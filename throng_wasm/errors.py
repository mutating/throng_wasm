"""Plugin-specific errors that participate in throng's recovery contract."""

from typing import Optional

from throng.errors import InfrastructureError


class WasmIsolateDestroyedError(InfrastructureError, RuntimeError):
    """The isolate was explicitly destroyed and cannot execute or read anymore."""

    def __init__(self, message: Optional[str] = None) -> None:
        super().__init__(message or 'The WASM isolate has been destroyed.')
