"""Check the deployed private MCP path with an isolated Cognito test user."""

import hashlib
import json
import os
import secrets
import urllib.error
import urllib.request

import boto3
from botocore.exceptions import ClientError


def rpc(url, method, params=None, token=None, session_id=None, notification=False):
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
               "MCP-Protocol-Version": "2025-03-26"}
    if token:
        headers["Authorization"] = "Bearer " + token
    if session_id:
        headers["Mcp-Session-Id"] = session_id
    body = {"jsonrpc": "2.0", "method": method, "params": params or {}}
    if not notification:
        body["id"] = 1
    request = urllib.request.Request(url, data=json.dumps(body).encode(), headers=headers)
    with urllib.request.urlopen(request, timeout=30) as response:
        raw = response.read().decode()
        if response.headers.get_content_type() == "text/event-stream":
            raw = next(line[6:] for line in raw.splitlines() if line.startswith("data: "))
        return (json.loads(raw) if raw else None), response.headers.get("Mcp-Session-Id")


def require_http_denial(url, token=None):
    try:
        rpc(url, "tools/list", token=token)
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            return
        raise
    raise RuntimeError("Expected access to be denied")


def require_result(message, stage):
    error = message.get("error")
    if error:
        raise RuntimeError(f"{stage}: Gateway returned MCP error {error.get('code')} {error.get('message', '')[:300]}")
    if message.get("result", {}).get("isError"):
        texts = " ".join(item.get("text", "") for item in message["result"].get("content", []))
        raise RuntimeError(f"{stage}: tool returned an error {texts[:300]}")
    return message["result"]


def run(outputs):
    gateway = outputs["GatewayUrl"]
    cognito = boto3.client("cognito-idp")
    require_http_denial(gateway)
    require_http_denial(gateway, token="invalid-probe-token")

    username = "deployment-test"
    user = cognito.admin_get_user(UserPoolId=outputs["PoolId"], Username=username)
    attributes = {attr["Name"]: attr["Value"] for attr in user["UserAttributes"]}
    principal = principal_id(os.environ["ISSUER"], attributes["sub"])
    password = "Aa1!" + secrets.token_urlsafe(32)
    cognito.admin_set_user_password(UserPoolId=outputs["PoolId"], Username=username,
                                    Password=password, Permanent=True)
    auth = cognito.initiate_auth(
        ClientId=outputs["ClientId"], AuthFlow="USER_PASSWORD_AUTH",
        AuthParameters={"USERNAME": username, "PASSWORD": password})
    token = auth["AuthenticationResult"]["AccessToken"]
    message, session_id = rpc(gateway, "initialize", {
        "protocolVersion": "2025-03-26", "capabilities": {},
        "clientInfo": {"name": "private-pleasanter-probe", "version": "1"}}, token)
    require_result(message, "initialize")
    rpc(gateway, "notifications/initialized", token=token, session_id=session_id, notification=True)
    message, _ = rpc(gateway, "tools/list", token=token, session_id=session_id)
    if "No active API key" not in message.get("error", {}).get("message", ""):
        raise RuntimeError("tools/list without key: " + json.dumps(message.get("error") or "no error")[:300])
    secret = boto3.client("secretsmanager").get_secret_value(SecretId=os.environ["TEST_CREDENTIALS_SECRET_ARN"])
    seed = json.loads(secret["SecretString"])["seed"]
    api_key = hashlib.sha512((seed + "\napi-key").encode()).hexdigest()
    other = cognito.admin_get_user(UserPoolId=outputs["PoolId"], Username="codex")
    other_sub = next(attr["Value"] for attr in other["UserAttributes"] if attr["Name"] == "sub")
    replace_key(principal, key_status(principal), api_key)
    try:
        message, _ = rpc(gateway, "tools/list", token=token, session_id=session_id)
        tools = {tool["name"]: tool for tool in require_result(message, "tools/list")["tools"]}
        check_published_tools(tools)
        print("PASS tools/list display titles, read-only and destructive hints, and disabled tool filtering")
        for name in json.loads(os.environ["DISABLED_TOOLS"]) + ["call"]:
            message, _ = rpc(gateway, "tools/call", {"name": "pleasanter___" + name, "arguments": {}},
                             token, session_id)
            if "not exposed" not in message.get("error", {}).get("message", ""):
                raise RuntimeError(f"tools/call {name}: disabled or relay tool call was not rejected")
        message, _ = rpc(gateway, "tools/call", {
            "name": "pleasanter___GetSiteTemplates", "arguments": {"_gatewayAuth": other_sub},
        }, token, session_id)
        result = require_result(message, "tools/call GetSiteTemplates")
        if not result.get("content") and not result.get("structuredContent"):
            raise RuntimeError("Pleasanter returned no template data")
        print("PASS private Pleasanter MCP GetSiteTemplates through the relay; disabled tools rejected")
        replace_key(principal, key_status(principal), secrets.token_urlsafe(32))
        require_tool_error(gateway, token, session_id, "Pleasanter rejected the registered key")
    finally:
        replace_key(principal, key_status(principal), None)
    require_tool_error(gateway, token, session_id, "No active API key")
    print("PASS anonymous and invalid token, reserved argument, wrong key, and disabled key")


