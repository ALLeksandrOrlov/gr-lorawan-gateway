// Decoder for the project's 14-byte temperature telemetry (FPort 10).
function decodeUplink(input) {
  var b = input.bytes;
  if (input.fPort !== 10 || b.length !== 14 || b[0] !== 1 || b[1] !== 1) {
    return {errors: ["Unexpected temperature payload"]};
  }
  function u32(i) {
    return b[i] * 16777216 + b[i + 1] * 65536 + b[i + 2] * 256 + b[i + 3];
  }
  var raw = u32(6);
  if (raw >= 2147483648) raw -= 4294967296;
  return {data: {
    temperature: raw / 100,
    unit: "°C",
    sequence: u32(2),
    applied_command_id: u32(10)
  }};
}
