import os
from typing import Any

import httpx
from nonebot import logger

try:
    from ..constants import HTTP_BAD_REQUEST, HTTP_NOT_FOUND, HTTP_OK, USER_AGENT
    from . import gddl_store
    from .gddl_fields import (
        is_two_player_row,
        normalize_difficulty,
        normalize_length,
        normalize_rarity,
    )
    from .http import GDDL_RETRY_POLICY, RetryPolicy
    from .http import request as http_request
except ImportError:  # standalone updater script mode
    import gddl_store
    from constants import HTTP_BAD_REQUEST, HTTP_NOT_FOUND, HTTP_OK, USER_AGENT

    from xiaozu_bot.plugins.gdlevelsearch.api.gddl_fields import (
        is_two_player_row,
        normalize_difficulty,
        normalize_length,
        normalize_rarity,
    )
    from xiaozu_bot.plugins.gdlevelsearch.api.http import (
        GDDL_RETRY_POLICY,
        RetryPolicy,
    )
    from xiaozu_bot.plugins.gdlevelsearch.api.http import (
        request as http_request,
    )

# GDDL 的读接口不要求鉴权：/api/levels、/api/levels/<id>/submissions、/tags
# 实测不带任何头也返回 200，所以**没有 key 是正常状态**，不是降级。
# 这个变量只留给「GDDL 以后要求 key 或给配额」的情况，值来自环境变量而不是源码：
# 以前那把是字面量，随着公开仓库一起泄漏了。
apikey = os.getenv("GDDL_API_KEY", "")
GDDL_PLAT_LENGTH = 6
# 提交评分一页放几条。网页上是 10 条一页，跟着来。
GDDL_SUBMISSION_LIMIT = 10
# gdladder 的请求超时。正常响应远快于此，出图路径上还有别的东西在等，
# 所以不跟着「宁可等久一点」的思路走。
GDDL_TIMEOUT = 8
# 名称搜索跑在 SOURCE_LOOKUP_TIMEOUT 这条公共 deadline 底下，所以它的
# 「单次超时 × 重试次数」总预算必须**小于**那条 deadline，否则这次调用必然在
# 收集阶段被整轮丢弃：调用方只看到 gddl 没值，于是无论搜什么都回「GDDL 无法访问」，
# 连函数末尾那份本地快照兜底都没机会执行。因此这里单独给一套更紧的预算，
# 且不重试（重试会成倍放大耗时）。
GDDL_SEARCH_TIMEOUT = 4
GDDL_SEARCH_RETRY_POLICY = RetryPolicy(attempts=1)
# 接口限制 limit 只能 1-30，超了直接 400
GDDL_LIMIT_MIN = 1
GDDL_LIMIT_MAX = 30
# 排序字段，照 API 文档的 SubmissionSortOptions
SUBMISSION_SORTS = frozenset(
    {"attempts", "dateAdded", "enjoyment", "rating", "progress", "refreshRate", "username"}
)
# 方向只认小写的 asc/desc，传 ASC/DESC 会 400
SORT_DIRECTIONS = frozenset({"asc", "desc"})
PROGRESS_FILTERS = frozenset({"all", "victors", "incomplete"})

TAG_NAMES = { #apparenly they are no longer with the /tags response so time to have a lists
    1:"Cube",
    2:"Ship",
    3:"Ball",
    4:"UFO",
    5:"Wave",
    6:"Robot",
    7:"Spider",
    20:"Swing",
    8:"Nerve Control",
    9:"Memory",
    10:"Learny",
    11:"Duals",
    12:"Chokepoints",
    13:"High CPS",
    14:"Timings",
    15:"Flow",
    16:"Overall",
    17:"Gimmicky",
    18:"Fast-Paced",
    19:"Slow-Paced",
}


def _headers() -> dict[str, str]:
    headers = {
        "User-Agent": USER_AGENT,
        "Content-Type": "application/json",
    }
    if apikey:
        headers["Authorization"] = f"Bearer {apikey}"
    return headers


