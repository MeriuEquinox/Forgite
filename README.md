# Forgite

<img src="forgite.png" width="72" align="right">


**Forgite** is an auto-mining, auto-selling and ore-detection macro for Roblox **The Forge**. It reads the screen with Windows' built-in OCR and sends ordinary mouse and keyboard input. It doesn't inject anything into the game.

## Install
Download `Forgite-windows.zip` from the [latest release](../../releases/latest), extract it, and run `Forgite.exe`. Windows may warn you about an unsigned app: click **More info**, then **Run anyway**. After that, the app updates itself from the **Updates** tab.

Running from source: `pip install -r requirements.txt`, then `python forge_macro.py`.

OCR needs an English language pack, which most Windows installs already have. If the macro says OCR is unavailable, add English under Settings > Time & language > Language.

## Use
1. On the **Mining** tab, pick your **Biome** from the dropdown, then tick the **Ore Veins** you're mining (you can tick more than one vein in the same biome). The **Auto-sell** list shows every ore those veins drop, and each of them gets sold. Untick any ore you want to keep.
2. Stand at your rocks with the pickaxe slot (hotbar **2** by default) and press **F1**. A confirmation popup shows your rocks, the ores it will sell and your settings. Press **F1** again or click **Start**.
3. **F1** pauses, and **F8** stops immediately and releases every key.

No setup is required. To check things work before a long run, the **Setup** tab has a sell dry run, a rock and pickup detection test, and a screen-text dump.

## What it does
- **Mines** by holding left click in bursts.
- **Stays in place** and keeps swinging at the rocks in front of you, so it mines them again as they respawn (about every 45s). It shows the rock name and HP it reads (for example "Hana Pebble 12,600 HP") in the status bar. Moving to find rocks is off by default (Settings > Mining > Move to find rocks) because the macro can't yet reliably tell when a rock is gone.
- **Hunt mode** (Mining tab > Mode: Hunt) for rocks that spawn in random spots, like the **Corruption Crystals** around the Dragon Head Pickaxe in Corruption's Heart. It finds them by their **health bars**, picks the closest (lowest on screen), calibrates camera turning with small test turns (right-click drag, or arrow keys if that does nothing), and turns until the crystal is centered. It then walks in short steps, stopping after each to swing once: when the crystal's health bar gets shorter (or its HP drops, or an ore pops) it's in range and it mines until the bar is gone. Bars that never move with the camera (HUD) are ignored, and Forgite's own window is never clicked. When nothing is in view it spins to look around, then walks back toward the Dragon Head Pickaxe. Tools > Test hunt detection shows what it can see (logs/debug_hunt.png has the bars boxed).
- **Sells through the inventory.** It presses T, clicks SELL and opens the **Ores** tab. Then it scrolls through the grid from the top, clicks every tile whose name is on your sell list, clicks **Sell**, and confirms with **YES**. Ores you don't have are skipped. Kept ores and anything not on the list are never touched.
- **Sells on a timer** (every 10 minutes by default), and also **right away when the stash is full**. It detects the full stash from the red "You have filled all the available slots" message. If the stash is full and nothing in it can be sold, the macro stops and alerts you.
- **Counts ore pickups** from the bottom-left feed, logs them to `logs/ores.csv`, and beeps on rare ores.
- **Discord webhook** (Settings > Alerts): rare-ore pings (bursts grouped into one message), an hourly summary, and errors with a screenshot of the Roblox window. Tools > Test Discord webhook sends one of each.
- **Equips the pickaxe once** when you first start; it never presses the hotbar key again, since that key toggles the pickaxe off.

## Rock data
`rocks.json` maps each rock to the ores it drops. It covers 29 rocks: Stonewake's Cross, Forgotten Kingdom, Goblin Cave, Frostspire Expanse, Raven Cave, and Crimson Sakura (Bamboo and Holy Tree rocks). If the game adds rocks, edit the file. Updates also refresh it.

## Updates and releases
The **Updates** tab checks this repo's latest release, and also checks on startup. **Update now** downloads the new version and restarts. Your settings are kept, and new settings get their default values.

To publish a new version, bump `VERSION` in `forge_macro.py`, push, and create a release with the tag `vX.Y.Z`. GitHub Actions tests Windows OCR, builds the exe and attaches it to the release.

Note: using macros in Roblox can break the game's or Roblox's rules. Use it at your own risk.

## Alternate 180° mode
Mines in front, turns around fast, mines behind, turns back, over and over.
1. Forgite checks Shift Lock is on before turning (it tries Shift, then Ctrl, or your own key from Settings).
2. Mining tab → Mode: **Alternate 180°**.
3. Press F1. The first time, it measures the 180° turn by itself (keep the mouse still). After that it turns after every swing.
4. Settings → Mining: how often to turn, the turn size, `shiftlock` or `rightdrag`, and optionally your Shift Lock key so it's toggled off while selling.
