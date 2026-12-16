# 🔥 Ember

A home-made replacement for [f.lux](https://justgetflux.com/) on Windows. It warms your screen in the evening, and it can also turn down your monitors' **real backlight** on the same schedule, which f.lux can't do.

It's a single Python file with no packages to install.

## What it does

| | |
|---|---|
| **Warm screen at night** | Fades from daylight (6500K) to warm (2700K) after sunset, warmer again late at night (2300K), and back to daylight when you wake up. It works by setting the display's gamma ramp, the same way f.lux does. |
| **Real brightness** | Dims the monitor backlight over DDC/CI, so it's actually dimmer at night rather than only greyer. |
| **Game mode** | Colours go back to normal while a game is in the foreground. It spots Steam, Epic and Rockstar folders and a list of known games. |
| **Hotkeys** | `Ctrl+Alt+PgUp/PgDn` brightness · `Home/End` cooler/warmer · `Pause` off for an hour · `Insert` opens the window |
| **Tray app** | Sits in the system tray, shows a small on-screen pill when something changes, and can start with Windows. |
| **Desk lights link (optional)** | Can tell a smart-light controller what the screen is doing, so desk LEDs match the screen's warmth. It's off by default. |

## Running it

You need Windows 10 or 11 and Python 3.10 or newer. Tkinter comes with the normal Python installer.

```powershell
python ember.pyw            # open the window
python ember.pyw --tray     # start hidden in the tray
python ember.pyw --selftest # check everything works on your PC
```

Open **Settings** and set your own town, latitude and longitude so sunset times are right for you. Settings are saved in `~\.ember\config.json`.

> DDC/CI brightness only works on monitors that support it. Most external monitors do, but laptop screens usually don't. You may need to switch DDC/CI on in the monitor's own menu.

## How it works (for the curious)

- **Sunrise and sunset** are worked out locally from your latitude and longitude with the standard NOAA formula. There are no web lookups.
- **Colour temperature** is turned into red, green and blue multipliers, then written to each display with `SetDeviceGammaRamp`.
- **Brightness** uses the Windows monitor-configuration API (`dxva2.dll`), which talks DDC/CI to the monitor.
- **Hotkeys and the tray icon** are plain Win32 calls through `ctypes`, so there are no extra packages.
- **Only one copy runs at a time.** A second launch just brings the first one's window to the front.
