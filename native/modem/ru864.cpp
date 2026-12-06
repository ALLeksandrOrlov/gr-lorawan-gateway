#include "ru864.h"

LoRaWANBand_t makeRu864Band() {
  // RP002 RU864 shares DR0..DR7 and the RX1 DR-offset mapping with EU868.
  // Copy those common tables, then explicitly replace region-specific data.
  LoRaWANBand_t band = EU868;
  band.bandNum = 0x80;  // Local persistence identity; never an upstream enum index.
  band.freqMin = 8640000;  // RadioLib frequency fields use units of 100 Hz.
  band.freqMax = 8700000;
  band.powerMax = 16;
  band.powerNumSteps = 7;
  band.dutyCycle = 36000;
  band.txFreqs[0] = {0, 8689000, 0, 5, 5};
  band.txFreqs[1] = {1, 8691000, 0, 5, 5};
  band.txFreqs[2] = RADIOLIB_LORAWAN_CHANNEL_NONE;
  band.rx2 = {0, 8691000, 0, 7, 0};
  for (size_t index = 8; index < RADIOLIB_LORAWAN_CHANNEL_NUM_DATARATES; ++index) {
    band.dataRates[index] = RADIOLIB_DATARATE_NONE;
    band.payloadLenMax[index] = 0;
    for (uint8_t& offset : band.rx1DrTable[index]) offset = 0x0F;
  }
  // Relay operation is outside this endpoint's interface.
  band.txWoR[0] = RADIOLIB_LORAWAN_CHANNEL_NONE;
  band.txWoR[1] = RADIOLIB_LORAWAN_CHANNEL_NONE;
  band.txAck[0] = RADIOLIB_LORAWAN_CHANNEL_NONE;
  band.txAck[1] = RADIOLIB_LORAWAN_CHANNEL_NONE;
  return band;
}
