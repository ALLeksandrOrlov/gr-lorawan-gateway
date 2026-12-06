"""Controlled multi-device experiments through real IQ and authenticated MAC.

Each case starts with an independent network and completes OTAA before recording
observations. Expected recipients are fixed by the experiment design; they are
not inferred from simulator acceptance flags. The half-duplex pair additionally
checks that transmitted bytes and RF times are identical in both conditions.
"""

import hashlib
from collections import Counter
from dataclasses import asdict, dataclass
from importlib.metadata import version
from pathlib import Path

import numpy as np
from gnuradio import gr

from ..radio import RadioProfile
from .devices import Device
from .simulation import Simulation

FREQUENCIES = tuple(433_175_000 + index * 200_000 for index in range(8))


@dataclass(frozen=True)
class ObservationStart:
    """Journal positions separating setup traffic from measured traffic."""

    radio_events: int
    server_events: int
    received: dict[str, int]


@dataclass(frozen=True)
class RadioCase:
    """One controlled set of transmitters and its expected application delivery."""

    identifier: str
    title: str
    frequencies: tuple[int, ...]
    spreading_factors: tuple[int, ...]
    expected_receivers: tuple[int, ...]
    explanation: str
    offsets: tuple[float, ...] | None = None
    amplitudes: tuple[float, ...] | None = None
    echo: bool = False
    expected_downlinks: int = 0
    expected_tx_blocked: int = 0
    expected_rejections: int = 0
    expected_downlink_receivers: tuple[int, ...] = ()


def prepare_network(classes, profiles, channel):
    """Create deterministic identities and establish sessions through OTAA."""
    devices = [
        Device(f"node-{index + 1:02}", device_class, index + 1, 1, bytes([index + 1]) * 16, profile=profile)
        for index, (device_class, profile) in enumerate(zip(classes, profiles, strict=True))
    ]
    simulation = Simulation(devices, frequencies=FREQUENCIES, **channel)
    simulation.server.echo_uplinks = False
    for device in devices:
        simulation.uplink(device, device.join(simulation.now() + 1))
        if device.session is None:
            raise RuntimeError(f"Experiment setup: OTAA failed for {device.name}")
    return simulation, devices


def observation_start(simulation):
    return ObservationStart(
        len(simulation.events),
        len(simulation.server.events),
        {device.name: len(device.received) for device in simulation.devices},
    )


def send_measurement(simulation, devices, *, offsets=None, amplitudes=None):
    """Transmit deterministic application data and retain independent expectations."""
    start = simulation.now() + 3
    offsets = [0.0] * len(devices) if offsets is None else offsets
    expected, transmissions = [], []
    for device, offset in zip(devices, offsets, strict=True):
        payload = b"sensor-" + bytes([device.dev_eui]) * 16
        counter = device.up_counter
        transmission = device.uplink(payload, start + offset)
        expected.append(
            {
                "device": device.name,
                "address": device.session.address,
                "counter": counter,
                "payload": payload.hex(),
                "wire_payload": transmission.payload.hex(),
                "start": transmission.start_time,
                "frequency": transmission.profile.frequency,
                "sf": transmission.profile.sf,
            }
        )
        transmissions.append((device, transmission))
    simulation.uplinks(transmissions, amplitudes=amplitudes)
    return expected


def frame_identity(frame):
    """Application identity independent of RF outcome labels."""
    return frame["address"], frame["counter"], frame["payload"]


def collect_observations(
    simulation, devices, start, identifier, title, sent, expected_receivers, explanation
):
    """Compare server records against recipients fixed by the experiment design."""
    events = simulation.events[start.radio_events :]
    server_events = simulation.server.events[start.server_events :]
    uplinks = [event for event in events if event["kind"] == "uplink_iq"]
    applications = [event for event in server_events if event["kind"] == "uplink"]
    expected_frames = Counter(frame_identity(sent[index]) for index in expected_receivers)
    received_frames = Counter(frame_identity(frame) for frame in applications)
    expected_names = {sent[index]["device"] for index in expected_receivers}
    marked_names = {event["device"] for event in uplinks if event["server_accepted"]}
    device_results = [
        {
            "name": device.name,
            "class": device.device_class,
            "joined": device.session is not None,
            "address": device.session.address,
            "frequency": device.profile.frequency,
            "sf": device.profile.sf,
            "uplinks": [event for event in uplinks if event["device"] == device.name],
            "received": device.received[start.received[device.name] :],
        }
        for device in devices
    ]
    return {
        "id": identifier,
        "title": title,
        "note": explanation,
        "checks": {
            "all_transmissions_recorded": Counter(event["device"] for event in uplinks)
            == Counter(frame["device"] for frame in sent),
            "exact_application_frames": received_frames == expected_frames,
            "acceptance_labels_match_expectation": marked_names == expected_names,
        },
        "counts": {
            "devices": len(devices),
            "sent": len(sent),
            "phy_decoded": sum(event["decoded"] for event in uplinks),
            "gateway_received": sum(event["gateway_received"] for event in uplinks),
            "server_accepted": len(applications),
            "gateway_tx_blocked": sum(event["outcome"] == "gateway_tx_blocked" for event in uplinks),
            "reply_rejected": sum(event.get("stage") == "downlink_schedule" for event in events),
            "downlinks_delivered": sum(len(device["received"]) for device in device_results),
        },
        "devices": device_results,
        "sent_applications": sent,
        "expected_applications": [sent[index] for index in expected_receivers],
        "server_events": server_events,
        "events": events,
    }


