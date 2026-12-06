#pragma once

#include <RadioLib.h>

// RadioLib exposes complete persistence buffers but no DevNonce high-water
// setter. This version-pinned adapter only advances local nonce state after
// an interrupted join; all wire encoding and cryptography remain in RadioLib.
class PersistentNode : public LoRaWANNode {
 public:
  using LoRaWANNode::LoRaWANNode;
  void restoreNonceFloor(uint16_t floor) {
    if (devNonce >= floor) return;
    devNonce = floor;
    hton<uint16_t>(&bufferNonces[RADIOLIB_LORAWAN_NONCES_DEV_NONCE], devNonce);
    getBufferNonces();
  }
};
