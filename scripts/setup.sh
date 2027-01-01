#!/usr/bin/env bash
# Only run on a clean checkout of the trusted default branch.
set -euo pipefail
: "${RUNNER_TEMP:?set RUNNER_TEMP to a private temporary directory}"
python3 -m pip install --only-binary=:all: --disable-pip-version-check \
  tree-sitter==0.25.2 tree-sitter-lua==0.5.0 jsonschema==4.25.1
cd "$RUNNER_TEMP"
curl --fail --silent --show-error --proto '=https' --max-time 45 --retry 2 \
  https://www.lua.org/ftp/lua-5.5.1.tar.gz -o lua.tgz
echo '1c4b4068d67061f2a2231ad2b5422e77acea1487ea9890f6320af614f4373dce  lua.tgz' | sha256sum -c -
tar -xzf lua.tgz
make -s -C lua-5.5.1/src -j2 luac
