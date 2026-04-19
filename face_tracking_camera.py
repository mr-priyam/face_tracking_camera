import cv2
import mediapipe as mp
import serial
import time

# ─────────────────────────────────────────────
#  SERIAL CONFIG  ← change port to match yours
# ─────────────────────────────────────────────
SERIAL_PORT = "/dev/cu.usbmodem101"  # macOS example
BAUD_RATE   = 9600

# ─────────────────────────────────────────────
#  CAMERA CONFIG
# ─────────────────────────────────────────────
FRAME_W  = 640
FRAME_H  = 480
CENTER_X = FRAME_W // 2      # 320
CENTER_Y = FRAME_H // 2      # 240

# ─────────────────────────────────────────────
#  DIRECTION FLAGS  ← if servo moves the WRONG
#  way, flip the relevant flag to True
# ─────────────────────────────────────────────
INVERT_X = False   # set True if pan goes opposite direction
INVERT_Y = False   # set True if tilt goes opposite direction

# ─────────────────────────────────────────────
#  DEAD ZONE  (pixels)
#  Errors smaller than this are ignored →
#  prevents jitter when face is near centre
# ─────────────────────────────────────────────
DEAD_ZONE_X = 15   # pixels
DEAD_ZONE_Y = 15   # pixels

# ─────────────────────────────────────────────
#  PID GAINS  ← REDUCED for safe first run
#  Tuning order:
#    1. Raise KP_X/KP_Y slowly until it tracks
#    2. Add small KD to dampen oscillation
#    3. Add tiny KI only if steady-state error remains
# ─────────────────────────────────────────────
KP_X = 0.02
KI_X = 0.001
KD_X = 0.002
KP_Y = 0.01
KI_Y = 0.00
KD_Y = 0.0005

# ─────────────────────────────────────────────
#  SERVO LIMITS
# ─────────────────────────────────────────────
SERVO_MIN  =   0
SERVO_MAX  = 180
SERVO_INIT =  90

# ─────────────────────────────────────────────
#  DEBUG PRINT RATE
#  Prints every N frames (1 = every frame)
# ─────────────────────────────────────────────
DEBUG_EVERY_N_FRAMES = 5


# ══════════════════════════════════════════════
#  PID CONTROLLER CLASS
# ══════════════════════════════════════════════
class PID:
    def __init__(self, kp, ki, kd, setpoint=0.0):
        self.kp = kp
        self.ki = ki
        self.kd = kd
        self.setpoint = setpoint

        self._integral        = 0.0
        self._prev_error      = 0.0
        self._prev_time       = time.time()
        self._integral_limit  = 50.0    # tighter anti-windup

    def reset(self):
        self._integral   = 0.0
        self._prev_error = 0.0
        self._prev_time  = time.time()

    def compute(self, measurement):
        now = time.time()
        dt  = now - self._prev_time
        if dt <= 0.0:
            dt = 1e-6

        error  = self.setpoint - measurement
        p_term = self.kp * error

        self._integral += error * dt
        self._integral  = max(-self._integral_limit,
                              min(self._integral_limit, self._integral))
        i_term = self.ki * self._integral

        d_term = self.kd * (error - self._prev_error) / dt

        self._prev_error = error
        self._prev_time  = now

        return p_term + i_term + d_term


def clamp(value, lo, hi):
    return max(lo, min(hi, value))