def finish_case(result):
    """A regression passes only when every predeclared check holds."""
    result["status"] = "passed" if all(result["checks"].values()) else "failed"
    return result


def echo_frames_match(result, receiver_indices):
    """Check application replies against recipients fixed before transmission.

    Each radio case starts a fresh OTAA session and sends one application frame
    per device. Its first downlink must therefore use counter zero. Comparing a
    multiset also catches duplicate delivery, even when total counts look right.
    """
    sent = result["sent_applications"]
    expected = Counter(
        (
            sent[index]["device"],
            sent[index]["address"],
            0,
            (b"echo:" + bytes.fromhex(sent[index]["payload"])).hex(),
        )
        for index in receiver_indices
    )
    observed = Counter(
        (device["name"], device["address"], frame["counter"], frame["payload"])
        for device in result["devices"]
        for frame in device["received"]
    )
    return observed == expected


def run_radio_case(case, channel):
    profiles = [
        RadioProfile(frequency=frequency, sf=sf)
        for frequency, sf in zip(case.frequencies, case.spreading_factors, strict=True)
    ]
    simulation, devices = prepare_network("A" * len(profiles), profiles, channel)
    simulation.server.echo_uplinks = case.echo
    start = observation_start(simulation)
    sent = send_measurement(simulation, devices, offsets=case.offsets, amplitudes=case.amplitudes)
    result = collect_observations(
        simulation,
        devices,
        start,
        case.identifier,
        case.title,
        sent,
        case.expected_receivers,
        case.explanation,
    )
    counts = result["counts"]
    result["checks"].update(
        downlink_count=counts["downlinks_delivered"] == case.expected_downlinks,
        exact_downlink_frames=echo_frames_match(result, case.expected_downlink_receivers),
        gateway_blanking_count=counts["gateway_tx_blocked"] == case.expected_tx_blocked,
        reply_rejection_count=counts["reply_rejected"] == case.expected_rejections,
    )
    result["design"] = asdict(case)
    if case.identifier == "tx_capacity":
        slots = sorted(frame["slot"] for device in result["devices"] for frame in device["received"])
        result["checks"]["rx1_and_rx2"] = slots == ["RX1", "RX2"]
    if case.identifier == "half_duplex":
        blocked = [event for event in result["events"] if event.get("outcome") == "gateway_tx_blocked"]
        downlinks = [event for event in result["events"] if event["kind"] == "downlink_iq"]
        result["checks"]["blocked_frame_is_phy_decodable"] = len(blocked) == 1 and blocked[0]["decoded"] == 1
        result["checks"]["actual_tx_overlap"] = any(
            uplink["at"] < downlink["end"] and downlink["at"] < uplink["end"]
            for uplink in blocked
            for downlink in downlinks
        )
    return finish_case(result)


