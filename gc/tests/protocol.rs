use std::{
    io::{BufRead, BufReader, Write},
    net::{Ipv4Addr, SocketAddrV4, UdpSocket},
    process::{Child, ChildStdin, ChildStdout, Command, Stdio},
    thread,
    time::{Duration, Instant},
};

use serde_json::{json, Value};

struct Wire {
    process: Child,
    input: ChildStdin,
    output: BufReader<ChildStdout>,
    next_id: u64,
}

impl Wire {
    fn open() -> Self {
        let mut process = Command::new(env!("CARGO_BIN_EXE_arena-gc"))
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .spawn()
            .unwrap();
        let input = process.stdin.take().unwrap();
        let output = BufReader::new(process.stdout.take().unwrap());
        Self {
            process,
            input,
            output,
            next_id: 0,
        }
    }

    fn request(&mut self, mut message: Value) -> Value {
        self.next_id += 1;
        message["id"] = self.next_id.into();
        writeln!(self.input, "{message}").unwrap();
        let mut line = String::new();
        self.output.read_line(&mut line).unwrap();
        let reply: Value = serde_json::from_str(&line).unwrap();
        assert_eq!(reply["id"], self.next_id);
        reply
    }

    fn ok(&mut self, message: Value) -> Value {
        let reply = self.request(message.clone());
        assert_eq!(reply["ok"], true, "{message} => {reply}");
        reply
    }

    fn op(&mut self, op: &str) -> Value {
        self.ok(json!({ "op": op }))
    }

    fn tick(&mut self, seconds: f64) -> Value {
        self.ok(json!({ "op": "tick", "seconds": seconds }))
    }
}

impl Drop for Wire {
    fn drop(&mut self) {
        let _ = self.process.kill();
        let _ = self.process.wait();
    }
}

fn setup() -> Value {
    json!({
        "op": "setup",
        "teams": [
            {"id": 7, "name": "Orange", "players": [11, 2], "goalkeeper": 11},
            {"id": 42, "name": "Green", "players": [5]}
        ],
        "kickoff_team": 42,
        "home_defends": "right"
    })
}

#[test]
fn udp_sends_native_state_and_directly_counts_team_multicast() {
    let receiver = UdpSocket::bind((Ipv4Addr::LOCALHOST, 3838)).unwrap();
    receiver
        .set_read_timeout(Some(Duration::from_secs(2)))
        .unwrap();
    let team_sender = socket2::Socket::new(
        socket2::Domain::IPV4,
        socket2::Type::DGRAM,
        Some(socket2::Protocol::UDP),
    )
    .unwrap();
    team_sender
        .set_multicast_if_v4(&Ipv4Addr::LOCALHOST)
        .unwrap();
    team_sender.set_multicast_loop_v4(true).unwrap();
    let team_destination =
        |team: u16| SocketAddrV4::new(Ipv4Addr::new(239, 0, 0, 1), 10000 + team).into();

    let mut wire = Wire::open();
    let initial = wire.ok(setup());
    let initial_budget = initial["state"]["teams"][0]["message_budget"]
        .as_u64()
        .unwrap();
    wire.ok(json!({
        "op": "network",
        "targets": ["127.0.0.1"],
        "team_interfaces": {"7": "127.0.0.1", "42": "127.0.0.1"},
    }));
    let mut buffer = [0; 256];
    let length = receiver.recv(&mut buffer).unwrap();
    assert_eq!(length, 158);
    assert_eq!(&buffer[..6], b"RGme\x14\0");
    let snapshot_packet = initial["state"]["robot_packet_hex"].as_str().unwrap();
    for (byte, offset) in buffer[..length]
        .iter()
        .zip((0..snapshot_packet.len()).step_by(2))
    {
        assert_eq!(
            *byte,
            u8::from_str_radix(&snapshot_packet[offset..offset + 2], 16).unwrap()
        );
    }

    wire.op("ready");
    team_sender
        .send_to(&[0xA5; 512], &team_destination(7))
        .unwrap();
    team_sender
        .send_to(&[0x5A; 513], &team_destination(42))
        .unwrap();
    let mut status = [0; 32];
    status[..8].copy_from_slice(b"RGrt\x04\x02\x07\x01");
    status[20..24].copy_from_slice(&(-1.0_f32).to_le_bytes());
    let return_address = SocketAddrV4::new(Ipv4Addr::LOCALHOST, 3939);
    receiver.send_to(&status, return_address).unwrap();
    status[5] = 1; // A valid jersey that is absent from team 7's active lineup.
    receiver.send_to(&status, return_address).unwrap();
    let end = Instant::now() + Duration::from_secs(2);
    loop {
        let state = wire.op("snapshot");
        let teams = &state["state"]["teams"];
        let status = &state["state"]["robot_status"];
        if teams[0]["message_budget"] == initial_budget - 1
            && teams[1]["illegal_communication"] == true
            && !status.as_array().unwrap().is_empty()
        {
            assert_eq!(teams[0]["illegal_communication"], false);
            assert_eq!(teams[1]["message_budget"], initial_budget - 1);
            assert_eq!(
                status,
                &json!([{"team": 7, "player": 2, "host": "127.0.0.1", "fallen": true, "received": 1}])
            );
            break;
        }
        assert!(Instant::now() < end, "official team state: {teams}");
        thread::sleep(Duration::from_millis(10));
    }
    let length = receiver.recv(&mut buffer).unwrap();
    assert_eq!(length, 158);
    assert_eq!(&buffer[..6], b"RGme\x14\x01");

    // A new match resets status, but keeps its live routes and can bind 3939 again.
    assert_eq!(wire.ok(setup())["state"]["robot_status"], json!([]));
}

