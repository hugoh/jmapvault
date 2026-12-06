from typing import Any

from jmap.core.errors import AuthenticationError, MethodError, RequestError
from jmap.core.session import CORE_URN

HTTP_UNAUTHORIZED = 401
HTTP_ERROR = 400


async def raw_call(
    client: Any, method: str, arguments: dict[str, Any], *, capability: str, account_id: str
) -> list[dict[str, Any]]:
    """Call a vendor method jmaplib has no spec for and return its ``list``."""
    body = {
        "using": [CORE_URN, capability],
        "methodCalls": [[method, {"accountId": account_id, **arguments}, "c1"]],
    }
    response = await client.http.post(client.session.api_url, json=body)
    if response.status_code == HTTP_UNAUTHORIZED:
        raise AuthenticationError(
            "the server rejected these credentials",
            challenges=tuple(response.headers.get_list("www-authenticate")),
        )
    if response.status_code >= HTTP_ERROR:
        raise RequestError(
            "about:blank", status=response.status_code, title=f"HTTP {response.status_code}"
        )
    name, result, call_id = response.json()["methodResponses"][0]
    if name == "error":
        raise MethodError(result.get("type", "serverFail"), call_id, result)
    items: list[dict[str, Any]] = result["list"]
    return items
