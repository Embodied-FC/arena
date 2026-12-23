use std::{
    collections::HashSet,
    io::{self, BufRead, BufWriter, Write},
    time::Duration,
};

use enum_map::enum_map;
use game_controller_core::{
    action::VAction,
    actions::{
        FinishHalf, FinishSetPlay, FreeSetPlay, Goal, Penalize, StartSetPlay, StopPlay, SwitchHalf,
        Unpenalize, WaitForSetPlay,
    },
    log::NullLogger,
    timer::{EvaluatedRunConditions, Timer},
    types::{
        ActionSource, Color, CompetitionParams, GameParams, Params, Penalty, PenaltyCall, Phase,
        PlayerNumber, SetPlay, Side, SideMapping, State, TeamParams, TestParams,
    },
    GameController,
};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

const VERSION: &str = "v7.0.0";
const COMMIT: &str = "f15ab3f0884812f615d14bb27ebeb00b371730e6";

#[derive(Clone, Copy, Default, Deserialize)]
#[serde(rename_all = "snake_case")]
enum Ruleset {
    #[default]
    SmallFoundation,
    SmallAdvanced,
    MiddleFoundation,
    MiddleAdvanced,
    LargeFoundation,
    LargeAdvanced,
}

impl Ruleset {
    fn yaml(self) -> &'static str {
        match self {
            Self::SmallFoundation => include_str!("../config/small_foundation/params.yaml"),
            Self::SmallAdvanced => include_str!("../config/small_advanced/params.yaml"),
            Self::MiddleFoundation => include_str!("../config/middle_foundation/params.yaml"),
            Self::MiddleAdvanced => include_str!("../config/middle_advanced/params.yaml"),
            Self::LargeFoundation => include_str!("../config/large_foundation/params.yaml"),
            Self::LargeAdvanced => include_str!("../config/large_advanced/params.yaml"),
        }
    }
}

#[derive(Clone, Copy, Default, Deserialize)]
#[serde(rename_all = "snake_case")]
enum GoalSide {
    #[default]
    Left,
    Right,
}

#[derive(Deserialize)]
struct TeamSetup {
    id: u8,
    name: String,
    players: Vec<u8>,
    goalkeeper: Option<u8>,
}

#[derive(Deserialize)]
struct Setup {
    teams: [TeamSetup; 2],
    kickoff_team: Option<u8>,
    half_seconds: Option<f64>,
    half_time_seconds: Option<f64>,
    #[serde(default)]
    home_defends: GoalSide,
    #[serde(default)]
    ruleset: Ruleset,
    #[serde(default)]
    auto_finish: bool,
}

#[derive(Clone, Copy, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
enum Restart {
    #[serde(alias = "kick_in")]
    ThrowIn,
    GoalKick,
    CornerKick,
    #[serde(alias = "free_kick")]
    DirectFreeKick,
    IndirectFreeKick,
    PenaltyKick,
}

impl Restart {
    const ALL: [Self; 6] = [
        Self::ThrowIn,
        Self::GoalKick,
        Self::CornerKick,
        Self::DirectFreeKick,
        Self::IndirectFreeKick,
        Self::PenaltyKick,
    ];
}

impl From<Restart> for SetPlay {
    fn from(value: Restart) -> Self {
        match value {
            Restart::ThrowIn => Self::ThrowIn,
            Restart::GoalKick => Self::GoalKick,
            Restart::CornerKick => Self::CornerKick,
            Restart::DirectFreeKick => Self::DirectFreeKick,
            Restart::IndirectFreeKick => Self::IndirectFreeKick,
            Restart::PenaltyKick => Self::PenaltyKick,
        }
    }
}

#[derive(Clone, Copy, Default, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
enum Call {
    #[default]
    #[serde(alias = "illegal_positioning")]
    IllegalPosition,
    MotionInSet,
    MotionInStop,
    LocalGameStuck,
    IncapableRobot,
    #[serde(alias = "picked_up")]
    RequestForPickUp,
    BallHolding,
    LeavingTheField,
    PlayingWithArmsHands,
    Pushing,
    Caution,
    #[serde(alias = "sent_off")]
    SendOff,
}

impl Call {
    const ALL: [Self; 12] = [
        Self::IllegalPosition,
        Self::MotionInSet,
        Self::MotionInStop,
        Self::LocalGameStuck,
        Self::IncapableRobot,
        Self::RequestForPickUp,
        Self::BallHolding,
        Self::LeavingTheField,
        Self::PlayingWithArmsHands,
        Self::Pushing,
        Self::Caution,
        Self::SendOff,
    ];
}

