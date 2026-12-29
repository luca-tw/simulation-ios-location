import asyncio
import logging
import math
import random
import time

from app.services import location

logger = logging.getLogger(__name__)

SPEED_KMH = {
    "walk": 6.0,
    "bike": 18.0,
    "scooter": 60.0,
    "car": 120.0,
    "hsr": 230.0,
}

TICK_SECONDS = 0.2
# 靜止時定期把目前位置重送給手機，避免連線閒置太久後手機回到真實位置
KEEPALIVE_SECONDS = 3.0
_EARTH_R_M = 6_371_000.0


CUSTOM_SPEED_MIN_KMH = 1.0
CUSTOM_SPEED_MAX_KMH = 300.0

# 變速：實際速度在設定值的 VARY_MIN_FACTOR ~ 100% 之間緩慢浮動，永遠不超過設定值
VARY_MIN_FACTOR = 0.7
VARY_AVG_FACTOR = (VARY_MIN_FACTOR + 1.0) / 2


def resolve_speed_kmh(move_type: str, speed_kmh=None) -> float:
    """回傳這次移動的速度上限 (km/h)。instant 回傳 0。"""
    if move_type == "instant":
        return 0.0
    if move_type == "custom":
        try:
            value = float(speed_kmh)
        except (TypeError, ValueError):
            raise ValueError("自訂速度格式錯誤")
        if not (CUSTOM_SPEED_MIN_KMH <= value <= CUSTOM_SPEED_MAX_KMH):
            raise ValueError(
                f"自訂速度需介於 {CUSTOM_SPEED_MIN_KMH:g} ~ {CUSTOM_SPEED_MAX_KMH:g} km/h"
            )
        return value
    if move_type in SPEED_KMH:
        return SPEED_KMH[move_type]
    raise ValueError(f"不支援的移動模式: {move_type}")


class _SpeedVariator:
    """產生 VARY_MIN_FACTOR ~ 1.0 之間平滑變化的速度倍率（像真人忽快忽慢）。"""

    def __init__(self, enabled: bool) -> None:
        self.enabled = enabled
        self.factor = random.uniform(VARY_MIN_FACTOR, 1.0) if enabled else 1.0
        self.goal = self.factor
        self.hold = 0.0

    def next(self, dt: float) -> float:
        if not self.enabled:
            return 1.0
        self.hold -= dt
        if self.hold <= 0:
            self.goal = random.uniform(VARY_MIN_FACTOR, 1.0)
            self.hold = random.uniform(3.0, 9.0)
        # 逐步往目標靠近，避免速度瞬間跳動
        self.factor += (self.goal - self.factor) * min(1.0, dt * 0.7)
        self.factor = max(VARY_MIN_FACTOR, min(1.0, self.factor))
        return self.factor


