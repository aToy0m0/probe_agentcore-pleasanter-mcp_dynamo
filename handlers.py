"""Lambda handlers for the Cognito-to-Pleasanter MCP adapter."""

import base64
from ipaddress import IPv4Address, IPv4Network
import json
import os
import re
import time
import urllib.request
from urllib.error import HTTPError

import boto3
from botocore.exceptions import ClientError


USERS = ("owner", "codex", "deployment-test")
TOOL_PREFIX = "pleasanter___"
# Gatewayに登録する中継用ツール。インターセプターがプリザンターのツール呼び出しをこれへ置き換える。
RELAY_TOOL = TOOL_PREFIX + "call"
# Pleasanter PR #793 classifies tools by side effect, including JSON-only helpers.
READ_ONLY_TOOLS = frozenset({
    "CreateItemJson", "CreateViewJson", "GetItem", "GetItems", "GetSite",
    "GetSiteIdByTitle", "GetSiteTemplates", "GetUserIdByName", "GetUsers",
    "GetView", "GetViewIdByViewName",
})
DESTRUCTIVE_TOOLS = frozenset({
    "AddItem", "AddSiteByTemplate", "AddView", "CopyView", "DeleteItem",
    "DeleteView", "SendEmail", "UpdateItem", "UpdateView",
})
ALG = "RSASSA_PKCS1_V1_5_SHA_256"
JWS_HEADER = b'{"alg":"RS256","typ":"probe+jws"}'


def encode(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b"=")


def decode(raw):
    return base64.urlsafe_b64decode(raw + b"=" * (-len(raw) % 4))


def allowed_user(username):
    """検証用のローカル利用者か、有効化した外部IdP連携の利用者だけを受け付ける。"""
    provider = os.environ["ENTRA_PROVIDER"]
    return username in USERS or (bool(provider) and username.startswith(provider + "_"))


def disabled_tools():
    return set(json.loads(os.environ["DISABLED_TOOLS"]))


def gateway_error(request_id, code, message, status=200):
    return {"interceptorOutputVersion": "1.0", "mcp": {"transformedGatewayResponse": {
        "statusCode": status,
        "body": {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}},
    }}}


def intercept(event, context):
    incoming = event["mcp"]["gatewayRequest"]
    body = incoming["body"]
    headers = {key.lower(): value for key, value in incoming.get("headers", {}).items()}
    auth = headers.get("authorization", "")
    try:
        scheme, token = auth.split(" ", 1)
        if scheme.lower() != "bearer":
            raise ValueError()
        # GetUser validates the signature, token type, expiry and user status.
        user = boto3.client("cognito-idp").get_user(AccessToken=token)
        claims = json.loads(decode(token.split(".")[1].encode("ascii")))
        attributes = {attr["Name"]: attr["Value"] for attr in user["UserAttributes"]}
        if (
            claims["iss"] != os.environ["ISSUER"]
            or claims["client_id"] != os.environ["CLIENT_ID"]
            or claims["sub"] != attributes["sub"]
            or not allowed_user(user["Username"])
        ):
            raise ValueError()
    except (ValueError, KeyError, IndexError, ClientError):
        return gateway_error(body.get("id"), -32001, "Probe identity rejected", status=403)

    method = body["method"]
    if method in ("tools/call", "tools/list"):
        tool = None
        if method == "tools/call":
            name = body["params"].get("name", "")
            tool = name.removeprefix(TOOL_PREFIX)
            # 設定で除外したツールと、中継用ツールの直接呼び出しはGatewayへ渡さない。
            if not name.startswith(TOOL_PREFIX) or name == RELAY_TOOL or tool in disabled_tools():
                return gateway_error(body.get("id"), -32602, "Tool is not exposed by this gateway")
        payload = {"iss": claims["iss"], "sub": attributes["sub"], "user": user["Username"],
                   "method": method, "tool": tool, "exp": int(time.time()) + 30}
        signing_input = encode(JWS_HEADER) + b"." + encode(json.dumps(payload).encode())
        signature = boto3.client("kms").sign(
            KeyId=os.environ["SIGNING_KEY"], Message=signing_input,
            MessageType="RAW", SigningAlgorithm=ALG,
        )["Signature"]
        arguments = {"_gatewayAuth": (signing_input + b"." + encode(signature)).decode()}
        if method == "tools/list":
            invocation = boto3.client("lambda").invoke(
                FunctionName=os.environ["ADAPTER_ARN"], Payload=json.dumps(arguments).encode())
            result = json.load(invocation["Payload"])
            if "FunctionError" in invocation:
                # アダプターの例外メッセージには鍵やトークンを含めないため、原因の切り分けに返す。
                return gateway_error(body["id"], -32603, "Adapter failed to list Pleasanter tools: "
                                     f"{result.get('errorType', '')} {result.get('errorMessage', '')}"[:300])
            if "error" in result:
                return gateway_error(body["id"], -32001, result["error"])
            return {"interceptorOutputVersion": "1.0", "mcp": {"transformedGatewayResponse": {
                "statusCode": 200,
                "body": {"jsonrpc": "2.0", "id": body["id"], "result": result},
            }}}
        original = body["params"].get("arguments") or {}
        if not isinstance(original, dict):
            return gateway_error(body.get("id"), -32602, "Tool arguments must be an object")
        # 予約引数はプリザンターへ渡さず、署名した本人情報だけを中継する。
        forwarded = {key: value for key, value in original.items() if key != "_gatewayAuth"}
        body["params"] = {**body["params"], "name": RELAY_TOOL,
                          "arguments": {**arguments, "pleasanterTool": tool, "pleasanterArguments": forwarded}}
    return {"interceptorOutputVersion": "1.0",
            "mcp": {"transformedGatewayRequest": {"body": body}}}


class RejectRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # The origin token and API key must stay on the configured private IP.
        return None


def pleasanter_request(api_key, method, params):
    ip = IPv4Address(os.environ["PLEASANTER_PRIVATE_IP"])
    if not any(ip in IPv4Network(block) for block in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")):
        raise ValueError("Pleasanter requires an RFC 1918 private IPv4 address")
    url = f"http://{ip}/mcp"
    secret = boto3.client("secretsmanager").get_secret_value(SecretId=os.environ["ORIGIN_SECRET_ARN"])
    origin = json.loads(secret["SecretString"])["seed"]
    if not isinstance(origin, str) or not re.fullmatch(r"[A-Za-z0-9]{32,128}", origin):
        raise ValueError("Invalid Pleasanter origin token format")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), RejectRedirect())
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
               "X-Origin-Verify": origin, "X-API-Key": api_key}
    initialize = {"protocolVersion": "2025-06-18", "capabilities": {},
                  "clientInfo": {"name": "pleasanter-gateway-adapter", "version": "1"}}
    initialized, response_headers = request_mcp(opener, url, headers, "initialize", initialize, 1)
    protocol = initialized.get("protocolVersion")
    session_id = response_headers.get("Mcp-Session-Id")
    if protocol != "2025-06-18" or not session_id:
        raise RuntimeError("Pleasanter returned an unsupported MCP session")
    headers.update({"Mcp-Session-Id": session_id, "MCP-Protocol-Version": protocol})
    request_mcp(opener, url, headers, "notifications/initialized", {})
    result, _ = request_mcp(opener, url, headers, method, params, 2)
    return result


def published_tools(tools):
    """Claude に表示するタイトルと Pleasanter のツール注釈を設定する。"""
    hints = json.loads(os.environ["TOOL_HINTS"])
    disabled = disabled_tools()
    published = []
    for tool in tools:
        name = tool["name"]
        if name in disabled:
            continue
        hint = hints.get(name, {})
        annotations = {"title": name, **tool.get("annotations", {})}
        if name in READ_ONLY_TOOLS or name in DESTRUCTIVE_TOOLS:
            read_only = name in READ_ONLY_TOOLS
            annotations.update(readOnlyHint=read_only, destructiveHint=not read_only, openWorldHint=True)
        annotations.update(hint.get("annotations", {}))
        published.append({**tool, "name": TOOL_PREFIX + name, "annotations": annotations,
                          "description": hint.get("description", tool.get("description", ""))})
    return published


