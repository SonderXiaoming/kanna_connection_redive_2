import asyncio
import math
from collections import defaultdict
from itertools import product
import time
from dataclasses import dataclass
from typing import Dict, List, Optional, Union

from hoshino.modules.priconne import chara
from hoshino.util import pic2b64
from loguru import logger
from nonebot import MessageSegment
from PIL import Image

from ..client import BaseClient, check_client
from ..client.common import UnitDataForView
from ..database.dal import pcr_sqla
from ..database.models import Account, ArenaSetting, GrandDefenceCache
from ..basedata import Platform
from ..login import query, run_group
from ..util.task_pool import PoolBase, PrioritizedQueryItemBase
from ..util.tools import anywhere_send
from .get_img import render_atk_def_teams, generate_player_rank

from .base import id_str2list

name_cache = {}
arena_web_notifier = None


def set_arena_web_notifier(notifier):
    global arena_web_notifier
    arena_web_notifier = notifier


class Arena:
    def __init__(self, user_id: int) -> None:
        self.loop_num = 0
        self.error_count = 0
        self.loop_check = 0
        self.jjc_rank = 0
        self.grand_rank = 0
        self.jjc_group = 0
        self.grand_group = 0
        self.latest_cache_time = 0
        self.user_id = user_id
        self.account_name = ""
        self.viewer_id = 0

    async def init(
        self,
        client: BaseClient,
        group_id: int,
        bot_id: int,
        platform: int,
        account_name: str = "",
        viewer_id: int = 0,
    ):
        self.loop_num += 1
        self.battle_record = []
        self.client = client
        self.platform = platform
        self.group_id = group_id
        self.bot_id = bot_id
        self.account_name = account_name or self.account_name
        self.viewer_id = viewer_id or self.viewer_id
        await pcr_sqla.init_jjc_setting(ArenaSetting(user_id=self.user_id))
        self.setting = await pcr_sqla.get_jjc_setting(self.user_id)
        await self.refresh_jjc_info()
        await self.refresh_jjc_info(True)

    async def notify(self, title: str, body: str):
        if self.group_id:
            group_body = (
                f"{body}[CQ:at,qq={self.user_id}]" if "排名" in title else body
            )
            await anywhere_send(group_body, self.group_id, self.bot_id)
        if arena_web_notifier:
            try:
                await arena_web_notifier(self.user_id, title, body)
            except Exception as error:
                logger.warning(f"竞技场网页通知发送失败：{error}")

    async def refresh_jjc_info(self, grand=False):
        if grand:
            grand_info = await self.client.grand_arena_info()
            self.grand_rank = grand_info.grand_arena_info.rank
            self.grand_group = grand_info.grand_arena_info.group
        else:
            jjc_info = await self.client.arena_info()
            self.jjc_rank = jjc_info.arena_info.rank
            self.jjc_group = jjc_info.arena_info.group

    async def refresh_cache(self):
        if self.grand_rank >= 200:
            return

        battle_history = await self.client.grand_arena_history()
        if not battle_history.grand_arena_history_list:
            return

        self.latest_cache_time = await pcr_sqla.cache_latest_time(self.user_id)
        temp_list: List[GrandDefenceCache] = []

        for history in battle_history.grand_arena_history_list:
            if self.latest_cache_time >= history.versus_time:
                break
            if history.is_challenge:
                history_detial = await self.client.grand_arena_history_detial(
                    history.log_id
                )
                detail = history_detial.grand_arena_history_detail
                arena_desk = detail and detail.vs_user_grand_arena_deck
                if not arena_desk:
                    continue
                for i, defence_data in enumerate(
                    [arena_desk.first, arena_desk.second, arena_desk.third], 1
                ):
                    if not (
                        defence := self.general_defence_cache(
                            defence_data,
                            history.opponent_user.viewer_id,
                            history.versus_time,
                            i,
                        )
                    ):
                        continue
                    temp_list.append(defence)
        self.latest_cache_time = battle_history.grand_arena_history_list[0].versus_time
        await pcr_sqla.add_grand_cache(temp_list)

    def general_defence_cache(
        self,
        defence_data: List[UnitDataForView],
        viewer_id: int,
        versus_time: int,
        rank: int,
    ) -> Union[GrandDefenceCache, None]:
        ids = [Arena.format_id(unit.id) for unit in defence_data or [] if unit and unit.id]
        ids = [uid for uid in ids if uid > 1000]
        if not ids:
            return None
        return GrandDefenceCache(
            pcrid=viewer_id,
            grand_id=self.grand_group,
            defence="".join(map(str, ids)),
            row=rank,
            vs_time=versus_time,
            user_id=self.user_id,
        )

    async def jjc_query_id(self, rank: int, is_grand: bool = False) -> int:
        page = math.ceil(rank / 20)
        rank_list = (
            await self.client.grand_rank(page)
            if is_grand
            else await self.client.arena_rank(page)
        )
        return f"位于排名{rank}的玩家\n{await self.get_player_info(rank_list.ranking[rank - (page - 1) * 20 - 1].viewer_id)}"

    async def get_player_info(self, pcr_id: int):
        player = await self.client.profile_get(pcr_id)
        return f"{await chara.fromid(Arena.format_id(player.favorite_unit.id), player.favorite_unit.unit_rarity).get_icon_cqcode()}\n玩家姓名：{player.user_info.user_name}\nUID：{pcr_id}\n竞技场排名：{player.user_info.arena_rank}({player.user_info.arena_group})/{player.user_info.grand_arena_rank}({player.user_info.grand_arena_group})\n"

    async def jjc_query(self, rank: int) -> Image.Image:
        page = math.ceil(rank / 20)
        rank_list = await self.client.arena_rank(page)
        opponent = rank_list.ranking[(rank - 1) % 20]
        defence = [
            unit.id for unit in opponent.arena_deck or [] if unit and unit.id and unit.id > 100001
        ]
        return await self.render_defence_suggestions(
            [defence], opponent.user_name, opponent.rank
        )

    async def grand_query(self, rank: int) -> Image.Image:
        page = math.ceil(rank / 20)
        rank_list = await self.client.grand_rank(page)
        opponent = rank_list.ranking[(rank - 1) % 20]
        defence = opponent.grand_arena_deck
        team_list = await self.get_defence(
            opponent.viewer_id,
            rank,
            [defence.first, defence.second, defence.third] if defence else [None] * 3,
        )
        defences = [
            [unit_id * 100 + 1 for unit_id in team if unit_id > 1000]
            for team in team_list
        ]
        return await self.render_defence_suggestions(
            defences, opponent.user_name, opponent.rank
        )

    async def render_defence_suggestions(
        self, defences: List[List[int]], user_name: str, rank: int
    ) -> Image.Image:
        icons = [[unit_id // 100 for unit_id in team] for team in defences]
        options = []
        unavailable = False
        for team in defences:
            records = []
            if len(team) >= 4:
                try:
                    from .query_jjc import do_query

                    region = 3 if self.platform == Platform.tw_id.value else 1
                    records = await do_query(team.copy(), region) or []
                except Exception as error:
                    logger.warning(f"竞技场建议查询失败：{type(error).__name__}")
                    unavailable = True
            options.append(records)

        if len(options) == 1:
            results = options[0]
        else:
            # 保留三队的位置，允许缺队，优先显示有解队数最多的无冲突组合。
            candidates = []
            for teams in product(*[records + [None] for records in options]):
                chosen = [t for t in teams if t]
                ids = [c.id for t in chosen for c in t["atk"]]
                if chosen and len(ids) == len(set(ids)):
                    candidates.append((len(chosen), sum(t["val"] for t in chosen), teams))
            candidates.sort(key=lambda item: item[:2], reverse=True)
            results = []
            for count, _, teams in candidates[:6]:
                if count != candidates[0][0]:
                    break
                if results:
                    results.append([])
                results.extend(team or "placeholder" for team in teams)

        note = ""
        if not any(defences):
            note = "防守阵容尚未公开"
        elif not any(len(team) >= 4 for team in defences):
            note = "已知防守阵容不足四人，可尝试直接进攻"
        elif not results:
            note = "竞技场建议暂时不可用" if unavailable else "未找到合适的解法"
        elif "placeholder" in results:
            note = "仅部分防守阵容查到解法"
        return await render_atk_def_teams(results, icons, user_name, rank, note=note)

    async def get_defence(
        self, pcr_id: int, rank: int, defences: List[Optional[List[UnitDataForView]]]
    ) -> List[List[int]]:
        if rank <= 50:
            i = 0
        elif rank <= 200:
            i = 1
        elif rank <= 500:
            i = 2
        else:
            i = 3
        teams = [
            [Arena.format_id(unit.id) for unit in defence or [] if unit and unit.id]
            for defence in defences[:i]
        ]

        for row in range(i + 1, 4):
            cached_team = await pcr_sqla.query_grand_cache(pcr_id, row)
            teams.append(id_str2list(str(cached_team))[-5:] if cached_team else [])

        return teams

    async def jjc_query_page(
        self, page: int, is_grand: bool = False
    ) -> List[Image.Image]:
        rank_list = (
            await self.client.grand_rank(math.ceil(page / 2))
            if is_grand
            else await self.client.arena_rank(math.ceil(page / 2))
        ).ranking[(1 - page % 2) * 10 : (2 - page % 2) * 10]
        players = [
            await self.client.profile_get(player.viewer_id) for player in rank_list
        ]
        return [
            await generate_player_rank(
                player.user_info.user_name,
                Arena.format_id(player.favorite_unit.id),
                rank_list[i].rank,
                player.user_info.viewer_id,
                rank_list[i].winning_number if is_grand else None,
            )
            for i, player in enumerate(players)
            if player.favorite_unit
        ]

    async def jjc_query_simple(
        self, page: int, is_grand: bool = False
    ) -> List[Image.Image]:
        rank_list = (
            await self.client.grand_rank(page)
            if is_grand
            else await self.client.arena_rank(page)
        ).ranking
        return [
            f"{rank_list[i].rank}：{result.user_info.user_name}（{result.user_info.viewer_id}）"
            for i, player in enumerate(rank_list)
            if (result := await self.get_profile_by_cache(player.viewer_id))
        ]

    async def get_profile_by_cache(self, viewer_id: int):
        now = time.time()
        cache_key = (self.platform, viewer_id)
        if cache_key in name_cache:
            if now - name_cache[cache_key][1] < 3600:
                return name_cache[cache_key][0]
            del name_cache[cache_key]
        if result := await self.client.profile_get(viewer_id):
            name_cache[(self.platform, result.user_info.viewer_id)] = result, now
        return result

    @staticmethod
    def format_id(unit_id: int) -> int:
        return unit_id // 100 if unit_id > 100000 else 1000


@dataclass
class ArenaItem:
    arena_info: Arena
    loop_num: int


class PrioritizedQueryItem(PrioritizedQueryItemBase):
    data: ArenaItem


class ArenaPlatformConflict(Exception):
    pass


class ArenaPool(PoolBase):
    def __init__(self, max_num: int, *args):
        super().__init__(max_num, *args)
        self.monitor_locks = defaultdict(asyncio.Lock)

    def _new_arena(self, user_id: int) -> Arena:
        arena = Arena(user_id)
        if current := arena_manager.jjc_info.get(user_id):
            arena.loop_num = current.loop_num
        return arena

    def _deactivate(self, arena: Arena):
        arena.loop_num += 1
        arena.loop_check = 0
        arena_manager.remove_aliases(arena)
        if arena.group_id and run_group.get(arena.group_id) == arena.bot_id:
            if not any(
                other.group_id == arena.group_id
                for other in arena_manager.active_arenas()
            ):
                run_group.pop(arena.group_id, None)

    async def start_monitor(
        self,
        account: Account,
        group_id: int = 0,
        bot_id: int = 0,
        *,
        shared: bool = False,
        replace: bool = True,
    ) -> tuple[Arena, bool]:
        user_id = account.user_id
        async with self.monitor_locks[user_id]:
            current = arena_manager.get_owned_arena(user_id)
            if current and not replace:
                if current.platform != account.platform:
                    raise ArenaPlatformConflict
                return current, False
            arena = self._new_arena(user_id)

            async def initialize():
                client = await query(account)
                await arena.init(
                    client,
                    group_id,
                    bot_id,
                    account.platform,
                    account.name or "",
                    int(client.viewer_id),
                )

            await asyncio.wait_for(initialize(), 45)
            if current:
                self._deactivate(current)
            arena_manager.jjc_info[user_id] = arena
            if shared:
                arena_manager.jjc_info_group[group_id] = arena
            if group_id:
                run_group[group_id] = bot_id
            arena.loop_check = time.time()
            await self.add_task(PrioritizedQueryItem(data=ArenaItem(arena, arena.loop_num)))
            return arena, True

    async def stop_monitor(self, user_id: int, platform=None, *, expected=None, shared_group=None):
        async with self.monitor_locks[user_id]:
            current = arena_manager.get_owned_arena(user_id, platform)
            if not current or (expected is not None and current is not expected):
                return None
            if shared_group is not None and arena_manager.jjc_info_group.get(shared_group) is not current:
                return None
            self._deactivate(current)
            arena_manager.jjc_info.pop(user_id, None)
            return current

    async def stop_shared_monitor(self, group_id: int, owner_id):
        current = arena_manager.jjc_info_group.get(group_id)
        if not current:
            return None
        if owner_id is not None and current.user_id != owner_id:
            raise PermissionError
        return await self.stop_monitor(current.user_id, expected=current, shared_group=group_id)

    async def do_single(self, item: PrioritizedQueryItem):
        arena = item.data.arena_info
        loop_num = item.data.loop_num
        if loop_num != arena.loop_num:
            return
        started = time.monotonic()
        arena.loop_check = time.time()
        try:
            await self._poll(arena, loop_num)
            arena.error_count = 0
        except Exception as error:
            if loop_num != arena.loop_num:
                return
            arena.error_count += 1
            logger.warning(f"竞技场{arena.user_id}轮询失败：{type(error).__name__}")
            if not await check_client(arena.client):
                if await self.stop_monitor(arena.user_id, expected=arena):
                    await arena.notify("竞技场监控已退出", "当前账号被顶号，竞技场监控已退出")
        finally:
            if loop_num == arena.loop_num:
                asyncio.create_task(self._queue_next_round(item, int(time.monotonic() - started)))

    async def _queue_next_round(self, item, elapsed):
        arena = item.data.arena_info
        # 连续失败时放慢轮询，不重新登录。
        if arena.error_count >= 5:
            await asyncio.sleep(30)
        else:
            await self.auto_sleep(elapsed, True, f"竞技场{arena.user_id}")
        if item.data.loop_num == arena.loop_num:
            await self.add_task(item)

    async def _poll(self, arena: Arena, loop_num: int):
        if arena.setting.jjc_notice:
            info = await arena.client.arena_info()
            if loop_num != arena.loop_num:
                return
            new_rank = info.arena_info.rank
            if arena.jjc_rank and new_rank != arena.jjc_rank:
                improved = new_rank < arena.jjc_rank
                await arena.notify(
                    f"竞技场排名{'上升' if improved else '下降'}",
                    f"jjc: {arena.jjc_rank}->{new_rank} [{'△' if improved else '▽'}{abs(new_rank - arena.jjc_rank)}]",
                )
            arena.jjc_rank = new_rank
        if arena.setting.grand_notice and loop_num == arena.loop_num:
            await arena.refresh_cache()
            info = await arena.client.grand_arena_info()
            if loop_num != arena.loop_num:
                return
            new_rank = info.grand_arena_info.rank
            if arena.grand_rank and new_rank != arena.grand_rank:
                improved = new_rank < arena.grand_rank
                await arena.notify(
                    f"公主竞技场排名{'上升' if improved else '下降'}",
                    f"pjjc: {arena.grand_rank}->{new_rank} [{'△' if improved else '▽'}{abs(new_rank - arena.grand_rank)}]",
                )
            arena.grand_rank = new_rank


class AreanUsePool:
    def __init__(self) -> None:
        self.jjc_info: Dict[int, Arena] = {}
        self.jjc_info_group: Dict[int, Arena] = {}

    def get_arena(self, qq_id: int, group_id: Optional[int] = None) -> Optional[Arena]:
        if qq_id in self.jjc_info and self.jjc_info[qq_id].loop_check:
            return self.jjc_info[qq_id]
        elif (
            group_id in self.jjc_info_group and self.jjc_info_group[group_id].loop_check
        ):
            return self.jjc_info_group[group_id]
        return None

    def get_owned_arena(
        self, qq_id: int, platform: Optional[int] = None
    ) -> Optional[Arena]:
        arena = self.jjc_info.get(qq_id)
        if not arena or not arena.loop_check:
            return None
        if platform is not None and arena.platform != platform:
            return None
        return arena

    def active_arenas(self) -> List[Arena]:
        seen = set()
        result = []
        for arena in list(self.jjc_info.values()) + list(self.jjc_info_group.values()):
            marker = id(arena)
            if marker in seen or not arena.loop_check:
                continue
            seen.add(marker)
            result.append(arena)
        return result

    def remove_aliases(self, arena: Arena):
        for group_id, shared in list(self.jjc_info_group.items()):
            if shared is arena:
                del self.jjc_info_group[group_id]


arena_manager = AreanUsePool()