def _body_head(response: httpx.Response, limit: int = 200) -> str:
    """Return a single-line, length-capped view of a response body for logs."""
    try:
        text = " ".join(response.text.split())
    except Exception:  # decode errors on a binary body
        return "<unreadable body>"
    return text[:limit] + ("..." if len(text) > limit else "")


def _swap_case(value: str) -> str:
    """Flip "Extreme" <-> "extreme"; v3 and v4 disagree on the enum case."""
    return value.title() if value == value.lower() else value.lower()

"""
SongDTO{
ID*	integer
Name*	string
Author*	string
Size*	number
}
"""
class SongInfo:
    ID: int
    Name: str
    Author: str

    def __init__(self, jsondict: dict[str, Any]) -> None:
        if "id" in jsondict and "ID" not in jsondict:  # v4 camelCase
            self.ID = jsondict["id"]
            self.Name = jsondict["name"]
            self.Author = jsondict["author"]
        else:  # v3 PascalCase
            self.ID = jsondict["ID"]
            self.Name = jsondict["Name"]
            self.Author = jsondict["Author"]

    def __str__(self) -> str:
        return f"ID: {self.ID}\nName: {self.Name}\nAuthor: {self.Author}"

    def to_dict(self) -> dict[str, Any]:
        return self.__dict__.copy()

"""
LevelMetaDTO{
ID*	integer
Name*	string
Description*	string | null
SongID*	integer Negative IDs are main songs.
Length*	number Enum: [ 1, 2, 3, 4, 5, 6 ] # 6=plat
IsTwoPlayer*	boolean
Difficulty*	string Enum: [ Official, Easy, Medium, Hard, Insane, Extreme ]
PublisherID*	integer # internal ID that we don't use
UploadedAt*	string | null
Song SongDTO
}
"""
class LevelMeta:
    ID: int
    Name: str
    Description: str | None = None
    SongID: int
    Length: int #[1, 2, 3, 4, 5, 6] for tiny, short, medium, long, XL, plat
    IsTwoPlayer: bool
    Difficulty: str #[Official, Easy, Medium, Hard, Insane, Extreme]
    Rarity: int #[0, 1, 2, 3, 4] for star-rate, featured, epic, legendary, mythic
    seconds: float | None = None
    PublisherID: int
    UploadedAt: str | None = None
    Song: SongInfo

    def __init__(self, jsondict: dict[str, Any]) -> None:
        if "name" in jsondict and "Name" not in jsondict:  # v4 camelCase
            self.ID = jsondict["id"]
            self.Name = jsondict["name"]
            self.Description = jsondict["description"]
            self.SongID = jsondict["songId"]
            # v4 sends strings ("xl", "platformer"); keep the v3 ints so
            # callers (is_pemon, length labels) stay unchanged.
            self.Length = normalize_length(jsondict["length"])
            self.IsTwoPlayer = bool(jsondict["isTwoPlayer"])
            self.Difficulty = normalize_difficulty(jsondict["difficulty"])
            self.Rarity = normalize_rarity(jsondict["rarity"])
            self.seconds = jsondict.get("seconds")
            self.Song = SongInfo(jsondict["Song"])
        else:  # v3 PascalCase
            self.ID = jsondict["ID"]
            self.Name = jsondict["Name"]
            self.Description = jsondict["Description"]
            self.SongID = jsondict["SongID"]
            self.Length = jsondict["Length"]
            self.IsTwoPlayer = jsondict["IsTwoPlayer"]
            self.Difficulty = jsondict["Difficulty"]
            self.Rarity = jsondict["Rarity"]
            self.seconds = jsondict.get("seconds")
            self.Song = SongInfo(jsondict["Song"])

    def is_pemon(self) -> bool:
        return self.Length == GDDL_PLAT_LENGTH

    def to_dict(self) -> dict[str, Any]:
        return self.__dict__.copy()

