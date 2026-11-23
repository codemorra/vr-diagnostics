# VR Diagnostics

VR Diagnostics is a Linux tool for monitoring and analyzing SteamVR performance. It records frame timings, GPU and video-engine utilization, network traffic, and system resource usage.

I created this project to investigate PC VR streaming issues such as stuttering, frame drops, and connection problems. The application was developed with the assistance of an AI coding agent.

## Features

- SteamVR frame timing, compositor activity, and Steam Link settings
- GPU, video-engine, network, WLAN, RAM, VRAM, and process monitoring
- SteamVR and kernel log events alongside manual session markers
- JSONL recording, session comparison, and interactive charts in the optional GUI

## Requirements

- Linux and Python 3.11 or newer
- SteamVR for SteamVR-specific measurements
- A graphical Linux session and the applicable [Qt platform libraries](https://doc.qt.io/qt-6/linux-requirements.html) for the optional PySide6 GUI

Optional system tools add measurements. `iw` provides WLAN link details, `nvidia-smi` provides NVIDIA GPU metrics, `vulkaninfo` identifies Vulkan drivers, and `journalctl` reads kernel events where journal access is permitted.

## Installation

```sh
git clone https://github.com/codemorra/vr-diagnostics.git
cd vr-diagnostics
python -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[gui]"
```

For CLI-only use, install with `python -m pip install -e .`.

## Usage

### GUI

```sh
vr-diagnostics gui
```

Start or stop a recording in **Recording**. Open a saved session in **Analysis** or select two sessions in **Compare**.

### CLI

```sh
vr-diagnostics record
vr-diagnostics report session.jsonl
vr-diagnostics compare session-a.jsonl session-b.jsonl
```

While recording in an interactive terminal, type `m` and press Enter to mark an event. Press Ctrl+C to finish and save the session.

You can start recording before SteamVR from either interface. Each recording produces one JSONL file. The default directory is `~/.local/share/vr-diagnostics/sessions/`, or `$XDG_DATA_HOME/vr-diagnostics/sessions/` if `XDG_DATA_HOME` is an absolute path.

## Metrics

The Analysis tab offers metrics present in the selected session.

| Metric                                | Description                                                                                 |
| ------------------------------------- | ------------------------------------------------------------------------------------------- |
| Adapter RX (Mbps)                     | Traffic received by the monitored network adapter.                                          |
| Adapter TX (Mbps)                     | Traffic sent by the monitored network adapter.                                              |
| Client frame interval (ms)            | Time between the VR application's pose requests.                                            |
| Combined video-engine utilization (%) | Video-engine activity reported as a combined value by the driver.                           |
| Compositor CPU submission (ms)        | CPU time the compositor spends submitting its work for a frame.                             |
| Compositor frame cadence (FPS)        | Rate calculated from consecutive captured compositor frames.                                |
| Compositor GPU time (ms)              | GPU time spent on the compositor's own work.                                                |
| Compositor present block (ms)         | CPU time spent blocked in the compositor's present call.                                    |
| Decode utilization (%)                | Decoder activity when reported separately by the driver.                                    |
| Encode utilization (%)                | Encoder activity when reported separately by the driver.                                    |
| GPU clock (MHz)                       | Graphics clock reported by the driver.                                                      |
| GPU temperature (°C)                  | GPU temperature reported by the driver.                                                     |
| GPU utilization (%)                   | Overall GPU activity reported by the driver.                                                |
| Memory clock (MHz)                    | GPU memory clock reported by the driver.                                                    |
| OpenVR total render GPU time (ms)     | OpenVR timing from GPU work submitted after present through the end of compositor GPU work. |
| RAM available (GiB)                   | System memory available to applications.                                                    |
| RAM used (GiB)                        | Total system memory minus available memory.                                                 |
| Reported device power (W)             | Power reported by the driver. On AMD APUs this can include CPU power.                       |
| Swap used (GiB)                       | Swap space currently in use.                                                                |
| VRAM available (GiB)                  | Available video memory on the selected GPU.                                                 |
| VRAM used (GiB)                       | Video memory in use on the selected GPU.                                                    |
| WLAN RX PHY (Mbps)                    | Reported wireless receive link rate.                                                        |
| WLAN signal (dBm)                     | Reported wireless signal strength.                                                          |
| WLAN TX PHY (Mbps)                    | Reported wireless transmit link rate.                                                       |

Adapter TX/RX includes all traffic on the selected interface and does not represent the actual SteamVR video bitrate. WLAN PHY reports the wireless link speed, not the actual throughput. Frame repeats indicate compositor-level irregularities and do not necessarily mean packet loss or visible stuttering.

## Settings

Use the Settings tab or run `vr-diagnostics config show` and `vr-diagnostics config devices`. Use `vr-diagnostics config set <key> <value>` to save a setting from the terminal.

| Setting              | Options                                                                                |
| -------------------- | -------------------------------------------------------------------------------------- |
| Network adapter      | Automatic selection, interface name, or USB vendor and product ID.                     |
| GPU                  | Automatic selection, DRM card, or PCI address.                                         |
| SteamVR              | Automatic discovery or a SteamVR directory. `VR_LOG_PATH` can specify a log directory. |
| Sampling and storage | Polling intervals, disk sync interval, and session directory.                          |
| Memory growth alerts | Absolute and percentage thresholds and the minimum observation time.                   |

## Notes

Hardware testing used an AMD GPU. NVIDIA and Intel GPU support remains unverified on hardware.

Metrics depend on the GPU, driver, and permissions. Steam Link settings can expose the bitrate mode and configured manual target. The current collectors have no measurements for dynamic bitrate, effective encoded resolution, or headset-side decoder utilization.

Dependencies retain their respective licenses. PySide6 and Qt are optional GUI dependencies and remain subject to their own licensing terms, including when redistributed. See [Qt licensing](https://doc.qt.io/qt-6/licensing.html).

## License

This project is licensed under the MIT License. See [LICENSE](LICENSE) for details.
