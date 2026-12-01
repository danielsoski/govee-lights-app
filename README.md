# Govee Lights

Moving, bulb-by-bulb effects and smarter timers for Govee light strips, from your computer or any phone on your Wi-Fi. No cloud, no account.

<img src="docs/desktop.png" width="800" alt="Govee Lights on a computer: Control, Themes, Scenes, Schedule and Settings tabs over the live bulbs, Ask Claude, colors and effects">

Wave, shimmer, twinkle, fire, aurora and more in your colors; tap bulbs to paint them; save themes; timers at a time or at sunset; an optional Ask Claude chat ("make it a slow police light"). It also works on a phone ([screenshot](docs/phone.png)): click **Open on phone** and scan the code.

## Install

You need Python 3.10 or newer, and a computer that stays on while your timers should run.

Mac or Linux, in Terminal:

```sh
curl -fsSL https://raw.githubusercontent.com/SaarthurR/govee-lights-app/main/install.sh | sh
```

Windows, in PowerShell:

```powershell
irm https://raw.githubusercontent.com/SaarthurR/govee-lights-app/main/install.ps1 | iex
```

Then **open Govee Lights from Launchpad** (Mac), **the Start Menu** (Windows) or **your app menu** (Linux). No Terminal needed after this.

**On a Mac, click Allow** when macOS asks to let Govee Lights find devices on your local network. Without it the app cannot reach your lights. If the installer says the native app could not be built, run `xcode-select --install` and install again. **On Windows, click Allow** when the firewall asks about Python, for the same reason.

