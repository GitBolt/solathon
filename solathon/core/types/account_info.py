from __future__ import annotations

import base64
from typing import Any, NotRequired, TypedDict

from ..base58 import b58decode


class AccountInfoType(TypedDict):
    """
    JSON Response type of Account Information received by RPC
    """

    lamports: int
    owner: str
    executable: bool
    rentEpoch: int
    space: NotRequired[int]
    size: NotRequired[int]
    data: str | list[str] | dict[str, Any]


class AccountInfo:
    """
    Convert Account Information JSON to Class
    """

    __slots__ = (
        "raw",
        "context",
        "lamports",
        "owner",
        "executable",
        "rent_epoch",
        "space",
        "size",
        "data",
    )

    def __init__(self, result: AccountInfoType) -> None:
        self.raw = result
        self.context: dict[str, Any] | None = None
        self.lamports = result["lamports"]
        self.owner = result["owner"]
        self.executable = result["executable"]
        self.rent_epoch = result.get("rentEpoch")
        self.space = result.get("space", result.get("size"))
        self.size = self.space  # Backward-compatible alias.
        self.data = result["data"]

    @property
    def decoded_data(self) -> bytes:
        """Decode binary account data from ``base64``, ``base64+zstd``, or ``base58``."""
        data = self.data
        if isinstance(data, list) and len(data) == 2:
            encoded, encoding = data[0], data[1]
            if encoding == "base64":
                return base64.b64decode(encoded)
            if encoding == "base58":
                return b58decode(encoded)
            if encoding == "base64+zstd":
                compressed = base64.b64decode(encoded)
                try:
                    from compression import zstd  # type: ignore[import-not-found]

                    return zstd.decompress(compressed)
                except ImportError:
                    try:
                        import zstandard  # type: ignore[import-not-found]

                        return zstandard.ZstdDecompressor().decompress(compressed)
                    except ImportError as error:
                        raise ImportError(
                            "Decompressing base64+zstd requires Python 3.14+ or 'zstandard'"
                        ) from error
            raise ValueError(f"Unsupported account data encoding: {encoding!r}")
        if isinstance(data, str):
            return b58decode(data)
        raise TypeError(
            "Account data is already parsed (jsonParsed) and cannot be decoded as raw bytes"
        )

    def __repr__(self) -> str:
        return f"AccountInfo(owner={self.owner!r})"


class ProgramAccountType(TypedDict):
    """
    JSON Response type of Program Account Information received by RPC
    """

    pubkey: str
    account: AccountInfoType


class ProgramAccount:
    """
    Convert Program Account Information JSON to Class
    """

    __slots__ = ("raw", "pubkey", "account")

    def __init__(self, result: ProgramAccountType) -> None:
        self.raw = result
        self.pubkey = result["pubkey"]
        self.account = AccountInfo(result["account"])

    def __repr__(self) -> str:
        return f"ProgramAccount(pubkey={self.pubkey!r})"