def check_published_tools(tools):
    if "pleasanter___GetSiteTemplates" not in tools:
        raise RuntimeError("GetSiteTemplates was not relayed")
    if any(not name.startswith("pleasanter___") for name in tools):
        raise RuntimeError("Unexpected tool name prefix")
    for name in json.loads(os.environ["DISABLED_TOOLS"]):
        if "pleasanter___" + name in tools:
            raise RuntimeError("A disabled tool was published")
    hints = json.loads(os.environ["TOOL_HINTS"])
    for name, read_only in (("GetSiteTemplates", True), ("DeleteItem", False)):
        tool = tools.get("pleasanter___" + name)
        if tool is None:
            continue
        expected = {"readOnlyHint": read_only, "destructiveHint": not read_only, "openWorldHint": True,
                    **hints.get(name, {}).get("annotations", {})}
        annotations = tool.get("annotations", {})
        if not annotations.get("title") or any(annotations.get(key) != value for key, value in expected.items()):
            raise RuntimeError(f"Display title or safety hints are missing for {name}")
    for name, hint in hints.items():
        tool = tools.get("pleasanter___" + name)
        if tool is None:
            continue
        if "description" in hint and tool.get("description") != hint["description"]:
            raise RuntimeError("Tool hint description was not applied")
        if any(tool.get("annotations", {}).get(key) != value for key, value in hint.get("annotations", {}).items()):
            raise RuntimeError("Tool hint annotations were not applied")


def require_tool_error(url, token, session_id, expected):
    message, _ = rpc(url, "tools/call", {"name": "pleasanter___GetSiteTemplates", "arguments": {}}, token, session_id)
    result = message.get("result", {})
    if not result.get("isError") or not any(
        expected in item.get("text", "") for item in result.get("content", [])
    ):
        raise RuntimeError("Expected rejection for wrong or disabled API key")



def handler(event, context):
    result = {
        "Status": "SUCCESS", "Reason": "Probe checks complete",
        "PhysicalResourceId": event.get("PhysicalResourceId", event["StackId"] + "/Verify"),
        **{key: event[key] for key in ("StackId", "RequestId", "LogicalResourceId")},
        "Data": {"Result": "private relay passed; disabled tools excluded and rejected; tool hints applied; invalid credentials rejected"},
    }
    if event["RequestType"] != "Delete":
        try:
            run(event["ResourceProperties"])
        except Exception as exc:
            # Keep token values, response payloads and signed URLs out of logs and CFN events.
            detail = type(exc).__name__
            if isinstance(exc, urllib.error.HTTPError):
                detail += f" HTTP {exc.code}"
            elif hasattr(exc, "response"):
                detail += " " + exc.response.get("Error", {}).get("Code", "")
            elif type(exc) is RuntimeError:
                detail += " " + str(exc)
            result.update(Status="FAILED", Reason=f"{detail}; log stream {context.log_stream_name}", Data={})
    payload = json.dumps(result).encode()
    request = urllib.request.Request(event["ResponseURL"], data=payload, method="PUT",
                                     headers={"Content-Type": ""})
    with urllib.request.urlopen(request, timeout=10):
        pass