def _haversine_m(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlmb = math.radians(lng2 - lng1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlmb / 2) ** 2
    return 2 * _EARTH_R_M * math.asin(math.sqrt(a))


def _step_toward(lat: float, lng: float, target_lat: float, target_lng: float, step_m: float) -> tuple:
    remaining = _haversine_m(lat, lng, target_lat, target_lng)
    if remaining <= step_m or remaining == 0:
        return target_lat, target_lng, True
    ratio = step_m / remaining
    return lat + (target_lat - lat) * ratio, lng + (target_lng - lng) * ratio, False


def _nearest_on_route(lat: float, lng: float, points: list) -> tuple:
    """回傳 (segment_index, proj_lat, proj_lng, distance_m)：目前位置投影到路徑上最近的點。

    segment_index i 代表最近點落在 points[i] -> points[i+1] 這段上。
    使用以目前位置為原點的等距圓柱近似，短距離足夠精確。
    """
    cos_lat = math.cos(math.radians(lat))
    best = None
    for i in range(len(points) - 1):
        a, b = points[i], points[i + 1]
        ax, ay = (a["lng"] - lng) * cos_lat, a["lat"] - lat
        bx, by = (b["lng"] - lng) * cos_lat, b["lat"] - lat
        dx, dy = bx - ax, by - ay
        seg_len2 = dx * dx + dy * dy
        t = 0.0 if seg_len2 == 0 else max(0.0, min(1.0, -(ax * dx + ay * dy) / seg_len2))
        p_lat = a["lat"] + (b["lat"] - a["lat"]) * t
        p_lng = a["lng"] + (b["lng"] - a["lng"]) * t
        d = _haversine_m(lat, lng, p_lat, p_lng)
        if best is None or d < best[3]:
            best = (i, p_lat, p_lng, d)
    return best


class _MovementState:
    def __init__(self) -> None:
        self.mode: str = "idle"  # idle | moving | playing_route
        self.move_type: str = "instant"
        self.speed_kmh: float = 0.0
        self.vary: bool = False
        self.current_lat: float = None
        self.current_lng: float = None
        self.target_lat: float = None
        self.target_lng: float = None
        self.route_points: list = []
        self.route_index: int = 0
        self.last_error: str = None
        self.error_seq: int = 0
        self.task: asyncio.Task = None
        # 目前手機上是否維持著模擬位置（keepalive 只在 True 時重送）
        self.holding: bool = False
        self.keepalive_task: asyncio.Task = None
        self._lock: asyncio.Lock = None

    def lock(self) -> asyncio.Lock:
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock

    def set_error(self, message: str) -> None:
        self.last_error = message
        self.error_seq += 1

    def snapshot(self, include_route: bool = False) -> dict:
        data = self._snapshot()
        if include_route:
            data["route_points"] = list(self.route_points) if self.mode == "playing_route" else []
        return data

    def _snapshot(self) -> dict:
        return {
            "mode": self.mode,
            "move_type": self.move_type,
            "speed_kmh": self.speed_kmh,
            "vary": self.vary,
            # 變速時的平均速度，給前端估算剩餘時間用
            "avg_speed_kmh": self.speed_kmh * (VARY_AVG_FACTOR if self.vary else 1.0),
            "current": None if self.current_lat is None else {"lat": self.current_lat, "lng": self.current_lng},
            "target": None if self.target_lat is None else {"lat": self.target_lat, "lng": self.target_lng},
            "route_length": len(self.route_points),
            "route_index": self.route_index,
            "last_error": self.last_error,
            "error_seq": self.error_seq,
        }


_state = _MovementState()


async def _apply_to_device(lat: float, lng: float) -> None:
    await location._session.apply_when_connected("set", lat, lng)
    _state.holding = True
    _ensure_keepalive()


def _ensure_keepalive() -> None:
    task = _state.keepalive_task
    if task is None or task.done():
        _state.keepalive_task = asyncio.create_task(_keepalive_loop())


async def _keepalive_loop() -> None:
    """靜止時每隔幾秒把目前位置再送一次。

    模擬位置一段時間沒有更新、連線閒置時，手機可能會跳回真實位置；
    定期重送可以讓連線保持活動，位置也會被重新套用。
    """
    while True:
        await asyncio.sleep(KEEPALIVE_SECONDS)
        if not _state.holding or _state.current_lat is None:
            continue
        # 移動或播放中本來就持續在送位置，不需要重送
        if _state.task is not None and not _state.task.done():
            continue
        if not location._session.connected:
            # 斷線後手機已回到真實位置，重新連線時不要自動把舊的模擬位置送回去
            _state.holding = False
            continue
        try:
            async with _state.lock():
                await location._session.apply_when_connected("set", _state.current_lat, _state.current_lng)
        except Exception as e:
            logger.error(f"保持定位失敗: {e}")
            _state.holding = False
            _state.set_error(f"保持定位失敗，手機可能已回到真實位置：{e}")


async def _cancel_current_task() -> None:
    task = _state.task
    _state.task = None
    if task is None or task.done():
        return
    task.cancel()
    try:
        await asyncio.wait_for(asyncio.shield(task), timeout=0.5)
    except (asyncio.CancelledError, asyncio.TimeoutError, Exception):
        pass


async def _run_move_to(target_lat: float, target_lng: float) -> None:
    variator = _SpeedVariator(_state.vary)
    last = time.monotonic()
    try:
        while True:
            await asyncio.sleep(TICK_SECONDS)
            now = time.monotonic()
            dt = now - last
            last = now

            if _state.current_lat is None:
                _state.current_lat, _state.current_lng = target_lat, target_lng

            step = _state.speed_kmh / 3.6 * variator.next(dt) * dt
            new_lat, new_lng, arrived = _step_toward(
                _state.current_lat, _state.current_lng, target_lat, target_lng, step
            )
            async with _state.lock():
                await _apply_to_device(new_lat, new_lng)
            _state.current_lat, _state.current_lng = new_lat, new_lng

            if arrived:
                _state.mode = "idle"
                _state.target_lat = None
                _state.target_lng = None
                return
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.error(f"移動 task 失敗: {e}")
        _state.set_error(str(e))
        _state.mode = "idle"
        _state.target_lat = None
        _state.target_lng = None


async def _run_play_route(points: list, entry_point: dict = None) -> None:
    variator = _SpeedVariator(_state.vary)
    last = time.monotonic()

    if _state.current_lat is None and points:
        # 先送到手機成功後才更新目前位置，避免失敗時畫面顯示手機沒去過的地方
        try:
            async with _state.lock():
                await _apply_to_device(points[0]["lat"], points[0]["lng"])
        except Exception as e:
            logger.error(f"路徑起始設定失敗: {e}")
            _state.set_error(str(e))
            _state.mode = "idle"
            return
        _state.current_lat, _state.current_lng = points[0]["lat"], points[0]["lng"]

    try:
        while _state.route_index < len(points):
            if entry_point is not None:
                # 先走到路徑上最近的投影點，再沿路徑繼續
                target, entry_point = entry_point, None
                is_entry = True
            else:
                target = points[_state.route_index]
                is_entry = False
            target_lat, target_lng = target["lat"], target["lng"]
            _state.target_lat, _state.target_lng = target_lat, target_lng

            while True:
                await asyncio.sleep(TICK_SECONDS)
                now = time.monotonic()
                dt = now - last
                last = now

                step = _state.speed_kmh / 3.6 * variator.next(dt) * dt
                new_lat, new_lng, arrived = _step_toward(
                    _state.current_lat, _state.current_lng, target_lat, target_lng, step
                )
                async with _state.lock():
                    await _apply_to_device(new_lat, new_lng)
                _state.current_lat, _state.current_lng = new_lat, new_lng
                if arrived:
                    break

            if not is_entry:
                _state.route_index += 1

        _state.mode = "idle"
        _state.target_lat = None
        _state.target_lng = None
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.error(f"路徑播放 task 失敗: {e}")
        _state.set_error(str(e))
        _state.mode = "idle"
        _state.target_lat = None
        _state.target_lng = None


async def _start_move_coro(lat: float, lng: float, move_type: str, speed_kmh: float, vary: bool) -> None:
    await _cancel_current_task()
    _state.last_error = None
    _state.move_type = move_type
    _state.speed_kmh = speed_kmh
    _state.vary = vary and move_type != "instant"

    if move_type == "instant" or _state.current_lat is None:
        async with _state.lock():
            await _apply_to_device(lat, lng)
        _state.current_lat, _state.current_lng = lat, lng
        if move_type == "instant":
            _state.mode = "idle"
            _state.target_lat = None
            _state.target_lng = None
            return

    _state.mode = "moving"
    _state.target_lat, _state.target_lng = lat, lng
    _state.task = asyncio.create_task(_run_move_to(lat, lng))


async def _start_route_coro(points: list, move_type: str, start_from: str, speed_kmh: float, vary: bool) -> None:
    await _cancel_current_task()
    _state.last_error = None
    _state.move_type = move_type
    _state.speed_kmh = speed_kmh
    _state.vary = vary and move_type != "instant"
    _state.route_points = points
    _state.route_index = 0
    _state.mode = "playing_route"

    entry_point = None
    if start_from == "nearest" and _state.current_lat is not None:
        seg_i, p_lat, p_lng, dist = _nearest_on_route(_state.current_lat, _state.current_lng, points)
        logger.info(f"從路徑最近點開始: segment {seg_i}, 距離 {dist:.1f}m")
        _state.route_index = seg_i + 1
        entry_point = {"lat": p_lat, "lng": p_lng}

    if move_type == "instant":
        if points:
            last = points[-1]
            async with _state.lock():
                await _apply_to_device(last["lat"], last["lng"])
            _state.current_lat, _state.current_lng = last["lat"], last["lng"]
            _state.route_index = len(points)
        _state.mode = "idle"
        return

    _state.task = asyncio.create_task(_run_play_route(points, entry_point))


async def _stop_coro() -> None:
    await _cancel_current_task()
    _state.mode = "idle"
    _state.target_lat = None
    _state.target_lng = None


async def _set_instant_coro(lat: float, lng: float) -> None:
    await _cancel_current_task()
    logger.info(f"instant jump -> {lat}, {lng}")
    try:
        async with _state.lock():
            await _apply_to_device(lat, lng)
    except Exception as e:
        logger.error(f"instant jump 失敗: {e}")
        raise
    _state.current_lat, _state.current_lng = lat, lng
    _state.mode = "idle"
    _state.target_lat = None
    _state.target_lng = None
    _state.last_error = None
    logger.info("instant jump 完成")


def start_move(lat: float, lng: float, move_type: str, speed_kmh=None, vary: bool = False) -> dict:
    speed = resolve_speed_kmh(move_type, speed_kmh)
    location.require_connected()
    location._run_async(_start_move_coro(lat, lng, move_type, speed, bool(vary)))
    return _state.snapshot()


def start_route(points: list, move_type: str, start_from: str = "start", speed_kmh=None, vary: bool = False) -> dict:
    speed = resolve_speed_kmh(move_type, speed_kmh)
    if start_from not in ("start", "nearest"):
        raise ValueError(f"不支援的起點模式: {start_from}")
    cleaned = []
    for p in points or []:
        try:
            cleaned.append({"lat": float(p["lat"]), "lng": float(p["lng"])})
        except (TypeError, ValueError, KeyError):
            continue
    if len(cleaned) < 2:
        raise ValueError("路徑至少需要 2 個點")
    location.require_connected()
    location._run_async(_start_route_coro(cleaned, move_type, start_from, speed, bool(vary)))
    return _state.snapshot()


async def _set_speed_coro(move_type: str, speed_kmh: float) -> None:
    _state.speed_kmh = speed_kmh
    _state.move_type = move_type


def set_speed(speed_kmh=None, mode: str = None) -> dict:
    """移動／播放中即時調整速度（移動迴圈每個 tick 都會重新讀取 _state.speed_kmh）。

    mode 給預設模式（walk/bike/...）就用該模式速度，否則用 speed_kmh 當自訂速度。
    """
    move_type = mode if mode in SPEED_KMH else "custom"
    speed = resolve_speed_kmh(move_type, speed_kmh)
    if _state.mode not in ("moving", "playing_route"):
        raise ValueError("目前沒有在移動或播放路徑")
    location._run_async(_set_speed_coro(move_type, speed))
    return _state.snapshot()


def release() -> None:
    """清除模擬位置後呼叫，停止 keepalive 重送。"""
    _state.holding = False


def stop() -> dict:
    location._run_async(_stop_coro())
    return _state.snapshot()


def set_instant(lat: float, lng: float) -> dict:
    location.require_connected()
    location._run_async(_set_instant_coro(lat, lng))
    return _state.snapshot()


def status(include_route: bool = False) -> dict:
    return _state.snapshot(include_route)
