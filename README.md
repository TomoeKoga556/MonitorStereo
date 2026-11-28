# Monitor Stereo

**Turn two monitor speakers into one stereo pair on Linux.**

Assign a monitor to each channel and select **Monitor-Stereo** once. The background service restores the pair and its saved tuning after sign-in. With one monitor available, that monitor plays both channels in stereo.

| Available monitors | Playback |
| --- | --- |
| Left and right | Left channel on the left monitor, right channel on the right monitor |
| One monitor | Both stereo channels on the available monitor |
| Neither monitor | Playback follows the available system output |

## Get started

1. Download [v1.00](https://github.com/TomoeKoga556/MonitorStereo/releases/tag/v1.00) and extract the archive to a permanent folder.
2. Run `./monitor-stereo` and select **Set up service**. This installs the app launcher and enables the background service for your user account.
3. Expand **Monitor outputs**, choose the left and right outputs, then select **Use these outputs**.
4. Use **Test left** and **Test right** to verify the assignment. Close the window whenever you're ready.

The same setup is available in the terminal.

```sh
./monitor-stereo install
./monitor-stereo
```

## Fine-tune the pair

Each monitor has separate controls for level, bass, midrange, treble and delay. Adjust the controls, select **Apply**, then use the listening tests to compare the result. These corrections apply in paired mode.

For a measured starting point, select a microphone, place it at your listening position, and start calibration with other playback paused. The app plays alternating test signals and suggests relative level, tone and delay corrections. Select **Load suggestion** to preview the settings and **Apply** to save them. The recording stays in memory. Only the measured values and suggested settings are saved.

## Compatibility

- Linux with PipeWire, its PulseAudio compatibility service, WirePlumber 0.5+, and systemd user services.
- Python 3.10+, NumPy, PyGObject, GTK 4 and libadwaita 1.4+.
- Two audio-capable monitors with separate stereo output endpoints. The picker also supports active stereo outputs such as USB audio and docks.
- On supported ALSA cards, the picker also shows connected HDMI and DisplayPort ports that are missing from the current audio profile. Selecting one can install a user-local WirePlumber profile and restart WirePlumber briefly.
- Automatic switching follows audio hotplug, matching DRM connectors and Hyprland display power state when available. Physical power buttons depend on signals reported by the monitor. **Left only** and **Right only** are available as manual controls.

On Arch Linux, install the dependencies with your package manager.

```sh
sudo pacman -S --needed pipewire pipewire-pulse wireplumber libpulse python python-numpy python-gobject gtk4 libadwaita
```

## Troubleshooting

- **An output is missing.** Turn both monitors on, refresh the list, and check that Linux sees them as audio-capable displays. For cards with custom drivers or profiles, expose both stereo outputs in your sound settings first.
- **The monitor's power button leaves it listed as available.** Use the manual playback modes or install `ddcutil` with I²C access and run `./monitor-stereo ddc-test`. The test enables power detection for a display after observing a complete off/on cycle.
- **The background service has stopped.** Open the app and select **Set up service**, or run `systemctl --user restart monitor-stereo.service`.

Run `./monitor-stereo status` to inspect the selected pair and current route. Remove the launcher, service and app-managed audio profiles with `./monitor-stereo uninstall`. The saved pair and tuning stay in your user configuration.

## Development

```sh
python3 -m unittest discover -s tests -v
```

Once a pair is configured, `python3 -m tests.live_check` verifies channel routing with quiet test tones. On Hyprland it briefly toggles display power to exercise automatic switching.

[PipeWire filter chain](https://docs.pipewire.org/page_module_filter_chain.html) · [WirePlumber ALSA profiles](https://pipewire.pages.freedesktop.org/wireplumber/daemon/configuration/alsa.html)
