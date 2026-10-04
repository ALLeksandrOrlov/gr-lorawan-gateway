# GNU Radio LoRaWAN Gateway

Лабораторный LoRaWAN-шлюз с общим радиотрактом GNU Radio, моделями устройств
**A, B и C** и сменными источниками IQ. Проект рассчитан на развитие с несколькими
SDR-платформами; HackRF — первая предполагаемая аппаратная платформа.

**Работает:** симуляция через настоящие LoRa IQ-сигналы, трёхканальный приём
SF7–SF12, OTAA, RX1/RX2, маяки и ping-slot B, приём C, запись и повторное
декодирование IQ. **Есть адаптер RX через SoapySDR**, проверенный с имитацией API.
Аппаратный шлюз с точной передачей по времени ещё не готов.

## Документация

- [Обзор стенда](docs/overview.md) — термины, компоненты, схемы и путь сообщения.
- [Подключение SDR](docs/sdr.md) — интерфейсы, SoapySDR, IQ-записи и внешние адаптеры.
- [GNU Radio Companion](docs/companion.md) — палитра блоков, две графические схемы и работа с ними.
- [Выбор готовых компонентов](docs/components.md) — что переиспользуем и почему.
- [Разработка](CONTRIBUTING.md) — установка, проверки, сборка и границы модулей.
- [Изменения](CHANGELOG.md) и [лицензии зависимостей](THIRD_PARTY.md).

## Быстрый запуск

Если окружение `.env` уже установлено, выполните из каталога проекта:

```sh
.env/bin/lorawan-gateway simulate --config configs/lab.toml
.env/bin/lorawan-gateway simulate --config configs/lab-noisy.toml --output results/abc-noisy.json
.env/bin/lorawan-gateway backends
```

