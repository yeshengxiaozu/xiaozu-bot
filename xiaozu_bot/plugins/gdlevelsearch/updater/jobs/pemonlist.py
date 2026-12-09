from .url_index import UrlIndex, fetch_index

URL = "https://pemonlist.com/api/list?limit=1000"


def build_level_mapping(data):
    """
    从 Pemon List API 数据中构建关卡信息映射。

    字段映射：
        level_id  -> id
        name      -> name
        placement -> position
        creator   -> creator

    返回:
        dict，key 为 level ID，value 为关卡信息。
    """
    mapping = {}

    if not isinstance(data, dict):
        return mapping

    levels = data.get("data", [])

    if not isinstance(levels, list):
        return mapping

    for level_info in levels:
        if not isinstance(level_info, dict):
            continue

        level_id = level_info.get("level_id")
        name = level_info.get("name")
        position = level_info.get("placement")
        creator = level_info.get("creator")

        # 缺少 ID 则无法建立映射
        if level_id is None:
            continue

        try:
            level_id = int(level_id)
        except (ValueError, TypeError):
            continue

        mapping[level_id] = {
            "id": level_id,
            "name": name,
            "position": position,
            "creator": creator,
        }

    return mapping


SPEC = UrlIndex(
    label="PEMON",
    url=URL,
    output="pemonlist.json",
    build=build_level_mapping,
)


def fetch():
    fetch_index(SPEC)


if __name__ == "__main__":
    fetch()
