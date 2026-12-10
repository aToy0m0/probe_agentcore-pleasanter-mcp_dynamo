"""Check the generated Lambda code and role boundaries without AWS calls."""

import json
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import os

from botocore.exceptions import ClientError

EXAMPLE_CONFIG = "config/pleasanter-mcp.config.example.json"
os.environ["PLEASANTER_MCP_CONFIG"] = EXAMPLE_CONFIG
import build  # noqa: E402


class ProbeTest(unittest.TestCase):
    def setUp(self):
        self.registration = {}
        exec(build.registration_code, self.registration)
        self.ddb, self.kms = Mock(), Mock()
        self.ddb.get_item.return_value = {}
        self.kms.encrypt.return_value = {"CiphertextBlob": b"ciphertext"}
        env = patch.dict("os.environ", {"KEY_TABLE": "probe", "ENCRYPTION_KEY": "kms",
                                         "ISSUER": "issuer", "CLIENT_ID": "client", "AUDIENCE": "client"})
        clients = patch("boto3.client", side_effect={"dynamodb": self.ddb, "kms": self.kms}.__getitem__)
        self.addCleanup(env.stop)
        self.addCleanup(clients.stop)
        env.start()
        clients.start()

    def request(self, route, body=None, client="client"):
        return self.registration["handler"]({
            "routeKey": route, "body": json.dumps(body),
            "requestContext": {"authorizer": {"jwt": {"claims": {
                "iss": "issuer", "sub": "owner-id", "token_use": "access", "client_id": client,
            }}}},
        }, SimpleNamespace(aws_request_id="test"))

    def test_registration_binds_ciphertext_to_authenticated_principal(self):
        route = "PUT /me/pleasanter-key"
        self.assertEqual(self.request(route, {"apiKey": "dummy", "sub": "other"})["statusCode"], 400)
        self.assertEqual(self.request(route, {"apiKey": "dummy"}, client="mcp-client")["statusCode"], 401)
        self.ddb.get_item.assert_not_called()
        self.assertEqual(self.request(route, {"apiKey": "dummy"})["statusCode"], 200)
        written = self.ddb.put_item.call_args.kwargs
        principal = self.registration["principal_id"]("issuer", "owner-id")
        self.assertEqual(written["Item"]["principal"], {"S": principal})
        self.assertEqual(written["Item"]["ciphertext"], {"B": b"ciphertext"})
        self.assertNotIn("dummy", repr(written))
        self.assertEqual(self.kms.encrypt.call_args.kwargs["EncryptionContext"]["principal"], principal)

    def test_stale_delete_returns_conflict_and_status_does_not_decrypt(self):
        self.ddb.get_item.return_value = {"Item": {
            "revision": {"S": "old"}, "state": {"S": "active"}, "updatedAt": {"S": "date"},
        }}
        status = self.request("GET /me/pleasanter-key/status")
        self.assertEqual(json.loads(status["body"]), {"registered": True, "updatedAt": "date"})
        self.assertTrue(self.ddb.get_item.call_args.kwargs["ConsistentRead"])
        self.ddb.put_item.side_effect = ClientError(
            {"Error": {"Code": "ConditionalCheckFailedException"}}, "PutItem")
        self.assertEqual(self.request("DELETE /me/pleasanter-key")["statusCode"], 409)
        written = self.ddb.put_item.call_args.kwargs
        self.assertEqual(written["ExpressionAttributeValues"], {":revision": {"S": "old"}})
        self.assertEqual(written["Item"]["state"], {"S": "disabled"})
        self.assertNotIn("ciphertext", written["Item"])
        self.kms.decrypt.assert_not_called()
        self.kms.encrypt.assert_not_called()

    def test_adapter_does_not_decrypt_disabled_keys(self):
        adapter = {}
        exec(build.code, adapter)
        self.ddb.get_item.return_value = {"Item": {"state": {"S": "disabled"}}}
        self.assertIsNone(adapter["load_key"]("user#owner"))
        self.kms.decrypt.assert_not_called()
        self.ddb.get_item.return_value = {"Item": {
            "state": {"S": "active"}, "ciphertext": {"B": b"ciphertext"},
        }}
        self.kms.decrypt.return_value = {"Plaintext": b"dummy"}
        self.assertEqual(adapter["load_key"]("user#owner"), "dummy")
        self.assertEqual(self.kms.decrypt.call_args.kwargs["EncryptionContext"]["principal"], "user#owner")
        self.assertTrue(self.ddb.get_item.call_args.kwargs["ConsistentRead"])

    def test_generated_roles_split_key_permissions(self):
        def actions(name):
            role = build.resources[name + "Role"]["Properties"]
            statements = role["Policies"][0]["PolicyDocument"]["Statement"]
            return {action for statement in statements for action in (
                statement["Action"] if isinstance(statement["Action"], list) else [statement["Action"]]
            )}

        self.assertIn("kms:Encrypt", actions("Registration"))
        self.assertNotIn("kms:Decrypt", actions("Registration"))
        self.assertIn("kms:Decrypt", actions("Adapter"))
        self.assertNotIn("dynamodb:PutItem", actions("Adapter"))
        self.assertIn("kms:Verify", actions("Adapter"))
        self.assertIn("secretsmanager:GetSecretValue", actions("Adapter"))
        self.assertNotIn("lambda:InvokeFunctionUrl", actions("Adapter"))
        self.assertEqual(build.resources["Adapter"]["Properties"]["VpcConfig"]["SubnetIds"],
                         ["subnet-0123456789abcdef0"])
        self.assertNotIn("VpcConfig", build.resources["Interceptor"]["Properties"])
        self.assertFalse(any(resource["Type"] == "AWS::SecretsManager::Secret"
                             for resource in build.resources.values()))


