from pathlib import Path

from robocup_core.robot.profile import CameraContract, PolicyContract, RobotProfile


T1_JOINTS = (
    "Head_yaw", "Head_pitch",
    "Left_Shoulder_Pitch", "Left_Shoulder_Roll", "Left_Elbow_Pitch", "Left_Elbow_Yaw",
    "Right_Shoulder_Pitch", "Right_Shoulder_Roll", "Right_Elbow_Pitch", "Right_Elbow_Yaw",
    "Waist",
    "Left_Hip_Pitch", "Left_Hip_Roll", "Left_Hip_Yaw", "Left_Knee_Pitch", "Left_Ankle_Pitch", "Left_Ankle_Roll",
    "Right_Hip_Pitch", "Right_Hip_Roll", "Right_Hip_Yaw", "Right_Knee_Pitch", "Right_Ankle_Pitch", "Right_Ankle_Roll",
)
T1_DEFAULTS = (
    0.0, 0.0,
    0.2, -1.3, 0.0, -0.5,
    0.2, 1.3, 0.0, 0.5,
    0.0,
    -0.2, 0.0, 0.0, 0.4, -0.2, 0.0,
    -0.2, 0.0, 0.0, 0.4, -0.2, 0.0,
)
T1_KP = (
    50.0, 50.0,
    50.0, 50.0, 50.0, 50.0,
    50.0, 50.0, 50.0, 50.0,
    200.0,
    200.0, 200.0, 200.0, 200.0, 50.0, 50.0,
    200.0, 200.0, 200.0, 200.0, 50.0, 50.0,
)
T1_KD = (
    1.0, 1.0,
    1.0, 1.0, 1.0, 1.0,
    1.0, 1.0, 1.0, 1.0,
    5.0,
    5.0, 5.0, 5.0, 5.0, 1.0, 1.0,
    5.0, 5.0, 5.0, 5.0, 1.0, 1.0,
)

T1_PROFILE = RobotProfile(
    key="t1/current", family="t1", version="current", display_name="Booster T1",
    model_relpath=Path("robots/t1/model/T1.xml"), mesh_relpath=Path("robots/t1/model/meshes"),
    manifest_relpath=Path("robots/t1/release.yaml"),
    root_body_name="Trunk", root_joint_name=None, head_body_name="H2",
    camera=CameraContract(
        "H2", "camera", (0.10347854, 0.01405556, 0.09261706),
        (0.99948491, 0.00098988, -0.01510860, 0.02829589),
        (0.0613, 0.0, 0.108), (640, 360), (321.949, 321.608, 324.519, 178.605),
        (
            (0.05659255, 0.03014561, 0.99794215, 0.04217854),
            (-0.99839673, 0.00283376, 0.05653273, 0.01405556),
            (-0.00112372, -0.9995415, 0.03025765, -0.01538294),
            (0.0, 0.0, 0.0, 1.0),
        ),
    ),
    actuator_names=T1_JOINTS, policy_joint_names=T1_JOINTS,
    default_joint_positions=T1_DEFAULTS, kp=T1_KP, kd=T1_KD,
    reset_base_height=0.7, physics_timestep=0.002,
    capabilities=frozenset({"walk", "dribble", "pass", "mimicpass", "visual_kick", "recovery"}),
    policy_contracts={
        "walk": PolicyContract("t1_walk", 73, 10, 21),
        "recovery": PolicyContract("t1_recovery", 72, 10, 21),
        "dribble": PolicyContract("t1_dribble", 80, 10, 23),
        "pass": PolicyContract("t1_pass", 80, 10, 23),
        "mimicpass": PolicyContract(
            "t1_mimicpass", 82, 10, 23, auxiliary_frame_size=3, auxiliary_history_steps=50
        ),
        "visual_kick": PolicyContract(
            "t1_visual_kick", 82, 10, 23, auxiliary_frame_size=3, auxiliary_history_steps=50
        ),
    },
    brain_joint_indices=tuple(range(23)),
    velocity_limits={"vx": (-1.5, 3.0), "vy": (-1.0, 1.0), "vtheta": (-2.0, 2.0)},
    head_limits=(-1.2, 1.2),
    head_joints=("Head_yaw", "Head_pitch"),
)
