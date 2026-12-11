# Optional local Project branding

Project Forge supplies only this optional tool and instructions. Neutral scaffold defaults are unchanged. No artwork, profile, credentials, private storage link, or generated icon is a reusable package input. New and existing Projects can use the same helper after the actual application scaffold is available. Never run it automatically during generation, setup, adoption or package updates.

## Choose your artwork

Keep your private branding library in your own storage. Reuse the approved crest and palette with a replaceable app-specific central motif in a square master PNG (512–4096 pixels, one frame, maximum 32 MiB). The helper does not design or extract a crest, generate AI artwork, rasterize SVG, or infer colors from artwork. Keep the editable/original master under Project or private owner custody, not in a package-managed path. If the Project or its published app is public, its served icons are public too; explicitly choose artwork suitable for that visibility.

## Generate locally (only when selected)

Use a private local Python virtual environment if Pillow is not already available. Install it explicitly with your existing environment's Python package workflow (for example `python -m pip install "Pillow>=12,<13"`); Forge setup never installs it. No network or runtime dependencies are used by the helper itself. From your Project root, after identifying the actual public asset directory and application's URL base:

```sh
python tools/project-forge-branding/branding.py generate --root . --master /path/to/master.png --output web/app/public/branding --background '#264b38' --url-prefix /app/branding/
```

This example requires the parent directory to exist. Use your real Project's paths and base, not this example blindly. Output must be a new Project-owned directory; existing directories, links, managed-path overlap and unsafe paths are refused. Do not run concurrently with other writers. Generation never edits the application or copies the private master, metadata or source path into output. In case of an I/O failure, inspect any partial output and choose a new directory; no automatic deletion.

Outputs: standard icon-192.png and icon-512.png, opaque maskable-192.png and maskable-512.png, opaque apple-touch-icon.png (180 square), favicon.ico (16/32/48), and manifest-icons.json. The maskable variants fit the entire master in a centered 55% square inside the 40%-radius safe circle, on the selected opaque background. Standard variants retain the master's alpha; visual quality and contrast still need owner review.

## Integrate and verify

Review the output visually. Within normal Project-owned work, merge the four generated icon entries from manifest-icons.json into the existing manifest; preserve name, start_url, scope, display, and all unrelated fields. Do not create a competing manifest. Reference apple-touch-icon.png and favicon.ico using the actual existing HTML/head conventions and URL prefix. Review current build paths and offline/cache behavior; don't change service-worker behavior just to regenerate artwork. Move or replace old assets only with explicit Project authorization.

```sh
python tools/project-forge-branding/branding.py validate --root . --output web/app/public/branding --background '#264b38' --url-prefix /app/branding/ --manifest web/app/public/manifest.webmanifest
```

Validation reads the generated formats, dimensions, opacity, conservative maskable bounds, and expected fragment/manifest references. It checks the selected local asset directory and those exact generated entries, not unrelated icon URLs, deployed URL routing, browser caches, installability or visual/device acceptance. Build/test using the Project's existing commands. Real iPhone/iPad and Production acceptance remain separate. The helper's own files are package-managed; the master, generated icons and application integration are Project-owned and are not registered as managed distribution destinations. Normal package-update collision/drift handling still applies; never repoint a baseline to move ownership.
