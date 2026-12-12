"""Motion tokens, one shared frame clock, and the animated-number helper every widget uses.

Everything that moves in Luma goes through `Glide`: a single animated number that either
springs or eases toward a target. Widgets keep a few Glides (hover, press, checked ...) and
repaint when they change, so all motion shares the same timing and feel and can be switched
off in one place (`Motion.enabled`).

How it stays smooth
-------------------
* One clock. Every Glide and every `Ticker` is driven by a single precise ~60 Hz timer
  (`FrameClock`). All values change once per frame, widgets repaint once per frame, and the
  timer does not run at all while nothing is animating (an idle player wakes the CPU 0 times).
* Time-based, never tick-based. Tweens read the clock, and springs use the exact closed-form
  solution for the elapsed time, so motion looks the same at 30, 60 or 144 Hz and catches up
  correctly after a stall instead of slowing down.
* Retargeting keeps momentum. Re-aiming a spring that is moving continues from the current
  position *and* velocity (no restart from rest), which is what makes hover in/out, quick
  repeated clicks and interrupted panels feel physical instead of jerky.
"""

import math
import sys
import traceback
import weakref
from time import perf_counter

from PyQt5.QtCore import QCoreApplication, QEasingCurve, QObject, Qt, QTimer, pyqtSignal


class Motion:
    """Global motion switch and the three standard durations (milliseconds)."""

    enabled = True
    FAST = 140   # hover, press, small state changes
    BASE = 220   # most transitions
    SLOW = 380   # panels, theme change, large moves
    FPS = 60     # rate of the shared frame clock

    _clock = None
    _watchers = []

    @classmethod
    def clock(cls):
        """The one shared FrameClock (created on first use, after the QApplication exists)."""
        if cls._clock is None:
            cls._clock = FrameClock()
        return cls._clock

    @classmethod
    def watch(cls, callback):
        """Call `callback(enabled)` whenever `set_enabled` flips the switch.

        Ambient effects (a breathing glow, a level meter) use this to start or stop their ticker.
        Bound methods are held weakly, so a watcher never keeps its widget alive."""
        try:
            ref = weakref.WeakMethod(callback)
        except TypeError:
            ref = (lambda cb=callback: cb)
        cls._watchers.append(ref)

    @classmethod
    def set_enabled(cls, flag):
        """Turn motion on or off everywhere and tell the watchers (no-op when nothing changes)."""
        flag = bool(flag)
        if flag == cls.enabled:
            return
        cls.enabled = flag
        for ref in list(cls._watchers):
            callback = ref()
            if callback is None:
                if ref in cls._watchers:
                    cls._watchers.remove(ref)
                continue
            try:
                callback(flag)
            except RuntimeError as error:   # the widget behind it was deleted
                if "deleted" not in str(error):
                    traceback.print_exc(file=sys.stderr)
            except Exception:
                traceback.print_exc(file=sys.stderr)


class Spring:
    """Ready-made (response seconds, damping ratio) pairs for `Glide.spring`.

    response is the period of the spring: roughly how long it takes to get there.
    damping 1.0 never overshoots; below 1.0 it overshoots a little and settles.
    """

    SNAP = (0.17, 0.92)     # hover and press feedback: arrives at once, a hair of life
    SOFT = (0.30, 1.00)     # fades and panels: no overshoot
    POP = (0.34, 0.58)      # a little bounce when something changes state
    FOLLOW = (0.11, 0.88)   # things that trail the pointer
    GLIDE = (0.42, 1.00)    # long, calm moves


def ms(duration):
    """A duration that honours the 'smooth animations' setting."""
    return int(duration) if Motion.enabled else 0


def clamp(value, lo=0.0, hi=1.0):
    return lo if value < lo else hi if value > hi else value


def lerp(a, b, t):
    return a + (b - a) * t


def smoothstep(edge0, edge1, x):
    t = clamp((x - edge0) / float(edge1 - edge0))
    return t * t * (3.0 - 2.0 * t)


def ease_out(t):
    t = clamp(t)
    return 1.0 - (1.0 - t) ** 3


def ease_in(t):
    t = clamp(t)
    return t ** 3


