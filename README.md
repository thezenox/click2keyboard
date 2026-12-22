# Zwift Click → keyboard shifter (Windows)

Connects to a **Zwift Click** over Bluetooth LE and turns its two buttons into
key presses, so you can shift gears in anything that listens to the keyboard
(TrainingPeaks Virtual, the local web bike trainer, …).

A shift can go out two ways:

* **Keyboard** — a key press (by default `+` → **numpad +**, `-` → **numpad −**).
  Works with anything that reads a keyboard, but only reaches the window that
  currently has focus.
* **Network** — we announce ourselves on the LAN as a shifter and push
  [OpenBikeControl](https://openbikecontrol.org) button messages. TrainingPeaks
  Virtual supports this natively, it does not care about window focus at all,
  and the training app may even run on a different machine.

![the GUI](docs/screenshot.png)

## Use the ready-made program

Run `dist/zwift_click_gui.exe` (no Python needed). Put the Click in pairing mode
(pulsing blue light) and it connects automatically. The window tells you what it
is doing, which window your keystrokes are going to, and keeps a log.

There is also `dist/zwift_click_keys.exe` for a terminal, with the same engine
behind it — see [Command line](#command-line).

## What the window shows you

| Row | Why it is there |
|---|---|
| **Status** | Searching / Connecting / **Shifting works** / Connected, but quiet |
| **Last reply** | How long ago the Click last answered us. This is the heartbeat: it ticks every few seconds whether or not anyone is shifting, so you can see at a glance that the link is alive |
| **Keys go to** | The window that will actually receive the keystrokes. If this is not your training app, that is why nothing is happening — click the training app to focus it. Irrelevant in network mode |
| **Send shifts via** | Keyboard, network, or both |
| **Network** | The address and name we are advertising under |
| **App** | Which app connected, what it told us about itself, and how many messages we have pushed to it |
| **Shifts** | Counters, plus how often we connected and how often the link dropped |
| **Log** | Everything, also written to `zwift_click_keys.log` next to the program |

**Test keys** sends both mapped keys once, so you can check the training app
reacts without touching the Click. **Reconnect now** throws the link away and
builds a fresh one.

## Settings

Changes in the window take effect immediately and are saved to
`zwift_click_keys.json` next to the program. The timing knobs are only in that
file:

| Setting | Default | Meaning |
|---|---|---|
| `output_mode` | `keyboard` | `keyboard`, `network` or `both` |
| `network_port` | `36866` | TCP port we listen on |
| `network_device_name` | `Zwift Click Bridge` | the name the training app shows in its device list |
| `network_service_uuids` | the OpenBikeControl UUID | what we advertise in the mDNS TXT record — see the caveat below |
| `up_key` / `down_key` | `num plus` / `num minus` | key for the + / − button (`--list-keys` prints every name) |
| `hold_ms` | `50` | how long the key is held down. Below one frame (~16 ms) a game can miss the keystroke entirely |
| `fire_on` | `press` | fire on button press or on release |
| `keepalive_interval` | `3.0` | how often `RideOn` is written to stop the Click deep-sleeping |
| `reply_timeout` | `15.0` | silence from the device before we force a reconnect |
| `settle_delay` | `0.5` | pause between subscribing and the handshake |
| `scan_timeout` | `30.0` | how long one scan runs |
| `address` | `""` | pin one specific Click by BLE address |
| `name_filter` | `Zwift Click` | substring matched against the advertised name |

If the program directory is not writable, config and log go to
`%APPDATA%\ZwiftClickKeys` instead.

## The network output

Switch **Send shifts via** to *Network* (or *Both*), then look for
`Zwift Click Bridge` in TrainingPeaks Virtual's device list and pair it.

Under the hood we advertise over mDNS as a Wahoo Direct Connect device
(`_wahoo-fitness-tnp._tcp`, port 36866), the app connects over TCP, and from
there it is GATT carried over that stream: the app discovers our OpenBikeControl
service, subscribes to the Button State characteristic, and we push three bytes
per shift — `01 01 01` is "shift up pressed".

### A caveat worth knowing

**Wahoo has never published the Direct Connect specification.** The framing here
follows the reverse-engineered description at
[elfrances/wahoo-fitness-tnp](https://github.com/elfrances/wahoo-fitness-tnp),
and the header layout in particular is not certain. Everything received is
logged as hex at debug level (`log_level` → `DEBUG`), so an app that disagrees
with our reading shows up in the log rather than as a silent failure.

The other open question is the `ble-service-uuids` field in the mDNS record: the
reverse-engineered spec describes it as a list of *16-bit* UUIDs, while
OpenBikeControl's service is a 128-bit one. We advertise the full 128-bit UUID.
If the app never finds us, `network_service_uuids` is the setting to experiment
with — it is a plain string, so no rebuild is needed.

### Checking our side independently

`tools/wftnp_probe.py` pretends to be a training app: it browses for the
service, connects, discovers everything, subscribes and prints each shift.

```
python tools/wftnp_probe.py --discover-only   # just show what we advertise
python tools/wftnp_probe.py                   # connect and watch for shifts
python tools/wftnp_probe.py --host 192.168.1.5
```

If the probe sees your shifts but the training app does not, the problem is on
the app's side of the wire rather than ours — which is the thing worth being
able to establish separately.

## If it stops working mid-ride

1. Look at **Last reply**. If it keeps counting up past 15 s, the link is gone
   and the program will reconnect by itself — press a button on the Click to
   wake it.
2. Look at **Keys go to**. If that is not your training app, nothing is wrong
   with the Click; the app just does not have focus. Switching **Send shifts
   via** to *Network* removes this failure mode entirely.
3. Check the log. Every connect, drop and reconnect is timestamped in
   `zwift_click_keys.log`.
4. **Turn off Bluetooth power saving.** Device Manager → your Bluetooth adapter
   → Power Management → uncheck *Allow the computer to turn off this device to
   save power*. Intel combo radios with USB selective suspend are a well-known
   cause of BLE drops several minutes into a session.
5. **Do not run the official Zwift app at the same time.** It grabs the Click
   and leaves it unresponsive.
6. If the log says the Click answered with an *encryption challenge*, pair it
   once with the official Zwift app, then come back.

## Command line

```
dist\zwift_click_keys.exe                        # defaults: numpad + / -
dist\zwift_click_keys.exe --up up --down down    # arrow keys instead
dist\zwift_click_keys.exe --mac DE:53:77:EB:6B:A1 --on release -v
dist\zwift_click_keys.exe --list-keys            # every known key name
```

| Option | Meaning |
|---|---|
| `--output keyboard\|network\|both` | where shifts go (default: keyboard) |
| `--port` | TCP port for the network output (default 36866) |
| `--up` / `--down` | key name for the + / − button |
| `--mac` | connect to a specific Click address |
| `--on press\|release` | fire on button press (default) or release |
| `--hold MS` | key hold time in ms (default 50) |
| `--list-keys` | print the known key names and exit |
| `-v` | verbose logging |

Flags override the shared config file for that run only.

## Run from source

```
pip install -r requirements.txt
python zwift_click_gui.py      # GUI
python zwift_click_keys.py     # command line
python -m unittest discover -s tests
```

Two dependencies: `bleak` for BLE and `zeroconf` for the mDNS announcement. The
GUI is tkinter, which ships with Python, and the keyboard injection is plain
`ctypes` against `SendInput`.

## Rebuild the .exe files

```
pip install pyinstaller
pyinstaller --onefile --windowed --name zwift_click_gui --collect-submodules bleak zwift_click_gui.py
pyinstaller --onefile --console  --name zwift_click_keys --collect-submodules bleak zwift_click_keys.py
```

## How it works

```
clickshift/protocol.py   Zwift Click: UUIDs, handshake, frame decoding, press/release edges
clickshift/ble.py        the BLE session: keepalive, heartbeat watchdog, reconnect
clickshift/keys.py       SendInput key injection and the sender thread
clickshift/obc.py        OpenBikeControl message encoding
clickshift/wftnp.py      the network device: mDNS plus GATT over TCP
clickshift/output.py     routes a shift to the keyboard, the network, or both
clickshift/gui.py        the tkinter window
clickshift/config.py     JSON settings
tools/wftnp_probe.py     pretends to be a training app, for checking our side
```

1. Scan for a device whose name contains `Zwift Click` (or that advertises the
   Zwift service), and connect.
2. Subscribe to the async characteristic (buttons) and the sync-TX
   characteristic (the device's replies), wait half a second for the
   subscriptions to settle, then send the `RideOn` handshake and the two
   activation writes.
3. Write `RideOn` every 3 seconds for as long as we are connected.
4. Each button notification is a one-byte message type plus a tiny protobuf.
   Type `0x37` carries field 1 = `+` and field 2 = `−` (`0` means pressed);
   type `0x23` carries a button bitmask (a *cleared* bit means pressed).
5. On each press edge, send the shift to whichever outputs are enabled: a key
   held for `hold_ms` by a worker thread, and/or an OpenBikeControl button
   message pushed to every subscribed network client.

### Why it is built this way

The first version of this tool would stop working part-way into a ride and
never recover. Three things were responsible, and all three are handled here:

* **No keepalive.** The Click deep-sleeps after roughly a minute of no button
  activity unless something keeps writing to it, and the link then dies with a
  supervision timeout. `RideOn` now goes out every 3 seconds.
* **`is_connected` cannot be trusted.** On the Windows backend it can keep
  reporting `True` after the link has actually dropped, so a loop that waits on
  it spins forever and never reconnects. Liveness now comes from the disconnect
  callback plus a real heartbeat: the Click answers every keepalive write, so
  silence on the reply channel means the link is dead — and unlike watching for
  button presses, that works while nobody is shifting.
* **No timeouts.** `disconnect()` is known to hang on Windows, and there was
  nothing to stop it blocking the only thread that could reconnect. Every BLE
  call now has a timeout, and a scan or connect can be cancelled outright.

Smaller things that were also wrong: the standard battery characteristic was
subscribed to the *button* handler, and a battery level of 55 % is the byte
`0x37` — the same value as the button message type, so a battery report was
decoded as a button frame. And `keyboard.send()` releases a key in the same
millisecond it pressed it, which a frame-sampled game can miss; the key is now
held for a configurable 50 ms.

## Credits & related work

- The Zwift Click BLE protocol was reverse-engineered by
  [ajchellew/zwiftplay](https://github.com/ajchellew/zwiftplay) — the UUIDs, the
  `RideOn` handshake and the button message format all come from there.
- The keepalive requirement, the activation sequence and the settle delay come
  from [michalbychawski/zwift-click-bridge](https://github.com/michalbychawski/zwift-click-bridge),
  which also documents the Click's sleep behaviour.
- [OpenBikeControl](https://openbikecontrol.org) is an open controller protocol
  (MIT, free to implement) from the BikeControl project. TrainingPeaks Virtual
  supports it natively. If you would rather buy something finished than run
  this, [BikeControl](https://bikecontrol.app) is that thing.
- The Wahoo Direct Connect framing comes from
  [elfrances/wahoo-fitness-tnp](https://github.com/elfrances/wahoo-fitness-tnp),
  a reverse-engineered description — no code was taken from it, only the wire
  format it documents.
- This tool started as a simplified rewrite of
  [jat255/zwift_click_handling](https://github.com/jat255/zwift_click_handling)
  (MIT).
- Related: [Barley194/BTKeyboardEmulationWithZwiftClickHandling](https://github.com/Barley194/BTKeyboardEmulationWithZwiftClickHandling)
  takes a different route — it emulates the Click as a virtual Bluetooth keyboard.

No source code was copied verbatim; what is shared is the device protocol itself
(which the projects above take from ajchellew's work). Licensed MIT — see `LICENSE`.