MCP_ENV = {"DISABLED_TOOLS": json.dumps(["SendEmail"]), "ENTRA_PROVIDER": "",
           "TOOL_HINTS": json.dumps({"GetSiteTemplates": {
               "description": "hinted", "annotations": {"readOnlyHint": True}}})}


def load_handlers():
    handlers = {}
    exec(build.code, handlers)
    return handlers


class ConfigTest(unittest.TestCase):
    def write(self, change):
        import copy
        import tempfile
        with open(EXAMPLE_CONFIG, encoding="utf-8") as source:
            config = json.load(source)
        changed = copy.deepcopy(config)
        change(changed)
        handle = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8")
        json.dump(changed, handle)
        handle.close()
        self.addCleanup(os.unlink, handle.name)
        return handle.name

    def test_example_config_is_valid(self):
        self.assertEqual(build.load_config(EXAMPLE_CONFIG)["mcp"]["disabledTools"], ["SendEmail"])

    def test_invalid_values_stop_before_deploy(self):
        for change in (
            lambda c: c["pleasanter"].update(privateIp="8.8.8.8"),
            lambda c: c["network"].update(adapterSubnetIds=[]),
            lambda c: c["identityProvider"].update(enabled=True, clientSecretName=""),
            lambda c: c["mcp"].update(toolHints={"GetSiteTemplates": {"inputSchema": {}}}),
            lambda c: c["mcp"].update(toolHints={"SendEmail": {}}),
        ):
            with self.assertRaises(SystemExit):
                build.load_config(self.write(change))

    def test_entra_template_references_secret_without_value(self):
        import importlib
        path = self.write(lambda c: c["identityProvider"].update(enabled=True))
        with patch.dict("os.environ", {"PLEASANTER_MCP_CONFIG": path}):
            entra_build = importlib.reload(build)
        self.addCleanup(importlib.reload, build)
        provider = entra_build.resources["EntraIdentityProvider"]["Properties"]
        self.assertEqual(provider["ProviderDetails"]["client_secret"],
                         "{{resolve:secretsmanager:pleasanter-mcp/entra/client-secret:SecretString}}")
        for client in ("Client", "RegistrationClient"):
            self.assertIn("MicrosoftEntraID", entra_build.resources[client]["Properties"]["SupportedIdentityProviders"])
        self.assertIn("EntraRedirectUri", entra_build.outputs)


