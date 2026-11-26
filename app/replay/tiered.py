"""双层缓存代理演示模型。

链路：值班员 → 外层代理(outer TTL) → 内层代理(inner TTL) → 模拟源站 Origin。

严格实现以下演示语义（与页面 /demo/tiered/* 一一对应）：

1. 任一层持有**有效副本**时就地应答，不向上游发请求。
2. 副本**过期**（或缺失）时向上游核验：过期副本携带**本层构建号**作为
   核验凭据；上游持有相同构建号回 ``304``，构建号不同或询问方没有副本时
   回 ``200`` 完整应答。
3. 内层每次收到源站应答（无论 ``200`` 还是 ``304``），都按**内层自身 TTL**
   重新计时。
4. 即使源站对内层回了 ``304``，内层仍要把“外层携带的构建号”与自己当前
   版本比较；两者不同就必须给外层完整 ``200``（不能把源站的 304 直接转手）。
5. 外层写入（200）或续期（304）时，有效期取
   ``min(外层自身 TTL, 内层应答中的剩余有效期)``。
6. 每次查询最多访问源站一次（外层只访问内层，绝不直连源站）。

所有时间都走显式 :class:`VirtualClock`，只有外部调用 ``advance`` 才推进，
因此页面上的“剩余有效期”是确定、可复现的。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Optional

from .engine import Origin, VirtualClock
from .errors import ReplayError

# 层副本状态。
EMPTY = "empty"      # 从未写入 / 无副本
FRESH = "fresh"      # now < stored_at + ttl
EXPIRED = "expired"  # now >= stored_at + ttl（边界即过期，与单层演示一致）


@dataclass
class _Entry:
    """某一层持有的缓存副本。``ttl`` 是该次写入时确定的实际有效期。"""

    version: str
    stored_at: int
    ttl: int

    @property
    def expires_at(self) -> int:
        return self.stored_at + self.ttl

    def state(self, now: int) -> str:
        return FRESH if now < self.expires_at else EXPIRED

    def remaining(self, now: int) -> int:
        """剩余有效期（秒），不为负；整数虚拟时钟下有效副本至少剩 1s。"""
        return max(0, self.expires_at - now)


def _check_ttl(value: Any, label: str) -> int:
    try:
        ttl = int(value)
    except (TypeError, ValueError) as exc:
        raise ReplayError(f"{label} 必须是正整数秒") from exc
    if ttl <= 0:
        raise ReplayError(f"{label} 必须为正整数秒")
    return ttl


class TieredCacheDemo:
    """双层代理 + 内层背后的模拟源站，持有进程内演示状态。"""

    def __init__(
        self,
        outer_ttl: int = 10,
        inner_ttl: int = 30,
        initial_version: str = "build-1",
        clock: Optional[VirtualClock] = None,
    ) -> None:
        self.clock = clock or VirtualClock(start=0)
        self.origin = Origin(str(initial_version).strip() or "build-1")
        self.outer_ttl = _check_ttl(outer_ttl, "外层 TTL")
        self.inner_ttl = _check_ttl(inner_ttl, "内层 TTL")
        self.outer_entry: Optional[_Entry] = None
        self.inner_entry: Optional[_Entry] = None
        # 累计回源次数（供页面/测试核对“每次查询至多回源一次”）。
        self.origin_calls_total = 0

    # -- 状态变更 -----------------------------------------------------------

    def deploy(self, version: Optional[str] = None) -> str:
        """源站换版；两层缓存都不动（陈旧副本正是演示对象）。"""
        return self.origin.deploy(version)

    def advance(self, seconds: int) -> int:
        return self.clock.advance(int(seconds))

    # -- 快照 ---------------------------------------------------------------

    def _layer_snapshot(self, entry: Optional[_Entry], configured_ttl: int) -> Dict[str, Any]:
        now = self.clock.now
        if entry is None:
            return {
                "state": EMPTY,
                "version": None,
                "stored_at": None,
                "expires_at": None,
                "effective_ttl": None,
                "remaining": 0,
                "configured_ttl": configured_ttl,
            }
        return {
            "state": entry.state(now),
            "version": entry.version,
            "stored_at": entry.stored_at,
            "expires_at": entry.expires_at,
            "effective_ttl": entry.ttl,
            "remaining": entry.remaining(now),
            "configured_ttl": configured_ttl,
        }

    def snapshot(self) -> Dict[str, Any]:
        return {
            "clock": self.clock.now,
            "origin": {"version": self.origin.version},
            "outer": self._layer_snapshot(self.outer_entry, self.outer_ttl),
            "inner": self._layer_snapshot(self.inner_entry, self.inner_ttl),
            "origin_calls_total": self.origin_calls_total,
        }

    # -- 源站跳 -------------------------------------------------------------

    def _call_origin(self, validator: Optional[str]) -> tuple[int, str]:
        """模拟“内层 → 源站”的一次（条件）请求，返回 (HTTP 状态, 当前构建号)。"""
        self.origin_calls_total += 1
        current = self.origin.version
        if validator is not None and validator == current:
            return 304, current
        return 200, current

    # -- 内层处理 -----------------------------------------------------------

    def _inner_answer(self, validator: Optional[str]) -> Dict[str, Any]:
        """处理一个到达内层的请求。

        ``validator`` 是询问方（外层或直查页面）携带的构建号；``None`` 表示
        无条件普通 GET。返回结构化处理结果（含给询问方的状态与剩余有效期）。
        """
        now = self.clock.now
        before_state = EMPTY if self.inner_entry is None else self.inner_entry.state(now)
        before_version = None if self.inner_entry is None else self.inner_entry.version

        # 内层有有效副本：直接用副本应答，不回源、不重新计时。
        if before_state == FRESH:
            assert self.inner_entry is not None
            remaining = self.inner_entry.remaining(now)
            if validator is not None and validator == self.inner_entry.version:
                answer_status = 304
            else:
                answer_status = 200
            return {
                "reached": True,
                "before_state": FRESH,
                "before_version": before_version,
                "hit": True,
                "answer_status": answer_status,
                "version": self.inner_entry.version,
                "remaining": remaining,
                "renewed_self": False,
                "origin_called": False,
                "origin_validator": None,
                "origin_status": None,
            }

        # 无副本或已过期：内层带“本层”构建号（仅过期副本有）回源核验。
        origin_validator = before_version if before_state == EXPIRED else None
        origin_status, current_version = self._call_origin(origin_validator)

        # 内层收到源站答复（200/304 都）按自身 TTL 重新计时。
        self.inner_entry = _Entry(current_version, now, self.inner_ttl)

        # 再决定给询问方 304 还是完整 200 —— 比较的是“询问方的构建号”。
        if validator is not None and validator == current_version:
            answer_status = 304
        else:
            answer_status = 200

        return {
            "reached": True,
            "before_state": before_state,
            "before_version": before_version,
            "hit": False,
            "answer_status": answer_status,
            "version": current_version,
            "remaining": self.inner_ttl,
            "renewed_self": True,
            "origin_called": True,
            "origin_validator": origin_validator,
            "origin_status": origin_status,
        }

    # -- 视图行构造 ---------------------------------------------------------

    @staticmethod
    def _row(
        code: str,
        title: str,
        detail: str,
        *,
        hit: Optional[bool] = None,
        hit_text: Optional[str] = None,
        hit_tone: str = "muted",
        request_text: str = "—",
        status: Optional[int] = None,
        status_text: str = "—",
        status_tone: str = "muted",
    ) -> Dict[str, Any]:
        return {
            "code": code,
            "title": title,
            "detail": detail,
            "hit": hit,
            "hit_text": hit_text,
            "hit_tone": hit_tone,
            "request_text": request_text,
            "status": status,
            "status_text": status_text,
            "status_tone": status_tone,
        }

    # -- 查外层 -------------------------------------------------------------

    def query_outer(self) -> Dict[str, Any]:
        now = self.clock.now
        calls_before = self.origin_calls_total
        rows: list[Dict[str, Any]] = []

        before_state = EMPTY if self.outer_entry is None else self.outer_entry.state(now)
        held_version = None if self.outer_entry is None else self.outer_entry.version

        if before_state == FRESH:
            assert self.outer_entry is not None
            remaining = self.outer_entry.remaining(now)
            rows.append(
                self._row(
                    "outer_fresh_hit",
                    "外层代理 · 命中判定",
                    f"外层持有有效副本 {held_version}，剩余 {remaining}s"
                    f"（t={self.outer_entry.stored_at} 写入，"
                    f"t={self.outer_entry.expires_at} 到期）。就地应答，不再访问内层。",
                    hit=True, hit_text="有效命中", hit_tone="good",
                )
            )
            rows.append(
                self._row(
                    "hop_outer_inner_skipped",
                    "跳 ② 外层 → 内层",
                    "未发起：外层已有有效副本，按规则就地应答。",
                    request_text="未发起", status_text="未发起", status_tone="muted",
                )
            )
            rows.append(
                self._row(
                    "inner_not_reached",
                    "内层代理 · 命中判定",
                    "本次查询未途经内层。旧构建号命中的是外层。",
                    hit=False, hit_text="未途经", hit_tone="muted",
                )
            )
            rows.append(
                self._row(
                    "hop_inner_origin_skipped",
                    "跳 ③ 内层 → 源站",
                    "未发起：请求没有到达内层。",
                    request_text="未发起", status_text="未发起", status_tone="muted",
                )
            )
            rows.append(
                self._row(
                    "outer_keep_ttl",
                    "外层代理 · 有效期",
                    f"命中不续期，剩余有效期继续倒计时：{remaining}s。",
                    hit_text="不续期", hit_tone="muted",
                )
            )
            rows.append(
                self._row(
                    "answer_client_outer_200",
                    "跳 ① 值班员 ← 外层",
                    f"对外返回 200 完整应答，构建号 {held_version}。",
                    status=200, status_text="200 完整", status_tone="info",
                )
            )
            result: Dict[str, Any] = {
                "target": "outer",
                "answer_version": held_version,
                "origin_calls": 0,
                "outer_action": "fresh_hit",
                "inner_reached": False,
                "inner_before": None,
                "inner_answer_status": None,
                "origin_status": None,
                "rows": rows,
            }
            result["snapshot"] = self.snapshot()
            return result

        # 外层缺失或已过期：需要访问内层。
        if before_state == EXPIRED:
            assert self.outer_entry is not None
            rows.append(
                self._row(
                    "outer_stale_revalidate",
                    "外层代理 · 命中判定",
                    f"外层副本 {held_version} 已过期"
                    f"（t={self.outer_entry.expires_at} 到期，当前 t={now}）。"
                    f"携带本层构建号 {held_version} 向上游核验。",
                    hit=False, hit_text="已过期", hit_tone="warn",
                    request_text=f"条件 GET，If-None-Match: {held_version}",
                )
            )
            outer_validator: Optional[str] = held_version
        else:
            rows.append(
                self._row(
                    "outer_miss",
                    "外层代理 · 命中判定",
                    "外层从无副本，直接向内层发起普通 GET。",
                    hit=False, hit_text="无副本", hit_tone="bad",
                    request_text="普通 GET（不带核验构建号）",
                )
            )
            outer_validator = None

        inner = self._inner_answer(outer_validator)

        # 跳：外层 → 内层（请求 + 应答状态同一行展示）。
        if inner["answer_status"] == 304:
            hop_detail = (
                f"内层当前版本为 {inner['version']}，与外层携带的 "
                f"{outer_validator} 相同，回 304；内层答复剩余有效期 "
                f"{inner['remaining']}s。"
            )
            hop_tone = "nm"
            hop_status_text = "304 未修改"
        else:
            if outer_validator is not None and inner.get("origin_status") == 304 \
                    and outer_validator != inner["version"]:
                hop_detail = (
                    f"内层虽刚从源站收到 304（源站确认的是内层构建号 "
                    f"{inner['origin_validator']}），但外层携带的是 "
                    f"{outer_validator}，与内层当前版本 {inner['version']} 不同；"
                    f"按规则内层必须向外层返回 200 完整应答，不能转手 304。"
                    f"内层答复剩余有效期 {inner['remaining']}s。"
                )
            elif outer_validator is not None:
                hop_detail = (
                    f"外层构建号 {outer_validator} 与内层版本 {inner['version']} "
                    f"不同，内层回 200 完整应答；内层答复剩余有效期 "
                    f"{inner['remaining']}s。"
                )
            else:
                hop_detail = (
                    f"外层没有携带核验构建号，内层回 200 完整应答 "
                    f"{inner['version']}；内层答复剩余有效期 {inner['remaining']}s。"
                )
            hop_tone = "info"
            hop_status_text = "200 完整"
        rows.append(
            self._row(
                "hop_outer_inner",
                "跳 ② 外层 → 内层",
                hop_detail,
                request_text=(
                    f"条件 GET，If-None-Match: {outer_validator}"
                    if outer_validator is not None
                    else "普通 GET（无副本）"
                ),
                status=inner["answer_status"],
                status_text=hop_status_text,
                status_tone=hop_tone,
            )
        )

        # 内层命中判定行。
        if inner["before_state"] == FRESH:
            if inner["answer_status"] == 304:
                rows.append(
                    self._row(
                        "inner_fresh_304",
                        "内层代理 · 命中判定",
                        f"内层有效副本 {inner['version']} 命中（剩余 "
                        f"{inner['remaining']}s），且与询问方构建号相同，"
                        f"由内层直接回 304，不访问源站。",
                        hit=True, hit_text="有效命中→304", hit_tone="good",
                    )
                )
            else:
                rows.append(
                    self._row(
                        "inner_fresh_full",
                        "内层代理 · 命中判定",
                        f"内层有效副本 {inner['version']} 命中（剩余 "
                        f"{inner['remaining']}s），但询问方构建号不同/缺失，"
                        f"返回 200 完整副本，不访问源站。",
                        hit=True, hit_text="有效命中→200", hit_tone="good",
                    )
                )
        elif inner["before_state"] == EXPIRED:
            rows.append(
                self._row(
                    "inner_stale_revalidate",
                    "内层代理 · 命中判定",
                    f"内层副本 {inner['before_version']} 已过期，携带本层构建号 "
                    f"{inner['before_version']} 向源站核验；收到源站答复后按内层 "
                    f"TTL={self.inner_ttl}s 重新计时。",
                    hit=False, hit_text="已过期", hit_tone="warn",
                    request_text=f"条件 GET，If-None-Match: {inner['origin_validator']}",
                )
            )
        else:
            rows.append(
                self._row(
                    "inner_miss",
                    "内层代理 · 命中判定",
                    f"内层从无副本，普通 GET 回源；收到源站答复后按内层 "
                    f"TTL={self.inner_ttl}s 开始计时。",
                    hit=False, hit_text="无副本", hit_tone="bad",
                    request_text="普通 GET（不带核验构建号）",
                )
            )

        # 跳：内层 → 源站。
        if inner["origin_called"]:
            if inner["origin_status"] == 304:
                origin_detail = (
                    f"源站当前构建号也是 {inner['origin_validator']}，回 304；"
                    f"内层版本不变，并按自身 TTL={self.inner_ttl}s 重新计时，"
                    f"新到期时刻 t={now + self.inner_ttl}。"
                )
                rows.append(
                    self._row(
                        "hop_inner_origin_304",
                        "跳 ③ 内层 → 源站",
                        origin_detail,
                        request_text=f"条件 GET，If-None-Match: {inner['origin_validator']}",
                        status=304, status_text="304 未修改", status_tone="nm",
                    )
                )
            else:
                rows.append(
                    self._row(
                        "hop_inner_origin_200",
                        "跳 ③ 内层 → 源站",
                        f"源站当前版本为 {inner['version']}，与内层核验构建号 "
                        f"{inner['origin_validator']} 不同（或内层无副本），回 200 "
                        f"完整应答；内层写入并按自身 TTL={self.inner_ttl}s 计时，"
                        f"到期时刻 t={now + self.inner_ttl}。",
                        request_text=(
                            f"条件 GET，If-None-Match: {inner['origin_validator']}"
                            if inner["origin_validator"] is not None
                            else "普通 GET（无副本）"
                        ),
                        status=200, status_text="200 完整", status_tone="info",
                    )
                )
        else:
            rows.append(
                self._row(
                    "hop_inner_origin_skipped",
                    "跳 ③ 内层 → 源站",
                    "未发起：内层有效副本已直接应答。",
                    request_text="未发起", status_text="未发起", status_tone="muted",
                )
            )

        # 外层写入 / 续期：min(外层 TTL, 内层答复剩余有效期)。
        effective_ttl = min(self.outer_ttl, int(inner["remaining"]))
        if inner["answer_status"] == 304:
            self.outer_entry = _Entry(held_version, now, effective_ttl)  # type: ignore[arg-type]
            rows.append(
                self._row(
                    "outer_renew_304",
                    "外层代理 · 写入/续期",
                    f"304 确认构建号仍为 {held_version}，外层续期："
                    f"min(外层自身 TTL {self.outer_ttl}s, 内层答复剩余 "
                    f"{inner['remaining']}s) = {effective_ttl}s；"
                    f"新到期时刻 t={now + effective_ttl}。",
                    hit_text="续期", hit_tone="nm",
                )
            )
            answer_version = held_version
            outer_action = "renew_304"
        else:
            self.outer_entry = _Entry(inner["version"], now, effective_ttl)
            rows.append(
                self._row(
                    "outer_write_200",
                    "外层代理 · 写入/续期",
                    f"外层写入新版本 {inner['version']}，有效期："
                    f"min(外层自身 TTL {self.outer_ttl}s, 内层答复剩余 "
                    f"{inner['remaining']}s) = {effective_ttl}s；"
                    f"到期时刻 t={now + effective_ttl}。",
                    hit_text="写入新副本", hit_tone="info",
                )
            )
            answer_version = inner["version"]
            outer_action = "write_200"

        rows.append(
            self._row(
                "answer_client_outer_200",
                "跳 ① 值班员 ← 外层",
                f"对外返回 200 完整应答，构建号 {answer_version}。",
                status=200, status_text="200 完整", status_tone="info",
            )
        )

        result = {
            "target": "outer",
            "answer_version": answer_version,
            "origin_calls": self.origin_calls_total - calls_before,
            "outer_action": outer_action,
            "inner_reached": True,
            "inner_before": inner["before_state"],
            "inner_answer_status": inner["answer_status"],
            "origin_status": inner["origin_status"],
            "rows": rows,
        }
        result["snapshot"] = self.snapshot()
        return result

    # -- 直查内层 -----------------------------------------------------------

    def query_inner(self) -> Dict[str, Any]:
        now = self.clock.now
        calls_before = self.origin_calls_total
        rows: list[Dict[str, Any]] = []

        before_state = EMPTY if self.inner_entry is None else self.inner_entry.state(now)

        # 页面“直查内层”模拟无条件普通客户端：不携带核验构建号。
        inner = self._inner_answer(None)

        if before_state == FRESH:
            rows.append(
                self._row(
                    "inner_direct_fresh_hit",
                    "内层代理 · 命中判定",
                    f"内层持有有效副本 {inner['version']}，剩余 "
                    f"{inner['remaining']}s（当前 t={now}）。直接命中并返回完整副本。",
                    hit=True, hit_text="有效命中", hit_tone="good",
                )
            )
        elif before_state == EXPIRED:
            rows.append(
                self._row(
                    "inner_direct_stale",
                    "内层代理 · 命中判定",
                    f"内层副本 {inner['before_version']} 已过期，携带本层构建号 "
                    f"{inner['before_version']} 向源站核验。",
                    hit=False, hit_text="已过期", hit_tone="warn",
                    request_text=f"条件 GET，If-None-Match: {inner['origin_validator']}",
                )
            )
        else:
            rows.append(
                self._row(
                    "inner_direct_miss",
                    "内层代理 · 命中判定",
                    "内层从无副本，以普通 GET 回源。",
                    hit=False, hit_text="无副本", hit_tone="bad",
                    request_text="普通 GET（不带核验构建号）",
                )
            )

        if inner["origin_called"]:
            if inner["origin_status"] == 304:
                rows.append(
                    self._row(
                        "hop_inner_origin_304",
                        "跳 ② 内层 → 源站",
                        f"源站确认构建号 {inner['origin_validator']} 未变，回 304；"
                        f"内层版本不变，仍按自身 TTL={self.inner_ttl}s 重新计时，"
                        f"到期时刻 t={now + self.inner_ttl}。",
                        request_text=f"条件 GET，If-None-Match: {inner['origin_validator']}",
                        status=304, status_text="304 未修改", status_tone="nm",
                    )
                )
            else:
                rows.append(
                    self._row(
                        "hop_inner_origin_200",
                        "跳 ② 内层 → 源站",
                        f"源站返回 200 完整应答，当前构建号 {inner['version']}；"
                        f"内层写入并按自身 TTL={self.inner_ttl}s 计时，"
                        f"到期时刻 t={now + self.inner_ttl}。",
                        request_text=(
                            f"条件 GET，If-None-Match: {inner['origin_validator']}"
                            if inner["origin_validator"] is not None
                            else "普通 GET（无副本）"
                        ),
                        status=200, status_text="200 完整", status_tone="info",
                    )
                )
            rows.append(
                self._row(
                    "inner_retime",
                    "内层代理 · 重新计时",
                    f"已收到源站 {inner['origin_status']} 答复：按内层自身 TTL "
                    f"{self.inner_ttl}s 重新计时，当前剩余 {self.inner_ttl}s。",
                    hit_text="重新计时", hit_tone="info",
                )
            )
        else:
            rows.append(
                self._row(
                    "hop_inner_origin_skipped",
                    "跳 ② 内层 → 源站",
                    f"未发起：内层有效副本命中，剩余 {inner['remaining']}s，"
                    "不回源、不重新计时。",
                    request_text="未发起", status_text="未发起", status_tone="muted",
                )
            )

        rows.append(
            self._row(
                "answer_client_inner_200",
                "跳 ① 值班员 ← 内层",
                f"直查为无条件请求，内层始终返回 200 完整应答，构建号 "
                f"{inner['version']}。",
                status=200, status_text="200 完整", status_tone="info",
            )
        )

        result = {
            "target": "inner",
            "answer_version": inner["version"],
            "origin_calls": self.origin_calls_total - calls_before,
            "inner_action": (
                "fresh_hit" if before_state == FRESH
                else f"origin_{inner['origin_status']}"
            ),
            "inner_before": before_state,
            "inner_answer_status": 200,  # 直查客户端无条件，恒为完整 200
            "origin_status": inner["origin_status"],
            "rows": rows,
        }
        result["snapshot"] = self.snapshot()
        return result