The installer downloads this repo into `govee-lights` in your home folder, adds the app, and starts Lights at login (no admin needed). Run it again to update; your lights, themes and timers are kept. When a new [release](https://github.com/SaarthurR/govee-lights-app/releases) is out, Lights shows what's new and updates when you press **Update**; **Settings** has **Check for updates**. Read the scripts first if you like: [install.sh](install.sh), [install.ps1](install.ps1).

## Set up

1. In the Govee Home app, open each light, tap the gear and turn on **LAN Control**.
2. Open Govee Lights. It scans your Wi-Fi; click **Flash** to see which light is which, then name them.
3. For your phone, click **Open on phone**, scan the code, then **Share → Add to Home Screen**. The phone must be on the same Wi-Fi.

Add, rename or remove lights later with **Manage lights** at the top of the page.

## Keep it running (Raspberry Pi)

App timers and streamed effects stop when your computer sleeps. A Raspberry Pi (3, 4, 5 or Zero 2 W) on your Wi-Fi can run Lights all the time.

1. Set up the Pi with Raspberry Pi OS and connect it to the same Wi-Fi as your lights.
2. On the Pi, run the Mac/Linux install command above.
3. Run `sudo loginctl enable-linger $USER` so Lights starts when the Pi turns on, with nobody logged in.
4. On your phone or computer, open `http://raspberrypi.local:8765`. If your Pi has another name, use it in place of `raspberrypi`. Then do the Set up steps.

## Docker

```sh
docker run -d --name govee-lights --restart unless-stopped --network host \
  -e TZ=America/New_York -v govee-lights:/data ghcr.io/saarthurr/govee-lights-app:latest
```

Then open `http://<this computer's IP>:8765`. `--network host` is needed so the app can find lights on your Wi-Fi, and only works on Linux. Set `TZ` to your time zone so timers run at the right time. Your lights, themes and timers are kept in the `govee-lights` volume. Update by pulling the image again; in Docker the app shows a new release but can't install it.

## Supported lights

This table covers the default Razer and basic LAN controls.

| Level | Model | What works |
| --- | --- | --- |
| Tested | H805D | Per-bulb effects (132 bulbs, each its own color), paint, power, brightness, timers. |
| Tested | H608B, H612B, H16C0, H61D3, H610A, H6056 | Per-bulb paint, power, brightness. Bulb counts and what was seen are in [models.json](models.json) and [docs/protocol.md](docs/protocol.md). |
| Should work | H619A | Per-bulb effects (20 color slots) from [OpenRGB's model table](https://github.com/CalcProgrammer1/OpenRGB/blob/master/Controllers/GoveeController/RGBController_Govee.cpp#L38-L58); not tested on real hardware. |
| Tested | H7038 (Outdoor String Lights 2, 96 ft) | Per-bulb Paint and moving effects across all 30 bulbs. |
| Tested | H805A | Per-bulb effects (72 bulbs, 6 strands of 12). Seen working with 4 strands connected. |
| Tested | H616D | Per-bulb effects (15 segments). |
| Untested | 93 more models in [models.json](models.json) | Basic, until you turn on **Try untested models** in **Settings**. Then per-bulb effects with a bulb count taken from another project, which may be wrong. |
| Basic | Other models with LAN Control | On/off, brightness, one solid color and timers. |

Govee's [LAN guide](https://app-h5.govee.com/user-manual/wlan-guide) lists most models with LAN Control. Please [open an issue](https://github.com/SaarthurR/govee-lights-app/issues) with your model and whether it worked, or tap **Report a problem** at the bottom of any page.

### Help test a model

[models.json](models.json) has a bulb count for 103 models, one per line. Ten were watched working on real lights. The rest come from other open-source projects and nobody has confirmed them here; two that were checked turned out wrong (the H61D3 was listed as 15 and is 7, the H6056 as 6 and is 12).

If your model is listed as `untested`:

1. Turn on **Try untested models** in **Settings**.
2. Select a few bulbs at one end and paint them one color, then the rest another.
3. Two clean colors means the count is right. One flat color, a stretched pattern or a dark light means it is wrong: change the bulbs number in **Manage lights** and try again. Counts that have turned up so far are the listed number, half of it and double it.
4. [Report what you saw](https://github.com/SaarthurR/govee-lights-app/issues/new?template=model-report.yml), or send a pull request that changes your model's line to `"status": "tested"` with the count, the date and what you saw.

If your model is not listed at all, a report with the count that worked adds it.

Most untested counts are taken from the mined device portfolio in [Suffuse](https://github.com/andyed/suffuse), which records where each one came from. A count you confirm or correct here is worth reporting there too.

## Native Static LAN Control (Experimental)

1. Enable **LAN Control** on the controller in Govee Home, then add the light with **Settings → Manage lights**.
2. Turn on **Native Static LAN Control (Experimental)** in **Settings → App**, below **Extra dim**. The switch is off by default and the app remembers your choice. The H7038 Outdoor String Lights 2 has a verified native profile for all 30 bulbs. To try the 73 untested native profiles, including the 15-segment H616D, enable **Try untested models**. This preference applies to the selected backend and carries over when you switch. The app identifies other models with no native profile in the light picker’s Live panel.
3. In **Control**, choose **Solid** for one RGB color on every bulb, **Pattern** to repeat your palette, or select bulbs and use **Paint**. Shift-click selects a range, and **Every 2nd** selects alternating bulbs. Use the hex color field for exact RGB values. Existing static themes work in both modes, and **Save as theme** saves the current look.
4. Live edits are debounced. Click **Apply** to turn the selected lights on and resend their complete editor pattern, for example after an edit from another app or after reconnecting. Wait for **Command Sent.** before closing the app. That status means UDP packets were sent. Check the physical lights to confirm the result.

Switching either way stops pending lighting commands from the old backend, resets the editor to warm gold (RGB 255, 200, 80), and turns on supported lights with that solid color at their current brightness. Switching keeps saved themes, timers, and backend preferences. Starting or quitting the app in native mode leaves the physical lights alone. Native control sends no keepalives or lighting stream. Discovery still runs on startup and when you explicitly scan or reconnect.

Animated effects and themes, speed and amount, Govee scene playback, Flash, and Ask Claude stay visible with disabled controls where available. The native version of True white mixes white from RGB. Static schedules still need the computer running at their scheduled times. Timers with animated themes are kept and their lighting actions are skipped in native mode. For a mixed group, select a supported light if **All** includes a light with no enabled native profile.

The `native_models` section of [models.json](models.json) records the hardware test status and packet settings for each native profile. Native control uses model-specific LAN `ptReal` packets. The H7038 groups bulbs by RGB color with 300 ms between datagrams, so a full 30-color pattern takes around nine seconds. The untested profiles use individual segment selectors from [govee-local-api’s model table](https://github.com/Galorhallen/govee-local-api/blob/develop/src/govee_local_api/light_capabilities.py) and [segment encoder](https://github.com/Galorhallen/govee-local-api/blob/develop/src/govee_local_api/message.py). H6609, H612D, and H70A2 are limited to the first 15 segments because upstream only supplies those selectors. Native segment counts are independent of Razer streaming slot counts. Test black on individual bulbs and the controller’s power and brightness behavior on your firmware. The app sends the usual LAN power and brightness commands and resends the pattern after power-on or a brightness change.

### Hardware acceptance checklist

- [ ] Apply an alternating pattern to the H7038 and check all 30 bulbs. After **Command Sent.** appears, close the app or disconnect the computer and verify the pattern holds.
- [ ] Paint one bulb black and check that it goes dark while adjacent bulbs keep their colors.
- [ ] Change global brightness, then turn the lights off and on. Verify that the requested brightness takes effect and the pattern returns on power-on.

## Uninstall

Mac or Linux (keeps `~/govee-lights/state.json`; use `--purge` to delete it too):

```sh
curl -fsSL https://raw.githubusercontent.com/SaarthurR/govee-lights-app/main/install.sh | sh -s -- --uninstall
```

Windows (keeps state; use `-Purge` to delete it too):

```powershell
& ([scriptblock]::Create((irm https://raw.githubusercontent.com/SaarthurR/govee-lights-app/main/install.ps1))) -Uninstall
```

## Troubleshooting

**No lights found.** Check LAN Control is on, and that the light and computer share a Wi-Fi network (not a guest network). Some routers block devices from seeing each other; turn off "client isolation" or "AP isolation". Allow Python through your firewall. On a Mac, turn on Govee Lights in System Settings → Privacy & Security → Local Network. Then click **Scan again**.

**Lights stuck or not changing.** Click **Reconnect** in **Settings**, for example after a power cut. Run only one copy of the app.

**Lights turn on or off by themselves.** Timers made in Govee Home keep running, and other apps cannot read them. Check Timer and Automation in Govee Home, or turn off **Use this app's schedule** for that light.

**The phone can't open the page.** Use the same Wi-Fi as the computer and allow incoming connections on port 8765.

## How it works

`server.py` (Python standard library only) talks to the lights over the Govee LAN API and serves `index.html`, the whole page. It only answers devices on your home network. Everything is saved in `state.json` next to it. Protocol notes are in [docs/protocol.md](docs/protocol.md). The optional Govee account only reads light and scene names. Ask Claude uses the [Claude Code](https://docs.anthropic.com/en/docs/claude-code) `claude` command if you have it, and Claude can only return a checked list of app actions, never code.

Try it without lights: `GOVEE_DRY=1 GOVEE_FAKE_LIGHTS=2 PORT=8768 python3 server.py`. Tests: `python3 -m unittest discover -s tests`, `node tests/test_ask.js`, `node tests/test_feedback.js`, `node tests/test_colors.js`, `node tests/test_themes.js`, and `node tests/test_native_static.js`. CI also runs the real installers on macOS, Windows and Linux in dry mode (`tests/install_check.py`).

After playing a saved theme, brightness, speed and amount auto-save when you release the slider; the popup names the theme that was saved. Other edits have a **Save changes** button. The next playback restores the saved settings. Presets stay unchanged; use **Save as theme** to keep a customized preset.

Color controls use locally bundled dnd kit and vanilla-colorful; no CDN or Node.js is needed to run the app. To rebuild `vendor/color-controls.js`, run `npm ci --prefix ui && npm run --prefix ui build`. Sources and pinned versions are in `ui/`; third-party licenses are in `vendor/LICENSES.txt`.

## License

MIT, see [LICENSE](LICENSE). Not affiliated with Govee. Govee is a trademark of its owner.
