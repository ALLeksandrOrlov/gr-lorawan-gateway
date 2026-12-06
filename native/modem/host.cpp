// RadioLib owns LoRaWAN framing, cryptography, counters and receive scheduling.
// This adapter translates its PhysicalLayer contract into DongLoRa operations
// supplied by Python callbacks. No SX1262 register access crosses USB.
#include <RadioLib.h>
#include "persistent_node.h"
#include "ru864.h"

#include <algorithm>
#include <chrono>
#include <cmath>
#include <cstring>
#include <functional>
#include <random>
#include <thread>
#include <vector>

namespace {
enum Operation { Configure = 1, Transmit, PollTransmit, Receive, PollReceive, Stop };
using Callback = int (*)(int operation, void* data, size_t length, uint32_t argument);

struct Configuration {
  uint32_t frequency = 868900000;
  uint16_t preamble = 8;
  uint8_t sf = 7;
  uint8_t downlink = 0;
  int8_t power = 2;
};

struct Packet {
  uint8_t bytes[255]{};
  float rssi = 0;
  float snr = 0;
};

// RadioLib uses its HAL for time and IRQ polling even with a packet-level
// modem. GPIO and SPI operations have no hardware behind them on this host.
class HostHal final : public RadioLibHal {
 public:
  HostHal() : RadioLibHal(0, 1, 0, 1, 1, 0) {}
  std::function<void()> poll;
  bool txDone = false;

  void pinMode(uint32_t, uint32_t) override {}
  void digitalWrite(uint32_t, uint32_t) override {}
  uint32_t digitalRead(uint32_t) override { if (poll) poll(); return txDone; }
  void attachInterrupt(uint32_t, void (*)(), uint32_t) override {}
  void detachInterrupt(uint32_t) override {}
  void delay(RadioLibTime_t ms) override { std::this_thread::sleep_for(std::chrono::milliseconds(ms)); }
  void delayMicroseconds(RadioLibTime_t us) override {
    std::this_thread::sleep_for(std::chrono::microseconds(us));
  }
  RadioLibTime_t millis() override { return 1000 + elapsedMicroseconds() / 1000; }
  RadioLibTime_t micros() override {
    return 1000000 + elapsedMicroseconds();
  }
  long pulseIn(uint32_t, uint32_t, RadioLibTime_t) override { return 0; }
  void spiBegin() override {}
  void spiBeginTransaction() override {}
  void spiTransfer(uint8_t*, size_t length, uint8_t* input) override {
    if (input) std::memset(input, 0, length);
  }
  void spiEndTransaction() override {}
  void spiEnd() override {}
  void yield() override {
    if (poll) poll();
    std::this_thread::sleep_for(std::chrono::milliseconds(1));
  }

 private:
  std::chrono::steady_clock::time_point origin = std::chrono::steady_clock::now();
  uint64_t elapsedMicroseconds() const {
    return std::chrono::duration_cast<std::chrono::microseconds>(
        std::chrono::steady_clock::now() - origin).count();
  }
};

class DongLoRaRadio final : public PhysicalLayer {
 public:
  explicit DongLoRaRadio(Callback callback)
      : callback(callback), module(&hal, RADIOLIB_NC, 0, RADIOLIB_NC), timing(&module) {
    maxPacketLength = 255;
    freqStep = 1;
    for (unsigned index = 0; index < 10; ++index) irqMap[index] = 1UL << index;
    hal.poll = [this] { poll(); };
  }

