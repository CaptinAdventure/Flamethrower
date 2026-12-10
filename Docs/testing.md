# Tests and development

```sh
.venv/bin/python manage.py test
```

## Mermaid rendering

Mermaid code fences in Markdown reports render as diagrams using a bundled
local library. Diagrams are isolated from the application and cannot load
external resources. Their source stays available; invalid diagrams show an
error instead of hiding the report. Literal semicolons in sequence-message
prose are escaped for rendering without changing the recorded source. Diagram
backgrounds and colors follow the surrounding panel and selected theme.

## Rebuilding the renderer

Node.js is only needed to rebuild the bundled renderer:

```sh
npm ci
npm run build
```
