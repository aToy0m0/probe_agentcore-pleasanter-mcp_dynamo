# AgentCore Gateway で利用者別の API キーを扱う検証

Cognito で認証した利用者の Pleasanter API キーを KMS で暗号化して DynamoDB に保存します。AgentCore Gateway のターゲット Lambda は対応するキーを復号し、VPC 内から Pleasanter EC2 のプライベート IPv4 アドレスにある `/mcp` に接続します。Pleasanter 公式 MCP のツールを中継し、設定で指定したツールを除外してツールヒントを付けます。

設定ファイルの `mcp.disabledTools` に書いたツール（例：`SendEmail`）は一覧に出さず、呼び出しも拒否します。`mcp.toolHints` で説明文と `readOnlyHint` などの注釈を上書きできます。仕組みは「ツールの中継」を参照してください。

| 経路 | 処理 |
| --- | --- |
| ブラウザ → API Gateway → 登録 Lambda | Cognito の認可コードと PKCE でログイン。ルートごとに scope を検証し、キーを暗号化して登録する。登録状態の確認では復号しない。 |
| MCP クライアント → AgentCore Gateway → Lambda | インターセプターが Cognito で本人を確認して署名。アダプターが署名を検証し、`iss` と `sub` から項目を特定する。 |
| アダプター → Pleasanter MCP | DynamoDB を強い整合性で読み、対称 KMS 鍵で復号。EC2 のプライベート IP に `X-API-Key` と既存 Nginx の `X-Origin-Verify` を送信する。 |

登録 Lambda は暗号化、アダプターは復号の権限を持ちます。暗号化コンテキストに用途と利用者の主キーを含めます。共有実行ロールで利用者を分離する境界は、認証済みの情報からサーバー側で項目を選ぶ処理です。

更新・解除は読み取った版を条件に書き込み、競合時は HTTP 409 を返します。解除すると暗号文を持たない無効行が残り、以後の取得でキーを使えなくなります。実行中の呼び出しで取得済みのキーや、Pleasanter 側のキーの有効性は影響を受けません。

Lambda の送信先を Pleasanter の TCP 80、DynamoDB の Gateway VPC Endpoint、KMS と Secrets Manager の Interface VPC Endpoint に制限します。Pleasanter 側では Lambda 専用のセキュリティグループからの TCP 80 を許可します。Lambda と Nginx の間は VPC 内の HTTP です。Interface VPC Endpoint は稼働中に時間課金されます。

ログは180日保持に設定し、スタック削除時にはテーブルとロググループも削除します。KMS 鍵は7日間の削除待ちに入ります。

## 実行

Node.js 22 以降、Python 3.12、AWS CLI、対象アカウントの `us-east-1` で CDK のブートストラップ済み環境とデプロイ権限が必要です。

### 1. 設定ファイルを用意する

設定は `config/pleasanter-mcp.config.json` に集約します。このファイルは Git の管理対象外です。例をコピーして、自分の環境の値に書き換えます。

```text
copy config\pleasanter-mcp.config.example.json config\pleasanter-mcp.config.json
```

| 項目 | 内容 |
| --- | --- |
| `stackName`, `region` | CloudFormation のスタック名とリージョン |
| `network` | Pleasanter と同じ VPC、Lambda 用サブネットとその関連ルートテーブル、対象リージョンの DynamoDB マネージドプレフィックスリスト。VPC の DNS 解決と DNS ホスト名を有効にする |
| `pleasanter` | Nginx を稼働させる EC2 のプライベート IPv4 アドレスとセキュリティグループ、既存 Nginx 用 `X-Origin-Verify` の値を JSON の `seed` に持つシークレットの ARN、デプロイ時の検証用 API キーの導出に使う `seed` を持つシークレットの ARN |
| `cognito` | Cognito のドメインプレフィックスと OAuth のコールバック URL。claude.ai は `https://claude.ai/api/mcp/auth_callback`、Claude Code は `http://localhost:<ポート>/callback` |
| `identityProvider` | Microsoft Entra ID との OIDC 連携。`enabled` を `true` にすると、Cognito の外部 IdP として登録する。クライアントシークレットは本文を書かず、Secrets Manager のシークレット名だけを書く |
| `mcp.disabledTools` | Pleasanter 公式 MCP のツールのうち配信しないもの。一覧から外し、呼び出しも拒否する |
| `mcp.toolHints` | ツールごとに説明文 `description` と注釈 `annotations`（`readOnlyHint` など）を上書きする |

