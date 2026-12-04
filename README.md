# MyOwnA320

Independent Microsoft Flight Simulator 2024 aircraft package.

## 3D credits

**3D Cockpit: A320 Cockpit 2 by davidmarton1987, CC Attribution 4.0**

- Source: https://sketchfab.com/3d-models/a320-cockpit-2-5fb0c671a91042c1a9d8f2cf3e2df021
- Author: https://sketchfab.com/davidmarton1987
- License: https://creativecommons.org/licenses/by/4.0/

Exterior mesh is a temporary original placeholder generated for this project (no Asobo / FBW / Fenix 3D assets).

## Systems

- Study-Level EIS2 **ND** under `html_ui/.../MyOwnA320/ND/` bound to `$ND_CPT`
- Camera eye points / bulkhead via Blender Python tools (`tools/*.py`)
- Agent workflow: see `.cursorrules` (no manual Blender; Community2024 deploy; no FBW mix)

## Rebuild cockpit

```powershell
& "C:\Program Files\Blender Foundation\Blender 5.3\blender.exe" --background --python tools\prepare_cockpit.py
```
