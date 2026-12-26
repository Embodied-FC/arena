use std::{
    collections::{BTreeMap, HashSet},
    fmt::Write as _,
    io::{self, BufRead, BufWriter, Write},
    net::IpAddr,
    thread,
    time::Duration,
};

use bytes::Bytes;
use enum_map::enum_map;
use game_controller_core::{
    action::VAction,
    actions::{
        FinishHalf, FinishSetPlay, FreeSetPlay, GlobalGameStuck, Goal, Penalize, StartSetPlay,
        StopPlay, SwitchHalf, TeamMessage, Timeout, Unpenalize, WaitForSetPlay,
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

// The two pinned network services import these names from game_controller_msgs.
// Arena supplies the same protocol definitions without the upstream bindgen build.
extern crate self as game_controller_msgs;

#[allow(dead_code)]
mod bindings {
    include!(concat!(env!("OUT_DIR"), "/bindings.rs"));
}
#[path = "../upstream/control_message.rs"]
mod control_message;
mod control_message_sender {
    include!("../upstream/control_message_sender.rs");

    pub(super) const BROADCAST_INTERVAL: Duration = ControlMessageSender::SEND_INTERVAL;
}
mod network;
#[allow(dead_code)]
#[path = "../upstream/status_message.rs"]
mod status_message;
#[path = "../upstream/status_message_receiver.rs"]
mod status_message_receiver;
#[path = "../upstream/team_message_receiver.rs"]
mod team_message_receiver;
#[path = "../upstream/workaround.rs"]
mod workaround;

use control_message::ControlMessage;
use network::{Event, Network, NetworkSetup};
use status_message::StatusMessage;

const VERSION: &str = "v7.0.0";
const COMMIT: &str = "f15ab3f0884812f615d14bb27ebeb00b371730e6";
// Values from the pinned upstream game_controller_msgs.
const CONTROL_MESSAGE_PORT: u16 = bindings::GAMECONTROLLER_DATA_PORT;
const STATUS_MESSAGE_PORT: u16 = bindings::GAMECONTROLLER_RETURN_PORT;
const STATUS_MESSAGE_SIZE: usize = bindings::GAMECONTROLLER_RETURN_STRUCT_SIZE;
const TEAM_MESSAGE_MAX_SIZE: usize = 512;
const TEAM_MESSAGE_PORT_BASE: u16 = 10000;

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
    #[serde(default)]
    single_half: bool,
    #[serde(default)]
    broadcast_delay: bool,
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
    Network(NetworkSetup),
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
    RefereeTimeout,
    Goal {
        team: u8,
    },
    DropBall,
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
    single_half: bool,
    robot_status: BTreeMap<(u8, u8), RobotStatus>,
}

#[derive(Serialize)]
struct RobotStatus {
    team: u8,
    player: u8,
    host: IpAddr,
    fallen: bool,
    received: u64,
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
            single_half,
            broadcast_delay,
        } = options;
        if teams
            .iter()
            .any(|team| team.id == 0 || team.id == bindings::KICKING_TEAM_NONE)
            || teams[0].id == teams[1].id
        {
            return Err("team IDs must be distinct numbers from 1 to 254".into());
        }
        for team in &mut teams {
            let mut seen = HashSet::new();
            if team.players.iter().any(|&number| {
                !(PlayerNumber::MIN..=PlayerNumber::MAX).contains(&number) || !seen.insert(number)
            }) {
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
        if single_half {
            competition.half_time_break_duration = Duration::ZERO;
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
                    test: TestParams {
                        no_delay: !broadcast_delay,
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
                roster.goalkeeper = setup
                    .goalkeeper
                    .or_else(|| setup.players.first().copied())
                    .map(PlayerNumber::new);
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
            single_half,
            robot_status: BTreeMap::new(),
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
        while !duration.is_zero() {
            let game = self.controller.get_game(false);
            if self.single_half && game.state == State::Finished {
                break;
            }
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
                    self.elapsed += remaining;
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
            self.elapsed += duration;
            break;
        }
        Ok(())
    }

    fn command(&mut self, command: Command) -> Result<(), String> {
        let action = match command {
            Command::Setup(_) | Command::Network(_) => unreachable!(),
            Command::Tick { seconds } => return self.tick(seconds),
            Command::Snapshot => return Ok(()),
            Command::Ready => VAction::StartSetPlay(StartSetPlay {
                side: self.controller.get_game(false).kicking_side,
                set_play: SetPlay::KickOff,
            }),
            Command::Set => VAction::WaitForSetPlay(WaitForSetPlay),
            Command::Play => VAction::FreeSetPlay(FreeSetPlay),
            Command::Finish => VAction::FinishHalf(FinishHalf),
            Command::SwitchHalf if self.single_half => {
                return Err("this match only has one half".into());
            }
            Command::SwitchHalf => VAction::SwitchHalf(SwitchHalf),
            Command::Pause => VAction::StopPlay(StopPlay { resume: false }),
            Command::Resume => VAction::StopPlay(StopPlay { resume: true }),
            Command::RefereeTimeout => VAction::Timeout(Timeout { side: None }),
            Command::Goal { team } => VAction::Goal(Goal {
                side: self.side(team)?,
            }),
            Command::DropBall => VAction::GlobalGameStuck(GlobalGameStuck),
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

    fn team_message(&mut self, team: u8, illegal: bool) {
        // Network::new only starts listeners for teams in this match.
        let side = self.controller.params.game.get_side(team).unwrap();
        self.controller.apply(
            VAction::TeamMessage(TeamMessage { side, illegal }),
            ActionSource::Network,
        );
    }

    fn robot_status(&mut self, host: IpAddr, status: StatusMessage) {
        let (team, player) = (status.team_number, status.player_number);
        if self.player(team, player).is_err() {
            return;
        }
        let entry = self
            .robot_status
            .entry((team, player))
            .or_insert(RobotStatus {
                team,
                player,
                host,
                fallen: status.fallen,
                received: 0,
            });
        entry.host = host;
        entry.fallen = status.fallen;
        entry.received += 1;
    }

    fn snapshot(&self) -> Value {
        let game = self.controller.get_game(false);
        let single_half_finished = self.single_half && game.state == State::Finished;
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
                    "message_budget": team.message_budget,
                    "illegal_communication": team.illegal_communication,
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
        let robot_packet: Bytes = ControlMessage::new(
            self.controller.get_game(true),
            &self.controller.params,
            0,
            false,
        )
        .into();
        let mut robot_packet_hex = String::with_capacity(robot_packet.len() * 2);
        for byte in robot_packet {
            write!(&mut robot_packet_hex, "{byte:02x}").unwrap();
        }
        json!({
            "phase": phase,
            "state": game.state,
            "stopped": game.stopped,
            "set_play": set_play_name(game.set_play),
            "kicking_team": game.kicking_side.map(|side| self.controller.params.game.teams[side].number),
            "primary_seconds": game.primary_timer.get_remaining().as_seconds_f64(),
            "primary_running": game.primary_timer.is_running(&conditions),
            "secondary_seconds": if single_half_finished { None } else { timer_seconds(&game.secondary_timer) },
            "secondary_running": !single_half_finished && game.secondary_timer.is_running(&conditions),
            "sim_seconds": self.elapsed.as_secs_f64(),
            "teams": teams,
            "robot_packet_hex": robot_packet_hex,
            "robot_status": self.robot_status.values().collect::<Vec<_>>(),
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
            ("pause", VAction::StopPlay(StopPlay { resume: false })),
            ("resume", VAction::StopPlay(StopPlay { resume: true })),
            ("drop_ball", VAction::GlobalGameStuck(GlobalGameStuck)),
            ("finish_set_play", VAction::FinishSetPlay(FinishSetPlay)),
        ] {
            add(candidate, json!({ "op": op }));
        }
        if !self.single_half {
            add(
                VAction::SwitchHalf(SwitchHalf),
                json!({ "op": "switch_half" }),
            );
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

async fn reply(line: &str, active: &mut Option<Match>, network: &mut Network) -> Value {
    let mut id = Value::Null;
    let mut include_actions = true;
    let result: Result<(), String> = async {
        let request: Value = serde_json::from_str(line).map_err(|error| error.to_string())?;
        id = request.get("id").cloned().unwrap_or(Value::Null);
        if let Some(include) = request.get("include_actions") {
            include_actions = include
                .as_bool()
                .ok_or("include_actions must be a boolean")?;
        }
        let command: Command =
            serde_json::from_value(request).map_err(|error| error.to_string())?;
        match command {
            Command::Setup(options) => {
                let next = Match::new(options)?;
                network
                    .replace(
                        active.as_ref().map(|game| &game.controller),
                        &next.controller,
                        network.settings.clone(),
                    )
                    .await
                    .map_err(|error| format!("GC network setup failed: {error}"))?;
                *active = Some(next);
                Ok(())
            }
            Command::Network(settings) => {
                let game = active.as_ref().ok_or("set up a match first")?;
                if settings != network.settings {
                    network
                        .replace(Some(&game.controller), &game.controller, settings)
                        .await
                        .map_err(|error| format!("GC network setup failed: {error}"))?;
                }
                Ok(())
            }
            command => active
                .as_mut()
                .ok_or("set up a match first")?
                .command(command),
        }
    }
    .await;
    let (state, actions) = active.as_mut().map_or((Value::Null, Vec::new()), |game| {
        network.publish(&game.controller);
        let actions = if include_actions {
            game.actions()
        } else {
            Vec::new()
        };
        (game.snapshot(), actions)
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

#[tokio::main(flavor = "current_thread")]
async fn main() -> anyhow::Result<()> {
    let (input, mut commands) = tokio::sync::mpsc::channel(1);
    thread::spawn(move || {
        for line in io::stdin().lock().lines() {
            if input.blocking_send(line).is_err() {
                break;
            }
        }
    });
    let mut output = BufWriter::new(io::stdout().lock());
    let mut active = None;
    let mut network = Network::default();
    loop {
        tokio::select! {
            line = commands.recv() => {
                let Some(line) = line else {
                    network.finish_broadcast().await;
                    break;
                };
                let line = line?;
                if !line.trim().is_empty() {
                    serde_json::to_writer(&mut output, &reply(&line, &mut active, &mut network).await)?;
                    output.write_all(b"\n")?;
                    output.flush()?;
                }
            }
            event = network.next_event() => {
                let game = active.as_mut().expect("network listeners require a match");
                match event? {
                    Event::TeamMessage { team, too_long, .. } => {
                        game.team_message(team, too_long);
                        network.publish(&game.controller);
                    }
                    Event::StatusMessage { host, data, too_long: false } => {
                        if let Ok(status) = StatusMessage::try_from(data) {
                            game.robot_status(host, status);
                        }
                    }
                    Event::StatusMessage { .. } => {}
                }
            }
        }
    }
    Ok(())
}
