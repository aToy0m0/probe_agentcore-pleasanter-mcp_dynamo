"""Generate one CloudFormation template with inline Lambda code."""

import hashlib
import ipaddress
import json
import os
import re
import sys
from pathlib import Path


def ref(name):
    return {"Ref": name}


def attr(name, key="Arn"):
    return {"Fn::GetAtt": [name, key]}


def sub(value):
    return {"Fn::Sub": value}


def allow(action, resource, **extra):
    return {"Effect": "Allow", "Action": action, "Resource": resource, **extra}


resources = {}

HINT_KEYS = {"description", "annotations"}


def fail(message):
    raise SystemExit("設定ファイルの誤り: " + message)


def require(section, key, pattern=None):
    value = section.get(key)
    if isinstance(value, list):
        if not value or not all(isinstance(item, str) and (pattern is None or re.fullmatch(pattern, item))
                                for item in value):
            fail(f"{key} は条件を満たす文字列の配列にしてください")
        return value
    if not isinstance(value, str) or not value or (pattern and not re.fullmatch(pattern, value)):
        fail(f"{key} が未設定か、形式が正しくありません")
    return value


def load_config(path):
    """設定ファイルを読み、デプロイ前に必要な値と形式を確かめる。"""
    config = json.loads(Path(path).read_text(encoding="utf-8"))
    network, pleasanter, cognito = config.get("network", {}), config.get("pleasanter", {}), config.get("cognito", {})
    require(network, "vpcId", r"vpc-[0-9a-f]+")
    require(network, "adapterSubnetIds", r"subnet-[0-9a-f]+")
    require(network, "adapterRouteTableIds", r"rtb-[0-9a-f]+")
    require(network, "dynamoDbPrefixListId", r"pl-[0-9a-f]+")
    if not ipaddress.IPv4Address(require(pleasanter, "privateIp", r"[0-9.]+")).is_private:
        fail("pleasanter.privateIp はプライベートIPv4アドレスにしてください")
    require(pleasanter, "securityGroupId", r"sg-[0-9a-f]+")
    require(pleasanter, "originSecretArn", r"arn:aws[a-z-]*:secretsmanager:.+")
    require(pleasanter, "testCredentialsSecretArn", r"arn:aws[a-z-]*:secretsmanager:.+")
    require(cognito, "domainPrefix", r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
    require(cognito, "callbackUrls", r"https://.+|http://(?:127\.0\.0\.1|localhost):[0-9]+/.*")
    idp = config.get("identityProvider", {"enabled": False})
    if idp.get("enabled") is True:
        for key in ("providerName", "tenantId", "clientId", "clientSecretName", "authorizeScopes"):
            require(idp, key)
    elif idp.get("enabled") is not False:
        fail("identityProvider.enabled は true か false にしてください")
    mcp = config.get("mcp", {})
    disabled, hints = mcp.get("disabledTools", []), mcp.get("toolHints", {})
    if not isinstance(disabled, list) or not all(isinstance(name, str) and name for name in disabled):
        fail("mcp.disabledTools はツール名の配列にしてください")
    if not isinstance(hints, dict) or not all(
        isinstance(hint, dict) and set(hint) <= HINT_KEYS
        and isinstance(hint.get("description", ""), str) and isinstance(hint.get("annotations", {}), dict)
        for hint in hints.values()
    ):
        fail("mcp.toolHints はツール名ごとに description と annotations だけを書いてください")
    if set(disabled) & set(hints):
        fail("mcp.disabledTools と mcp.toolHints に同じツールがあります")
    return config


config = load_config(sys.argv[1] if __name__ == "__main__" else os.environ["PLEASANTER_MCP_CONFIG"])
network, pleasanter = config["network"], config["pleasanter"]
idp = config.get("identityProvider", {"enabled": False})
entra = idp if idp["enabled"] else None
login_providers = ["COGNITO", idp["providerName"]] if entra else ["COGNITO"]
mcp_settings = {"DISABLED_TOOLS": json.dumps(config.get("mcp", {}).get("disabledTools", [])),
                "TOOL_HINTS": json.dumps(config.get("mcp", {}).get("toolHints", {}))}


def resource(name, kind, **props):
    resources[name] = {"Type": "AWS::" + kind, "Properties": props}


def role(name, service, permissions, condition=None):
    trust = {"Effect": "Allow", "Action": "sts:AssumeRole", "Principal": {"Service": service}}
    if condition:
        trust["Condition"] = condition
    resource(name, "IAM::Role", AssumeRolePolicyDocument={"Version": "2012-10-17", "Statement": [trust]},
             Policies=[{"PolicyName": "probe-only", "PolicyDocument": {
                 "Version": "2012-10-17", "Statement": permissions}}])


resource("Pool", "Cognito::UserPool", UserPoolName=ref("AWS::StackName"),
         AdminCreateUserConfig={"AllowAdminCreateUserOnly": True},
         Policies={"PasswordPolicy": {"MinimumLength": 16, "RequireUppercase": True,
                                     "RequireLowercase": True, "RequireNumbers": True,
                                     "RequireSymbols": True}},
         UserPoolTier="LITE")
resource("Client", "Cognito::UserPoolClient", UserPoolId=ref("Pool"), GenerateSecret=False,
         ExplicitAuthFlows=["ALLOW_USER_PASSWORD_AUTH", "ALLOW_REFRESH_TOKEN_AUTH"],
         AllowedOAuthFlowsUserPoolClient=True, AllowedOAuthFlows=["code"],
         AllowedOAuthScopes=["openid", "aws.cognito.signin.user.admin"],
         SupportedIdentityProviders=login_providers,
         CallbackURLs=config["cognito"]["callbackUrls"],
         PreventUserExistenceErrors="ENABLED", EnableTokenRevocation=True,
         AccessTokenValidity=15, TokenValidityUnits={"AccessToken": "minutes"})
if entra:
    # シークレット本文はテンプレートに入れず、Secrets Managerの動的参照で解決する。
    resource("EntraIdentityProvider", "Cognito::UserPoolIdentityProvider", UserPoolId=ref("Pool"),
             ProviderName=entra["providerName"], ProviderType="OIDC",
             ProviderDetails={
                 "client_id": entra["clientId"],
                 "client_secret": "{{resolve:secretsmanager:" + entra["clientSecretName"] + ":SecretString}}",
                 "authorize_scopes": entra["authorizeScopes"],
                 "oidc_issuer": f"https://login.microsoftonline.com/{entra['tenantId']}/v2.0",
                 "attributes_request_method": "GET",
             },
             AttributeMapping={"email": "email", "username": "sub"})
    resources["Client"]["DependsOn"] = "EntraIdentityProvider"
resource("LoginDomain", "Cognito::UserPoolDomain", UserPoolId=ref("Pool"),
         Domain=config["cognito"]["domainPrefix"])

for logical, username in (("Owner", "owner"), ("Codex", "codex"), ("Test", "deployment-test")):
    resource(logical + "User", "Cognito::UserPoolUser", UserPoolId=ref("Pool"),
             Username=username, MessageAction="SUPPRESS")

resource("SigningKey", "KMS::Key", KeySpec="RSA_2048", KeyUsage="SIGN_VERIFY",
         PendingWindowInDays=7, KeyPolicy={"Version": "2012-10-17", "Statement": [{
             "Effect": "Allow", "Principal": {"AWS": sub("arn:${AWS::Partition}:iam::${AWS::AccountId}:root")},
             "Action": "kms:*", "Resource": "*"}]})
resources["SigningKey"].update(DeletionPolicy="Delete", UpdateReplacePolicy="Delete")

issuer = sub("https://cognito-idp.${AWS::Region}.${AWS::URLSuffix}/${Pool}")
resource("EncryptionKey", "KMS::Key", KeySpec="SYMMETRIC_DEFAULT", KeyUsage="ENCRYPT_DECRYPT",
         EnableKeyRotation=True, PendingWindowInDays=7, KeyPolicy=resources["SigningKey"]["Properties"]["KeyPolicy"])
resources["EncryptionKey"].update(DeletionPolicy="Delete", UpdateReplacePolicy="Delete")
resource("KeyTable", "DynamoDB::Table", BillingMode="PAY_PER_REQUEST",
         AttributeDefinitions=[{"AttributeName": "principal", "AttributeType": "S"}],
         KeySchema=[{"AttributeName": "principal", "KeyType": "HASH"}])
resources["KeyTable"].update(DeletionPolicy="Delete", UpdateReplacePolicy="Delete")

store_env = {"KEY_TABLE": ref("KeyTable"), "ENCRYPTION_KEY": attr("EncryptionKey")}


def table_access(actions, prefix):
    return allow(actions, attr("KeyTable"), Condition={
        "ForAllValues:StringLike": {"dynamodb:LeadingKeys": [prefix]},
        "Null": {"dynamodb:LeadingKeys": "false"},
    })


def key_access(action):
    return allow(action, attr("EncryptionKey"), Condition={
        "StringEquals": {"kms:EncryptionContext:purpose": "pleasanter-mcp-dynamo-probe"},
        "StringLike": {"kms:EncryptionContext:principal": "user#*"},
    })


root = Path(__file__).parent
store_code = (root / "key_store.py").read_text(encoding="utf-8")
code = (root / "handlers.py").read_text(encoding="utf-8") + "\n" + store_code
verifier_code = (root / "verify.py").read_text(encoding="utf-8") + "\n" + store_code
registration_code = (root / "registration.py").read_text(encoding="utf-8") + "\n" + store_code
registration_code += "\nPAGE = " + repr((root / "registration.html").read_text(encoding="utf-8")) + "\n"

registration_endpoint = attr("RegistrationApi", "ApiEndpoint")
registration_callback = sub("${RegistrationApi.ApiEndpoint}/")
login_origin = sub("https://${LoginDomain}.auth.${AWS::Region}.amazoncognito.com")
scopes = {action: {"Fn::Join": ["", [registration_endpoint, f"/keys.{action}"]]}
          for action in ("read", "write", "delete")}
resource("RegistrationApi", "ApiGatewayV2::Api", Name=sub("${AWS::StackName}-registration"), ProtocolType="HTTP")
resource("RegistrationScope", "Cognito::UserPoolResourceServer", UserPoolId=ref("Pool"),
         Identifier=registration_endpoint, Name=sub("${AWS::StackName}-registration"),
         Scopes=[{"ScopeName": f"keys.{action}", "ScopeDescription": f"{action} own API key"}
                 for action in scopes])
resource("RegistrationClient", "Cognito::UserPoolClient", UserPoolId=ref("Pool"),
         GenerateSecret=False, AllowedOAuthFlowsUserPoolClient=True, AllowedOAuthFlows=["code"],
         AllowedOAuthScopes=["openid", *scopes.values()], CallbackURLs=[registration_callback],
         LogoutURLs=[registration_callback], SupportedIdentityProviders=login_providers,
         ExplicitAuthFlows=["ALLOW_REFRESH_TOKEN_AUTH"], PreventUserExistenceErrors="ENABLED",
         EnableTokenRevocation=True, AccessTokenValidity=15, TokenValidityUnits={"AccessToken": "minutes"})
resources["RegistrationClient"]["DependsOn"] = ["RegistrationScope", *(["EntraIdentityProvider"] if entra else [])]
resource("RegistrationAuth", "ApiGatewayV2::Authorizer", ApiId=ref("RegistrationApi"), Name="Cognito",
         AuthorizerType="JWT", IdentitySource=["$request.header.Authorization"],
         JwtConfiguration={"Audience": [ref("RegistrationClient")], "Issuer": issuer})

resource("EndpointSecurityGroup", "EC2::SecurityGroup", VpcId=network["vpcId"],
         GroupDescription="Private AWS API endpoints for the MCP adapter")
resource("AdapterSecurityGroup", "EC2::SecurityGroup", VpcId=network["vpcId"],
         GroupDescription="MCP adapter to Pleasanter and required AWS APIs",
         SecurityGroupEgress=[
             {"IpProtocol": "tcp", "FromPort": 80, "ToPort": 80,
              "DestinationSecurityGroupId": pleasanter["securityGroupId"]},
             {"IpProtocol": "tcp", "FromPort": 443, "ToPort": 443,
              "DestinationSecurityGroupId": ref("EndpointSecurityGroup")},
             {"IpProtocol": "tcp", "FromPort": 443, "ToPort": 443,
              "DestinationPrefixListId": network["dynamoDbPrefixListId"]},
         ])
for name, group, port in (
    ("PleasanterIngress", pleasanter["securityGroupId"], 80),
    ("EndpointIngress", ref("EndpointSecurityGroup"), 443),
):
    resource(name, "EC2::SecurityGroupIngress", GroupId=group, IpProtocol="tcp",
             FromPort=port, ToPort=port, SourceSecurityGroupId=ref("AdapterSecurityGroup"))
resource("DynamoDbEndpoint", "EC2::VPCEndpoint", VpcId=network["vpcId"],
         VpcEndpointType="Gateway", ServiceName=sub("com.amazonaws.${AWS::Region}.dynamodb"),
         RouteTableIds=network["adapterRouteTableIds"])
for name, service in (("KmsEndpoint", "kms"), ("SecretsEndpoint", "secretsmanager")):
    resource(name, "EC2::VPCEndpoint", VpcId=network["vpcId"], VpcEndpointType="Interface",
             ServiceName=sub(f"com.amazonaws.${{AWS::Region}}.{service}"), PrivateDnsEnabled=True,
             SubnetIds=network["adapterSubnetIds"], SecurityGroupIds=[ref("EndpointSecurityGroup")])


for name, handler, environment, permissions in [
    ("Interceptor", "intercept", {"ISSUER": issuer, "CLIENT_ID": ref("Client"),
                                  "ADAPTER_ARN": attr("Adapter"), "SIGNING_KEY": attr("SigningKey"),
                                  "ENTRA_PROVIDER": entra["providerName"] if entra else "", **mcp_settings}, [
        allow("kms:Sign", attr("SigningKey")), allow("lambda:InvokeFunction", attr("Adapter"))]),
    ("Adapter", "adapt", {**store_env, "ISSUER": issuer, "SIGNING_KEY": attr("SigningKey"),
                          "PLEASANTER_PRIVATE_IP": pleasanter["privateIp"],
                          "ORIGIN_SECRET_ARN": pleasanter["originSecretArn"],
                          "ENTRA_PROVIDER": entra["providerName"] if entra else "", **mcp_settings}, [
        allow("kms:Verify", attr("SigningKey")), table_access("dynamodb:GetItem", "user#*"),
        key_access("kms:Decrypt"), allow("secretsmanager:GetSecretValue", pleasanter["originSecretArn"]),
        # Lambda manages ENIs for this VPC attachment. These actions need wildcard resources.
        allow(["ec2:CreateNetworkInterface", "ec2:DescribeNetworkInterfaces", "ec2:DescribeSubnets",
               "ec2:DeleteNetworkInterface", "ec2:AssignPrivateIpAddresses", "ec2:UnassignPrivateIpAddresses"], "*"),
    ]),
    ("Registration", "handler", {**store_env, "ISSUER": issuer, "CLIENT_ID": ref("RegistrationClient"),
                                 "AUDIENCE": ref("RegistrationClient"), "LOGIN_ORIGIN": login_origin,
                                 "IDENTITY_PROVIDER": entra["providerName"] if entra else "COGNITO",
                                 "SCOPES": {"Fn::Join": [" ", ["openid", *scopes.values()]]}}, [
        table_access(["dynamodb:GetItem", "dynamodb:PutItem"], "user#*"), key_access("kms:Encrypt"),
    ]),
    ("Verifier", "handler", {**store_env, "ISSUER": issuer,
                              "TEST_CREDENTIALS_SECRET_ARN": pleasanter["testCredentialsSecretArn"],
                              **mcp_settings}, [
        allow(["cognito-idp:AdminGetUser", "cognito-idp:AdminSetUserPassword"], attr("Pool")),
        table_access(["dynamodb:GetItem", "dynamodb:PutItem"], "user#*"),
        allow("secretsmanager:GetSecretValue", pleasanter["testCredentialsSecretArn"]), key_access("kms:Encrypt"),
    ]),
]:
    log = name + "Log"
    resource(log, "Logs::LogGroup", RetentionInDays=180)
    role(name + "Role", "lambda.amazonaws.com", permissions + [
        allow(["logs:CreateLogStream", "logs:PutLogEvents"],
              sub("arn:${AWS::Partition}:logs:${AWS::Region}:${AWS::AccountId}:log-group:${" + log + "}:log-stream:*"))
    ])
    function_code = {"Verifier": verifier_code, "Registration": registration_code}.get(name, code)
    resource(name, "Lambda::Function", Handler="index." + handler, Runtime="python3.12",
             Timeout=240 if name == "Verifier" else 25,
             Role=attr(name + "Role"), Code={"ZipFile": function_code}, Environment={"Variables": environment},
             LoggingConfig={"LogGroup": ref(log)})
    if name == "Adapter":
        resources[name]["Properties"]["VpcConfig"] = {
            "SubnetIds": network["adapterSubnetIds"], "SecurityGroupIds": [ref("AdapterSecurityGroup")],
        }


resource("RegistrationIntegration", "ApiGatewayV2::Integration", ApiId=ref("RegistrationApi"),
         IntegrationType="AWS_PROXY", IntegrationUri=attr("Registration"), PayloadFormatVersion="2.0")
resource("RegistrationPermission", "Lambda::Permission", Action="lambda:InvokeFunction",
         FunctionName=ref("Registration"), Principal="apigateway.amazonaws.com",
         SourceArn=sub("arn:${AWS::Partition}:execute-api:${AWS::Region}:${AWS::AccountId}:${RegistrationApi}/*"))
resource("RegistrationStage", "ApiGatewayV2::Stage", ApiId=ref("RegistrationApi"), StageName="$default",
         AutoDeploy=True, DefaultRouteSettings={"ThrottlingBurstLimit": 10, "ThrottlingRateLimit": 5})
for logical, route, action in [
    ("RegistrationPage", "GET /", None),
    ("KeyStatus", "GET /me/pleasanter-key/status", "read"),
    ("KeyPut", "PUT /me/pleasanter-key", "write"),
    ("KeyDelete", "DELETE /me/pleasanter-key", "delete"),
]:
    auth = {"AuthorizationType": "NONE"} if action is None else {
        "AuthorizationType": "JWT", "AuthorizerId": ref("RegistrationAuth"),
        "AuthorizationScopes": [scopes[action]],
    }
    resource(logical, "ApiGatewayV2::Route", ApiId=ref("RegistrationApi"), RouteKey=route,
             Target=sub("integrations/${RegistrationIntegration}"), **auth)

role("GatewayRole", "bedrock-agentcore.amazonaws.com",
     [allow("lambda:InvokeFunction", [attr("Interceptor"), attr("Adapter")])],
     {"StringEquals": {"aws:SourceAccount": ref("AWS::AccountId")},
      "ArnLike": {"aws:SourceArn": sub("arn:${AWS::Partition}:bedrock-agentcore:${AWS::Region}:${AWS::AccountId}:gateway/*")}})
resource("Gateway", "BedrockAgentCore::Gateway", Name=ref("AWS::StackName"),
         RoleArn=attr("GatewayRole"), ProtocolType="MCP", AuthorizerType="CUSTOM_JWT",
         AuthorizerConfiguration={"CustomJWTAuthorizer": {
             "DiscoveryUrl": {"Fn::Join": ["", [issuer, "/.well-known/openid-configuration"]]},
             "AllowedClients": [ref("Client")],
             "AllowedScopes": ["aws.cognito.signin.user.admin"],
         }},
         InterceptorConfigurations=[{"InterceptionPoints": ["REQUEST"],
                                     "InputConfiguration": {"PassRequestHeaders": True},
                                     "Interceptor": {"Lambda": {"Arn": attr("Interceptor")}}}])
resource("Target", "BedrockAgentCore::GatewayTarget", Name="pleasanter",
         GatewayIdentifier=attr("Gateway", "GatewayIdentifier"),
         CredentialProviderConfigurations=[{"CredentialProviderType": "GATEWAY_IAM_ROLE"}],
         TargetConfiguration={"Mcp": {"Lambda": {"LambdaArn": attr("Adapter"),
                                                "ToolSchema": {"InlinePayload": [{
             # インターセプターがプリザンターの各ツール呼び出しをこの中継用ツールへ置き換える。
             "Name": "call", "Description": "Relay a Pleasanter MCP tool call (set by the interceptor)",
             "InputSchema": {"Type": "object", "Properties": {
                 "pleasanterTool": {"Type": "string", "Description": "Pleasanter tool name"},
                 "pleasanterArguments": {"Type": "object", "Description": "Pleasanter tool arguments"},
                 "_gatewayAuth": {"Type": "string", "Description": "Reserved by the Gateway"},
             }},
         }]}}}})

outputs = {
    "GatewayUrl": attr("Gateway", "GatewayUrl"), "PoolId": ref("Pool"), "ClientId": ref("Client"),
    "RegistrationUrl": registration_callback,
    "KeyTableName": ref("KeyTable"),
}
if entra:
    outputs["EntraRedirectUri"] = {"Fn::Join": ["", [login_origin, "/oauth2/idpresponse"]]}
resource("Verify", "CloudFormation::CustomResource", ServiceToken=attr("Verifier"), ServiceTimeout=260,
         PleasanterPrivateIp=pleasanter["privateIp"], McpSettings=mcp_settings,
         OriginSecretArn=pleasanter["originSecretArn"], TestCredentialsSecretArn=pleasanter["testCredentialsSecretArn"],
         ProbeRevision=hashlib.sha256((code + verifier_code).encode()).hexdigest(),
         **{key: outputs[key] for key in ("GatewayUrl", "PoolId", "ClientId")})
resources["Verify"]["DependsOn"] = ["Target", "TestUser", "PleasanterIngress", "EndpointIngress",
                                    "DynamoDbEndpoint", "KmsEndpoint", "SecretsEndpoint"]
outputs["Verification"] = attr("Verify", "Result")

if __name__ == "__main__":
    print(json.dumps({"AWSTemplateFormatVersion": "2010-09-09",
                      "Description": "Cognito and private Pleasanter MCP with DynamoDB and KMS",
                      "Resources": resources,
                      "Outputs": {key: {"Value": value} for key, value in outputs.items()}}, indent=2))