"""
LevelDTO{
ID*	integer
Rating*	number | null
Enjoyment*	number | null
Deviation*	number | null
RatingCount*	integer
EnjoymentCount*	integer
SubmissionCount*	integer
TwoPlayerRating*	number | null
TwoPlayerEnjoyment*	number | null
TwoPlayerDeviation*	number | null
DefaultRating*	integer | null      # A tier rating set by staff.
Showcase*	string | null           # A YouTube video ID.
Popularity*	number | null           # use it to compare levels.
Meta	LevelMetaDTO
}
"""
class GDDLLevel:
    ID: int
    Rating: float | None = None
    Enjoyment: float | None = None
    Deviation: float | None = None
    RatingCount: int
    EnjoymentCount: int
    SubmissionCount: int
    TwoPlayerRating: float | None = None
    TwoPlayerEnjoyment: float | None = None
    TwoPlayerDeviation: float | None = None
    DefaultRating: int | None = None
    Showcase: str | None = None
    Meta: LevelMeta
    Tags: list[dict[str,str]]
    # v4 reports which mode this row describes; None on v3 payloads.
    Mode: str | None = None

    @property
    def Name(self):
        return self.Meta.Name if self.Meta else None

    def __init__(self, jsondict: dict[str, Any], tags: list[dict[str, str]] | None = None) -> None:
        if tags is None:
            tags = []
        if "levelId" in jsondict:  # v4 camelCase, id is a UUID
            self.ID = jsondict["levelId"]
            self.Rating = jsondict["rating"]
            self.Enjoyment = jsondict["enjoyment"]
            self.Deviation = jsondict["deviation"]
            self.RatingCount = jsondict["ratingCount"]
            self.EnjoymentCount = jsondict["enjoymentCount"]
            self.SubmissionCount = jsondict["submissionCount"]
            # v4 dropped the two-player stats from the solo payload; they are
            # fetched on demand with the "<id>_2p" suffix (see getlevelbyid).
            self.TwoPlayerRating = None
            self.TwoPlayerEnjoyment = None
            self.TwoPlayerDeviation = None
            self.DefaultRating = jsondict["defaultRating"]
            meta_raw = jsondict["Meta"]
            self.Showcase = (
                meta_raw.get("showcase") if isinstance(meta_raw, dict) else None
            )
            self.Meta = LevelMeta(meta_raw)
            self.Mode = jsondict.get("mode")
        else:  # v3 PascalCase
            self.ID = jsondict["ID"]
            self.Rating = jsondict["Rating"]
            self.Enjoyment = jsondict["Enjoyment"]
            self.Deviation = jsondict["Deviation"]
            self.RatingCount = jsondict["RatingCount"]
            self.EnjoymentCount = jsondict["EnjoymentCount"]
            self.SubmissionCount = jsondict["SubmissionCount"]
            self.TwoPlayerRating = jsondict["TwoPlayerRating"]
            self.TwoPlayerEnjoyment = jsondict["TwoPlayerEnjoyment"]
            self.TwoPlayerDeviation = jsondict["TwoPlayerDeviation"]
            self.DefaultRating = jsondict["DefaultRating"]
            self.Showcase = jsondict["Showcase"]
            self.Meta = LevelMeta(jsondict["Meta"])
        self.Tags = tags or []

    def is_pemon(self) -> bool:
        return self.Meta.is_pemon()

class GDDLSearchEntry:
    """The simplified level data return from search endpoint ONLY"""
    ID: int
    Rating: float | None
    Enjoyment: float | None
    Name: str
    Difficulty: str
    Rarity: int
    PublisherName: str
    SongName: str
    Mode: str | None = None

    def __init__(self, jsondict: dict[str, Any]) -> None:
        if "levelId" in jsondict:  # v4: UUID id + in-game levelId + mode
            self.ID = jsondict["levelId"]
        else:
            self.ID = jsondict["id"]
        self.Rating = jsondict["rating"]
        self.Enjoyment = jsondict["enjoyment"]
        self.Name = jsondict["name"]
        self.Difficulty = normalize_difficulty(jsondict["difficulty"])
        self.Rarity = normalize_rarity(jsondict["rarity"])
        self.PublisherName = jsondict["publisherName"]
        self.SongName = jsondict["songName"]
        self.Mode = jsondict.get("mode")

    def is_pemon(self) -> bool:
        return False # we cant do this now but we believe we will later, like after plat tier