#[test]
fn referee_timeout_replays_an_awarded_kickoff_and_allows_compact_replies() {
    let mut wire = Wire::open();
    let mut options = setup();
    options["include_actions"] = json!(false);
    let reply = wire.ok(options);
    assert_eq!(reply["actions"], json!([]));
    assert_eq!(reply["state"]["kicking_team"], 42);

    wire.op("ready");
    wire.op("set");
    wire.op("play");
    wire.tick(1.25);
    wire.op("pause");
    let stopped = wire.op("referee_timeout");
    assert_eq!(stopped["state"]["state"], "timeout");
    assert_eq!(stopped["state"]["kicking_team"], 42);
    let ready = wire.op("ready");
    assert_eq!(ready["state"]["state"], "ready");
    assert_eq!(ready["state"]["primary_seconds"], 598.75);
    wire.op("set");
    wire.op("play");
    let resume = wire.op("resume");
    assert_eq!(resume["state"]["set_play"], "kickoff");
    assert_eq!(resume["state"]["kicking_team"], 42);
    assert!(!resume["actions"].as_array().unwrap().is_empty());
}

#[test]
fn legal_commands_follow_official_states_clocks_and_restarts() {
    let mut wire = Wire::open();
    let reply = wire.ok(setup());
    assert_eq!(
        reply["gc_commit"],
        "f15ab3f0884812f615d14bb27ebeb00b371730e6"
    );
    assert_eq!(reply["state"]["teams"][0]["goalkeeper"], 11);
    assert_eq!(reply["state"]["teams"][0]["defends"], "right");
    assert_eq!(reply["state"]["kicking_team"], 42);
    let actions = reply["actions"].as_array().unwrap();
    assert!(actions.contains(&json!({"op": "ready"})));
    assert!(!actions.contains(&json!({"op": "play"})));
    let rejected = wire.request(json!({"op": "play"}));
    assert_eq!(rejected["ok"], false);
    assert_eq!(rejected["state"], reply["state"]);
    assert_eq!(wire.tick(70.0)["state"]["primary_seconds"], 600.0);

    assert_eq!(wire.op("ready")["state"]["state"], "ready");
    assert_eq!(wire.tick(44.5)["state"]["secondary_seconds"], 0.5);
    assert_eq!(wire.tick(0.5)["state"]["state"], "set");
    assert_eq!(wire.op("play")["state"]["set_play"], "kickoff");
    assert_eq!(wire.tick(1.125)["state"]["primary_seconds"], 598.875);
    assert_eq!(wire.op("snapshot")["state"]["primary_seconds"], 598.875);
    assert_eq!(
        wire.ok(json!({"op": "ball_touched", "team": 7, "player": 2}))["state"]["set_play"],
        "kickoff"
    );
    assert!(
        wire.ok(json!({"op": "ball_touched", "team": 42, "player": 5}))["state"]["set_play"]
            .is_null()
    );

    let out = wire.ok(json!({"op": "out", "team": 7, "kind": "kick_in"}));
    assert_eq!(out["state"]["set_play"], "throw_in");
    assert_eq!(out["state"]["stopped"], true);
    let stopped = wire.tick(2.0);
    assert_eq!(stopped["state"]["primary_seconds"], 596.875);
    assert_eq!(stopped["state"]["secondary_seconds"], 45.0);
    wire.op("resume");
    assert!(wire.tick(45.0)["state"]["set_play"].is_null());
    let goal = wire.ok(json!({"op": "goal", "team": 7}));
    assert_eq!(goal["state"]["teams"][0]["score"], 1);
    assert_eq!(goal["state"]["state"], "ready");
    assert_eq!(goal["state"]["kicking_team"], 42);
}