impl From<Call> for PenaltyCall {
    fn from(value: Call) -> Self {
        match value {
            Call::IllegalPosition => Self::IllegalPosition,
            Call::MotionInSet => Self::MotionInSet,
            Call::MotionInStop => Self::MotionInStop,
            Call::LocalGameStuck => Self::LocalGameStuck,
            Call::IncapableRobot => Self::IncapableRobot,
            Call::RequestForPickUp => Self::RequestForPickUp,
            Call::BallHolding => Self::BallHolding,
            Call::LeavingTheField => Self::LeavingTheField,
            Call::PlayingWithArmsHands => Self::PlayingWithArmsHands,
            Call::Pushing => Self::Pushing,
            Call::Caution => Self::Caution,
            Call::SendOff => Self::SendOff,
        }
    }
}

#[derive(Deserialize)]
#[serde(tag = "op", rename_all = "snake_case")]
enum Command {
    Setup(Setup),
    Tick {
        seconds: f64,
    },
    Snapshot,
    Ready,
    Set,
    Play,
    #[serde(alias = "half_time")]
    Finish,
    SwitchHalf,
    Pause,
    Resume,
    Goal {
        team: u8,
    },
    #[serde(alias = "out", alias = "free_kick")]
    Restart {
        team: u8,
        kind: Restart,
    },
    FinishSetPlay,
    BallTouched {
        team: u8,
        player: Option<u8>,
    },
    Penalize {
        team: u8,
        player: u8,
        #[serde(default, alias = "kind")]
        call: Call,
    },
    Unpenalize {
        team: u8,
        player: u8,
        #[serde(default)]
        force: bool,
    },
}

fn bounded_duration(seconds: f64, field: &str) -> Result<Duration, String> {
    if !(0.0..=86400.0).contains(&seconds) {
        return Err(format!("{field} must be between 0 and 86400 seconds"));
    }
    Ok(Duration::from_secs_f64(seconds))
}

fn timer_seconds(timer: &Timer) -> Option<f64> {
    match timer {
        Timer::Stopped => None,
        Timer::Started { .. } => Some(timer.get_remaining().as_seconds_f64()),
    }
}

fn set_play_name(set_play: SetPlay) -> Option<&'static str> {
    Some(match set_play {
        SetPlay::NoSetPlay => return None,
        SetPlay::KickOff => "kickoff",
        SetPlay::DirectFreeKick => "direct_free_kick",
        SetPlay::IndirectFreeKick => "indirect_free_kick",
        SetPlay::PenaltyKick => "penalty_kick",
        SetPlay::ThrowIn => "throw_in",
        SetPlay::GoalKick => "goal_kick",
        SetPlay::CornerKick => "corner_kick",
    })
}

fn penalty_name(penalty: Penalty) -> Option<&'static str> {
    Some(match penalty {
        Penalty::NoPenalty => return None,
        Penalty::IllegalPositioning => "illegal_positioning",
        Penalty::MotionInSet => "motion_in_set",
        Penalty::MotionInStop => "motion_in_stop",
        Penalty::LocalGameStuck => "local_game_stuck",
        Penalty::IncapableRobot => "incapable_robot",
        Penalty::PickedUp => "picked_up",
        Penalty::BallHolding => "ball_holding",
        Penalty::LeavingTheField => "leaving_the_field",
        Penalty::PlayingWithArmsHands => "playing_with_arms_hands",
        Penalty::Pushing => "pushing",
        Penalty::Cautioned => "cautioned",
        Penalty::SentOff => "sent_off",
        Penalty::Substitute => "substitute",
    })
}

struct Match {
    controller: GameController,
    teams: [TeamSetup; 2],
    elapsed: Duration,
    auto_finish: bool,
}

