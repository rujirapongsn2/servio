"""A test client that reviews before it approves, sends or schedules, as the screens do.

Pass "review" yourself, even as None, to send a request exactly as written.
"""
from fastapi.testclient import TestClient


class ReviewingClient(TestClient):
    def _seen(self, url, headers):
        result = self.get(url, headers=headers)
        return result.json() if result.status_code == 200 else {}

    def post(self, url, *, json=None, **kwargs):
        body = json or {}
        if url.endswith("/deliver") and "review" not in body and body.get("operation", "send") in ("send", "retry"):
            query = f"?action_id={body['action_id']}" if "action_id" in body else ""
            code = self._seen(url.removesuffix("/deliver") + "/review" + query, kwargs.get("headers")).get("review")
            if code:
                json = {**body, "review": code}
        return super().post(url, json=json, **kwargs)

    def put(self, url, *, json=None, **kwargs):
        if url.endswith("/schedule") and json and json.get("enabled") and json.get("deliver") and "review" not in json:
            code = self._seen(url.removesuffix("/schedule") + "/delivery-review", kwargs.get("headers")).get("review")
            json = {**json, "review": code}
        listing, _, tool = url.rpartition("/")
        if listing.endswith("/destinations") and json is None:
            rows = self._seen(listing, kwargs.get("headers"))
            code = next((row["review"] for row in rows if row["id"] == int(tool)), "unseen")
            json = {"recipient": "Sales team", "audience": "internal", "review": code}
        return super().put(url, json=json, **kwargs)
