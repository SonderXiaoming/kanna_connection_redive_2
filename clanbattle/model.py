import asyncio
import time
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Dict, List

from loguru import logger

from ..basedata import ItemID, NoticeType, stage_dict
from ..client import (
    BaseClient,
    LoadIndexResponse,
    check_client,
)
from ..client.response import (
    BattleInfo,
    ClanBattleLogListResponse,
    ClanBattleTopResponse,
)
from ..database.dal import pcr_sqla
from ..database.models import Account, RecordDao
from ..errorclass import CancelledError
from ..login import query, run_group
from ..util.task_pool import PoolBase, PrioritizedQueryItemBase
from ..util.tools import anywhere_send
from ..util.auto_boss import clan_boss_info
from .base import find_item, format_bignum, format_precent
from .damage_correction import DamageCorrectionTracker, history_key


def estimate_carry_seconds(hp, raw_damage, start_time, battle_time):
    # Only normal 90s attacks earn carryover. A short carryover cannot earn more.
    if (not isinstance(hp, int) or not isinstance(raw_damage, int)
            or not 0 < hp <= raw_damage or start_time != 90
            or not isinstance(battle_time, int) or not 0 <= battle_time <= 90):
        return None
    # ceil(110 - elapsed * hp / damage), without floating-point rounding.
    return min(90, 110 - battle_time * hp // raw_damage)


class ClanBattle:
    def __init__(self, group_id: int) -> None:
        self.rank = 0  # 会战排名
        self.lap_num = 0  # 周目（会战周目，boss可能多一周目）
        self.loop_num = 0  # 循环编号
        self.error_count = 0  # 失败计数
        self.loop_check = 0  # 循环检查(时间戳)
        self.group_id = group_id
        self.notice_dao = []
        self.notice_tree = []
        self.notice_fighter = []
        self.notice_subscribe = []
        self.boss = [Boss(), Boss(), Boss(), Boss(), Boss()]
        self.clan_name = ""
        self.period = ""
        self.dao_update_time = 0  # 网页端更新标记
        self.damage_correction = DamageCorrectionTracker()
        self.entry_lock = asyncio.Lock()
        self.pending_reports = {}

    async def init(self, client: BaseClient, user_id: int, bot_id: int):
        self.loop_num += 1
        self.client = client
        self.bot_id = bot_id
        self.user_id = user_id
        for attempt in range(4):
            try:
                home_index = await self.client.home_index()
                self.clan_id = home_index.user_clan.clan_id
                self.coin = await self.get_coin()
                clan_battle_top = await self.get_clanbattle_top()
                break
            except Exception:
                if attempt == 3:
                    raise

        self.clan_battle_id = clan_battle_top.clan_battle_id
        self.damage_correction.reset(clan_battle_top)
        self.max_hp = {
            (b.lap_num, b.order_num): b.max_hp for b in clan_battle_top.boss_info or []
        }
        self.clan_name = clan_battle_top.user_clan.clan_name
        self.lap_num = clan_battle_top.lap_num
        self.period = clan_boss_info.lap2stage(self.lap_num)
        self.members: Dict[int, str] = await self.all_member()
        self.dao_update_time = int(time.time())

    async def get_coin(self) -> int:
        load_index: LoadIndexResponse = await self.client.load_index()
        return find_item(load_index.item_list, ItemID.clanbattle_coin.value)

    async def get_clanbattle_top(self) -> ClanBattleTopResponse:
        try:
            return await self.client.clan_battle_top(self.clan_id, self.coin)
        except Exception:
            self.coin = await self.get_coin()  # 更新coin
            return await self.client.clan_battle_top(self.clan_id, self.coin)

    async def refresh_fighter_num(self, lap_num: int, order: int) -> bool:
        boss = self.boss[order - 1]
        if not boss.current_hp:
            return False
        try:
            detail = await self.client.clan_battle_detail_info(
                self.clan_id, self.clan_battle_id, lap_num, order
            )
        except Exception:
            logger.exception("读取出刀人数失败")
            return False
        async with self.entry_lock:
            if boss is self.boss[order - 1] and boss.lap_num == lap_num and boss.current_hp:
                return boss.observe_fighters(detail.fighter_num, int(time.time()))
        return False

    async def get_battle_log(self, page: int) -> ClanBattleLogListResponse:
        return await self.client.clan_battle_log(page, self.clan_battle_id)

    async def add_record(self, loop_num: int):
        # 只读取本次监控实际看到的新出刀。战报明细可能比击破通知晚一轮。
        pending = self.pending_reports
        if not pending:
            return {}
        first = await self.get_battle_log(1)
        oldest = min(key[3] for key in pending)
        matched = {}
        for page in range(first.max_page or 1, 0, -1):
            if loop_num != self.loop_num:
                raise CancelledError
            log = first if page == 1 else await self.get_battle_log(page)
            if not log.battle_list:
                break
            for hit in log.battle_list:
                key = (hit.target_viewer_id, hit.lap_num, hit.order_num, hit.battle_end_time)
                if key in pending:
                    matched[key] = hit
            if len(matched) == len(pending) or max(
                hit.battle_end_time for hit in log.battle_list
            ) < oldest:
                break

        rows = {}
        kills = {}
        for key, hit in sorted(matched.items(), key=lambda pair: pair[0][3]):
            if loop_num != self.loop_num:
                raise CancelledError
            history, max_hp = pending[key]
            rows[key] = await self.general_single_record(hit, hit.battle_end_time)
            if history.kill:
                kills[key] = (self.damage_correction.cap_for(key), max_hp)

        if loop_num != self.loop_num:
            raise CancelledError
        if rows:
            await pcr_sqla.add_record(list(rows.values()), kills)
            self.dao_update_time = max(int(time.time()), self.dao_update_time + 1)
        for key in rows:
            del pending[key]
        return {key: (row, matched[key].total_damage) for key, row in rows.items()}

    async def general_single_record(self, record: BattleInfo, time: int) -> RecordDao:
        pcrid = record.target_viewer_id
        time_line = await self.client.time_line_report(
            pcrid, self.clan_battle_id, record.battle_log_id
        )
        temp_dict = {
            "group_id": self.group_id,
            "battle_log_id": time % 10000000,  # 这玩意居然会重复，受不了，直接取时间
            "name": record.user_name,
            "lap": record.lap_num,
            "boss": record.order_num,
            "damage": record.total_damage,
            "time": time,
            "pcrid": pcrid,
            "remain_time": time_line.start_remain_time,
            "battle_time": time_line.battle_time,
            "flag": (
                1
                if time_line.battle_time < time_line.start_remain_time
                else (0.5 if time_line.start_remain_time < 90 else 0)
            ),
        }
        for i, unit in enumerate(record.units):
            temp_dict[f"unit{i+1}"] = unit.unit_id
            temp_dict[f"unit{i+1}_level"] = unit.unit_level
            temp_dict[f"unit{i+1}_damage"] = unit.damage
            temp_dict[f"unit{i+1}_rarity"] = unit.unit_rarity
            temp_dict[f"unit{i+1}_rank"] = unit.promotion_level
            temp_dict[f"unit{i+1}_unique_equip"] = (
                unit.unique_equip_slot[0].enhancement_level
                if unit.unique_equip_slot
                else 0
            )
        return RecordDao(**temp_dict)

    async def notice_text(self, order: int, lap: int, item: int) -> str:
        if not (info := await pcr_sqla.get_notice(item, self.group_id, order, lap)):
            return ""

        # 清除需通知成员
        await pcr_sqla.delete_notice(item, self.group_id, order, lap=lap)

        if item == NoticeType.apply.value:
            return ""

        notice_users = " ".join([f"[CQ:at,qq={notice.user_id}]" for notice in info])

        if item == NoticeType.subscribe.value:
            return f"{notice_users}\n你们预约的{order}王出现了"
        if item == NoticeType.tree.value:
            return "以下成员将自动下树：\n" + notice_users

    async def send_notice(self, types: List[int]):
        if NoticeType.subscribe.value in types:
            await anywhere_send(
                "\n".join(self.notice_subscribe), self.group_id, self.bot_id
            )
            self.notice_subscribe.clear()
        if NoticeType.fighter.value in types:
            await anywhere_send(
                "\n".join(self.notice_fighter), self.group_id, self.bot_id
            )
            self.notice_fighter.clear()
        if NoticeType.dao.value in types:
            await anywhere_send(
                "\n".join(self.notice_dao[::-1]), self.group_id, self.bot_id
            )
            self.notice_dao.clear()
        if NoticeType.tree.value in types:
            await anywhere_send("\n".join(self.notice_tree), self.group_id, self.bot_id)
            self.notice_tree.clear()

    async def refresh_boss(self, clan_battle_top: ClanBattleTopResponse) -> bool:
        change = False
        # 获取当前血量,当前王数
        for i, boss in enumerate(self.boss):
            current_boss = clan_battle_top.boss_info[i]
            # 通知预约
            if current_boss.current_hp and (
                subscribe_text := await self.notice_text(
                    current_boss.order_num,
                    current_boss.lap_num,
                    NoticeType.subscribe.value,
                )
            ):
                self.notice_subscribe.append(subscribe_text)
            if (
                current_boss.current_hp != boss.current_hp
                or current_boss.lap_num != boss.lap_num
            ):
                change = True
                async with self.entry_lock:
                    boss.refresh(
                        current_boss.current_hp,
                        current_boss.lap_num,
                        current_boss.order_num,
                        current_boss.max_hp,
                    )
            if await self.refresh_fighter_num(current_boss.lap_num, current_boss.order_num):
                self.notice_fighter.append(boss.entry_status(int(time.time())))
        return change

    async def record_change(self, top: ClanBattleTopResponse, loop_num: int):
        if loop_num != self.loop_num:
            raise CancelledError
        new_histories = self.damage_correction.update(top)
        max_hp = {(b.lap_num, b.order_num): b.max_hp for b in top.boss_info or []}
        async with self.entry_lock:
            for history in reversed(new_histories):
                boss_key = (history.lap_num, history.order_num)
                self.pending_reports[history_key(history)] = (
                    history, self.max_hp.get(boss_key) or max_hp.get(boss_key)
                )
                if history.order_num not in range(1, len(self.boss) + 1):
                    continue
                boss = self.boss[history.order_num - 1]
                if boss.lap_num == history.lap_num:
                    if history.kill:
                        boss.entry_times.clear()
                    else:
                        boss.finish_entry(history.create_time)
        self.max_hp = max_hp
        # 不追溯启动前或已离开实时列表的战报。
        visible = {history_key(hit) for hit in top.damage_history or []}
        if visible:
            self.pending_reports = {
                key: item for key, item in self.pending_reports.items() if key in visible
            }
        rows = {}
        error = None
        try:
            rows = await self.add_record(loop_num)
        except CancelledError:
            raise
        except Exception as exc:
            error = exc

        if loop_num != self.loop_num:
            raise CancelledError
        defeated_bosses = []
        for history in new_histories:
            row, raw = rows.get(history_key(history), (None, None))
            damage = row.damage if row is not None else self.damage_correction.history_damage(history)
            if history.kill:
                message = f"{history.name}对{history.lap_num}周目{history.order_num}王造成{damage}伤害并击破"
                if row is not None:
                    seconds = estimate_carry_seconds(
                        damage, max(raw, history.damage or 0), row.remain_time, row.battle_time
                    )
                    if seconds is not None:
                        message += f"，预计返秒{seconds}s"
                self.notice_dao.append(message + "。")
                defeated_bosses.append(history.order_num)
            else:
                self.notice_dao.append(
                    f"{history.name}对{history.lap_num}周目{history.order_num}王造成了{damage}点伤害。"
                )
        await self.send_notice([NoticeType.dao.value])
        for order in defeated_bosses:
            if offtree_text := await self.notice_text(order, 0, NoticeType.tree.value):
                self.notice_tree.append(offtree_text)
            await self.notice_text(order, 0, NoticeType.apply.value)
        await self.send_notice([NoticeType.tree.value])
        if error is not None:
            raise error

    async def all_member(self):
        clan = await self.client.clan_info(self.clan_id)
        return {player.viewer_id: player.name for player in clan.clan.members}

    def general_boss(self) -> str:
        now = int(time.time())
        return (
            "当前进度："
            + f"{self.period}面{stage_dict[self.period]}阶段\n"
            + "\n".join(
                boss.boss_info()
                + (
                    "\n" + detail
                    if self.loop_check and (detail := boss.entry_status(now))
                    else ""
                )
                for boss in self.boss
            )
        )


class Boss:
    def __init__(self) -> None:
        self.stage = 0
        self.order = 0
        self.max_hp = 0
        self.lap_num = 0
        self.stage_num = 0
        self.current_hp = 0
        self.last_fighter_count = 0
        self.entry_times: list[int] = []

    @property
    def fighter_num(self) -> int:
        return len(self.entry_times)

    def observe_fighters(self, count: int | None, now: int) -> bool:
        if count is None or count < 0:
            return False
        added = max(0, count - self.last_fighter_count)
        self.last_fighter_count = count
        self.entry_times.extend([now] * added)
        return added > 0

    def finish_entry(self, end: int | None = None) -> bool:
        if self.entry_times and (end is None or self.entry_times[0] <= end):
            self.entry_times.pop(0)
            return True
        return False

    def entry_status(self, now: int) -> str:
        if not self.entry_times:
            return ""
        lines = [f"{self.order}王当前有{self.fighter_num}人出刀"]
        for started in self.entry_times:
            timestamp = datetime.fromtimestamp(started, timezone(timedelta(hours=8)))
            minutes = max(0, now - started) / 60
            lines.append(f"进刀时间{timestamp:%H:%M:%S}，已过去{minutes:.1f}分钟")
        return "\n".join(lines)

    def refresh(self, current_hp, lap_num, order, max_hp):
        if lap_num != self.lap_num or not current_hp:
            self.entry_times.clear()
            self.last_fighter_count = 0
        self.current_hp = current_hp
        self.lap_num = lap_num
        self.order = order
        self.max_hp = max_hp
        self.stage = clan_boss_info.lap2stage(lap_num)
        self.stage_num = stage_dict[self.stage]

    def boss_info(self):
        msg = f"{self.lap_num}周目{self.order}王: "
        if self.current_hp:
            msg += f"HP: {format_bignum(self.current_hp)}/{format_bignum(self.max_hp)} {format_precent(self.current_hp/self.max_hp)}"
        else:
            msg += "无法挑战"
        return msg


@dataclass
class ClanbattleItem:
    clan_info: ClanBattle
    loop_num: int


class PrioritizedQueryItem(PrioritizedQueryItemBase):
    data: ClanbattleItem


class ClanBattlePool(PoolBase):
    def __init__(self, max_num: int) -> None:
        super().__init__(max_num)
        self.monitors: Dict[int, ClanBattle] = {}
        self.monitor_locks = defaultdict(asyncio.Lock)

    async def start_monitor(self, group_id: int, account: Account, bot_id: int) -> int:
        async with self.monitor_locks[group_id]:
            current = self.monitors.get(group_id)
            monitor = ClanBattle(group_id)
            if current:
                monitor.loop_num = current.loop_num

            async def initialize(force: bool):
                client = await query(account, force)
                await monitor.init(client, account.user_id, bot_id)

            try:
                await asyncio.wait_for(initialize(False), 45)
            except Exception:
                await asyncio.wait_for(initialize(True), 45)
            if current:
                current.loop_num += 1
                current.loop_check = 0
            self.monitors[group_id] = monitor
            monitor.loop_check = time.time()
            run_group[group_id] = bot_id
            await self.add_task(
                PrioritizedQueryItem(data=ClanbattleItem(monitor, monitor.loop_num))
            )
            return monitor.loop_num

    async def stop_monitor(self, group_id: int, owner_id=None, *, expected=None) -> bool:
        async with self.monitor_locks[group_id]:
            current = self.monitors.get(group_id)
            if not current or not current.loop_check:
                return False
            if expected is not None and expected is not current:
                return False
            if owner_id is not None and owner_id != current.user_id:
                raise PermissionError
            current.loop_num += 1
            current.loop_check = 0
            current.dao_update_time = max(int(time.time()), current.dao_update_time + 1)
            if run_group.get(group_id) == current.bot_id:
                run_group.pop(group_id, None)
            return True

    async def do_single(self, item: PrioritizedQueryItem):
        clan_info = item.data.clan_info
        loop_num = item.data.loop_num
        if loop_num != clan_info.loop_num:
            return
        started_at = time.monotonic()
        clan_info.loop_check = time.time()
        try:
            await self._poll(clan_info, loop_num)
            clan_info.error_count = 0
        except CancelledError:
            return
        except Exception as error:
            if loop_num != clan_info.loop_num:
                return
            clan_info.error_count += 1
            logger.warning(f"会战群{clan_info.group_id}轮询失败：{type(error).__name__}")
            if not await check_client(clan_info.client):
                if await self.stop_monitor(clan_info.group_id, expected=clan_info):
                    await anywhere_send(
                        "当前账号被顶号，出刀监控已退出", clan_info.group_id, clan_info.bot_id
                    )
        finally:
            if loop_num == clan_info.loop_num:
                elapsed = int(time.monotonic() - started_at)
                asyncio.create_task(self._queue_next_round(item, elapsed))

    async def _queue_next_round(self, item: PrioritizedQueryItem, elapsed: int):
        clan_info = item.data.clan_info
        await self.auto_sleep(elapsed, True, f"会战群{clan_info.group_id}")
        if item.data.loop_num == clan_info.loop_num:
            await self.add_task(item)

    async def _poll(self, clan_info: ClanBattle, loop_num: int):
        clan_battle_top = await clan_info.get_clanbattle_top()
        if loop_num != clan_info.loop_num:
            raise CancelledError
        clan_info.lap_num = clan_battle_top.lap_num
        clan_info.rank = clan_battle_top.period_rank

        lap = clan_battle_top.lap_num
        if lap and clan_info.period < (stage := clan_boss_info.lap2stage(lap)):
            await anywhere_send(
                f"会战阶段从{clan_info.period}面到了{stage}面，请注意轴的切换喵",
                clan_info.group_id,
                clan_info.bot_id,
            )
            clan_info.period = stage

        await clan_info.refresh_boss(clan_battle_top)
        if loop_num != clan_info.loop_num:
            raise CancelledError
        await clan_info.send_notice(
            [NoticeType.subscribe.value, NoticeType.fighter.value]
        )
        # Damage histories can change even when a snapshot's HP does not.
        await clan_info.record_change(clan_battle_top, loop_num)
