# Maintainer guide

公開 PyPI パッケージ `saxo-api-client` のリリース手順。正本 Git: [`nohikomiso/saxo-api-client`](https://github.com/nohikomiso/saxo-api-client)（本ディレクトリを nested clone した作業ツリー）。親 monorepo には `libs/saxo_api_client/` を commit しない。

## Layout

| Path | Role |
|------|------|
| `saxo_api_client/client.py` | 低レベル `API`（HTTP / 429） |
| `saxo_api_client/contrib/client.py` | `SaxoClient` ファサード |
| `saxo_api_client/agent/GUIDE.md` | wheel 同梱のエージェント向けガイド |
| `docs/api/` | 人間向け API 索引（Markdown） |

## Before every release

1. Bump **all** version surfaces together:
   - `pyproject.toml` `[project].version`
   - `saxo_api_client/__init__.py` `__version__`
   - `CHANGELOG.md` latest heading (`## X.Y.Z — YYYY-MM-DD`)
   - `README.md` / `README.ja.md` の **Version** / **版** 行
2. Run metadata gate: `uv run pytest tests/test_release_metadata.py -q`
3. Confirm CLI: `uv run saxo-api-client --version` matches **X.Y.Z**

## Tests & build

```bash
cd libs/saxo_api_client   # または本リポ clone ルート
uv sync
uv run pytest -q
rm -rf dist && uv build
```

Wheel 確認: `saxo_api_client/agent/GUIDE.md` が同梱され、`saxo-api-client --version` が X.Y.Z。

## Publish gate (TestPyPI first)

親 monorepo 利用時は Cursor スキル **`pypi-publish`**（`.cursor/skills/pypi-publish/SKILL.md`）とルール `70-pypi-publish.mdc` を参照。認証は `~/.pypirc` + `uvx twine`。

```bash
uvx twine upload --repository testpypi dist/*
# 検証後（ユーザー依頼時のみ）
uvx twine upload dist/*
```

本番後: `curl -sS https://pypi.org/pypi/saxo-api-client/json` の `info.version` と `uvx --refresh --from saxo-api-client==X.Y.Z saxo-api-client --version`。

## Git tag & GitHub Release（必須）

**タグだけでは不十分。** PyPI と同版の GitHub **Release** を必ず作成する（Releases UI の「Latest」は Release オブジェクトに依存する）。

```bash
# 本リポ（saxo-api-client）ルートで
git add -u && git commit -m "chore(release): vX.Y.Z"
git tag -a vX.Y.Z -m "vX.Y.Z"
git push origin master && git push origin vX.Y.Z
```

Release notes は `CHANGELOG.md` の該当 `## X.Y.Z` 節をそのまま使う:

```bash
python3 -c "
import re
from pathlib import Path
text = Path('CHANGELOG.md').read_text(encoding='utf-8')
ver = 'X.Y.Z'
m = re.search(rf'^## {re.escape(ver)} —.*?(?=^## |\Z)', text, re.M | re.S)
assert m, ver
Path('/tmp/notes-X.Y.Z.md').write_text(m.group(0).strip() + '\n', encoding='utf-8')
"
gh release create vX.Y.Z -R nohikomiso/saxo-api-client \
  --title "vX.Y.Z" --notes-file /tmp/notes-X.Y.Z.md --latest
```

親 monorepo（`saxso_option_trader`）にパッケージ版タグ `vX.Y.Z` を切らない。

## After publish (user)

依存プロジェクトで `uv sync` / `pip install -U saxo-api-client` を実行して版を取り込む。