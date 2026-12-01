"""按键防抖、短按判定与长按连发。

判定只看两个时间点：**按下那一刻**和**松手那一刻**。

  · 按下 → 立刻执行一次「单击动作」（手感不受影响）
  · 按下后超过 HOLD_DELAY 还没松手 → 说明是按住，改用「长按动作」按固定间隔持续触发
  · 松手 → 立刻停，不再触发
  · 快速连点 → 每次按下各执行一次单击动作，互不影响
  · 需要防误触的键可改成「连按两下才触发」，见下面的 DoubleTapGate

典型用法（方向键）：

  按一下、很快松手      → 1 次方向键（翻一页 / 移动一格）
  按住不放、慢慢松手    → 先 1 次方向键，0.3 秒后转成鼠标滚轮持续滚动，松手即停
  快速连点 3 次          → 3 次方向键

连发节奏完全由我们控制，与固件重发频率无关，因此均匀可预期。
同一按下在 DEBOUNCE 内重复到达（ETW 偶尔重复上报）只合并，不重复执行。

实测这台遥控器按住期间**一条报告都不发**，只在松手时发一次「全部松开」，
所以连发必须一直持续到松手报告为止，不能靠「报告间隔变长」判断松手。
松手报告万一丢了，靠 MAX_HOLD 兜底，不会无限滚下去。
"""

import threading
import time

# 同一按下在 DEBOUNCE 内重复到达，只合并、不重复执行
DEBOUNCE = 0.04
# 按下后多久还没松手就算「按住」，开始走长按动作：要明显长于「点一下」的时长
HOLD_DELAY = 0.32
# 长按动作是按键时（方向键、音量）的连发间隔，0.055 秒约 18 次/秒
REPEAT_INTERVAL = 0.055
# 长按动作是滚轮时的间隔：滚轮一次就是一格，节奏放慢才细腻
SCROLL_INTERVAL = 0.10
# 单次按住最长持续时长，防手滑压住键或松手报告丢失
MAX_HOLD = 60.0
# 一次判到多个待发点时最多补几次，避免线程被卡住后突然暴冲
MAX_CATCHUP = 3
# 按住超过这个时长才在日志里留一行统计
STATS_MIN_HOLD = 0.30


class _Held:
    __slots__ = ("button", "label", "action", "hold_action", "pressed_at",
                 "last_report", "reports", "next_fire", "repeatable", "fired",
                 "uses_scroll")

    def __init__(self):
        self.button = None
        self.label = ""
        self.action = None
        self.hold_action = None
        self.pressed_at = 0.0
        self.last_report = 0.0
        self.reports = 0
        self.next_fire = 0.0
        self.repeatable = False
        self.fired = 0
        self.uses_scroll = False


