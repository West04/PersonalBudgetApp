"""
Dedicated external ResourceAccess for Plaid raw HTTP /transactions/sync endpoint.
Bypasses Plaid Python SDK cursor validation bugs via direct requests.post calls.
"""

from dataclasses import dataclass
from os import getenv
from typing import Any, Optional
from dotenv import load_dotenv
import requests

load_dotenv()

PLAID_BASE_URLS = {
    "Sandbox": "https://sandbox.plaid.com",
    "Development": "https://development.plaid.com",
    "Production": "https://production.plaid.com",
}


@dataclass(frozen=True)
class PlaidTransactionPage:
    added: list[dict[str, Any]]
    modified: list[dict[str, Any]]
    removed: list[dict[str, Any]]
    next_cursor: str
    has_more: bool


class PlaidTransactionHttpError(Exception):
    """Raised when external Plaid /transactions/sync returns an HTTP error status."""

    def __init__(
        self,
        status_code: int,
        detail: str,
    ):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


class PlaidTransactionNetworkError(Exception):
    """Raised when external Plaid /transactions/sync encounters a network/connection/timeout error."""

    def __init__(self, detail: str):
        super().__init__(detail)
        self.detail = detail


def fetch_transactions_page(
    access_token: str,
    cursor: Optional[str] = None,
) -> PlaidTransactionPage:
    """
    Calls Plaid /transactions/sync via raw HTTP requests.
    Translates response into immutable PlaidTransactionPage.
    Translates HTTPError into PlaidTransactionHttpError preserving only the status code.
    Translates RequestException into PlaidTransactionNetworkError.
    """
    environment = getenv("PLAID_ENVIRONMENT", "Sandbox")
    base_url = PLAID_BASE_URLS.get(environment, "https://sandbox.plaid.com")

    headers = {
        "Content-Type": "application/json",
        "PLAID-CLIENT-ID": getenv("PLAID_CLIENT_ID"),
        "PLAID-SECRET": getenv("PLAID_SECRET"),
    }

    body: dict[str, Any] = {
        "access_token": access_token,
        "count": 500,
    }
    if cursor:
        body["cursor"] = cursor

    try:
        resp = requests.post(
            f"{base_url}/transactions/sync",
            json=body,
            headers={k: v for k, v in headers.items() if v is not None},
            timeout=60,
            allow_redirects=False,
        )
        if resp.is_redirect is True:
            raise PlaidTransactionHttpError(502, "Plaid request failed")
        resp.raise_for_status()
    except requests.exceptions.HTTPError as exc:
        raise PlaidTransactionHttpError(
            status_code=exc.response.status_code if exc.response is not None else 502,
            detail="Plaid request failed",
        ) from None
    except requests.exceptions.RequestException:
        raise PlaidTransactionNetworkError(
            detail="Plaid request failed",
        ) from None

    # Check the whole page before the manager commits individual events.
    # A null provider identifier could otherwise match a manual row.
    try:
        data = resp.json()
        for group in ("added", "modified", "removed"):
            if not isinstance(data[group], list):
                raise ValueError
            keys = ("transaction_id",) if group == "removed" else ("transaction_id", "account_id")
            for event in data[group]:
                for key in keys:
                    if not isinstance(event[key], str) or not event[key].strip():
                        raise ValueError
        more, next_cursor = data["has_more"], data["next_cursor"]
        if not isinstance(more, bool) or not isinstance(next_cursor, str):
            raise ValueError
        if more and (not next_cursor.strip() or next_cursor == cursor):
            raise ValueError
        return PlaidTransactionPage(data["added"], data["modified"], data["removed"], next_cursor, more)
    except (KeyError, TypeError, ValueError):
        raise PlaidTransactionHttpError(502, "Plaid request failed") from None
