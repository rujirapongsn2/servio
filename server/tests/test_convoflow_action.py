import asyncio
import json

import httpx

from app.convoflow_action import eligible, send_report
from app.orm_models import Tool


def integration():
    return {
        "type": "custom_api", "endpoint": "https://integration.invalid/reports", "method": "POST",
        "auth_token": "fixture-only",
        "request": {"version": 1, "headers": [], "query": [],
                    "body": {"kind": "json", "value": {
                        "report": "{{args.report}}", "count": "{{args.message_count}}",
                    }}},
    }


def test_valid_delivery_uses_static_destination_json_and_idempotency():
    config = integration()
    tool = Tool(type="custom_api", config=config)
    assert eligible(tool)
    requests = []

    async def response(request):
        requests.append(request)
        assert request.url == "https://integration.invalid/reports"
        assert request.headers["authorization"] == "Bearer fixture-only"
        assert request.headers["idempotency-key"] == "fixture-key"
        assert json.loads(request.content) == {"report": "มีปัญหา", "count": 2}
        return httpx.Response(204)

    result = asyncio.run(send_report(config, {"report": "มีปัญหา", "message_count": 2}, "fixture-key",
                                     transport=httpx.MockTransport(response)))
    assert result == "accepted" and len(requests) == 1
    config["request"]["headers"].append({"name": "X-Report", "value": "{{args.report}}"})
    assert not eligible(tool)


def test_redirect_and_timeout_are_unconfirmed_without_retry():
    for outcome in ("redirect", "timeout"):
        seen = []

        async def response(request):
            seen.append(request)
            if outcome == "timeout":
                raise httpx.ReadTimeout("", request=request)
            return httpx.Response(307, headers={"Location": "https://unexpected.invalid/"})

        result = asyncio.run(send_report(integration(), {"report": "fixture", "message_count": 1},
                                         "fixture-key", transport=httpx.MockTransport(response)))
        assert result == "unconfirmed"
        assert len(seen) == 1