#[test]
fn official_penalty_timers_and_sent_off_players() {
    let mut wire = Wire::open();
    wire.ok(setup());
    wire.op("ready");
    wire.op("set");
    let penalty =
        wire.ok(json!({"op": "penalize", "team": 7, "player": 2, "call": "motion_in_set"}));
    assert_eq!(
        penalty["state"]["teams"][0]["players"][0]["penalty_seconds"],
        15.0
    );
    assert_eq!(
        penalty["state"]["teams"][0]["players"][0]["penalty"],
        "motion_in_set"
    );
    wire.op("play");
    assert!(wire.tick(15.0)["state"]["teams"][0]["players"][0]["penalty"].is_null());

    let penalty =
        wire.ok(json!({"op": "penalize", "team": 7, "player": 2, "kind": "leaving_the_field"}));
    assert_eq!(penalty["state"]["teams"][0]["players"][0]["can_act"], false);
    assert!(penalty["state"]["teams"][0]["players"][0]["penalty_seconds"].is_null());
    let timer = wire.ok(json!({"op": "unpenalize", "team": 7, "player": 2}));
    assert_eq!(
        timer["state"]["teams"][0]["players"][0]["penalty_seconds"],
        45.0
    );
    wire.tick(45.0);
    let released = wire.ok(json!({"op": "unpenalize", "team": 7, "player": 2}));
    assert_eq!(released["state"]["teams"][0]["players"][0]["can_act"], true);

    wire.ok(json!({"op": "penalize", "team": 7, "player": 2, "call": "send_off"}));
    wire.op("finish");
    let second = wire.op("switch_half");
    assert_eq!(
        second["state"]["teams"][0]["players"][0]["penalty"],
        "sent_off"
    );
    assert_eq!(
        wire.request(json!({"op": "unpenalize", "team": 7, "player": 2, "force": true}))["ok"],
        false
    );
}

#[test]
fn optional_deadline_finishes_each_half_at_exact_simulation_time() {
    let mut wire = Wire::open();
    let mut options = setup();
    options["half_seconds"] = json!(2.0);
    options["half_time_seconds"] = json!(4.0);
    options["auto_finish"] = json!(true);
    wire.ok(options);
    wire.op("ready");
    wire.op("set");
    wire.op("play");
    let break_state = wire.tick(3.0);
    assert_eq!(break_state["state"]["phase"], "first_half");
    assert_eq!(break_state["state"]["state"], "finished");
    assert_eq!(break_state["state"]["primary_seconds"], 0.0);
    assert_eq!(break_state["state"]["secondary_seconds"], 3.0);
    let initial = wire.tick(1.0);
    assert_eq!(initial["state"]["phase"], "second_half");
    assert_eq!(initial["state"]["state"], "initial");
    assert_eq!(initial["state"]["teams"][0]["defends"], "left");
    assert_eq!(initial["state"]["kicking_team"], 7);
    wire.op("ready");
    wire.op("set");
    wire.op("play");
    let end = wire.tick(2.0);
    assert_eq!(end["state"]["phase"], "second_half");
    assert_eq!(end["state"]["state"], "finished");
    assert_eq!(end["state"]["primary_seconds"], 0.0);
    assert_eq!(end["state"]["sim_seconds"], 6.0);
}