ツールの表示名には `GetItems` のような元の名前を使います。ツールの呼び出し名は `pleasanter___GetItems` です。読み取り専用・破壊的操作の既定の分類は [Pleasanter PR #793](https://github.com/Implem/Implem.Pleasanter/pull/793/files) に準拠します。

書き込み可否は、接続先の Pleasanter 本体の `McpServer.json` にある `ReadOnlyMode` と利用者の権限で決まります。

別の設定ファイルを使う場合は、CDK のコマンドに `-c config=<パス>` を付けます。必須項目の不足や形式の誤りは、テンプレートの生成時に止まります。

### 2. デプロイする

```text
npm ci
python -m pip install -r requirements-dev.txt
python -m unittest -v
npx cdk diff --profile DEPLOY_PROFILE
npx cdk deploy --profile DEPLOY_PROFILE
```

デプロイ時に専用 Cognito ユーザー `deployment-test` を使って実機検証します。検証 Lambda は API キーを暗号化して専用ユーザーに一時登録し、ツール一覧の中継、除外ツールの非公開と呼び出し拒否、ツールヒントの反映、実際のツール呼び出し、認証拒否を確認した後で無効化します。

- `Verification` 出力と検証 Lambda の CloudWatch ログで合否を確認します。
- Entra ID 連携を有効にした場合は、`EntraRedirectUri` 出力の URI を Entra のアプリ登録に Web のリダイレクト URI として追加します。
- `RegistrationUrl` の登録画面でログインし、自分の Pleasanter API キーを登録します。
- 作業が終わったら、必要なログを先に保存し、`npx cdk destroy --profile DEPLOY_PROFILE` で検証環境を削除します。

### 3. Claude から接続する

`GatewayUrl` 出力が MCP エンドポイントです。OAuth のクライアント ID は `ClientId` 出力の値で、クライアントシークレットはありません。

- claude.ai：カスタムコネクタに `GatewayUrl` を登録し、詳細設定の OAuth Client ID に `ClientId` を入力します。
- Claude Code：`claude mcp add --transport http --client-id <ClientId> --callback-port 38580 pleasanter <GatewayUrl>` で登録し、`/mcp` からログインします。

## ツールの中継

AgentCore Gateway は登録した名前のツールしか呼び出させないため、Gateway には中継用のツール `pleasanter___call` だけを登録します。`tools/list` はインターセプターが受け、本人の API キーで Pleasanter 公式 MCP のツール一覧を取得し、`mcp.disabledTools` を除いて `mcp.toolHints` を適用した一覧を返します。`tools/call` はインターセプターが除外ツールを拒否し、呼び出すツール名を署名した本人情報に含めたうえで中継用ツールへ置き換えます。アダプターは署名とツール名の一致を確かめてから Pleasanter を呼び出します。API キーを登録していない利用者には、ツール一覧の取得でエラーを返します。

## プライベート接続の検証結果

2026年12月10日、`us-east-1` で Lambda から EC2 のプライベート IP への MCP 初期化と、Gateway 経由の `GetSiteTemplates` を確認しました。ツール一覧で表示名と読み取り専用・破壊的操作のヒントを確認しました。匿名アクセス、無効トークン、誤った Pleasanter API キー、無効化したキーは拒否されました。

## モック構成で過去に確認した範囲

2026年11月10日に `us-east-1` でデプロイしたモック構成では、Cognito の2ユーザーで MCP のツール一覧と呼び出しを確認しました。利用者分離、予約引数の置き換え、誤キー・無効キーの拒否、古い版での更新拒否、再登録が合格しました。登録画面の HTTP 200 と未認証の状態取得に対する HTTP 401 も確認しました。

[構成図と設計](docs/architecture.md) · [認証シーケンス図](docs/gateway-auth-sequence.md) · [リソース一覧](docs/stack-resources.md) · [検証結果](docs/verification.md)