def radio_cases():
    """Declarative conditions make the changed variable explicit in each case."""
    same_channel = (FREQUENCIES[0], FREQUENCIES[0])
    return (
        RadioCase(
            "eight_channels",
            "8 устройств на 8 частотах",
            FREQUENCIES,
            (7,) * 8,
            tuple(range(8)),
            "Все устройства передают одновременно с SF7. Эхо выключено, поэтому собственный TX шлюза "
            "не мешает проверке приёма.",
        ),
        RadioCase(
            "six_sf",
            "6 устройств на одной частоте, SF7–SF12",
            (FREQUENCIES[0],) * 6,
            tuple(range(7, 13)),
            tuple(range(6)),
            "Начало передач и амплитуды одинаковы. Различаются SF, а сервер проверяет MIC и данные "
            "каждого устройства.",
        ),
        RadioCase(
            "collision",
            "2 устройства: одна частота и SF7",
            same_channel,
            (7, 7),
            (),
            "Для этих двух кадров, равных амплитуд и совпадающих начал ожидается потеря обоих. "
            "Это проверка конкретной формы сигнала, не универсальное правило коллизий.",
        ),
        RadioCase(
            "separated",
            "2 устройства, передачи разнесены",
            same_channel,
            (7, 7),
            (0, 1),
            "Независимая сеть использует те же идентификаторы и кадры, но второй передатчик начинает "
            "на 0,3 с позже. Это контроль влияния наложения, не реализация MAC retry.",
            offsets=(0.0, 0.3),
        ),
        RadioCase(
            "near_far",
            "2 устройства: сильный и слабый сигнал",
            same_channel,
            (7, 7),
            (0,),
            "Частота, SF и начало совпадают; амплитуды равны 1 и 0,1. Проверяется приём сильного "
            "кадра в этом опыте. Разница мощности 20 дБ не является измеренным порогом SX1278.",
            amplitudes=(1.0, 0.1),
        ),
        RadioCase(
            "tx_capacity",
            "3 устройства конкурируют за ответы",
            FREQUENCIES[:3],
            (7,) * 3,
            (0, 1, 2),
            "Все uplink должны пройти. Единственный передатчик шлюза отвечает в RX1 и RX2; "
            "третьему ответу не хватает свободного окна.",
            echo=True,
            expected_downlinks=2,
            expected_rejections=1,
            expected_downlink_receivers=(0, 1),
        ),
        RadioCase(
            "half_duplex_control",
            "Короткий и длинный uplink: без TX шлюза",
            FREQUENCIES[:2],
            (7, 12),
            (0, 1),
            "Оба кадра должны пройти при отсутствии ответа шлюза. Это контрольная половина парного опыта.",
        ),
        RadioCase(
            "half_duplex",
            "Ответ шлюза перекрывает длинный uplink",
            FREQUENCIES[:2],
            (7, 12),
            (0,),
            "Кадры, время и шум совпадают с контрольным опытом. Включён только ответ шлюза: "
            "передача в RX1 перекрывает продолжающийся SF12 uplink на другой частоте.",
            echo=True,
            expected_downlinks=1,
            expected_tx_blocked=1,
            expected_downlink_receivers=(0,),
        ),
    )