class Submission:
    """GDDL 上某个人对某关卡提交的一条评分。

    对应 API 文档里的 SubmissionDTO。Rating 是 tier（1-39），
    Enjoyment 是 0-10，两个都可能是 null（只填了其中一项）。
    """

    def __init__(self, jsondict: dict[str, Any]) -> None:
        if any(k in jsondict for k in ("isSolo", "addedAt", "userId")):
            # v4 camelCase. The live v3 endpoint also names the nested second
            # player "SecondUser" (only the old fixtures used "SecondaryUser").
            self.id = jsondict.get("id")
            self.rating = jsondict.get("rating")
            self.enjoyment = jsondict.get("enjoyment")
            self.refresh_rate = jsondict.get("refreshRate")
            self.device = jsondict.get("device")
            self.proof = jsondict.get("proof")
            self.is_solo = jsondict.get("isSolo", True)
            self.progress = jsondict.get("progress")
            self.attempts = jsondict.get("attempts")
            self.date_added = jsondict.get("addedAt")
            user = jsondict.get("User") or {}
            self.user_id = jsondict.get("userId")
            self.user_name = user.get("name")
            second = (
                jsondict.get("SecondUser")
                or jsondict.get("SecondaryUser")
                or {}
            )
            self.second_user_name = second.get("name")
        else:
            self.id = jsondict.get("ID")
            self.rating = jsondict.get("Rating")          # tier，可能为 None
            self.enjoyment = jsondict.get("Enjoyment")    # 0-10，可能为 None
            self.refresh_rate = jsondict.get("RefreshRate")
            self.device = jsondict.get("Device")
            self.proof = jsondict.get("Proof")
            self.is_solo = jsondict.get("IsSolo", True)
            self.progress = jsondict.get("Progress")
            self.attempts = jsondict.get("Attempts")
            self.date_added = jsondict.get("DateAdded")
            user = jsondict.get("User") or {}
            self.user_id = jsondict.get("UserID")
            self.user_name = user.get("Name")
            second = (
                jsondict.get("SecondUser")
                or jsondict.get("SecondaryUser")
                or {}
            )
            self.second_user_name = second.get("Name")

    def to_dict(self) -> dict[str, Any]:
        return self.__dict__.copy()


