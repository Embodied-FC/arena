#define Py_LIMITED_API 0x030b0000
#include <Python.h>
#include <float.h>
#include <math.h>
#include <stddef.h>
#include <stdint.h>
#include <string.h>

_Static_assert(DBL_MANT_DIG == 53 && DBL_MAX_EXP == 1024 && FLT_EVAL_METHOD == 0,
               "T2 PD requires native binary64 evaluation");

enum { DOFS = 31, COMMAND_ROWS = 4 };

static inline double clip(double x, double low, double high)
{
    x = x > low ? x : low;
    return x < high ? x : high;
}

static int borrow_commands(PyObject *commands, size_t seat, Py_buffer *views)
{
    for (size_t row = 0; row < COMMAND_ROWS; ++row) {
        PyObject *array = PyTuple_GetItem(commands, (Py_ssize_t)(seat * COMMAND_ROWS + row));
        if (!array || PyObject_GetBuffer(array, views + row, PyBUF_C_CONTIGUOUS | PyBUF_FORMAT) < 0) {
            PyErr_Clear();
            return 0;
        }
        const Py_buffer *view = views + row;
        if (view->ndim != 1 || view->shape[0] != DOFS || view->itemsize != (Py_ssize_t)sizeof(double)
            || strcmp(view->format, "d") != 0 || (uintptr_t)view->buf % _Alignof(double) != 0) {
            return 0;
        }
    }
    return 1;
}

static void release_commands(Py_buffer *views)
{
    for (size_t row = 0; row < COMMAND_ROWS; ++row) {
        PyBuffer_Release(views + row);
    }
}

int robocup_apply_t2_pd_v2(
    size_t seats, const double *qpos, const double *qvel, double *ctrl,
    const int64_t *qpos_adr, const int64_t *qvel_adr, const int64_t *actuator_ids,
    PyObject *commands, const uint8_t *envelope, const double *effort_limit,
    const double *velocity_limit, const double *denominator, const double *ctrl_low,
    const double *ctrl_high, double *scratch, int clamp_ctrl)
{
    for (size_t seat = 0; seat < seats; ++seat) {
        Py_buffer views[COMMAND_ROWS] = {0};
        if (!borrow_commands(commands, seat, views)) {
            release_commands(views);
            return 0;
        }
        const double *target = views[0].buf, *kp = views[1].buf;
        const double *kd = views[2].buf, *tau_ff = views[3].buf;
        for (size_t joint = 0; joint < DOFS; ++joint) {
            const size_t i = seat * DOFS + joint;
            const double vel = qvel[qvel_adr[i]];
            double effort = kp[joint] * (target[joint] - qpos[qpos_adr[i]])
                            - kd[joint] * vel + tau_ff[joint];
            if (!isfinite(effort)) {
                release_commands(views);
                return 0;
            }
            if (envelope[i]) {
                const double limit = effort_limit[i];
                const double linear = limit * (velocity_limit[i] - fabs(vel)) / denominator[i];
                if (!isfinite(linear)) {
                    release_commands(views);
                    return 0;
                }
                const double dynamic = clip(linear, 0.0, limit);
                effort = clip(effort, -dynamic, dynamic);
            }
            if (clamp_ctrl) {
                effort = clip(effort, ctrl_low[i], ctrl_high[i]);
            }
            scratch[i] = effort;
        }
        release_commands(views);
    }
    // Commit only once all seats can use the native path.
    for (size_t i = 0; i < seats * DOFS; ++i) {
        ctrl[actuator_ids[i]] = scratch[i];
    }
    return 1;
}
