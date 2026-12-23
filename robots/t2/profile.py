from pathlib import Path

from robocup_core.robot.profile import CameraContract, PolicyContract, RobotProfile


T2_JOINTS = (
    "aa_head_yaw_joint", "head_pitch_joint",
    "left_shoulder_pitch_joint", "left_shoulder_roll_joint", "left_elbow_pitch_joint", "left_elbow_yaw_joint",
    "left_wrist_pitch_joint", "left_wrist_yaw_joint", "left_wrist_roll_joint",
    "right_shoulder_pitch_joint", "right_shoulder_roll_joint", "right_elbow_pitch_joint", "right_elbow_yaw_joint",
    "right_wrist_pitch_joint", "right_wrist_yaw_joint", "right_wrist_roll_joint",
    "waist_pitch_joint", "waist_roll_joint", "waist_yaw_joint",
    "left_hip_pitch_joint", "left_hip_roll_joint", "left_hip_yaw_joint", "left_knee_pitch_joint", "left_ankle_pitch_joint", "left_ankle_roll_joint",
    "right_hip_pitch_joint", "right_hip_roll_joint", "right_hip_yaw_joint", "right_knee_pitch_joint", "right_ankle_pitch_joint", "right_ankle_roll_joint",
)
T2_POLICY_INDICES = (2, 3, 4, 5, 9, 10, 11, 12, 16, 17, 18, *range(19, 31))
T2_BRAIN_JOINT_INDICES = (0, 1, 2, 3, 4, 5, 9, 10, 11, 12, 18, *range(19, 31))
T2_DEFAULTS = (
    0.0, 0.0, 0.2, -1.3, 0.0, -0.5, 0.0, 0.0, 0.0,
    0.2, 1.3, 0.0, 0.5, 0.0, 0.0, 0.0,
    0.0, 0.0, 0.0,
    0.0, 0.0, 0.0, 0.0, 0.0, 0.0,
    0.0, 0.0, 0.0, 0.0, 0.0, 0.0,
)
T2_KP = (
    20.0, 30.0,
    67.1133, 54.0854, 54.0854, 54.0854, 2.0, 2.0, 2.0,
    67.1133, 54.0854, 54.0854, 54.0854, 2.0, 2.0, 2.0,
    155.9961, 206.9129, 110.9343,
    110.9343, 110.9343, 110.9343, 110.9343, 141.7042, 52.6468,
    110.9343, 110.9343, 110.9343, 110.9343, 141.7042, 52.6468,
)
T2_KD = (
    0.5, 1.0,
    2.1362, 1.7215, 1.7215, 1.7215, 0.1, 0.1, 0.1,
    2.1362, 1.7215, 1.7215, 1.7215, 0.1, 0.1, 0.1,
    1.7215, 1.7215, 3.5311,
    3.5311, 3.5311, 3.5311, 3.5311, 1.7215, 1.7215,
    3.5311, 3.5311, 3.5311, 3.5311, 1.7215, 1.7215,
)
T2_PROFILE = RobotProfile(
    key="t2/v1p2-games-2026", family="t2", version="v1p2-games-2026", display_name="Booster T2 v1p2",
    model_relpath=Path("robots/t2/model/T2_v1p2_31dof/T2_v1p2_31dof.xml"),
    mesh_relpath=Path("robots/t2/model/T2_v1p2_31dof/meshes"),
    manifest_relpath=Path("robots/t2/release.yaml"),
    root_body_name="trunk", root_joint_name="world_joint", head_body_name="head_pitch_link",
    camera=CameraContract(
        "head_pitch_link", "t2_custom_left_lens", (0.08622, 0.03420, 0.08288),
        (0.9539004635, 0.0, 0.3001231509, 0.0), (0.0, 0.0, 0.0), (544, 448),
        (208.712941, 208.883379, 272.0, 224.0),
        (
            (0.0, -0.5725752255, 0.8198521886, 0.08622),
            (-1.0, 0.0, 0.0, 0.03420),
            (0.0, -0.8198521886, -0.5725752255, 0.08288),
            (0.0, 0.0, 0.0, 1.0),
        ),
    ),
    actuator_names=T2_JOINTS, policy_joint_names=tuple(T2_JOINTS[i] for i in T2_POLICY_INDICES),
    default_joint_positions=T2_DEFAULTS, kp=T2_KP, kd=T2_KD,
    reset_base_height=0.979, physics_timestep=0.002,
    capabilities=frozenset({"walk", "visual_kick", "shoot", "dribble", "recovery"}),
    policy_contracts={
        "walk": PolicyContract("t2_walk", 80, 10, 23),
        "visual_kick": PolicyContract("t2_visual_kick_v2", 83, 10, 23),
        "shoot": PolicyContract(
            "t2_shoot_rma", 88, 10, 25,
            auxiliary_frame_size=3, auxiliary_history_steps=50,
        ),
        "recovery": PolicyContract("t2_recovery", 164, 1, 31),
    },
    runtime_to_lab=(0, 4, 8, 1, 5, 9, 2, 6, 10, 3, 7, 11, 17, 12, 18, 13, 19, 14, 20, 15, 21, 16, 22),
    lab_to_runtime=(0, 3, 6, 9, 1, 4, 7, 10, 2, 5, 8, 11, 13, 15, 17, 19, 21, 12, 14, 16, 18, 20, 22),
    brain_joint_indices=T2_BRAIN_JOINT_INDICES,
    velocity_limits={"vx": (-1.5, 3.0), "vy": (-1.0, 1.0), "vtheta": (-2.0, 2.0)},
    head_limits=(-1.134, 1.134),
    head_joints=("aa_head_yaw_joint", "head_pitch_joint"),
)
