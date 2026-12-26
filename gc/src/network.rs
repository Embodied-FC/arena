use std::{
    collections::{BTreeMap, BTreeSet},
    future::pending,
    net::{IpAddr, Ipv4Addr},
};

use game_controller_core::{
    types::{Game, State},
    GameController,
};
use serde::{de, Deserialize, Deserializer};
use tokio::{
    sync::{mpsc, watch},
    task::JoinSet,
};

use crate::{
    control_message_sender::{ControlMessageSender, BROADCAST_INTERVAL},
    status_message_receiver::StatusMessageReceiver,
    team_message_receiver::TeamMessageReceiver,
};

#[derive(Clone, Debug, Default, Deserialize, Eq, PartialEq)]
pub(crate) struct NetworkSetup {
    /// Ordinary GC addresses, each on the official data port (UDP 3838).
    #[serde(default)]
    targets: BTreeSet<IpAddr>,
    /// The local IPv4 interface for each team's multicast group.
    #[serde(default, deserialize_with = "team_interfaces")]
    team_interfaces: BTreeMap<u8, Ipv4Addr>,
}

fn team_interfaces<'de, D: Deserializer<'de>>(
    deserializer: D,
) -> Result<BTreeMap<u8, Ipv4Addr>, D::Error> {
    let mut interfaces = BTreeMap::new();
    for (key, address) in BTreeMap::<String, Ipv4Addr>::deserialize(deserializer)? {
        let team = key
            .parse::<u8>()
            .map_err(|_| de::Error::custom(format!("invalid team number {key}")))?;
        if interfaces.insert(team, address).is_some() {
            return Err(de::Error::custom(format!("duplicate team number {team}")));
        }
    }
    Ok(interfaces)
}

#[derive(Debug)]
pub(crate) enum Event {
    TeamMessage {
        // The official receiver supplies these; Arena only consumes the TeamMessage action.
        #[allow(dead_code)]
        host: IpAddr,
        team: u8,
        #[allow(dead_code)]
        data: bytes::Bytes,
        too_long: bool,
    },
    StatusMessage {
        host: IpAddr,
        data: bytes::Bytes,
        too_long: bool,
    },
}

#[derive(Default)]
pub(crate) struct Network {
    pub(crate) settings: NetworkSetup,
    game: Option<watch::Sender<Game>>,
    events: Option<mpsc::UnboundedReceiver<Event>>,
    tasks: JoinSet<anyhow::Result<()>>,
}

impl Network {
    fn validate(controller: &GameController, settings: &NetworkSetup) -> anyhow::Result<()> {
        for &target in &settings.targets {
            anyhow::ensure!(
                !target.is_unspecified(),
                "GC UDP target cannot be unspecified"
            );
        }
        for &team in settings.team_interfaces.keys() {
            anyhow::ensure!(
                controller.params.game.get_side(team).is_some(),
                "team {team} is not in the current match"
            );
        }
        Ok(())
    }

    async fn new(controller: &GameController, settings: NetworkSetup) -> anyhow::Result<Self> {
        let mut network = Self::default();
        let mut senders = Vec::new();
        let mut team_receivers = Vec::new();
        let mut status_receivers = Vec::new();
        if !settings.targets.is_empty() {
            let (game, receiver) = watch::channel(controller.get_game(true).clone());
            for &target in &settings.targets {
                senders.push(
                    ControlMessageSender::new(
                        target,
                        controller.params.clone(),
                        receiver.clone(),
                        false,
                    )
                    .await?,
                );
            }
            network.game = Some(game);
        }
        if !settings.team_interfaces.is_empty() {
            let (sender, events) = mpsc::unbounded_channel();
            for (&team, &address) in &settings.team_interfaces {
                team_receivers.push(
                    TeamMessageReceiver::new(address.into(), true, team, sender.clone()).await?,
                );
            }
            for address in settings
                .team_interfaces
                .values()
                .copied()
                .collect::<BTreeSet<_>>()
            {
                status_receivers
                    .push(StatusMessageReceiver::new(address.into(), sender.clone()).await?);
            }
            network.events = Some(events);
        }
        for mut sender in senders {
            network.tasks.spawn(async move {
                sender.run().await;
                Ok(())
            });
        }
        for receiver in team_receivers {
            network.tasks.spawn(async move { receiver.run().await });
        }
        for receiver in status_receivers {
            network.tasks.spawn(async move { receiver.run().await });
        }
        network.settings = settings;
        Ok(network)
    }

    pub(crate) async fn replace(
        &mut self,
        current: Option<&GameController>,
        next: &GameController,
        settings: NetworkSetup,
    ) -> anyhow::Result<()> {
        Self::validate(next, &settings)?;
        // The upstream status socket exclusively owns port 3939 on its interface.
        self.tasks.shutdown().await;
        match Self::new(next, settings).await {
            Ok(network) => {
                *self = network;
                Ok(())
            }
            Err(error) => {
                if let Some(current) = current {
                    match Self::new(current, self.settings.clone()).await {
                        Ok(network) => *self = network,
                        Err(restore_error) => {
                            *self = Self::default();
                            anyhow::bail!(
                                "{error}; could not restore prior GC network: {restore_error}"
                            );
                        }
                    }
                }
                Err(error)
            }
        }
    }

    pub(crate) fn publish(&self, controller: &GameController) {
        if let Some(game) = &self.game {
            game.send_replace(controller.get_game(true).clone());
        }
    }

    pub(crate) async fn finish_broadcast(&self) {
        // A watch update is not a send. Keep the upstream periodic sender alive
        // for its next tick on EOF, without advancing the match or synthesizing packets.
        if self
            .game
            .as_ref()
            .is_some_and(|game| game.borrow().state == State::Finished)
        {
            tokio::time::sleep(BROADCAST_INTERVAL + std::time::Duration::from_millis(50)).await;
        }
    }

    pub(crate) async fn next_event(&mut self) -> anyhow::Result<Event> {
        let event = async {
            if let Some(events) = &mut self.events {
                if let Some(event) = events.recv().await {
                    return event;
                }
            }
            pending().await
        };
        tokio::select! {
            event = event => Ok(event),
            Some(exit) = self.tasks.join_next() => {
                exit??;
                anyhow::bail!("official GC network task stopped")
            }
        }
    }
}
