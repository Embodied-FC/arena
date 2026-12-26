import { frameAtPose, metadata, validEnd, withPrevious, xy } from "./common.js";

function analysisFrame(meta, sample) {
  const frame = frameAtPose(meta, sample?.players, sample?.t, sample?.generation, robot => robot &&
    Array.isArray(robot.pose) && ({
      pose: robot.pose.slice(0, 3),
      upright: robot.upright === true,
      can_act: robot.can_act === true,
    }));
  if (frame) frame.ball = xy(sample.ball);
  return frame;
}

const validHalf = value => value === 1 || value === 2;

function sameDirection(meta, old) {
  return (!validEnd(old?.blue_defends) || !validEnd(meta.blue_defends) || old.blue_defends === meta.blue_defends) &&
    (!validHalf(old?.half) || old.half === meta.half);
}

// Decision recordings already contain flat, timestamped position samples.
export function replaySnapshot(recording, index) {
  if (!Number.isSafeInteger(index) || !Array.isArray(recording?.frames)) return null;
  const meta = metadata(recording);
  const sample = recording.frames[index], old = recording.frames[index - 1];
  const frame = meta && analysisFrame(meta, sample);
  if (!frame) return null;
  if (validHalf(sample.half)) meta.half = sample.half;
  if (validEnd(sample.blue_defends)) meta.blue_defends = sample.blue_defends;
  const previous = sameDirection(meta, old) ? analysisFrame(meta, old) : null;
  return withPrevious({
    ...meta, frame, source: "replay",
    ...(Array.isArray(sample.score) ? { score: sample.score.slice(0, 2) } : {}),
  }, previous);
}

function packedFrame(meta, sample) {
  // Player streams lack the match clock and score, and carry a camera footprint.
  if (!Number.isFinite(sample?.clock) || !Array.isArray(sample.score) ||
      Object.hasOwn(sample, "ground_polygon")) return null;
  const frame = frameAtPose(meta, sample.poses, sample.sim_time, sample.generation, (q, robotId) => {
    if (!Array.isArray(q) || q.length < 7) return null;
    const [px, py, , w, x, y, z] = q;
    const norm = w*w + x*x + y*y + z*z;
    if (!(norm > 0) || !Number.isFinite(norm)) return null;
    return {
      pose: [px, py, Math.atan2(2*(w*z + x*y), norm - 2*(y*y + z*z))],
      upright: 1 - 2*(x*x + y*y)/norm >= .55,
      // Old replay clips were sampled during play and did not store eligibility.
      can_act: sample.can_act ? sample.can_act[robotId] === true : true,
    };
  });
  if (frame) frame.ball = xy(sample.ball);
  return frame;
}

// Instant replay uses the pose selected by the existing replay desk. Never
// substitute the live world position or a private live decision when seeking.
export function poseReplaySnapshot(context, sample, old) {
  const meta = metadata(context);
  const frame = meta && packedFrame(meta, sample);
  if (!frame) return null;
  // A clip created before half metadata was introduced was a single-half match.
  meta.half = sample.half === 2 ? 2 : 1;
  delete meta.blue_defends;  // The live context might already have changed ends.
  if (validEnd(sample.blue_defends)) meta.blue_defends = sample.blue_defends;
  const previous = sameDirection(meta, old) ? packedFrame(meta, old) : null;
  return withPrevious({ ...meta, frame, source: "replay", score: sample.score.slice(0, 2) }, previous);
}

// The live state poll and the articulated pose stream arrive independently.
// While inspecting, the renderer and the model must use the same pose.
export function inspectionSnapshot(live, pose) {
  if (!pose || pose.generation !== live.frame.generation) return null;
  if (pose.robots) return pose.sim_time === live.frame.t ? live : null;
  const snapshot = poseReplaySnapshot(live, pose);
  if (!snapshot || snapshot.half !== live.half || snapshot.blue_defends !== live.blue_defends) return null;
  const previous = snapshot.frame.t - live.frame.t >= .04 - 1e-8 ? live.frame : live.previous;
  return withPrevious(snapshot, previous);
}