def ease_in_out(t):
    t = clamp(t)
    return 4 * t ** 3 if t < 0.5 else 1 - ((-2 * t + 2) ** 3) / 2


def damp(value, target, rate, dt):
    """Exponential smoothing that behaves the same at any frame rate (rate = 1/seconds)."""
    return target + (value - target) * math.exp(-rate * dt)


class Bezier:
    """A CSS-style cubic-bezier(x1, y1, x2, y2) easing curve: call it with progress 0..1."""

    __slots__ = ("ax", "bx", "cx", "ay", "by", "cy")

    def __init__(self, x1, y1, x2, y2):
        self.cx = 3.0 * x1
        self.bx = 3.0 * (x2 - x1) - self.cx
        self.ax = 1.0 - self.cx - self.bx
        self.cy = 3.0 * y1
        self.by = 3.0 * (y2 - y1) - self.cy
        self.ay = 1.0 - self.cy - self.by

    def __call__(self, x):
        if x <= 0.0:
            return 0.0
        if x >= 1.0:
            return 1.0
        ax, bx, cx = self.ax, self.bx, self.cx
        t = x
        for _ in range(8):  # Newton: converges in two or three steps for sane curves
            err = ((ax * t + bx) * t + cx) * t - x
            if -1e-6 < err < 1e-6:
                break
            slope = (3.0 * ax * t + 2.0 * bx) * t + cx
            if -1e-6 < slope < 1e-6:
                break
            t -= err / slope
        else:  # did not converge: bisection never fails
            lo, hi, t = 0.0, 1.0, x
            for _ in range(24):
                value = ((ax * t + bx) * t + cx) * t
                if value < x:
                    lo = t
                else:
                    hi = t
                t = (lo + hi) * 0.5
        return ((self.ay * t + self.by) * t + self.cy) * t


class Ease:
    """Named easing curves (all start and end at rest unless noted)."""

    STANDARD = Bezier(0.40, 0.0, 0.20, 1.0)
    DECELERATE = Bezier(0.0, 0.0, 0.20, 1.0)    # arrivals: fast in, soft landing
    ACCELERATE = Bezier(0.40, 0.0, 1.0, 1.0)    # departures: soft start, quick exit
    EMPHASIZED = Bezier(0.20, 0.0, 0.0, 1.0)    # big layout moves: eager start, long soft landing
    IN_OUT = Bezier(0.65, 0.0, 0.35, 1.0)       # symmetric


# QEasingCurve types the old call sites use, and what they become
_SPRING_CURVES = frozenset(
    int(c) for c in (
        QEasingCurve.OutCubic, QEasingCurve.OutQuad, QEasingCurve.OutQuart, QEasingCurve.OutQuint,
        QEasingCurve.OutSine, QEasingCurve.OutExpo, QEasingCurve.OutCirc,
    )
)
_BACK_CURVES = frozenset(int(c) for c in (QEasingCurve.OutBack, QEasingCurve.OutElastic, QEasingCurve.OutBounce))
_BEZIER_FOR = {
    int(QEasingCurve.InOutCubic): Ease.EMPHASIZED,
    int(QEasingCurve.InOutQuad): Ease.IN_OUT,
    int(QEasingCurve.InOutQuart): Ease.IN_OUT,
    int(QEasingCurve.InOutQuint): Ease.IN_OUT,
    int(QEasingCurve.InOutSine): Ease.IN_OUT,
    int(QEasingCurve.InCubic): Ease.ACCELERATE,
    int(QEasingCurve.InQuad): Ease.ACCELERATE,
    int(QEasingCurve.InQuart): Ease.ACCELERATE,
}
_qt_curves = {}


def _qt_ease(curve):
    """A plain function of progress for any QEasingCurve type we have no special case for."""
    key = int(curve)
    ease = _qt_curves.get(key)
    if ease is None:
        qc = QEasingCurve(curve)
        ease = qc.valueForProgress
        _qt_curves[key] = ease
    return ease


def _identity(u):
    return u


