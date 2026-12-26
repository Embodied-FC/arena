"""Verify Arena records and serves the actual per-seat geometry privately."""

from contextlib import ExitStack
import gzip
import json
import socket
import stat
from urllib.parse import urlsplit

import pytest

from efc_arena.core.hardware.geometric import GeometricObserver
from efc_arena.core.hardware.observation_pipeline import ObservationPipeline
from efc_arena.core.hardware.virtual import VirtualHardware, configure_virtual_hardware
from efc_arena.server import MatchConfig, MatchHost
from efc_arena.server.app import DEFAULT_ROBOTS
from tests.core.test_debug_telemetry import CHANNELS, LIVE, ROUTE, request
from tests.core.test_virtual_hardware import _warm_until


@pytest.mark.parametrize(("workers", "debug"), [(0, False), (1, False), (1, True)])
def test_private_geometry_uses_the_original_sample(fixture_robot_asset, tmp_path, workers, debug):
    roster = frozenset(row.robot_id for row in DEFAULT_ROBOTS)
    app = MatchHost(fixture_robot_asset, MatchConfig(
        robots=DEFAULT_ROBOTS, hardware_only=True, external_robots=roster, record=tmp_path,
        record_analysis=True, duration_s=2, debug_telemetry=debug,
    ), configure_robot_spec=configure_virtual_hardware)
    links, peers = {}, {}
    with ExitStack() as stack:
        stack.callback(app.stop)
        pipeline = ObservationPipeline(app.scene.model, workers=workers) if workers else None
        if pipeline is not None:
            stack.callback(pipeline.close)
        for row in DEFAULT_ROBOTS:
            name = row.robot_id
            link = VirtualHardware(
                app.scene.plant(name), team_id=row.team_id, camera_hz=15,
                observer=GeometricObserver(app.scene, name),
                sensor_data=app.scene.forwarded_sensor_data,
                observation_pipeline=pipeline,
                observation_match_generation=lambda: app.engine.generation,
            )
            links[name] = link
            stack.callback(link.close)
            peers[name] = stack.enter_context(socket.create_connection(link.address, timeout=2))
            app.external_motion[name] = lambda link=link: link.before_step(enabled=False)
            app.external_sensors[name] = link.after_step
            app.external_status[name] = lambda link=link: "ready" if link.connected else "disconnected"
            app.external_observations[name] = lambda link=link: link.published_observation
            app.external_telemetry[name] = lambda link=link: link.telemetry_connection
            _warm_until(link, lambda: link.connected, clock_s=.2)
            link.flush_observations()
            assert link.observation_count > 0 and link.published_observation is None
        base = app.start()
        referee = app.match_view.token
        watch = urlsplit(app.console.watch_access_url).fragment
        assert request(base, LIVE, referee)[1]["players"] == {}
        assert request(base, LIVE, watch)[0] == 403
        assert request(base, LIVE)[0] == 403
        if not debug:
            assert request(base, ROUTE, referee)[0] == 404

        app.start_hardware_match()
        for _ in range(12):
            app.tick()
        if debug:
            credentials = app.debug_telemetry.hardware_credentials(base + ROUTE)
            blue_token = credentials["robots"]["blue_1"]["token"]
            assert request(base, LIVE, blue_token)[0] == 403
            _, binding = request(base, ROUTE, blue_token)
            packet = {key: binding[key] for key in ("generation", "connection")}
            assert request(base, ROUTE, blue_token, packet | {"telemetry": CHANNELS})[0] == 200
        assert "telemetry_available" not in request(base, "api/match/state", watch)[1]
        assert request(base, "api/match/state", referee)[1]["telemetry_available"]
        assert request(base, "api/referee/analysis", watch)[0] == 403
        assert request(base, LIVE + "?robot_id=blue_1&robot_id=red_1", referee)[0] == 400
        for name in roster:
            code, live = request(base, LIVE + f"?robot_id={name}", referee)
            assert code == 200 and set(live["players"]) == {name}
            generation, wire = links[name].published_observation
            record = live["players"][name]
            obs = record["observation"]
            assert obs["generation"] == generation == live["generation"]
            assert obs["sensor_generation"] == wire["generation"]
            assert obs["sim_time"] == wire["sim_time_ns"] / 1e9 <= live["sim_time"]
            assert obs["self_pose"] == wire["self_pose"] and obs["objects"] == wire["objects"]
            assert obs["corners_robot"] == wire["corners_robot"]
            if debug and name == "blue_1":
                assert record["telemetry"] == CHANNELS
                assert record["sim_time"] == binding["sim_time"] > obs["sim_time"]
            else:
                assert "telemetry" not in record
            assert not ({"robot_id", "stamp_ns", "connection", "rgb", "depth"} & obs.keys())
            if wire["corners_robot"]:
                # The viewing ground boundary is in the Arena's field frame,
                # including for the red seat whose own hardware pose is rotated.
                positions = record["vision"]
                assert len(positions) == len(wire["corners_robot"]) // 2 == 4
                world_x = wire["self_pose"][0] * (1 if name == "blue_1" else -1)
                ahead = sum(x - world_x for x, _ in positions)
                assert ahead > 0 if name == "blue_1" else ahead < 0

        # A job already captured in the old generation may still complete on
        # the next poll; it must never be relabelled with the new generation.
        if workers:
            links["blue_1"].after_step(refresh_sensors=True)
        app.engine.generation += 1
        links["blue_1"].flush_observations()
        app._publish_match()
        assert request(base, LIVE, referee)[1]["players"] == {}
        for _ in range(6):
            app.tick()
        live = request(base, LIVE, referee)[1]["players"]
        assert set(live) == roster
        old_generation = live["red_1"]["observation"]["sensor_generation"]
        red_plant = app.scene.plant("red_1")
        red_plant.reset(app.scene.robot_pose("red_1"))
        app._publish_match()
        assert "red_1" not in request(base, LIVE, referee)[1]["players"]
        for _ in range(6):
            app.tick()
        live = request(base, LIVE, referee)[1]["players"]
        assert live["red_1"]["observation"]["sensor_generation"] > old_generation
        peers["red_1"].close()
        for _ in range(4):
            app.tick()
        assert set(request(base, LIVE, referee)[1]["players"]) == {"blue_1"}

    replay_path = tmp_path / "analysis.json.gz"
    assert stat.S_IMODE(replay_path.stat().st_mode) == 0o600
    with gzip.open(replay_path, "rt") as stream:
        frames = json.load(stream)["frames"]
    obs_rows = [(frame, player["observation"]) for frame in frames for player in frame["players"].values()
                if "observation" in player]
    assert obs_rows and any(obs["corners_robot"] for _, obs in obs_rows)
    assert all(0 < obs["sim_time"] <= frame["sim_time_s"] and obs["generation"] == frame["generation"]
               for frame, obs in obs_rows)
