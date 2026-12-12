# The Forge Macro

This version adds a settings window where you pick the rocks you're mining, a confirmation popup when you start, and timed auto-sell that sells only the ores those rocks drop.

## Install (Windows)
1. Install Python 3.10 or newer, then run `pip install -r requirements.txt`.
2. There's nothing extra to install for OCR. The macro uses Windows' built-in text recognition to read ore pickup popups and the seller's item list. It needs an English language pack, which most Windows installs already have. If the Log tab says OCR is unavailable, add English under Settings > Time & language > Language. Tesseract is still supported as a fallback: `pip install pytesseract` and set "OCR engine" to `tesseract`.
3. Run `python forge_macro.py`. To build an exe instead, run `build_exe.bat` and use `dist\ForgeMacro.exe`.

Run Roblox in windowed mode or fullscreen at a fixed resolution. Don't move or resize the window after you've set things up.

## Hotkeys
| Key | Action |
|-----|--------|
| **F1** | Opens the confirmation popup. Pressing F1 again (or clicking Start) starts the macro. Pressing F1 while it runs pauses it. |
| **F8** | Emergency stop: pauses the macro and releases every key and mouse button |
| F9 | Marks a corner during setup |
| F7 | Stops a walk recording |

## Tabs
- **Rocks & Selling**: tick the rocks you're mining. The right side lists every ore those rocks drop, and each of them gets sold. Untick any ore you want to keep (for example, rare ones you plan to forge with).
- **Settings**: the sell timer, swing timing, pickaxe key, rare-ore alerts and Discord webhook.
- **Setup**: do steps 1–7 once. They cover the pickup popup region, the walks to and from the seller, the seller's item-list region, and images of the Sell, Confirm and Close buttons.
- **Log**: everything the macro does, including each pickup and each sale.

## How auto-sell works
Every N minutes (timer only), the macro does this:
1. Walks to the seller and presses E.
2. Reads the seller's item list and clicks only ores in your sell list, scrolling through the list up to `scroll_pages` times.
3. Clicks Sell (and Confirm, if you captured it), closes the menu and walks back.

Two settings depend on how the sell menu works:
- `select_then_sell` (the default): you select several ores, then press Sell once.
- `per_ore`: the macro presses Sell after each ore.

If the ore names in the sell menu are hard to read, set "Find ores in sell list by" to `template`. Then capture an image of each ore with the Setup tab's "Capture ore image" button.

## Rock data
`rocks.json` maps each rock to the ores it drops, covering 23 rocks across Stonewake's Cross, Forgotten Kingdom, Goblin Cave, Frostspire Expanse and Raven Cave. If the game updates, edit it directly. To show a rock icon next to a rock's name, put `images/rocks/<Rock Name>.png` in the folder.

Note: using macros in Roblox can break the game's or Roblox's rules. Use it at your own risk.

## Updates
The **Updates** tab checks this repo's latest GitHub release. It also checks on startup, and you can turn that off. **Update now** downloads the new version and restarts the macro. Your config, recorded paths, captured images and logs are kept, and any new settings are added with their default values.

**Publishing a new version:** bump `VERSION` in `forge_macro.py`, commit, then push a matching tag (`git tag v2.2.0 && git push origin v2.2.0`). GitHub Actions builds `ForgeMacro.exe` on Windows and publishes the release with `ForgeMacro.exe`, `ForgeMacro-source.zip` and `ForgeMacro-windows.zip`.
