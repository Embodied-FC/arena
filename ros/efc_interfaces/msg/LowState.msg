# Arena publishes one state per seat. stamp_ns is the ROS clock time;
# sim_time_ns is physical simulation time and stays fixed during warmup.
int64 generation
int64 stamp_ns
int64 sim_time_ns
int64 permission_epoch
bool restricted
bool warmup

# q, dq, ddq, and tau_est follow the seat's joint_names order.
string[] joint_names
float64[] q
float64[] dq
float64[] ddq
float64[] tau_est
float64[] head
# IMU orientation uses roll, pitch, yaw in rad and a quaternion in w, x, y, z order.
float64[] rpy
float64[] quaternion
float64[] gyro
float64[] acc

# JSON object holding other Arena state fields, excluding type and version.
string extra_json