  HostHal hal;
  Configuration config;
  bool failed = false;
  int16_t standby() override {
    mode = RADIOLIB_RADIO_MODE_STANDBY;
    return request(Stop);
  }
  int16_t sleep() override { return standby(); }
  int16_t setFrequency(float frequency) override {
    auto hz = static_cast<uint32_t>(std::lround(static_cast<double>(frequency) * 10000)) * 100;
    if (hz != 868900000 && hz != 869100000) return RADIOLIB_ERR_INVALID_FREQUENCY;
    config.frequency = hz;
    return RADIOLIB_ERR_NONE;
  }
  int16_t checkOutputPower(int8_t power, int8_t* clipped) override {
    if (clipped) *clipped = std::clamp<int>(power, -9, 2);
    return RADIOLIB_ERR_NONE;
  }
  int16_t setOutputPower(int8_t power) override {
    if (power < -9 || power > 2) return RADIOLIB_ERR_INVALID_OUTPUT_POWER;
    config.power = power;
    return RADIOLIB_ERR_NONE;
  }
  int16_t checkDataRate(DataRate_t rate, ModemType_t modem) override {
    if (modem != RADIOLIB_MODEM_LORA || rate.lora.bandwidth != 125 ||
        rate.lora.codingRate != 5 || rate.lora.spreadingFactor < 7 ||
        rate.lora.spreadingFactor > 12) return RADIOLIB_ERR_UNSUPPORTED;
    return RADIOLIB_ERR_NONE;
  }
  int16_t setDataRate(DataRate_t rate, ModemType_t modem) override {
    auto result = checkDataRate(rate, modem);
    if (!result) config.sf = rate.lora.spreadingFactor;
    return result;
  }
  int16_t setSyncWord(uint8_t* word, size_t length) override {
    return length == 1 && word[0] == 0x34 ? RADIOLIB_ERR_NONE : RADIOLIB_ERR_UNSUPPORTED;
  }
  int16_t setPreambleLength(size_t length) override {
    if (length != 8) return RADIOLIB_ERR_UNSUPPORTED;
    config.preamble = length;
    return RADIOLIB_ERR_NONE;
  }
  int16_t invertIQ(bool downlink) override {
    config.downlink = downlink;
    return RADIOLIB_ERR_NONE;
  }
  RadioLibTime_t calculateTimeOnAir(ModemType_t modem, DataRate_t rate,
                                   PacketConfig_t packet, size_t length) override {
    // Reuse upstream's pure calculation. This SX1262 object never opens SPI.
    return timing.calculateTimeOnAir(modem, rate, packet, length);
  }
  RadioLibTime_t calculateRxTimeout(RadioLibTime_t microseconds) override { return microseconds; }
  uint8_t randomByte() override { return entropy(); }
  void setPacketReceivedAction(void (*action)()) override { receivedAction = action; }
  void clearPacketReceivedAction() override { receivedAction = nullptr; }
  size_t getPacketLength(bool = true) override { return packetLength; }
  float getRSSI() override { return packet.rssi; }
  float getSNR() override { return packet.snr; }
  int16_t readData(uint8_t* output, size_t length) override {
    if (length > packetLength) return RADIOLIB_ERR_PACKET_TOO_LONG;
    std::memcpy(output, packet.bytes, length);
    return failed ? RADIOLIB_ERR_UNKNOWN : RADIOLIB_ERR_NONE;
  }
  uint32_t getIrqFlags() override { poll(); return flags; }
  int16_t clearIrqFlags(uint32_t mask) override { flags &= ~mask; return RADIOLIB_ERR_NONE; }

  int16_t stageMode(RadioModeType_t nextMode, RadioModeConfig_t* settings) override {
    if (nextMode != RADIOLIB_RADIO_MODE_TX && nextMode != RADIOLIB_RADIO_MODE_RX)
      return RADIOLIB_ERR_UNSUPPORTED;
    stagedMode = nextMode;
    if (nextMode == RADIOLIB_RADIO_MODE_TX) {
      pending.assign(settings->transmit.data, settings->transmit.data + settings->transmit.len);
    } else {
      receiveTimeoutUs = settings->receive.timeout;
    }
    return request(Configure, &config, sizeof(config));
  }
  int16_t launchMode() override {
    flags = 0;
    packetLength = 0;
    mode = stagedMode;
    if (mode == RADIOLIB_RADIO_MODE_TX) {
      hal.txDone = false;
      return request(Transmit, pending.data(), pending.size());
    }
    if (mode != RADIOLIB_RADIO_MODE_RX) return RADIOLIB_ERR_UNSUPPORTED;
    auto result = request(Receive);
    // DongLoRa exposes RX_DONE only, so absence of an event cannot distinguish
    // silence from an unfinished packet. Wait for a bounded maximum airtime.
    // This is a conservative host receive window, not hardware preamble IRQ.
    DataRate_t rate{};
    rate.lora = {config.sf, 125, 5};
    PacketConfig_t properties{};
    properties.lora = {8, false, false, config.sf >= 11};
    auto maximumAirtime = timing.calculateTimeOnAir(RADIOLIB_MODEM_LORA, rate, properties, 255);
    receiveStarted = hal.micros();
    receiveBudget = receiveTimeoutUs + maximumAirtime;
    return result;
  }
  int16_t finishTransmit() override {
    mode = RADIOLIB_RADIO_MODE_STANDBY;
    return failed ? RADIOLIB_ERR_TX_TIMEOUT : RADIOLIB_ERR_NONE;
  }

 private:
  Callback callback;
  Module module;
  SX1262 timing;
  std::random_device entropy;
  RadioModeType_t mode = RADIOLIB_RADIO_MODE_STANDBY;
  std::vector<uint8_t> pending;
  Packet packet;
  size_t packetLength = 0;
  uint32_t flags = 0;
  RadioLibTime_t receiveTimeoutUs = 0;
  RadioLibTime_t receiveStarted = 0;
  RadioLibTime_t receiveBudget = 0;
  void (*receivedAction)() = nullptr;

