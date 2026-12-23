use std::{
    io::{BufRead, BufReader, Write},
    process::{Child, ChildStdin, ChildStdout, Command, Stdio},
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
