"""Verify the budget amount contract in pytest and the live-server CI script."""

from decimal import Decimal

import requests


def test_decimal_precision(client):
    groups = client.get("/category-groups")
    assert groups.status_code == 200
    category = next(c for g in groups.json() for c in g["categories"])
    payload = {
        "budget_month": "2026-02-01",
        "planned_amount": 100.555,
        "category_id": category["category_id"],
    }
    rejected = client.post("/budget/", json=payload)
    assert rejected.status_code == 422
    assert any(e["loc"][-1] == "planned_amount" for e in rejected.json()["detail"])

    payload["planned_amount"] = 100.55
    accepted = client.post("/budget/", json=payload)
    assert accepted.status_code == 201
    assert Decimal(str(accepted.json()["planned_amount"])) == Decimal("100.55")


if __name__ == "__main__":
    class LiveClient:
        @staticmethod
        def get(path):
            return requests.get("http://127.0.0.1:12344" + path, timeout=10)

        @staticmethod
        def post(path, *, json):
            return requests.post("http://127.0.0.1:12344" + path, json=json, timeout=10)

    test_decimal_precision(LiveClient())
