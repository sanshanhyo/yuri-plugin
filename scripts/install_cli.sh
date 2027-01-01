#!/usr/bin/env bash
set -euo pipefail
# Fixed official Linux x64 binary. Do not install dependencies or run npm hooks.
cd "${RUNNER_TEMP:?}"
curl --fail --silent --show-error --proto '=https' --max-time 90 --retry 2 \
  https://registry.npmjs.org/@github/copilot-linux-x64/-/copilot-linux-x64-1.0.129.tgz -o cli.tgz
test "$(openssl dgst -sha512 -binary cli.tgz | openssl base64 -A)" = '1LcDFLzfkcIRhGK4nyaPLaASjb28THwld+Q1ZLLihVL1ok1AjRk0y7BRzvVvaefQnd1nDTAybAuq/6/XGqw8Rw=='
mkdir -p copilot-cli
tar -xzf cli.tgz -C copilot-cli --strip-components=1 package/copilot
test -x copilot-cli/copilot
