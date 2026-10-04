# Выбор готовых компонентов

Проверено 4 октября 2026 года. Критерий выбора: один и тот же GNU Radio-радиотракт
должен работать с виртуальным IQ-каналом и впоследствии с разными SDR, включая HackRF; в стенде нужны A/B/C.

| Проект | Что он решает | Решение |
|---|---|---|
| [tapparelj/gr-lora_sdr](https://github.com/tapparelj/gr-lora_sdr) | Полный TX/RX LoRa, GNU Radio 3.10, параметры PHY | Использован; локально проверены бинарные кадры, SF7–12, downlink и beacon |
| [rpp0/gr-lora](https://github.com/rpp0/gr-lora) | В основном LoRa RX; в README указаны ограничения CRC и параллельных каналов | Для двустороннего стенда предпочли gr-lora_sdr |
| [ChirpStack lrwn](https://github.com/chirpstack/chirpstack/tree/v4.19.2/lrwn) | Разбор/сборка LoRaWAN, MIC, шифрование, ключи | Использован через небольшой локальный Rust-адаптер |
| [brocaar/lorawan](https://github.com/brocaar/lorawan) | Предшествующая Go-библиотека LoRaWAN | Архивирована, README направляет к lrwn; новую зависимость на неё не добавляем |
| [LoRaMac-node](https://github.com/Lora-net/LoRaMac-node) | Полный эталонный MAC конечного устройства A/B/C | Подходит для будущей проверки соответствия; готового компьютерного GNU Radio-порта в перечисленных upstream-платформах нет. Потребуется реализация Radio/Timer/RTC/NVM/board API |
| [emanuele-dedonatis/lorawan-simulator](https://github.com/emanuele-dedonatis/lorawan-simulator) | Симуляция устройств/шлюзов через сетевой протокол | На проверенном README B/C находятся в Coming Soon; не проверяет нашу демодуляцию IQ |
| [MatthijsReyers/lora-simulator](https://github.com/MatthijsReyers/lora-simulator) | Событийный симулятор, модели радиоканала, запуск C-прошивок | Интересен для большой сети, но готового адаптера к нашему GNU Radio PHY не обнаружено; сейчас не включён |
| [ChirpStack](https://www.chirpstack.io/docs/architecture.html) | Полноценный сетевой сервер | Целевой сервер для интеграционных проверок; пока не развёрнут |

Найденные компоненты не образуют готовый проверенный комплект «GNU Radio-шлюз +
виртуальные A/B/C + HackRF». Поэтому собственная часть проекта — соединение готового
PHY и кодека, интерфейс бэкенда, планирование шлюза и ограниченные сценарные модели.
Не предполагается превращать локальный `NetworkServer` в собственный промышленный LNS.

## Проверенный дефект зависимости

Версия gr-lora_sdr: `fbbf6ea6684d00363096929c7ef015cabcfaeb6d`.
После выделения каналов из общего IQ-потока синхронизатор соседнего канала может
ошибочно распознать преамбулу. При этом вычисленный `start_off` выходит за границы
`net_id_samp`. В исходном `frame_sync_impl.cc`, строка 699, отрицательный индекс
приводится к unsigned при сложении с `i * m_os_factor`, что вызывает SIGSEGV.

Ошибка локализована отладчиком на реальном воспроизводимом JoinRequest.
Патч проверяет весь диапазон индексов перед чтением и возвращает синхронизатор в
состояние поиска при недопустимом смещении. Публичный API и алгоритм обработки
допустимых кадров не меняются. Сценарий OTAA с банком 3 × 6 приёмников и тест
трёх одновременных каналов покрывают этот случай. Патч локальный, upstream не отправлялся.

## Источники параметров

- [LoRaWAN L2 1.0.4](https://lora-alliance.org/wp-content/uploads/2021/11/LoRaWAN-Link-Layer-Specification-v1.0.4.pdf): окна, Class B, маяки, ping randomization, эталонный CRC.
- [Semtech RegionEU433](https://github.com/Lora-net/LoRaMac-node/blob/master/src/mac/region/RegionEU433.h): частоты, SF маяка и ping-slot.
- [HackRF sample rates](https://hackrf.readthedocs.io/en/stable/sampling_rate.html): для аппаратного этапа разумно принимать от 8 Msps и понижать частоту дискретизации до входа общего шлюза.

## Доступ к SDR

Добавлен опциональный RX-адаптер через [SoapySDR](https://github.com/pothosware/SoapySDR/wiki/PythonSupport) и источник записей из файла. Драйвер выбирается конфигурацией; внешний пакет может зарегистрировать свой источник через entry point. Это интерфейс захвата IQ, а не готовая реализация аппаратного LoRaWAN TX. Контракты и состояние испытаний описаны в [SDR-архитектуре](sdr.md).
