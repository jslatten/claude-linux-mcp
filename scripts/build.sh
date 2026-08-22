#!/usr/bin/env bash
# Package the extension as a .mcpb bundle.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

NAME="$(python3 -c 'import json;print(json.load(open("manifest.json"))["name"])')"
VERSION="$(python3 -c 'import json;print(json.load(open("manifest.json"))["version"])')"
OUT="$ROOT/dist/${NAME}-${VERSION}.mcpb"

echo "Validating manifest.json"
python3 - <<'PY'
import json
import sys

manifest = json.load(open("manifest.json"))
required = ["manifest_version", "name", "version", "description", "author", "server"]
missing = [k for k in required if k not in manifest]
if missing:
    sys.exit(f"manifest.json is missing required keys: {', '.join(missing)}")

entry = manifest["server"]["entry_point"]
import os
if not os.path.exists(entry):
    sys.exit(f"server.entry_point does not exist: {entry}")
print(f"  ok: {manifest['name']} v{manifest['version']}, {len(manifest.get('tools', []))} tools")
PY

echo "Byte-compiling the server"
python3 -m compileall -q server >/dev/null

# Remove caches so the bundle stays reproducible and small.
find server -name '__pycache__' -type d -prune -exec rm -rf {} + 2>/dev/null || true

mkdir -p "$ROOT/dist"
rm -f "$OUT"

echo "Packing $OUT"
zip -r -q "$OUT" \
    manifest.json \
    icon.png \
    README.md \
    LICENSE \
    server \
    scripts \
    gnome-extension \
    -x '*/__pycache__/*' '*.pyc' '*/.*'

SIZE="$(du -h "$OUT" | cut -f1)"
echo
echo "Built $OUT ($SIZE)"
echo
echo "Install it by dragging the .mcpb file onto Claude Desktop's"
echo "Settings > Extensions pane, or run:"
echo "    claude mcp add linux-computer-use -- python3 $ROOT/server/main.py"
