# Decision Brand Logo Provenance

## Generation Summary

The **Decision** brand logo mark was generated using **nano banana3** via the live `meshy` MCP server (`meshy:meshy_text_to_image`, `ai_model="nano-banana-pro"`), visually inspected, and packaged into web and favicon derivatives using `scripts/build_logo_assets.py` (`.venv` Pillow 13.0.0).

## Generation Record

- **Brand**: `Decision`
- **MCP Server / Tool**: `meshy` / `meshy_text_to_image`
- **Model**: `nano-banana-pro` (`nano banana3`)
- **Accepted Task ID**: `01a27984-e5b6-7362-927e-8cac7076b170`
- **Status**: `SUCCEEDED` (`9` credits consumed)
- **Initial Draft Task ID (Replaced)**: `01a27984-3553-75ac-a1ad-c836156d914f` — replaced after visual inspection revealed asymmetric arrow/bevel artifacts; prompt was refined once for clean 2D symmetry and contrast.
- **Parameters**:
  - `ai_model`: `"nano-banana-pro"`
  - `aspect_ratio`: `"1:1"`
  - `remove_background`: `true`
  - `response_format`: `"json"`
- **Prompt**:
  > Ultra-clean flat 2D vector app icon logo mark for Decision, inspired by minimalist Swiss and Tesla geometric precision. Centered bold monogram symbol: a crisp solid obsidian black (#171A20) geometric prism diamond frame open on one side, enclosing a clean electric blue (#3E6AE1) upward branching node and dot. Strictly 2D flat solid colors (#171A20 and #3E6AE1 only), thick uniform geometric strokes, zero 3D bevels, zero shadows, zero gradients, zero textures, zero text, centered with generous margin, crystal clear silhouette at 28px and 32px icon sizes, isolated on pure solid white background.

## Packaged Assets

| Role | Path | Format | Dimensions | Mode | Size (bytes) | SHA-256 |
|---|---|---|---|---|---:|---|
| Raw generated PNG | `static/assets/decision-logo-raw.png` | PNG | `1024×1024` | `RGBA` | `502172` | `951c642fc49a72ec3fbcc561ba903fac157c0ec3be267b1e48743a2f10637a74` |
| Primary web logo | `static/assets/decision-logo.png` | PNG | `256×256` | `RGBA` | `34015` | `5790ff9c962c0853fc25186148e57ab1d1139148257246e4129568fe75bbde5a` |
| Compact mark | `static/assets/decision-logo-64.png` | PNG | `64×64` | `RGBA` | `4358` | `9b47023f8f006345b236d4d3d09e1221dcb10533bb512a65c02106eef8c4221a` |
| Browser favicon PNG | `static/favicon-32x32.png` | PNG | `32×32` | `RGBA` | `1514` | `df4798528e28efaa3a1696695d785288b51dc635caa39d520f085165e8946862` |
| Apple touch icon | `static/apple-touch-icon.png` | PNG | `180×180` | `RGB` | `16268` | `912289322b779aa3fa164c87e975a9932d8de59f3a148c7fee45c46921229f4d` |
| Multi-size ICO | `static/favicon.ico` | ICO | `16×16`, `32×32`, `48×48` | `RGBA` | `5526` | `3fe011f598476068e9cc5bfb4e1279b7fba7326d9fc6365f6ba96c79cb61df97` |

## Rebuilding / Optional Future Regeneration

- Rebuild web/favicon derivatives from `static/assets/decision-logo-raw.png`:
  ```powershell
  .venv\Scripts\python.exe scripts\build_logo_assets.py --update-provenance
  ```
- Optional CLI regeneration via Gemini Image API (requires `GEMINI_API_KEY`):
  ```powershell
  .venv\Scripts\python.exe scripts\build_logo_assets.py --regenerate-gemini --update-provenance
  ```