class SubmissionPage:
    """/api/level/{id}/submissions 的一页结果"""

    def __init__(self, jsondict: dict[str, Any]) -> None:
        self.total: int = jsondict.get("total", 0)
        self.limit: int = jsondict.get("limit", GDDL_SUBMISSION_LIMIT)
        self.page: int = jsondict.get("page", 0)
        self.submissions: list[Submission] = [
            Submission(s) for s in jsondict.get("data", [])
        ]

    @property
    def total_pages(self) -> int:
        if self.limit <= 0:
            return 1
        return max(1, -(-self.total // self.limit))  # 向上取整


class Gddl:
    @staticmethod
    def getsubmissions(
        level_id: str | int,
        page: int = 0,
        limit: int = GDDL_SUBMISSION_LIMIT,
        sort: str | None = None,
        sort_direction: str | None = None,
        progress_filter: str | None = None,
    ) -> SubmissionPage | None:
        """拿某关卡的提交评分列表（就是网页上「Submitted ratings」那块）。

        page 从 0 开始，limit 只能 1-30。
        sort 见 SUBMISSION_SORTS，sort_direction 只认小写 asc/desc
        （传 ASC/DESC 接口直接 400，实测过）。
        progress_filter 见 PROGRESS_FILTERS。
        非法的值这里直接丢掉不传，免得整个请求被打回来。
        请求失败返回 None（和「没有提交」区分开）。
        """
        url = f"https://gdladder.com/api/levels/{level_id}/submissions"
        headers = _headers()
        params: dict[str, Any] = {
            "page": max(0, page),
            "limit": min(GDDL_LIMIT_MAX, max(GDDL_LIMIT_MIN, limit)),
        }
        if sort:
            if sort in SUBMISSION_SORTS:
                params["sort"] = sort
            else:
                logger.warning(f"[gddl] 不认识的排序字段 {sort!r}，忽略")
        if sort_direction:
            direction = sort_direction.lower()
            if direction in SORT_DIRECTIONS:
                params["sortDirection"] = direction
            else:
                logger.warning(f"[gddl] 不认识的排序方向 {sort_direction!r}，忽略")
        if progress_filter:
            if progress_filter in PROGRESS_FILTERS:
                params["progressFilter"] = progress_filter
            else:
                logger.warning(f"[gddl] 不认识的进度过滤 {progress_filter!r}，忽略")
        try:
            response = http_request(
                "GET",
                url,
                headers=headers,
                params=params,
                timeout=15,
                policy=GDDL_RETRY_POLICY,
                allow_retry=True,
            )
        except httpx.HTTPError as e:
            logger.error(f"[gddl] 拉取提交评分失败 level={level_id}: {e}")
            return None
        if response.status_code != HTTP_OK:
            logger.warning(
                f"[gddl] 提交评分接口返回 {response.status_code} level={level_id}"
            )
            return None
        try:
            return SubmissionPage(response.json())
        except (ValueError, KeyError, TypeError) as e:
            logger.warning(f"[gddl] 提交评分响应解析失败 level={level_id}: {e}")
            return None

    @staticmethod
    def getleveltags(level_id: str | int) -> list[dict[str, Any]]:
        """Fetch the tags associated with a level from the GDDL API.

        Unknown tag IDs are dropped instead of raising: GDDL adds tags over
        time, and TAG_NAMES is a local copy. One unrecognised tag must not
        turn into "this level has no tags" for the caller, let alone into a
        failed level lookup.
        """
        url = f"https://gdladder.com/api/levels/{level_id}/tags"
        headers = _headers()
        try:
            response = http_request(
                "GET",
                url,
                headers=headers,
                timeout=GDDL_TIMEOUT,
                policy=GDDL_RETRY_POLICY,
                allow_retry=True,
            )
        except httpx.HTTPError as e:
            logger.error(f"[gddl] 拉 tags 失败 level={level_id}: {e}")
            return []
        if response.status_code != HTTP_OK:
            logger.error(f"Error fetching level tags by ID: {level_id}")
            return []
        try:
            data = response.json()
        except (ValueError, TypeError):
            logger.error(f"[gddl] tags 响应不是合法 JSON level={level_id}")
            return []
        if not isinstance(data, list):
            logger.error(f"[gddl] tags 响应格式不对 level={level_id}")
            return []
        tags: list[dict[str, Any]] = []
        for tag in data:
            if not isinstance(tag, dict):
                continue
            try:
                raw_tag_id = tag["tagId"] if "tagId" in tag else tag["TagID"]
                tag_id = int(raw_tag_id)
                count = tag["ReactCount"]
            except (KeyError, TypeError, ValueError):
                logger.warning(f"[gddl] 跳过一条无法解析的 tag level={level_id}: {tag!r}")
                continue
            name = TAG_NAMES.get(tag_id)
            if name is None:
                logger.info(f"[gddl] 未知 tag ID {tag_id}，跳过（TAG_NAMES 需要更新）")
                continue
            if not isinstance(count, int):
                continue
            tags.append({"Name": name, "Count": count})
        return tags

    @staticmethod
    def getlevelsbyname(name: str) -> list[GDDLSearchEntry] | None:
        """Search by name; return None when both remote and local lookup fail."""
        url = "https://gdladder.com/api/levels"
        headers = _headers()
        data = {"name": name}
        try:
            response = http_request(
                "GET",
                url,
                headers=headers,
                params=data,
                timeout=GDDL_SEARCH_TIMEOUT,
                policy=GDDL_SEARCH_RETRY_POLICY,
                allow_retry=True,
            )
            if response.status_code == HTTP_OK:
                data = response.json()
                # v4 can return a two_player row next to the solo row for the
                # same level; this lookup feeds "select a level id" callers,
                # so keep only the solo entry.
                return [
                    GDDLSearchEntry(level_data)
                    for level_data in data["data"]
                    if not is_two_player_row(level_data)
                ]
            logger.info(f"[gddl] networl error: HTTP {response.status_code}")
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as e:
            logger.error(f"Error fetching levels: {e}")
        logger.info(f"[gddl] remote failed, try to use local snapshot: {name}")
        cached = Gddl.snapshot_by_name(name)
        if cached:
            logger.info(f"[gddl] name lookup fell back to local snapshot: {name!r}")
        return cached

    @staticmethod
    def snapshot_by_name(name: str) -> list[GDDLSearchEntry] | None:
        cached = []
        for level in gddl_store.get_by_name(name):
            try:
                cached.append(GDDLSearchEntry(level))
            except (KeyError, TypeError, ValueError):
                logger.warning("[gddl] skipping malformed local level")
        return cached or None

    @staticmethod
    def getlevelbyid(
        level_id: str | int,
        with_tags: bool = True,
        fallback: bool = False,
    ) -> GDDLLevel | GDDLSearchEntry | None:
        """Fetch a level by ID, optionally falling back to snapshot data.

        Snapshot fallback returns GDDLSearchEntry, which is degraded data and
        has no full Meta or Tags information.

        A 200 response whose body is not a LevelDTO is reported with the status
        code and a body snippet: the old catch-all logged only ``str(error)``,
        so a KeyError('ID') was indistinguishable from a network failure and
        the actual payload (an error object, an empty ``{}`` or an edge-injected
        page) was lost.

        "GDDL does not list this level" is not an error and is logged at info:
        the endpoint answers 404 for it, and sometimes 200 with an empty body
        when the ID only exists in GDDL's search index. Those are exactly the
        cases that used to surface as ``Error fetching level by ID: 'ID'``.
        """
        url = f"https://gdladder.com/api/levels/{level_id}"
        headers = _headers()
        try:
            response = http_request(
                "GET",
                url,
                headers=headers,
                timeout=GDDL_TIMEOUT,
                policy=GDDL_RETRY_POLICY,
                allow_retry=True,
            )
        except httpx.HTTPError as e:
            logger.error(f"[gddl] 拉取关卡失败 level={level_id}: {e}")
        else:
            if response.status_code == HTTP_NOT_FOUND:
                # Unrated levels and levels GDDL has not ingested yet land here
                # on every render; that is normal, not a failure.
                logger.info(f"[gddl] GDDL 未收录 level={level_id}（404），跳过")
            elif response.status_code != HTTP_OK:
                logger.warning(
                    f"[gddl] level-by-ID endpoint returned {response.status_code} "
                    f"level={level_id}"
                )
            else:
                try:
                    body_text = response.text
                except Exception:  # undecodable body
                    body_text = ""
                if not body_text.strip():
                    # 200 with an empty body means the same thing as 404 for
                    # this endpoint: no level record behind that ID.
                    logger.info(
                        f"[gddl] GDDL 未收录 level={level_id}（200 空响应体），跳过"
                    )
                else:
                    try:
                        data = response.json()
                    except (ValueError, TypeError):
                        logger.warning(
                            f"[gddl] level 响应不是合法 JSON level={level_id} "
                            f"content-type={response.headers.get('content-type', '?')} "
                            f"body={_body_head(response)}"
                        )
                    else:
                        if not data or isinstance(data, str):
                            # Empty payload, or a bare string such as
                            # "Level not found": no record for this ID. This is
                            # the shape the old KeyError('ID') came from.
                            logger.info(
                                f"[gddl] GDDL 未收录 level={level_id}"
                                f"（200 空主体/纯文本 {_body_head(response)!r}），跳过"
                            )
                        else:
                            # with_tags=False avoids a second round trip; callers
                            # that want concurrency can fetch tags separately.
                            # A tag failure must not discard the level payload:
                            # tier and enjoyment are usable without the tags.
                            tags = None
                            if with_tags:
                                try:
                                    tags = Gddl.getleveltags(level_id)
                                except Exception:
                                    logger.exception(
                                        f"[gddl] tags 获取失败，忽略 level={level_id}"
                                    )
                            try:
                                level = GDDLLevel(data, tags)
                            except (KeyError, TypeError, ValueError) as e:
                                # Parsed, non-empty, but not a LevelDTO: an error
                                # object, a schema change or an injected page.
                                logger.warning(
                                    f"[gddl] level 负载不是 LevelDTO level={level_id} "
                                    f"error={e!r} "
                                    f"content-type={response.headers.get('content-type', '?')} "
                                    f"body={_body_head(response)}"
                                )
                            else:
                                if (
                                    level.Mode == "solo"
                                    and level.Meta is not None
                                    and level.Meta.IsTwoPlayer
                                    and level.TwoPlayerRating is None
                                ):
                                    stats = Gddl._get_two_player_stats(level_id)
                                    if stats is not None:
                                        (
                                            level.TwoPlayerRating,
                                            level.TwoPlayerEnjoyment,
                                            level.TwoPlayerDeviation,
                                        ) = stats
                                return level

        if fallback:
            cached = gddl_store.get_by_id(level_id)
            try:
                return GDDLSearchEntry(cached)
            except (KeyError, TypeError, ValueError):
                logger.warning(f"[gddl] malformed local snapshot for level={level_id}")
        return None

    @staticmethod
    def _get_two_player_stats(level_id: str | int) -> tuple[Any, Any, Any] | None:
        """Fetch the two-player rating of a level (v4 splits it into "_2p")."""
        url = f"https://gdladder.com/api/levels/{level_id}_2p"
        try:
            response = http_request(
                "GET",
                url,
                headers=_headers(),
                timeout=GDDL_TIMEOUT,
                policy=GDDL_RETRY_POLICY,
                allow_retry=True,
            )
        except httpx.HTTPError as e:
            logger.info(f"[gddl] 拉取 2p 评分失败 level={level_id}: {e}")
            return None
        if response.status_code != HTTP_OK:
            logger.info(
                f"[gddl] 2p 评分接口返回 {response.status_code} level={level_id}"
            )
            return None
        try:
            data = response.json()
        except (ValueError, TypeError):
            logger.info(f"[gddl] 2p 评分响应不是合法 JSON level={level_id}")
            return None
        if not isinstance(data, dict) or not data:
            return None
        if "rating" in data:  # v4 camelCase
            return data.get("rating"), data.get("enjoyment"), data.get("deviation")
        return data.get("Rating"), data.get("Enjoyment"), data.get("Deviation")

    @staticmethod
    def _searchlevels_online(
        page: int = 0,
        limit: int = 1,
        sort: str = "ID",
        sort_direction: str | None = None,
        *,
        quiet: bool = False,
        scan: bool = False,
        **filters: Any,
    ) -> dict[str, Any] | None:
        url = "https://gdladder.com/api/levels"
        headers = _headers()
        log_failure = logger.warning if quiet else logger.error
        params: dict[str, Any] = {
            "page": max(0, page),
            "limit": limit,
            "sort": sort,
            # v4 splits two-player levels into their own rows; v3 ignores the
            # unknown parameter (verified live), so this is safe on both.
            "mode": "solo",
        }
        if sort_direction is not None:
            params["sortDirection"] = sort_direction
        params.update({k: v for k, v in filters.items() if v is not None})
        try:
            response = http_request(
                "GET",
                url,
                headers=headers,
                params=params,
                timeout=GDDL_TIMEOUT,
                policy=RetryPolicy(attempts=1, retry_statuses=frozenset()) if scan else GDDL_RETRY_POLICY,
                allow_retry=True,
            )
            if scan and response.status_code == 429:
                raise gddl_store.ScanRateLimit(response.headers.get("Retry-After"))
            if (
                response.status_code == HTTP_BAD_REQUEST
                and params.get("difficulty") is not None
            ):
                # v3 only accepts "Extreme", v4 wants "extreme"; retry once
                # with the other spelling instead of dropping the filter.
                retry_params = dict(params)
                retry_params["difficulty"] = _swap_case(str(params["difficulty"]))
                response = http_request(
                    "GET",
                    url,
                    headers=headers,
                    params=retry_params,
                    timeout=GDDL_TIMEOUT,
                    policy=GDDL_RETRY_POLICY,
                    allow_retry=True,
                )
        except (httpx.HTTPError, ValueError) as e:
            log_failure(f"[gddl] 搜索失败: {e}")
            return None
        if response.status_code != HTTP_OK:
            logger.warning(f"[gddl] 搜索接口返回 {response.status_code}，参数 {params}")
            return None
        try:
            payload = response.json()
        except (ValueError, TypeError):
            log_failure("[gddl] 搜索接口返回了无法解析的 JSON")
            return None
        if not isinstance(payload, dict) or "data" not in payload:
            log_failure("[gddl] 搜索接口返回了无效的 payload")
            return None
        return payload

    @staticmethod
    def searchlevels(
        page: int = 0,
        limit: int = 1,
        sort: str = "ID",
        **filters: Any,
    ) -> dict[str, Any] | None:
        """按条件搜 GDDL，远端失败时使用本地快照。"""
        remote_filters = dict(filters)
        sort_direction = remote_filters.pop("sortDirection", None)
        payload = Gddl._searchlevels_online(
            page=page,
            limit=limit,
            sort=sort,
            sort_direction=sort_direction,
            **remote_filters,
        )
        if payload is not None:
            return payload
        return gddl_store.search_levels(
            page=page,
            limit=limit,
            sort=sort,
            sort_direction=sort_direction,
            **remote_filters,
        )

    @staticmethod
    def getlevelbyindex(index: int, **filters: Any) -> GDDLSearchEntry | None:
        """按 ID 升序取符合条件的第 index 个关卡（从 0 开始）。

        用 sort=ID 而不是 sort=random，这样同样的 index 每次拿到的都是同一关，
        *dailydemon 就是靠这个做到一天之内结果不变的。
        """
        payload = Gddl.searchlevels(page=index, limit=1, sort="ID", **filters)
        if not payload or not payload.get("data"):
            return None
        return GDDLSearchEntry(payload["data"][0])

    @staticmethod
    def getrandomlevelbytier(
        low: int,
        high: int = -1,
        enjoyment_min: float | None = None,
        enjoyment_max: float | None = None,
        difficulty: str | None = None,
    ) -> GDDLSearchEntry | None:
        """在指定 tier 区间里随机取一关，可以再按 enjoyment / 难度卡一道。

        tier 用 ±0.5 展开成区间，这样传 20 能把 19.5-20.5 的都算进去。
        enjoyment 是 0-10，不传就不筛。difficulty 是搜索接口的难度枚举
        （Easy/Medium/Hard/Insane/Extreme），不传就不筛；远端失败时退到本地
        快照，走的是同一套筛选条件。
        """
        if high == -1:
            high = low
        high_exact = min(high + 0.5, 39.0)
        low_exact = max(low - 0.5, 1.0)

        payload = Gddl.searchlevels(
            page=0,
            limit=1,
            sort="random",
            minRating=low_exact,
            maxRating=high_exact,
            minEnjoyment=enjoyment_min,
            maxEnjoyment=enjoyment_max,
            difficulty=difficulty,
        )
        if not payload:
            return None
        levels = payload.get("data") or []
        logger.debug(
            f"[gddl] 随机推关命中 {payload.get('total')} 条，本次取 "
            + ",".join(lv["name"] for lv in levels)
        )
        if not levels:
            return None
        return GDDLSearchEntry(levels[0])
