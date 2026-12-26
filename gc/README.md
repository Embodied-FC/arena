# Arena GameController

Arena runs the RoboCup Humanoid Soccer League's [official GameController core](https://github.com/RoboCup-HumanoidSoccerLeague/GameController) as a subprocess. `game_controller_core/`, the six `config/*/params.yaml` files, the [LICENSE](LICENSE), and the wire protocol and UDP source files in `upstream/` are byte-for-byte from the stable tag `v7.0.0` ([commit `f15ab3f0884812f615d14bb27ebeb00b371730e6`](https://github.com/RoboCup-HumanoidSoccerLeague/GameController/commit/f15ab3f0884812f615d14bb27ebeb00b371730e6)). The wrapper, workspace manifest, build script, and lock file are maintained in Arena.

Build and test from the Arena root with Rust 1.82 or newer:

```sh
cargo build --release --locked --manifest-path gc/Cargo.toml
cargo test --release --locked --manifest-path gc/Cargo.toml
```

The executable is `gc/target/release/arena-gc` (`arena-gc.exe` on Windows, or under `CARGO_TARGET_DIR` if set). The rule configs are compiled into it. Cargo needs the locked registry dependencies on its first build. By default the program only communicates over standard input and output.

Each nonempty input line is one JSON request; each response is one flushed line. `id` is echoed, and `ok` reports success. A rejected command includes `error` plus the unchanged snapshot. Closing stdin exits the process. For example:

```jsonl
{"id":1,"op":"setup","teams":[{"id":7,"name":"Home","players":[2,11],"goalkeeper":11},{"id":42,"name":"Away","players":[5]}],"kickoff_team":42}
{"id":2,"op":"ready"}
{"id":3,"op":"set"}
{"id":4,"op":"play"}
{"id":5,"op":"tick","seconds":0.05}
{"id":6,"op":"ball_touched","team":42,"player":5}
{"id":7,"op":"snapshot"}
```

`setup` replaces the previous match on success. The first entry is home; team IDs are distinct numbers from 1 to 254 (`255` means no kicking team on the wire). Active jerseys are distinct numbers from 1 to 20 per team. Jersey numbering and team sizes may differ; an empty lineup has no goalkeeper. The lowest active jersey is the default goalkeeper. `kickoff_team` defaults to home, and `home_defends` defaults to `"left"`. `ruleset` defaults to `"small_foundation"`; select `"small_advanced"`, `"middle_foundation"`, `"middle_advanced"`, `"large_foundation"`, or `"large_advanced"` explicitly when needed. Arena can override `half_seconds` and `half_time_seconds` for shorter matches.

Only `tick` advances simulated time. The official main clock can count into additional time; `auto_finish: true` in setup instead applies the official `FinishHalf` action at zero. A first-half finish starts the break and the official core switches goal sides midway through it. `switch_half` can invoke that official transition earlier; `phase` distinguishes a first-half finish from the end of the second half. With `single_half: true`, the first finish ends the match, ignores further ticks and disables `switch_half`. `pause` and `resume` apply official StopPlay, which holds the set-play clock but can leave the main match clock running. To freeze all clocks while the local simulation is paused, stop sending `tick`.

The official state machine checks every game action. `goal` takes the scoring team and puts the opposing team in Ready for the next kickoff. `restart` takes the team awarded the restart and `kind`: `throw_in` (also `kick_in`), `goal_kick`, `corner_kick`, `direct_free_kick`, `indirect_free_kick`, or `penalty_kick`. `out` and `free_kick` are aliases for this operation. Simple restarts set `stopped` until `resume`; the simulator places the ball and reports valid play. `drop_ball` applies the official Global Game Stuck action, which enters Ready for a neutral kickoff. `ball_touched` reports a confirmed touch by `team` and optionally `player`. For an active restart in Playing, an eligible touch by the kicking team calls the official `FinishSetPlay`; other touches are no-ops. A referee can also use `finish_set_play` directly.

`penalize` takes `team`, `player`, and a `call` (alias `kind`) from the legal action inventory. `unpenalize` takes `team` and `player`. For standard timed penalties the first action starts the removal timer and a second action after zero releases the player. An explicit `force: true` skips the timer when official rules allow release; it cannot restore a player who was sent off. Motion in Set has its own automatic expiry. Arena handles physical player removal and re-entry based on the returned state.

`state` contains `phase`, `state`, `stopped`, `set_play`, `kicking_team`, `primary_seconds`, `secondary_seconds`, and `sim_seconds`. `primary_running` and `secondary_running` indicate which timers actually count down. A missing secondary timer or set play is `null`. The two `teams` report scores, the goal each defends, and per-player penalty, timer and movement availability. `actions` contains concrete request templates for legal referee operations in that snapshot; the engine checks legality again when invoked. `gc_version` and `gc_commit` identify the core in every response.

`state.robot_packet_hex` is the official 158-byte v20 `RGme` robot packet as hexadecimal. Its sequence byte (offset 5) is zero; UDP senders fill in their sequence for each transmission. `broadcast_delay: true` enables the ruleset's official robot broadcast delay. The other snapshot fields always report the true state.

After `setup`, `network` can attach the same authority directly to the match network:

```json
{"id":8,"op":"network","targets":["192.168.10.101","192.168.10.102"],"team_interfaces":{"7":"192.168.10.10","42":"192.168.10.10"}}
```

`targets` contains numeric IP addresses. The official sender uses UDP 3838 and sends a heartbeat even when no simulated time advances. Each `team_interfaces` entry maps an official team number from `setup` to a local IPv4 address. The official listener joins `239.0.0.1` on that interface and receives the team's datagrams on UDP `10000 + team`; the official rules count them and evaluate the 512-byte limit. No teammate payload is written to stdout. The official return listener also binds UDP 3939 on each named interface. `state.robot_status` records the accepted v4 `RGrt` returns by active roster entry (`team`, `player`, last `host`, `fallen`, and total `received` since setup). These reports do not give robots authority to change the referee state.

Omit `team_interfaces` for send-only operation, omit `targets` for receive-only operation, and clear both to disable the network. A successful `setup` keeps the existing network settings and clears the status reports. Clear the network before replacing the team numbers.

For an isolated Docker match, build the Linux executable in its runtime image and attach that process to the same bridges as the robots:

```sh
docker build -t efc/arena-gc:local gc
docker create -i --name arena-gc-match --network first-team-bridge efc/arena-gc:local
docker network connect second-team-bridge arena-gc-match
```

Run `docker start -ai arena-gc-match` as the attached JSON subprocess. Once it is running, use the addresses reported by `docker inspect`: the GC's address on each bridge is its team's `team_interfaces` value; the seats' addresses are its `targets`. Configure each robot to trust and return to the GC address on its own bridge. The traffic stays on the match bridges and needs no published UDP ports.

Use ordinary Docker bridges for `239.0.0.1` team multicast. In Docker Desktop verification, multicast packets reached the GC on ordinary bridges; on `--internal` bridges, subnet-directed team broadcasts worked but multicast packets did not reach the GC.
