const { App, Stack } = require("aws-cdk-lib");
const { CfnInclude } = require("aws-cdk-lib/cloudformation-include");
const { execFileSync } = require("node:child_process");
const { existsSync, readFileSync, writeFileSync } = require("node:fs");
const { join, resolve } = require("node:path");

const app = new App();
// 設定ファイルは既定で config/pleasanter-mcp.config.json。別のファイルは -c config=<パス> で指定する。
const configFile = resolve(__dirname, app.node.tryGetContext("config") ?? "config/pleasanter-mcp.config.json");
if (!existsSync(configFile)) {
  throw new Error(`設定ファイルがありません: ${configFile}\n` +
    "config/pleasanter-mcp.config.example.json をコピーして値を書き換えてください。");
}
const config = JSON.parse(readFileSync(configFile, "utf8"));

const templateFile = join(__dirname, "template.json");
writeFileSync(templateFile, execFileSync("python", [join(__dirname, "build.py"), configFile]));
const stack = new Stack(app, config.stackName, {
  env: { account: process.env.CDK_DEFAULT_ACCOUNT, region: config.region },
});
new CfnInclude(stack, "Probe", { templateFile });