#[test]
fn one_half_match_can_restart_neutrally_with_an_empty_lineup() {
    let mut wire = Wire::open();
    let mut options = setup();
    options["teams"][1]["players"] = json!([]);
    options["half_seconds"] = json!(2.0);
    options["half_time_seconds"] = json!(4.0);
    options["auto_finish"] = json!(true);
    options["single_half"] = json!(true);
    let initial = wire.ok(options);
    assert_eq!(initial["state"]["teams"][1]["players"], json!([]));
    assert!(initial["state"]["teams"][1]["goalkeeper"].is_null());
    assert_eq!(wire.request(json!({"op": "drop_ball"}))["ok"], false);

    wire.op("ready");
    wire.op("set");
    let playing = wire.op("play");
    assert!(playing["actions"]
        .as_array()
        .unwrap()
        .contains(&json!({"op": "drop_ball"})));
    let neutral = wire.op("drop_ball");
    assert_eq!(neutral["state"]["state"], "ready");
    assert_eq!(neutral["state"]["set_play"], "kickoff");
    assert!(neutral["state"]["kicking_team"].is_null());
    wire.op("set");
    let resumed = wire.op("play");
    assert_eq!(resumed["state"]["state"], "playing");
    assert!(resumed["state"]["set_play"].is_null());

    let end = wire.tick(16.0);
    assert_eq!(end["state"]["state"], "finished");
    assert_eq!(end["state"]["phase"], "first_half");
    assert_eq!(end["state"]["primary_seconds"], 0.0);
    assert_eq!(end["state"]["sim_seconds"], 2.0);
    assert!(end["state"]["secondary_seconds"].is_null());
    assert_eq!(end["state"]["secondary_running"], false);
    assert!(!end["actions"]
        .as_array()
        .unwrap()
        .contains(&json!({"op": "switch_half"})));
    let rejected = wire.request(json!({"op": "switch_half"}));
    assert_eq!(rejected["ok"], false);
    assert_eq!(rejected["state"], end["state"]);
    assert_eq!(wire.tick(4.0)["state"], end["state"]);
}

fn robot_packet(reply: &Value) -> Vec<u8> {
    let hex = reply["state"]["robot_packet_hex"].as_str().unwrap();
    hex.as_bytes()
        .chunks_exact(2)
        .map(|pair| u8::from_str_radix(std::str::from_utf8(pair).unwrap(), 16).unwrap())
        .collect()
}

#[test]
fn robot_packet_keeps_official_v20_layout_and_jersey_slots() {
    let mut wire = Wire::open();
    let mut options = setup();
    options["ruleset"] = json!("middle_advanced");
    let initial = robot_packet(&wire.ok(options));
    assert_eq!(initial.len(), 158);
    assert_eq!(&initial[0..8], b"RGme\x14\x00\x02\x01");
    assert_eq!(&initial[8..18], &[0, 0, 0, 0, 1, 42, 88, 2, 0, 0]);
    // The away team defends the left goal, so it is serialized first.
    assert_eq!(&initial[18..28], &[42, 1, 5, 5, 0, 0, 0, 0, 224, 46]);
    assert_eq!(&initial[28..31], &[13, 0, 0]); // Away jersey 1 is a substitute.
    assert_eq!(&initial[40..43], &[0, 0, 0]); // Away jersey 5 is playing.
    assert_eq!(&initial[88..98], &[7, 0, 2, 11, 0, 0, 0, 0, 224, 46]);
    assert_eq!(&initial[128..131], &[0, 0, 0]); // Home jersey 11 is playing.

    wire.op("ready");
    wire.op("set");
    let penalty =
        wire.ok(json!({"op": "penalize", "team": 7, "player": 2, "call": "motion_in_set"}));
    assert_eq!(&robot_packet(&penalty)[101..104], &[2, 15, 0]);
    wire.op("play");
    let playing = robot_packet(&wire.tick(1.125));
    assert_eq!(playing[10], 3);
    assert_eq!(i16::from_le_bytes(playing[14..16].try_into().unwrap()), 599);
    let neutral = robot_packet(&wire.op("drop_ball"));
    assert_eq!(neutral[13], 255); // KICKING_TEAM_NONE
}

#[test]
fn opted_in_broadcast_delay_uses_the_official_robot_view() {
    let mut wire = Wire::open();
    let mut options = setup();
    options["broadcast_delay"] = json!(true);
    wire.ok(options);
    wire.op("ready");
    wire.op("set");
    let playing = wire.op("play");
    assert_eq!(playing["state"]["state"], "playing");
    assert_eq!(robot_packet(&playing)[10], 2);
    assert_eq!(robot_packet(&wire.tick(9.999))[10], 2);
    assert_eq!(robot_packet(&wire.tick(0.001))[10], 3);
}
