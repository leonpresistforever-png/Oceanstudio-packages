---
name: ocean-flare
description: Procedural 2D VFX texture, flipbook, alpha extractor, and 3D OBJ/GLB mesh generator inside Ocean Terminal. Use for Roblox Flare-style VFX creation, live Viewport preview, and Asset Library storage.
---

# Ocean Flare VFX & 3D Bake Studio

Use `ocean-flare` whenever creating 2D VFX sprites, flipbooks, 3D meshes (`.obj`/`.glb`), or Roblox Luau VFX assemblies. **Zero external dependencies are required** — `flare_engine.py` uses Python stdlib directly (and works even without Pillow/NumPy/ImageMagick/Blender).

## Operating Workflow (Windup → Burst → Lingering)

1. **Check real environment first**: run `ocean-flare capabilities` (or MCP tool `ocean_capabilities`).
2. **Bake 2D transparent PNG decals or 4×4 flipbooks**:
   - `ocean-flare texture --type shockwave|slash|orb|ring|fire|smoke|lightning|flipbook4x4 --size 512 --color "#8B5CF6" --out out.png`
   - Convert any black-background sprite to alpha: `ocean-flare alpha --in raw.png --out sprite.png`
3. **Bake 3D VFX meshes (`.glb` or `.obj`)**:
   - `ocean-flare mesh --shape slash|tornado|dome|lightning|spiral|ring|crystal|beam --twist 45 --segments 48 --format glb --color "#8B5CF6" --out slash.glb`
   - Or compile/run `MeshBaker.java` when Java 21 is available.
4. **Save to Ocean Asset Library & Visually Inspect**:
   - Save via MCP `ocean_library_save` (or CLI `ocean-lib save <file>`).
   - Render live via MCP `ocean_viewport_render` and verify visually via `ocean_viewport_screenshot`!
5. **Generate Roblox Luau assembly**:
   - `ocean-flare luau --name VoidSlash --texture-id rbxassetid://... --mesh-id rbxassetid://... --flipbook --out VoidSlash.luau`
   - Optional upload with real credentials: set `ROBLOX_OPEN_CLOUD_API_KEY` + `ROBLOX_CREATOR_ID`, then run `ocean-flare upload --file sprite.png --type Decal --name VoidSlash`.