  Module* getMod() override { return &module; }
  int16_t request(Operation operation, void* data = nullptr, size_t length = 0) {
    if (callback(operation, data, length, 0) < 0) {
      failed = true;
      return RADIOLIB_ERR_UNKNOWN;
    }
    return RADIOLIB_ERR_NONE;
  }
  void poll() {
    if (mode == RADIOLIB_RADIO_MODE_TX && !hal.txDone) {
      int result = callback(PollTransmit, nullptr, 0, 0);
      if (result < 0) failed = true;
      hal.txDone = result != 0;
    }
    if (mode != RADIOLIB_RADIO_MODE_RX || flags) return;
    int length = callback(PollReceive, &packet, sizeof(packet), 0);
    if (length < 0) failed = true;
    if (length > 0) {
      packetLength = length;
      flags = 1UL << RADIOLIB_IRQ_RX_DONE;
      if (receivedAction) receivedAction();
    } else if (failed || static_cast<RadioLibTime_t>(hal.micros() - receiveStarted) >= receiveBudget) {
      flags = 1UL << RADIOLIB_IRQ_TIMEOUT;
    }
  }
};

struct HostNode {
  explicit HostNode(Callback callback) : radio(callback), band(makeRu864Band()), node(&radio, &band) {
    // TX_DONE and RX_START traverse UART. The host sees TX completion after
    // the physical IRQ, and opening RX needs another command round trip.
    // RadioLib's public padding parameter covers that additional uncertainty.
    node.scanGuard = 100;
  }
  DongLoRaRadio radio;
  LoRaWANBand_t band;
  PersistentNode node;
};

// RadioLib 7.8.1 has process-global receive/AES state. Run one endpoint per
// process, retaining independent state and timing for concurrently used boards.
bool owned = false;
}  // namespace

extern "C" {
struct Exchange {
  uint32_t counter;
  uint32_t downCounter;
  float frequency;
  uint16_t downLength;
  uint8_t datarate;
  uint8_t downPort;
  uint8_t downBytes[255];
};

void* lw_create(Callback callback, uint64_t joinEui, uint64_t devEui, uint8_t* key) {
  if (owned || !callback || !key) return nullptr;
  auto* host = new HostNode(callback);
  host->node.beginOTAA(joinEui, devEui, nullptr, key);
  host->node.setADR(false);
  host->node.setDutyCycle(true);
  host->node.setDatarate(5);
  host->node.setTxPower(2);
  owned = true;
  return host;
}
void lw_destroy(HostNode* host) { delete host; owned = false; }
size_t lw_nonces_size() { return RADIOLIB_LORAWAN_NONCES_BUF_SIZE; }
size_t lw_session_size() { return RADIOLIB_LORAWAN_SESSION_BUF_SIZE; }
int lw_load(HostNode* host, uint8_t* nonces, uint8_t* session) {
  auto result = host->node.setBufferNonces(nonces);
  if (result || !session) return result;
  result = host->node.setBufferSession(session);
  if (result) return result;
  result = host->node.activateOTAA();
  host->node.setTxPower(2);
  return result;
}
void lw_save(HostNode* host, uint8_t* nonces, uint8_t* session) {
  std::memcpy(nonces, host->node.getBufferNonces(), lw_nonces_size());
  std::memcpy(session, host->node.getBufferSession(), lw_session_size());
}
int lw_join(HostNode* host, uint16_t nonceFloor) {
  host->node.clearSession();
  host->node.restoreNonceFloor(nonceFloor);
  host->node.setDatarate(5);
  host->node.setTxPower(2);
  return host->node.activateOTAA();
}
uint32_t lw_address(HostNode* host) { return host->node.getDevAddr(); }
uint32_t lw_wait(HostNode* host) { return host->node.timeUntilUplink(); }
int lw_exchange(HostNode* host, uint8_t* payload, size_t length, uint8_t port, Exchange* exchange) {
  LoRaWANEvent_t up{}, down{};
  size_t downLength = sizeof(exchange->downBytes);
  auto result = host->node.sendReceive(payload, length, port, exchange->downBytes,
                                       &downLength, false, &up, &down);
  // In 7.8.1 eventUp.fCnt already names the NEXT frame. The public getter
  // explicitly returns the last transmitted frame counter.
  exchange->counter = host->node.getFCntUp();
  exchange->frequency = up.freq;
  exchange->datarate = up.datarate;
  exchange->downCounter = down.fCnt;
  exchange->downPort = down.fPort;
  exchange->downLength = result > 0 ? downLength : 0;
  return result;
}
}
