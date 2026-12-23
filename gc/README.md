# Arena GameController

Arena runs the RoboCup Humanoid Soccer League's [official GameController core](https://github.com/RoboCup-HumanoidSoccerLeague/GameController) as a local subprocess. `game_controller_core/`, the six `config/*/params.yaml` files and [LICENSE](LICENSE) are byte-for-byte from the stable tag `v7.0.0` ([commit `f15ab3f0884812f615d14bb27ebeb00b371730e6`](https://github.com/RoboCup-HumanoidSoccerLeague/GameController/commit/f15ab3f0884812f615d14bb27ebeb00b371730e6)). The wrapper, workspace manifest, and lock file are maintained in Arena. The official GUI, network protocol, runtime, team registry, and logs are outside this integration.

Build and test from the Arena root with Rust 1.82 or newer:

```sh
cargo build --release --locked --manifest-path gc/Cargo.toml
cargo test --release --locked --manifest-path gc/Cargo.toml
```

The executable is `gc/target/release/arena-gc` (`arena-gc.exe` on Windows, or under `CARGO_TARGET_DIR` if set). The rule configs are compiled into it. Cargo needs the locked registry dependencies on its first build; the running program uses only standard input and output.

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

`setup` replaces the previous match on success. The first entry is home; team IDs are distinct numbers from 1 to 255. Active jerseys are distinct numbers from 1 to 20 per team. Jersey numbering and team sizes may differ between lineups. The lowest active jersey is the default goalkeeper. `kickoff_team` defaults to home, and `home_defends` defaults to `"left"`. `ruleset` defaults to `"small_foundation"`; select `"small_advanced"`, `"middle_foundation"`, `"middle_advanced"`, `"large_foundation"`, or `"large_advanced"` explicitly when needed. Arena can override `half_seconds` and `half_time_seconds` for shorter matches. The optional delayed broadcast state is disabled because Arena consumes the true state.

Only `tick` advances simulated time. The official main clock can count into additional time; `auto_finish: true` in setup instead applies the official `FinishHalf` action at zero. A first-half finish starts the break and the official core switches goal sides midway through it. `switch_half` can invoke that official transition earlier; `phase` distinguishes a first-half finish from the end of the second half. `pause` and `resume` apply official StopPlay, which holds the set-play clock but can leave the main match clock running. To freeze all clocks while the local simulation is paused, stop sending `tick`.

The official state machine checks every game action. `goal` takes the scoring team and puts the opposing team in Ready for the next kickoff. `restart` takes the team awarded the restart and `kind`: `throw_in` (also `kick_in`), `goal_kick`, `corner_kick`, `direct_free_kick`, `indirect_free_kick`, or `penalty_kick`. `out` and `free_kick` are aliases for this operation. Simple restarts set `stopped` until `resume`; the simulator places the ball and reports valid play. `ball_touched` reports a confirmed touch by `team` and optionally `player`. For an active restart in Playing, an eligible touch by the kicking team calls the official `FinishSetPlay`; other touches are no-ops. A referee can also use `finish_set_play` directly.

`penalize` takes `team`, `player`, and a `call` (alias `kind`) from the legal action inventory. `unpenalize` takes `team` and `player`. For standard timed penalties the first action starts the removal timer and a second action after zero releases the player. An explicit `force: true` skips the timer when official rules allow release; it cannot restore a player who was sent off. Motion in Set has its own automatic expiry. Arena handles physical player removal and re-entry based on the returned state.

`state` contains `phase`, `state`, `stopped`, `set_play`, `kicking_team`, `primary_seconds`, `secondary_seconds`, and `sim_seconds`. `primary_running` and `secondary_running` indicate which timers actually count down. A missing secondary timer or set play is `null`. The two `teams` report scores, the goal each defends, and per-player penalty, timer and movement availability. `actions` contains concrete request templates for legal referee operations in that snapshot; the engine checks legality again when invoked. `gc_version` and `gc_commit` identify the core in every response.
