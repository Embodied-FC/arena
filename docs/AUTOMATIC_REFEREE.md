# Automatic calls in a simulated official match

Rules source: RoboCup Humanoid Soccer League [Laws of the Game 2026 v1.1.1](https://github.com/RoboCup-HumanoidSoccerLeague/HSL-Rules/releases/tag/rules-2026-v1.1.1), June 29, 2026 ([playing field](https://github.com/RoboCup-HumanoidSoccerLeague/HSL-Rules/tree/06c44d4b0ea2fd3cd4fdcc2a7cb907f6ace400dc/rules), [Law 12 TeX](https://github.com/RoboCup-HumanoidSoccerLeague/HSL-Rules/blob/06c44d4b0ea2fd3cd4fdcc2a7cb907f6ace400dc/rules/game.tex), [numerical values](https://github.com/RoboCup-HumanoidSoccerLeague/HSL-Rules/blob/06c44d4b0ea2fd3cd4fdcc2a7cb907f6ace400dc/common/variables.tex)). Call legality, player penalty, and penalty timers come from the [official GameController v7.0.0](https://github.com/RoboCup-HumanoidSoccerLeague/GameController/tree/v7.0.0), specifically its [`Penalize` action](https://github.com/RoboCup-HumanoidSoccerLeague/GameController/blob/v7.0.0/game_controller_core/src/actions/penalize.rs). See [the local referee guide](zh/referee.md) for setup.

| Automatic call | Where it applies | Evidence required |
| --- | --- | --- |
| Leaving the Field (§12.5.8) | PLAY, with a defined carpet | The simulated robot starts inside the carpet, crosses its **outer** edge, and remains clearly outside for 0.75 s. Crossing a white touchline alone does not trigger the call. |
| Illegal Positioning (§12.5.1) | SET | The whole collision envelope remains clearly outside the painted field of play for 0.75 s. This implementation covers that condition only; it does not infer kickoff halves, avoidance areas, or excess defenders. |
| Incapable Robot (§12.5.5) | PLAY | Robot is low, tilted, and in contact with the ground. Measured executor activity shows either no get-up attempt for **20 s** or **three** failed attempts (**four** if physical contact from another robot was observed). A responsive robot standing still is not penalized. |

The 20 s and attempt limits are from the rulebook. The 5 cm boundary tolerance, 0.75 s outside window, posture and height thresholds, recovery stability, contact lookback, sample gap, and 5 s re-entry grace are Arena defaults in `AutomaticCallConfig`. The geometry check uses MuJoCo collision geometry and bounding spheres, and requires clearance across one common edge. This makes the call conservative for a robot on a line or straddling a corner. The carpet includes the configured border strip. A scene with no carpet geometry does not produce an automatic Leaving the Field call.

If another robot contacts a player near its crossing, or the player was already outside when observation began, Arena asks for review. For an incapable robot, Arena uses the rulebook's higher attempt limit if contact was observed, and asks for review if the robot had no verified attempt and contact may have disturbed it. Unknown recovery telemetry (such as raw joint control) is also sent for review. Law 12 requires a free kick when the infraction occurs near the ball; Arena checks the configured centre circle radius and sends close calls to the referee for the combined penalty and restart decision. It also asks for review when ball position is unavailable. The referee still judges pushing, handball, holding, goal net entanglement, intent, and other cases not covered here.

The detector runs against simulation physics in official mode. The referee console can turn it off; this clears pending evidence windows. Physical resets, phase changes, clock discontinuities and pauses also clear ongoing evidence, and penalized or re-entering players are exempt. A standing robot must be observed as recovered before a new fall is counted. Each continuous incident generates one call per rule and seat. Reviews and accepted penalties record the physics time, match clock, seat, reason, and the measurements used. A confirmed call applies to the player via official GameController; standard removal, the operator starting the timer once the player is in position, and release use the official penalty lifecycle.

Run the detector and integration tests with:

```sh
cargo build --release --locked --manifest-path gc/Cargo.toml
.venv/bin/python -m pytest -q robocup_core/tests/test_automatic_calls.py
```
