#pragma once

#include <RadioLib.h>

// RadioLib 7.8.1 has no built-in RU864 object. This region is data for the
// existing MAC, not another implementation of joining, crypto or scheduling.
LoRaWANBand_t makeRu864Band();