class HoldRepeater:
    """把「按下 / 按住 / 松手」翻译成确定的动作节奏。"""

    def __init__(self, dispatch, on_stats=None,
                 repeat_delay=None, repeat_interval=None,
                 scroll_interval=None):
        self._dispatch = dispatch
        self._on_stats = on_stats
        self._delay = float(HOLD_DELAY if repeat_delay is None else repeat_delay)
        self._interval = max(0.02, float(
            REPEAT_INTERVAL if repeat_interval is None else repeat_interval))
        self._scroll = max(0.04, float(
            SCROLL_INTERVAL if scroll_interval is None else scroll_interval))
        self._held = {}
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True,
                                        name="hold-repeat")
        self._thread.start()

    # ---------- 对外接口 ----------

    def close(self):
        self._stop.set()
        self._wake.set()
        with self._lock:
            items = list(self._held.values())
            self._held.clear()
        for held in items:
            self._stats(held)

    def set_interval(self, value):
        """运行中调整按键连发间隔。"""
        try:
            self._interval = max(0.02, float(value))
        except (TypeError, ValueError):
            return
        self._wake.set()

    def set_scroll_interval(self, value):
        """运行中调整滚轮滚动间隔（界面上的按住滚动速度）。"""
        try:
            self._scroll = max(0.04, float(value))
        except (TypeError, ValueError):
            return
        self._wake.set()

    def press(self, button, label, action, repeatable=False, hold_action=None):
        """收到「按下」。

        action       —— 单击动作，按下立刻执行一次
        hold_action  —— 按住超过 HOLD_DELAY 后改用这个动作反复触发，
                        不给就等于 action（行为与单击一致）
        """
        now = time.monotonic()
        first = False
        with self._lock:
            held = self._held.get(button)
            if held is not None and now - held.last_report > MAX_HOLD:
                self._held.pop(button, None)
                held = None
            if held is None:
                held = _Held()
                held.button = button
                held.label = label
                held.action = action
                held.hold_action = hold_action or action
                held.uses_scroll = _is_scroll(held.hold_action)
                held.pressed_at = now
                held.last_report = now
                held.reports = 1
                held.repeatable = bool(repeatable)
                held.next_fire = now + self._delay
                held.fired = 1
                self._held[button] = held
                first = True
            else:
                # 同一次按住的后续报告：只续期，不再执行
                if now - held.last_report >= DEBOUNCE:
                    held.reports += 1
                held.last_report = now
                held.action = action
                held.hold_action = hold_action or action
                held.uses_scroll = _is_scroll(held.hold_action)
                held.repeatable = bool(repeatable)
        if first:
            self._dispatch(button, label, action, False)
        self._wake.set()

    def release(self, button):
        """收到「松手」：立刻结束，不再触发。"""
        now = time.monotonic()
        with self._lock:
            held = self._held.pop(button, None)
        if held is not None:
            self._stats(held, now)

    def release_all(self):
        with self._lock:
            items = list(self._held.values())
            self._held.clear()
        now = time.monotonic()
        for held in items:
            self._stats(held, now)

    def held_buttons(self):
        with self._lock:
            return list(self._held)

    # ---------- 内部 ----------

    def _stats(self, held, ended_at=None):
        if not held or self._on_stats is None:
            return
        seconds = (ended_at or held.last_report) - held.pressed_at
        if seconds < STATS_MIN_HOLD:
            return
        if held.reports <= 1 and held.fired <= 1:
            return
        try:
            self._on_stats(held.button, held.label, seconds, held.reports,
                           held.fired)
        except Exception:
            pass

    def _loop(self):
        while not self._stop.is_set():
            now = time.monotonic()
            due = []
            finished = []
            with self._lock:
                for button in list(self._held):
                    held = self._held[button]
                    if now - held.pressed_at >= MAX_HOLD:
                        # 压住了 60 秒，或者松手报告丢了：兜底结束，别一直滚下去
                        self._held.pop(button, None)
                        finished.append(held)
                        continue
                    if not held.repeatable:
                        continue
                    if now - held.pressed_at < self._delay:
                        continue
                    if now < held.next_fire:
                        continue
                    interval = self._scroll if held.uses_scroll else self._interval
                    count = 0
                    while held.next_fire <= now and count < MAX_CATCHUP:
                        due.append((held.button, held.label, held.hold_action))
                        held.next_fire += interval
                        held.fired += 1
                        count += 1
                    if held.next_fire <= now:
                        held.next_fire = now + interval
            for button, label, action in due:
                self._dispatch(button, label, action, True)
            for held in finished:
                self._stats(held, now)
            self._wake.wait(0.01)
            self._wake.clear()


# 连按两次的判定窗口：两次「按下」的间隔不超过这个时长才算双击
DOUBLE_TAP_WINDOW = 0.6


class DoubleTapGate:
    """把某个键从「按一下」升格成「连按两下才触发」。

    为什么不用组合键防误触：遥控器是独立硬件，物理键盘根本产生不了它的
    按键事件，所以不存在和键盘快捷键撞车的问题。真正要防的是手指蹭一下——
    蹭一下很常见，连着蹭两下几乎不可能，这正是双击的价值。

    第一次按下只记账、不执行；窗口内第二次按下才返回 True。
    超时的那次按下不会丢，它会变成新的「第一次」。
    """

    def __init__(self, window=None):
        self._window = float(DOUBLE_TAP_WINDOW if window is None else window)
        self._last = {}
        self._lock = threading.Lock()

    @property
    def window(self):
        return self._window

    def set_window(self, value):
        try:
            seconds = float(value)
        except (TypeError, ValueError):
            return
        with self._lock:
            self._window = max(0.15, min(2.0, seconds))

    def press(self, button):
        """收到一次「按下」。返回 True 表示凑成双击，可以执行动作了。"""
        now = time.monotonic()
        window = self._window
        with self._lock:
            # 顺手清掉早就过期的记录，字典不会越攒越多
            for stale in [b for b, t in self._last.items() if now - t > window * 4]:
                self._last.pop(stale, None)
            last = self._last.pop(button, None)
            if last is not None and now - last <= window:
                return True
            self._last[button] = now
            return False

    def reset(self):
        with self._lock:
            self._last.clear()


def _is_scroll(action):
    """这个动作是不是鼠标滚轮？滚轮要用单独的节奏。"""
    if not isinstance(action, dict):
        return False
    if (action.get("type") or "").strip().lower() != "mouse":
        return False
    name = str(action.get("value") or "").split(":", 1)[0].strip().lower()
    return name.startswith("scroll")