def spring_step(y, v, omega, zeta, dt):
    """Advance a damped spring (resting at 0) by `dt` seconds from position y, velocity v.

    The closed-form solution, so it is exact and stable for any dt. Returns (y, v)."""
    if dt <= 0.0:
        return y, v
    if zeta < 0.999:
        wd = omega * math.sqrt(1.0 - zeta * zeta)
        decay = math.exp(-zeta * omega * dt)
        c = math.cos(wd * dt)
        s = math.sin(wd * dt)
        zw = zeta * omega
        return (
            decay * (y * c + ((v + zw * y) / wd) * s),
            decay * (v * c - ((zw * v + omega * omega * y) / wd) * s),
        )
    if zeta > 1.001:
        root = omega * math.sqrt(zeta * zeta - 1.0)
        r1 = -zeta * omega + root
        r2 = -zeta * omega - root
        c2 = (v - r1 * y) / (r2 - r1)
        c1 = y - c2
        e1 = math.exp(r1 * dt)
        e2 = math.exp(r2 * dt)
        return c1 * e1 + c2 * e2, c1 * r1 * e1 + c2 * r2 * e2
    decay = math.exp(-omega * dt)
    k = v + omega * y
    return decay * (y + k * dt), decay * (v - omega * k * dt)


def spring_response(t, response=0.30, damping=0.7):
    """Where a spring released at 0 and aiming for 1 is after `t` seconds (it may overshoot 1).

    For effects that are a pure function of their age (a toast sliding in, a pulse)."""
    if t <= 0.0:
        return 0.0
    y, _ = spring_step(-1.0, 0.0, 2.0 * math.pi / max(0.02, response), damping, t)
    return 1.0 + y


def _back_spring(overshoot, seconds):
    """(damping, omega) of the spring that peaks where QEasingCurve.OutBack(overshoot) does."""
    peak = (4.0 / 27.0) * overshoot ** 3 / (overshoot + 1.0) ** 2   # how far past the target it goes
    peak = min(max(peak, 0.004), 0.6)
    ln = math.log(peak)
    zeta = -ln / math.sqrt(math.pi ** 2 + ln * ln)
    t_peak = 1.0 - 2.0 * overshoot / (3.0 * (overshoot + 1.0))   # fraction of the duration
    wd = math.pi / (max(t_peak, 0.2) * seconds)
    return zeta, wd / math.sqrt(1.0 - zeta * zeta)


# ---------------------------------------------------------------- the clock
class FrameClock(QObject):
    """The heartbeat of every animation: one precise timer that runs only while something needs it.

    Subscribers are callables `fn(now, dt) -> bool`; returning False unsubscribes. `now` is the
    frame's time in seconds (perf_counter based), `dt` the time since the previous frame."""

    def __init__(self):
        super().__init__(QCoreApplication.instance())   # dies with the application, never after it
        self._subs = {}
        # Qt timers only take whole milliseconds (16 ms would tick at 62.5 Hz and slowly drift
        # against a 60 Hz display, 17 ms at 58.8 Hz), so every tick is scheduled on an exact
        # 1/60 s grid instead: a single-shot timer whose delay is measured to the next grid line.
        self._timer = QTimer(self)
        self._timer.setTimerType(Qt.PreciseTimer)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._on_timer)
        self._period = 1.0 / Motion.FPS
        self._due = 0.0
        self._in_frame = False
        self._last = perf_counter()
        self.manual = False        # tests: no timer, advance with step()
        self._manual_now = 0.0
        self.frames = 0
        self.record = False        # diagnostics: keep every frame interval
        self.intervals = []

    def time(self):
        return self._manual_now if self.manual else perf_counter()

    def active(self):
        return bool(self._subs)

    def add(self, fn):
        self._subs[fn] = None
        if not self.manual and not self._in_frame and not self._timer.isActive():
            self._last = now = perf_counter()
            self._due = now + self._period
            self._arm(now)

    def _arm(self, now):
        self._timer.start(max(1, int(round((self._due - now) * 1000.0))))

    def remove(self, fn):
        self._subs.pop(fn, None)
        if not self._subs and self._timer.isActive():
            self._timer.stop()

    def step(self, dt):
        """Advance a manual clock by dt seconds and run one frame (tests)."""
        self._manual_now += dt
        self._run(self._manual_now)

    def _on_timer(self):
        self._run(perf_counter())
        if self._subs and not self.manual and not self._timer.isActive():
            self._due += self._period
            now = perf_counter()
            if self._due < now + 0.002:
                # a slow frame: skip to the next grid line instead of firing a burst to catch up
                self._due += (int((now + 0.002 - self._due) / self._period) + 1) * self._period
            self._arm(now)

    def _run(self, now):
        dt = now - self._last
        self._last = now
        self.frames += 1
        if self.record:
            self.intervals.append(dt)
        self._in_frame = True       # a callback that subscribes more work must not re-time the grid
        for fn in list(self._subs):
            if fn not in self._subs:
                continue  # removed by an earlier callback in this very frame
            try:
                keep = fn(now, dt)
            except RuntimeError as error:  # the widget behind it was deleted: just forget it
                if "deleted" not in str(error):
                    traceback.print_exc(file=sys.stderr)
                keep = False
            except Exception:
                traceback.print_exc(file=sys.stderr)
                keep = False
            if keep is False:
                self._subs.pop(fn, None)
        self._in_frame = False
        if not self._subs and self._timer.isActive():
            self._timer.stop()

    def report(self):
        """Frame statistics of the recorded run: count, mean/p95/max interval in ms."""
        data = sorted(self.intervals[1:])
        if not data:
            return {}
        return {
            "frames": len(data),
            "mean_ms": 1000.0 * sum(data) / len(data),
            "p95_ms": 1000.0 * data[int(len(data) * 0.95) - 1],
            "max_ms": 1000.0 * data[-1],
        }