impl Match {
    fn new(options: Setup) -> Result<Self, String> {
        let Setup {
            mut teams,
            kickoff_team,
            half_seconds,
            half_time_seconds,
            home_defends,
            ruleset,
            auto_finish,
        } = options;
        if teams[0].id == 0 || teams[1].id == 0 || teams[0].id == teams[1].id {
            return Err("team IDs must be nonzero and distinct".into());
        }
        for team in &mut teams {
            let mut seen = HashSet::new();
            if team.players.is_empty()
                || team.players.iter().any(|&number| {
                    !(PlayerNumber::MIN..=PlayerNumber::MAX).contains(&number)
                        || !seen.insert(number)
                })
            {
                return Err(format!(
                    "team {} needs distinct players numbered 1–20",
                    team.id
                ));
            }
            if team
                .goalkeeper
                .is_some_and(|number| !seen.contains(&number))
            {
                return Err(format!("team {} goalkeeper must be in its lineup", team.id));
            }
            team.players.sort_unstable();
        }

        let mut competition: CompetitionParams =
            serde_yaml::from_str(ruleset.yaml()).map_err(|error| error.to_string())?;
        if let Some(seconds) = half_seconds {
            competition.half_duration = bounded_duration(seconds, "half_seconds")?;
            if competition.half_duration.is_zero() {
                return Err("half_seconds must be positive".into());
            }
        }
        if let Some(seconds) = half_time_seconds {
            competition.half_time_break_duration = bounded_duration(seconds, "half_time_seconds")?;
        }
        // Arena supports unequal and non-contiguous initial lineups; the model still has 20
        // official jersey slots per side and no more than the larger lineup can be active.
        competition.players_per_team = teams[0].players.len().max(teams[1].players.len()) as u8;
        let kick_off_side = match kickoff_team {
            Some(id) if id == teams[1].id => Side::Away,
            Some(id) if id != teams[0].id => return Err("kickoff_team is not in this match".into()),
            _ => Side::Home,
        };
        let mut controller = GameController::new(
            Params {
                competition,
                game: GameParams {
                    teams: enum_map! {
                        Side::Home => TeamParams {
                            number: teams[0].id,
                            field_player_color: Color::Blue,
                            goalkeeper_color: Color::Yellow,
                        },
                        Side::Away => TeamParams {
                            number: teams[1].id,
                            field_player_color: Color::Red,
                            goalkeeper_color: Color::Green,
                        }
                    },
                    kick_off_side,
                    side_mapping: match home_defends {
                        GoalSide::Left => SideMapping::HomeDefendsLeftGoal,
                        GoalSide::Right => SideMapping::HomeDefendsRightGoal,
                    },
                    // Arena consumes the true state directly, without the competition's
                    // optional broadcast delay.
                    test: TestParams {
                        no_delay: true,
                        ..TestParams::default()
                    },
                },
            },
            Box::new(NullLogger),
        );
        // Initialize only once, before any actions or history. All subsequent state changes
        // go through GameController::apply or ::seek.
        {
            let context = controller.get_context(false);
            for (side, setup) in [Side::Home, Side::Away].into_iter().zip(&teams) {
                let roster = &mut context.game.teams[side];
                roster.goalkeeper = Some(PlayerNumber::new(
                    setup.goalkeeper.unwrap_or(setup.players[0]),
                ));
                for number in PlayerNumber::MIN..=PlayerNumber::MAX {
                    roster[PlayerNumber::new(number)].penalty = if setup.players.contains(&number) {
                        Penalty::NoPenalty
                    } else {
                        Penalty::Substitute
                    };
                }
            }
        }
        Ok(Self {
            controller,
            teams,
            elapsed: Duration::ZERO,
            auto_finish,
        })
    }

    fn side(&self, team: u8) -> Result<Side, String> {
        self.controller
            .params
            .game
            .get_side(team)
            .ok_or_else(|| format!("unknown team {team}"))
    }

    fn player(&self, team: u8, player: u8) -> Result<(Side, PlayerNumber), String> {
        let side = self.side(team)?;
        if !self.teams[usize::from(side == Side::Away)]
            .players
            .contains(&player)
        {
            return Err(format!(
                "player {player} is not in the lineup for team {team}"
            ));
        }
        Ok((side, PlayerNumber::new(player)))
    }

    fn tick(&mut self, seconds: f64) -> Result<(), String> {
        let mut duration = bounded_duration(seconds, "seconds")?;
        self.elapsed += duration;
        while !duration.is_zero() {
            let game = self.controller.get_game(false);
            let conditions = EvaluatedRunConditions::new(game, &self.controller.params);
            if self.auto_finish && game.primary_timer.is_running(&conditions) {
                // Unlike the optional Arena deadline, competition time may go negative;
                // by default the official referee waits until an explicit Finish whistle.
                let remaining: Duration = game
                    .primary_timer
                    .get_remaining()
                    .try_into()
                    .unwrap_or(Duration::ZERO);
                if remaining <= duration {
                    self.controller.seek(remaining);
                    duration -= remaining;
                    if self
                        .controller
                        .apply(VAction::FinishHalf(FinishHalf), ActionSource::User)
                    {
                        continue;
                    }
                }
            }
            self.controller.seek(duration);
            break;
        }
        Ok(())
    }

