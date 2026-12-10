# スタックリソース

## 現行の Pleasanter 接続

| 機能 | 数と内訳 |
| --- | --- |
| API Gateway | HTTP API 1つ。4ルート、JWT Authorizer、Integration、Stage を含む。 |
| Cognito | ユーザープール1つ。クライアント2つ、ログインドメイン、スコープ定義、ローカルユーザー3人を含む。Entra ID の有効化時に OIDC プロバイダーを1つ加える。 |
| AgentCore Gateway | Gateway 1つ、Lambda Target 1つ。 |
| Lambda | 関数4本。キー登録、インターセプター、アダプター、デプロイ時検証。 |
| DynamoDB | 利用者の API キーを暗号化して保管するテーブル1つ。 |
| KMS | 1サービス・2鍵。本人情報の署名用 RSA 鍵と API キー暗号化用の対称鍵。 |
| VPC 接続 | DynamoDB の Gateway Endpoint 1つ、KMS と Secrets Manager の Interface Endpoint 2つ、セキュリティグループ2つと受信ルール2つ。 |

IAM ロール5本、180日保持のロググループ4本、デプロイ検証用のカスタムリソース1件を含め、生成する CloudFormation 定義は43件です。Entra ID 有効時は44件です。既存の VPC、Pleasanter EC2、Secrets Manager のシークレットと CDK bootstrap は別途用意します。CDK が出力に追加するメタデータはこの件数に含めません。

## 旧モック構成

構成は機能単位で次のように数える。

| 機能 | 数と内訳 |
| --- | --- |
| API Gateway | HTTP API 1つ。4ルート、JWT Authorizer、Integration、Stage を含む。 |
| Cognito | ユーザープール1つ。クライアント2つ、ログインドメイン、スコープ定義、検証ユーザー2人を含む。 |
| AgentCore Gateway | Gateway 1つ。Lambda Target 1つを含む。 |
| Lambda | 関数5本。登録、インターセプター、アダプター、モック、自動検証。 |
| DynamoDB | テーブル1つ。利用者の暗号文とモック照合用の項目を保存する。 |
| KMS | 1サービス・2鍵。本人情報の署名用 RSA 鍵と、API キー本文の暗号化用対称鍵。 |

補助リソースは IAM ロール6本、ロググループ5本、デプロイ時のカスタムリソース1件。以下は CloudFormation の管理対象を照合するための定義一覧。

アプリのテンプレートは39件のリソースを定義する。環境によって CDK が CDKMetadata を追加する。共有の CDK bootstrap リソースは別スタックが管理する。

| AWS サービス | CloudFormation 型 | 論理 ID |
| --- | --- | --- |
| Cognito | `AWS::Cognito::UserPool` | `Pool` |
| Cognito | `AWS::Cognito::UserPoolClient` | `Client` |
| Cognito | `AWS::Cognito::UserPoolDomain` | `LoginDomain` |
| Cognito | `AWS::Cognito::UserPoolUser` | `OwnerUser` |
| Cognito | `AWS::Cognito::UserPoolUser` | `CodexUser` |
| Cognito | `AWS::Cognito::UserPoolResourceServer` | `RegistrationScope` |
| Cognito | `AWS::Cognito::UserPoolClient` | `RegistrationClient` |
| API Gateway | `AWS::ApiGatewayV2::Api` | `RegistrationApi` |
| API Gateway | `AWS::ApiGatewayV2::Authorizer` | `RegistrationAuth` |
| API Gateway | `AWS::ApiGatewayV2::Integration` | `RegistrationIntegration` |
| API Gateway | `AWS::ApiGatewayV2::Stage` | `RegistrationStage` |
| API Gateway | `AWS::ApiGatewayV2::Route` | `RegistrationPage` |
| API Gateway | `AWS::ApiGatewayV2::Route` | `KeyStatus` |
| API Gateway | `AWS::ApiGatewayV2::Route` | `KeyPut` |
| API Gateway | `AWS::ApiGatewayV2::Route` | `KeyDelete` |
| AgentCore | `AWS::BedrockAgentCore::Gateway` | `Gateway` |
| AgentCore | `AWS::BedrockAgentCore::GatewayTarget` | `Target` |
| Lambda | `AWS::Lambda::Function` | `Interceptor` |
| Lambda | `AWS::Lambda::Function` | `Adapter` |
| Lambda | `AWS::Lambda::Function` | `Mock` |
| Lambda | `AWS::Lambda::Function` | `Registration` |
| Lambda | `AWS::Lambda::Function` | `Verifier` |
| Lambda | `AWS::Lambda::Url` | `MockUrl` |
| Lambda | `AWS::Lambda::Permission` | `RegistrationPermission` |
| DynamoDB | `AWS::DynamoDB::Table` | `KeyTable` |
| KMS | `AWS::KMS::Key` | `SigningKey` |
| KMS | `AWS::KMS::Key` | `EncryptionKey` |
| IAM | `AWS::IAM::Role` | `InterceptorRole` |
| IAM | `AWS::IAM::Role` | `AdapterRole` |
| IAM | `AWS::IAM::Role` | `MockRole` |
| IAM | `AWS::IAM::Role` | `RegistrationRole` |
| IAM | `AWS::IAM::Role` | `VerifierRole` |
| IAM | `AWS::IAM::Role` | `GatewayRole` |
| CloudWatch Logs | `AWS::Logs::LogGroup` | `InterceptorLog` |
| CloudWatch Logs | `AWS::Logs::LogGroup` | `AdapterLog` |
| CloudWatch Logs | `AWS::Logs::LogGroup` | `MockLog` |
| CloudWatch Logs | `AWS::Logs::LogGroup` | `RegistrationLog` |
| CloudWatch Logs | `AWS::Logs::LogGroup` | `VerifierLog` |
| CloudFormation | `AWS::CloudFormation::CustomResource` | `Verify` |

構成図では IAM ロール、ロググループ、KMS 鍵、各サービスの設定リソースをまとめて表示している。

[AWS 構成図と設計](architecture.md)
