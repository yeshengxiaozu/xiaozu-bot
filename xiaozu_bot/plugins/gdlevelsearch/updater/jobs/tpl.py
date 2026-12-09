from .url_index import UrlIndex, fetch_index

URL = "https://gdplatformerlist.com/api/levels"


def build_level_mapping(data):
    """
    从 GD Platformer List API 数据中构建关卡信息映射。

    字段映射：
        levelID  -> id
        name     -> name
        position -> position
        author   -> creator

    返回:
        dict，key 为 level ID，value 为关卡信息。
    """
    mapping = {}

    if not isinstance(data, list):
        return mapping

    for level_info in data:
        if not isinstance(level_info, dict):
            continue

        level_id = level_info.get("levelID")
        name = level_info.get("name")
        position = level_info.get("position")
        creator = level_info.get("author")

        # 缺少关键字段则跳过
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
    label="TPL",
    url=URL,
    output="tpl.json",
    build=build_level_mapping,
)


def fetch():
    fetch_index(SPEC)


if __name__ == "__main__":
    fetch()
