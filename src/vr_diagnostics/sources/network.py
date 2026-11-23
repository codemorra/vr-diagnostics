"""Network adapter discovery and byte-counter sampling."""

from dataclasses import dataclass
from pathlib import Path
import re

from .linux import command, number, read_text


NET = Path("/sys/class/net")


@dataclass(frozen=True)
class Adapter:
    path: Path
    index: str
    kind: str
    usb_id: str | None

    @property
    def connected(self) -> bool | None:
        carrier = read_text(self.path / "carrier")
        return {"1": True, "0": False}.get(carrier)


def adapters(root: Path = NET) -> list[Adapter]:
    result = []
    for path in sorted(root.glob("*")):
        device = path / "device"
        index = read_text(path / "ifindex")
        if not index or not device.exists():
            continue
        wireless = (path / "wireless").is_dir() or (path / "phy80211").exists()
        usb_id = None
        for parent in device.resolve().parents:
            vendor = read_text(parent / "idVendor")
            product = read_text(parent / "idProduct")
            if vendor and product:
                usb_id = f"{vendor}:{product}".lower()
                break
        kind = "wireless" if wireless else "ethernet" if read_text(path / "type") == "1" else "other"
        result.append(Adapter(path, index, kind, usb_id))
    return result


def select_adapter(options: list[Adapter], name: str, usb_id: str) -> Adapter | None:
    if name:
        named = next((a for a in options if a.path.name == name and
                      (not usb_id or a.usb_id == usb_id.lower())), None)
        if named or not usb_id:
            return named
    if usb_id:
        options = [a for a in options if a.usb_id == usb_id.lower()]
    if len(options) == 1:
        return options[0]
    connected = [a for a in options if a.connected]
    candidates = [a for a in connected if a.kind == "wireless" and a.usb_id]
    options = candidates or connected
    return options[0] if len(options) == 1 else None


def wireless_details(adapter: Adapter) -> dict:
    output = command("iw", "dev", adapter.path.name, "link", timeout=1.0)
    if not output:
        return {}
    patterns = {
        "frequency_mhz": r"^\s*freq:\s*(\d+)",
        "signal_dbm": r"^\s*signal:\s*(-?\d+)\s+dBm",
        "tx_phy_mbps": r"^\s*tx bitrate:\s*(\d+(?:\.\d+)?)\s+MBit/s",
        "rx_phy_mbps": r"^\s*rx bitrate:\s*(\d+(?:\.\d+)?)\s+MBit/s",
    }
    values = {}
    for key, pattern in patterns.items():
        match = re.search(pattern, output, re.MULTILINE)
        if match:
            values[key] = float(match[1])
    frequency = values.get("frequency_mhz", 0)
    if 2400 <= frequency < 2500:
        values["band_ghz"] = 2.4
    elif 4900 <= frequency < 5925:
        values["band_ghz"] = 5
    elif 5925 <= frequency <= 7125:
        values["band_ghz"] = 6
    return values


class Network:
    def __init__(self, settings, root: Path = NET):
        self.settings = settings
        self.root = root
        self.previous = None
        self.identity = None
        self.pinned_device = None
        self.wireless_previous = {}
        self.wireless_at = -float("inf")
        self.previous_tx = None

    def sample(self, now: float) -> list[tuple[str, dict]]:
        inventory = adapters(self.root)
        adapter = select_adapter(inventory, self.settings.network_adapter, self.settings.network_usb_id)
        if self.pinned_device:
            index, physical = self.pinned_device
            renamed = next((option for option in inventory if option.index == index
                            and (option.path / "device").resolve() == physical), None)
            adapter = renamed or adapter
        if adapter and self.settings.network_adapter:
            self.pinned_device = adapter.index, (adapter.path / "device").resolve()
        if adapter is None:
            events = [("network_event", {"kind": "adapter_unavailable"})] if self.previous else []
            self.previous = None
            self.previous_tx = None
            return [("network", {"available": False, "scope": "adapter", "valid": False}), *events]

        connected = adapter.connected
        identity = (adapter.path.name, adapter.index, adapter.path.resolve())
        changes = number(read_text(adapter.path / "carrier_changes"))
        tx = number(read_text(adapter.path / "statistics/tx_bytes"))
        rx = number(read_text(adapter.path / "statistics/rx_bytes"))
        data = {"available": True, "scope": "adapter", "adapter_type": adapter.kind,
                "connected": connected, "valid": False}
        events = []
        if self.previous is None and self.identity is not None:
            kind = "adapter_changed" if self.identity != identity else "adapter_available"
            events.append(("network_event", {"kind": kind}))
        self.identity = identity
        if self.previous:
            last_identity, last_time, last_state, last_changes, last_tx, last_rx = self.previous
            duration = now - last_time
            if identity != last_identity:
                events.append(("network_event", {"kind": "adapter_changed"}))
            elif (connected != last_state and None not in (connected, last_state)) or (
                    changes != last_changes and None not in (changes, last_changes)):
                events.append(("network_event", {"kind": "link_transition", "connected": connected}))
            elif None not in (tx, rx, last_tx, last_rx) and (tx < last_tx or rx < last_rx):
                events.append(("network_event", {"kind": "counter_reset"}))
            elif duration > 0 and connected is True and None not in (tx, rx, last_tx, last_rx):
                sent, received = tx - last_tx, rx - last_rx
                data.update(valid=True, duration_seconds=duration, tx_bytes=sent, rx_bytes=received,
                            tx_mbps=sent * 8 / duration / 1e6, rx_mbps=received * 8 / duration / 1e6)
                if self.previous_tx is not None and self.previous_tx >= 10 and data["tx_mbps"] < self.previous_tx / 2:
                    events.append(("network_event", {"kind": "tx_rate_drop", "duration_seconds": duration}))
        self.previous_tx = data.get("tx_mbps")
        if not self.previous or identity != self.previous[0] or connected != self.previous[2]:
            self.wireless_previous = {}
            self.wireless_at = -float("inf")
        self.previous = identity, now, connected, changes, tx, rx

        if adapter.kind == "wireless" and connected and now - self.wireless_at >= self.settings.wireless_interval:
            details = wireless_details(adapter)
            self.wireless_at = now
            for key, threshold in (("signal_dbm", 10), ("tx_phy_mbps", None), ("rx_phy_mbps", None)):
                before, after = self.wireless_previous.get(key), details.get(key)
                if before is not None and after is not None and abs(after - before) >= (threshold or max(1, before / 2)):
                    events.append(("network_event", {"kind": f"{key}_changed", "before": before, "after": after}))
            self.wireless_previous = details
            events.append(("wireless", {"available": bool(details), **details}))
        return [("network", data), *events]