class Ticker:
    """Calls `fn(now, dt)` once per frame (or at most `fps` times a second) while running.

    For effects that never settle on a value (breathing glows, level meters). It rides the shared
    clock, so it costs nothing while stopped. Return False from `fn` to stop."""

    def __init__(self, fn, fps=0):
        self._fn = fn
        self._gap = (1.0 / fps) if fps else 0.0
        self._running = False
        self._last = 0.0
        self._cb = self._frame

    @property
    def running(self):
        return self._running

    def start(self):
        if not self._running:
            self._running = True
            clock = Motion.clock()
            self._last = clock.time()
            clock.add(self._cb)

    def stop(self):
        if self._running:
            self._running = False
            Motion.clock().remove(self._cb)

    def _frame(self, now, _dt):
        if self._gap and now - self._last < self._gap - 0.0035:
            return True   # not this frame
        dt = now - self._last
        self._last = now
        if self._fn(now, dt) is False:
            self._running = False
            return False
        return True


# ---------------------------------------------------------------- the animated number
_IDLE, _TWEEN, _SPRING = 0, 1, 2


class Glide(QObject):
    """An animated float. `to()` eases it to a target, `spring()` springs it, `set()` jumps,
    `.value` reads it, `.changed` fires on every step."""

    changed = pyqtSignal(float)

    def __init__(self, value=0.0, parent=None):
        super().__init__(parent)
        self._value = float(value)
        self._target = float(value)
        self._vel = 0.0              # units per second
        self._mode = _IDLE
        self._t_last = 0.0
        # spring
        self._omega = 1.0
        self._zeta = 1.0
        self._scale = 1.0
        # tween
        self._x0 = self._dx = self._dur = self._t0 = self._carry = 0.0
        self._ease = _identity
        self._cb = self._advance      # the one bound method the clock holds on to

    # ------------------------------------------------------------ reading
    @property
    def value(self):
        return self._value

    @property
    def target(self):
        return self._target

    @property
    def velocity(self):
        return self._vel

    def animating(self):
        return self._mode != _IDLE

    # ------------------------------------------------------------ driving
    def set(self, value):
        """Jump straight to a value (stops any animation in flight)."""
        self._halt()
        self._value = self._target = float(value)
        self._vel = 0.0
        self.changed.emit(self._value)

    def stop(self):
        """Freeze where it is."""
        self._halt()
        self._target = self._value
        self._vel = 0.0

    def to(self, target, duration=Motion.BASE, curve=QEasingCurve.OutCubic, overshoot=None):
        """Ease toward `target` in about `duration` ms. Re-aiming at the same target is a no-op.

        Decelerating curves (the default) run as a critically damped spring, QEasingCurve.OutBack as
        a spring that overshoots a little, both keep their momentum if re-aimed in mid-air. Other
        curves, a `Bezier` or a callable, are timed tweens that also carry the momentum over."""
        target = float(target)
        if target == self._target and (self._value == target or self._mode != _IDLE):
            return
        duration = ms(duration)
        if duration <= 0:
            self.set(target)
            return
        seconds = duration / 1000.0
        kind = None if callable(curve) or isinstance(curve, QEasingCurve) else int(curve)
        if kind in _SPRING_CURVES:
            self._start_spring(target, 9.0 / seconds, 1.0)
        elif kind in _BACK_CURVES:
            zeta, omega = _back_spring(1.70158 if overshoot is None else float(overshoot), seconds)
            self._start_spring(target, omega, zeta)
        else:
            if callable(curve):
                ease = curve
            elif isinstance(curve, QEasingCurve):
                ease = curve.valueForProgress
            elif kind == int(QEasingCurve.Linear):
                ease = _identity
            else:
                ease = _BEZIER_FOR.get(kind) or _qt_ease(curve)
            self._start_tween(target, seconds, ease, carry=ease is not _identity)

    def spring(self, target, response=0.26, damping=0.9):
        """Spring toward `target` (see `Spring` for sensible pairs). Keeps position and velocity."""
        target = float(target)
        if target == self._target and (self._value == target or self._mode != _IDLE):
            return
        if not Motion.enabled:
            self.set(target)
            return
        self._start_spring(target, 2.0 * math.pi / max(0.02, response), clamp(damping, 0.2, 2.0))

    def kick(self, velocity, response=0.26, damping=0.7):
        """Give it a shove (units per second); it springs back to where it is aiming."""
        if not Motion.enabled:
            return
        self._vel += float(velocity)
        self._start_spring(self._target, 2.0 * math.pi / max(0.02, response), clamp(damping, 0.2, 2.0), force=True)

    # ------------------------------------------------------------ internals
    def _halt(self):
        if self._mode != _IDLE:
            self._mode = _IDLE
            Motion.clock().remove(self._cb)

    def _begin(self, mode):
        clock = Motion.clock()
        self._mode = mode
        self._t_last = clock.time()
        clock.add(self._cb)

    def _start_spring(self, target, omega, zeta, force=False):
        self._target = target
        self._omega = omega
        self._zeta = zeta
        self._scale = max(abs(self._value - target), abs(self._vel) / omega, 1e-9)
        if self._mode != _SPRING or force:
            self._begin(_SPRING)
        else:
            self._t_last = Motion.clock().time()

    def _start_tween(self, target, seconds, ease, carry):
        delta = target - self._value
        self._x0 = self._value
        self._dx = delta
        self._dur = seconds
        self._ease = ease
        # momentum from whatever was moving before, blended out by the end of the tween
        limit = 2.0 * abs(delta)
        self._carry = max(-limit, min(limit, self._vel * seconds)) if carry else 0.0
        self._target = target
        self._begin(_TWEEN)
        self._t0 = self._t_last

    def _advance(self, now, _dt):
        old = self._value
        if self._mode == _SPRING:
            dt = now - self._t_last
            self._t_last = now
            if dt <= 0.0:
                return True
            y, v = spring_step(old - self._target, self._vel, self._omega, self._zeta, dt)
            if abs(y) <= 5e-4 * self._scale and abs(v) <= 2e-3 * self._scale * self._omega:
                return self._finish()
            self._value = self._target + y
            self._vel = v
        elif self._mode == _TWEEN:
            u = (now - self._t0) / self._dur
            if u >= 1.0:
                return self._finish()
            dt = now - self._t_last
            self._t_last = now
            self._value = self._x0 + self._dx * self._ease(u) + self._carry * u * (1.0 - u) ** 2
            self._vel = (self._value - old) / dt if dt > 1e-6 else self._vel
        else:
            return False
        self.changed.emit(self._value)
        return True

    def _finish(self):
        # unsubscribe *before* announcing the last value: a slot may start the next animation right away
        self._mode = _IDLE
        Motion.clock().remove(self._cb)
        self._value = self._target
        self._vel = 0.0
        self.changed.emit(self._value)
        return True
