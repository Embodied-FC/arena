# Tags from the source LowState. source_stamp_ns is that state's stamp_ns.
int64 generation
int64 permission_epoch
int64 source_stamp_ns
bool restricted

# Joint PD targets in the source LowState's joint_names order.
float64[] q
float64[] dq
float64[] kp
float64[] kd
float64[] tau