class RelayTest(unittest.TestCase):
    def test_published_tools_exclude_disabled_and_apply_hints(self):
        handlers = load_handlers()
        with patch.dict("os.environ", MCP_ENV):
            tools = handlers["published_tools"]([
                {"name": "GetSiteTemplates", "description": "raw", "annotations": {"title": "t"}},
                {"name": "SendEmail", "description": "mail"},
                {"name": "GetItems", "description": "items", "annotations": {"readOnlyHint": False}},
                {"name": "CreateItemJson"},
                {"name": "DeleteItem"},
                {"name": "UpdateView"},
                {"name": "OtherTool", "annotations": {"idempotentHint": True}},
            ])
        self.assertEqual([tool["name"] for tool in tools], ["pleasanter___" + name for name in (
            "GetSiteTemplates", "GetItems", "CreateItemJson", "DeleteItem", "UpdateView", "OtherTool")])
        self.assertEqual(tools[0]["description"], "hinted")
        for tool, title, read_only in zip(
            tools[:5], ("t", "GetItems", "CreateItemJson", "DeleteItem", "UpdateView"),
            (True, True, True, False, False),
        ):
            self.assertEqual(tool["annotations"], {
                "title": title, "readOnlyHint": read_only, "destructiveHint": not read_only, "openWorldHint": True,
            })
        self.assertEqual(tools[5]["annotations"], {"title": "OtherTool", "idempotentHint": True})

    def intercept(self, name, arguments, username="owner"):
        handlers = load_handlers()
        claims = {"iss": "issuer", "client_id": "client", "sub": "sub"}
        token = "h." + handlers["encode"](json.dumps(claims).encode()).decode() + ".s"
        cognito, kms = Mock(), Mock()
        cognito.get_user.return_value = {"Username": username, "UserAttributes": [{"Name": "sub", "Value": "sub"}]}
        kms.sign.return_value = {"Signature": b"sig"}
        event = {"mcp": {"gatewayRequest": {"headers": {"Authorization": "Bearer " + token}, "body": {
            "jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}}}}}
        env = {**MCP_ENV, "ISSUER": "issuer", "CLIENT_ID": "client", "SIGNING_KEY": "k"}
        with patch.dict("os.environ", env), \
                patch("boto3.client", side_effect={"cognito-idp": cognito, "kms": kms}.__getitem__):
            return handlers["intercept"](event, None), handlers

    def test_interceptor_rewrites_calls_to_relay_tool(self):
        result, handlers = self.intercept("pleasanter___GetItems", {"siteId": 1, "_gatewayAuth": "spoof"})
        params = result["mcp"]["transformedGatewayRequest"]["body"]["params"]
        self.assertEqual(params["name"], "pleasanter___call")
        self.assertEqual(params["arguments"]["pleasanterTool"], "GetItems")
        self.assertEqual(params["arguments"]["pleasanterArguments"], {"siteId": 1})
        signed = json.loads(handlers["decode"](params["arguments"]["_gatewayAuth"].split(".")[1].encode()))
        self.assertEqual(signed["tool"], "GetItems")

    def test_interceptor_rejects_disabled_relay_and_unknown_users(self):
        for name in ("pleasanter___SendEmail", "pleasanter___call", "other___GetItems"):
            result, _ = self.intercept(name, {})
            self.assertIn("not exposed", result["mcp"]["transformedGatewayResponse"]["body"]["error"]["message"])
        result, _ = self.intercept("pleasanter___GetItems", {}, username="MicrosoftEntraID_abc")
        self.assertEqual(result["mcp"]["transformedGatewayResponse"]["statusCode"], 403)

    def test_federated_users_are_accepted_only_when_enabled(self):
        handlers = load_handlers()
        with patch.dict("os.environ", {"ENTRA_PROVIDER": "MicrosoftEntraID"}):
            self.assertTrue(handlers["allowed_user"]("MicrosoftEntraID_abc"))
            self.assertFalse(handlers["allowed_user"]("OtherIdP_abc"))
        with patch.dict("os.environ", {"ENTRA_PROVIDER": ""}):
            self.assertFalse(handlers["allowed_user"]("MicrosoftEntraID_abc"))

    def test_adapter_rejects_tool_not_bound_to_signature(self):
        handlers = load_handlers()
        payload = handlers["encode"](json.dumps({
            "iss": "issuer", "sub": "sub", "user": "owner", "method": "tools/call",
            "tool": "GetItems", "exp": 9999999999}).encode())
        envelope = (handlers["encode"](handlers["JWS_HEADER"]) + b"." + payload + b".c2ln").decode()
        kms = Mock()
        kms.verify.return_value = {"SignatureValid": True}
        with patch.dict("os.environ", {**MCP_ENV, "ISSUER": "issuer", "SIGNING_KEY": "k"}), \
                patch("boto3.client", return_value=kms):
            result = handlers["adapt"]({"_gatewayAuth": envelope, "pleasanterTool": "DeleteItems"}, None)
        self.assertTrue(result["isError"])
        self.assertIn("identity rejected", result["content"][0]["text"])
        kms.decrypt.assert_not_called()


class PleasanterRequestTest(unittest.TestCase):
    def test_call_params_are_not_replaced_by_initialize_params(self):
        handlers = load_handlers()
        sent = []

        def fake_request(opener, url, headers, method, params, request_id=None):
            sent.append((method, params))
            if method == "initialize":
                return {"protocolVersion": "2025-06-18"}, {"Mcp-Session-Id": "s"}
            return {"ok": True}, {}

        secrets = Mock()
        secrets.get_secret_value.return_value = {"SecretString": json.dumps({"seed": "a" * 32})}
        handlers["request_mcp"] = fake_request
        handlers["boto3"] = SimpleNamespace(client=lambda name: secrets)
        with patch.dict(os.environ, {"PLEASANTER_PRIVATE_IP": "10.0.0.10", "ORIGIN_SECRET_ARN": "arn"}):
            handlers["pleasanter_request"]("key", "tools/call", {"name": "GetSiteTemplates", "arguments": {}})
        self.assertEqual(sent[-1], ("tools/call", {"name": "GetSiteTemplates", "arguments": {}}))