# ══════════════════════════════════════════════
#  MAIN
# ══════════════════════════════════════════════
def main():
    # --- Serial setup ---
    try:
        arduino = serial.Serial(SERIAL_PORT, BAUD_RATE, timeout=1)
        time.sleep(2)
        print(f"[INFO] Connected to Arduino on {SERIAL_PORT}")
    except serial.SerialException as e:
        print(f"[ERROR] Cannot open serial port: {e}")
        return

    # --- MediaPipe Pose ---
    mp_pose    = mp.solutions.pose
    mp_drawing = mp.solutions.drawing_utils
    pose = mp_pose.Pose(
        static_image_mode=False,
        model_complexity=0,
        smooth_landmarks=True,
        min_detection_confidence=0.5,
        min_tracking_confidence=0.5
    )

    # --- Camera ---
    cap = cv2.VideoCapture(0)
    cap.set(cv2.CAP_PROP_FRAME_WIDTH,  FRAME_W)
    cap.set(cv2.CAP_PROP_FRAME_HEIGHT, FRAME_H)

    if not cap.isOpened():
        print("[ERROR] Cannot open webcam.")
        arduino.close()
        return

    # --- PID controllers ---
    pid_x = PID(KP_X, KI_X, KD_X, setpoint=0.0)
    pid_y = PID(KP_Y, KI_Y, KD_Y, setpoint=0.0)

    # --- Servo state ---
    servo_x = float(SERVO_INIT)
    servo_y = float(SERVO_INIT)

    # Send initial position
    arduino.write(f"{SERVO_INIT},{SERVO_INIT}\n".encode())
    print(f"[INIT] Servos set to {SERVO_INIT},{SERVO_INIT}")
    print("─" * 75)
    print(f"{'Frame':>6} | {'NoseX':>6} {'NoseY':>6} | {'ErrX':>6} {'ErrY':>6} | {'SrvX':>5} {'SrvY':>5} | {'DeltaX':>8} {'DeltaY':>8}")
    print("─" * 75)

    frame_count = 0

    while True:
        ret, frame = cap.read()
        if not ret:
            continue

        frame = cv2.flip(frame, 1)
        frame_count += 1

        rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
        rgb.flags.writeable = False
        results = pose.process(rgb)
        rgb.flags.writeable = True

        nose_detected = False
        error_x = error_y = 0
        delta_x = delta_y = 0.0

        if results.pose_landmarks:
            nose = results.pose_landmarks.landmark[mp_pose.PoseLandmark.NOSE]

            if nose.visibility > 0.5:
                nose_detected = True

                nose_px = int(nose.x * FRAME_W)
                nose_py = int(nose.y * FRAME_H)

                # Raw error from centre
                raw_error_x = nose_px - CENTER_X
                raw_error_y = nose_py - CENTER_Y

                # Apply dead zone — zero out small errors
                error_x = raw_error_x if abs(raw_error_x) > DEAD_ZONE_X else 0
                error_y = raw_error_y if abs(raw_error_y) > DEAD_ZONE_Y else 0

                # PID compute
                delta_x = pid_x.compute(error_x)
                delta_y = pid_y.compute(error_y)

                # Inversion flags
                if INVERT_X:
                    delta_x = -delta_x
                if INVERT_Y:
                    delta_y = -delta_y

                # Update servo angles
                servo_x = clamp(servo_x + delta_x, SERVO_MIN, SERVO_MAX)
                servo_y = clamp(servo_y + delta_y, SERVO_MIN, SERVO_MAX)

                # Send to Arduino
                cmd = f"{int(servo_x)},{int(servo_y)}\n"
                arduino.write(cmd.encode())

                # ── Console debug print ──────────────────────
                if frame_count % DEBUG_EVERY_N_FRAMES == 0:
                    print(
                        f"{frame_count:>6} | "
                        f"{nose_px:>6} {nose_py:>6} | "
                        f"{error_x:>+6} {error_y:>+6} | "
                        f"{int(servo_x):>5} {int(servo_y):>5} | "
                        f"{delta_x:>+8.3f} {delta_y:>+8.3f}"
                    )

                # ── On-screen overlay ────────────────────────
                cv2.circle(frame, (nose_px, nose_py), 8, (0, 255, 0), -1)

                # Dead zone box around centre
                cv2.rectangle(frame,
                    (CENTER_X - DEAD_ZONE_X, CENTER_Y - DEAD_ZONE_Y),
                    (CENTER_X + DEAD_ZONE_X, CENTER_Y + DEAD_ZONE_Y),
                    (200, 200, 0), 1)

                # Crosshair
                cv2.line(frame, (CENTER_X - 20, CENTER_Y),
                                (CENTER_X + 20, CENTER_Y), (255, 0, 0), 2)
                cv2.line(frame, (CENTER_X, CENTER_Y - 20),
                                (CENTER_X, CENTER_Y + 20), (255, 0, 0), 2)

                # Error line from centre to nose
                cv2.line(frame, (CENTER_X, CENTER_Y),
                                (nose_px, nose_py), (0, 165, 255), 2)

                # Text overlays
                cv2.putText(frame,
                    f"Nose: ({nose_px}, {nose_py})",
                    (10, 30), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 255, 0), 2)
                cv2.putText(frame,
                    f"Error X: {error_x:+d}  Error Y: {error_y:+d}",
                    (10, 58), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 200, 255), 2)
                cv2.putText(frame,
                    f"ServoX: {int(servo_x):3d} deg   ServoY: {int(servo_y):3d} deg",
                    (10, 86), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (255, 180, 0), 2)
                cv2.putText(frame,
                    f"Delta X: {delta_x:+.3f}   Delta Y: {delta_y:+.3f}",
                    (10, 114), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (200, 100, 255), 2)

        if not nose_detected:
            # pid_x.reset()
            # pid_y.reset()
            if frame_count % DEBUG_EVERY_N_FRAMES == 0:
                print(f"{frame_count:>6} | *** NO POSE DETECTED — PIDs reset | SrvX: {int(servo_x):3d}  SrvY: {int(servo_y):3d}")
            cv2.putText(frame, "No pose detected — PIDs reset",
                        (10, 30), cv2.FONT_HERSHEY_SIMPLEX,
                        0.7, (0, 0, 255), 2)

        # Draw skeleton
        # if results.pose_landmarks:
        #     mp_drawing.draw_landmarks(
        #         frame,
        #         results.pose_landmarks,
        #         mp_pose.POSE_CONNECTIONS,
        #         mp_drawing.DrawingSpec(color=(245, 117, 66),
        #                                thickness=2, circle_radius=2),
        #         mp_drawing.DrawingSpec(color=(245, 66, 230),
        #                                thickness=2, circle_radius=2)
        #     )

        cv2.imshow("Face Tracking Camera [DEBUG]", frame)

        if cv2.waitKey(1) & 0xFF == ord('q'):
            print("\n[INFO] Quit signal received.")
            break

    # Return to centre and cleanup
    arduino.write(f"{SERVO_INIT},{SERVO_INIT}\n".encode())
    time.sleep(0.5)
    cap.release()
    cv2.destroyAllWindows()
    pose.close()
    arduino.close()
    print("[INFO] Shutdown complete.")


if __name__ == "__main__":
    main()