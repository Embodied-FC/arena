"""Connect the simulator's rule-gated executor to installed T2 controllers."""

from copy import copy
from pathlib import Path

import numpy as np

from robocup_core import contracts as sim
from robocup_core.robot.assets.registry import AssetRegistry, RobotAsset
from robocup_core.robot.t2_actuators import T2MotorEnvelope

from .profile import T2_PROFILE


def _load_motion_asset():
    try:
        from t2_motion import motion_asset
    except ModuleNotFoundError as exc:
        if exc.name != "t2_motion":
            raise
        raise RuntimeError(
            "T2 simulation requires t2-motion; install the distribution from the T2 src/motion directory"
        ) from exc
    return motion_asset()


_SHOT_ENVELOPE = T2MotorEnvelope(T2_PROFILE.actuator_names)


def _shot_effort(effort: np.ndarray, velocity: np.ndarray) -> np.ndarray:
    return _SHOT_ENVELOPE(np.array(effort, dtype=np.float64, copy=True), np.asarray(velocity))


def simulation_asset(root: Path) -> RobotAsset:
    bundle = _load_motion_asset()
    T2_PROFILE.manifest(root).validate_artifact_root("t2_motion", bundle.policy_dir, require_ready=False)
    asset = RobotAsset(
        T2_PROFILE, root, bundle.policy_dir, effort_clip_hooks={"t2_shoot_dynamic": _shot_effort},
    )
    return with_motion(asset, bundle)


def register(registry: AssetRegistry) -> None:
    registry.register_lazy(
        T2_PROFILE.key, lambda: simulation_asset(registry.root_dir), aliases=("t2", "t2/v1p2"),
    )


def policy_weight(name):
    return _load_motion_asset().require_weight(name)


def motion_proprio(p):
    from t2_motion import contracts as motion

    pose = p.world_pose
    return motion.ProprioState(
        p.sim_time, p.dof_pos, p.dof_vel, p.base_ang_vel, p.projected_gravity,
        base_yaw=p.base_yaw, head_yaw=p.head_yaw, head_pitch=p.head_pitch, upright_cos=p.upright_cos,
        world_pose=None if pose is None else motion.WorldPose(pose.x, pose.y, pose.yaw),
    )


def motion_observation(observation):
    from t2_motion import contracts as motion

    b = observation.ball
    if b.source in (sim.BallSource.CAMERA, sim.BallSource.TEAM_RADIO):
        ball = motion.BallObservation(
            visible=b.visible, position_robot=b.position_robot, velocity_robot=b.velocity_robot,
            confidence=b.confidence, age_s=b.age_s, source=motion.BallSource(b.source.value),
            position_camera_flu=b.position_camera_flu if b.source is sim.BallSource.CAMERA else None,
        )
    else:
        ball = motion.BallObservation()
    return motion.MotionObservation(
        observation.sim_time, motion_proprio(observation.proprio), ball=ball,
        head_target=observation.head_target, goal_robot=observation.goal_robot,
        players=tuple(
            motion.VisibleRobot(p.robot_id, p.team_id, p.position, p.yaw, p.visible, p.age_s)
            for p in observation.players
        ),
        can_act=observation.can_act, set_play=observation.match.set_play,
        generation=observation.match.generation, seat=observation.seat,
    )


def _motion_command(command):
    from t2_motion import contracts as motion

    return motion.SkillCommand(
        command.skill, command.seq, command.params, command.issued_sim_time, command.timeout_s, command.issuer,
    )


class _Pack:
    def __init__(self, spec, controller):
        self.spec = spec
        self.controller = controller

    def reset(self):
        self.controller.reset()

    def can_enter(self, observation, command):
        return self.controller.can_enter(motion_observation(observation), _motion_command(command))

    def on_enter(self, observation, command):
        self.controller.on_enter(motion_observation(observation), _motion_command(command))

    def step(self, observation, command):
        target = self.controller.step(motion_observation(observation), _motion_command(command))
        return sim.JointTarget(target.q_des, target.kp, target.kd, target.dq_des, target.tau_ff, target.effort_clip)

    def status(self):
        r = self.controller.status()
        return sim.SkillReceipt(r.skill, r.seq, sim.SkillPhase(r.phase.value), r.reason, r.sim_time, r.metrics)

    def on_exit(self, reason):
        self.controller.on_exit(reason)


def adapt_factory(controller_factory, bundle, *, backends):
    descriptor = controller_factory.spec
    spec = sim.SkillSpec(
        descriptor.name, sim.SkillKind(descriptor.kind.value), descriptor.rate_hz, descriptor.priority,
        descriptor.required_sensors, backends=backends, params=descriptor.params,
        exclusive=descriptor.exclusive, watchdog_s=descriptor.watchdog_s,
    )

    def build(context):
        from t2_motion.context import SkillContext

        motion_context = context.resource(
            "t2_motion.context", lambda: SkillContext(bundle, device=context.device),
        )
        return _Pack(spec, controller_factory(motion_context))

    build.spec = spec
    return build


def with_motion(asset, bundle):
    if tuple(asset.profile.actuator_names) != tuple(bundle.profile.actuator_names):
        raise ValueError(f"{asset.key}: simulator and T2 motion use different joint orders")
    result = copy(asset)
    result.motion_bundle = bundle
    result.skill_factories = {
        name: adapt_factory(
            factory, bundle, backends=(sim.BackendKind.MUJOCO,)
            if name in {"dribble", "shoot_stream"} else tuple(sim.BackendKind),
        )
        for name, factory in bundle.skill_factories.items()
        if name != "visual_kick"
    }
    return result
