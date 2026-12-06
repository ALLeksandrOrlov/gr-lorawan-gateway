"""Public test identities shared by desktop RadioLib and server provisioning."""

JOIN_EUI = 0x0102030405060708


def bench_registrations(dev_euis):
    """Return the same public keys to the desktop stacks and server provisioning."""
    selected = tuple(dev_euis)
    if not selected:
        raise ValueError("Select at least one public bench device")
    if any(
        isinstance(value, bool) or not isinstance(value, int) or value not in (1, 2) for value in selected
    ):
        raise ValueError("Public bench DevEUIs must be integers 1 or 2")
    if len(set(selected)) != len(selected):
        raise ValueError("Each bench DevEUI must be selected once")
    return [
        {
            "dev_eui": dev_eui,
            "app_eui": JOIN_EUI,
            "app_key": bytes([dev_eui]) * 16,
            "device_class": "A",
        }
        for dev_eui in selected
    ]
