# Shared documentation stylesheet

The publisher copies [brand.css](brand.css) into its site during the offline build.
The [composite action](../../action.yml) exposes the same file through its
`brand-css` output. Set its optional `destination` input to stage a copy.
The destination is relative to the workflow working directory unless absolute.

The [example manual](../../templates/manual/) loads the staged CSS through
`extra_css` in its Zensical config. To build it from a publisher checkout with
the development image, run:

```sh
docs_venv=$(mktemp -d)
docker run --rm --user "$(id -u):$(id -g)" \
  -e HOME=/tmp -e UV_CACHE_DIR=/tmp/uv-cache -e UV_LINK_MODE=copy \
  -e UV_PROJECT_ENVIRONMENT=/tmp/docs-venv \
  -v "$PWD:/workspace" -v "$docs_venv:/tmp/docs-venv" -w /workspace \
  ghcr.io/living-proof-labs/browser-development:1.0.3 task setup
example=$(mktemp -d)
cp -R templates/manual/. "$example/"
mkdir -p "$example/docs/assets"
cp brand/docs/brand.css "$example/docs/assets/"
docker run --rm --network none --user "$(id -u):$(id -g)" \
  -e HOME=/tmp -e XDG_CACHE_HOME=/tmp/xdg-cache -e XDG_CONFIG_HOME=/tmp/xdg-config \
  -e PATH=/tmp/docs-venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
  -v "$example:/workspace" -v "$docs_venv:/tmp/docs-venv:ro" -w /workspace \
  ghcr.io/living-proof-labs/browser-development:1.0.3 \
  sh -ec 'zensical build --clean -f mkdocs.yml && python check.py'
```

The pull request [workflow](../../.github/workflows/docs.yml) stages the file
by invoking the checkout action before running this example. An external caller
should pin the action to a reviewed immutable theme revision. Changing the
publisher content lock or publishing a site release does not update a caller's pin.
