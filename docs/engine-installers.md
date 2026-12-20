# Denon DJ Engine 1.5.2 (Build 0009), original installers

The reverse engineering in this project was done on these installers. They are © inMusic Brands / D&M Holdings and are **not** redistributed here; the checksums let you verify a copy you obtained yourself.

| File | Contents |
|---|---|
| `engine-1-5-2-setup-mac.zip` | `Engine_1.5.2_Build0009_Setup.dmg` → `.pkg` → `Engine.app` (Mach-O i386, symbols not stripped) |
| `engine-1-5-2-setup-win.zip` | `Engine_1.5.2_Build0009_.exe` (WiX Burn) → `App.msi` → `Engine.exe`, `egi.dll`, `iodrv.dll` |

For how to extract them, see `docs/findings.md`, plus `tools/dmg.py` and `tools/xar.py`.

SHA-256:
```
b0786dc910ef27e3f8948440dd4aa2feacbab0709abcc6971bf3fb84a8aa01cd  engine-1-5-2-setup-mac.zip
e44e41c3d0c569d9b4a2e81a10d46fcea76bf73990131e8fcd9e69afbf65b449  engine-1-5-2-setup-win.zip
```