При успешном обмене программа печатает `PASS` и сохраняет `results/abc.json`.
Отчёт содержит подключения, принятые сообщения, временные метки сценария и параметры
канала. Объяснение полей находится в [обзоре](docs/overview.md#чтение-журнала).

Старые команды `./scripts/run_lab.sh`, `lorawan-lab` и
`python -m lorawan_gateway.simulation` сохранены. Общая команда также доступна как
`python -m lorawan_gateway`. В симуляции оборудование не открывается.

## Архитектура

Радиотракт также доступен в Companion:

```sh
.env/bin/lorawan-companion                 # TX → канал с шумом → RX
make grc-demo-data
.env/bin/lorawan-companion --example file  # запись IQ → приёмник шлюза
```

В редакторе: **Generate (F5)**, затем **Execute (F6)**. Примеры показывают спектр,
водопад и IQ, а принятые пакеты печатают в консоль. Полный A/B/C-стенд остаётся
автоматическим Python-сценарием. [Подробная инструкция](docs/companion.md).

```mermaid
flowchart LR
    LAB["Устройства A/B/C и IQ-канал"] --> PHY["Общий PHY GNU Radio"]
    IQ["SoapySDR или файл IQ"] --> PHY
    PHY --> PKT["Полученные пакеты"]
    PKT --> GW["Gateway"]
    GW <--> NS["Тестовый сервер / будущий LNS"]
    GW --> RADIO["RadioBackend"]
    RADIO --> SIM["SimulationRadio"]
    RADIO -.-> HW["Будущий адаптер аппаратного TX"]
```

Связь декодированных пакетов с `Gateway` полностью реализована в лаборатории.
Для аппаратного приёма пока доступно декодирование записи; подключение live uplink
к шлюзу требует точных временных меток пакетов.

| Слой | Ответственность | Зависит от марки SDR |
|---|---|---|
| `lab/` | Модели устройств, тестовый сервер, сценарии | Нет |
| `lorawan.py` и `native/codec` | Адаптер к готовому кодеку lrwn из ChirpStack | Нет |
| `phy.py` | LoRa TX/RX на gr-lora_sdr, фильтры и банк демодуляторов | Нет |
| `gateway.py` и `radio.py` | Пакеты, радиопрофили, время и планирование | Нет |
| `backends/` | Источники IQ, часы, очереди и возможности адаптеров | Здесь находится аппаратная специфика |
| `config.py` и `cli.py` | Проверка TOML и команды запуска | Драйвер выбирается конфигурацией |

Шлюз не хранит ключи устройств. Готовые GNU Radio и gr-lora_sdr выполняют обработку
сигнала; lrwn формирует и проверяет защищённые кадры LoRaWAN. Собственная часть —
соединение компонентов, планирование, интерфейсы и ограниченные сценарные модели.

## Разные SDR

SoapySDR — опциональный адаптер приёма. Драйвер выбирается через `sdr.device_args`;
конфигурации находятся в `configs`. Можно добавить отдельный источник через
entry point `lorawan_gateway.iq_sources`, не изменяя радиотракт.

```sh
# Обращается к установленным аппаратным драйверам.
.env/bin/lorawan-gateway devices

# Пример при наличии настроенного HackRF и драйвера; только RX.
.env/bin/lorawan-gateway capture --config configs/hackrf.toml --samples 8000000 --output results/capture.npz
.env/bin/lorawan-gateway decode results/capture.npz
```

Другой SDR может использовать другой драйвер Soapy или отдельный адаптер.
Поддержка точного TX, полного дуплекса и минимальная задержка задаются отдельно
в `RadioCapabilities`. Неподдерживаемая передача отклоняется явно.
[Подробный контракт и текущие ограничения](docs/sdr.md).

## Структура проекта

```text
src/lorawan_gateway/
  gateway.py, radio.py      общая логика шлюза и радиопрофили
  phy.py                   общий GNU Radio PHY
  lorawan.py, beacon.py     кодек и параметры Class B
  backends/                интерфейсы, симуляция, файл и SoapySDR
  lab/                     устройства, тестовый сервер, сценарий
  config.py, cli.py         настройки и команды
  grc/                     блоки Companion, обёртки и примеры .grc
native/codec/              Rust-адаптер lrwn и Cargo.lock
configs/                   примеры TOML
scripts/                   сборка и совместимый запуск
patches/                   исправление зависимости gr-lora_sdr
tests/                     проверки протокола, расписания, SDR и IQ
docs/                      устройство стенда и расширение
.github/workflows/         unit и GNU Radio CI
```

## Установка заново

Нужны conda/micromamba и C/C++ компилятор. Проверенное локальное окружение —
macOS ARM64. Версии основных библиотек заданы в `environment.yml`.

```sh
micromamba create -y -p "$PWD/.env" -f environment.yml
make codec phy install
make check
make demo
```

Локальный micromamba на этом компьютере: `.tools/bin/micromamba`.
Для повторения conda-пакетов macOS ARM64 используйте `conda-osx-arm64.lock`
вместо `environment.yml`, затем также выполните сборку и установку.
`make install` добавляет инструменты разработки, указанные в extra `dev`.
SoapySDR и драйверы устанавливаются отдельно в то же окружение, когда нужен RX.

`build_phy.sh` собирает закреплённую версию gr-lora_sdr с патчем границ буфера
синхронизации. После переустановки conda-пакета необходимо повторить `make phy`.
Rust-зависимости кодека закреплены в `Cargo.lock`.

В ограниченной песочнице GNU Radio может не создать кольцевые буферы; запускайте
эти команды в обычном локальном терминале.

## Проверки и сборка

```sh
make test        # весь набор, включая GNU Radio
make test-unit   # без GNU Radio, с готовым кодеком
make test-grc    # генерация и выполнение схем Companion без видимого окна
make lint        # проверки и единое оформление Python
make build       # wheel и source distribution
```

CI разделяет проверки без GNU Radio и полный радиостенд. Workflow подготовлен
для GitHub Actions; удалённый запуск пока не выполнялся. Python wheel не содержит
GNU Radio, драйверы и нативный кодек; для кодека при установке wheel задайте
`LORAWAN_CODEC` либо установите `lorawan-codec` в `PATH`.

## Границы текущей реализации

- LoRaWAN 1.0.x, EU433, BW125, CR4/5, SF7–SF12. OTAA без CFList,
  unconfirmed-данные и `PingSlotInfoReq/Ans`; полного MAC пока нет.
- Виртуальное время и идеальные часы устройств. Длительность запуска не измеряет
  пригодность к работе в реальном времени.
- Основной сценарий последователен; одновременный приём трёх каналов проверяется
  отдельно. Массовый трафик, дрейф часов, ADR и confirmed/retry ещё не моделируются.
- Тестовый сервер локальный, не полноценный ChirpStack. Ключи демонстрационные;
  состояние не сохраняется между запусками.
- Аппаратные адаптеры не прошли испытаний с физическим SDR. Точные RF-метки пакетов,
  непрерывный live RX, запланированный аппаратный TX и транспорт к LNS впереди.
- Совместимость Ebyte E32-433T20D с требуемым PHY не подтверждена.

## Лицензия

Код проекта: **GPL-3.0-or-later**, см. [LICENSE](LICENSE).
Внешние компоненты сохраняют свои лицензии, перечисленные в [THIRD_PARTY.md](THIRD_PARTY.md).
