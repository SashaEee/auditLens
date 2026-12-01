#!/usr/bin/env bash
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"
ua=${UA_PLUGIN_ROOT:-$HOME/.understand-anything-plugin}
export UNDERSTAND_NO_WORKTREE_REDIRECT=1
mkdir -p .ua/intermediate
scratch=.ua/intermediate
skill=$ua/skills/understand
command -v graphify >/dev/null
node "$skill/scan-project.mjs" "$PWD" "$scratch/scan.json" --exclude-analysis-data --exclude 'docs/,tests/,assets/,demo/,graphify-out/,**/vendor/,**/*.pem,**/app.js,**/loophole.js,uv.lock,MAPTMP.txt'
python3 - <<'PY'
import json, os
from pathlib import Path
root = Path('.ua/intermediate')
files = json.loads((root / 'scan.json').read_text())['files']
(root / 'imports-in.json').write_text(json.dumps({'projectRoot': os.getcwd(), 'files': files}))
PY
node "$skill/extract-import-map.mjs" "$scratch/imports-in.json" "$scratch/import-map.json"
python3 - <<'PY'
import json
from pathlib import Path
root = Path('.ua/intermediate')
inputs = json.loads((root / 'imports-in.json').read_text())
inputs['batchFiles'] = inputs.pop('files')
inputs['batchImportData'] = json.loads((root / 'import-map.json').read_text())['importMap']
(root / 'structure-in.json').write_text(json.dumps(inputs))
PY
node "$skill/extract-structure.mjs" "$scratch/structure-in.json" "$scratch/structure.json"
python3 scripts/sdd/overlay.py restore-graphify
graphify update . --force
python3 scripts/sdd/build_ua.py
python3 scripts/sdd/build_domains.py "$@"
python3 scripts/sdd/overlay.py apply
node --input-type=module - "$ua" <<'JS'
import fs from 'node:fs';
import {pathToFileURL} from 'node:url';
const {validateGraph} = await import(pathToFileURL(`${process.argv[2]}/packages/core/dist/index.js`).href);
for (const name of ['knowledge', 'domain']) {
  const result = validateGraph(JSON.parse(fs.readFileSync(`.ua/${name}-graph.json`, 'utf8')));
  if (!result.success || result.issues?.length) throw new Error(`Invalid ${name} graph`);
  console.log(`${name}: schema OK`);
}
JS
