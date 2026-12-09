from .url_index import UrlIndex, fetch_index

URL = "https://raw.githubusercontent.com/FlafyDev/auto-nong-indexes/v2/sfh-index.min.json"


def build_level_to_song_mapping(data):
    """
    从 Song File Hub 索引数据中构建 level ID -> 歌曲信息的映射。
    返回: dict, key 为 level ID (int), value 为 {"name": ..., "artist": ..., "url": ...}
    """
    mapping = {}
    hosted = data.get("nongs", {}).get("hosted", {})

    for song_info in hosted.values():
        # 提取所需字段
        name = song_info.get("name")
        artist = song_info.get("artist")
        url = song_info.get("url")

        # 跳过缺少关键字段的条目
        if name is None or artist is None or url is None:
            continue

        verified_levels = song_info.get("verifiedLevelIDs", [])
        # 如果 verifiedLevelIDs 为空或不是列表，则跳过
        if not isinstance(verified_levels, list) or not verified_levels:
            continue

        # 为每个 verifiedLevelID 建立映射
        for level_id in verified_levels:
            # 确保 level_id 是整数，若不是则尝试转换
            try:
                level_id = int(level_id)
            except (ValueError, TypeError):
                continue
            mapping[level_id] = {
                "name": name,
                "artist": artist,
                "url": url
            }

    return mapping


SPEC = UrlIndex(
    label="SFH",
    url=URL,
    output="nong_index.json",
    build=build_level_to_song_mapping,
)


def fetch():
    fetch_index(SPEC)


if __name__ == "__main__":
    fetch()