    fn command(&mut self, command: Command) -> Result<(), String> {
        let action = match command {
            Command::Setup(_) => unreachable!(),
            Command::Tick { seconds } => return self.tick(seconds),
            Command::Snapshot => return Ok(()),
            Command::Ready => VAction::StartSetPlay(StartSetPlay {
                side: self.controller.get_game(false).kicking_side,
                set_play: SetPlay::KickOff,
            }),
            Command::Set => VAction::WaitForSetPlay(WaitForSetPlay),
            Command::Play => VAction::FreeSetPlay(FreeSetPlay),
            Command::Finish => VAction::FinishHalf(FinishHalf),
            Command::SwitchHalf => VAction::SwitchHalf(SwitchHalf),
            Command::Pause => VAction::StopPlay(StopPlay { resume: false }),
            Command::Resume => VAction::StopPlay(StopPlay { resume: true }),
            Command::Goal { team } => VAction::Goal(Goal {
                side: self.side(team)?,
            }),
            Command::Restart { team, kind } => VAction::StartSetPlay(StartSetPlay {
                side: Some(self.side(team)?),
                set_play: kind.into(),
            }),
            Command::FinishSetPlay => VAction::FinishSetPlay(FinishSetPlay),
            Command::BallTouched { team, player } => {
                let side = self.side(team)?;
                let game = self.controller.get_game(false);
                if let Some(number) = player {
                    let (_, player) = self.player(team, number)?;
                    if game.teams[side][player].penalty != Penalty::NoPenalty {
                        return Ok(());
                    }
                }
                if game.stopped
                    || game.state != State::Playing
                    || game.set_play == SetPlay::NoSetPlay
                    || game.kicking_side != Some(side)
                {
                    return Ok(());
                }
                VAction::FinishSetPlay(FinishSetPlay)
            }
            Command::Penalize { team, player, call } => {
                let (side, player) = self.player(team, player)?;
                VAction::Penalize(Penalize {
                    side,
                    player,
                    call: call.into(),
                })
            }
            Command::Unpenalize {
                team,
                player,
                force,
            } => {
                let (side, player) = self.player(team, player)?;
                VAction::Unpenalize(Unpenalize {
                    side,
                    player,
                    force,
                })
            }
        };
        if self.controller.apply(action, ActionSource::User) {
            Ok(())
        } else {
            Err("action is not legal in the current GameController state".into())
        }
    }

    fn snapshot(&self) -> Value {
        let game = self.controller.get_game(false);
        let teams: Vec<_> = [Side::Home, Side::Away]
            .into_iter()
            .zip(&self.teams)
            .map(|(side, setup)| {
                let team = &game.teams[side];
                let left = (game.sides == SideMapping::HomeDefendsLeftGoal) == (side == Side::Home);
                let players: Vec<_> = setup.players.iter().map(|&number| {
                let player = &team[PlayerNumber::new(number)];
                json!({
                    "number": number,
                    "penalty": penalty_name(player.penalty),
                    "penalty_seconds": timer_seconds(&player.penalty_timer),
                    "penalty_duration_seconds": if player.penalty == Penalty::NoPenalty { 0.0 }
                        else { player.penalty_duration.as_secs_f64() },
                    "can_act": player.penalty == Penalty::NoPenalty
                        && matches!(game.state, State::Playing | State::Ready) && !game.stopped,
                    "cautions": player.cautions,
                })
            }).collect();
                json!({
                    "id": setup.id,
                    "name": setup.name,
                    "side": side,
                    "defends": if left { "left" } else { "right" },
                    "score": team.score,
                    "goalkeeper": team.goalkeeper,
                    "players": players,
                })
            })
            .collect();
        let phase = match game.phase {
            Phase::FirstHalf => "first_half",
            Phase::SecondHalf => "second_half",
            Phase::FirstExtraHalf => "first_extra_half",
            Phase::SecondExtraHalf => "second_extra_half",
            Phase::PenaltyShootout => "penalty_shootout",
        };
        let conditions = EvaluatedRunConditions::new(game, &self.controller.params);
        json!({
            "phase": phase,
            "state": game.state,
            "stopped": game.stopped,
            "set_play": set_play_name(game.set_play),
            "kicking_team": game.kicking_side.map(|side| self.controller.params.game.teams[side].number),
            "primary_seconds": game.primary_timer.get_remaining().as_seconds_f64(),
            "primary_running": game.primary_timer.is_running(&conditions),
            "secondary_seconds": timer_seconds(&game.secondary_timer),
            "secondary_running": game.secondary_timer.is_running(&conditions),
            "sim_seconds": self.elapsed.as_secs_f64(),
            "teams": teams,
        })
    }

