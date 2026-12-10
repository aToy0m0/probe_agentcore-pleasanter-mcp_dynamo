# デプロイ・接続手順

## 1. 接続先と設定を確認する

- [README の設定手順](../README.md#1-設定ファイルを用意する) に沿って設定ファイルを用意します。Lambda 用のサブネットとルートテーブルは、既存の Pleasanter EC2 と同じ VPC 内から選びます。
- Pleasanter の MCP を有効にし、EC2 の TCP 80 で `/mcp` を提供します。Nginx のオリジン検証値を `originSecretArn` が指す JSON の `seed` と一致させ、利用者の `X-API-Key` を Pleasanter へ転送できるようにします。
- デプロイ検証用の Pleasanter アカウントを用意します。検証 Lambda は `testCredentialsSecretArn` が指す JSON の `seed` に改行1文字と `api-key` を順に連結し、UTF-8 で SHA-512 を計算した16進文字列を API キーとして使います。事前に同じキーを検証アカウントで有効にします。

## 2. 差分を確認してデプロイする

```text
npm ci
python -m pip install -r requirements-dev.txt
python -m unittest -v
npx cdk diff --profile DEPLOY_PROFILE
```

`DEPLOY_PROFILE` は対象アカウントのデプロイ用プロファイルに置き換えます。別の設定ファイルを使う場合は、後続のコマンドでも同じ `-c config=<パス>` を指定します。

```text
npx cdk deploy --profile DEPLOY_PROFILE
```

`Verification` 出力と検証 Lambda の CloudWatch ログで合否を確認します。検証 Lambda は専用 Cognito ユーザーに API キーを一時登録し、ツールの表示名とヒント、読み取り呼び出し、除外ツールと無効キーの拒否を確認します。

## 3. API キーを登録して Claude から接続する

1. Entra ID 連携を有効にした場合は、`EntraRedirectUri` の URI を Entra のアプリ登録に Web リダイレクト URI として追加します。
2. `RegistrationUrl` を開き、Claude の接続に使う Cognito アカウントでログインして、自分の Pleasanter API キーを登録します。
3. Claude の Web カスタムコネクタに `GatewayUrl` を設定します。OAuth クライアントには「Use your own OAuth client」を選び、`ClientId` を入力します。このクライアントにシークレットはありません。 [Claude のカスタムコネクタ設定](https://support.claude.com/en/articles/11175166-get-started-with-custom-connectors-using-remote-mcp)
4. Claude でコネクタを有効にし、サイトテンプレート一覧を取得します。「読み取り専用ツール」に参照ツールが表示されることも確認します。

Claude Code を使う場合は、次のコマンドで登録して `/mcp` からログインします。Cognito の `cognito.callbackUrls` に Claude Code が使用する URI を登録します。通常は `http://localhost:38580/callback` です。 [Claude Code の MCP 設定](https://code.claude.com/docs/en/mcp#use-pre-configured-oauth-credentials)

```text
claude mcp add --transport http --client-id <ClientId> --callback-port 38580 pleasanter <GatewayUrl>
```

## 4. 接続結果を確認する

| 症状 | 確認箇所 |
| --- | --- |
| OAuth のリダイレクト URI が一致しない | クライアントが送る URI と `cognito.callbackUrls` のホスト名・ポート・パスが一致するか確認します。 |
| `No active API key` | Claude と登録画面で同じ Cognito ユーザーを使い、そのユーザーのキーが登録済みか確認します。 |
| キーが拒否される | Pleasanter 側でキーが有効か、接続先の Nginx がそのキーを転送するか確認します。 |
| `ReadOnlyMode` で書き込みが拒否される | 接続先の Pleasanter の `McpServer.json` を確認します。書き込みを許可する環境では `ReadOnlyMode` を `false` にして Pleasanter を再起動します。利用者には対象サイトで必要な権限も付与します。 |
| ツール一覧や表示名が更新されない | `GatewayUrl` が対象スタックの出力と一致するか、再接続後のツール一覧に変更が出るか確認します。 |

検証環境を撤収するときは必要なログを保存し、同じ設定とプロファイルで `npx cdk destroy --profile DEPLOY_PROFILE` を実行します。