def prepare_class_b(simulation, devices):
    """Complete negotiation, beacon acquisition and the authenticated readiness uplink."""
    class_b_devices = [device for device in devices if device.device_class == "B"]
    for device in class_b_devices:
        simulation.uplink(device, device.request_ping_slots(simulation.now() + 3))
        if not device.ping_acknowledged:
            raise RuntimeError("Class B setup: periodicity was not acknowledged")
    beacon_time = (int(simulation.now()) // 128 + 1) * 128
    simulation.server.beacon(beacon_time)
    simulation.drain()
    for device in class_b_devices:
        simulation.announce_class_b(device)
    return beacon_time


def run_mixed_case(channel):
    """Use A/B/C together while checking addressed delivery independently of RF decoding."""
    profiles = [RadioProfile(frequency=frequency) for frequency in FREQUENCIES[:6]]
    simulation, devices = prepare_network("AABBCC", profiles, channel)
    beacon_time = prepare_class_b(simulation, devices)
    start = observation_start(simulation)
    sent = send_measurement(simulation, devices)
    # Finish the Class A opportunities before asking for additional B/C traffic.
    # The server is not permitted to bypass the device's mandatory receive plan.
    simulation.advance(simulation.now() + 2.1)
    for device in devices:
        if device.device_class == "B":
            simulation.schedule_ping(device, f"ping-{device.name}".encode())
    simulation.drain()
    for device in devices:
        if device.device_class == "C":
            simulation.server.class_c_downlink(
                device.dev_eui, f"async-{device.name}".encode(), simulation.now() + 1
            )
            simulation.drain()
    result = collect_observations(
        simulation,
        devices,
        start,
        "mixed_classes",
        "6 устройств: по два A, B и C",
        sent,
        tuple(range(6)),
        "После OTAA и полной лабораторной подготовки B шесть устройств передают одновременно. "
        "Затем B получают адресные ping-slot, C — RXC, а A остаются вне окон приёма.",
    )
    for device, observation in zip(devices, result["devices"], strict=True):
        received = observation["received"]
        if device.device_class == "A":
            result["checks"][f"{device.name}_asleep"] = received == []
            continue
        slot, prefix = ("PING", "ping") if device.device_class == "B" else ("RXC", "async")
        result["checks"][f"{device.name}_own_payload_only"] = (
            len(received) == 1
            and received[0]["slot"] == slot
            and received[0]["payload"] == f"{prefix}-{device.name}".encode().hex()
        )
        if device.device_class == "B":
            result["checks"][f"{device.name}_beacon"] = device.beacon_time == beacon_time
            result["checks"][f"{device.name}_server_ready"] = simulation.server.devices[
                device.dev_eui
            ].class_b_enabled
    return finish_case(result)


def software_identity():
    """Record versions and a source fingerprint beside the numerical conditions."""
    digest = hashlib.sha256()
    package = Path(__file__).resolve().parents[1]
    for path in sorted(package.rglob("*.py")):
        digest.update(str(path.relative_to(package)).encode())
        digest.update(path.read_bytes())
    return {
        "project": version("gnuradio-lorawan-gateway"),
        "gnuradio": gr.version(),
        "numpy": np.__version__,
        "python_source_sha256": digest.hexdigest(),
    }


def run_multi_device_experiment(*, noise_voltage=0.0, frequency_offset_hz=0.0, seed=1):
    """Run fixed regression cases; return observed failures without hiding them."""
    channel = dict(noise_voltage=noise_voltage, frequency_offset_hz=frequency_offset_hz, seed=seed)
    cases = [run_radio_case(case, channel) for case in radio_cases()]
    by_name = {case["id"]: case for case in cases}
    control, treatment = by_name["half_duplex_control"], by_name["half_duplex"]
    matched = control["sent_applications"] == treatment["sent_applications"]
    for case in (control, treatment):
        case["checks"]["paired_frames_and_times_identical"] = matched
        finish_case(case)
    cases.append(run_mixed_case(channel))
    return {
        "schema_version": 2,
        "scenario": "multi-device",
        "status": "passed" if all(case["status"] == "passed" for case in cases) else "failed",
        "channel": channel,
        "software": software_identity(),
        "noise_definition": "complex RMS voltage at 2 Msps, before all receiver channel filters",
        "engine": "GNU Radio + gr-lora_sdr + ChirpStack lrwn",
        "setup": {
            "otaa_devices": sum(case["counts"]["devices"] for case in cases),
            "independent_networks": len(cases),
            "profiles": "Laboratory configuration, not CFList/ADR",
        },
        "gateway_uplinks": sum(case["counts"]["gateway_received"] for case in cases),
        "cases": cases,
        "limitations": [
            "Virtual timestamps; end-device preamble acquisition uses scheduled transmission boundaries.",
            "Finite IQ graphs; no continuous real-time throughput or hardware compatibility measurement.",
            "Linear common RF medium; no calibrated sensitivity, propagation paths or TX self-interference.",
            "Counts exclude OTAA and Class B readiness; echo is disabled in receive-only cases.",
            "Fixed waveform regression cases are not a statistical packet-delivery model.",
        ],
    }


def readable_payload(hex_value):
    raw = bytes.fromhex(hex_value)
    text = raw.decode(errors="replace")
    return text.replace("|", "\\|") if text.isprintable() else f"{len(raw)} байт (см. JSON)"


def case_report(case):
    """Explain a condition before showing its per-device observations."""
    lines = [
        "",
        f"## {case['title']}",
        "",
        case["note"],
        "",
        "| Устройство | Класс | МГц / SF | Результат uplink | Принятые сообщения |",
        "|---|---|---|---|---|",
    ]
    for device in case["devices"]:
        outcomes = ", ".join(event["outcome"] for event in device["uplinks"])
        received = (
            ", ".join(
                f"{frame['slot']}: {readable_payload(frame['payload'])}" for frame in device["received"]
            )
            or "—"
        )
        lines.append(
            f"| {device['name']} | {device['class']} | {device['frequency'] / 1e6:.3f} / "
            f"{device['sf']} | {outcomes} | {received} |"
        )
    for check, passed in case["checks"].items():
        if not passed:
            lines += ["", f"Не выполнено ожидаемое условие: `{check}`."]
    if case["id"] == "half_duplex":
        lines += ["", "Чтобы увидеть причину блокировки, сопоставим интервалы в виртуальных секундах:", ""]
        for event in sorted(case["events"], key=lambda item: item["at"]):
            if event["kind"] in ("uplink_iq", "downlink_iq"):
                name = event.get("device", "шлюз TX")
                lines.append(f"- {name}: {event['at']:.6f}–{event['end']:.6f}, SF{event['sf']}.")
    return lines


def markdown_report(result):
    """Describe the design, then evidence, then the limits of its interpretation."""
    channel, setup = result["channel"], result["setup"]
    lines = [
        "# Проверка шлюза с несколькими LoRaWAN-устройствами",
        "",
        "Цель опыта — проверить многоканальный приём, разделение SF, ограничения одного передатчика "
        "и адресную доставку устройствам A/B/C. Каждый кадр проходит через модуляцию и демодуляцию IQ; "
        "сервер отдельно проверяет защиту LoRaWAN и полезные данные.",
        "",
        f"Подготовлены {setup['independent_networks']} независимых сетей: суммарно "
        f"{setup['otaa_devices']} устройств прошли OTAA. В одном опыте одновременно передают не более восьми. "
        "Настройки частот и SF задаются самим стендом, без CFList и ADR.",
        "",
        f"Среднеквадратичная комплексная амплитуда шума равна {channel['noise_voltage']}; "
        f"общее частотное смещение — {channel['frequency_offset_hz']} Гц; seed={channel['seed']}. "
        "Шум добавлен в общий поток 2 Msps до фильтров всех приёмников. Это численная амплитуда, "
        "а не измеренный SNR оборудования.",
        "",
        "В паре опытов полудуплекса проверено совпадение переданных байтов и времён. При одном seed "
        "совпадает и шум; изменяется только разрешение ответа шлюза. Ожидаемые адресаты и кадры заданы "
        "до запуска и сравниваются с журналом сетевого сервера.",
        "",
        "## Чтение результатов",
        "",
        "В таблице учтены только измеряемые передачи: OTAA, согласование ping-slot, маяк и объявление "
        "готовности Class B относятся к подготовке. «PHY» означает восстановленные из IQ кадры. "
        "Шлюз может отбросить такой кадр из-за собственного TX, а сервер — из-за проверки протокола.",
        "",
        "`accepted` означает проверенный сервером кадр; `phy_lost` — отсутствие его точного восстановления; "
        "`gateway_tx_blocked` — блокировку полудуплексом; `accepted_no_reply` — принятый uplink без "
        "свободного окна для ответа. `passed` означает выполнение всех заранее заданных условий, "
        "включая ожидаемые потери, а не доставку всех пакетов.",
        "",
        f"Общий результат проверки: **{result['status']}**.",
        "",
        "| Опыт | Устройств | Отправлено | PHY | Принял шлюз | Принял сервер | Доставлено downlink | Итог |",
        "|---|---:|---:|---:|---:|---:|---:|---|",
    ]
    for case in result["cases"]:
        counts = case["counts"]
        lines.append(
            f"| {case['title']} | {counts['devices']} | {counts['sent']} | {counts['phy_decoded']} | "
            f"{counts['gateway_received']} | {counts['server_accepted']} | "
            f"{counts['downlinks_delivered']} | {case['status']} |"
        )
    for case in result["cases"]:
        lines.extend(case_report(case))
    lines += [
        "",
        "## Воспроизводимость и границы выводов",
        "",
        "Повторить эту серию с теми же условиями можно командой:",
        "",
        "```sh",
        ".env/bin/lorawan-gateway simulate --scenario multi-device "
        f"--noise-voltage {channel['noise_voltage']} --frequency-offset-hz {channel['frequency_offset_hz']} "
        f"--seed {channel['seed']} --output results/multi-device.json --report results/multi-device.md",
        "```",
        "",
        "JSON содержит исходные и ожидаемые кадры, счётчики, интервалы передач, проверки каждого "
        "условия и идентификатор исходников. При невыполнении условия CLI сохраняет отчёты и "
        "возвращает ошибку. Ни один неудачный опыт не исключается из сводки.",
        "",
        f"Версии: GNU Radio {result['software']['gnuradio']}, NumPy {result['software']['numpy']}; "
        f"SHA-256 Python-исходников: `{result['software']['python_source_sha256']}`.",
        "",
        "Эта серия проверяет реализацию заданной модели. Время виртуальное; захват преамбулы "
        "устройства и привязка кадра к радиооперации используют расписание и известные байты. "
        "Аналоговый тракт, самоинтерференция полного дуплекса и скорость непрерывной обработки "
        "не измеряются. Общий передатчик и приёмник gr-lora_sdr не заменяют независимую проверку "
        "аппаратной совместимости.",
        "",
        "Исходы коллизий относятся к конкретным кадрам, мощности, времени и реализации шума. "
        "Несколько seed проверяют устойчивость этих примеров, но не оценивают вероятность доставки "
        "в реальной сети. Для такого вывода нужны независимые аппаратные данные и статистический план.",
        "",
    ]
    return "\n".join(lines)
