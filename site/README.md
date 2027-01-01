# Rift website and documentation

Edit [home.mjs](home.mjs) for the Starwell homepage, [home.css](assets/home.css)
for layout and [home.js](assets/home.js) for interactions, motion and optional
sound. The build copies the [Rift icon](../src/web/rift.svg) shared with the
dashboard and status page.

The documentation builds from the root [README](../README.md), the Markdown files in
`docs/` and [VERSION](../VERSION). Edit those files to change the published
guides. Each guide has its own static HTML page. Search downloads the section
index when first opened. All styles, scripts, fonts and illustrations ship
with the generated site.

## Local build

Use Node.js 24, npm and Python 3.11 or later. From the repository root, run

```sh
npm ci --ignore-scripts --prefix site
npm --prefix site test
npm --prefix site run build
python3 -m http.server 4321 --bind 127.0.0.1 --directory site/dist
```

Open [the local site](http://127.0.0.1:4321/). Press `/` or `Ctrl+K`
(`⌘K` on macOS) to search. Use the arrow keys to select a result, Enter to
visit its section and Escape to close the dialog.

The build replaces `site/dist/`. To host under a URL prefix, run
`SITE_BASE=/rift/ npm --prefix site run build` and serve the output at
`/rift/`. Set `SITE_REPO` to the GitHub owner and repository, and `SITE_REF`
to a commit SHA to pin source links. Their defaults are `Jotrorox/rift` and
`master`.

## Add a guide

1. Write a file under `docs/` with one top-level heading. Use relative
   Markdown links, just as in the other guides.
2. Add its filename without the extension and a short sidebar label to the
   appropriate chapter in [guides.mjs](guides.mjs). The order also sets the
   previous and next links.
3. Run `npm --prefix site test`. It checks the guide inventory, crawls internal
   links and fragments, exercises search, and compares two builds byte for
   byte. It tests both a domain root and a nested site prefix. Run
   `python3 scripts/check-docs.py` to check the packaged Markdown as well.

## Publication

Select GitHub Actions as the repository's Pages source. The Documentation
workflow tests pull requests that change the site or its inputs. It deploys
updates from `master`, after the Release workflow publishes a tag, and on
manual dispatch. The Pages configuration supplies the URL prefix. During
deployment the build also assembles the Maven repository under `maven/` from
published Rift release archives.

To include Maven locally, build the site first, then point the
[Maven helper](../scripts/java-maven.py) at a directory of
`rift-maven-<version>.zip` archives.

```sh
python3 scripts/java-maven.py pages site/dist/maven --archives path/to/archives
```