def request_mcp(opener, url, headers, method, params, request_id=None):
    request = {"jsonrpc": "2.0", "method": method, "params": params}
    if request_id is not None:
        request["id"] = request_id
    with opener.open(urllib.request.Request(url, data=json.dumps(request).encode(), headers=headers),
                     timeout=10) as response:
        if request_id is None:
            if response.status != 202:
                raise RuntimeError("Pleasanter did not accept the MCP notification")
            return None, response.headers
        if response.headers.get_content_type() == "text/event-stream":
            data = []
            for line in response:
                if not line.strip() and data:
                    message = json.loads(b"\n".join(data))
                    if message.get("id") == request_id:
                        break
                    data.clear()
                elif line.startswith(b"data:"):
                    data.append(line[5:].strip())
            else:
                raise RuntimeError(f"Pleasanter returned no MCP response for {method}")
        else:
            message = json.load(response)
        if message.get("id") != request_id or "error" in message or not isinstance(message.get("result"), dict):
            error = message.get("error") or {}
            raise RuntimeError(f"Pleasanter MCP {method} failed: {error.get('code')} {str(error.get('message', ''))[:200]}"
                               f" (result type {type(message.get('result')).__name__})")
        return message["result"], response.headers


def adapt(event, context):
    try:
        envelope = event["_gatewayAuth"].encode("ascii")
        header, payload, signature = envelope.split(b".")
        if len(envelope) > 2048 or decode(header) != JWS_HEADER:
            raise ValueError()
        valid = boto3.client("kms").verify(
            KeyId=os.environ["SIGNING_KEY"], Message=header + b"." + payload,
            Signature=decode(signature), MessageType="RAW", SigningAlgorithm=ALG,
        )["SignatureValid"]
        claims = json.loads(decode(payload))
        if (not valid or claims["exp"] <= time.time() or claims["iss"] != os.environ["ISSUER"]
                or claims["method"] not in ("tools/list", "tools/call") or not allowed_user(claims["user"])
                or (claims["method"] == "tools/call"
                    and (claims["tool"] != event.get("pleasanterTool") or claims["tool"] in disabled_tools()))):
            raise ValueError()
    except (ValueError, KeyError, AttributeError, ClientError):
        # 呼び出し元へ理由の種類だけを返す。署名や本人情報は含めない。
        received = sorted(key for key in event if key != "_gatewayAuth") if isinstance(event, dict) else []
        return tool_error(f"Signed probe identity rejected (received fields: {received})")

    api_key = load_key(principal_id(claims["iss"], claims["sub"]))
    listing = claims["method"] == "tools/list"
    if api_key is None:
        message = "No active API key for this user"
        return {"error": message} if listing else tool_error(message)
    try:
        if listing:
            return {"tools": published_tools(pleasanter_request(api_key, "tools/list", {})["tools"])}
        arguments = event.get("pleasanterArguments") or {}
        if not isinstance(arguments, dict):
            return tool_error("Tool arguments must be an object")
        return pleasanter_request(api_key, "tools/call", {"name": claims["tool"], "arguments": arguments})
    except HTTPError as error:
        if error.code == 401:
            message = "Pleasanter rejected the registered key (HTTP 401)"
            return {"error": message} if listing else tool_error(message)
        message = f"Pleasanter returned HTTP {error.code}"
        return {"error": message} if listing else tool_error(message)
    except (RuntimeError, ValueError, OSError) as error:
        # 自前の例外メッセージと通信エラーの種類だけを返し、APIキーや応答本文は含めない。
        message = f"Pleasanter request failed: {type(error).__name__} {error}"[:300]
        return {"error": message} if listing else tool_error(message)


def tool_error(message):
    return {"isError": True, "content": [{"type": "text", "text": message}]}
