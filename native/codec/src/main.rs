//! Thin JSON/stdin adapter; all LoRaWAN serialization and cryptography is lrwn.
use anyhow::{Result, anyhow, ensure};
use lrwn::*;
use serde_json::{Value, json};
use std::{
    io::{self, Read},
    str::FromStr,
};

fn number(v: &Value, key: &str) -> Result<u64> {
    v[key].as_u64().ok_or_else(|| anyhow!("invalid {key}"))
}
fn bytes(v: &Value, key: &str) -> Result<Vec<u8>> {
    Ok(hex::decode(
        v[key].as_str().ok_or_else(|| anyhow!("invalid {key}"))?,
    )?)
}
fn key(v: &Value, name: &str) -> Result<AES128Key> {
    Ok(AES128Key::from_str(
        v[name].as_str().ok_or_else(|| anyhow!("missing key"))?,
    )?)
}
fn eui(v: u64) -> EUI64 {
    EUI64::from_be_bytes(v.to_be_bytes())
}
fn addr(v: &Value) -> Result<DevAddr> {
    Ok(DevAddr::from_be_bytes(
        u32::try_from(number(v, "address")?)?.to_be_bytes(),
    ))
}
fn phy(kind: FType, payload: Payload) -> PhyPayload {
    PhyPayload {
        mhdr: MHDR {
            f_type: kind,
            major: Major::LoRaWANR1,
        },
        payload,
        mic: None,
    }
}
fn session(v: &Value, nonce: u32, netid: NetID, address: DevAddr) -> Result<Value> {
    let k = key(v, "key")?;
    let dn = u16::try_from(number(v, "dev_nonce")?)?;
    let nwk = keys::get_f_nwk_s_int_key(false, &k, &netid, &eui(0), nonce, dn)?;
    let app = keys::get_app_s_key(false, &k, &netid, &eui(0), nonce, dn)?;
    Ok(json!({"address": u32::from_be_bytes(address.to_be_bytes()),
              "nwk_skey": nwk.to_string(), "app_skey": app.to_string(), "nonce": nonce}))
}
fn run(v: Value) -> Result<Value> {
    match v["op"].as_str().unwrap_or("") {
        "derive" => {
            let net = u32::try_from(number(&v, "net_id")?)?;
            ensure!(net < 1 << 24, "invalid NetID");
            session(
                &v,
                u32::try_from(number(&v, "app_nonce")?)?,
                NetID::from_be_bytes(net.to_be_bytes()[1..].try_into()?),
                addr(&v)?,
            )
        }
        "join_request" => {
            let mut p = phy(
                FType::JoinRequest,
                Payload::JoinRequest(JoinRequestPayload {
                    join_eui: eui(number(&v, "app_eui")?),
                    dev_eui: eui(number(&v, "dev_eui")?),
                    dev_nonce: u16::try_from(number(&v, "dev_nonce")?)?,
                }),
            );
            p.set_join_request_mic(&key(&v, "key")?)?;
            Ok(json!({"packet": hex::encode(p.to_vec()?)}))
        }
        "read_join_request" => {
            let p = PhyPayload::from_slice(&bytes(&v, "packet")?)?;
            ensure!(
                p.validate_join_request_mic(&key(&v, "key")?)?,
                "Invalid MIC"
            );
            if let Payload::JoinRequest(j) = p.payload {
                Ok(
                    json!({"app_eui": u64::from_be_bytes(j.join_eui.to_be_bytes()),
                          "dev_eui": u64::from_be_bytes(j.dev_eui.to_be_bytes()), "dev_nonce": j.dev_nonce}),
                )
            } else {
                Err(anyhow!("not JoinRequest"))
            }
        }
        "join_accept" => {
            let net = u32::try_from(number(&v, "net_id")?)?;
            let nonce = u32::try_from(number(&v, "app_nonce")?)?;
            ensure!(net < 1 << 24 && nonce < 1 << 24, "invalid nonce or NetID");
            let receive_delay = u8::try_from(number(&v, "receive_delay")?)?;
            ensure!((1..=15).contains(&receive_delay), "invalid receive delay");
            let mut p = phy(
                FType::JoinAccept,
                Payload::JoinAccept(JoinAcceptPayload {
                    join_nonce: nonce,
                    home_netid: NetID::from_be_bytes(net.to_be_bytes()[1..].try_into()?),
                    devaddr: addr(&v)?,
                    dl_settings: DLSettings {
                        opt_neg: false,
                        rx2_dr: 0,
                        rx1_dr_offset: 0,
                    },
                    rx_delay: receive_delay,
                    cflist: None,
                }),
            );
            let k = key(&v, "key")?;
            p.set_join_accept_mic(JoinType::Join, &eui(0), 0, &k)?;
            p.encrypt_join_accept_payload(&k)?;
            Ok(json!({"packet": hex::encode(p.to_vec()?)}))
        }
        "read_join_accept" => {
            let raw = bytes(&v, "packet")?;
            ensure!(
                raw.len() == 17 && raw[0] == 0x20,
                "expected JoinAccept without CFList"
            );
            let mut p = PhyPayload::from_slice(&raw)?;
            let k = key(&v, "key")?;
            p.decrypt_join_accept_payload(&k)?;
            ensure!(
                p.validate_join_accept_mic(JoinType::Join, &eui(0), 0, &k)?,
                "Invalid MIC"
            );
            if let Payload::JoinAccept(j) = p.payload {
                ensure!(
                    !j.dl_settings.opt_neg
                        && j.dl_settings.rx2_dr == 0
                        && j.dl_settings.rx1_dr_offset == 0
                        && j.rx_delay <= 15,
                    "unsupported receive settings"
                );
                let mut result = session(&v, j.join_nonce, j.home_netid, j.devaddr)?;
                // LoRaWAN encodes the default one-second delay as either 0 or 1.
                result["receive_delay"] = json!(j.rx_delay.max(1));
                Ok(result)
            } else {
                Err(anyhow!("not JoinAccept"))
            }
        }
        "data_frame" => {
            let down = v["downlink"].as_bool().unwrap_or(false);
            let port = v["port"].as_u64().map(u8::try_from).transpose()?;
            let options = bytes(&v, "options")?;
            let payload = bytes(&v, "payload")?;
            ensure!(
                options.len() <= 15 && (port.is_some() || payload.is_empty()),
                "invalid FOpts/FPort"
            );
            let mut p = phy(
                if down {
                    FType::UnconfirmedDataDown
                } else {
                    FType::UnconfirmedDataUp
                },
                Payload::MACPayload(MACPayload {
                    fhdr: FHDR {
                        devaddr: addr(&v)?,
                        f_cnt: u32::try_from(number(&v, "counter")?)?,
                        f_ctrl: FCtrl {
                            class_b: v["class_b"].as_bool().unwrap_or(false) && !down,
                            ..Default::default()
                        },
                        f_opts: MACCommandSet::from_slice(&options),
                    },
                    f_port: port,
                    frm_payload: port.map(|_| FRMPayload::Raw(payload)),
                }),
            );
            p.encrypt_frm_payload(&key(&v, "app_skey")?)?;
            let nwk = key(&v, "nwk_skey")?;
            if down {
                p.set_downlink_data_mic(MACVersion::LoRaWAN1_0, 0, &nwk)?;
            } else {
                p.set_uplink_data_mic(MACVersion::LoRaWAN1_0, 0, 0, 0, &nwk, &nwk)?;
            }
            let raw = p.to_vec()?;
            ensure!(raw.len() <= 255, "frame too large");
            Ok(json!({"packet": hex::encode(raw)}))
        }
        "read_data" => {
            let down = v["downlink"].as_bool().unwrap_or(false);
            let raw = bytes(&v, "packet")?;
            ensure!(
                raw.len() >= 12 && raw[0] == if down { 0x60 } else { 0x40 },
                "unsupported frame type"
            );
            ensure!(
                raw[5] & 0xe0 == 0 && (!down || raw[5] & 0x10 == 0),
                "unsupported FCtrl"
            );
            let mut p = PhyPayload::from_slice(&raw)?;
            let last = v["last_counter"]
                .as_i64()
                .ok_or_else(|| anyhow!("missing counter"))?;
            let counter;
            if let Payload::MACPayload(m) = &mut p.payload {
                ensure!(m.fhdr.devaddr == addr(&v)?, "Wrong DevAddr");
                let mut c = (last.max(0) & !0xffff) | i64::from(m.fhdr.f_cnt);
                if c <= last && last - c > 32768 {
                    c += 65536;
                }
                ensure!(
                    c > last && c - last <= 16384 && c <= 0xffffffff,
                    "Replayed or out-of-range frame counter"
                );
                counter = c as u32;
                m.fhdr.f_cnt = counter;
                ensure!(
                    m.f_port.is_none_or(|p| (1..=223).contains(&p)),
                    "unsupported FPort"
                );
            } else {
                return Err(anyhow!("not data"));
            }
            let nwk = key(&v, "nwk_skey")?;
            let valid = if down {
                p.validate_downlink_data_mic(MACVersion::LoRaWAN1_0, 0, &nwk)?
            } else {
                p.validate_uplink_data_mic(MACVersion::LoRaWAN1_0, 0, 0, 0, &nwk, &nwk)?
            };
            ensure!(valid, "Invalid MIC");
            p.decrypt_frm_payload(&key(&v, "app_skey")?)?;
            if let Payload::MACPayload(m) = p.payload {
                Ok(json!({"counter": counter, "port": m.f_port,
                    "payload": hex::encode(m.frm_payload.map(|p| p.to_vec()).transpose()?.unwrap_or_default()),
                    "options": hex::encode(m.fhdr.f_opts.to_vec()?),
                    "class_b": m.fhdr.f_ctrl.class_b && !down}))
            } else {
                unreachable!()
            }
        }
        _ => Err(anyhow!("unknown operation")),
    }
}
fn main() {
    let result = (|| -> Result<Value> {
        let mut input = String::new();
        io::stdin().read_to_string(&mut input)?;
        run(serde_json::from_str(&input)?)
    })();
    match result {
        Ok(v) => println!("{v}"),
        Err(e) => {
            println!("{}", json!({"error": e.to_string()}));
            std::process::exit(1);
        }
    }
}
