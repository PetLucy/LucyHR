<div align="center">
  <h1>LucyHR</h1>
  
  <img src="icons/lucyhr.png" width="200" alt="LucyHR Logo">

  <p>Open-source heart rate streaming for VRChat and Discord. ♡</p>
</div>

LucyHR streams live BPM from most bluetooth heart rate monitors (BLE), Pulsoid, or an OSC-compatible source to VRChat on Linux and Windows with optional Discord Rich Presence.

<img src="example.png">

## Installation

### Arch Based Distros

`yay -S lucyhr`

### Other Linux Distros

1) Download the latest AppImage from the releases section.
2) `chmod +x lucyhr.AppImage`
3) `./lucyhr.AppImage`

### Windows

Download and run the latest exe from the releases section.

### Run from source

Python 3.11+ is recommended. Install the dependencies in a virtual environment:

```sh
python -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python lucyhr.py
```

On Windows, substitute `.venv\Scripts\python.exe` for `.venv/bin/python`. On Arch Linux, a native package can also provide the dependencies. The app must have access to Bluetooth for the direct bluetooth connection mode. For Pulsoid, provide an access token with `data:heart_rate:read`. 

## VRChat Avatar Asset

LucyHR includes a customizable heart rate display for VRChat avatars, compatible with both PC and Quest. The asset uses a single integer parameter (`hr/heart_rate`) and is compatible with any OSC application that provides BPM through that parameter.

<p align="center">
  <img src="https://raw.githubusercontent.com/PetLucy/LucyHR/refs/heads/main/lucyhr-avatar.gif" width="318" alt="LucyHR Avatar Demonstration">
</p>

### Features

- Live heart rate display supporting 0–255 BPM.
- Automatically centered digits without leading zeros.
- Animated heart that pulses at your current heart rate.
- Spatial heartbeat audio with an independent toggle (PC only).
- Customizable placement, scale, colors, and materials.
- Modular Avatar integration with no manual animator setup required.
- 3,364 triangles.

### Requirements

| Dependency | PC | Quest |
|---|---|---|
| VRChat Avatars SDK | Required | Required |
| Modular Avatar | Required | Required |
| Poiyomi Toon | Required | Not required |

### Installation

1) Download `LucyHR-v1.0.unitypackage` from the releases section.
2) Import the package into your Unity avatar project.
3) Drag `LucyHR_PC` or `LucyHR_Quest` onto your avatar in the hierarchy.
4) Position, rotate, and scale the prefab to your liking.
5) Set the MA Bone Proxy on `Attachment` to the bone you want the display to follow. This defaults to the Head bone.
6) Upload your avatar and enable OSC in VRChat.

The expression menu and animator parameters are installed automatically by Modular Avatar.

### Customization

Move, rotate, and scale the parent LucyHR object rather than the display mesh itself to preserve automatic digit centering.

The included heart can be disabled if you prefer to use your own geometry. The display can be attached to accessories and PhysBone-controlled bones without interfering with their movement.

PC users can adjust the heartbeat volume and audible range through the audio source components. To position the heartbeat independently of the display, add an MA Bone Proxy to `Heartbeat_Audio` and assign it to the desired bone.

Heartbeat audio is disabled by default and can be enabled through the LucyHR expression menu. Its rhythm follows your live BPM.

### Parameter Usage

| Parameter | Type | Synced bits |
|---|---|---|
| `hr/heart_rate` | Int | 8 |
| `hr/enable` (display toggle) | Bool | 1 |
| `hr/audio_enable` (PC only) | Bool | 1 |

Total expression parameter cost: **9 bits on Quest, 10 bits on PC.**

## Settings

### Generated VRChat output

Each source (Bluetooth heart rate monitor, Pulsoid, OSC Input / Relay) saves its own output profile. Select a source to edit its settings; changes remain in the dialog when switching sources. Select the intended active source before saving. Parameter names are relative to `/avatar/parameters/`, or can be entered as full avatar OSC addresses.

| Parameter | Default name | Default enabled |
|---|---|---|
| Heart rate | `hr/heart_rate` | Yes |
| Hundreds | `hr/hundreds_hr` | No |
| Tens | `hr/tens_hr` | No |
| Ones | `hr/ones_hr` | No |

All generated values are OSC integers. Optional digit parameters remain available for older avatar assets. The LucyHR Unity display only needs the BPM parameter.

### OSC input and forwarding

For OSC Input / Relay, point the sending device at the computer's LAN IPv4 address and the configured listener port (default 9011). Only allow inbound UDP on trusted networks; optionally restrict the sender IP. Do not use the same listen and output port.

The listener accepts configured exact addresses rather than indiscriminately forwarding all network traffic. Defaults are `/avatar/parameters/HR`, `/avatar/parameters/isHRConnected`, `/avatar/parameters/HeartBeatToggle`, and `/avatar/parameters/isHRBeat`. Change the HR input, optional connection input, or comma-separated extra addresses to match your sender.

The **Forwarded OSC parameters** table displays each configured incoming address and its outgoing address. By default each is forwarded to its original address. Double-click the outgoing address to rename it; uncheck a row to suppress forwarding that address. Bare outgoing names expand to `/avatar/parameters/<name>`. Disabling forwarding entirely still allows the receiver to generate BPM output. Reset relay mappings restores identity forwarding.

An input HR mapped to the same address as the generated BPM is sent once, with the generated integer BPM taking precedence. Other address collisions are rejected. Renamed messages retain their original OSC argument bytes; unchanged allowed bundles are retained, while filtered/renamed bundles are emitted as individual messages (as with the original mixed-bundle filtering behavior). Connection status is synthesized on stream start/loss if needed, using the mapped connection address. Only configured addresses may be relayed.

### Tray

Closing or minimizing the window hides LucyHR to the system tray by default; use **Quit** in the tray menu to exit. Both can be turned off in Settings. Without a system tray, the window closes and minimizes normally. Wayland does not tell apps when the desktop minimizes them, so minimize to tray may have no effect there.

## Automation

```sh
lucyhr --connect --minimized
lucyhr --show
lucyhr --quit
lucyhr --version
```

`--tray` is an alias for `--minimized`. Secondary invocations forward commands to the running instance rather than opening a duplicate. With a native install, `lucyhr.desktop` uses `Icon=lucyhr`; install the icon under the matching hicolor directory and ensure `lucyhr` is on PATH. Source runs use the adjacent PNG assets. On Linux the configuration and log locations are `~/.config/lucyhr/config.json` and `~/.local/share/LucyHR/logs/lucyhr.log`. New configuration and IPC names intentionally keep the old app separate; settings are not automatically copied.

## Credits
LucyHR was inspired by ImLunaUwU's [LunaHR](https://github.com/ImLunaUwU/LunaHR).

## License

LucyHR is licensed under the GNU General Public License
v3.0 or later (GPL-3.0-or-later).