    fn actions(&mut self) -> Vec<Value> {
        let kicking_side = self.controller.get_game(false).kicking_side;
        let context = self.controller.get_context(false);
        let mut actions = Vec::new();
        let mut add = |candidate: VAction, template: Value| {
            if candidate.is_legal(&context) {
                actions.push(template);
            }
        };
        for (op, candidate) in [
            (
                "ready",
                VAction::StartSetPlay(StartSetPlay {
                    side: kicking_side,
                    set_play: SetPlay::KickOff,
                }),
            ),
            ("set", VAction::WaitForSetPlay(WaitForSetPlay)),
            ("play", VAction::FreeSetPlay(FreeSetPlay)),
            ("finish", VAction::FinishHalf(FinishHalf)),
            ("switch_half", VAction::SwitchHalf(SwitchHalf)),
            ("pause", VAction::StopPlay(StopPlay { resume: false })),
            ("resume", VAction::StopPlay(StopPlay { resume: true })),
            ("finish_set_play", VAction::FinishSetPlay(FinishSetPlay)),
        ] {
            add(candidate, json!({ "op": op }));
        }
        for (side, setup) in [Side::Home, Side::Away].into_iter().zip(&self.teams) {
            let team = setup.id;
            add(
                VAction::Goal(Goal { side }),
                json!({ "op": "goal", "team": team }),
            );
            for kind in Restart::ALL {
                add(
                    VAction::StartSetPlay(StartSetPlay {
                        side: Some(side),
                        set_play: kind.into(),
                    }),
                    json!({ "op": "restart", "team": team, "kind": kind }),
                );
            }
            for &number in &setup.players {
                let player = PlayerNumber::new(number);
                for call in Call::ALL {
                    add(
                        VAction::Penalize(Penalize {
                            side,
                            player,
                            call: call.into(),
                        }),
                        json!({ "op": "penalize", "team": team, "player": number, "call": call }),
                    );
                }
                add(
                    VAction::Unpenalize(Unpenalize {
                        side,
                        player,
                        force: false,
                    }),
                    json!({ "op": "unpenalize", "team": team, "player": number }),
                );
            }
        }
        actions
    }
}

fn reply(line: &str, active: &mut Option<Match>) -> Value {
    let mut id = Value::Null;
    let result: Result<(), String> = (|| {
        let request: Value = serde_json::from_str(line).map_err(|error| error.to_string())?;
        id = request.get("id").cloned().unwrap_or(Value::Null);
        let command: Command =
            serde_json::from_value(request).map_err(|error| error.to_string())?;
        match command {
            Command::Setup(options) => {
                *active = Some(Match::new(options)?);
                Ok(())
            }
            command => active
                .as_mut()
                .ok_or("set up a match first")?
                .command(command),
        }
    })();
    let (state, actions) = active.as_mut().map_or((Value::Null, Vec::new()), |game| {
        (game.snapshot(), game.actions())
    });
    let mut response = json!({
        "id": id,
        "ok": result.is_ok(),
        "state": state,
        "actions": actions,
        "gc_version": VERSION,
        "gc_commit": COMMIT,
    });
    if let Err(error) = result {
        response["error"] = json!(error);
    }
    response
}

fn main() -> io::Result<()> {
    let mut active = None;
    let mut output = BufWriter::new(io::stdout().lock());
    for line in io::stdin().lock().lines() {
        let line = line?;
        if line.trim().is_empty() {
            continue;
        }
        serde_json::to_writer(&mut output, &reply(&line, &mut active))?;
        output.write_all(b"\n")?;
        output.flush()?;
    }
    Ok(())
}
